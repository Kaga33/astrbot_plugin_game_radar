from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

import httpx

from ..config import CN_TZ
from ..extractors import extract_codes, is_code_related, is_maintenance_title
from ..http_client import format_http_error, is_http_status, request_json
from ..logger import logger
from ..models import MaintenanceInfo, RedeemCode
from ._web_utils import (
    extract_en_compensation,
    infer_channel,
    is_en_maintenance_title,
    is_single_use_code_line,
    is_valid_promo_code,
    parse_english_maintenance_range,
    parse_iso_to_cn,
    parse_pockettactics_codes,
    request_text,
    strip_style_script_html,
)
from .base import BaseGameAdapter, compute_maintenance_status

if TYPE_CHECKING:
    from ..llm_parser import LLMParser

BA_CN_NEWS_LIST_URL = "https://bluearchive-cn.com/api/news/list"
BA_CN_NEWS_WEB_URL = "https://bluearchive-cn.com/news/{nid}"

NEXON_BOARD_URL = "https://forum.nexon.com/api/v1/board/{board_id}/threads"
NEXON_THREAD_URL = "https://forum.nexon.com/api/v1/thread/{thread_id}"
NEXON_WEB_URL = "https://forum.nexon.com/bluearchive-en/board_view?board={board_id}&thread={thread_id}"
NEXON_HEADERS = {
    "Referer": "https://forum.nexon.com/bluearchive-en/main",
    "Origin": "https://forum.nexon.com",
    "Accept": "application/json, text/plain, */*",
}
NEXON_BOARDS = (3217, 3218, 3219)

BA_JP_NOTICE_INDEX_URL = "https://prod-noticeindex.bluearchiveyostar.com/prod/index.json"
BA_POCKETTACTICS_CODES_URL = "https://www.pockettactics.com/blue-archive/codes"

_UTC9 = timezone(timedelta(hours=9))
_EN_CODE_HINT_RE = re.compile(
    r"(?:coupon|redeem\s*code|gift\s*code|promo\s*code|livestream|special\s*program)",
    re.IGNORECASE,
)
_JP_CODE_HINT_RE = re.compile(
    r"(?:シリアルコード|プレゼントコード|ギフトコード|特典コード|引き換えコード)",
)
_JP_DT_RANGE_RE = re.compile(
    r"(?P<y1>20\d{2})年(?P<m1>\d{1,2})月(?P<d1>\d{1,2})日(?:\([^)]*\))?\s*(?P<h1>\d{1,2}):(?P<min1>\d{2})"
    r"\s*[～~\-–—]\s*"
    r"(?:(?P<y2>20\d{2})年(?P<m2>\d{1,2})月(?P<d2>\d{1,2})日(?:\([^)]*\))?\s*)?"
    r"(?P<h2>\d{1,2}):(?P<min2>\d{2})"
)


def _parse_jp_maintenance_range(text: str) -> tuple[datetime | None, datetime | None]:
    m = _JP_DT_RANGE_RE.search(text)
    if not m:
        return None, None
    try:
        start_jst = datetime(
            int(m.group("y1")),
            int(m.group("m1")),
            int(m.group("d1")),
            int(m.group("h1")),
            int(m.group("min1")),
            tzinfo=_UTC9,
        )
        y2 = int(m.group("y2") or m.group("y1"))
        m2 = int(m.group("m2") or m.group("m1"))
        d2 = int(m.group("d2") or m.group("d1"))
        end_jst = datetime(y2, m2, d2, int(m.group("h2")), int(m.group("min2")), tzinfo=_UTC9)
        if end_jst <= start_jst:
            end_jst += timedelta(days=1)
    except ValueError:
        return None, None
    return start_jst.astimezone(CN_TZ), end_jst.astimezone(CN_TZ)


class BlueArchiveAdapter(BaseGameAdapter):
    """Adapter for Blue Archive (CN Official + Global Nexon Forum + JP Official)."""

    game_id = "blue_archive"
    display_name = "蔚蓝档案"
    aliases = ("蔚蓝档案", "ba", "碧蓝档案")
    supported_servers = ("cn", "global")
    icon_filename = "blue_archive.png"
    authoritative_code_sources = (BA_POCKETTACTICS_CODES_URL,)

    def __init__(
        self,
        client: httpx.AsyncClient,
        llm: LLMParser | None,
        now: datetime,
    ) -> None:
        super().__init__(client, llm, now)
        self._sem = asyncio.Semaphore(3)
        self._cn_cache: list[dict[str, Any]] | None = None
        self._en_cache: list[tuple[int, int, str, str]] | None = None
        self._en_error: Exception | None = None
        self._en_error_logged: bool = False
        self._jp_cache: tuple[dict[str, Any], list[tuple[str, str, str]]] | None = None

    async def _get_cn_news(self) -> list[dict[str, Any]]:
        if self._cn_cache is not None:
            return self._cn_cache
        seen_ids: set[int] = set()
        rows: list[dict[str, Any]] = []
        last_exc: Exception | None = None
        ok = 0
        for news_type in ("", "2"):
            try:
                data = await request_json(
                    self.client,
                    "GET",
                    BA_CN_NEWS_LIST_URL,
                    params={"pageIndex": 1, "pageNum": 15, "type": news_type},
                )
                ok += 1
                items = (data.get("data") or {}).get("rows") or []
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    nid = item.get("id")
                    if isinstance(nid, int) and nid not in seen_ids:
                        seen_ids.add(nid)
                        rows.append(item)
            except Exception as exc:
                last_exc = exc
                logger.warning("BA CN news list (type=%r) failed: %s", news_type, exc)
        if ok == 0 and last_exc is not None:
            raise last_exc
        self._cn_cache = rows
        return rows

    async def _get_en_threads(self) -> list[tuple[int, int, str, str]]:
        """Fetch relevant EN Nexon Forum threads as (board_id, thread_id, title, text)."""
        if self._en_cache is not None:
            return self._en_cache
        if self._en_error is not None:
            raise self._en_error

        candidates: list[tuple[int, int, str]] = []
        seen_tids: set[int] = set()
        ok_boards = 0
        last_exc: Exception | None = None

        for board_id in NEXON_BOARDS:
            try:
                data = await request_json(
                    self.client,
                    "GET",
                    NEXON_BOARD_URL.format(board_id=board_id),
                    params={
                        "alias": "bluearchive-en",
                        "pageNo": 1,
                        "paginationType": "PAGING",
                        "pageSize": 15,
                        "blockSize": 5,
                    },
                    headers=NEXON_HEADERS,
                )
                ok_boards += 1
                for th in data.get("threads") or []:
                    if not isinstance(th, dict):
                        continue
                    tid = th.get("threadId")
                    title = str(th.get("title") or "").strip()
                    if not tid or tid in seen_tids:
                        continue
                    if is_en_maintenance_title(title) or _EN_CODE_HINT_RE.search(title):
                        seen_tids.add(int(tid))
                        candidates.append((board_id, int(tid), title))
            except Exception as exc:
                last_exc = exc
                if is_http_status(exc, 403):
                    logger.debug(
                        "BA EN board %s returned 403, skipping remaining boards: %s",
                        board_id,
                        format_http_error(exc),
                    )
                    break
                logger.warning("BA EN board %s failed: %s", board_id, format_http_error(exc))

        if ok_boards == 0 and last_exc is not None:
            self._en_error = last_exc
            raise last_exc

        async def _load_thread(
            board_id: int, tid: int, title: str
        ) -> tuple[int, int, str, str] | None:
            async with self._sem:
                try:
                    detail = await request_json(
                        self.client,
                        "GET",
                        NEXON_THREAD_URL.format(thread_id=tid),
                        params={"alias": "bluearchive-en"},
                        headers=NEXON_HEADERS,
                    )
                except Exception as exc:
                    logger.debug("BA EN thread %s failed: %s", tid, exc)
                    return None
                text = strip_style_script_html(str(detail.get("content") or ""))
                return (board_id, tid, title, text)

        loaded = await asyncio.gather(
            *(_load_thread(b, t, ti) for b, t, ti in candidates[:8])
        )
        results = [item for item in loaded if item is not None]
        self._en_cache = results
        return results

    async def _get_jp_notices(self) -> tuple[dict[str, Any], list[tuple[str, str, str]]]:
        """Fetch BA JP notice index and relevant notice HTML texts."""
        if self._jp_cache is not None:
            return self._jp_cache

        index_data = await request_json(self.client, "GET", BA_JP_NOTICE_INDEX_URL)
        notice_items: list[dict[str, Any]] = []
        for key in ("Notices", "Events"):
            for item in index_data.get(key) or []:
                if isinstance(item, dict):
                    notice_items.append(item)

        async def _load_notice(item: dict[str, Any]) -> tuple[str, str, str] | None:
            title = str(item.get("Title") or "").strip()
            url = str(item.get("Url") or "").strip()
            if not url:
                return None
            if not (is_en_maintenance_title(title) or "イベント" in title or "コード" in title):
                return None
            async with self._sem:
                try:
                    raw_html = await request_text(self.client, "GET", url)
                except Exception as exc:
                    logger.debug("BA JP notice %s failed: %s", url, exc)
                    return None
                return (title, url, strip_style_script_html(raw_html))

        loaded = await asyncio.gather(*(_load_notice(it) for it in notice_items[:6]))
        pages = [p for p in loaded if p is not None]
        self._jp_cache = (index_data, pages)
        return self._jp_cache

    async def _fetch_cn_codes(self) -> list[RedeemCode]:
        rows = await self._get_cn_news()
        results: list[RedeemCode] = []
        for row in rows:
            title = str(row.get("title") or "").strip()
            text = strip_style_script_html(str(row.get("content") or ""))
            if not (is_code_related(title) or is_code_related(text)):
                continue
            filtered = "\n".join(ln for ln in text.splitlines() if not is_single_use_code_line(ln))
            candidates = [
                (code, reward or "", None)
                for code, reward in extract_codes(filtered)
                if is_valid_promo_code(code)
            ]
            if not candidates:
                continue
            url = BA_CN_NEWS_WEB_URL.format(nid=row.get("id"))
            channel = infer_channel(f"{title}\n{filtered}", default="")
            results.extend(
                await self.build_codes_from_text(
                    title=title,
                    text=filtered,
                    source_url=url,
                    server="cn",
                    channel=channel,
                    structured_codes=candidates,
                )
            )
        return results

    async def _fetch_en_codes(self) -> list[RedeemCode]:
        threads = await self._get_en_threads()
        results: list[RedeemCode] = []
        for board_id, tid, title, text in threads:
            if not (_EN_CODE_HINT_RE.search(title) or _EN_CODE_HINT_RE.search(text)):
                continue
            filtered = "\n".join(ln for ln in text.splitlines() if not is_single_use_code_line(ln))
            candidates = [
                (code, reward or "", None)
                for code, reward in extract_codes(filtered)
                if is_valid_promo_code(code)
            ]
            if not candidates:
                continue
            url = NEXON_WEB_URL.format(board_id=board_id, thread_id=tid)
            channel = infer_channel(f"{title}\n{filtered}", default="")
            results.extend(
                await self.build_codes_from_text(
                    title=title,
                    text=filtered,
                    source_url=url,
                    server="global",
                    channel=channel,
                    structured_codes=candidates,
                )
            )
        return results

    async def _fetch_jp_codes(self) -> list[RedeemCode]:
        _, pages = await self._get_jp_notices()
        results: list[RedeemCode] = []
        for title, url, text in pages:
            if not (
                _JP_CODE_HINT_RE.search(text)
                or _EN_CODE_HINT_RE.search(text)
                or is_code_related(text)
            ):
                continue
            filtered = "\n".join(
                ln for ln in text.splitlines() if not is_single_use_code_line(ln)
            )
            # Normalize Japanese code keywords so extract_codes() recognizes them
            normalized_for_extract = _JP_CODE_HINT_RE.sub("兑换码 ", filtered)
            candidates = [
                (code, reward or "", None)
                for code, reward in extract_codes(normalized_for_extract)
                if is_valid_promo_code(code)
            ]
            if not candidates:
                continue
            results.extend(
                await self.build_codes_from_text(
                    title=title,
                    text=filtered,
                    source_url=url,
                    server="global",
                    channel="日服",
                    tags=["日服"],
                    structured_codes=candidates,
                )
            )
        return results

    async def _fetch_pockettactics_codes(self) -> list[RedeemCode]:
        page_html = await request_text(self.client, "GET", BA_POCKETTACTICS_CODES_URL)
        results: list[RedeemCode] = []
        for code, reward, channel, tags, li_text in parse_pockettactics_codes(page_html):
            results.extend(
                await self.build_codes_from_text(
                    title="PocketTactics Blue Archive Codes",
                    text=li_text,
                    source_url=BA_POCKETTACTICS_CODES_URL,
                    server="global",
                    channel=channel,
                    tags=tags,
                    structured_codes=[(code, reward, None)],
                )
            )
        return results

    async def _fetch_cn_maintenance(self) -> list[MaintenanceInfo]:
        rows = await self._get_cn_news()
        results: list[MaintenanceInfo] = []
        for row in rows:
            title = str(row.get("title") or "").strip()
            if not is_maintenance_title(title):
                continue
            text = strip_style_script_html(str(row.get("content") or ""))
            url = BA_CN_NEWS_WEB_URL.format(nid=row.get("id"))
            info = await self.build_maintenance_from_text(
                title=title,
                text=text,
                source_url=url,
                server="cn",
            )
            if info is not None:
                results.append(info)
        return results

    async def _fetch_en_maintenance(self) -> list[MaintenanceInfo]:
        threads = await self._get_en_threads()
        results: list[MaintenanceInfo] = []
        for board_id, tid, title, text in threads:
            if not is_en_maintenance_title(title):
                continue
            if "maintenance" not in title.lower() and "maintenance" not in text[:600].lower():
                continue
            start, end = parse_english_maintenance_range(text, self.now, default_tz=UTC)
            if start is None:
                continue
            end_estimated = end is None
            if end is None:
                end = start + timedelta(hours=4)
            results.append(
                MaintenanceInfo(
                    game_id=self.game_id,
                    server="global",
                    version=None,
                    title=title,
                    start_time=start,
                    end_time=end,
                    end_time_estimated=end_estimated,
                    compensation=extract_en_compensation(text),
                    status=compute_maintenance_status(self.now, start, end),
                    source_url=NEXON_WEB_URL.format(board_id=board_id, thread_id=tid),
                    updated_at=self.now,
                )
            )
        return results

    async def _fetch_jp_maintenance(self) -> list[MaintenanceInfo]:
        index_data, pages = await self._get_jp_notices()
        results: list[MaintenanceInfo] = []

        # Prefer Maintenance notice HTML when available, enriched with Maintenance block
        jp_maint_block = index_data.get("Maintenance")
        block_start = (
            parse_iso_to_cn(jp_maint_block.get("StartDate"), default_tz=_UTC9)
            if isinstance(jp_maint_block, dict)
            else None
        )
        block_end = (
            parse_iso_to_cn(jp_maint_block.get("EndDate"), default_tz=_UTC9)
            if isinstance(jp_maint_block, dict)
            else None
        )

        matched_page = False
        for title, url, text in pages:
            if "メンテナンス" not in title:
                continue
            start, end = _parse_jp_maintenance_range(text)
            if start is None:
                start, end = block_start, block_end
            if start is None:
                continue
            matched_page = True
            end_estimated = end is None
            if end is None:
                end = start + timedelta(hours=6)
            results.append(
                MaintenanceInfo(
                    game_id=self.game_id,
                    server="global",
                    version=None,
                    title=f"[日服] {title}",
                    start_time=start,
                    end_time=end,
                    end_time_estimated=end_estimated,
                    compensation="",
                    status=compute_maintenance_status(self.now, start, end),
                    source_url=url,
                    updated_at=self.now,
                )
            )

        if not matched_page and block_start is not None:
            end = block_end or (block_start + timedelta(hours=6))
            block_title = str(jp_maint_block.get("Text") or "メンテナンス")
            results.append(
                MaintenanceInfo(
                    game_id=self.game_id,
                    server="global",
                    version=None,
                    title=f"[日服] {block_title}",
                    start_time=block_start,
                    end_time=end,
                    end_time_estimated=block_end is None,
                    compensation="",
                    status=compute_maintenance_status(self.now, block_start, end),
                    source_url=BA_JP_NOTICE_INDEX_URL,
                    updated_at=self.now,
                )
            )
        return results

    def _log_source_failure(
        self,
        kind: str,
        fetcher_name: str,
        *,
        is_en: bool,
        exc: Exception,
    ) -> None:
        summary = format_http_error(exc)
        if exc is self._en_error and self._en_error_logged:
            logger.debug(
                "Blue Archive %s source %s skipped (cached EN error): %s",
                kind,
                fetcher_name,
                summary,
            )
            return
        if exc is self._en_error:
            self._en_error_logged = True
        if is_en and is_http_status(exc, 403):
            logger.info(
                "Blue Archive EN source %s skipped (HTTP 403, region/WAF restricted): %s",
                fetcher_name,
                summary,
            )
            return
        logger.warning("Blue Archive %s source %s failed: %s", kind, fetcher_name, summary)

    async def fetch_codes(self) -> list[RedeemCode]:
        self.reset_authoritative_code_scopes()
        all_codes: list[RedeemCode] = []
        seen: set[tuple[str, str]] = set()
        succeeded = 0
        last_exc: Exception | None = None

        for fetcher in (
            self._fetch_cn_codes,
            self._fetch_en_codes,
            self._fetch_jp_codes,
            self._fetch_pockettactics_codes,
        ):
            try:
                for item in await fetcher():
                    key = (item.code, item.server)
                    if key not in seen:
                        seen.add(key)
                        all_codes.append(item)
                succeeded += 1
                if fetcher == self._fetch_pockettactics_codes:
                    self.mark_authoritative_code_scope(BA_POCKETTACTICS_CODES_URL, "global")
            except Exception as exc:
                last_exc = exc
                self._log_source_failure(
                    "code",
                    fetcher.__name__,
                    is_en=(fetcher in (self._fetch_en_codes, self._fetch_pockettactics_codes)),
                    exc=exc,
                )

        if succeeded == 0 and last_exc is not None:
            raise RuntimeError(f"All Blue Archive code sources failed: {last_exc}") from last_exc
        return all_codes

    async def fetch_maintenance(self) -> list[MaintenanceInfo]:
        all_maint: list[MaintenanceInfo] = []
        seen: set[tuple[str, datetime, str]] = set()
        succeeded = 0
        last_exc: Exception | None = None

        for fetcher in (
            self._fetch_cn_maintenance,
            self._fetch_en_maintenance,
            self._fetch_jp_maintenance,
        ):
            try:
                for item in await fetcher():
                    key = (item.server, item.start_time, item.title)
                    if key not in seen:
                        seen.add(key)
                        all_maint.append(item)
                succeeded += 1
            except Exception as exc:
                last_exc = exc
                self._log_source_failure(
                    "maintenance",
                    fetcher.__name__,
                    is_en=(fetcher == self._fetch_en_maintenance),
                    exc=exc,
                )

        if succeeded == 0 and last_exc is not None:
            raise RuntimeError(
                f"All Blue Archive maintenance sources failed: {last_exc}"
            ) from last_exc
        return all_maint
