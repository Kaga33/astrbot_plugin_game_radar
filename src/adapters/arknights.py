from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

import httpx

from ..extractors import extract_codes, is_code_related, is_maintenance_title
from ..http_client import request_json
from ..logger import logger
from ..models import MaintenanceInfo, RedeemCode
from ._web_utils import (
    extract_en_compensation,
    extract_nextjs_article_html,
    infer_channel,
    is_en_maintenance_title,
    is_single_use_code_line,
    is_valid_promo_code,
    parse_english_maintenance_range,
    request_text,
    strip_style_script_html,
)
from .base import BaseGameAdapter, compute_maintenance_status

if TYPE_CHECKING:
    from ..llm_parser import LLMParser

AK_CN_NEWS_URL = "https://ak.hypergryph.com/api/news"
AK_CN_DETAIL_URL = "https://ak.hypergryph.com/news/{cid}"
AK_ANNOUNCE_META_URL = (
    "https://ak-conf.hypergryph.com/config/prod/announce_meta/Android/announcement.meta.json"
)
AK_GLOBAL_NEWS_URL = "https://www.arknights.global/api/resource/news/list"
AK_GLOBAL_WEB_URL = "https://www.arknights.global/news/{nid}"

_UTC_MINUS_7 = timezone(timedelta(hours=-7))
_EN_CODE_HINT_RE = re.compile(
    r"(?:redeem\s*code|gift\s*code|promo\s*code|coupon|livestream|special\s*program)",
    re.IGNORECASE,
)


def _is_ak_cn_maint_title(title: str) -> bool:
    if "维护结束" in title:
        return False
    return is_maintenance_title(title) or "闪断更新" in title or "停机维护" in title


def _is_ak_cn_code_title(title: str) -> bool:
    return is_code_related(title) or any(
        kw in title for kw in ("前瞻", "直播", "通讯", "兑换", "礼包", "CDK")
    )


class ArknightsAdapter(BaseGameAdapter):
    """Adapter for Arknights (CN Official + Announce Meta + Global Official)."""

    game_id = "arknights"
    display_name = "明日方舟"
    aliases = ("明日方舟", "方舟", "粥", "ak")
    supported_servers = ("cn", "global")
    icon_filename = "arknights.png"

    def __init__(
        self,
        client: httpx.AsyncClient,
        llm: LLMParser | None,
        now: datetime,
    ) -> None:
        super().__init__(client, llm, now)
        self._sem = asyncio.Semaphore(3)
        self._cn_articles_cache: list[tuple[str, str, str, str]] | None = None
        self._meta_articles_cache: list[tuple[str, str, str]] | None = None
        self._global_rows_cache: list[dict[str, Any]] | None = None

    async def _get_cn_articles(self) -> list[tuple[str, str, str, str]]:
        """Return recent relevant CN articles as (cid, title, url, clean_text)."""
        if self._cn_articles_cache is not None:
            return self._cn_articles_cache

        candidates: list[tuple[str, str]] = []
        seen_cids: set[str] = set()
        ok_cats = 0
        last_exc: Exception | None = None

        for cat in ("ANNOUNCEMENT", "ACTIVITY", "NEWS"):
            try:
                data = await request_json(
                    self.client,
                    "GET",
                    AK_CN_NEWS_URL,
                    params={"category": cat, "page": 1},
                )
                ok_cats += 1
                items = (data.get("data") or {}).get("list") or []
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    cid = str(item.get("cid") or "").strip()
                    title = str(item.get("title") or "").strip()
                    if not cid or cid in seen_cids:
                        continue
                    if _is_ak_cn_maint_title(title) or _is_ak_cn_code_title(title):
                        seen_cids.add(cid)
                        candidates.append((cid, title))
            except Exception as exc:
                last_exc = exc
                logger.warning("AK CN news (%s) failed: %s", cat, exc)

        if ok_cats == 0 and last_exc is not None:
            raise last_exc

        async def _load(cid: str, title: str) -> tuple[str, str, str, str] | None:
            url = AK_CN_DETAIL_URL.format(cid=cid)
            async with self._sem:
                try:
                    raw_html = await request_text(self.client, "GET", url)
                except Exception as exc:
                    logger.debug("AK CN detail %s failed: %s", cid, exc)
                    return None
                article_html = extract_nextjs_article_html(raw_html) or raw_html
                text = strip_style_script_html(article_html)
                return (cid, title, url, text)

        loaded = await asyncio.gather(*(_load(cid, title) for cid, title in candidates[:8]))
        articles = [art for art in loaded if art is not None]
        self._cn_articles_cache = articles
        return articles

    async def _get_meta_articles(self) -> list[tuple[str, str, str]]:
        """Return relevant in-game announcement backup items as (title, url, clean_text)."""
        if self._meta_articles_cache is not None:
            return self._meta_articles_cache

        data = await request_json(self.client, "GET", AK_ANNOUNCE_META_URL)
        announce_list = data.get("announceList") or []
        candidates: list[tuple[str, str]] = []
        for item in announce_list:
            if not isinstance(item, dict) or not item.get("isWebUrl"):
                continue
            title = " ".join(str(item.get("title") or "").split())
            url = str(item.get("webUrl") or "").strip()
            if not url:
                continue
            if _is_ak_cn_maint_title(title) or _is_ak_cn_code_title(title):
                candidates.append((title, url))

        async def _load(title: str, url: str) -> tuple[str, str, str] | None:
            async with self._sem:
                try:
                    raw_html = await request_text(self.client, "GET", url)
                except Exception as exc:
                    logger.debug("AK meta detail %s failed: %s", url, exc)
                    return None
                return (title, url, strip_style_script_html(raw_html))

        loaded = await asyncio.gather(*(_load(t, u) for t, u in candidates[:5]))
        articles = [art for art in loaded if art is not None]
        self._meta_articles_cache = articles
        return articles

    async def _get_global_rows(self) -> list[dict[str, Any]]:
        if self._global_rows_cache is not None:
            return self._global_rows_cache
        data = await request_json(
            self.client,
            "GET",
            AK_GLOBAL_NEWS_URL,
            params={"index": 1, "size": 10},
        )
        rows = (data.get("data") or {}).get("rows") or []
        clean_rows = [r for r in rows if isinstance(r, dict)]
        self._global_rows_cache = clean_rows
        return clean_rows

    async def _fetch_cn_codes(self) -> list[RedeemCode]:
        articles = await self._get_cn_articles()
        results: list[RedeemCode] = []
        for _, title, url, text in articles:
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

    async def _fetch_meta_codes(self) -> list[RedeemCode]:
        articles = await self._get_meta_articles()
        results: list[RedeemCode] = []
        for title, url, text in articles:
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

    async def _fetch_global_codes(self) -> list[RedeemCode]:
        rows = await self._get_global_rows()
        results: list[RedeemCode] = []
        for row in rows:
            title = str(row.get("title") or "").strip()
            text = strip_style_script_html(str(row.get("content") or ""))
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
            url = AK_GLOBAL_WEB_URL.format(nid=row.get("id"))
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

    async def _fetch_cn_maintenance(self) -> list[MaintenanceInfo]:
        articles = await self._get_cn_articles()
        results: list[MaintenanceInfo] = []
        for _, title, url, text in articles:
            if not _is_ak_cn_maint_title(title):
                continue
            info = await self.build_maintenance_from_text(
                title=title,
                text=text,
                source_url=url,
                server="cn",
            )
            if info is not None:
                results.append(info)
        return results

    async def _fetch_meta_maintenance(self) -> list[MaintenanceInfo]:
        articles = await self._get_meta_articles()
        results: list[MaintenanceInfo] = []
        for title, url, text in articles:
            if not _is_ak_cn_maint_title(title):
                continue
            info = await self.build_maintenance_from_text(
                title=title,
                text=text,
                source_url=url,
                server="cn",
            )
            if info is not None:
                results.append(info)
        return results

    async def _fetch_global_maintenance(self) -> list[MaintenanceInfo]:
        rows = await self._get_global_rows()
        results: list[MaintenanceInfo] = []
        for row in rows:
            title = str(row.get("title") or "").strip()
            if not is_en_maintenance_title(title):
                continue
            text = strip_style_script_html(str(row.get("content") or ""))
            start, end = parse_english_maintenance_range(
                text, self.now, default_tz=_UTC_MINUS_7
            )
            if start is None:
                continue
            end_estimated = end is None
            if end is None:
                end = start + timedelta(hours=6)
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
                    source_url=AK_GLOBAL_WEB_URL.format(nid=row.get("id")),
                    updated_at=self.now,
                )
            )
        return results

    async def fetch_codes(self) -> list[RedeemCode]:
        all_codes: list[RedeemCode] = []
        seen: set[tuple[str, str]] = set()
        succeeded = 0
        last_exc: Exception | None = None

        for fetcher in (self._fetch_cn_codes, self._fetch_meta_codes, self._fetch_global_codes):
            try:
                for item in await fetcher():
                    key = (item.code, item.server)
                    if key not in seen:
                        seen.add(key)
                        all_codes.append(item)
                succeeded += 1
            except Exception as exc:
                last_exc = exc
                logger.warning("Arknights code source %s failed: %s", fetcher.__name__, exc)

        if succeeded == 0 and last_exc is not None:
            raise RuntimeError(f"All Arknights code sources failed: {last_exc}") from last_exc
        return all_codes

    async def fetch_maintenance(self) -> list[MaintenanceInfo]:
        all_maint: list[MaintenanceInfo] = []
        seen: set[tuple[str, datetime]] = set()
        succeeded = 0
        last_exc: Exception | None = None

        for fetcher in (
            self._fetch_cn_maintenance,
            self._fetch_meta_maintenance,
            self._fetch_global_maintenance,
        ):
            try:
                for item in await fetcher():
                    key = (item.server, item.start_time)
                    if key not in seen:
                        seen.add(key)
                        all_maint.append(item)
                succeeded += 1
            except Exception as exc:
                last_exc = exc
                logger.warning("Arknights maintenance source %s failed: %s", fetcher.__name__, exc)

        if succeeded == 0 and last_exc is not None:
            raise RuntimeError(
                f"All Arknights maintenance sources failed: {last_exc}"
            ) from last_exc
        return all_maint
