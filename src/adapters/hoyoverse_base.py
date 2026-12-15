from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, ClassVar

import httpx

from ..extractors import html_to_text, is_code_related, is_maintenance_title
from ..http_client import format_http_error, is_http_status, request_json
from ..logger import logger
from ..models import MaintenanceInfo, RedeemCode
from ._web_utils import fetch_prydwen_codes
from .base import BaseGameAdapter

if TYPE_CHECKING:
    from ..llm_parser import LLMParser

MIYOUSHE_NEWS_URL = "https://bbs-api.miyoushe.com/painter/wapi/getNewsList"
MIYOUSHE_USER_POST_URL = "https://bbs-api.miyoushe.com/post/wapi/userPost"
MIYOUSHE_POST_FULL_URL = "https://bbs-api.miyoushe.com/post/wapi/getPostFull"
MIYOUSHE_POST_WEB_URL = "https://www.miyoushe.com/{slug}/article/{pid}"
MIYOUSHE_HEADERS = {
    "Referer": "https://www.miyoushe.com/",
    "Origin": "https://www.miyoushe.com",
}

MIYOLIVE_INDEX_URL = "https://api-takumi.mihoyo.com/event/miyolive/index"
MIYOLIVE_REFRESH_URL = "https://api-takumi-static.mihoyo.com/event/miyolive/refreshCode"
MIYOLIVE_WEB_URL = "https://webstatic.mihoyo.com/bbs/event/live/index.html?act_id={act_id}"

HOYOLAB_NEWS_URL = "https://bbs-api-os.hoyolab.com/community/post/wapi/getNewsList"
HOYOLAB_POST_FULL_URL = "https://bbs-api-os.hoyolab.com/community/post/wapi/getPostFull"
HOYOLAB_POST_WEB_URL = "https://www.hoyolab.com/article/{pid}"
HOYOLAB_HEADERS = {
    "x-rpc-language": "zh-cn",
    "Referer": "https://www.hoyolab.com/",
    "Origin": "https://www.hoyolab.com",
}

_ACT_ID_RE = re.compile(r"act_id=([A-Za-z0-9]+)")
_PATCH_NOTES_BODY_RE = re.compile(r"\n(?:【版本全新内容】|〓本次更新内容〓|▌版本全新内容)")


def _is_hoyoverse_maintenance_title(title: str) -> bool:
    if any(cloud in title for cloud in ("云•", "云·", "《云")):
        return False
    return (
        is_maintenance_title(title)
        or ("版本" in title and "更新公告" in title)
        or ("版本更新说明" in title)
    )


def _trim_maintenance_patch_notes(text: str) -> str:
    """Keep the maintenance schedule/compensation header before long patch notes."""
    if m := _PATCH_NOTES_BODY_RE.search(text):
        prefix = text[: m.start()]
        if "更新时间" in prefix or "更新开始时间" in prefix:
            return prefix
    return text


def _extract_post_text(post: dict[str, Any]) -> str:
    parts: list[str] = []
    raw_content = str(post.get("content") or "").strip()
    if raw_content and raw_content not in {"zh-cn", "en-us"}:
        parts.append(html_to_text(raw_content))

    structured = post.get("structured_content")
    if isinstance(structured, str) and structured.strip().startswith("["):
        try:
            ops = json.loads(structured)
            buf: list[str] = []
            for op in ops:
                if isinstance(op, dict) and isinstance(op.get("insert"), str):
                    buf.append(op["insert"])
            st_text = "".join(buf).strip()
            if st_text and st_text not in "\n".join(parts):
                parts.append(st_text)
        except ValueError:
            pass
    return "\n".join(p for p in parts if p).strip()


class BaseHoyoverseAdapter(BaseGameAdapter):
    """Shared adapter for HoYoverse games (in-game announcements, Miyoushe, miyolive, HoYoLAB)."""

    game_id: ClassVar[str] = ""
    display_name: ClassVar[str] = ""

    ann_content_url: ClassVar[str] = ""
    ann_params: ClassVar[dict[str, str]] = {}
    official_site_url: ClassVar[str] = ""
    miyoushe_gids: ClassVar[str] = ""
    miyoushe_official_uid: ClassVar[str] = ""
    miyoushe_board_slug: ClassVar[str] = ""
    hoyolab_gids: ClassVar[str] = ""
    prydwen_codes_url: ClassVar[str] = ""
    livestream_default_title: ClassVar[str] = "前瞻特别节目"

    def __init__(
        self,
        client: httpx.AsyncClient,
        llm: LLMParser | None,
        now: datetime,
    ) -> None:
        super().__init__(client, llm, now)
        self._miyoushe_news_cache: dict[int, list[dict[str, Any]]] = {}
        self._sem = asyncio.Semaphore(3)

    async def _get_miyoushe_news(self, news_type: int) -> list[dict[str, Any]]:
        if news_type in self._miyoushe_news_cache:
            return self._miyoushe_news_cache[news_type]
        resp = await request_json(
            self.client,
            "GET",
            MIYOUSHE_NEWS_URL,
            params={"gids": self.miyoushe_gids, "page_size": "20", "type": str(news_type)},
            headers=MIYOUSHE_HEADERS,
        )
        items = (resp.get("data") or {}).get("list") or [] if isinstance(resp, dict) else []
        self._miyoushe_news_cache[news_type] = items
        return items

    async def _collect_miyoushe_posts(self) -> list[dict[str, Any]]:
        """Collect recent CN official posts from userPost and painter getNewsList."""
        cutoff_ts = (self.now - timedelta(days=30)).timestamp()
        posts_by_id: dict[str, dict[str, Any]] = {}
        ok_calls = 0
        last_exc: Exception | None = None

        try:
            resp = await request_json(
                self.client,
                "GET",
                MIYOUSHE_USER_POST_URL,
                params={"uid": self.miyoushe_official_uid, "size": "20"},
                headers=MIYOUSHE_HEADERS,
            )
            ok_calls += 1
            for item in (resp.get("data") or {}).get("list") or []:
                post = item.get("post") or {}
                pid = str(post.get("post_id", ""))
                created = float(post.get("created_at") or 0)
                if pid and (created == 0 or created >= cutoff_ts):
                    posts_by_id[pid] = post
        except Exception as exc:
            last_exc = exc
            logger.warning("[%s] 米游社官号动态获取失败：%s", self.game_id, exc)

        for news_type in (1, 2, 3):
            try:
                items = await self._get_miyoushe_news(news_type)
                ok_calls += 1
                for item in items:
                    post = item.get("post") or {}
                    pid = str(post.get("post_id", ""))
                    created = float(post.get("created_at") or 0)
                    if pid and pid not in posts_by_id and (created == 0 or created >= cutoff_ts):
                        posts_by_id[pid] = post
            except Exception as exc:
                last_exc = exc
                logger.warning(
                    "[%s] 米游社资讯 type=%d 获取失败：%s", self.game_id, news_type, exc
                )

        if ok_calls == 0:
            raise last_exc or RuntimeError("Miyoushe post list failed")

        return list(posts_by_id.values())

    async def _fetch_miyoushe_post_detail(
        self, p: dict[str, Any]
    ) -> tuple[str, str, str, str, str | None]:
        pid = str(p.get("post_id", ""))
        subj = str(p.get("subject", ""))
        raw_dump = json.dumps(p, ensure_ascii=False)
        found_act_id = m.group(1) if (m := _ACT_ID_RE.search(raw_dump)) else None

        async with self._sem:
            try:
                full_resp = await request_json(
                    self.client,
                    "GET",
                    MIYOUSHE_POST_FULL_URL,
                    params={"post_id": pid},
                    headers=MIYOUSHE_HEADERS,
                )
                full_post = ((full_resp.get("data") or {}).get("post") or {}).get("post") or p
                if found_act_id is None:
                    full_raw = json.dumps(full_resp, ensure_ascii=False)
                    if m := _ACT_ID_RE.search(full_raw):
                        found_act_id = m.group(1)
                text = _extract_post_text(full_post)
            except Exception as exc:
                logger.warning("[%s] 获取米游社帖子 %s 详情失败：%s", self.game_id, pid, exc)
                text = _extract_post_text(p)

        url = MIYOUSHE_POST_WEB_URL.format(slug=self.miyoushe_board_slug, pid=pid)
        return pid, subj, text, url, found_act_id

    async def _fetch_hoyolab_post_detail(self, p: dict[str, Any]) -> tuple[str, str, str]:
        pid = str(p.get("post_id", ""))
        subj = str(p.get("subject", ""))
        async with self._sem:
            try:
                full_resp = await request_json(
                    self.client,
                    "GET",
                    HOYOLAB_POST_FULL_URL,
                    params={"post_id": pid},
                    headers=HOYOLAB_HEADERS,
                )
                full_post = ((full_resp.get("data") or {}).get("post") or {}).get("post") or p
                text = _extract_post_text(full_post)
            except Exception as exc:
                logger.warning("[%s] 获取 HoYoLAB 帖子 %s 详情失败：%s", self.game_id, pid, exc)
                text = _extract_post_text(p)
        return pid, subj, text

    async def fetch_codes(self) -> list[RedeemCode]:
        self.reset_authoritative_code_scopes()
        codes_by_key: dict[str, RedeemCode] = {}
        source_success = 0
        last_exc: Exception | None = None

        # Source 1 (CN): Miyoushe posts + miyolive structured endpoint
        try:
            posts = await self._collect_miyoushe_posts()
            source_success += 1
            candidates = [
                p
                for p in posts
                if is_code_related(str(p.get("subject", "")))
                or any(
                    kw in str(p.get("subject", ""))
                    for kw in ("福利", "兑换", "情报总览")
                )
            ][:10]

            detail_results = await asyncio.gather(
                *(self._fetch_miyoushe_post_detail(p) for p in candidates)
            )
            fetched_posts: list[tuple[str, str, str, str]] = []
            act_id: str | None = None
            for pid, subj, text, url, hit_act_id in detail_results:
                if act_id is None and hit_act_id is not None:
                    act_id = hit_act_id
                fetched_posts.append((pid, subj, text, url))

            related_texts = [t for _, _, t, _ in fetched_posts if t]

            # 1a: Structured miyolive livestream codes if act_id discovered
            if act_id:
                try:
                    idx = await request_json(
                        self.client,
                        "GET",
                        MIYOLIVE_INDEX_URL,
                        headers={"x-rpc-act_id": act_id},
                    )
                    live = (idx.get("data") or {}).get("live") or {}
                    code_ver = live.get("code_ver")
                    live_title = str(live.get("title") or self.livestream_default_title)
                    if code_ver:
                        rc = await request_json(
                            self.client,
                            "GET",
                            MIYOLIVE_REFRESH_URL,
                            params={"version": code_ver, "time": str(int(self.now.timestamp()))},
                            headers={"x-rpc-act_id": act_id},
                        )
                        code_list = (rc.get("data") or {}).get("code_list") or []
                        structured: list[tuple[str, str, None]] = []
                        for entry in code_list:
                            c = str(entry.get("code") or "").strip().upper()
                            if not c:
                                continue
                            rewards = html_to_text(str(entry.get("title") or ""))
                            structured.append((c, rewards, None))

                        if structured:
                            parsed = await self.build_codes_from_text(
                                title=live_title,
                                text="",
                                source_url=MIYOLIVE_WEB_URL.format(act_id=act_id),
                                server="cn",
                                channel="前瞻直播",
                                extra_expiry_texts=related_texts,
                                structured_codes=structured,
                            )
                            for item in parsed:
                                codes_by_key.setdefault(item.code, item)
                except Exception as exc:
                    logger.warning(
                        "[%s] miyolive 直播兑换码接口失败（act_id=%s）：%s",
                        self.game_id,
                        act_id,
                        exc,
                    )

            # 1b: Regex + 4-layer extraction on CN posts
            for idx, (_pid, subj, text, url) in enumerate(fetched_posts):
                others = [t for j, t in enumerate(related_texts) if j != idx]
                parsed = await self.build_codes_from_text(
                    title=subj,
                    text=text,
                    source_url=url,
                    server="cn",
                    extra_expiry_texts=others,
                )
                for item in parsed:
                    codes_by_key.setdefault(item.code, item)
        except Exception as exc:
            last_exc = exc
            logger.warning("[%s] 国服兑换码抓取失败：%s", self.game_id, exc)

        # Source 2 (Global): HoYoLAB news list
        try:
            cutoff_ts = (self.now - timedelta(days=30)).timestamp()
            gl_posts: dict[str, dict[str, Any]] = {}
            gl_ok = 0
            gl_exc: Exception | None = None
            for news_type in (1, 2, 3):
                try:
                    resp = await request_json(
                        self.client,
                        "GET",
                        HOYOLAB_NEWS_URL,
                        params={
                            "gids": self.hoyolab_gids,
                            "page_size": "20",
                            "type": str(news_type),
                        },
                        headers=HOYOLAB_HEADERS,
                    )
                    gl_ok += 1
                    for item in (resp.get("data") or {}).get("list") or []:
                        post = item.get("post") or {}
                        pid = str(post.get("post_id", ""))
                        created = float(post.get("created_at") or 0)
                        subj = str(post.get("subject", ""))
                        subj_lower = subj.lower()
                        if (
                            pid
                            and (created == 0 or created >= cutoff_ts)
                            and (
                                is_code_related(subj)
                                or "福利" in subj
                                or "redeem" in subj_lower
                                or "special program" in subj_lower
                            )
                        ):
                            gl_posts[pid] = post
                except Exception as exc:
                    gl_exc = exc
                    if is_http_status(exc, 403):
                        logger.debug(
                            "[%s] HoYoLAB 资讯 type=%d 返回 403，跳过其余分类：%s",
                            self.game_id,
                            news_type,
                            format_http_error(exc),
                        )
                        break
                    logger.warning(
                        "[%s] HoYoLAB 资讯 type=%d 获取失败：%s",
                        self.game_id,
                        news_type,
                        format_http_error(exc),
                    )

            if gl_ok == 0:
                raise gl_exc or RuntimeError("HoYoLAB news list failed")
            source_success += 1

            gl_fetched = await asyncio.gather(
                *(self._fetch_hoyolab_post_detail(p) for p in list(gl_posts.values())[:6])
            )
            gl_texts = [t for _, _, t in gl_fetched if t]
            for idx, (pid, subj, text) in enumerate(gl_fetched):
                others = [t for j, t in enumerate(gl_texts) if j != idx]
                parsed = await self.build_codes_from_text(
                    title=subj,
                    text=text,
                    source_url=HOYOLAB_POST_WEB_URL.format(pid=pid),
                    server="global",
                    extra_expiry_texts=others,
                )
                for item in parsed:
                    codes_by_key.setdefault(f"global:{item.code}", item)
        except Exception as exc:
            last_exc = exc
            if is_http_status(exc, 403):
                logger.info(
                    "[%s] HoYoLAB 国际服接口返回 HTTP 403（可能受地区/风控限制），已跳过：%s",
                    self.game_id,
                    format_http_error(exc),
                )
            else:
                logger.warning(
                    "[%s] HoYoLAB 国际服兑换码抓取失败：%s",
                    self.game_id,
                    format_http_error(exc),
                )

        # Source 3 (Global supplement): Prydwen codes page (official HoYoLAB takes priority)
        if self.prydwen_codes_url:
            try:
                parsed_pw, _pw_expired = await fetch_prydwen_codes(
                    self.client, self.prydwen_codes_url
                )
                source_success += 1
                self.mark_authoritative_code_scope(self.prydwen_codes_url, "global")
                for code, reward, channel, tags, expire_at, card_text in parsed_pw:
                    built = await self.build_codes_from_text(
                        title=f"Prydwen {self.display_name} Codes",
                        text=card_text,
                        source_url=self.prydwen_codes_url,
                        server="global",
                        channel=channel,
                        tags=tags,
                        structured_codes=[(code, reward, expire_at)],
                    )
                    for item in built:
                        codes_by_key.setdefault(f"global:{item.code}", item)
            except Exception as exc:
                last_exc = exc
                summary = format_http_error(exc)
                if is_http_status(exc, 403):
                    logger.info(
                        "[%s] Prydwen 国际服源跳过 (HTTP 403): %s",
                        self.game_id,
                        summary,
                    )
                else:
                    logger.warning(
                        "[%s] Prydwen 国际服兑换码抓取失败：%s",
                        self.game_id,
                        summary,
                    )

        if source_success == 0:
            raise RuntimeError(
                f"[{self.game_id}] 所有兑换码数据源均抓取失败：{last_exc}"
            ) from last_exc

        deduped: dict[tuple[str, str], RedeemCode] = {}
        for item in codes_by_key.values():
            deduped.setdefault((item.code, item.server), item)
        return list(deduped.values())

    async def fetch_maintenance(self) -> list[MaintenanceInfo]:
        results_by_key: dict[str, MaintenanceInfo] = {}
        source_success = 0
        last_exc: Exception | None = None

        # Source 1: In-game announcement API (primary)
        try:
            resp = await request_json(
                self.client,
                "GET",
                self.ann_content_url,
                params=self.ann_params,
            )
            source_success += 1
            ann_list = (resp.get("data") or {}).get("list") or []
            for ann in ann_list:
                title = html_to_text(str(ann.get("title", "")))
                text = html_to_text(str(ann.get("content", "")))
                if not (_is_hoyoverse_maintenance_title(title) or "更新开始时间" in text):
                    continue
                info = await self.build_maintenance_from_text(
                    title=title,
                    text=_trim_maintenance_patch_notes(text),
                    source_url=self.official_site_url,
                )
                if info is not None:
                    key = info.version or info.start_time.isoformat()
                    results_by_key.setdefault(key, info)
        except Exception as exc:
            last_exc = exc
            logger.warning("[%s] 游戏内公告接口抓取维护信息失败：%s", self.game_id, exc)

        # Source 2: Miyoushe type=1 official announcements (backup / newer preview / exact URL)
        try:
            cutoff_ts = (self.now - timedelta(days=60)).timestamp()
            items = await self._get_miyoushe_news(1)
            source_success += 1
            maint_posts: list[dict[str, Any]] = []
            for item in items:
                post = item.get("post") or {}
                subj = str(post.get("subject", ""))
                created = float(post.get("created_at") or 0)
                if created and created < cutoff_ts:
                    continue
                if not _is_hoyoverse_maintenance_title(subj):
                    continue
                maint_posts.append(post)
                if len(maint_posts) >= 3:
                    break

            details = await asyncio.gather(
                *(self._fetch_miyoushe_post_detail(p) for p in maint_posts)
            )
            for _pid, subj, text, url, _ in details:
                info = await self.build_maintenance_from_text(
                    title=subj,
                    text=_trim_maintenance_patch_notes(text),
                    source_url=url,
                )
                if info is None:
                    continue
                key = info.version or info.start_time.isoformat()
                match_key = (
                    key
                    if key in results_by_key
                    else next(
                        (
                            k
                            for k, existing in results_by_key.items()
                            if existing.start_time == info.start_time
                            and not (
                                info.version
                                and existing.version
                                and info.version != existing.version
                            )
                        ),
                        None,
                    )
                )
                if match_key is not None:
                    existing = results_by_key[match_key]
                    updates: dict[str, Any] = {}
                    if existing.source_url == self.official_site_url and info.source_url:
                        updates["source_url"] = info.source_url
                    if not existing.version and info.version:
                        updates["version"] = info.version
                    if not existing.compensation and info.compensation:
                        updates["compensation"] = info.compensation
                    if updates:
                        results_by_key[match_key] = existing.model_copy(update=updates)
                else:
                    results_by_key[key] = info
        except Exception as exc:
            last_exc = exc
            logger.warning("[%s] 米游社公告抓取维护信息失败：%s", self.game_id, exc)

        if source_success == 0:
            raise RuntimeError(
                f"[{self.game_id}] 所有维护公告数据源均抓取失败：{last_exc}"
            ) from last_exc

        return list(results_by_key.values())
