from __future__ import annotations

import json
import logging
import re
from datetime import timedelta
from typing import Any

from ..extractors import html_to_text, is_code_related, is_maintenance_title
from ..http_client import request_json
from ..models import MaintenanceInfo, RedeemCode
from .base import BaseGameAdapter

logger = logging.getLogger(__name__)

ANN_CONTENT_URL = (
    "https://announcement-api.mihoyo.com/common/nap_cn/announcement/api/getAnnContent"
)
ANN_PARAMS = {
    "game": "nap",
    "game_biz": "nap_cn",
    "lang": "zh-cn",
    "bundle_id": "nap_cn",
    "platform": "pc",
    "region": "prod_gf_cn",
    "level": "60",
    "uid": "100000000",
}
ZZZ_OFFICIAL_SITE = "https://zzz.mihoyo.com/"

MIYOUSHE_NEWS_URL = "https://bbs-api.miyoushe.com/painter/wapi/getNewsList"
MIYOUSHE_USER_POST_URL = "https://bbs-api.miyoushe.com/post/wapi/userPost"
MIYOUSHE_POST_FULL_URL = "https://bbs-api.miyoushe.com/post/wapi/getPostFull"
MIYOUSHE_POST_WEB_URL = "https://www.miyoushe.com/zzz/article/{pid}"
MIYOUSHE_OFFICIAL_UID = "152039148"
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
HOYOLAB_HEADERS = {"x-rpc-language": "zh-cn"}

_ACT_ID_RE = re.compile(r"act_id=([A-Za-z0-9]+)")


def _is_zzz_maintenance_title(title: str) -> bool:
    return is_maintenance_title(title) or ("版本" in title and "更新公告" in title)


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


class ZZZAdapter(BaseGameAdapter):
    game_id = "zzz"
    display_name = "绝区零"

    async def _collect_miyoushe_posts(self) -> list[dict[str, Any]]:
        """Collect recent CN official posts from userPost and painter getNewsList."""
        cutoff_ts = (self.now - timedelta(days=30)).timestamp()
        posts_by_id: dict[str, dict[str, Any]] = {}

        try:
            resp = await request_json(
                self.client,
                "GET",
                MIYOUSHE_USER_POST_URL,
                params={"uid": MIYOUSHE_OFFICIAL_UID, "size": "20"},
                headers=MIYOUSHE_HEADERS,
            )
            for item in (resp.get("data") or {}).get("list") or []:
                post = item.get("post") or {}
                pid = str(post.get("post_id", ""))
                created = float(post.get("created_at") or 0)
                if pid and (created == 0 or created >= cutoff_ts):
                    posts_by_id[pid] = post
        except Exception as exc:
            logger.warning("[zzz] 米游社官号动态获取失败：%s", exc)

        for news_type in (1, 2, 3):
            try:
                resp = await request_json(
                    self.client,
                    "GET",
                    MIYOUSHE_NEWS_URL,
                    params={"gids": "8", "page_size": "20", "type": str(news_type)},
                    headers=MIYOUSHE_HEADERS,
                )
                for item in (resp.get("data") or {}).get("list") or []:
                    post = item.get("post") or {}
                    pid = str(post.get("post_id", ""))
                    created = float(post.get("created_at") or 0)
                    if pid and pid not in posts_by_id and (created == 0 or created >= cutoff_ts):
                        posts_by_id[pid] = post
            except Exception as exc:
                logger.warning("[zzz] 米游社资讯 type=%d 获取失败：%s", news_type, exc)

        return list(posts_by_id.values())

    async def fetch_codes(self) -> list[RedeemCode]:
        codes_by_key: dict[str, RedeemCode] = {}

        # Source 1 (CN): Miyoushe posts + miyolive structured endpoint
        try:
            posts = await self._collect_miyoushe_posts()
            candidates = [
                p
                for p in posts
                if is_code_related(str(p.get("subject", "")))
                or any(
                    kw in str(p.get("subject", ""))
                    for kw in ("福利", "兑换", "情报总览")
                )
            ][:10]

            fetched_posts: list[tuple[str, str, str, str]] = []
            act_id: str | None = None

            for p in candidates:
                pid = str(p.get("post_id", ""))
                subj = str(p.get("subject", ""))
                raw_dump = json.dumps(p, ensure_ascii=False)
                if act_id is None:
                    if m := _ACT_ID_RE.search(raw_dump):
                        act_id = m.group(1)

                try:
                    full_resp = await request_json(
                        self.client,
                        "GET",
                        MIYOUSHE_POST_FULL_URL,
                        params={"post_id": pid},
                        headers=MIYOUSHE_HEADERS,
                    )
                    full_post = ((full_resp.get("data") or {}).get("post") or {}).get("post") or p
                    full_raw = json.dumps(full_resp, ensure_ascii=False)
                    if act_id is None:
                        if m := _ACT_ID_RE.search(full_raw):
                            act_id = m.group(1)
                    text = _extract_post_text(full_post)
                except Exception as exc:
                    logger.warning("[zzz] 获取米游社帖子 %s 详情失败：%s", pid, exc)
                    text = _extract_post_text(p)

                fetched_posts.append((pid, subj, text, MIYOUSHE_POST_WEB_URL.format(pid=pid)))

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
                    live_title = str(live.get("title") or "绝区零前瞻特别节目")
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
                                extra_expiry_texts=related_texts,
                                structured_codes=structured,
                            )
                            for item in parsed:
                                codes_by_key.setdefault(item.code, item)
                except Exception as exc:
                    logger.warning(
                        "[zzz] miyolive 直播兑换码接口失败（act_id=%s）：%s", act_id, exc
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
            logger.warning("[zzz] 国服兑换码抓取失败：%s", exc)

        # Source 2 (Global): HoYoLAB news list
        try:
            cutoff_ts = (self.now - timedelta(days=30)).timestamp()
            gl_posts: dict[str, dict[str, Any]] = {}
            for news_type in (1, 2, 3):
                resp = await request_json(
                    self.client,
                    "GET",
                    HOYOLAB_NEWS_URL,
                    params={"gids": "8", "page_size": "20", "type": str(news_type)},
                    headers=HOYOLAB_HEADERS,
                )
                for item in (resp.get("data") or {}).get("list") or []:
                    post = item.get("post") or {}
                    pid = str(post.get("post_id", ""))
                    created = float(post.get("created_at") or 0)
                    subj = str(post.get("subject", ""))
                    if (
                        pid
                        and (created == 0 or created >= cutoff_ts)
                        and (is_code_related(subj) or "福利" in subj)
                    ):
                        gl_posts[pid] = post

            gl_fetched: list[tuple[str, str, str]] = []
            for pid, p in list(gl_posts.items())[:6]:
                subj = str(p.get("subject", ""))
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
                except Exception:
                    text = _extract_post_text(p)
                gl_fetched.append((pid, subj, text))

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
            logger.warning("[zzz] HoYoLAB 国际服兑换码抓取失败：%s", exc)

        # Deduplicate keeping cn & global entries cleanly if same code appears in both?
        # Model key in merger is (game_id, CODE), so keep unique CODE (CN preferred).
        deduped: dict[str, RedeemCode] = {}
        for item in codes_by_key.values():
            if item.code not in deduped or item.server == "cn":
                deduped[item.code] = item
        return list(deduped.values())

    async def fetch_maintenance(self) -> list[MaintenanceInfo]:
        results: list[MaintenanceInfo] = []
        seen_keys: set[str] = set()

        # Source 1: In-game announcement API (primary)
        try:
            resp = await request_json(
                self.client,
                "GET",
                ANN_CONTENT_URL,
                params=ANN_PARAMS,
            )
            ann_list = (resp.get("data") or {}).get("list") or []
            for ann in ann_list:
                title = html_to_text(str(ann.get("title", "")))
                text = html_to_text(str(ann.get("content", "")))
                if not (_is_zzz_maintenance_title(title) or "更新开始时间" in text):
                    continue
                info = await self.build_maintenance_from_text(
                    title=title,
                    text=text,
                    source_url=ZZZ_OFFICIAL_SITE,
                )
                if info is not None:
                    key = info.version or info.start_time.isoformat()
                    if key not in seen_keys:
                        seen_keys.add(key)
                        results.append(info)
        except Exception as exc:
            logger.warning("[zzz] 游戏内公告接口抓取维护信息失败：%s", exc)

        # Source 2: Miyoushe type=1 official announcements (backup / newer preview)
        try:
            cutoff_ts = (self.now - timedelta(days=60)).timestamp()
            resp = await request_json(
                self.client,
                "GET",
                MIYOUSHE_NEWS_URL,
                params={"gids": "8", "page_size": "20", "type": "1"},
                headers=MIYOUSHE_HEADERS,
            )
            count = 0
            for item in (resp.get("data") or {}).get("list") or []:
                post = item.get("post") or {}
                pid = str(post.get("post_id", ""))
                subj = str(post.get("subject", ""))
                created = float(post.get("created_at") or 0)
                if created and created < cutoff_ts:
                    continue
                if not _is_zzz_maintenance_title(subj):
                    continue
                count += 1
                if count > 3:
                    break
                full_resp = await request_json(
                    self.client,
                    "GET",
                    MIYOUSHE_POST_FULL_URL,
                    params={"post_id": pid},
                    headers=MIYOUSHE_HEADERS,
                )
                full_post = ((full_resp.get("data") or {}).get("post") or {}).get("post") or post
                text = _extract_post_text(full_post)
                info = await self.build_maintenance_from_text(
                    title=subj,
                    text=text,
                    source_url=MIYOUSHE_POST_WEB_URL.format(pid=pid),
                )
                if info is not None:
                    key = info.version or info.start_time.isoformat()
                    if key not in seen_keys:
                        seen_keys.add(key)
                        results.append(info)
        except Exception as exc:
            logger.warning("[zzz] 米游社公告抓取维护信息失败：%s", exc)

        return results
