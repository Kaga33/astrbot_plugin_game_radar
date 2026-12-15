from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, ClassVar

import httpx

from ..config import CN_TZ, is_bilibili_enabled
from ..extractors import html_to_text, is_code_related, is_maintenance_title
from ..http_client import request_json
from ..logger import logger
from ..models import MaintenanceInfo, RedeemCode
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
    if not raw:
        return None
    try:
        return datetime.strptime(raw.strip(), "%Y-%m-%d %H:%M:%S").replace(tzinfo=CN_TZ)
    except ValueError:
        return None


def _is_kuro_maintenance_title(title: str) -> bool:
    return is_maintenance_title(title) or (
        "版本" in title and ("更新公告" in title or "更新維護" in title)
    )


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

    async def _get_article_menu(self) -> list[dict[str, Any]]:
        if self._article_menu_cache is not None:
            return self._article_menu_cache
        data = await request_json(self.client, "GET", self.article_menu_url)
        if not isinstance(data, list):
            return []
        sorted_menu = sorted(
            data,
            key=lambda x: str(x.get("startTime") or x.get("createTime") or ""),
            reverse=True,
        )
        self._article_menu_cache = sorted_menu
        return sorted_menu

    async def _get_kurobbs_official_posts(self) -> list[dict[str, Any]]:
        if self._kurobbs_posts_cache is not None:
            return self._kurobbs_posts_cache
        seen: set[str] = set()
        results: list[dict[str, Any]] = []
        ok_calls = 0
        last_exc: Exception | None = None

        # Primary: public companyEvent/findEventList (no login required, official posts only)
        try:
            event_resp = await request_json(
                self.client,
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
            if isinstance(event_resp, dict) and event_resp.get("code") == 200:
                ok_calls += 1
                event_list = (event_resp.get("data") or {}).get("list") or []
                for item in event_list:
                    if not isinstance(item, dict):
                        continue
                    pid = str(item.get("postId", "")).strip()
                    if not pid or pid in seen:
                        continue
                    seen.add(pid)
                    results.append(
                        {
                            "postId": pid,
                            "postTitle": str(item.get("postTitle") or ""),
                            "createTimestamp": (
                                item.get("publishTime")
                                or item.get("firstPublishTime")
                                or item.get("shelveTime")
                            ),
                        }
                    )
            else:
                code_val = (
                    event_resp.get("code")
                    if isinstance(event_resp, dict)
                    else type(event_resp).__name__
                )
                last_exc = RuntimeError(f"KuroBBS findEventList bad response: {code_val}")
                logger.debug(
                    "[%s] 库街区 findEventList 返回异常（%s），回退 forum/list",
                    self.game_id,
                    code_val,
                )
        except Exception as exc:
            last_exc = exc
            logger.debug("[%s] 库街区 findEventList 失败，回退 forum/list：%s", self.game_id, exc)

        # Fallback: legacy forum/list filtered by official UID/name
        if not results:
            for fid in self.kurobbs_forum_ids:
                try:
                    resp = await request_json(
                        self.client,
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
                except Exception as exc:
                    last_exc = exc
                    logger.warning("[%s] 库街区版块 %s 列表获取失败：%s", self.game_id, fid, exc)
                    continue
                if not isinstance(resp, dict) or resp.get("code") != 200:
                    code_val = resp.get("code") if isinstance(resp, dict) else type(resp).__name__
                    last_exc = RuntimeError(f"KuroBBS forum {fid} bad response: {code_val}")
                    logger.warning(
                        "[%s] 库街区版块 %s 返回异常：%s", self.game_id, fid, code_val
                    )
                    continue
                ok_calls += 1
                posts = (resp.get("data") or {}).get("postList") or []
                for p in posts:
                    pid = str(p.get("postId", ""))
                    uid = str(p.get("userId", ""))
                    uname = str(p.get("userName", ""))
                    if not pid or pid in seen:
                        continue
                    if uid in self.kurobbs_official_uids or uname in self.kurobbs_official_names:
                        seen.add(pid)
                        results.append(p)

        if ok_calls == 0:
            raise last_exc or RuntimeError("KuroBBS official post list failed")
        self._kurobbs_posts_cache = results
        return results

    async def _fetch_article_detail(self, aid: str) -> dict[str, Any] | None:
        async with self._sem:
            try:
                detail = await request_json(
                    self.client, "GET", self.article_detail_url.format(aid=aid)
                )
                return detail if isinstance(detail, dict) else None
            except Exception as exc:
                logger.warning("[%s] 官网文章 %s 详情获取失败：%s", self.game_id, aid, exc)
                return None

    async def _fetch_kurobbs_detail(self, pid: str) -> dict[str, Any] | None:
        async with self._sem:
            try:
                det_resp = await request_json(
                    self.client,
                    "POST",
                    KUROBBS_DETAIL_URL,
                    data={"postId": pid, "isOnlyPublisher": "0", "showOrderType": "2"},
                    headers=KUROBBS_HEADERS,
                )
                detail = (
                    (det_resp.get("data") or {}).get("postDetail")
                    if isinstance(det_resp, dict)
                    else None
                )
                return detail if isinstance(detail, dict) else None
            except Exception as exc:
                logger.warning("[%s] 库街区帖子 %s 详情获取失败：%s", self.game_id, pid, exc)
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
        codes_by_key: dict[tuple[str, str], RedeemCode] = {}
        source_success = 0
        last_exc: Exception | None = None

        # Source 1: Official CDN news articles
        try:
            menu = await self._get_article_menu()
            candidates: list[tuple[str, str]] = []
            for item in menu:
                title = str(item.get("articleTitle", ""))
                dt = _parse_menu_time(item.get("startTime") or item.get("createTime"))
                if dt is not None and dt.timestamp() < cutoff_ts:
                    continue
                if is_code_related(title):
                    aid = str(item.get("articleId", ""))
                    if aid:
                        candidates.append((aid, title))
                if len(candidates) >= 5:
                    break

            details = await asyncio.gather(
                *(self._fetch_article_detail(aid) for aid, _ in candidates)
            )
            if not candidates or any(d is not None for d in details):
                source_success += 1
            else:
                last_exc = RuntimeError("官网 CDN 兑换码文章详情全部获取失败")

            for (aid, title), detail in zip(candidates, details, strict=True):
                if detail is None:
                    continue
                text = html_to_text(str(detail.get("articleContent", "")))
                parsed = await self.build_codes_from_text(
                    title=title,
                    text=text,
                    source_url=self.article_web_url.format(aid=aid),
                    server="cn",
                )
                for c in parsed:
                    codes_by_key.setdefault((c.code, c.server), c)
        except Exception as exc:
            last_exc = exc
            logger.warning("[%s] 官网 CDN 兑换码抓取失败：%s", self.game_id, exc)

        # Source 2: KuroBBS official posts
        try:
            posts = await self._get_kurobbs_official_posts()
            post_candidates: list[tuple[str, str]] = []
            for p in posts:
                pid = str(p.get("postId", ""))
                title = str(p.get("postTitle", ""))
                ts_ms = p.get("createTimestamp") or p.get("postTime")
                if ts_ms:
                    try:
                        ts = float(ts_ms)
                        if ts > 1e12:
                            ts /= 1000.0
                        if ts < cutoff_ts:
                            continue
                    except (TypeError, ValueError):
                        pass
                if not (is_code_related(title) or "福利" in title or "直播" in title):
                    continue
                if pid:
                    post_candidates.append((pid, title))
                if len(post_candidates) >= 8:
                    break

            details = await asyncio.gather(
                *(self._fetch_kurobbs_detail(pid) for pid, _ in post_candidates)
            )
            if not post_candidates or any(d is not None for d in details):
                source_success += 1
            else:
                last_exc = RuntimeError("库街区兑换码帖子详情全部获取失败")

            selected: list[tuple[str, str, str]] = []
            for (pid, title), detail in zip(post_candidates, details, strict=True):
                if detail is not None:
                    selected.append((pid, title, _extract_kurobbs_text(detail)))

            all_texts = [t for _, _, t in selected]
            for idx, (pid, title, text) in enumerate(selected):
                others = [t for j, t in enumerate(all_texts) if j != idx]
                parsed = await self.build_codes_from_text(
                    title=title,
                    text=text,
                    source_url=self.kurobbs_post_url.format(pid=pid),
                    server="cn",
                    extra_expiry_texts=others,
                )
                for c in parsed:
                    codes_by_key.setdefault((c.code, c.server), c)
        except Exception as exc:
            last_exc = exc
            logger.warning("[%s] 库街区兑换码抓取失败：%s", self.game_id, exc)

        # Source 3: Game-specific global / CN backup sources
        extra_codes, extra_ok, extra_exc = await self._fetch_extra_codes(
            [c for c in codes_by_key.values() if c.server == "cn"]
        )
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
                f"[{self.game_id}] 所有兑换码数据源均抓取失败：{last_exc}"
            ) from last_exc

        return list(codes_by_key.values())

    async def fetch_maintenance(self) -> list[MaintenanceInfo]:
        cutoff_ts = (self.now - timedelta(days=60)).timestamp()
        results: list[MaintenanceInfo] = []
        seen_keys: set[tuple[str, str]] = set()
        source_success = 0
        last_exc: Exception | None = None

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
            if not candidates or any(d is not None for d in details):
                source_success += 1
            else:
                last_exc = RuntimeError("官网 CDN 维护文章详情全部获取失败")

            for (aid, title), detail in zip(candidates, details, strict=True):
                if detail is None:
                    continue
                text = html_to_text(str(detail.get("articleContent", "")))
                info = await self.build_maintenance_from_text(
                    title=title,
                    text=text,
                    source_url=self.article_web_url.format(aid=aid),
                )
                if info is not None:
                    key = (info.server, info.version or info.start_time.isoformat())
                    if key not in seen_keys:
                        seen_keys.add(key)
                        results.append(info)
        except Exception as exc:
            last_exc = exc
            logger.warning("[%s] 官网 CDN 维护公告抓取失败：%s", self.game_id, exc)

        # Source 2: KuroBBS official posts backup
        if not results:
            try:
                posts = await self._get_kurobbs_official_posts()
                maint_candidates: list[tuple[str, str]] = []
                for p in posts:
                    title = str(p.get("postTitle", ""))
                    if not _is_kuro_maintenance_title(title):
                        continue
                    pid = str(p.get("postId", ""))
                    if pid:
                        maint_candidates.append((pid, title))
                    if len(maint_candidates) >= 3:
                        break

                details = await asyncio.gather(
                    *(self._fetch_kurobbs_detail(pid) for pid, _ in maint_candidates)
                )
                if not maint_candidates or any(d is not None for d in details):
                    source_success += 1
                else:
                    last_exc = RuntimeError("库街区维护帖子详情全部获取失败")

                for (pid, title), detail in zip(maint_candidates, details, strict=True):
                    if detail is None:
                        continue
                    text = _extract_kurobbs_text(detail)
                    info = await self.build_maintenance_from_text(
                        title=title,
                        text=text,
                        source_url=self.kurobbs_post_url.format(pid=pid),
                    )
                    if info is not None:
                        key = (info.server, info.version or info.start_time.isoformat())
                        if key not in seen_keys:
                            seen_keys.add(key)
                            results.append(info)
            except Exception as exc:
                last_exc = exc
                logger.warning("[%s] 库街区维护公告抓取失败：%s", self.game_id, exc)

        # Source 3: Game-specific global maintenance sources
        extra_maint, extra_ok, extra_exc = await self._fetch_extra_maintenance()
        source_success += extra_ok
        if extra_exc is not None:
            last_exc = extra_exc
        for info in extra_maint:
            key = (info.server, info.version or info.start_time.isoformat())
            if key not in seen_keys:
                seen_keys.add(key)
                results.append(info)

        if source_success == 0:
            raise RuntimeError(
                f"[{self.game_id}] 所有维护公告数据源均抓取失败：{last_exc}"
            ) from last_exc

        return results
