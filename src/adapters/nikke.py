from __future__ import annotations

import asyncio
import html
import re
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

import httpx

from ..config import CN_TZ
from ..extractors import extract_codes
from ..http_client import format_http_error, is_http_status, request_json
from ..logger import logger
from ..models import (
    MaintenanceInfo,
    RedeemCode,
    ServerRegion,
    is_legacy_ascii_code,
    is_valid_redeem_code,
)
from ._web_utils import (
    extract_en_compensation,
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

NIKKE_HAYASA_CODES_URL = "https://nikke.hayasa.link/cdk-list.json"
NIKKE_HAYASA_WEB_URL = "https://nikke.hayasa.link/#/announcement"
NIKKE_GG_CODES_URL = "https://nikke.gg/cd-keys-guide/"
NIKKE_GG_NEWS_URL = "https://nikke.gg/news/"
POCKETTACTICS_CODES_URL = "https://www.pockettactics.com/nikke/codes"

_HAYASA_EXPIRED_STATUSES = frozenset(
    {"已过期", "已失效", "失效", "expired", "invalid", "inactive", "dead"}
)
_HAYASA_ACTIVE_STATUSES = frozenset({"可用", "有效", "正常", "active", "available", "valid"})

_UTC9 = timezone(timedelta(hours=9))

_TABLE_RE = re.compile(r"<table[^>]*>(.*?)</table>", re.IGNORECASE | re.DOTALL)
_ROW_RE = re.compile(r"<tr[^>]*>(.*?)</tr>", re.IGNORECASE | re.DOTALL)
_CELL_RE = re.compile(r"<t[hd][^>]*>(.*?)</t[hd]>", re.IGNORECASE | re.DOTALL)

_NEWS_LINK_RE = re.compile(
    r'<h[23][^>]*class="[^"]*entry-title[^"]*"[^>]*>.*?<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
    re.IGNORECASE | re.DOTALL,
)
_LIMITED_RE = re.compile(r"(?:usage\s*limit|limited\s*(?:quantity|uses?)|限额|限量)", re.IGNORECASE)
_EXPIRED_STATUS_WORDS = (
    "expired",
    "invalid",
    "not working",
    "inactive",
    "max usage",
    "maxed",
    "limit reached",
    "fully redeemed",
    "redeemed",
    "outdated",
    "dead",
    "unknown",
    "unverified",
)
_PERMANENT_STATUS_WORDS = ("launch", "permanent", "forever", "always")
_REL_DATE_MDY_RE = re.compile(r"^(\d{1,2})/(\d{1,2})/(20\d{2})$")
_REL_DATE_YMD_RE = re.compile(r"^(20\d{2})-(\d{1,2})-(\d{1,2})$")
_REL_DATE_MY_RE = re.compile(r"^(\d{1,2})/(20\d{2})$")
_REL_DATE_Y_RE = re.compile(r"^(20\d{2})$")


def _parse_release_date(raw: str) -> datetime | None:
    cleaned = raw.strip()
    if not cleaned:
        return None
    if m := _REL_DATE_MDY_RE.fullmatch(cleaned):
        month, day, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
    elif m := _REL_DATE_YMD_RE.fullmatch(cleaned):
        year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
    elif m := _REL_DATE_MY_RE.fullmatch(cleaned):
        month, year, day = int(m.group(1)), int(m.group(2)), 1
    elif m := _REL_DATE_Y_RE.fullmatch(cleaned):
        year, month, day = int(m.group(1)), 1, 1
    else:
        return None
    try:
        return datetime(year, month, day, tzinfo=CN_TZ)
    except ValueError:
        return None


def _is_valid_hayasa_code(raw_code: str) -> bool:
    """Validate structured NIKKE CDK codes, supporting both ASCII and Chinese CN codes."""
    cleaned = raw_code.strip().upper()
    if not is_valid_redeem_code(cleaned):
        return False
    if is_legacy_ascii_code(cleaned):
        return is_valid_promo_code(cleaned)
    return True


def _clean_cell(raw_html: str) -> str:
    return " ".join(strip_style_script_html(raw_html).split())


def _merge_codes(existing: list[RedeemCode], incoming: list[RedeemCode]) -> list[RedeemCode]:
    by_key: dict[tuple[str, str], RedeemCode] = {(c.code, c.server): c for c in existing}
    for item in incoming:
        key = (item.code, item.server)
        prev = by_key.get(key)
        if prev is None:
            by_key[key] = item
            continue
        rewards = prev.rewards or item.rewards
        channel = prev.channel or item.channel
        expire_at = prev.expire_at or item.expire_at
        tags = list(dict.fromkeys([*prev.tags, *item.tags]))
        by_key[key] = prev.model_copy(
            update={
                "rewards": rewards,
                "channel": channel,
                "expire_at": expire_at,
                "tags": tags,
            }
        )
    return list(by_key.values())


class NikkeAdapter(BaseGameAdapter):
    """Adapter for GODDESS OF VICTORY: NIKKE (Global / CN)."""

    game_id = "nikke"
    display_name = "胜利女神：妮姬"
    aliases = ("妮姬", "nikke", "胜利女神")
    supported_servers = ("cn", "global")
    icon_filename = "nikke.png"
    authoritative_code_sources = (
        NIKKE_HAYASA_WEB_URL,
        NIKKE_HAYASA_CODES_URL,
        NIKKE_GG_CODES_URL,
        POCKETTACTICS_CODES_URL,
    )

    def __init__(
        self,
        client: httpx.AsyncClient,
        llm: LLMParser | None,
        now: datetime,
    ) -> None:
        super().__init__(client, llm, now)
        self._sem = asyncio.Semaphore(3)
        self._news_cache: list[tuple[str, str, str]] | None = None

    async def _fetch_nikke_gg_news_articles(self) -> list[tuple[str, str, str]]:
        """Fetch recent relevant nikke.gg news articles as (title, url, text)."""
        if self._news_cache is not None:
            return self._news_cache

        listing_html = await request_text(self.client, "GET", NIKKE_GG_NEWS_URL)
        candidates: list[tuple[str, str]] = []
        seen_urls: set[str] = set()
        for m in _NEWS_LINK_RE.finditer(listing_html):
            url = html.unescape(m.group(1)).strip()
            title = " ".join(strip_style_script_html(m.group(2)).split())
            if not url.startswith("https://nikke.gg/") or url in seen_urls:
                continue
            if is_en_maintenance_title(title) or any(
                kw in title.lower() for kw in ("cd key", "cd-key", "redeem", "livestream", "code")
            ):
                seen_urls.add(url)
                candidates.append((title, url))
            if len(candidates) >= 5:
                break

        async def _load(title: str, url: str) -> tuple[str, str, str] | None:
            async with self._sem:
                try:
                    page_html = await request_text(self.client, "GET", url)
                except Exception as exc:
                    logger.debug("NIKKE news detail failed (%s): %s", url, exc)
                    return None
                return (title, url, strip_style_script_html(page_html))

        loaded = await asyncio.gather(*(_load(t, u) for t, u in candidates))
        articles = [art for art in loaded if art is not None]
        self._news_cache = articles
        return articles

    async def _fetch_hayasa_codes(
        self,
    ) -> tuple[list[RedeemCode], set[tuple[str, ServerRegion]]]:
        """Fetch dual-server (CN + Global) structured CDK list from nikke.hayasa.link."""
        payload = await request_json(self.client, "GET", NIKKE_HAYASA_CODES_URL)
        if not isinstance(payload, dict):
            return [], set()
        raw_entries = payload.get("cdks")
        if not isinstance(raw_entries, list):
            return [], set()

        flat_items: list[tuple[str, dict[str, Any]]] = []
        for entry in raw_entries:
            if not isinstance(entry, dict):
                continue
            if entry.get("type") == "group" and isinstance(entry.get("cdks"), list):
                gname = str(entry.get("groupName") or "").strip()
                for sub in entry["cdks"]:
                    if isinstance(sub, dict):
                        flat_items.append((gname, sub))
            else:
                flat_items.append(("", entry))

        results: list[RedeemCode] = []
        expired_by_server: set[tuple[str, ServerRegion]] = set()
        seen: set[tuple[str, ServerRegion]] = set()

        for group_name, item in flat_items:
            raw_code = str(item.get("code") or "").strip()
            if not _is_valid_hayasa_code(raw_code):
                continue
            code = raw_code.upper()

            raw_servers = item.get("servers")
            mapped_servers: list[ServerRegion] = []
            if isinstance(raw_servers, list):
                for raw_srv in raw_servers:
                    s_low = str(raw_srv or "").strip().lower()
                    if s_low == "cn" and "cn" not in mapped_servers:
                        mapped_servers.append("cn")
                    elif s_low == "global" and "global" not in mapped_servers:
                        mapped_servers.append("global")
            if not mapped_servers:
                continue

            status_raw = str(item.get("status") or "").strip().lower()
            if status_raw in _HAYASA_EXPIRED_STATUSES or any(
                bad in status_raw for bad in ("过期", "失效", "expired", "invalid")
            ):
                for srv in mapped_servers:
                    expired_by_server.add((code, srv))
                continue
            if status_raw and status_raw not in _HAYASA_ACTIVE_STATUSES:
                continue

            name = str(item.get("name") or "").strip()
            note = str(item.get("note") or "").strip()
            reward = str(item.get("reward") or "").strip()
            created = str(item.get("created") or "").strip()
            context = f"{group_name} {name} {note}".strip()
            if is_single_use_code_line(context):
                continue

            channel = infer_channel(context, default="")
            tags = ["限额"] if _LIMITED_RE.search(context) else []
            if "常驻" in context or any(p in context.lower() for p in _PERMANENT_STATUS_WORDS):
                tags.append("常驻")
            else:
                created_dt = _parse_release_date(created)
                if created_dt is not None and (self.now - created_dt).days > 180:
                    tags.append("往期")

            label = group_name or name
            source_title = f"NIKKE CDK Tools · {label}" if label else "NIKKE CDK Tools"
            for srv in mapped_servers:
                key = (code, srv)
                if key in seen:
                    continue
                seen.add(key)
                built = await self.build_codes_from_text(
                    title=source_title,
                    text=context,
                    source_url=NIKKE_HAYASA_WEB_URL,
                    server=srv,
                    channel=channel,
                    tags=tags,
                    structured_codes=[(code, reward, None)],
                )
                results.extend(built)

        return results, expired_by_server

    async def _fetch_nikke_gg_codes(self) -> tuple[list[RedeemCode], set[str]]:
        page_html = await request_text(self.client, "GET", NIKKE_GG_CODES_URL)
        results: list[RedeemCode] = []
        expired_codes: set[str] = set()

        for table_match in _TABLE_RE.finditer(page_html):
            table_html = table_match.group(1)
            rows = _ROW_RE.findall(table_html)
            if not rows:
                continue

            header_cells = [_clean_cell(c).lower() for c in _CELL_RE.findall(rows[0])]
            if any("expired" in h for h in header_cells) and not any(
                "status" in h or "release" in h for h in header_cells
            ):
                for row_html in rows[1:]:
                    cells = [_clean_cell(c) for c in _CELL_RE.findall(row_html)]
                    if not cells:
                        continue
                    raw_expired = cells[0].strip()
                    if is_valid_promo_code(raw_expired):
                        expired_codes.add(raw_expired.upper())
                continue

            for row_html in rows[1:]:
                cells = [_clean_cell(c) for c in _CELL_RE.findall(row_html)]
                if len(cells) < 2:
                    continue
                raw_code = cells[0]
                reward = cells[1]
                release_date = cells[2] if len(cells) >= 3 else ""
                status_text = cells[3] if len(cells) >= 4 else ""
                row_summary = " ".join(cells)

                status_lower = status_text.lower()
                if any(bad in status_lower for bad in _EXPIRED_STATUS_WORDS):
                    if is_valid_promo_code(raw_code):
                        expired_codes.add(raw_code.strip().upper())
                    continue
                if is_single_use_code_line(row_summary):
                    continue
                if not is_valid_promo_code(raw_code):
                    continue

                channel = infer_channel(f"{reward} {status_text} {release_date}", default="")
                tags = ["限额"] if _LIMITED_RE.search(row_summary) else []
                if any(perm in status_lower for perm in _PERMANENT_STATUS_WORDS):
                    tags.append("常驻")
                else:
                    rel_dt = _parse_release_date(release_date)
                    if rel_dt is not None and (self.now - rel_dt).days > 180:
                        tags.append("往期")

                built = await self.build_codes_from_text(
                    title="NIKKE CD Keys Guide",
                    text=f"{raw_code} {reward} {status_text}",
                    source_url=NIKKE_GG_CODES_URL,
                    server="global",
                    channel=channel,
                    tags=tags,
                    structured_codes=[(raw_code.upper(), reward, None)],
                )
                results.extend(built)

        return results, expired_codes

    async def _fetch_pockettactics_codes(self) -> list[RedeemCode]:
        page_html = await request_text(self.client, "GET", POCKETTACTICS_CODES_URL)
        results: list[RedeemCode] = []
        for code, reward, channel, tags, li_text in parse_pockettactics_codes(page_html):
            results.extend(
                await self.build_codes_from_text(
                    title="PocketTactics NIKKE Codes",
                    text=li_text,
                    source_url=POCKETTACTICS_CODES_URL,
                    server="global",
                    channel=channel,
                    tags=tags,
                    structured_codes=[(code, reward, None)],
                )
            )
        return results

    async def _fetch_news_codes(self) -> list[RedeemCode]:
        articles = await self._fetch_nikke_gg_news_articles()
        results: list[RedeemCode] = []
        for title, url, text in articles:
            if not any(
                kw in title.lower() for kw in ("cd key", "cd-key", "redeem", "livestream", "code")
            ):
                continue
            filtered_lines = [ln for ln in text.splitlines() if not is_single_use_code_line(ln)]
            clean_text = "\n".join(filtered_lines)
            candidates = [
                (code, reward or "", None)
                for code, reward in extract_codes(clean_text)
                if is_valid_promo_code(code)
            ]
            if not candidates:
                continue
            channel = infer_channel(f"{title}\n{clean_text}", default="")
            tags = ["限额"] if _LIMITED_RE.search(clean_text) else []
            results.extend(
                await self.build_codes_from_text(
                    title=title,
                    text=clean_text,
                    source_url=url,
                    server="global",
                    channel=channel,
                    tags=tags,
                    structured_codes=candidates,
                )
            )
        return results

    async def fetch_codes(self) -> list[RedeemCode]:
        self.reset_authoritative_code_scopes()
        all_codes: list[RedeemCode] = []
        expired_global: set[str] = set()
        succeeded = 0
        hayasa_has_fresh_global = False
        gg_has_fresh_global = False
        last_exc: Exception | None = None

        # 1. Primary authoritative source: nikke.hayasa.link/cdk-list.json (CN + Global)
        try:
            hayasa_codes, hayasa_expired = await self._fetch_hayasa_codes()
            expired_global.update(code for code, srv in hayasa_expired if srv == "global")
            all_codes = _merge_codes(all_codes, hayasa_codes)
            succeeded += 1
            self.mark_authoritative_code_scope(NIKKE_HAYASA_WEB_URL, "cn", "global")
            self.mark_authoritative_code_scope(NIKKE_HAYASA_CODES_URL, "cn", "global")
            hayasa_has_fresh_global = any(
                c.server == "global" and "往期" not in c.tags for c in hayasa_codes
            )
            if hayasa_has_fresh_global:
                self.mark_authoritative_code_scope(NIKKE_GG_CODES_URL, "global")
                self.mark_authoritative_code_scope(POCKETTACTICS_CODES_URL, "global")
        except Exception as exc:
            last_exc = exc
            logger.warning(
                "NIKKE code source %s failed: %s",
                self._fetch_hayasa_codes.__name__,
                format_http_error(exc),
            )

        # 2. Secondary global source: nikke.gg (fallback if hayasa failed or lacks fresh global)
        if not hayasa_has_fresh_global:
            try:
                gg_codes, gg_expired = await self._fetch_nikke_gg_codes()
                expired_global.update(gg_expired)
                filtered_gg = [c for c in gg_codes if c.code not in expired_global]
                all_codes = _merge_codes(all_codes, filtered_gg)
                succeeded += 1
                self.mark_authoritative_code_scope(NIKKE_GG_CODES_URL, "global")
                gg_has_fresh_global = any("往期" not in c.tags for c in filtered_gg)
            except Exception as exc:
                last_exc = exc
                logger.warning(
                    "NIKKE code source %s failed: %s",
                    self._fetch_nikke_gg_codes.__name__,
                    format_http_error(exc),
                )

        # 3. Supplementary global news codes (filtered against known expired codes)
        try:
            news_codes = [c for c in await self._fetch_news_codes() if c.code not in expired_global]
            all_codes = _merge_codes(all_codes, news_codes)
            succeeded += 1
        except Exception as exc:
            last_exc = exc
            logger.warning(
                "NIKKE code source %s failed: %s",
                self._fetch_news_codes.__name__,
                format_http_error(exc),
            )

        # 4. Tertiary global fallback: PocketTactics (when primary/secondary lack fresh global)
        if not hayasa_has_fresh_global and not gg_has_fresh_global:
            try:
                pt_codes = [
                    c
                    for c in await self._fetch_pockettactics_codes()
                    if c.code not in expired_global
                ]
                all_codes = _merge_codes(all_codes, pt_codes)
                succeeded += 1
                self.mark_authoritative_code_scope(POCKETTACTICS_CODES_URL, "global")
            except Exception as exc:
                last_exc = exc
                summary = format_http_error(exc)
                if is_http_status(exc, 403):
                    logger.info(
                        "NIKKE code source %s skipped (HTTP 403, Cloudflare/WAF restricted): %s",
                        self._fetch_pockettactics_codes.__name__,
                        summary,
                    )
                else:
                    logger.warning(
                        "NIKKE code source %s failed: %s",
                        self._fetch_pockettactics_codes.__name__,
                        summary,
                    )

        if succeeded == 0 and last_exc is not None:
            raise RuntimeError(f"All NIKKE code sources failed: {last_exc}") from last_exc
        return all_codes

    async def fetch_maintenance(self) -> list[MaintenanceInfo]:
        try:
            articles = await self._fetch_nikke_gg_news_articles()
        except Exception as exc:
            raise RuntimeError(f"NIKKE maintenance source failed: {exc}") from exc

        results: list[MaintenanceInfo] = []
        seen: set[tuple[str, datetime]] = set()
        for title, url, text in articles:
            if not is_en_maintenance_title(title):
                continue
            start, end = parse_english_maintenance_range(
                text, self.now, default_tz=_UTC9, require_context=True
            )
            if start is None:
                continue
            key = (title, start)
            if key in seen:
                continue
            seen.add(key)
            end_estimated = end is None
            if end is None:
                end = start + timedelta(hours=4)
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
