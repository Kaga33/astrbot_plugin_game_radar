from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

import httpx

from ..config import CN_TZ
from ..extractors import extract_codes, is_code_related, is_maintenance_title
from ..http_client import format_http_error, is_http_status
from ..logger import logger
from ..models import MaintenanceInfo, RedeemCode
from ._web_utils import (
    extract_en_compensation,
    extract_nextjs_article_html,
    extract_nextjs_flight_chunks,
    fetch_prydwen_codes,
    infer_channel,
    is_en_maintenance_title,
    is_single_use_code_line,
    is_valid_promo_code,
    parse_english_maintenance_range,
    parse_pockettactics_codes,
    request_text,
    strip_style_script_html,
)
from .base import BaseGameAdapter, compute_maintenance_status

if TYPE_CHECKING:
    from ..llm_parser import LLMParser

EF_CN_NEWS_URL = "https://endfield.hypergryph.com/news"
EF_CN_DETAIL_URL = "https://endfield.hypergryph.com/news/{cid}"
EF_GLOBAL_NEWS_URL = "https://endfield.gryphline.com/en-us/news"
EF_GLOBAL_DETAIL_URL = "https://endfield.gryphline.com/en-us/news/{cid}"
EF_PRYDWEN_CODES_URL = "https://www.prydwen.gg/arknights-endfield/codes"
EF_POCKETTACTICS_CODES_URL = "https://www.pockettactics.com/arknights-endfield/codes"

_EN_CODE_HINT_RE = re.compile(
    r"(?:redeem\s*code|gift\s*code|promo\s*code|coupon|livestream|special\s*program)",
    re.IGNORECASE,
)


def _extract_bulletins_from_nextjs(html_text: str) -> list[dict[str, Any]]:
    decoder = json.JSONDecoder()
    for chunk in extract_nextjs_flight_chunks(html_text):
        marker = '"bulletins":'
        idx = chunk.find(marker)
        if idx == -1:
            continue
        pos = idx + len(marker)
        while pos < len(chunk) and chunk[pos].isspace():
            pos += 1
        if pos >= len(chunk) or chunk[pos] != "[":
            continue
        try:
            parsed, _ = decoder.raw_decode(chunk, pos)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, list):
            return [item for item in parsed if isinstance(item, dict)]
    return []


def _is_cn_relevant_bulletin(title: str) -> bool:
    return (
        is_maintenance_title(title)
        or "版本更新" in title
        or "维护" in title
        or is_code_related(title)
        or any(kw in title for kw in ("前瞻", "直播", "谢礼", "答谢", "兑换", "CDK"))
    )


def _is_global_relevant_bulletin(title: str) -> bool:
    return is_en_maintenance_title(title) or bool(_EN_CODE_HINT_RE.search(title))


class EndfieldAdapter(BaseGameAdapter):
    """Adapter for Arknights: Endfield (CN Official + Global Official + PocketTactics)."""

    game_id = "endfield"
    display_name = "明日方舟：终末地"
    aliases = ("终末地", "endfield", "zmd")
    supported_servers = ("cn", "global")
    icon_filename = "endfield.png"
    authoritative_code_sources = (EF_PRYDWEN_CODES_URL, EF_POCKETTACTICS_CODES_URL)

    def __init__(
        self,
        client: httpx.AsyncClient,
        llm: LLMParser | None,
        now: datetime,
    ) -> None:
        super().__init__(client, llm, now)
        self._sem = asyncio.Semaphore(3)
        self._cn_articles_cache: list[tuple[str, str, str, str]] | None = None
        self._global_articles_cache: list[tuple[str, str, str, str]] | None = None

    async def _fetch_site_articles(
        self,
        list_url: str,
        detail_template: str,
        predicate: Any,
    ) -> list[tuple[str, str, str, str]]:
        listing_html = await request_text(self.client, "GET", list_url)
        bulletins = _extract_bulletins_from_nextjs(listing_html)

        candidates: list[tuple[str, str]] = []
        seen: set[str] = set()
        for item in bulletins:
            cid = str(item.get("cid") or "").strip()
            title = str(item.get("title") or "").strip()
            if not cid or cid in seen or not predicate(title):
                continue
            seen.add(cid)
            candidates.append((cid, title))

        async def _load(cid: str, title: str) -> tuple[str, str, str, str] | None:
            url = detail_template.format(cid=cid)
            async with self._sem:
                try:
                    raw_html = await request_text(self.client, "GET", url)
                except Exception as exc:
                    logger.debug("Endfield detail %s failed: %s", url, exc)
                    return None
                article_html = extract_nextjs_article_html(raw_html) or raw_html
                return (cid, title, url, strip_style_script_html(article_html))

        loaded = await asyncio.gather(*(_load(cid, title) for cid, title in candidates[:6]))
        return [art for art in loaded if art is not None]

    async def _get_cn_articles(self) -> list[tuple[str, str, str, str]]:
        if self._cn_articles_cache is not None:
            return self._cn_articles_cache
        self._cn_articles_cache = await self._fetch_site_articles(
            EF_CN_NEWS_URL, EF_CN_DETAIL_URL, _is_cn_relevant_bulletin
        )
        return self._cn_articles_cache

    async def _get_global_articles(self) -> list[tuple[str, str, str, str]]:
        if self._global_articles_cache is not None:
            return self._global_articles_cache
        self._global_articles_cache = await self._fetch_site_articles(
            EF_GLOBAL_NEWS_URL, EF_GLOBAL_DETAIL_URL, _is_global_relevant_bulletin
        )
        return self._global_articles_cache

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

    async def _fetch_global_official_codes(self) -> list[RedeemCode]:
        articles = await self._get_global_articles()
        results: list[RedeemCode] = []
        for _, title, url, text in articles:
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

    async def _fetch_prydwen_codes(self) -> tuple[list[RedeemCode], set[str]]:
        parsed, expired_codes = await fetch_prydwen_codes(self.client, EF_PRYDWEN_CODES_URL)
        results: list[RedeemCode] = []
        for code, reward, channel, tags, expire_at, card_text in parsed:
            results.extend(
                await self.build_codes_from_text(
                    title="Prydwen Arknights: Endfield Codes",
                    text=card_text,
                    source_url=EF_PRYDWEN_CODES_URL,
                    server="global",
                    channel=channel,
                    tags=tags,
                    structured_codes=[(code, reward, expire_at)],
                )
            )
        return results, expired_codes

    async def _fetch_pockettactics_codes(self) -> list[RedeemCode]:
        page_html = await request_text(self.client, "GET", EF_POCKETTACTICS_CODES_URL)
        results: list[RedeemCode] = []
        for code, reward, channel, tags, li_text in parse_pockettactics_codes(page_html):
            results.extend(
                await self.build_codes_from_text(
                    title="PocketTactics Arknights: Endfield Codes",
                    text=li_text,
                    source_url=EF_POCKETTACTICS_CODES_URL,
                    server="global",
                    channel=channel,
                    tags=tags,
                    structured_codes=[(code, reward, None)],
                )
            )
        return results

    async def _fetch_cn_maintenance(self) -> list[MaintenanceInfo]:
        articles = await self._get_cn_articles()
        results: list[MaintenanceInfo] = []
        for _, title, url, text in articles:
            if not (is_maintenance_title(title) or "版本更新" in title or "维护" in title):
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
        articles = await self._get_global_articles()
        results: list[MaintenanceInfo] = []
        for _, title, url, text in articles:
            if not is_en_maintenance_title(title):
                continue
            start, end = parse_english_maintenance_range(text, self.now, default_tz=CN_TZ)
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
                    source_url=url,
                    updated_at=self.now,
                )
            )
        return results

    async def fetch_codes(self) -> list[RedeemCode]:
        self.reset_authoritative_code_scopes()
        all_codes: list[RedeemCode] = []
        seen: set[tuple[str, str]] = set()
        expired_codes: set[str] = set()
        succeeded = 0
        last_exc: Exception | None = None

        def _append_unique(items: list[RedeemCode], *, exclude_expired: bool = False) -> None:
            for item in items:
                if exclude_expired and item.code in expired_codes:
                    continue
                key = (item.code, item.server)
                if key not in seen:
                    seen.add(key)
                    all_codes.append(item)

        for fetcher in (self._fetch_cn_codes, self._fetch_global_official_codes):
            try:
                _append_unique(await fetcher())
                succeeded += 1
            except Exception as exc:
                last_exc = exc
                logger.warning(
                    "Endfield code source %s failed: %s",
                    fetcher.__name__,
                    format_http_error(exc),
                )

        # Global primary authoritative aggregator: Prydwen
        prydwen_succeeded = False
        prydwen_codes: list[RedeemCode] = []
        try:
            prydwen_codes, pw_expired = await self._fetch_prydwen_codes()
            expired_codes.update(pw_expired)
            _append_unique(prydwen_codes, exclude_expired=True)
            succeeded += 1
            prydwen_succeeded = True
            self.mark_authoritative_code_scope(EF_PRYDWEN_CODES_URL, "global")
            self.mark_authoritative_code_scope(EF_POCKETTACTICS_CODES_URL, "global")
        except Exception as exc:
            last_exc = exc
            summary = format_http_error(exc)
            if is_http_status(exc, 403):
                logger.info(
                    "Endfield code source %s skipped (HTTP 403, Cloudflare/WAF restricted): %s",
                    self._fetch_prydwen_codes.__name__,
                    summary,
                )
            else:
                logger.warning(
                    "Endfield code source %s failed: %s",
                    self._fetch_prydwen_codes.__name__,
                    summary,
                )

        # Fallback aggregator: PocketTactics (only when Prydwen fails or yields 0 active codes)
        if not prydwen_succeeded or not prydwen_codes:
            try:
                _append_unique(await self._fetch_pockettactics_codes(), exclude_expired=True)
                succeeded += 1
                self.mark_authoritative_code_scope(EF_POCKETTACTICS_CODES_URL, "global")
            except Exception as exc:
                last_exc = exc
                summary = format_http_error(exc)
                if is_http_status(exc, 403):
                    logger.info(
                        "Endfield code source %s skipped (HTTP 403, Cloudflare/WAF restricted): %s",
                        self._fetch_pockettactics_codes.__name__,
                        summary,
                    )
                else:
                    logger.warning(
                        "Endfield code source %s failed: %s",
                        self._fetch_pockettactics_codes.__name__,
                        summary,
                    )

        if succeeded == 0 and last_exc is not None:
            raise RuntimeError(f"All Endfield code sources failed: {last_exc}") from last_exc
        return all_codes

    async def fetch_maintenance(self) -> list[MaintenanceInfo]:
        all_maint: list[MaintenanceInfo] = []
        seen: set[tuple[str, datetime]] = set()
        succeeded = 0
        last_exc: Exception | None = None

        for fetcher in (self._fetch_cn_maintenance, self._fetch_global_maintenance):
            try:
                for item in await fetcher():
                    key = (item.server, item.start_time)
                    if key not in seen:
                        seen.add(key)
                        all_maint.append(item)
                succeeded += 1
            except Exception as exc:
                last_exc = exc
                logger.warning(
                    "Endfield maintenance source %s failed: %s",
                    fetcher.__name__,
                    format_http_error(exc),
                )

        if succeeded == 0 and last_exc is not None:
            raise RuntimeError(f"All Endfield maintenance sources failed: {last_exc}") from last_exc
        return all_maint
