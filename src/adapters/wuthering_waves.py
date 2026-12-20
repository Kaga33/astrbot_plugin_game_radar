from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from ..config import CN_TZ, get_code_ttl_days
from ..extractors import extract_version, html_to_text
from ..http_client import format_http_error, is_http_status
from ..logger import logger
from ..models import MaintenanceInfo, RedeemCode
from ._web_utils import (
    _PRYDWEN_ATTR_RE,
    _PRYDWEN_CARD_RE,
    _REGION_ONLY_RE,
    build_ali213_search_url,
    extract_ali213_cn_scoped_text,
    extract_ali213_codes,
    extract_ali213_summary_reward,
    extract_en_compensation,
    fetch_ali213_cn_articles,
    has_positive_both_signal,
    has_positive_cn_signal,
    infer_channel,
    is_en_maintenance_title,
    is_valid_promo_code,
    parse_english_maintenance_range,
    parse_iso_to_cn,
    parse_prydwen_codes,
    request_text,
)
from .base import compute_maintenance_status
from .kuro_base import (
    _NO_DOWNTIME,
    BaseKuroAdapter,
    _has_kuro_outage,
    _is_kuro_maintenance_title,
    _parse_menu_time,
)

WW_PRYDWEN_CODES_URL = "https://www.prydwen.gg/wuthering-waves/codes"
WW_ALI213_SEARCH_URL = build_ali213_search_url("鸣潮+兑换码")

_WW_LIVESTREAM_TITLE_RE = re.compile(r"(?:前瞻(?:特别)?(?:通讯|直播|节目)?|直播兑换码|版本前瞻)")
_WW_LIVESTREAM_BODY_RE = re.compile(r"前瞻(?:特别)?(?:直播|通讯|节目)?(?:兑换码|礼包码|福利码)")
_WW_NON_LIVESTREAM_SECTION_RE = re.compile(
    r"^(?:[一二三四五六七八九十0-9]+[、.．)）]\s*|【|\[|#+)?\s*"
    r"(?:常驻|往期|永久|长期|通用福利|其他|普通|日常|国际服|外服|海外服|使用方法|兑换方法)"
)
_WW_GLOBAL_ONLY = re.compile(
    r"global(?:[- ]+(?:servers?|version|region))?[- ]+(?:only|exclusive)"
    r"|(?:only|exclusive(?:ly)?)\s+(?:(?:available|valid)\s+)?(?:in|on|for|to)\s+(?:the\s+)?global"
    r"|(?:not (?:available|valid|redeemable)|except|excludes?)\s+(?:(?:on|in|for)\s+)?(?:CN|China)"
    r"|(?:CN|China)\s+(?:excluded|not supported)"
    r"|(?:国际服|海外服|外服)(?:专属|独占|限定)|仅限?(?:国际服|外服|海外服)|国服(?:不|无|除外)",
    re.I,
)
_WW_PROGRAM_SECTION = re.compile(
    r'<section\b[^>]*\bid="livestream-codes"[^>]*>.*?</section>', re.S | re.I
)
_WW_HISTORY = re.compile(r"往期|历史(?:直播|前瞻|兑换码)|已过期|已失效")


@dataclass(frozen=True)
class _CodeCard:
    livestream: bool
    global_only: bool
    deadline: datetime | None
    ended: bool


def _ww_code_cards(page: str) -> dict[str, _CodeCard]:
    """Keep program context and precise deadlines even on expired livestream cards."""
    sections = list(_WW_PROGRAM_SECTION.finditer(page))
    cards: dict[str, _CodeCard] = {}
    for match in _PRYDWEN_CARD_RE.finditer(page):
        attrs = dict(_PRYDWEN_ATTR_RE.findall(match[1]))
        code = attrs.get("data-code", "").strip().upper()
        if not is_valid_promo_code(code):
            continue
        group = attrs.get("data-code-group", "").lower()
        section = next((s[0] for s in sections if s.start() <= match.start() < s.end()), "")
        header = section.partition("<article")[0]
        context = dict(_PRYDWEN_ATTR_RE.findall(header))
        body = html_to_text(match[2])
        is_live = (
            group in {"livestream", "live", "stream", "live-stream"}
            or (group == "program" and bool(section))
            or infer_channel(body) == "前瞻直播"
        )
        region = attrs.get("data-region") or attrs.get("data-server") or ""
        global_only = region.lower() in {"global", "global-only", "global_only"} or bool(
            _WW_GLOBAL_ONLY.search(f"{html_to_text(header)} {body}")
        )
        deadline = parse_iso_to_cn(
            attrs.get("data-expires-at") or context.get("data-program-deadline")
        )
        ended = context.get("data-program-state") == "expired"
        cards[code] = _CodeCard(is_live, global_only, deadline, ended)
    return cards


def _apply_live_deadline(item: RedeemCode, card: _CodeCard, now: datetime) -> RedeemCode:
    """A date-only guide must not extend the same livestream's exact midnight cutoff."""
    if not card.livestream or not card.deadline or item.channel != "前瞻直播":
        return item
    old = item.expire_at
    if old and (old.date() != card.deadline.date() or old.strftime("%H:%M:%S") != "23:59:59"):
        return item
    return item.model_copy(
        update={
            "expire_at": card.deadline,
            "status": "expired" if card.deadline <= now else "active",
        }
    )


def _extract_ww_livestream_block(text: str) -> str:
    """Isolate only the livestream-code subsection from a generic WW guide body."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    collected: list[str] = []
    in_live = False
    for ln in lines:
        if _WW_LIVESTREAM_BODY_RE.search(ln):
            in_live = True
            collected.append(ln)
            continue
        if in_live:
            if _WW_NON_LIVESTREAM_SECTION_RE.match(ln):
                break
            collected.append(ln)
    return "\n".join(collected)


WW_GLOBAL_CDN_SOURCES: tuple[tuple[str, str, str, str], ...] = (
    (
        "zh-tw",
        "https://hw-media-cdn-mingchao.kurogame.com/akiwebsite/website2.0/json/G152/zh-tw/ArticleMenu.json",
        "https://hw-media-cdn-mingchao.kurogame.com/akiwebsite/website2.0/json/G152/zh-tw/article/{aid}.json",
        "https://wutheringwaves.kurogames.com/zh-tw/main/news/detail/{aid}",
    ),
    (
        "en",
        "https://hw-media-cdn-mingchao.kurogame.com/akiwebsite/website2.0/json/G152/en/ArticleMenu.json",
        "https://hw-media-cdn-mingchao.kurogame.com/akiwebsite/website2.0/json/G152/en/article/{aid}.json",
        "https://wutheringwaves.kurogames.com/en/main/news/detail/{aid}",
    ),
)


class WutheringWavesAdapter(BaseKuroAdapter):
    game_id = "wuthering_waves"
    display_name = "鸣潮"
    aliases = ("鸣潮", "mc", "ww", "wuthering")
    supported_servers = ("cn", "global")
    icon_filename = "wuthering_waves.png"
    authoritative_code_sources = (WW_PRYDWEN_CODES_URL,)

    article_menu_url = "https://media-cdn-mingchao.kurogame.com/akiwebsite/website2.0/json/G152/zh/ArticleMenu.json"
    article_detail_url = "https://media-cdn-mingchao.kurogame.com/akiwebsite/website2.0/json/G152/zh/article/{aid}.json"
    article_web_url = "https://mc.kurogame.com/m/main/news/detail/{aid}"
    kurobbs_game_id = "3"
    kurobbs_forum_ids = ("9", "2")
    kurobbs_post_url = "https://www.kurobbs.com/mc/post/{pid}"
    kurobbs_official_uids = frozenset({"10012001", "10013002", "10381395", "10381279"})
    kurobbs_official_names = frozenset({"鸣潮", "哒哒情报站"})

    async def _fetch_prydwen_global_codes(
        self,
    ) -> tuple[list[RedeemCode], dict[str, _CodeCard]]:
        page = await request_text(self.client, "GET", WW_PRYDWEN_CODES_URL)
        parsed, expired = parse_prydwen_codes(page)
        cards = _ww_code_cards(page)
        results: list[RedeemCode] = []
        for code, reward, channel, tags, expire_at, card_text in parsed:
            card = cards.get(code)
            if _REGION_ONLY_RE.search(card_text) and not (card and card.global_only):
                continue
            if card and card.livestream:
                channel = "前瞻直播"
                expire_at = expire_at or card.deadline
                if card.ended:
                    expired.add(code)
                    continue
            if expire_at and expire_at <= self.now:
                expired.add(code)
                continue
            results.extend(
                await self.build_codes_from_text(
                    title="Prydwen Wuthering Waves Codes",
                    text=card_text,
                    source_url=WW_PRYDWEN_CODES_URL,
                    server="global",
                    channel=channel,
                    tags=tags,
                    structured_codes=[(code, reward, expire_at)],
                )
            )
        self.record_expired(expired, "global")
        return results, cards

    async def _fetch_ali213_cn_codes(
        self,
        *,
        global_rewards_by_code: dict[str, str],
        cards: dict[str, _CodeCard],
    ) -> list[RedeemCode]:
        articles = await fetch_ali213_cn_articles(
            self.client,
            search_url=WW_ALI213_SEARCH_URL,
            game_keyword="鸣潮",
            now=self.now,
            max_age_days=45,
        )
        if not articles:
            return []

        results: list[RedeemCode] = []
        seen_codes: set[str] = set()
        max_age = timedelta(days=get_code_ttl_days())
        for title, url, text, pub_dt in articles:
            if _WW_HISTORY.search(title):
                continue
            text = re.split(
                r"(?m)^\s*(?:[一二三四五六七八九十0-9]+[、.．)）]\s*|【|\[|#+)?"
                r"\s*(?:往期|历史兑换码|已过期)",
                text,
                maxsplit=1,
            )[0]
            text = "\n".join(line for line in text.splitlines() if not _WW_HISTORY.search(line))
            # Non-livestream generic guides MUST contain explicit CN/universal positive evidence
            # so untagged global/permanent codes like WUTHERINGGIFT are never mislabeled as CN.
            if _WW_LIVESTREAM_TITLE_RE.search(title):
                cn_scoped = extract_ali213_cn_scoped_text(title, text, require_explicit_cn=False)
            else:
                cn_scoped = extract_ali213_cn_scoped_text(title, text, require_explicit_cn=True)
                if not cn_scoped and _WW_LIVESTREAM_BODY_RE.search(text):
                    live_block = _extract_ww_livestream_block(text)
                    if live_block:
                        cn_scoped = extract_ali213_cn_scoped_text(
                            title, live_block, require_explicit_cn=False
                        )
            if not cn_scoped:
                continue

            explicit_cn = has_positive_cn_signal(f"{title}\n{cn_scoped}") or (
                has_positive_both_signal(f"{title}\n{cn_scoped}")
            )
            extracted = extract_ali213_codes(cn_scoped)
            summary_reward = extract_ali213_summary_reward(cn_scoped) if len(extracted) == 1 else ""
            structured: list[tuple[str, str, datetime | None]] = []
            for raw_code, raw_reward in extracted:
                code = raw_code.strip().upper()
                if not is_valid_promo_code(code) or code in seen_codes:
                    continue
                card = cards.get(code)
                if card and (card.global_only or (not card.livestream and not explicit_cn)):
                    continue
                reward = (raw_reward or "").strip()
                if re.search(r"总计|共计|合计|有效期|兑换码|账号", reward):
                    reward = ""
                if not reward:
                    if code in global_rewards_by_code:
                        reward = global_rewards_by_code[code]
                    elif summary_reward:
                        reward = summary_reward
                structured.append((code, reward, None))

            if not structured:
                continue

            channel = infer_channel(
                f"{title}\n{cn_scoped}",
                default="前瞻直播" if "前瞻" in title else "",
            )
            source_title = f"游侠网 · {title}" if "游侠" not in title else title
            parsed = await self.build_codes_from_text(
                title=source_title,
                text=cn_scoped,
                source_url=url,
                server="cn",
                channel=channel,
                structured_codes=structured,
            )
            for item in parsed:
                card = cards.get(item.code)
                if card and not re.search(r"\b23\s*:\s*59\s*:\s*59\b", cn_scoped, re.ASCII):
                    item = _apply_live_deadline(item, card, self.now)
                if item.expire_at is None and (
                    not pub_dt
                    or self.now - pub_dt > max_age
                    or (item.code, "global") in self.expired_code_keys
                ):
                    continue
                if item.status == "expired":
                    self.record_expired([item.code], "cn")
                seen_codes.add(item.code)
                results.append(item)
        return results

    async def _fetch_extra_codes(
        self,
        existing_cn_codes: list[RedeemCode],
    ) -> tuple[list[RedeemCode], int, Exception | None]:
        extra: list[RedeemCode] = []
        succeeded = 0
        last_exc: Exception | None = None

        # 1. Global primary: Prydwen
        global_codes: list[RedeemCode] = []
        cards: dict[str, _CodeCard] = {}
        try:
            global_codes, cards = await self._fetch_prydwen_global_codes()
            extra.extend(global_codes)
            succeeded += 1
            self.mark_authoritative_code_scope(WW_PRYDWEN_CODES_URL, "global")
        except Exception as exc:
            last_exc = exc
            self.note_issue("global/Prydwen")
            summary = format_http_error(exc)
            if is_http_status(exc, 403):
                logger.info(
                    "[%s] Prydwen 国际服源跳过 (HTTP 403): %s",
                    self.game_id,
                    summary,
                )
            else:
                logger.warning("[%s] Prydwen 国际服兑换码抓取失败：%s", self.game_id, summary)

        global_rewards_by_code = {c.code: c.rewards for c in global_codes if c.rewards}

        # 2. CN backup: Ali213 (enabled when official CN yielded no active recent code)
        cn_codes_found: list[RedeemCode] = list(existing_cn_codes)
        has_active_official_cn = any(c.status == "active" for c in existing_cn_codes)
        if not has_active_official_cn:
            try:
                ali_codes = await self._fetch_ali213_cn_codes(
                    global_rewards_by_code=global_rewards_by_code, cards=cards
                )
                extra.extend(ali_codes)
                cn_codes_found.extend(ali_codes)
                succeeded += 1
            except Exception as exc:
                last_exc = exc
                self.note_issue("cn/游侠网")
                summary = format_http_error(exc)
                if is_http_status(exc, 403):
                    logger.info("[%s] 游侠网国服源跳过 (HTTP 403): %s", self.game_id, summary)
                else:
                    logger.warning("[%s] 游侠网国服兑换码抓取失败：%s", self.game_id, summary)

        # 3. Livestream dual-server fallback: if CN still has no active livestream code,
        # mirror ONLY Prydwen codes explicitly marked as "前瞻直播" (never WUTHERINGGIFT etc.)
        cn_code_set = {c.code for c in cn_codes_found}
        has_active_cn_livestream = any(
            c.status == "active" and c.channel == "前瞻直播" for c in cn_codes_found
        )
        if not has_active_cn_livestream:
            for item in global_codes:
                card = cards.get(item.code)
                if (
                    item.channel == "前瞻直播"
                    and card
                    and card.livestream
                    and not card.global_only
                    and item.status == "active"
                    and item.expire_at is not None
                    and item.expire_at > self.now
                    and item.code not in cn_code_set
                ):
                    extra.append(
                        item.model_copy(
                            update={
                                "server": "cn",
                                "source_title": "Prydwen Wuthering Waves Livestream (双服同步)",
                            }
                        )
                    )
                    cn_code_set.add(item.code)

        return extra, succeeded, last_exc

    async def _fetch_global_cdn_maintenance(
        self,
        lang: str,
        menu_url: str,
        detail_url_tpl: str,
        web_url_tpl: str,
    ) -> list[MaintenanceInfo]:
        cutoff_ts = (self.now - timedelta(days=60)).timestamp()
        scope = f"global/G152-{lang}"
        sorted_menu = await self._load_article_menu(menu_url, scope)
        candidates: list[tuple[str, str]] = []
        for item in sorted_menu:
            title = str(item.get("articleTitle", ""))
            dt = _parse_menu_time(item.get("startTime") or item.get("createTime"))
            if dt is not None and dt.timestamp() < cutoff_ts:
                continue
            matched = (
                _is_kuro_maintenance_title(title)
                if lang == "zh-tw"
                else is_en_maintenance_title(title)
            )
            if matched and not _NO_DOWNTIME.search(title):
                aid = str(item.get("articleId", ""))
                if aid:
                    candidates.append((aid, title))
            if len(candidates) >= 3:
                break

        details = await asyncio.gather(
            *(
                self._fetch_article_detail(aid, scope=scope, template=detail_url_tpl)
                for aid, _ in candidates
            )
        )
        if candidates and not any(details):
            raise ValueError(f"鸣潮国际服 {lang} 公告详情全部读取失败")
        results: list[MaintenanceInfo] = []
        for (aid, title), detail in zip(candidates, details, strict=True):
            if detail is None:
                continue
            text = html_to_text(str(detail.get("articleContent", "")))
            if not _has_kuro_outage(title, text):
                continue
            web_url = web_url_tpl.format(aid=aid)
            if lang == "zh-tw":
                info = await self.build_maintenance_from_text(
                    title=title,
                    text=text,
                    source_url=web_url,
                    server="global",
                )
            else:
                start, end = parse_english_maintenance_range(
                    text, self.now, default_tz=CN_TZ, require_context=True
                )
                if start is None:
                    info = None
                else:
                    end_estimated = end is None
                    if end is None:
                        end = start + timedelta(hours=7)
                    info = MaintenanceInfo(
                        game_id=self.game_id,
                        server="global",
                        version=extract_version(title) or extract_version(text),
                        title=title,
                        start_time=start,
                        end_time=end,
                        end_time_estimated=end_estimated,
                        compensation=extract_en_compensation(text),
                        status=compute_maintenance_status(self.now, start, end),
                        source_url=web_url,
                        updated_at=self.now,
                    )
            if info is not None:
                results.append(info)
            else:
                self.note_issue(f"{scope}详情")
        return results

    async def _fetch_extra_maintenance(
        self,
    ) -> tuple[list[MaintenanceInfo], int, Exception | None]:
        succeeded = 0
        last_exc: Exception | None = None
        results: list[MaintenanceInfo] = []
        for lang, menu_url, detail_url_tpl, web_url_tpl in WW_GLOBAL_CDN_SOURCES:
            try:
                items = await self._fetch_global_cdn_maintenance(
                    lang, menu_url, detail_url_tpl, web_url_tpl
                )
                succeeded += 1
                results.extend(items)
                if items and f"global/G152-{lang}详情" not in self.source_issues:
                    break
            except Exception as exc:
                last_exc = exc
                self.note_issue(f"global/G152-{lang}")
                logger.debug(
                    "[%s] 国际服官网 CDN (%s) 维护公告抓取失败：%s",
                    self.game_id,
                    lang,
                    format_http_error(exc),
                )
        return results, succeeded, last_exc
