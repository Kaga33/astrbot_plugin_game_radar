from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any

from ..config import CN_TZ
from ..extractors import extract_codes, html_to_text
from ..http_client import format_http_error, is_http_status, request_json
from ..logger import logger
from ..models import MaintenanceInfo, RedeemCode
from ._taptap import official_posts
from ._web_utils import (
    _REGION_ONLY_RE,
    _closest_year_tz,
    _parse_en_dt,
    _parse_tz_token,
    extract_en_compensation,
    infer_channel,
    is_en_maintenance_title,
    is_single_use_code_line,
    is_valid_promo_code,
    parse_english_maintenance_range,
    parse_iso_to_cn,
    parse_pockettactics_codes,
    request_text,
)
from .base import compute_maintenance_status
from .kuro_base import _NO_DOWNTIME, BaseKuroAdapter, _has_kuro_outage, _parse_menu_time

PGR_POCKETTACTICS_CODES_URL = "https://www.pockettactics.com/punishing-gray-raven/codes"
PGR_GLOBAL_CDN = "https://media-cdn-zspms.kurogame.net/pnswebsite/website2.0/json/G167"
PGR_GACHAFEED = "https://gachafeed.moe/api/feed?games=pgr"


_G167_SCOPE = "global/G167"
_G167_CODE_TITLE = re.compile(
    r"redeem|redemption code|gift code|live\s*stream|promo code|coupon code|special program", re.I
)
_CN_CODE_LABEL = re.compile(r"兑换码|礼包码|前瞻码|直播码|福利码|激活码|口令码")
_CN_CODE_TITLE = re.compile(rf"{_CN_CODE_LABEL.pattern}|前瞻直播|特别节目|直播回顾")
_CN_DAY_ONLY = re.compile(
    r"(?:截止至?|截至|有效期至)\s*(?:(20\d{2})年)?(\d{1,2})月(\d{1,2})[日号]"
    r"(?!\s*\d{1,2}[:：])"
)
_CN_OTHER_SERVER = re.compile(
    r"国际服|海外服|港澳台|台服|臺服|日服|韩服|美服|欧服|东南亚服|非国服|国服(?:不可用|除外)"
    r"|\b(?:Global|TW|KR|JP|Taiwan|Japan|Korea)[\s-]*(?:server|only|exclusive)\b",
    re.I,
)
_G167_REWARDS = re.compile(r"following compensation via mail:\s*([^\n]{2,180})", re.I)
_INVITE = re.compile(
    r"邀请码|邀请链接|回归(?:活动|码|组队|招募|邀请|召集)|组队码|召集码|"
    r"invite[_ ]?code|referral code|returning player",
    re.I,
)
_G167_EXPIRY = re.compile(
    r"(?:valid (?:until|through)|expir(?:es?|y|ation)(?: date| time| on| at)?)\s*:?\s*"
    r"([^\n]{5,50}?)\s*\(?(UTC(?:\s*[+-]\s*\d{1,2})?|GMT)\b",
    re.I,
)


def _g167_expiry(text: str, posted: datetime) -> datetime | None:
    for match in _G167_EXPIRY.finditer(text):
        end = _parse_en_dt(match[1], _parse_tz_token(match[2], UTC), posted)
        if end:
            return end.astimezone(CN_TZ)
    return None


def _past_coupon_day(text: str, posted: datetime, now: datetime) -> bool:
    """Discard elapsed date-only offers without inventing a precise cutoff hour."""
    for line in text.splitlines():
        if not _CN_CODE_LABEL.search(line):
            continue
        if m := _CN_DAY_ONLY.search(line):
            day = _closest_year_tz(int(m[2]), int(m[3]), 0, 0, 0, CN_TZ, posted)
            if day and m[1]:
                try:
                    day = day.replace(year=int(m[1]))
                except ValueError:
                    continue
            if day and day.date() < now.date():
                return True
    return False


def _public_code_text(text: str) -> str:
    """Do not let the code extractor carry its context into an invitation block."""
    lines = []
    skip = False
    for line in text.splitlines():
        if _INVITE.search(line) or is_single_use_code_line(line):
            skip = True
            lines.append("")
        elif not skip or _CN_CODE_LABEL.search(line) or _G167_CODE_TITLE.search(line):
            skip = False
            lines.append(line)
    return "\n".join(lines)


def _feed_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not re.search(r"(?:Z|[+-]\d\d:\d\d)$", value):
        return None
    return parse_iso_to_cn(value)


def _verified_global_codes(payload: dict[str, Any], now: datetime) -> list[RedeemCode]:
    """GachaFeed pools several regions. Require the actual Global announcement too."""
    stamp = _feed_timestamp(payload.get("generatedAt"))
    if not stamp or not -timedelta(minutes=5) <= now - stamp <= timedelta(days=1):
        raise ValueError("GachaFeed 获取时间缺失或过旧")
    feed = payload["games"]["pgr"]
    rows = feed.get("codes")
    posts = feed.get("x")
    if not isinstance(rows, list) or not isinstance(posts, list):
        raise ValueError("GachaFeed 兑换码或官号列表缺失")
    official = []
    for post in posts:
        if not isinstance(post, dict) or post.get("game") != "pgr":
            continue
        link = str(post.get("url") or "")
        match = re.fullmatch(r"https://x\.com/PGR_GLOBAL/status/(\d+)", link)
        posted = _feed_timestamp(post.get("publishedAt"))
        if not match or match[1] != str(post.get("id")) or not posted:
            continue
        text = str(post.get("title") or "")
        if not text or not timedelta(0) <= now - posted <= timedelta(days=30):
            continue
        official.append((link, posted, text))
    if not official:
        raise ValueError("GachaFeed 未含可核实的战双国际服原帖")

    result = []
    for row in rows:
        if not isinstance(row, dict) or row.get("game") != "pgr" or row.get("status") != "active":
            continue
        code = str(row.get("code") or "").strip()
        end = _feed_timestamp(row.get("expiresAt"))
        first = _feed_timestamp(row.get("firstSeenAt"))
        sources = row.get("sources")
        if (
            not is_valid_promo_code(code) or code != code.upper()
            or not isinstance(sources, list) or "x-codes" not in sources
            or row.get("reports") != 0 or row.get("expiredReason")
            or not first or not end or not first <= now < end
        ):
            continue
        # Neither an account name in the site's footer nor an unrelated
        # Global post is evidence that a JP or KR code works on Global.
        label = re.compile(
            r"(?i:\b(?:gift|redemption|redeem|promo|coupon)\s+code\b\s*[:：-]?\s*)"
            + re.escape(code) + r"(?!\w)"
        )
        for url, posted, text in official:
            if abs(first - posted) > timedelta(days=2) or not label.search(text):
                continue
            if _REGION_ONLY_RE.search(text) or _INVITE.search(text):
                continue
            if is_single_use_code_line(text) or re.search(r"\b(?:CN|TW|JP|KR)\b", text, re.I):
                continue
            if re.search(
                r"\b(?:expired|invalid|cancel(?:led|ed)|unavailable|"
                r"(?:not|no longer) (?:valid|available|redeemable))\b", text, re.I,
            ):
                continue
            if _G167_EXPIRY.search(text) and _g167_expiry(text, posted) != end:
                continue
            result.append(RedeemCode(
                game_id="pgr", server="global", code=code, expire_at=end,
                rewards=str(row.get("rewards") or ""), source_url=url,
                source_title="战双国际服官号（GachaFeed 转载）",
                first_seen_at=now, updated_at=now,
            ))
            break
    return result


class PGRAdapter(BaseKuroAdapter):
    game_id = "pgr"
    display_name = "战双帕弥什"
    aliases = ("战双", "pgr", "帕弥什")
    supported_servers = ("cn", "global")
    icon_filename = "pgr.png"
    authoritative_code_sources = (PGR_POCKETTACTICS_CODES_URL,)
    _global_menu: list[dict[str, Any]] | None = None

    article_menu_url = (
        "https://media-cdn-zspms.kurogame.com/pnswebsite/website2.0/json/G144/ArticleMenu.json"
    )
    article_detail_url = (
        "https://media-cdn-zspms.kurogame.com/pnswebsite/website2.0/json/G144/article/{aid}.json"
    )
    article_web_url = "https://pns.kurogames.com/news/{aid}"
    kurobbs_game_id = "2"
    kurobbs_forum_ids = ("3", "2", "9")
    kurobbs_post_url = "https://www.kurobbs.com/pns/post/{pid}"
    kurobbs_official_uids = frozenset({"10001001"})
    kurobbs_official_names = frozenset({"战双帕弥什", "赛利卡"})

    async def _global_articles(
        self, *, maintenance: bool
    ) -> list[tuple[str, str, str, datetime | None]]:
        if _G167_SCOPE in self._blocked:
            raise ValueError("G167 本轮已跳过")
        if self._global_menu is None:
            self._global_menu = await self._load_article_menu(
                f"{PGR_GLOBAL_CDN}/ArticleMenu.json", _G167_SCOPE
            )
        articles: list[tuple[str, str, str, datetime | None]] = []
        candidates = 0
        for row in self._global_menu:
            aid = str(row["articleId"])
            title = str(row["articleTitle"])
            posted = _parse_menu_time(row.get("startTime") or row.get("createTime"))
            if posted and (posted > self.now or self.now - posted > timedelta(days=60)):
                continue
            if maintenance:
                if not is_en_maintenance_title(title) or _NO_DOWNTIME.search(title):
                    continue
            elif not _G167_CODE_TITLE.search(title):
                continue
            candidates += 1
            detail = await self._fetch_article_detail(
                aid, scope=_G167_SCOPE, template=f"{PGR_GLOBAL_CDN}/article/{{aid}}.json"
            )
            if detail and str(detail.get("gameId", "G167")) == "G167":
                posted = posted or _parse_menu_time(detail.get("startTime"))
                text = html_to_text(
                    re.sub(
                        r"<(s|strike|del)\b[^>]*>.*?</\1\s*>",
                        "",
                        detail["articleContent"],
                        flags=re.S | re.I,
                    )
                )
                if text.strip():
                    articles.append((title, text, f"https://pgr.kurogame.net/news/{aid}", posted))
                else:
                    self.note_issue("global/G167详情")
            else:
                self.note_issue("global/G167详情")
            if candidates >= 3 or _G167_SCOPE in self._blocked:
                break
        if candidates and not articles:
            raise ValueError("战双国际服候选公告详情全部失败")
        return articles

    async def _fetch_extra_maintenance(
        self,
    ) -> tuple[list[MaintenanceInfo], int, Exception | None]:
        results: list[MaintenanceInfo] = []
        try:
            for title, text, url, posted in await self._global_articles(maintenance=True):
                if not _has_kuro_outage(title, text) or _REGION_ONLY_RE.search(
                    f"{title}\n{text[:500]}"
                ):
                    continue
                start, end = parse_english_maintenance_range(
                    text[:1000], posted or self.now, require_context=True
                )
                if not start or not end or not timedelta(0) < end - start <= timedelta(days=1):
                    continue
                compensation = extract_en_compensation(text[:1500])
                if not compensation and (reward := _G167_REWARDS.search(text[:1500])):
                    compensation = reward[1].strip()
                results.append(
                    MaintenanceInfo(
                        game_id=self.game_id,
                        server="global",
                        title=title,
                        source_url=url,
                        start_time=start,
                        end_time=end,
                        updated_at=self.now,
                        status=compute_maintenance_status(self.now, start, end),
                        compensation=compensation,
                    )
                )
            return results, 1, None
        except Exception as exc:
            self.note_issue("global/G167")
            logger.debug("战双国际服公告跳过：%s", format_http_error(exc))
            return results, 0, exc

    async def _fetch_extra_codes(
        self,
        existing_cn_codes: list[RedeemCode],
    ) -> tuple[list[RedeemCode], int, Exception | None]:
        results: list[RedeemCode] = []
        succeeded = 0
        # Each official channel may publish a different subset during a livestream.
        try:
            async for title, text, url, posted in official_posts(
                self.client,
                "130651",
                "type=official",
                _CN_CODE_TITLE,
            ):
                if not timedelta(0) <= self.now - posted <= timedelta(days=30):
                    continue
                if _CN_OTHER_SERVER.search(f"{title}\n{text}") or not _CN_CODE_LABEL.search(text):
                    continue
                if _past_coupon_day(f"{title}\n{text}", posted, self.now):
                    continue
                filtered = _public_code_text(text)
                results.extend(
                    await self.build_codes_from_text(
                        title=title,
                        text=filtered,
                        source_url=url,
                        server="cn",
                        published_at=posted,
                        channel=infer_channel(title, default="TapTap"),
                    )
                )
            succeeded += 1
        except Exception as exc:
            self.note_issue("cn/TapTap")
            logger.info("战双国服 TapTap 跳过：%s", format_http_error(exc))
        try:
            for title, text, url, posted in await self._global_articles(maintenance=False):
                if _REGION_ONLY_RE.search(f"{title}\n{text}"):
                    continue
                filtered = _public_code_text(text)
                normalized = re.sub(
                    r"\b(?:redemption|coupon|promo) codes?\s*:",
                    "Redeem code:",
                    filtered,
                    flags=re.I,
                )
                expiry = _g167_expiry(normalized, posted or self.now)
                if not expiry and (not posted or _G167_EXPIRY.search(normalized)):
                    continue
                candidates = [
                    (code, reward or "", expiry)
                    for code, reward in extract_codes(normalized)
                    if is_valid_promo_code(code)
                ]
                results.extend(
                    await self.build_codes_from_text(
                        title=title,
                        text=normalized,
                        source_url=url,
                        server="global",
                        published_at=posted,
                        channel=infer_channel(title),
                        structured_codes=candidates,
                    )
                )
            succeeded += 1
        except Exception as exc:
            self.note_issue(_G167_SCOPE)
            logger.debug("战双国际服兑换码官网跳过：%s", format_http_error(exc))
        try:
            feed = await request_json(self.client, "GET", PGR_GACHAFEED, max_retries=1)
            results.extend(_verified_global_codes(feed, self.now))
            # This is a rolling window of posts, not a server-wide retirement list.
            succeeded += 1
        except Exception as exc:
            self.note_issue("global/GachaFeed")
            logger.info("战双国际服 GachaFeed 跳过：%s", format_http_error(exc))
        try:
            page_html = await request_text(self.client, "GET", PGR_POCKETTACTICS_CODES_URL)
            rows = parse_pockettactics_codes(page_html, now=self.now)
        except Exception as exc:
            self.note_issue("global/PocketTactics")
            summary = format_http_error(exc)
            if isinstance(exc, ValueError):
                logger.debug("战双国际服备源过旧或不完整：%s", summary)
            elif is_http_status(exc, 403):
                logger.info(
                    "[%s] PocketTactics 国际服源跳过 (HTTP 403): %s",
                    self.game_id,
                    summary,
                )
            else:
                logger.warning(
                    "[%s] PocketTactics 国际服兑换码抓取失败：%s",
                    self.game_id,
                    summary,
                )
            return results, succeeded, exc

        for code, reward, channel, tags, li_text in rows:
            results.extend(
                await self.build_codes_from_text(
                    title="PocketTactics Punishing: Gray Raven Codes",
                    text=li_text,
                    source_url=PGR_POCKETTACTICS_CODES_URL,
                    server="global",
                    channel=channel,
                    tags=tags,
                    structured_codes=[(code, reward, None)],
                )
            )
        self.mark_authoritative_code_scope(PGR_POCKETTACTICS_CODES_URL, "global")
        return results, succeeded + 1, None
