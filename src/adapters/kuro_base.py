from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, ClassVar

import httpx

from ..config import CN_TZ, get_code_ttl_days, is_bilibili_enabled
from ..extractors import html_to_text, is_code_related, is_maintenance_title
from ..http_client import format_http_error, is_http_status, request_json
from ..logger import logger
from ..models import MaintenanceInfo, RedeemCode
from ._web_utils import infer_channel
from .base import BaseGameAdapter

if TYPE_CHECKING:
    from ..llm_parser import LLMParser

KUROBBS_EVENT_LIST_URL = "https://api.kurobbs.com/forum/companyEvent/findEventList"
KUROBBS_LIST_URL = "https://api.kurobbs.com/forum/list"
KUROBBS_DETAIL_URL = "https://api.kurobbs.com/forum/getPostDetail"
KUROBBS_HEADERS = {
    "source": "h5",
    "devCode": "game-pulse-radar-01",
    "version": "2.2.0",
    "Referer": "https://www.kurobbs.com/",
}


def _parse_menu_time(raw: str | None) -> datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return datetime.strptime(raw.strip(), "%Y-%m-%d %H:%M:%S").replace(tzinfo=CN_TZ)
    except ValueError:
        return None


_NO_DOWNTIME = re.compile(
    r"不停[服机機]|不[间間][断斷]|(?:无|無|毋|不)[需須须](?:要)?(?:停[服机機]|维护|維護)"
    r"|(?:no|without|non[- ]?stop)\s+(?:server\s+)?(?:maintenance|downtime|shutdown)"
    r"|will not (?:require|involve) (?:server )?(?:maintenance|downtime)|hotfix",
    re.I,
)


def _is_kuro_maintenance_title(title: str) -> bool:
    if _NO_DOWNTIME.search(title):
        return False
    return is_maintenance_title(title) or (
        "版本" in title and ("更新公告" in title or "更新維護" in title)
    )


def _has_kuro_outage(title: str, text: str) -> bool:
    context = f"{title}\n{text[:700]}"
    return not _NO_DOWNTIME.search(context) and bool(
        re.search(r"维护|維護|停[服机機]|maintenance|downtime", context, re.I)
    )


def _program_version(title: str) -> str | None:
    if re.search(r"前瞻|特别节目|版本直播", title):
        if m := re.search(r"(?<![\d.])(\d+\.\d+)(?![\d.])", title):
            return m[1]
    return None


def _post_timestamp(item: dict[str, Any]) -> float | None:
    try:
        ts = float(item.get("createTimestamp") or item.get("postTime"))
    except (TypeError, ValueError):
        return None
    return ts / 1000 if ts > 1e12 else ts


def _bbs_rows(payload: Any, key: str) -> list[dict[str, Any]]:
    data = payload.get("data") if isinstance(payload, dict) and payload.get("code") == 200 else None
    rows = data.get(key) if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise ValueError(f"库街区 {key} 列表结构缺失")
    valid = [
        row for row in rows if isinstance(row, dict) and row.get("postId") and row.get("postTitle")
    ]
    if rows and not valid:
        raise ValueError(f"库街区 {key} 未返回有效帖子")
    return valid


def _extract_kurobbs_text(detail: dict[str, Any]) -> str:
    blocks = detail.get("postContent")
    parts: list[str] = []
    if isinstance(blocks, list):
        for blk in blocks:
            if not isinstance(blk, dict):
                continue
            if blk.get("contentType") == 1 and blk.get("content"):
                parts.append(str(blk["content"]))
    if not parts and detail.get("postNewH5Content"):
        return html_to_text(str(detail["postNewH5Content"]))
    return "\n".join(parts)


class BaseKuroAdapter(BaseGameAdapter):
    """Shared adapter for Kuro Games (official CDN news JSON + KuroBBS official posts)."""

    game_id: ClassVar[str] = ""
    display_name: ClassVar[str] = ""

    article_menu_url: ClassVar[str] = ""
    article_detail_url: ClassVar[str] = ""
    article_web_url: ClassVar[str] = ""
    kurobbs_game_id: ClassVar[str] = ""
    kurobbs_forum_ids: ClassVar[tuple[str, ...]] = ()
    kurobbs_post_url: ClassVar[str] = ""
    kurobbs_official_uids: ClassVar[frozenset[str]] = frozenset()
    kurobbs_official_names: ClassVar[frozenset[str]] = frozenset()

    def __init__(
        self,
        client: httpx.AsyncClient,
        llm: LLMParser | None,
        now: datetime,
    ) -> None:
        super().__init__(client, llm, now)
        self._article_menu_cache: list[dict[str, Any]] | None = None
        self._kurobbs_posts_cache: list[dict[str, Any]] | None = None
        self._sem = asyncio.Semaphore(3)
        self._blocked: set[str] = set()
        self._list_issues: set[str] = set()

    async def _kuro_json(self, scope: str, method: str, url: str, **kwargs: Any) -> Any:
        if scope in self._blocked:
            raise ValueError(f"{scope} 本轮已跳过")
        try:
            return await request_json(self.client, method, url, **kwargs)
        except Exception as exc:
            if is_http_status(exc, 403) and scope not in self._blocked:
                self._blocked.add(scope)
                logger.info("[%s] %s 跳过：%s", self.game_id, scope, format_http_error(exc))
            raise

    async def _load_article_menu(self, url: str, scope: str) -> list[dict[str, Any]]:
        data = await self._kuro_json(scope, "GET", url)
        if not isinstance(data, list):
            raise ValueError("官网公告列表结构缺失")
        valid = [
            row
            for row in data
            if isinstance(row, dict)
            and str(row.get("articleId", "")).isdigit()
            and row.get("articleTitle")
        ]
        if data and not valid:
            raise ValueError("官网公告列表没有有效条目")
        if len(valid) < len(data):
            self._list_issues.add(f"{scope}列表")
            self.note_issue(f"{scope}列表")
        return sorted(
            valid,
            key=lambda x: str(x.get("startTime") or x.get("createTime") or ""),
            reverse=True,
        )

    async def _get_article_menu(self) -> list[dict[str, Any]]:
        if self._article_menu_cache is not None:
            self.source_issues.update(s for s in self._list_issues if s.startswith("cn/官网"))
            return self._article_menu_cache
        self._article_menu_cache = await self._load_article_menu(self.article_menu_url, "cn/官网")
        return self._article_menu_cache

    async def _get_kurobbs_official_posts(self) -> list[dict[str, Any]]:
        if self._kurobbs_posts_cache is not None:
            self.source_issues.update(s for s in self._list_issues if s.startswith("cn/库街区"))
            return self._kurobbs_posts_cache
        seen: set[str] = set()
        results: list[dict[str, Any]] = []
        ok_calls = 0
        last_exc: Exception | None = None

        # Primary: public companyEvent/findEventList (official posts only).
        try:
            event_resp = await self._kuro_json(
                "cn/库街区",
                "POST",
                KUROBBS_EVENT_LIST_URL,
                data={
                    "gameId": self.kurobbs_game_id,
                    "type": "1",
                    "pageIndex": "1",
                    "pageSize": "20",
                },
                headers=KUROBBS_HEADERS,
            )
            event_list = _bbs_rows(event_resp, "list")
            for item in event_list:
                if str(item.get("gameId", self.kurobbs_game_id)) != self.kurobbs_game_id:
                    continue
                pid = str(item["postId"]).strip()
                if not pid or pid in seen:
                    continue
                seen.add(pid)
                posted = item.get("firstPublishTime") or item.get("publishTime")
                results.append(
                    {
                        "postId": pid,
                        "postTitle": str(item["postTitle"]),
                        "_can_confirm_issue": bool(posted),
                        "createTimestamp": posted or item.get("shelveTime"),
                    }
                )
            ok_calls += 1
        except Exception as exc:
            last_exc = exc
            self._list_issues.add("cn/库街区活动列表")
            self.note_issue("cn/库街区活动列表")
            logger.debug("[%s] 库街区活动列表读取失败：%s", self.game_id, format_http_error(exc))

        # Fallback: public forum/list filtered by official UID/name.
        if not results:
            for fid in self.kurobbs_forum_ids:
                if "cn/库街区" in self._blocked:
                    break
                try:
                    resp = await self._kuro_json(
                        "cn/库街区",
                        "POST",
                        KUROBBS_LIST_URL,
                        data={
                            "forumId": fid,
                            "gameId": self.kurobbs_game_id,
                            "pageIndex": "1",
                            "pageSize": "20",
                            "searchType": "1",
                            "timeType": "0",
                        },
                        headers=KUROBBS_HEADERS,
                    )
                    posts = _bbs_rows(resp, "postList")
                except Exception as exc:
                    last_exc = exc
                    self._list_issues.add("cn/库街区板块列表")
                    self.note_issue("cn/库街区板块列表")
                    logger.debug(
                        "[%s] 库街区版块 %s 列表读取失败：%s",
                        self.game_id,
                        fid,
                        format_http_error(exc),
                    )
                    continue
                ok_calls += 1
                for post in posts:
                    pid = str(post["postId"]).strip()
                    uid = str(post.get("userId") or "")
                    uname = str(post.get("userName") or "")
                    if str(post.get("gameId", self.kurobbs_game_id)) != self.kurobbs_game_id:
                        continue
                    if not pid or pid in seen:
                        continue
                    if uid in self.kurobbs_official_uids or (
                        not uid and uname in self.kurobbs_official_names
                    ):
                        seen.add(pid)
                        results.append({**post, "_can_confirm_issue": bool(uid)})

        if ok_calls == 0:
            raise last_exc or RuntimeError("KuroBBS official post list failed")
        self._kurobbs_posts_cache = results
        return results

    async def _fetch_article_detail(
        self,
        aid: str,
        *,
        scope: str = "cn/官网",
        template: str | None = None,
    ) -> dict[str, Any] | None:
        async with self._sem:
            try:
                url = (template or self.article_detail_url).format(aid=aid)
                detail = await self._kuro_json(scope, "GET", url)
                if (
                    not isinstance(detail, dict)
                    or str(detail.get("articleId", aid)) != aid
                    or not isinstance(detail.get("articleContent"), str)
                    or not detail["articleContent"].strip()
                ):
                    raise ValueError("官网文章正文缺失或编号不匹配")
                return detail
            except Exception as exc:
                self.note_issue(f"{scope}详情")
                logger.debug(
                    "[%s] 官网文章 %s 读取失败：%s", self.game_id, aid, format_http_error(exc)
                )
                return None

    async def _fetch_kurobbs_detail(self, pid: str) -> dict[str, Any] | None:
        async with self._sem:
            try:
                payload = await self._kuro_json(
                    "cn/库街区",
                    "POST",
                    KUROBBS_DETAIL_URL,
                    data={"postId": pid, "isOnlyPublisher": "0", "showOrderType": "2"},
                    headers=KUROBBS_HEADERS,
                )
                if not isinstance(payload, dict) or payload.get("code") != 200:
                    raise ValueError("库街区帖子读取失败")
                detail = (payload.get("data") or {}).get("postDetail")
                if (
                    not isinstance(detail, dict)
                    or str(detail.get("postId", pid)) != pid
                    or str(detail.get("gameId", self.kurobbs_game_id)) != self.kurobbs_game_id
                    or not (detail.get("postContent") or detail.get("postNewH5Content"))
                ):
                    raise ValueError("库街区帖子正文缺失或编号不匹配")
                return detail
            except Exception as exc:
                self.note_issue("cn/库街区详情")
                logger.debug(
                    "[%s] 库街区帖子 %s 读取失败：%s", self.game_id, pid, format_http_error(exc)
                )
                return None

    async def _fetch_extra_codes(
        self,
        existing_cn_codes: list[RedeemCode],
    ) -> tuple[list[RedeemCode], int, Exception | None]:
        """Optional subclass hook for additional global/backup code sources."""
        return [], 0, None

    async def _fetch_extra_maintenance(
        self,
    ) -> tuple[list[MaintenanceInfo], int, Exception | None]:
        """Optional subclass hook for additional global maintenance sources."""
        return [], 0, None

    async def fetch_codes(self) -> list[RedeemCode]:
        self.reset_authoritative_code_scopes()
        cutoff_ts = (self.now - timedelta(days=30)).timestamp()
        undated_cutoff = (self.now - timedelta(days=get_code_ttl_days())).timestamp()
        codes_by_key: dict[tuple[str, str], RedeemCode] = {}
        source_success = 0
        last_exc: Exception | None = None

        # Source 1: Official CDN news articles
        try:
            menu = await self._get_article_menu()
            candidates: list[tuple[str, str]] = []
            article_times: dict[str, float] = {}
            for item in menu:
                title = str(item.get("articleTitle", ""))
                dt = _parse_menu_time(item.get("startTime") or item.get("createTime"))
                if dt is not None and dt.timestamp() < cutoff_ts:
                    continue
                if is_code_related(title):
                    aid = str(item.get("articleId", ""))
                    if aid:
                        candidates.append((aid, title))
                        if dt:
                            article_times[aid] = dt.timestamp()
                if len(candidates) >= 5:
                    break

            details = await asyncio.gather(
                *(self._fetch_article_detail(aid) for aid, _ in candidates)
            )

            for (aid, title), detail in zip(candidates, details, strict=True):
                if detail is None:
                    continue
                text = html_to_text(str(detail.get("articleContent", "")))
                parsed = await self.build_codes_from_text(
                    title=title,
                    text=text,
                    source_url=self.article_web_url.format(aid=aid),
                    official_post=True,
                    published_at=(
                        datetime.fromtimestamp(article_times[aid], CN_TZ)
                        if aid in article_times else None
                    ),
                    server="cn",
                    channel=infer_channel(title),
                )
                for c in parsed:
                    if (
                        c.expire_at is None
                        and article_times.get(aid, undated_cutoff) < undated_cutoff
                    ):
                        continue
                    codes_by_key.setdefault((c.code, c.server), c)
            if not candidates or any(d is not None for d in details):
                source_success += 1
            else:
                last_exc = RuntimeError("官网 CDN 兑换码文章详情全部获取失败")
        except Exception as exc:
            last_exc = exc
            self.note_issue("cn/官网")
            logger.debug("[%s] 官网 CDN 兑换码抓取失败：%s", self.game_id, format_http_error(exc))

        # Source 2: KuroBBS official posts
        try:
            posts = await self._get_kurobbs_official_posts()
            # A display name or just the time of shelving cannot lift a correction.
            verified_ids = {str(p["postId"]) for p in posts if p.get("_can_confirm_issue")}
            post_candidates: list[tuple[str, str]] = []
            post_times: dict[str, float] = {}
            for p in posts:
                pid = str(p.get("postId", ""))
                title = str(p.get("postTitle", ""))
                if (ts := _post_timestamp(p)) is not None:
                    if ts < cutoff_ts:
                        continue
                    post_times[pid] = ts
                if not (is_code_related(title) or "福利" in title or "直播" in title):
                    continue
                if pid:
                    post_candidates.append((pid, title))
                if len(post_candidates) >= 8:
                    break

            details = await asyncio.gather(
                *(self._fetch_kurobbs_detail(pid) for pid, _ in post_candidates)
            )

            selected: list[tuple[str, str, str]] = []
            for (pid, title), detail in zip(post_candidates, details, strict=True):
                if detail is not None:
                    selected.append((pid, title, _extract_kurobbs_text(detail)))

            for pid, title, text in selected:
                version = _program_version(title)
                others = [
                    body for other_id, subject, body in selected
                    if other_id != pid and version and _program_version(subject) == version
                ]
                parsed = await self.build_codes_from_text(
                    title=title,
                    text=text,
                    source_url=self.kurobbs_post_url.format(pid=pid),
                    server="cn",
                    channel=infer_channel(title),
                    extra_expiry_texts=others,
                    official_post=pid in verified_ids,
                    published_at=(
                        datetime.fromtimestamp(post_times[pid], CN_TZ)
                        if pid in post_times else None
                    ),
                )
                for c in parsed:
                    if c.expire_at is None and post_times.get(pid, undated_cutoff) < undated_cutoff:
                        continue
                    codes_by_key.setdefault((c.code, c.server), c)
            if not post_candidates or any(d is not None for d in details):
                source_success += 1
            else:
                last_exc = RuntimeError("库街区兑换码帖子详情全部获取失败")
        except Exception as exc:
            last_exc = exc
            self.note_issue("cn/库街区")
            logger.debug("[%s] 库街区兑换码抓取失败：%s", self.game_id, format_http_error(exc))

        # Source 3: Game-specific global / CN backup sources
        try:
            extra_codes, extra_ok, extra_exc = await self._fetch_extra_codes(
                [c for c in codes_by_key.values() if c.server == "cn"]
            )
        except Exception as exc:
            self.note_issue("补充兑换码")
            logger.warning("[%s] 补充兑换码抓取失败：%s", self.game_id, format_http_error(exc))
            extra_codes, extra_ok, extra_exc = [], 0, exc
        source_success += extra_ok
        if extra_exc is not None:
            last_exc = extra_exc
        for c in extra_codes:
            codes_by_key.setdefault((c.code, c.server), c)

        # Source 4: Optional Bilibili (disabled by default)
        if is_bilibili_enabled():
            logger.info(
                "[%s] ENABLE_BILIBILI=true，但当前适配器未启用 B 站风控接口，已跳过",
                self.game_id,
            )

        if source_success == 0:
            raise RuntimeError(
                f"[{self.game_id}] 所有兑换码数据源均抓取失败："
                f"{format_http_error(last_exc) if last_exc else ''}"
            ) from last_exc

        return list(codes_by_key.values())

    async def fetch_maintenance(self) -> list[MaintenanceInfo]:
        cutoff_ts = (self.now - timedelta(days=60)).timestamp()
        results: list[MaintenanceInfo] = []
        seen_keys: set[tuple[str, str]] = set()
        source_success = 0
        last_exc: Exception | None = None
        incomplete = True

        # Source 1: Official CDN news articles
        try:
            menu = await self._get_article_menu()
            candidates: list[tuple[str, str]] = []
            for item in menu:
                title = str(item.get("articleTitle", ""))
                dt = _parse_menu_time(item.get("startTime") or item.get("createTime"))
                if dt is not None and dt.timestamp() < cutoff_ts:
                    continue
                if _is_kuro_maintenance_title(title):
                    aid = str(item.get("articleId", ""))
                    if aid:
                        candidates.append((aid, title))
                if len(candidates) >= 3:
                    break

            details = await asyncio.gather(
                *(self._fetch_article_detail(aid) for aid, _ in candidates)
            )
            incomplete = any(detail is None for detail in details)

            for (aid, title), detail in zip(candidates, details, strict=True):
                if detail is None:
                    continue
                text = html_to_text(str(detail.get("articleContent", "")))
                if not _has_kuro_outage(title, text):
                    continue
                info = await self.build_maintenance_from_text(
                    title=title,
                    text=text,
                    source_url=self.article_web_url.format(aid=aid),
                )
                if info is None:
                    self.note_issue("cn/官网详情")
                    incomplete = True
                    continue
                key = (info.server, info.start_time.isoformat())
                if key not in seen_keys:
                    seen_keys.add(key)
                    results.append(info)
            if not candidates or any(d is not None for d in details):
                source_success += 1
            else:
                last_exc = RuntimeError("官网 CDN 维护文章详情全部获取失败")
        except Exception as exc:
            last_exc = exc
            incomplete = True
            self.note_issue("cn/官网")
            logger.debug("[%s] 官网 CDN 维护公告抓取失败：%s", self.game_id, format_http_error(exc))

        # Source 2: KuroBBS official posts backup
        if not results or incomplete:
            try:
                posts = await self._get_kurobbs_official_posts()
                maint_candidates: list[tuple[str, str]] = []
                for p in posts:
                    title = str(p.get("postTitle", ""))
                    ts = _post_timestamp(p)
                    if (ts is not None and ts < cutoff_ts) or not _is_kuro_maintenance_title(title):
                        continue
                    pid = str(p.get("postId", ""))
                    if pid:
                        maint_candidates.append((pid, title))
                    if len(maint_candidates) >= 3:
                        break

                details = await asyncio.gather(
                    *(self._fetch_kurobbs_detail(pid) for pid, _ in maint_candidates)
                )

                for (pid, title), detail in zip(maint_candidates, details, strict=True):
                    if detail is None:
                        continue
                    text = _extract_kurobbs_text(detail)
                    if not _has_kuro_outage(title, text):
                        continue
                    info = await self.build_maintenance_from_text(
                        title=title,
                        text=text,
                        source_url=self.kurobbs_post_url.format(pid=pid),
                    )
                    if info is None:
                        self.note_issue("cn/库街区详情")
                        continue
                    key = (info.server, info.start_time.isoformat())
                    if key not in seen_keys:
                        seen_keys.add(key)
                        results.append(info)
                if not maint_candidates or any(d is not None for d in details):
                    source_success += 1
                else:
                    last_exc = RuntimeError("库街区维护帖子详情全部获取失败")
            except Exception as exc:
                last_exc = exc
                self.note_issue("cn/库街区")
                logger.debug(
                    "[%s] 库街区维护公告抓取失败：%s", self.game_id, format_http_error(exc)
                )

        # Source 3: Game-specific global maintenance sources
        try:
            extra_maint, extra_ok, extra_exc = await self._fetch_extra_maintenance()
        except Exception as exc:
            self.note_issue("补充维护")
            logger.warning("[%s] 补充维护抓取失败：%s", self.game_id, format_http_error(exc))
            extra_maint, extra_ok, extra_exc = [], 0, exc
        source_success += extra_ok
        if extra_exc is not None:
            last_exc = extra_exc
        for info in extra_maint:
            key = (info.server, info.start_time.isoformat())
            if key not in seen_keys and not any(
                other.server == info.server and other.start_time == info.start_time
                for other in results
            ):
                seen_keys.add(key)
                results.append(info)

        if source_success == 0:
            raise RuntimeError(
                f"[{self.game_id}] 所有维护公告数据源均抓取失败："
                f"{format_http_error(last_exc) if last_exc else ''}"
            ) from last_exc

        return results
