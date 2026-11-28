from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from ..config import CN_TZ, is_bilibili_enabled
from ..extractors import html_to_text, is_code_related, is_maintenance_title
from ..http_client import request_json
from ..models import MaintenanceInfo, RedeemCode
from .base import BaseGameAdapter

logger = logging.getLogger(__name__)

ARTICLE_MENU_URL = (
    "https://media-cdn-mingchao.kurogame.com/akiwebsite/website2.0/json/G152/zh/ArticleMenu.json"
)
ARTICLE_DETAIL_URL = (
    "https://media-cdn-mingchao.kurogame.com/akiwebsite/website2.0/json/G152/zh/article/{aid}.json"
)
ARTICLE_WEB_URL = "https://mc.kurogame.com/m/main/news/detail/{aid}"

KUROBBS_LIST_URL = "https://api.kurobbs.com/forum/list"
KUROBBS_DETAIL_URL = "https://api.kurobbs.com/forum/getPostDetail"
KUROBBS_POST_URL = "https://www.kurobbs.com/mc/post/{pid}"
KUROBBS_HEADERS = {
    "source": "h5",
    "devCode": "game-pulse-radar-01",
    "version": "2.2.0",
    "Referer": "https://www.kurobbs.com/",
}
KUROBBS_OFFICIAL_UIDS = {"10012001", "10013002", "10381395", "10381279"}


def _parse_menu_time(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        return datetime.strptime(raw.strip(), "%Y-%m-%d %H:%M:%S").replace(tzinfo=CN_TZ)
    except ValueError:
        return None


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


class WutheringWavesAdapter(BaseGameAdapter):
    game_id = "wuthering_waves"
    display_name = "鸣潮"

    async def _get_article_menu(self) -> list[dict[str, Any]]:
        data = await request_json(self.client, "GET", ARTICLE_MENU_URL)
        if not isinstance(data, list):
            return []
        return sorted(data, key=lambda x: str(x.get("createTime", "")), reverse=True)

    async def _get_kurobbs_official_posts(self) -> list[dict[str, Any]]:
        seen: set[str] = set()
        results: list[dict[str, Any]] = []
        for fid in ("9", "2"):
            resp = await request_json(
                self.client,
                "POST",
                KUROBBS_LIST_URL,
                data={
                    "forumId": fid,
                    "gameId": "3",
                    "pageIndex": "1",
                    "pageSize": "20",
                    "searchType": "1",
                    "timeType": "0",
                },
                headers=KUROBBS_HEADERS,
            )
            if not isinstance(resp, dict) or resp.get("code") != 200:
                continue
            posts = (resp.get("data") or {}).get("postList") or []
            for p in posts:
                pid = str(p.get("postId", ""))
                uid = str(p.get("userId", ""))
                uname = str(p.get("userName", ""))
                if not pid or pid in seen:
                    continue
                if uid in KUROBBS_OFFICIAL_UIDS or uname in {"鸣潮", "哒哒情报站"}:
                    seen.add(pid)
                    results.append(p)
        return results

    async def fetch_codes(self) -> list[RedeemCode]:
        cutoff_ts = (self.now - timedelta(days=30)).timestamp()
        codes_by_key: dict[str, RedeemCode] = {}

        # Source 1: Official CDN news articles
        try:
            menu = await self._get_article_menu()
            candidates: list[tuple[str, str]] = []
            for item in menu:
                title = str(item.get("articleTitle", ""))
                dt = _parse_menu_time(item.get("createTime"))
                if dt is not None and dt.timestamp() < cutoff_ts:
                    continue
                if is_code_related(title):
                    aid = str(item.get("articleId", ""))
                    if aid:
                        candidates.append((aid, title))
                if len(candidates) >= 5:
                    break

            for aid, title in candidates:
                detail = await request_json(
                    self.client, "GET", ARTICLE_DETAIL_URL.format(aid=aid)
                )
                if not isinstance(detail, dict):
                    continue
                text = html_to_text(str(detail.get("articleContent", "")))
                parsed = await self.build_codes_from_text(
                    title=title,
                    text=text,
                    source_url=ARTICLE_WEB_URL.format(aid=aid),
                    server="cn",
                )
                for c in parsed:
                    codes_by_key.setdefault(c.code, c)
        except Exception as exc:
            logger.warning("[wuthering_waves] 官网 CDN 兑换码抓取失败：%s", exc)

        # Source 2: KuroBBS official posts
        try:
            posts = await self._get_kurobbs_official_posts()
            selected: list[tuple[str, str, str]] = []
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
                if isinstance(detail, dict):
                    text = _extract_kurobbs_text(detail)
                    selected.append((pid, title, text))
                if len(selected) >= 8:
                    break

            all_texts = [t for _, _, t in selected]
            for idx, (pid, title, text) in enumerate(selected):
                others = [t for j, t in enumerate(all_texts) if j != idx]
                parsed = await self.build_codes_from_text(
                    title=title,
                    text=text,
                    source_url=KUROBBS_POST_URL.format(pid=pid),
                    server="cn",
                    extra_expiry_texts=others,
                )
                for c in parsed:
                    codes_by_key.setdefault(c.code, c)
        except Exception as exc:
            logger.warning("[wuthering_waves] 库街区兑换码抓取失败：%s", exc)

        # Source 3: Optional Bilibili (disabled by default)
        if is_bilibili_enabled():
            logger.info(
                "[wuthering_waves] ENABLE_BILIBILI=true，但当前适配器未启用 B 站风控接口，已跳过"
            )

        return list(codes_by_key.values())

    async def fetch_maintenance(self) -> list[MaintenanceInfo]:
        cutoff_ts = (self.now - timedelta(days=60)).timestamp()
        results: list[MaintenanceInfo] = []
        seen_versions: set[str] = set()

        # Source 1: Official CDN news articles
        try:
            menu = await self._get_article_menu()
            candidates: list[tuple[str, str]] = []
            for item in menu:
                title = str(item.get("articleTitle", ""))
                dt = _parse_menu_time(item.get("createTime"))
                if dt is not None and dt.timestamp() < cutoff_ts:
                    continue
                if is_maintenance_title(title):
                    aid = str(item.get("articleId", ""))
                    if aid:
                        candidates.append((aid, title))
                if len(candidates) >= 3:
                    break

            for aid, title in candidates:
                detail = await request_json(
                    self.client, "GET", ARTICLE_DETAIL_URL.format(aid=aid)
                )
                if not isinstance(detail, dict):
                    continue
                text = html_to_text(str(detail.get("articleContent", "")))
                info = await self.build_maintenance_from_text(
                    title=title,
                    text=text,
                    source_url=ARTICLE_WEB_URL.format(aid=aid),
                )
                if info is not None:
                    key = info.version or info.start_time.isoformat()
                    if key not in seen_versions:
                        seen_versions.add(key)
                        results.append(info)
        except Exception as exc:
            logger.warning("[wuthering_waves] 官网 CDN 维护公告抓取失败：%s", exc)

        # Source 2: KuroBBS official posts backup
        if not results:
            try:
                posts = await self._get_kurobbs_official_posts()
                for p in posts:
                    title = str(p.get("postTitle", ""))
                    if not is_maintenance_title(title):
                        continue
                    pid = str(p.get("postId", ""))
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
                    if not isinstance(detail, dict):
                        continue
                    text = _extract_kurobbs_text(detail)
                    info = await self.build_maintenance_from_text(
                        title=title,
                        text=text,
                        source_url=KUROBBS_POST_URL.format(pid=pid),
                    )
                    if info is not None:
                        key = info.version or info.start_time.isoformat()
                        if key not in seen_versions:
                            seen_versions.add(key)
                            results.append(info)
                    if len(results) >= 3:
                        break
            except Exception as exc:
                logger.warning("[wuthering_waves] 库街区维护公告抓取失败：%s", exc)

        return results
