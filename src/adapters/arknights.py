from __future__ import annotations

import asyncio
import json
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING, Any

import httpx

from ..config import CN_TZ, get_code_ttl_days
from ..extractors import extract_codes, is_code_related, is_maintenance_title
from ..http_client import format_http_error, is_http_status, request_json
from ..logger import logger
from ..models import MaintenanceInfo, RedeemCode, ServerRegion
from . import _gachafeed
from ._maintenance import build_english_maintenance
from ._web_utils import (
    _MONTH_NAMES_EXPR,
    _REGION_ONLY_RE,
    _parse_en_dt,
    extract_nextjs_article_html,
    infer_channel,
    is_en_maintenance_title,
    is_single_use_code_line,
    is_valid_promo_code,
    parse_english_maintenance_range,
    parse_iso_to_cn,
    request_text,
    strip_style_script_html,
)
from .base import BaseGameAdapter, MaintenanceWithdrawal, compute_maintenance_status

if TYPE_CHECKING:
    from ..llm_parser import LLMParser

AK_CN_NEWS_URL = "https://ak.hypergryph.com/api/news"
AK_CN_DETAIL_URL = "https://ak.hypergryph.com/news/{cid}"
AK_ANNOUNCE_META_URL = (
    "https://ak-conf.hypergryph.com/config/prod/announce_meta/Android/announcement.meta.json"
)
AK_GLOBAL_NEWS_URL = "https://www.arknights.global/api/resource/news/list"
AK_GLOBAL_WEB_URL = "https://www.arknights.global/news/{nid}"
AK_GLOBAL_POST = "https://x.com/ArknightsEN/status/"
AK_GLOBAL_WINDOW_AHEAD = timedelta(days=14)
AK_GLOBAL_REPOST_RSS = "https://arknights-global-news.tumblr.com/rss"
AK_GLOBAL_REPOST_JSON = "https://arknights-global-news.tumblr.com/api/read/json"
_REPOST_ACCOUNT = "arknights-global-news"
_REPOST_URL = re.compile(r"https://arknights-global-news\.tumblr\.com/post/(\d+)(?:/[\w-]+)?/?")
_OFFICIAL_POST = re.compile(
    r"""<a\b[^>]*\shref=["']https://(?:twitter|x)\.com/ArknightsEN/status/\d{16,20}["']""", re.I
)
_REPOST_WINDOW = re.compile(
    r"(?:\b(?:perform|conduct)(?: the following)? server maintenance on\s+"
    r"|\bmaintenance period:\s*)"
    r"([A-Za-z]+ \d{1,2}(?:, 20\d\d)?)(?:\s+from\s+|,\s*)"
    r"(\d{1,2}:\d{2})\s*(?:to|[–-])\s*(\d{1,2}:\d{2})\s*\(UTC\s*-\s*7\)", re.I,
)
_WITHDRAWAL_DAY = re.compile(
    rf"\b(?:{_MONTH_NAMES_EXPR})\.? \d{{1,2}}(?:, 20\d\d)?\b", re.I,
)
_WITHDRAWAL = re.compile(
    rf"\bmaintenance(?: (?:(?:originally )?scheduled )?(?:for|on) {_WITHDRAWAL_DAY.pattern})? "
    r"(?:(?:has been|is|was|will be) )?(?:cancelled|canceled|postponed)\b"
    r"|\bwe (?:have )?(?:cancelled|canceled|postponed) (?:the |our )?"
    r"(?:scheduled |planned |upcoming )?(?:server )?maintenance\b",
    re.I,
)
_REPOST_LIMIT = 50
_REPOST_LOOKBACK = timedelta(days=30)

_UTC_MINUS_7 = timezone(timedelta(hours=-7))
_EN_CODE_HINT_RE = re.compile(
    r"(?:redeem\s*code|gift\s*code|promo\s*code|coupon|livestream|special\s*program)",
    re.IGNORECASE,
)


def _is_ak_cn_maint_title(title: str) -> bool:
    if "维护结束" in title or "不停服" in title:
        return False
    return is_maintenance_title(title) or "闪断更新" in title or "停机维护" in title


def _is_ak_cn_code_title(title: str) -> bool:
    return is_code_related(title) or any(
        kw in title for kw in ("前瞻", "直播", "通讯", "兑换", "礼包", "CDK")
    )


def _published_at(row: dict[str, Any]) -> datetime | None:
    """Official news timestamps use seconds on CN and milliseconds on Global."""
    stamp = row.get("displayTime") or row.get("publishTime") or row.get("startTime")
    if not stamp:
        return None
    if not str(stamp).isdigit():
        return parse_iso_to_cn(str(stamp))
    try:
        value = int(stamp)
        return datetime.fromtimestamp(value / 1000 if value >= 10**12 else value, CN_TZ)
    except (ValueError, OSError, OverflowError):
        return None


class ArknightsAdapter(BaseGameAdapter):
    """Adapter for Arknights (CN Official + Announce Meta + Global Official)."""

    game_id = "arknights"
    display_name = "明日方舟"
    aliases = ("明日方舟", "方舟", "粥", "ak")
    supported_servers = ("cn", "global")
    icon_filename = "arknights.png"
    mirrored_maintenance_sources = (AK_GLOBAL_POST,)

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
        self._published: dict[str, datetime | None] = {}
        self._cn_issues: set[str] = set()
        self._meta_detail_failed = False

    async def _get_cn_articles(self) -> list[tuple[str, str, str, str]]:
        """Return recent relevant CN articles as (cid, title, url, clean_text)."""
        if self._cn_articles_cache is not None:
            self.source_issues.update(self._cn_issues)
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
                items = (data.get("data") or {}).get("list")
                if not isinstance(items, list):
                    raise ValueError("国服公告清单结构缺失")
                ok_cats += 1
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    cid = str(item.get("cid") or "").strip()
                    title = str(item.get("title") or "").strip()
                    if not cid or cid in seen_cids:
                        continue
                    if _is_ak_cn_maint_title(title) or _is_ak_cn_code_title(title):
                        seen_cids.add(cid)
                        self._published[AK_CN_DETAIL_URL.format(cid=cid)] = _published_at(item)
                        candidates.append((cid, title))
            except Exception as exc:
                last_exc = exc
                self._cn_issues.add(f"cn/{cat}")
                self.note_issue(f"cn/{cat}")
                logger.warning("AK CN news (%s) failed: %s", cat, format_http_error(exc))

        if ok_cats == 0 and last_exc is not None:
            raise last_exc

        async def _load(cid: str, title: str) -> tuple[str, str, str, str] | None:
            url = AK_CN_DETAIL_URL.format(cid=cid)
            async with self._sem:
                try:
                    raw_html = await request_text(self.client, "GET", url)
                except Exception as exc:
                    self._cn_issues.add("cn/detail")
                    self.note_issue("cn/detail")
                    logger.debug("AK CN detail %s failed: %s", cid, format_http_error(exc))
                    return None
                article_html = extract_nextjs_article_html(raw_html) or raw_html
                text = strip_style_script_html(article_html)
                return (cid, title, url, text)

        loaded = await asyncio.gather(*(_load(cid, title) for cid, title in candidates[:8]))
        articles = [art for art in loaded if art is not None]
        if candidates and not articles:
            raise ValueError("国服公告详情全部不可用")
        self._cn_articles_cache = articles
        return articles

    async def _get_meta_articles(self) -> list[tuple[str, str, str]]:
        """Return relevant in-game announcement backup items as (title, url, clean_text)."""
        if self._meta_articles_cache is not None:
            if self._meta_detail_failed:
                self.note_issue("cn/meta-detail")
            return self._meta_articles_cache

        data = await request_json(self.client, "GET", AK_ANNOUNCE_META_URL)
        announce_list = data.get("announceList")
        if not isinstance(announce_list, list):
            raise ValueError("游戏内公告清单结构缺失")
        candidates: list[tuple[str, str]] = []
        for item in announce_list:
            if not isinstance(item, dict) or not item.get("isWebUrl"):
                continue
            title = " ".join(str(item.get("title") or "").split())
            url = str(item.get("webUrl") or "").strip()
            if not url:
                continue
            if _is_ak_cn_maint_title(title) or _is_ak_cn_code_title(title):
                self._published[url] = _published_at(item)
                candidates.append((title, url))

        async def _load(title: str, url: str) -> tuple[str, str, str] | None:
            async with self._sem:
                try:
                    raw_html = await request_text(self.client, "GET", url)
                except Exception as exc:
                    self._meta_detail_failed = True
                    self.note_issue("cn/meta-detail")
                    logger.debug("AK meta detail %s failed: %s", url, format_http_error(exc))
                    return None
                return (title, url, strip_style_script_html(raw_html))

        loaded = await asyncio.gather(*(_load(t, u) for t, u in candidates[:5]))
        articles = [art for art in loaded if art is not None]
        if candidates and not articles:
            raise ValueError("游戏内公告详情全部不可用")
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
        rows = (data.get("data") or {}).get("rows")
        if not isinstance(rows, list):
            raise ValueError("国际服公告清单结构缺失")
        clean_rows = [r for r in rows if isinstance(r, dict)]
        self._global_rows_cache = clean_rows
        return clean_rows

    async def _article_codes(
        self, title: str, url: str, text: str, server: ServerRegion, published: datetime | None
    ) -> list[RedeemCode]:
        if server == "cn":
            if not (is_code_related(title) or is_code_related(text)):
                return []
        elif not (_EN_CODE_HINT_RE.search(title) or _EN_CODE_HINT_RE.search(text)):
            return []
        filtered = "\n".join(ln for ln in text.splitlines() if not is_single_use_code_line(ln))
        candidates = [
            (code, reward or "", None)
            for code, reward in extract_codes(filtered)
            if is_valid_promo_code(code)
        ]
        if not candidates or (published and published > self.now):
            return []
        codes = await self.build_codes_from_text(
            title=title,
            text=filtered,
            source_url=url,
            server=server,
            channel=infer_channel(f"{title}\n{filtered}", default=""),
            structured_codes=candidates,
            published_at=published,
        )
        if published and self.now - published > timedelta(days=get_code_ttl_days()):
            return [item for item in codes if item.expire_at is not None]
        return codes

    async def _fetch_cn_codes(self) -> list[RedeemCode]:
        results: list[RedeemCode] = []
        for _, title, url, text in await self._get_cn_articles():
            results.extend(
                await self._article_codes(title, url, text, "cn", self._published.get(url))
            )
        return results

    async def _fetch_meta_codes(self) -> list[RedeemCode]:
        results: list[RedeemCode] = []
        for title, url, text in await self._get_meta_articles():
            results.extend(
                await self._article_codes(title, url, text, "cn", self._published.get(url))
            )
        return results

    async def _fetch_global_codes(self) -> list[RedeemCode]:
        results: list[RedeemCode] = []
        for row in await self._get_global_rows():
            title = str(row.get("title") or "").strip()
            text = strip_style_script_html(str(row.get("content") or ""))
            url = AK_GLOBAL_WEB_URL.format(nid=row.get("id"))
            results.extend(
                await self._article_codes(title, url, text, "global", _published_at(row))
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
            info = build_english_maintenance(
                game_id=self.game_id, now=self.now, title=title, text=text,
                source_url=AK_GLOBAL_WEB_URL.format(nid=row.get("id")),
                default_tz=_UTC_MINUS_7, default_hours=6, published=_published_at(row),
            )
            if info:
                results.append(info)
        return results

    def _parse_global_repost(
        self, link: str, published: datetime, body: str
    ) -> MaintenanceInfo | None:
        """Only accept dated ArknightsEN notices, never event/banners or other regions."""
        if (
            published.tzinfo is None or published > self.now
            or not _REPOST_URL.fullmatch(link) or not _OFFICIAL_POST.search(body)
        ):
            return None
        text = " ".join(strip_style_script_html(body).split())
        return self._repost_window(link, published, text)

    def _repost_window(
        self, link: str, published: datetime, text: str,
    ) -> MaintenanceInfo | None:
        if re.search(
            r"\b(?:not|never)\s+(?:perform|conduct)|cancel(?:led|ed)|"
            r"postponed|maintenance has ended|no (?:server )?maintenance",
            text, re.I,
        ):
            return None
        windows = list(_REPOST_WINDOW.finditer(text))
        if len(windows) != 1:
            return None
        window = windows[0]
        start, end = parse_english_maintenance_range(
            f"{window[1]} {window[2]} - {window[3]} (UTC-7)", published,
            default_tz=_UTC_MINUS_7,
        )
        if (
            not start or not end or not timedelta(0) < end - start < timedelta(hours=24)
            or start < self.now - _REPOST_LOOKBACK
            or not -timedelta(days=1) <= start - published <= AK_GLOBAL_WINDOW_AHEAD
        ):
            return None
        return MaintenanceInfo(
            game_id=self.game_id, server="global", title="国际服停服维护（官号公告转载）",
            source_url=link, start_time=start, end_time=end, updated_at=self.now,
            status=compute_maintenance_status(self.now, start, end),
        )

    async def global_announcements(
        self, *, max_age: timedelta = timedelta(days=1),
    ) -> list[tuple[MaintenanceInfo, datetime]]:
        """Return scheduled ArknightsEN windows with the original announcement times."""
        self.cancelled_posts.clear()
        payload = await _gachafeed.read_feed(self)
        feed = _gachafeed.game_feed(payload, self.game_id, self.now, max_age=max_age)
        # A mirror can replay an old edit. Use the feed's validated observation
        # time, not the local request time or the original post's creation time.
        generated = _gachafeed.timestamp(payload["generatedAt"])
        assert generated is not None  # validated by game_feed
        observed = min(self.now, generated)
        windows = {}
        withdrawals = {}
        for post in _gachafeed.official_posts(feed, self.game_id, self.now):
            if not re.fullmatch(r"https://x\.com/ArknightsEN/status/\d{16,20}", post.url):
                continue
            text = " ".join(post.text.split())
            if (
                not text.startswith("Dear Doctor") or _REGION_ONLY_RE.search(text)
                or post.published > observed
            ):
                continue
            if withdrawal := _WITHDRAWAL.search(text):
                # An edit can quote an old plan, speculate, or name another day.
                # Scope date-only edits in the server's UTC-7 calendar.
                before = re.split(r"[.!?]", text[:withdrawal.start()])[-1]
                after = re.split(r"[.!]", text[withdrawal.end():])[0]
                if "?" in after or re.search(
                    r"\b(?:if|whether|unless|not|never|rumou?r|previous|last|next)\b",
                    before + " " + after, re.I,
                ):
                    continue
                days = _WITHDRAWAL_DAY.findall(text)
                day_start = None
                if days:
                    day_start = _parse_en_dt(f"{days[0]} 00:00", _UTC_MINUS_7, post.published)
                    if not day_start or len(days) != 1:
                        continue
                window = None
                if _REPOST_WINDOW.search(text):
                    window = self._repost_window(
                        post.url, post.published, _WITHDRAWAL.sub("", text),
                    )
                    if not window:
                        continue
                elif re.search(r"\d", _WITHDRAWAL_DAY.sub("", text)):
                    # Do not silently treat an unparsed date or time as undated.
                    continue
                withdrawals[post.url] = MaintenanceWithdrawal(
                    "global", post.url, post.published, observed,
                    window.start_time if window else None, day_start,
                )
                continue
            if row := self._repost_window(post.url, post.published, text):
                row.updated_at = observed
                windows.setdefault(row.start_time, (row, post.published))
        self.cancelled_posts.update(withdrawals)
        return [item for item in windows.values() if item[0].source_url not in withdrawals]

    async def _fetch_global_social(self) -> list[MaintenanceInfo]:
        return [row for row, _ in await self.global_announcements()]

    async def _fetch_repost_page(self, offset: int) -> tuple[list[MaintenanceInfo], bool]:
        params = {"start": offset} if offset else {}
        params["num"] = _REPOST_LIMIT
        page = await request_text(
            self.client, "GET", AK_GLOBAL_REPOST_JSON, params=params, max_retries=1,
            follow_redirects=False,
        )
        if len(page) > 2_000_000:
            raise ValueError("国际服公告转载响应过大")
        payload = re.fullmatch(r"\s*var\s+tumblr_api_read\s*=\s*(\{.*\})\s*;?\s*", page, re.S)
        if not payload:
            raise ValueError("国际服公告转载数据格式异常")
        data = json.loads(payload[1])
        posts = data.get("posts")
        if (
            (data.get("tumblelog") or {}).get("name") != _REPOST_ACCOUNT
            or data.get("posts-start") != offset
            or not isinstance(posts, list) or not posts or len(posts) > _REPOST_LIMIT
        ):
            raise ValueError("国际服转载账号或分页结构异常")

        results: list[MaintenanceInfo] = []
        dates: list[datetime] = []
        for row in posts:
            if not isinstance(row, dict) or not isinstance(row.get("unix-timestamp"), int):
                continue
            try:
                published = datetime.fromtimestamp(row["unix-timestamp"], CN_TZ)
            except (OverflowError, OSError, ValueError):
                continue
            if published > self.now:
                continue
            owner = row.get("tumblelog")
            link = str(row.get("url") or "")
            post = _REPOST_URL.fullmatch(link)
            if (
                not post or post[1] != str(row.get("id"))
                or not isinstance(owner, dict) or owner.get("name") != _REPOST_ACCOUNT
            ):
                continue
            dates.append(published)
            if row.get("type") != "regular" or row.get("is-submission") is not False:
                continue
            body = str(row.get("regular-body") or "")
            if info := self._parse_global_repost(link, published, body):
                results.append(info)
        if not dates or (offset == 0 and max(dates) < self.now - _REPOST_LOOKBACK):
            raise ValueError("国际服转载无近期时间记录")
        total = data.get("posts-total")
        needs_more = (
            len(posts) == _REPOST_LIMIT
            and min(dates) > self.now - _REPOST_LOOKBACK - timedelta(days=1)
            and (not isinstance(total, int) or total > offset + len(posts))
        )
        return results, needs_more

    async def _fetch_repost_rss(self) -> list[MaintenanceInfo]:
        feed = await request_text(
            self.client, "GET", AK_GLOBAL_REPOST_RSS, max_retries=1, follow_redirects=False,
        )
        if len(feed) > 2_000_000 or "<!DOCTYPE" in feed.upper():
            raise ValueError("异常的维护公告 RSS")
        channel = ET.fromstring(feed).find("channel")
        if channel is None or channel.find("item") is None:
            raise ValueError("维护公告 RSS 缺少条目")
        results: list[MaintenanceInfo] = []
        for row in channel.findall("item"):
            try:
                published = parsedate_to_datetime(row.findtext("pubDate") or "")
            except (TypeError, ValueError, OverflowError):
                continue
            info = self._parse_global_repost(
                row.findtext("link") or "", published, row.findtext("description") or ""
            )
            if info:
                results.append(info)
        return results

    async def _fetch_global_reposts(self) -> list[MaintenanceInfo]:
        """At most two archive pages for the recent window. RSS is a shorter fallback."""
        try:
            results, needs_more = await self._fetch_repost_page(0)
        except Exception as exc:
            self.note_issue("global/Tumblr JSON")
            if is_http_status(exc, 403):
                raise
            logger.debug("AK 国际服转载转用 RSS：%s", format_http_error(exc))
            return await self._fetch_repost_rss()
        if needs_more:
            try:
                extra, _ = await self._fetch_repost_page(_REPOST_LIMIT)
                results.extend(extra)
            except Exception as exc:
                self.note_issue("global/Tumblr 分页")
                logger.info("AK 国际服转载分页跳过：%s", format_http_error(exc))
        # The initial mandatory-update notice and the reminder share a start time.
        return list({item.start_time: item for item in reversed(results)}.values())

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
                self.note_issue(fetcher.__name__.removeprefix("_fetch_"))
                logger.warning(
                    "Arknights code source %s failed: %s", fetcher.__name__, format_http_error(exc)
                )

        if succeeded == 0 and last_exc is not None:
            raise RuntimeError(
                f"All Arknights code sources failed: {format_http_error(last_exc)}"
            ) from last_exc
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
            self._fetch_global_social,
            self._fetch_global_reposts,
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
                if fetcher == self._fetch_global_social:
                    _gachafeed.note_failure(self, exc)
                    continue
                self.note_issue(fetcher.__name__.removeprefix("_fetch_"))
                log = logger.info if is_http_status(exc, 403) else logger.warning
                log("Arknights maintenance %s failed: %s", fetcher.__name__, format_http_error(exc))

        if succeeded == 0 and last_exc is not None:
            raise RuntimeError(
                f"All Arknights maintenance sources failed: {format_http_error(last_exc)}"
            ) from last_exc
        return all_maint
