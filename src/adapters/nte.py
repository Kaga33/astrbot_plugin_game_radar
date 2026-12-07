from __future__ import annotations

import asyncio
import html
import json
import re
import unicodedata
from datetime import datetime
from typing import TYPE_CHECKING
from urllib.parse import urljoin

import httpx

from ..extractors import extract_codes, is_code_related, is_maintenance_title
from ..http_client import format_http_error, is_http_status
from ..logger import logger
from ..models import MaintenanceInfo, RedeemCode, ServerRegion
from ._web_utils import (
    infer_channel,
    is_single_use_code_line,
    is_valid_promo_code,
    parse_iso_to_cn,
    parse_pockettactics_codes,
    request_text,
    strip_style_script_html,
)
from .base import BaseGameAdapter

if TYPE_CHECKING:
    from ..llm_parser import LLMParser

NTE_CN_BASE_URL = "https://yh.wanmei.com"
NTE_CN_NEWS_JS_URL = "https://yh.wanmei.com/include/newsData20260112.js"
NTE_CN_BOARD_HTML_URLS = (
    "https://yh.wanmei.com/news/gamebroad/index.html",
    "https://yh.wanmei.com/news/gamenews/index.html",
)

NTE_GLOBAL_BASE_URL = "https://nte.perfectworld.com"
NTE_GLOBAL_NEWS_JS_URL = "https://nte.perfectworld.com/include/newsData20260112.js"
NTE_GLOBAL_BOARD_HTML_URLS = (
    "https://nte.perfectworld.com/cn/article/news/gamebroad/index.html",
    "https://nte.perfectworld.com/cn/article/news/gamenews/index.html",
)

NTE_PRYDWEN_CODES_URL = "https://www.prydwen.gg/neverness-to-everness/codes"
NTE_NTEBUILD_CODES_URL = "https://www.ntebuild.com/codes"
NTE_POCKETTACTICS_CODES_URL = "https://www.pockettactics.com/neverness-to-everness/codes"

_JS_VAR_PREFIX_RE = re.compile(r"^\s*var\s+\w+\s*=\s*")
_TRAILING_COMMA_RE = re.compile(r",\s*([}\]])")
_LIST_NEWS_SECTION_RE = re.compile(
    r'<div\s+class="listNews"[^>]*>(.*?)</div>\s*</div>\s*<div\s+class="[^"]*listPage',
    re.IGNORECASE | re.DOTALL,
)
_LIST_NEWS_ITEM_RE = re.compile(
    r'<a[^>]*href="([^"]+)"[^>]*>.*?<h2[^>]*class="title"[^>]*>(.*?)</h2>',
    re.IGNORECASE | re.DOTALL,
)
_ARTICLE_CONTENT_RE = re.compile(
    r'<div\s+class="articleContent"[^>]*>(.*?)</div>\s*<div\s+class="rel\s+articleBottom"',
    re.IGNORECASE | re.DOTALL,
)

_PRYDWEN_CARD_RE = re.compile(
    r'<article\s+class="code-card"([^>]*)>(.*?)</article>',
    re.IGNORECASE | re.DOTALL,
)
_PRYDWEN_ATTR_RE = re.compile(r'([\w-]+)="([^"]*)"')
_PRYDWEN_REWARDS_P_RE = re.compile(
    r'<p\s+class="code-rewards"[^>]*>(.*?)</p>',
    re.IGNORECASE | re.DOTALL,
)
_PRYDWEN_REWARD_SPAN_SPLIT_RE = re.compile(r'<span\s+class="code-reward"[^>]*>', re.IGNORECASE)
_PRYDWEN_ARCHIVE_CODE_RE = re.compile(r'data-archive-code="([^"]+)"', re.IGNORECASE)

_NTEBUILD_TABLE_RE = re.compile(r"<table[^>]*>(.*?)</table>", re.IGNORECASE | re.DOTALL)
_NTEBUILD_ROW_RE = re.compile(r"<tr[^>]*>(.*?)</tr>", re.IGNORECASE | re.DOTALL)
_NTEBUILD_TD_RE = re.compile(r"<td[^>]*>(.*?)</td>", re.IGNORECASE | re.DOTALL)
_NTEBUILD_DEAD_RE = re.compile(
    r'<p[^>]*class="[^"]*live-code-dead[^"]*"[^>]*>(.*?)</p>',
    re.IGNORECASE | re.DOTALL,
)
_EXPIRED_STATUS_WORDS = ("expired", "inactive", "invalid", "not working", "outdated")
_LIMITED_RE = re.compile(r"(?:usage\s*limit|limited\s*(?:quantity|uses?)|限额|限量)", re.IGNORECASE)
_CODE_TITLE_KEYWORDS = ("前瞻", "直播", "兑换", "礼包", "福利", "答谢", "CDK")


def _clean_text(raw_html: str) -> str:
    return " ".join(strip_style_script_html(raw_html).split())


def _is_maint_news_title(title: str) -> bool:
    normalized = unicodedata.normalize("NFKC", title)
    if "不停服" in normalized:
        return False
    return (
        is_maintenance_title(normalized)
        or "停服维护" in normalized
        or ("版本" in normalized and "更新公告" in normalized)
    )


def _is_code_news_title(title: str) -> bool:
    normalized = unicodedata.normalize("NFKC", title)
    return is_code_related(normalized) or any(kw in normalized for kw in _CODE_TITLE_KEYWORDS)


def _is_relevant_news_title(title: str) -> bool:
    return _is_maint_news_title(title) or _is_code_news_title(title)


def _parse_newsdata_js(raw_js: str, section_key: str) -> list[tuple[str, str]]:
    """Parse Perfect World newsData*.js payload into deduplicated (title, url) pairs."""
    body = _JS_VAR_PREFIX_RE.sub("", raw_js.strip()).rstrip(";").strip()
    body = _TRAILING_COMMA_RE.sub(r"\1", body)
    parsed = json.loads(body)
    if not isinstance(parsed, dict):
        return []
    section = parsed.get(section_key)
    if not isinstance(section, dict):
        return []

    items: list[tuple[str, str]] = []
    seen_titles: set[str] = set()
    seen_urls: set[str] = set()
    for category in ("news", "gamebroad", "gamenews", "gameevent"):
        entries = section.get(category)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            title = str(entry.get("title") or "").strip()
            url = str(entry.get("url") or "").strip()
            if not title or not url:
                continue
            norm_title = " ".join(unicodedata.normalize("NFKC", title).split())
            if norm_title in seen_titles or url in seen_urls:
                continue
            seen_titles.add(norm_title)
            seen_urls.add(url)
            items.append((title, url))
    return items


def _parse_list_html(page_html: str) -> list[tuple[str, str]]:
    """Fallback HTML parser extracting news items strictly inside <div class="listNews">."""
    section_match = _LIST_NEWS_SECTION_RE.search(page_html)
    scope = section_match.group(1) if section_match else ""
    if not scope:
        idx = page_html.find('class="listNews"')
        if idx == -1:
            return []
        end_idx = page_html.find("listPage", idx)
        scope = page_html[idx : end_idx if end_idx != -1 else len(page_html)]

    items: list[tuple[str, str]] = []
    seen: set[str] = set()
    for href, raw_title in _LIST_NEWS_ITEM_RE.findall(scope):
        url = html.unescape(href).strip()
        title = _clean_text(raw_title)
        if not title or not url or url in seen:
            continue
        seen.add(url)
        items.append((title, url))
    return items


def _extract_article_text(page_html: str) -> str:
    match = _ARTICLE_CONTENT_RE.search(page_html)
    fragment = match.group(1) if match else page_html
    return strip_style_script_html(fragment)


def _parse_prydwen_codes(
    page_html: str,
) -> tuple[list[tuple[str, str, str, list[str], datetime | None, str]], set[str]]:
    """Parse active and archived redeem codes from Prydwen NTE codes HTML."""
    expired_codes: set[str] = set()
    for raw_arch in _PRYDWEN_ARCHIVE_CODE_RE.findall(page_html):
        cand = html.unescape(raw_arch).strip().upper()
        if is_valid_promo_code(cand):
            expired_codes.add(cand)

    active: list[tuple[str, str, str, list[str], datetime | None, str]] = []
    seen: set[str] = set()
    for attrs_raw, body in _PRYDWEN_CARD_RE.findall(page_html):
        attrs = {
            k.lower(): html.unescape(v).strip()
            for k, v in _PRYDWEN_ATTR_RE.findall(attrs_raw)
        }
        raw_code = attrs.get("data-code", "")
        if not is_valid_promo_code(raw_code):
            continue
        code = raw_code.upper()
        state = attrs.get("data-state", "").lower()
        manually_expired = attrs.get("data-manually-expired", "").lower() == "true"
        if manually_expired or state != "active":
            expired_codes.add(code)
            continue

        card_text = _clean_text(body)
        if is_single_use_code_line(card_text):
            continue

        reward_parts: list[str] = []
        if rp_match := _PRYDWEN_REWARDS_P_RE.search(body):
            chunks = _PRYDWEN_REWARD_SPAN_SPLIT_RE.split(rp_match.group(1))
            for chunk in chunks[1:]:
                cleaned_reward = _clean_text(chunk)
                if cleaned_reward:
                    reward_parts.append(cleaned_reward)
        rewards = ", ".join(reward_parts)

        expire_at = parse_iso_to_cn(attrs.get("data-expires-at", ""))
        code_group = attrs.get("data-code-group", "").lower()
        if any(kw in code_group for kw in ("live", "stream")):
            channel = "前瞻直播"
        else:
            channel = infer_channel(f"{code_group} {card_text}", default="")

        tags = ["限额"] if _LIMITED_RE.search(card_text) else []
        if code not in seen:
            seen.add(code)
            active.append((code, rewards, channel, tags, expire_at, card_text))

    return active, expired_codes


def _parse_ntebuild_codes(
    page_html: str,
) -> tuple[list[tuple[str, str, str, list[str], str]], set[str]]:
    """Parse active and expired redeem codes from NTEBuild codes HTML."""
    expired_codes: set[str] = set()
    for raw_dead in _NTEBUILD_DEAD_RE.findall(page_html):
        cand = _clean_text(raw_dead).upper()
        if is_valid_promo_code(cand):
            expired_codes.add(cand)

    active: list[tuple[str, str, str, list[str], str]] = []
    seen: set[str] = set()
    table_match = _NTEBUILD_TABLE_RE.search(page_html)
    if not table_match:
        return active, expired_codes

    rows = _NTEBUILD_ROW_RE.findall(table_match.group(1))
    for row_html in rows[1:]:
        cells = [_clean_text(cell) for cell in _NTEBUILD_TD_RE.findall(row_html)]
        if len(cells) < 2:
            continue
        raw_code = cells[0]
        if not is_valid_promo_code(raw_code):
            continue
        code = raw_code.upper()
        reward = re.sub(r"\s*·\s*", ", ", cells[1]).strip()
        validity = cells[2] if len(cells) >= 3 else ""
        status_text = cells[3].lower() if len(cells) >= 4 else ""
        row_summary = " ".join(cells)

        if any(bad in status_text for bad in _EXPIRED_STATUS_WORDS):
            expired_codes.add(code)
            continue
        if is_single_use_code_line(row_summary):
            continue
        if code in seen:
            continue
        seen.add(code)

        channel = infer_channel(f"{reward} {validity} {status_text}", default="")
        tags = ["限额"] if _LIMITED_RE.search(row_summary) else []
        active.append((code, reward, channel, tags, row_summary))

    return active, expired_codes


class NTEAdapter(BaseGameAdapter):
    """Adapter for Neverness to Everness / 异环 (CN Official + Global Official + Aggregators)."""

    game_id = "nte"
    display_name = "异环"
    aliases = ("异环", "nte", "yh", "neverness")
    supported_servers = ("cn", "global")
    icon_filename = "nte.png"
    authoritative_code_sources = (
        NTE_PRYDWEN_CODES_URL,
        NTE_NTEBUILD_CODES_URL,
        NTE_POCKETTACTICS_CODES_URL,
    )

    def __init__(
        self,
        client: httpx.AsyncClient,
        llm: LLMParser | None,
        now: datetime,
    ) -> None:
        super().__init__(client, llm, now)
        self._sem = asyncio.Semaphore(3)
        self._cn_articles_cache: list[tuple[str, str, str]] | None = None
        self._global_articles_cache: list[tuple[str, str, str]] | None = None

    async def _fetch_site_articles(
        self,
        *,
        base_url: str,
        js_url: str,
        section_key: str,
        html_fallback_urls: tuple[str, ...],
    ) -> list[tuple[str, str, str]]:
        """Fetch relevant official news articles as (title, absolute_url, plain_text)."""
        listings: list[tuple[str, str]] = []
        last_exc: Exception | None = None

        try:
            raw_js = await request_text(self.client, "GET", js_url)
            listings = _parse_newsdata_js(raw_js, section_key)
        except Exception as exc:
            last_exc = exc
            logger.debug("NTE newsData JS %s failed, trying HTML fallback: %s", js_url, exc)

        if not listings:
            html_succeeded = False
            seen_titles: set[str] = set()
            for list_url in html_fallback_urls:
                try:
                    page_html = await request_text(self.client, "GET", list_url)
                    html_succeeded = True
                    for title, href in _parse_list_html(page_html):
                        norm_title = " ".join(unicodedata.normalize("NFKC", title).split())
                        if norm_title not in seen_titles:
                            seen_titles.add(norm_title)
                            listings.append((title, href))
                except Exception as exc:
                    last_exc = exc
                    logger.debug("NTE HTML listing %s failed: %s", list_url, exc)
            if not html_succeeded and last_exc is not None:
                raise last_exc

        candidates: list[tuple[str, str]] = []
        seen_urls: set[str] = set()
        for title, raw_href in listings:
            if not _is_relevant_news_title(title):
                continue
            abs_url = urljoin(base_url, raw_href)
            if abs_url in seen_urls:
                continue
            seen_urls.add(abs_url)
            candidates.append((title, abs_url))

        async def _load(title: str, url: str) -> tuple[str, str, str] | None:
            async with self._sem:
                try:
                    detail_html = await request_text(self.client, "GET", url)
                except Exception as exc:
                    logger.debug("NTE detail %s failed: %s", url, exc)
                    return None
                return (title, url, _extract_article_text(detail_html))

        loaded = await asyncio.gather(*(_load(t, u) for t, u in candidates[:6]))
        return [art for art in loaded if art is not None]

    async def _get_articles(self, server: ServerRegion) -> list[tuple[str, str, str]]:
        if server == "cn":
            if self._cn_articles_cache is None:
                self._cn_articles_cache = await self._fetch_site_articles(
                    base_url=NTE_CN_BASE_URL,
                    js_url=NTE_CN_NEWS_JS_URL,
                    section_key="pc",
                    html_fallback_urls=NTE_CN_BOARD_HTML_URLS,
                )
            return self._cn_articles_cache

        if self._global_articles_cache is None:
            self._global_articles_cache = await self._fetch_site_articles(
                base_url=NTE_GLOBAL_BASE_URL,
                js_url=NTE_GLOBAL_NEWS_JS_URL,
                section_key="cn",
                html_fallback_urls=NTE_GLOBAL_BOARD_HTML_URLS,
            )
        return self._global_articles_cache

    async def _fetch_official_codes(self, server: ServerRegion) -> list[RedeemCode]:
        articles = await self._get_articles(server)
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
                    server=server,
                    channel=channel,
                    structured_codes=candidates,
                )
            )
        return results

    async def _fetch_official_maintenance(self, server: ServerRegion) -> list[MaintenanceInfo]:
        articles = await self._get_articles(server)
        results: list[MaintenanceInfo] = []
        for title, url, text in articles:
            if not _is_maint_news_title(title):
                continue
            info = await self.build_maintenance_from_text(
                title=title,
                text=text,
                source_url=url,
                server=server,
            )
            if info is not None:
                results.append(info)
        return results

    async def _fetch_prydwen_codes(self) -> tuple[list[RedeemCode], set[str]]:
        page_html = await request_text(self.client, "GET", NTE_PRYDWEN_CODES_URL)
        parsed, expired_codes = _parse_prydwen_codes(page_html)
        results: list[RedeemCode] = []
        for code, reward, channel, tags, expire_at, card_text in parsed:
            results.extend(
                await self.build_codes_from_text(
                    title="Prydwen NTE Codes",
                    text=card_text,
                    source_url=NTE_PRYDWEN_CODES_URL,
                    server="global",
                    channel=channel,
                    tags=tags,
                    structured_codes=[(code, reward, expire_at)],
                )
            )
        return results, expired_codes

    async def _fetch_ntebuild_codes(self) -> tuple[list[RedeemCode], set[str]]:
        page_html = await request_text(self.client, "GET", NTE_NTEBUILD_CODES_URL)
        parsed, expired_codes = _parse_ntebuild_codes(page_html)
        results: list[RedeemCode] = []
        for code, reward, channel, tags, row_summary in parsed:
            results.extend(
                await self.build_codes_from_text(
                    title="NTEBuild Current Codes",
                    text=row_summary,
                    source_url=NTE_NTEBUILD_CODES_URL,
                    server="global",
                    channel=channel,
                    tags=tags,
                    structured_codes=[(code, reward, None)],
                )
            )
        return results, expired_codes

    async def _fetch_pockettactics_codes(self) -> list[RedeemCode]:
        page_html = await request_text(self.client, "GET", NTE_POCKETTACTICS_CODES_URL)
        results: list[RedeemCode] = []
        for code, reward, channel, tags, li_text in parse_pockettactics_codes(page_html):
            results.extend(
                await self.build_codes_from_text(
                    title="PocketTactics NTE Codes",
                    text=li_text,
                    source_url=NTE_POCKETTACTICS_CODES_URL,
                    server="global",
                    channel=channel,
                    tags=tags,
                    structured_codes=[(code, reward, None)],
                )
            )
        return results

    @staticmethod
    def _log_source_error(
        source_name: str, exc: Exception, *, allow_403_info: bool = False
    ) -> None:
        summary = format_http_error(exc)
        if allow_403_info and is_http_status(exc, 403):
            logger.info(
                "NTE code source %s skipped (HTTP 403, Cloudflare/WAF restricted): %s",
                source_name,
                summary,
            )
        else:
            logger.warning("NTE code source %s failed: %s", source_name, summary)

    async def fetch_codes(self) -> list[RedeemCode]:
        all_codes: list[RedeemCode] = []
        seen: set[tuple[str, str]] = set()
        expired_codes: set[str] = set()
        succeeded = 0
        last_exc: Exception | None = None
        agg_succeeded = False
        agg_codes: list[RedeemCode] = []

        def _append_unique(items: list[RedeemCode], *, exclude_expired: bool = False) -> None:
            for item in items:
                if exclude_expired and item.code in expired_codes:
                    continue
                key = (item.code, item.server)
                if key not in seen:
                    seen.add(key)
                    all_codes.append(item)

        try:
            prydwen_codes, prydwen_expired = await self._fetch_prydwen_codes()
            expired_codes.update(prydwen_expired)
            agg_codes.extend(prydwen_codes)
            succeeded += 1
            agg_succeeded = True
        except Exception as exc:
            last_exc = exc
            self._log_source_error(self._fetch_prydwen_codes.__name__, exc, allow_403_info=True)

        if not agg_succeeded or not agg_codes:
            try:
                ntebuild_codes, ntebuild_expired = await self._fetch_ntebuild_codes()
                expired_codes.update(ntebuild_expired)
                agg_codes.extend(ntebuild_codes)
                succeeded += 1
                agg_succeeded = True
            except Exception as exc:
                last_exc = exc
                self._log_source_error(
                    self._fetch_ntebuild_codes.__name__, exc, allow_403_info=True
                )

        if not agg_succeeded or not agg_codes:
            try:
                pt_codes = await self._fetch_pockettactics_codes()
                agg_codes.extend(pt_codes)
                succeeded += 1
            except Exception as exc:
                last_exc = exc
                self._log_source_error(
                    self._fetch_pockettactics_codes.__name__, exc, allow_403_info=True
                )

        _append_unique(agg_codes, exclude_expired=True)

        for server in ("cn", "global"):
            try:
                official_codes = await self._fetch_official_codes(server)
                _append_unique(official_codes, exclude_expired=(server == "global"))
                succeeded += 1
            except Exception as exc:
                last_exc = exc
                self._log_source_error(f"_fetch_official_codes({server})", exc)

        if succeeded == 0 and last_exc is not None:
            raise RuntimeError(f"All NTE code sources failed: {last_exc}") from last_exc
        return all_codes

    async def fetch_maintenance(self) -> list[MaintenanceInfo]:
        all_maint: list[MaintenanceInfo] = []
        seen: set[tuple[str, datetime]] = set()
        succeeded = 0
        last_exc: Exception | None = None

        for server in ("cn", "global"):
            try:
                for item in await self._fetch_official_maintenance(server):
                    key = (item.server, item.start_time)
                    if key not in seen:
                        seen.add(key)
                        all_maint.append(item)
                succeeded += 1
            except Exception as exc:
                last_exc = exc
                logger.warning(
                    "NTE maintenance source (%s) failed: %s",
                    server,
                    format_http_error(exc),
                )

        if succeeded == 0 and last_exc is not None:
            raise RuntimeError(f"All NTE maintenance sources failed: {last_exc}") from last_exc
        return all_maint
