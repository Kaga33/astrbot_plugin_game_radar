from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

import httpx

from ..config import CN_TZ, get_code_ttl_days
from ..extractors import extract_codes, is_code_related, is_maintenance_title
from ..http_client import format_http_error, is_http_status
from ..logger import logger
from ..models import MaintenanceInfo, RedeemCode, ServerRegion
from ._taptap import official_posts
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
_Article = tuple[str, str, str]
_TAPTAP_HINT = re.compile(r"版本更新说明|更新预告|停服维护|维护公告|兑换码|礼包码|CDK")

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
            valid = [
                item for item in parsed
                if isinstance(item, dict)
                and str(item.get("cid", "")).isdigit()
                and item.get("title")
            ]
            if not parsed or valid:
                return valid
    raise ValueError("未找到有效的公告列表")


def _is_cn_maintenance(title: str) -> bool:
    if any(word in title for word in ("不停服", "不间断", "维护结束")):
        return False
    return is_maintenance_title(title) or any(
        word in title for word in ("版本更新", "维护", "预下载与更新预告")
    )


def _is_cn_relevant_bulletin(title: str) -> bool:
    return (
        _is_cn_maintenance(title)
        or is_code_related(title)
        or any(kw in title for kw in ("前瞻", "直播", "谢礼", "答谢", "兑换", "CDK"))
    )


def _is_global_relevant_bulletin(title: str) -> bool:
    return is_en_maintenance_title(title) or bool(_EN_CODE_HINT_RE.search(title))


class EndfieldAdapter(BaseGameAdapter):
    """Endfield official news, CN publisher posts, and global code aggregators."""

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
        self._menus: dict[str, list[dict[str, Any]]] = {}
        self._article_text: dict[str, str] = {}
        self._published_at: dict[str, datetime] = {}
        self._blocked: set[str] = set()
        self._tap_cache: list[_Article] | None = None

    async def _site_page(self, server: ServerRegion, url: str) -> str:
        if server in self._blocked:
            raise ValueError(f"{server} 官网本轮已跳过")
        try:
            # A 522 can consume the full timeout. Bound retries per phase and
            # allow the subsequent maintenance pass to retry just the misses.
            return await request_text(self.client, "GET", url, max_retries=1)
        except Exception as exc:
            if is_http_status(exc, 403) and server not in self._blocked:
                self._blocked.add(server)
                logger.info("终末地 %s 官网跳过：%s", server, format_http_error(exc))
            raise

    async def _fetch_site_articles(
        self,
        server: ServerRegion,
        predicate: Callable[[str], bool],
    ) -> list[_Article]:
        if server == "cn":
            list_url, detail_template = EF_CN_NEWS_URL, EF_CN_DETAIL_URL
        else:
            list_url, detail_template = EF_GLOBAL_NEWS_URL, EF_GLOBAL_DETAIL_URL
        if list_url not in self._menus:
            try:
                page = await self._site_page(server, list_url)
                self._menus[list_url] = _extract_bulletins_from_nextjs(page)
            except Exception:
                self.note_issue(f"{server}/官网列表")
                raise

        candidates: list[tuple[str, str]] = []
        seen: set[str] = set()
        for item in self._menus[list_url]:
            cid = str(item.get("cid") or "").strip()
            title = str(item.get("title") or "").strip()
            if cid in seen or not predicate(title):
                continue
            seen.add(cid)
            stamp = item.get("displayTime")
            if isinstance(stamp, int) and 0 < stamp < 10_000_000_000:
                self._published_at[detail_template.format(cid=cid)] = datetime.fromtimestamp(
                    stamp, CN_TZ
                )
            candidates.append((cid, title))

        async def _load(cid: str, title: str) -> _Article | None:
            url = detail_template.format(cid=cid)
            async with self._sem:
                try:
                    if url not in self._article_text:
                        raw = await self._site_page(server, url)
                        # Split Next.js flight chunks sometimes start with Javascript
                        # assets and only contain a fraction of the article. In that
                        # case the server-rendered HTML has the complete public post.
                        fragment = extract_nextjs_article_html(raw)
                        body = fragment if fragment.lstrip().startswith("<") else raw
                        text = strip_style_script_html(body)
                        if not text or not re.search(r"<(?:p|article|h[1-6])\b", body, re.I):
                            raise ValueError("公告详情缺少正文")
                        self._article_text[url] = text
                    return (title, url, self._article_text[url])
                except Exception as exc:
                    self.note_issue(f"{server}/官网详情")
                    logger.debug("终末地公告 %s 读取失败：%s", url, format_http_error(exc))
                    return None

        loaded = await asyncio.gather(*(_load(cid, title) for cid, title in candidates[:6]))
        articles = [art for art in loaded if art is not None]
        if candidates and not articles:
            raise ValueError(f"{server} 官网候选公告详情全部获取失败")
        return articles

    async def _get_tap_articles(self) -> list[_Article]:
        if self._tap_cache is not None:
            return self._tap_cache
        if "TapTap" in self._blocked:
            self.note_issue("cn/TapTap")
            raise ValueError("TapTap 本轮已跳过")
        articles: list[_Article] = []
        for page in range(1, 5):
            query = "type=official" if page == 1 else f"page={page}&type=official"
            try:
                async for title, text, url, published in official_posts(
                    self.client, "232326", query, _TAPTAP_HINT
                ):
                    if not timedelta(0) <= self.now - published <= timedelta(days=60):
                        continue
                    title = title.split(" - 明日方舟", 1)[0]
                    self._published_at[url] = published
                    articles.append((title, url, text))
            except Exception as exc:
                self.note_issue("cn/TapTap")
                if is_http_status(exc, 403):
                    self._blocked.add("TapTap")
                logger.info("终末地 TapTap 备源跳过：%s", format_http_error(exc))
                if not articles:
                    raise
                return articles
            if any(_is_cn_maintenance(title) for title, _, _ in articles):
                break
        self._tap_cache = articles
        return articles

    async def _get_cn_articles(self, *, maintenance: bool = False) -> list[_Article]:
        predicate = _is_cn_maintenance if maintenance else _is_cn_relevant_bulletin
        try:
            articles = await self._fetch_site_articles("cn", predicate)
        except Exception as exc:
            logger.debug("终末地国服公告读取失败：%s", format_http_error(exc))
            return await self._get_tap_articles()
        if (maintenance and not articles) or "cn/官网详情" in self.source_issues:
            try:
                articles.extend(await self._get_tap_articles())
            except Exception:
                # An incomplete backup must not discard successful primary articles.
                pass
        return articles

    async def _official_codes(
        self, articles: list[_Article], server: ServerRegion
    ) -> list[RedeemCode]:
        results: list[RedeemCode] = []
        cutoff = self.now - timedelta(days=get_code_ttl_days())
        for title, url, text in articles:
            if server == "cn":
                if not (is_code_related(title) or is_code_related(text)):
                    continue
            elif not (_EN_CODE_HINT_RE.search(title) or _EN_CODE_HINT_RE.search(text)):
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
            codes = await self.build_codes_from_text(
                title=title,
                text=filtered,
                source_url=url,
                server=server,
                channel=channel,
                structured_codes=candidates,
            )
            # Re-reading an old pinned announcement is not fresh evidence of validity.
            if self._published_at.get(url, self.now) < cutoff:
                codes = [code for code in codes if code.expire_at is not None]
            results.extend(codes)
        return results

    async def _fetch_cn_codes(self) -> list[RedeemCode]:
        return await self._official_codes(await self._get_cn_articles(), "cn")

    async def _fetch_global_official_codes(self) -> list[RedeemCode]:
        articles = await self._fetch_site_articles("global", _is_global_relevant_bulletin)
        return await self._official_codes(articles, "global")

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
        rows = parse_pockettactics_codes(page_html, now=self.now)
        for code, reward, channel, tags, li_text in rows:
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
        articles = await self._get_cn_articles(maintenance=True)
        results: list[MaintenanceInfo] = []
        # Keep the full compensation note ahead of duplicate pre-download notices.
        for title, url, text in sorted(articles, key=lambda row: "预下载" in row[0]):
            if not _is_cn_maintenance(title) or re.search(r"不停服更新|无需停服", text[:350]):
                continue
            # A pre-download notice can list both the download and the actual outage.
            if heading := re.search(r"(?:更新)?维护时间", text):
                text = text[heading.start() :]
            elif "预下载" in title:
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
        articles = await self._fetch_site_articles("global", is_en_maintenance_title)
        results: list[MaintenanceInfo] = []
        for title, url, text in sorted(articles, key=lambda row: "pre-download" in row[0].lower()):
            if re.search(
                r"without (?:server )?maintenance|no (?:server )?downtime", text[:350], re.I
            ):
                continue
            start, end = parse_english_maintenance_range(
                text, self.now, default_tz=CN_TZ, require_context=True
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
                logger.debug(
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
            self.record_expired(pw_expired, "global")
            _append_unique(prydwen_codes, exclude_expired=True)
            succeeded += 1
            prydwen_succeeded = True
            self.mark_authoritative_code_scope(EF_PRYDWEN_CODES_URL, "global")
        except Exception as exc:
            last_exc = exc
            self.note_issue("global/Prydwen")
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
                self.note_issue("global/PocketTactics")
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
                logger.debug(
                    "Endfield maintenance source %s failed: %s",
                    fetcher.__name__,
                    format_http_error(exc),
                )

        if succeeded == 0 and last_exc is not None:
            raise RuntimeError(f"All Endfield maintenance sources failed: {last_exc}") from last_exc
        return all_maint
