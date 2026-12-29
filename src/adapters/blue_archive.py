from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

import httpx

from ..config import CN_TZ, get_code_ttl_days
from ..extractors import extract_codes, is_code_related, is_maintenance_title
from ..http_client import format_http_error, is_http_status, request_json
from ..logger import logger
from ..models import MaintenanceInfo, RedeemCode
from . import _gachafeed
from ._maintenance import build_english_maintenance
from ._web_utils import (
    _REGION_ONLY_RE,
    _parse_en_dt,
    _parse_tz_token,
    fetch_pockettactics_codes,
    infer_channel,
    is_en_maintenance_title,
    is_single_use_code_line,
    is_valid_promo_code,
    parse_english_maintenance_range,
    parse_iso_to_cn,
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
NEXON_WEB_URL = (
    "https://forum.nexon.com/bluearchive-en/board_view?board={board_id}&thread={thread_id}"
)
NEXON_HEADERS = {
    "Referer": "https://forum.nexon.com/bluearchive-en/main",
    "Origin": "https://forum.nexon.com",
    "Accept": "application/json, text/plain, */*",
}
_NEXON_EN_COMMUNITY = "314"
_NEXON_SPECIAL_BOARD = 3028
NEXON_BOARDS = (3217, 3218, 3219, _NEXON_SPECIAL_BOARD)

BA_JP_NOTICE_INDEX_URL = "https://prod-noticeindex.bluearchiveyostar.com/prod/index.json"
BA_JP_WEB_NEWS_URL = "https://api-web.bluearchive.jp/api/news/list"
BA_POCKETTACTICS_CODES_URL = "https://www.pockettactics.com/blue-archive/codes"

_UTC9 = timezone(timedelta(hours=9))
_EN_CODE_HINT_RE = re.compile(
    r"(?:coupon|redeem\s*code|gift\s*code|promo\s*code|livestream|special\s*program|"
    r"celebration gift|consolation gift|special (?:on-time )?gift)",
    re.IGNORECASE,
)
_EN_SPECIAL_NOTICE = re.compile(
    r"\bcoupon\b|\b(?:redeem|promo|gift)\s*code\b|\bsurprise[!.]?$", re.I
)
_EN_COUPON_END = re.compile(
    r"(?:coupon|redeem(?:able)?|valid)[^\n]{0,115}?"
    r"(?:until|expires?(?: on)?|valid through)\s+([^\n]{5,55}?)\s*"
    r"\((UTC(?:[+-]\d+)?)\)",
    re.IGNORECASE,
)
_EN_CODE_LABEL = re.compile(r"\bcoupon(?:\s+(?:code|number))?(?:\s*#\d+)?\s*:?\s*$", re.I)
_TABLE = re.compile(r"<table\b[^>]*>(.*?)</table>", re.I | re.S)
_REMOVED = re.compile(r"<(s|strike|del)\b[^>]*>.*?</\1\s*>", re.I | re.S)
_FOREIGN_ONLY = re.compile(
    r"\b(?:TW|Taiwan|JP|Japan|KR|Korea|CN|China)(?:\s+server)?[\s-]+only\b|"
    r"\bonly (?:in|for|on) (?:the )?(?:TW|Taiwan|JP|Japan|KR|Korea|CN|China)\b",
    re.I,
)
_JP_CODE_HINT_RE = re.compile(
    r"(?:シリアルコード|プレゼントコード|ギフトコード|特典コード|引き換えコード)",
)
_JP_DT_RANGE_RE = re.compile(
    r"(?P<y1>20\d{2})年(?P<m1>\d{1,2})月(?P<d1>\d{1,2})日"
    r"(?:\s*[（(][^）)]*[）)])?\s*(?P<h1>\d{1,2})[:：](?P<min1>\d{2})"
    r"\s*[～〜~\-–—]\s*"
    r"(?:(?:(?P<y2>20\d{2})年)?(?P<m2>\d{1,2})月(?P<d2>\d{1,2})日"
    r"(?:\s*[（(][^）)]*[）)])?\s*)?"
    r"(?P<h2>\d{1,2})[:：](?P<min2>\d{2})(?!\d)"
)
_JP_HEADING = re.compile(
    r"(メンテナンス|イベント|キャンペーン|ガチャ|報酬|配布|受取)(?:の|[▼【】\s])*$"
)
_JP_NO_OUTAGE = re.compile(
    r"メンテナンス(?:[^。！？\n]{0,12}中止|を伴わ(?:ない|ず)|なし|無し|不要|"
    r"(?:は|を)(?:実施しません|行いません|行わず|実施せず|ありません))"
)


@dataclass(frozen=True)
class _Thread:
    title: str
    url: str
    published: datetime
    html: str
    board_id: int | None = None


def _published_at(value: Any, default: datetime) -> datetime:
    """CN entries use milliseconds, while Nexon entries use seconds."""
    if not value:
        return default
    timestamp = int(value)
    return datetime.fromtimestamp(timestamp / 1000 if timestamp >= 10**12 else timestamp, tz=CN_TZ)


def _nexon_expiry(
    text: str, published: datetime, *, coupon_only: bool = False
) -> datetime | None:
    # Dates without a year are relative to the article, not today's scrape.
    for match in _EN_COUPON_END.finditer(text):
        if coupon_only and (
            not re.search(r"\b(?:coupon|redeem(?:able)?)\b", match[0], re.I)
            or re.search(r"\b(?:mail|inbox|login)\b", match[0], re.I)
        ):
            continue
        tz = _parse_tz_token(match[2], UTC)
        if tz is None:
            continue
        end = _parse_en_dt(match[1], tz, published)
        if end:
            return end.astimezone(CN_TZ)
    if coupon_only:
        return None
    if event := re.search(r"(?:Coupon|Event)\s+(?:Period|Schedule)\s*:?\s*([^\n]+)", text, re.I):
        _, end = parse_english_maintenance_range(event[1], published, default_tz=UTC)
        return end
    return None


def _nexon_table_codes(html: str) -> dict[str, str]:
    """Read only an explicitly labelled coupon column, never a random all-caps cell."""
    result: dict[str, str] = {}
    for table in _TABLE.findall(html):
        code_col = reward_col = None
        for row in re.findall(r"<tr\b[^>]*>(.*?)</tr>", table, re.I | re.S):
            cells = [
                " ".join(strip_style_script_html(cell).split())
                for cell in re.findall(r"<t[hd]\b[^>]*>(.*?)</t[hd]>", row, re.I | re.S)
            ]
            if not cells:
                continue
            if code_col is None:
                code_col = next((i for i, c in enumerate(cells) if _EN_CODE_LABEL.search(c)), None)
                reward_col = next(
                    (i for i, c in enumerate(cells) if re.fullmatch("rewards?", c, re.I)), None
                )
                continue
            if code_col >= len(cells) or _FOREIGN_ONLY.search(" ".join(cells)):
                continue
            code = cells[code_col]
            if not code.isupper() or not is_valid_promo_code(code):
                continue
            if is_single_use_code_line(" ".join(cells)):
                continue
            reward = cells[reward_col] if reward_col is not None and reward_col < len(cells) else ""
            result[code] = reward[:240]
    return result


def _nexon_gift(text: str) -> str:
    """One-column coupon announcements list the gift under a separate heading."""
    match = re.search(
        r"Event (?:Rewards?|Gifts?)\s*\n(.*?)(?:Coupon Instructions|Notes|\Z)", text, re.I | re.S
    )
    if not match:
        return ""
    rewards = [line.strip() for line in match[1].splitlines() if re.search(r"\s[x×]\s*\d", line)]
    return ", ".join(rewards)[:240]


def _parse_jp_maintenance_range(text: str) -> tuple[datetime | None, datetime | None]:
    m = _JP_DT_RANGE_RE.search(text)
    # An undated maintenance heading may be followed by a short event window.
    if not m or re.search(r"未定|イベント|開催期間|受取期間|配布期間", text[:m.start()]):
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
        if not m.group("y2") and start_jst.month == 12 and m2 == 1:
            y2 += 1
        end_jst = datetime(y2, m2, d2, int(m.group("h2")), int(m.group("min2")), tzinfo=_UTC9)
        # Only a bare end clock can imply the following day.
        if not m.group("m2") and end_jst < start_jst:
            end_jst += timedelta(days=1)
        if not timedelta(0) < end_jst - start_jst <= timedelta(days=1):
            return None, None
    except ValueError:
        return None, None
    return start_jst.astimezone(CN_TZ), end_jst.astimezone(CN_TZ)


def _jp_maintenance_window(text: str) -> tuple[datetime | None, datetime | None]:
    """Prefer a maintenance heading, retaining a bare 実施時間 on dedicated notices."""
    fallback = None
    for marker in re.finditer("実施時間", text):
        label = _JP_HEADING.search(text[max(0, marker.start() - 30):marker.start()])
        if label and label[1] != "メンテナンス":
            continue
        section = text[marker.end():marker.end() + 120]
        window = re.split(r"。|実施時間", section, maxsplit=1)[0]
        if label:
            return _parse_jp_maintenance_range(window)
        if fallback is None:
            fallback = window
    return _parse_jp_maintenance_range(fallback or "")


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
        self._cn_cache: list[dict[str, Any]] | None = None
        self._cn_issue = False
        self._en_cache: dict[int, list[tuple[int, int, str, datetime]]] = {}
        self._en_board_errors: dict[int, Exception] = {}
        self._en_partial_boards: set[int] = set()
        self._coupon_rows: list[tuple[int, int, str, datetime]] | None = None
        self._en_error: Exception | None = None
        self._logged_errors: list[Exception] = []
        self._jp_cache: tuple[dict[str, Any], list[_Thread]] | None = None
        self._jp_error: Exception | None = None
        self._jp_detail_error: Exception | None = None

    async def _get_cn_news(self) -> list[dict[str, Any]]:
        if self._cn_cache is not None:
            if self._cn_issue:
                self.note_issue("cn/公告列表")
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
                items = (data.get("data") or {}).get("rows")
                if not isinstance(items, list):
                    raise ValueError("蔚蓝档案国服公告列表结构缺失")
                ok += 1
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    nid = item.get("id")
                    if isinstance(nid, int) and nid not in seen_ids:
                        seen_ids.add(nid)
                        rows.append(item)
            except Exception as exc:
                last_exc = exc
                self._cn_issue = True
                self.note_issue("cn/公告列表")
                logger.warning(
                    "BA CN news list (type=%r) failed: %s", news_type, format_http_error(exc)
                )
        if ok == 0 and last_exc is not None:
            raise last_exc
        self._cn_cache = rows
        return rows

    async def _get_en_index(self, *, maintenance: bool) -> list[tuple[int, int, str, datetime]]:
        if self._en_error:
            raise self._en_error

        rows: dict[int, tuple[int, int, str, datetime]] = {}
        ok_boards = 0
        last_exc: Exception | None = None
        for board_id in NEXON_BOARDS:
            if maintenance and board_id == _NEXON_SPECIAL_BOARD:
                continue
            if board_id in self._en_board_errors:
                last_exc = self._en_board_errors[board_id]
                self.note_issue(f"global/Nexon-{board_id}")
                if is_http_status(last_exc, 403) or is_http_status(last_exc, 429):
                    break
                continue
            if board_id in self._en_cache:
                if board_id in self._en_partial_boards:
                    self.note_issue(f"global/Nexon-{board_id}")
                for row in self._en_cache[board_id]:
                    rows.setdefault(row[1], row)
                ok_boards += 1
                continue
            try:
                data = await request_json(
                    self.client,
                    "GET",
                    NEXON_BOARD_URL.format(board_id=board_id),
                    params={
                        "alias": "bluearchive-en",
                        "pageNo": 1,
                        "paginationType": "PAGING",
                        "pageSize": 50 if board_id in (3218, _NEXON_SPECIAL_BOARD) else 15,
                        "blockSize": 5,
                    },
                    headers=NEXON_HEADERS,
                )
                threads = data.get("threads")
                if not isinstance(threads, list):
                    raise ValueError("Nexon 公告列表结构缺失")
                board_rows = []
                for th in threads:
                    if not isinstance(th, dict) or th.get("isDelete"):
                        continue
                    if str(th.get("communityId", _NEXON_EN_COMMUNITY)) != _NEXON_EN_COMMUNITY:
                        continue
                    if str(th.get("boardId", board_id)) != str(board_id):
                        continue
                    if not str(th.get("threadId", "")).isdigit():
                        continue
                    tid = int(th["threadId"])
                    title = str(th.get("title") or "").strip()
                    if board_id == _NEXON_SPECIAL_BOARD and not th.get("createDate"):
                        continue
                    try:
                        published = _published_at(th.get("createDate"), self.now)
                    except (TypeError, ValueError, OverflowError, OSError):
                        self._en_partial_boards.add(board_id)
                        self.note_issue(f"global/Nexon-{board_id}")
                        continue
                    if board_id == _NEXON_SPECIAL_BOARD and published > self.now:
                        continue
                    if self.now - published <= timedelta(days=60):
                        row = (board_id, tid, title, published)
                        board_rows.append(row)
                        rows.setdefault(tid, row)
                self._en_cache[board_id] = board_rows
                ok_boards += 1
            except Exception as exc:
                last_exc = exc
                issue = f"global/Nexon-{board_id}"
                self.note_issue(issue)
                self._en_board_errors[board_id] = exc
                if is_http_status(exc, 403) or is_http_status(exc, 429):
                    if not ok_boards:
                        self._en_error = exc
                        raise
                    # A blocked board is not evidence that the earlier lists or
                    # their detail endpoint are unavailable. Keep their results.
                    self._log_source_failure("board", issue, exc=exc)
                    break
                logger.warning("BA EN board %s failed: %s", board_id, format_http_error(exc))

        if not ok_boards and last_exc:
            raise last_exc
        return list(rows.values())

    async def _coupon_index(self) -> list[tuple[int, int, str, datetime]]:
        """Recover public forum thread IDs only. The original Nexon body is mandatory."""
        feed = _gachafeed.game_feed(await _gachafeed.read_feed(self), self.game_id, self.now)
        news = feed.get("news")
        if not isinstance(news, list):
            raise ValueError("GachaFeed 缺少 Nexon 公告索引")
        found = {}
        current = False
        for item in news[:60]:
            if (
                not isinstance(item, dict) or item.get("game") != "bluearchive"
                or item.get("source") != "site-news"
            ):
                continue
            match = re.fullmatch(r"nexon:([1-9][0-9]{0,12})", str(item.get("id")))
            published = _gachafeed.timestamp(item.get("publishedAt"))
            if not match or not published:
                continue
            if not timedelta(0) <= self.now - published <= timedelta(days=30):
                continue
            tid = int(match[1])
            for board in NEXON_BOARDS:
                if item.get("url") != NEXON_WEB_URL.format(board_id=board, thread_id=tid):
                    continue
                current = True
                title = str(item.get("title") or "").strip()
                if len(title) <= 180 and _EN_SPECIAL_NOTICE.search(title):
                    found[tid] = (board, tid, title, published)
                break
        if not current:
            raise ValueError("GachaFeed 缺少可核实的近期 Nexon 英文公告")
        return sorted(found.values(), key=lambda row: row[3], reverse=True)

    async def _get_en_threads(self, *, maintenance: bool) -> list[_Thread]:
        """Budget coupons and maintenance separately, so patch notes cannot crowd out codes."""
        try:
            rows = await self._get_en_index(maintenance=maintenance)
        except Exception:
            if maintenance or self._en_error or not self._coupon_rows:
                raise
            rows = []
        recovered = set()
        if maintenance:
            chosen = [row for row in rows if is_en_maintenance_title(row[2])]
            chosen.sort(key=lambda row: "maintenance" not in row[2].lower())
        else:
            chosen = [
                row
                for row in rows
                if (
                    _EN_SPECIAL_NOTICE if row[0] == _NEXON_SPECIAL_BOARD else _EN_CODE_HINT_RE
                ).search(row[2])
            ]
            chosen.sort(key=lambda row: not _EN_SPECIAL_NOTICE.search(row[2]))
            # Never re-request a blocked board via a secondary listing.
            restricted = any(
                is_http_status(error, 403) or is_http_status(error, 429)
                for error in self._en_board_errors.values()
            )
            if self._coupon_rows and not restricted:
                indexed = {row[1] for row in rows}
                supplemental = [r for r in self._coupon_rows if r[1] not in indexed][:2]
                recovered = {r[1] for r in supplemental}
                chosen.extend(supplemental)
        results: list[_Thread] = []
        last_exc: Exception | None = None
        for board_id, tid, title, published in chosen[:6]:
            try:
                detail = await request_json(
                    self.client,
                    "GET",
                    NEXON_THREAD_URL.format(thread_id=tid),
                    params={"alias": "bluearchive-en"},
                    headers=NEXON_HEADERS,
                )
                if (
                    str(detail.get("threadId", tid)) != str(tid)
                    or str(detail.get("boardId", board_id)) != str(board_id)
                    or str(detail.get("communityId", _NEXON_EN_COMMUNITY)) != _NEXON_EN_COMMUNITY
                    or detail.get("isDelete")
                    or not isinstance(detail.get("content"), str)
                    or not detail["content"].strip()
                ):
                    raise ValueError("Nexon 帖子不匹配或正文缺失")
                if tid in recovered and (
                    not all(detail.get(k) for k in (
                        "threadId", "boardId", "communityId", "createDate",
                    ))
                    or detail.get("title") != title
                    or _published_at(detail["createDate"], self.now) != published
                ):
                    raise ValueError("Nexon 官方正文无法确认转载索引")
                url = NEXON_WEB_URL.format(board_id=board_id, thread_id=tid)
                # Updated notices often retain obsolete times inside <s>...</s>.
                html = _REMOVED.sub("", detail["content"])
                results.append(_Thread(title, url, published, html, board_id))
            except Exception as exc:
                last_exc = exc
                self.note_issue("global/Nexon-detail")
                if is_http_status(exc, 403) or is_http_status(exc, 429):
                    self._en_error = exc
                    if results:
                        self._log_source_failure("detail", "global/Nexon-detail", exc=exc)
                    break
                logger.debug("BA EN thread %s failed: %s", tid, format_http_error(exc))
        if chosen and not results and last_exc:
            raise last_exc
        return results

    async def _get_jp_notices(self) -> tuple[dict[str, Any], list[_Thread]]:
        """Share the notice index, including any usable maintenance block after detail failures."""
        if self._jp_error:
            raise self._jp_error
        if self._jp_cache is not None:
            if self._jp_detail_error:
                self.note_issue("global/日服详情")
            return self._jp_cache

        try:
            index_data = await request_json(self.client, "GET", BA_JP_NOTICE_INDEX_URL)
        except Exception as exc:
            if is_http_status(exc, 403):
                self._jp_error = exc
            raise
        if not isinstance(index_data, dict) or not (
            isinstance(index_data.get("Notices"), list)
            or isinstance(index_data.get("Events"), list)
            or isinstance(index_data.get("Maintenance"), dict)
        ):
            raise ValueError("蔚蓝档案日服公告列表结构缺失")

        candidates: dict[str, tuple[str, datetime]] = {}
        for key in ("Notices", "Events"):
            for item in index_data.get(key) or []:
                if not isinstance(item, dict):
                    continue
                title = str(item.get("Title") or "").strip()
                url = str(item.get("Url") or "").strip()
                if not url or not (
                    is_en_maintenance_title(title) or "イベント" in title or "コード" in title
                ):
                    continue
                published = parse_iso_to_cn(item.get("StartDate"), default_tz=_UTC9)
                candidates[url] = (title, published or self.now)

        pages: list[_Thread] = []
        for url, (title, published) in list(candidates.items())[:6]:
            try:
                raw_html = await request_text(self.client, "GET", url)
                if not raw_html.strip():
                    raise ValueError("蔚蓝档案日服公告正文缺失")
                pages.append(_Thread(title, url, published, raw_html))
            except Exception as exc:
                self._jp_detail_error = exc
                self._log_source_failure("detail", "global/日服详情", exc=exc)
                if is_http_status(exc, 403):
                    break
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
            try:
                published = _published_at(row.get("publishTime"), self.now)
            except (TypeError, ValueError, OverflowError, OSError):
                self.note_issue("cn/公告日期")
                continue
            codes = await self.build_codes_from_text(
                title=title,
                text=filtered,
                source_url=url,
                server="cn",
                channel=channel,
                published_at=published,
                official_post=bool(row.get("publishTime")),
                structured_codes=candidates,
            )
            results.extend(
                c
                for c in codes
                if c.expire_at or self.now - published <= timedelta(days=get_code_ttl_days())
            )
        return results

    async def _fetch_en_codes(self) -> list[RedeemCode]:
        threads = await self._get_en_threads(maintenance=False)
        results: list[RedeemCode] = []
        for thread in threads:
            # Closing a table can be the only boundary between a coupon and the prose.
            text = strip_style_script_html(re.sub(r"</table\s*>", "\n", thread.html, flags=re.I))
            if _FOREIGN_ONLY.search(thread.title) or not _EN_CODE_HINT_RE.search(text):
                continue
            prose = strip_style_script_html(_TABLE.sub("\n", thread.html))
            filtered = "\n".join(
                line
                for line in prose.splitlines()
                if not is_single_use_code_line(line) and not _FOREIGN_ONLY.search(line)
            )
            expiry = _nexon_expiry(text, thread.published)
            # Special notices also advertise login gifts. Only accept dated, explicitly
            # labelled coupon tables on this board, never capitalized words in the prose.
            special = thread.board_id == _NEXON_SPECIAL_BOARD
            if special and (not expiry or _REGION_ONLY_RE.search(f"{thread.title}\n{text}")):
                continue
            if not expiry and self.now - thread.published > timedelta(days=get_code_ttl_days()):
                continue
            rows = {} if _FOREIGN_ONLY.search(prose) else _nexon_table_codes(thread.html)
            if not special:
                plain = re.sub(r"\bcoupon\s+code\s*:", "Redeem code:", filtered, flags=re.I)
                for code, reward in extract_codes(plain):
                    if is_valid_promo_code(code):
                        rows.setdefault(code, reward or "")
            if not rows:
                continue
            if len(rows) == 1:
                code = next(iter(rows))
                rows[code] = rows[code] or _nexon_gift(text)
            results.extend(
                await self.build_codes_from_text(
                    title=thread.title,
                    text=text,
                    source_url=thread.url,
                    server="global",
                    published_at=thread.published,
                    # An event period or a missing createDate is insufficient to
                    # overturn a correction, as is a table with several different codes.
                    official_post=(
                        thread.published < self.now and len(rows) == 1 and expiry is not None
                        and expiry == _nexon_expiry(text, thread.published, coupon_only=True)
                    ),
                    channel=infer_channel(f"{thread.title}\n{filtered}", default=""),
                    structured_codes=[(code, reward, expiry) for code, reward in rows.items()],
                )
            )
        return results

    async def _fetch_jp_codes(self) -> list[RedeemCode]:
        _, pages = await self._get_jp_notices()
        results: list[RedeemCode] = []
        if self._jp_detail_error and not pages:
            raise self._jp_detail_error
        for page in pages:
            title, url, text = page.title, page.url, strip_style_script_html(page.html)
            if not (
                _JP_CODE_HINT_RE.search(text)
                or _EN_CODE_HINT_RE.search(text)
                or is_code_related(text)
            ):
                continue
            filtered = "\n".join(ln for ln in text.splitlines() if not is_single_use_code_line(ln))
            # Normalize Japanese code keywords so extract_codes() recognizes them
            normalized_for_extract = _JP_CODE_HINT_RE.sub("兑换码 ", filtered)
            candidates = [
                (code, reward or "", None)
                for code, reward in extract_codes(normalized_for_extract)
                if is_valid_promo_code(code)
            ]
            if not candidates:
                continue
            codes = await self.build_codes_from_text(
                title=title,
                text=filtered,
                source_url=url,
                server="global",
                channel="日服",
                tags=["日服"],
                published_at=page.published,
                structured_codes=candidates,
            )
            results.extend(
                c
                for c in codes
                if c.expire_at or self.now - page.published <= timedelta(days=get_code_ttl_days())
            )
        return results

    async def _fetch_pockettactics_codes(self) -> list[RedeemCode]:
        return await fetch_pockettactics_codes(self, BA_POCKETTACTICS_CODES_URL, "Blue Archive")

    async def _fetch_cn_maintenance(self) -> list[MaintenanceInfo]:
        rows = await self._get_cn_news()
        results: list[MaintenanceInfo] = []
        for row in rows:
            title = str(row.get("title") or "").strip()
            if "不停服" in title or not is_maintenance_title(title):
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
        threads = await self._get_en_threads(maintenance=True)
        results: list[MaintenanceInfo] = []
        seen: set[datetime] = set()
        for thread in threads:
            title = thread.title
            text = strip_style_script_html(thread.html)
            # Select the downtime explicitly, not a reward-claim or in-game event range.
            schedule = re.search(r"(?im)^\s*(?:1\.\s*)?(?:Date|Time)\s*:\s*([^\n]+)", text)
            reward = re.search(r"(?im)^\s*3\.\s*Rewards?:\s*([^\n]+)", text)
            info = build_english_maintenance(
                game_id=self.game_id, now=self.now, title=title, text=text, source_url=thread.url,
                default_tz=UTC, default_hours=4, published=thread.published,
                schedule=schedule[1] if schedule else None,
                fallback_reward=reward[1].strip()[:200] if reward else "",
            )
            if info and info.start_time not in seen:
                seen.add(info.start_time)
                results.append(info)
        return results

    async def _fetch_jp_maintenance(self) -> list[MaintenanceInfo]:
        index_data, pages = await self._get_jp_notices()
        results: list[MaintenanceInfo] = []

        # A separate structured block may describe a different window. Never attach
        # it to an undated page just because the page mentions maintenance.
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

        seen: set[datetime] = set()
        if self._jp_detail_error and not pages and block_start is None:
            raise self._jp_detail_error
        for page in pages:
            title, url, text = page.title, page.url, strip_style_script_html(page.html)
            if "メンテナンス" not in title:
                continue
            start, end = _jp_maintenance_window(text)
            if "中止" in title or _JP_NO_OUTAGE.search(f"{title}\n{text}"):
                if start is not None:
                    seen.add(start)
                continue
            if not start or not end or start in seen:
                continue
            seen.add(start)
            results.append(
                MaintenanceInfo(
                    game_id=self.game_id,
                    server="global",
                    version=None,
                    title=f"[日服] {title}",
                    start_time=start,
                    end_time=end,
                    end_time_estimated=False,
                    compensation="",
                    status=compute_maintenance_status(self.now, start, end),
                    source_url=url,
                    updated_at=self.now,
                )
            )

        if block_start is not None and block_start not in seen:
            end = block_end or (block_start + timedelta(hours=6))
            block_title = str(jp_maint_block.get("Text") or "メンテナンス")
            if (
                "中止" in block_title or _JP_NO_OUTAGE.search(block_title)
                or not timedelta(0) < end - block_start <= timedelta(days=1)
                or (jp_maint_block.get("EndDate") and block_end is None)
            ):
                return results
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

    async def _fetch_jp_web_maintenance(self) -> list[MaintenanceInfo]:
        """The in-game index retains one window. The public archive keeps older notices."""
        payload = await request_json(
            self.client,
            "GET",
            BA_JP_WEB_NEWS_URL,
            params={"typeId": 3, "pageNum": 16, "pageIndex": 1},
        )
        rows = (payload.get("data") or {}).get("rows")
        if not isinstance(rows, list):
            raise ValueError("日服维护公告列表结构缺失")
        results = []
        for row in rows:
            if not isinstance(row, dict) or str(row.get("typeId")) != "3":
                continue
            aid = str(row.get("id", ""))
            if not aid.isdigit() or not row.get("publishTime"):
                continue
            try:
                published = _published_at(row["publishTime"], self.now)
            except (TypeError, ValueError, OverflowError, OSError):
                self.note_issue("global/日服公告日期")
                continue
            if not timedelta(0) <= self.now - published <= timedelta(days=60):
                continue
            summary = str(row.get("summary", ""))
            if "メンテナンス" not in summary or "中止" in summary:
                continue
            text = strip_style_script_html(str(row.get("content") or ""))
            if _JP_NO_OUTAGE.search(f"{summary}\n{text}"):
                continue
            start, end = _jp_maintenance_window(text)
            if not start or not end or abs(start - published) > timedelta(days=14):
                continue
            if not timedelta(0) < end - start <= timedelta(days=1):
                continue
            results.append(
                MaintenanceInfo(
                    game_id=self.game_id,
                    server="global",
                    title=f"[日服] {summary}",
                    start_time=start,
                    end_time=end,
                    updated_at=self.now,
                    status=compute_maintenance_status(self.now, start, end),
                    source_url=f"https://bluearchive.jp/news/newsJump/{aid}",
                )
            )
        return results

    def _log_source_failure(
        self,
        kind: str,
        fetcher_name: str,
        *,
        exc: Exception,
    ) -> None:
        summary = format_http_error(exc)
        self.note_issue(fetcher_name.removeprefix("_fetch_"))
        if isinstance(exc, ValueError) and fetcher_name == "_fetch_pockettactics_codes":
            logger.debug("Blue Archive 忽略过旧或不完整的备源：%s", summary)
            return
        if any(exc is logged for logged in self._logged_errors):
            return
        self._logged_errors.append(exc)
        if is_http_status(exc, 403):
            logger.info(
                "Blue Archive source %s skipped (HTTP 403, region/WAF restricted): %s",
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

        self._coupon_rows = None
        try:
            self._coupon_rows = await self._coupon_index()
        except Exception as exc:
            _gachafeed.note_failure(self, exc)

        english_ok = False
        for fetcher in (
            self._fetch_cn_codes,
            self._fetch_en_codes,
            self._fetch_jp_codes,
            self._fetch_pockettactics_codes,
        ):
            if fetcher == self._fetch_pockettactics_codes and english_ok:
                continue
            try:
                items = await fetcher()
                if fetcher == self._fetch_en_codes:
                    english_ok = (
                        self._coupon_rows is not None and not self._en_board_errors
                        and not self._en_partial_boards
                        and "global/Nexon-detail" not in self.source_issues
                    )
                for item in items:
                    key = (item.code, item.server)
                    if key not in seen:
                        seen.add(key)
                        all_codes.append(item)
                succeeded += 1
                if fetcher == self._fetch_pockettactics_codes:
                    self.mark_authoritative_code_scope(
                        BA_POCKETTACTICS_CODES_URL, "global", codes=items
                    )
            except Exception as exc:
                last_exc = exc
                self._log_source_failure(
                    "code",
                    fetcher.__name__,
                    exc=exc,
                )

        if succeeded == 0 and last_exc is not None:
            raise RuntimeError(
                f"All Blue Archive code sources failed: {format_http_error(last_exc)}"
            ) from last_exc
        return all_codes

    async def fetch_maintenance(self) -> list[MaintenanceInfo]:
        all_maint: list[MaintenanceInfo] = []
        seen: set[tuple[str, datetime, bool]] = set()
        succeeded = 0
        last_exc: Exception | None = None

        for fetcher in (
            self._fetch_cn_maintenance,
            self._fetch_en_maintenance,
            self._fetch_jp_maintenance,
            self._fetch_jp_web_maintenance,
        ):
            try:
                for item in await fetcher():
                    key = (item.server, item.start_time, item.title.startswith("[日服]"))
                    if key not in seen:
                        seen.add(key)
                        all_maint.append(item)
                succeeded += 1
            except Exception as exc:
                last_exc = exc
                self._log_source_failure(
                    "maintenance",
                    fetcher.__name__,
                    exc=exc,
                )

        if succeeded == 0 and last_exc is not None:
            raise RuntimeError(
                f"All Blue Archive maintenance sources failed: {format_http_error(last_exc)}"
            ) from last_exc
        return all_maint
