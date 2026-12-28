from __future__ import annotations

import asyncio
import html
import re
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

import httpx

from ..config import CN_TZ, get_code_ttl_days
from ..extractors import extract_codes, parse_cn_datetime
from ..http_client import format_http_error, is_http_status, request_json
from ..logger import logger
from ..models import (
    EXPIRY_CONFLICT,
    MaintenanceInfo,
    RedeemCode,
    ServerRegion,
    is_legacy_ascii_code,
    is_valid_redeem_code,
)
from . import _gachafeed
from ._maintenance import build_english_maintenance
from ._nikke_official import fetch_notices
from ._taptap import official_posts
from ._web_utils import (
    _MONTH_MAP,
    _REGION_ONLY_RE,
    fetch_pockettactics_codes,
    infer_channel,
    is_en_maintenance_title,
    is_single_use_code_line,
    is_valid_promo_code,
    parse_iso_to_cn,
    parse_prydwen_codes,
    request_text,
    strip_style_script_html,
)
from .base import BaseGameAdapter

if TYPE_CHECKING:
    from ..llm_parser import LLMParser

NIKKE_HAYASA_CODES_URL = "https://nikke.hayasa.link/cdk-list.json"
NIKKE_HAYASA_WEB_URL = "https://nikke.hayasa.link/#/announcement"
NIKKE_GG_CODES_URL = "https://nikke.gg/cd-keys-guide/"
NIKKE_GG_NEWS_URL = "https://nikke.gg/news/"
GAMEKEE_URL = "https://v3.gamekee.com/api/homepage/nikke/display"
GAMEKEE_WEB = "https://v3.gamekee.com/nikke/tools/welfare"
GAMEKEE_POST = "https://v3.gamekee.com/api/games/nikke/posts/170958"
GAMEKEE_POST_WEB = "https://www.gamekee.com/nikke/170958.html"
NIKKE_PRYDWEN = "https://www.prydwen.gg/nikke/codes"
POCKETTACTICS_CODES_URL = "https://www.pockettactics.com/nikke/codes"

_HAYASA_EXPIRED_STATUSES = frozenset(
    {"已过期", "已失效", "失效", "expired", "invalid", "inactive", "dead"}
)
_HAYASA_ACTIVE_STATUSES = frozenset({"可用", "有效", "正常", "active", "available", "valid"})

_UTC9 = timezone(timedelta(hours=9))

_GIFT_BLOCK = re.compile(
    r"(?im)^[ \t]*(?:🎁[ \t]*)?Redemption Codes[ \t]*[:：]?[ \t]*\n"
    r"(?P<codes>(?:[ \t]*\d{1,2}\.[ \t]+[A-Z0-9]{5,32}[ \t]*\n){1,12})"
    r"\s*(?:📅[ \t]*)?Redemption Period[ \t]*[:：]?\s*"
    r"Until (\d{1,2}) ([A-Za-z]+), (20\d\d), (?:at )?(\d{1,2}):(\d\d) \(UTC\s*\+\s*9\)[ \t]*$"
)

_PRYDWEN_ISSUE = re.compile(
    r'"code"\s*:\s*"([A-Z0-9]{4,32})"\s*,\s*"addedAt"\s*:\s*"(\d{4}-\d\d-\d\d)"'
    r'\s*,\s*"validUntil"\s*:\s*"([^"]{10,40})"'
    r'(?:\s*,\s*"expiryTimezone"\s*:\s*"[^"]{1,48}")?'
    r'\s*,\s*"isManuallyExpired"\s*:\s*false\s*,\s*"isHidden"\s*:\s*false'
)
_IssueDates = dict[str, set[tuple[datetime, datetime]]]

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
_PERMANENT = re.compile(
    r"^(?:常驻(?:码|兑换码|有效)?|永久有效|permanent(?: code)?|always available|"
    r"launch(?: code)?|working \(launch code\))$",
    re.IGNORECASE,
)
_REL_DATE_MDY_RE = re.compile(r"^(\d{1,2})/(\d{1,2})/(20\d{2})$")
_REL_DATE_YMD_RE = re.compile(r"^(20\d{2})-(\d{1,2})-(\d{1,2})$")
_REL_DATE_MY_RE = re.compile(r"^(\d{1,2})/(20\d{2})$")
_REL_DATE_Y_RE = re.compile(r"^(20\d{2})$")

_CN_DATE = (
    r"(?:(?:20\d{2}\s*年\s*)?\d{1,2}\s*月\s*\d{1,2}\s*日|20\d{2}[-/]\d{1,2}[-/]\d{1,2})"
    r"(?:\s*[（(](?:星期|周)[一二三四五六日天][）)])?"
)
_CN_PERIOD = r"凌晨|上午|中午|下午|晚上|晚间|正午|午夜"
_CN_PERIOD_ALIASES = {"正午": "中午", "午夜": "凌晨"}
_CN_CLOCK = r"\d{1,2}\s*(?:点(?!\s*(?:\d|半|一刻|三刻))|[:：]\d{2}(?:[:：]\d{2})?(?!\d))"
_CN_HOUR_RANGE = re.compile(
    rf"(?<!\d)(?P<date>{_CN_DATE})\s*(?:北京时间\s*)?"
    rf"(?:(?P<period>{_CN_PERIOD})\s*)?(?P<clock>{_CN_CLOCK})"
    r"(?:\s*(?:至|到|[-~～—–])\s*"
    rf"(?:(?P<end_date>{_CN_DATE}|次日|翌日)\s*)?(?:(?P<end_period>{_CN_PERIOD})\s*)?"
    rf"(?P<end_clock>{_CN_CLOCK}))?"
)
_CN_CLAUSE = re.compile(r"[，,。；;！？\n]")
_CN_SCHEDULE = re.compile(
    r"(?P<outage>停服(?:维护|更新|时间)|维护(?:时间|时段)|更新维护|临时维护)"
    r"|(?P<other>活动|预下载|领取|领奖|发放(?:时间|日期))"
)


def _cn_window(match: re.Match[str], published: datetime) -> str:
    if not match["end_clock"]:
        return match[0]
    period = match["period"] or ""
    period = _CN_PERIOD_ALIASES.get(period, period)
    clock = match["clock"].replace("点", ":00")
    start = parse_cn_datetime(f"{match['date']} {period}{clock}", published)
    if not start:
        return match[0]

    date = match["end_date"] or ""
    if date in {"次日", "翌日"}:
        # 晚上12点 already belongs to the following calendar day.
        tomorrow = parse_cn_datetime(f"{match['date']} 24:00", published)
        if not tomorrow:
            return match[0]
        date = f"{tomorrow:%Y-%m-%d}"
    end_period = match["end_period"] or ""
    end_period = _CN_PERIOD_ALIASES.get(end_period, end_period)
    end_clock = match["end_clock"].replace("点", ":00").replace("：", ":")
    raw_hour, _, rest = end_clock.partition(":")
    hour = int(raw_hour)
    # A single PM marker often covers both clocks (下午2点至5点). An explicit
    # date or period takes precedence, and 晚上10点至2点 crosses midnight.
    if not date and not end_period and period and 1 <= hour <= 12:
        crosses_noon = period in {"上午", "中午"} and start.hour == 11 and hour < 11
        if crosses_noon or (12 <= start.hour <= hour + 12 and start.hour != hour):
            hour += 12
    return f"{start:%Y-%m-%d %H:%M:%S}至{date} {end_period}{hour}:{rest}"


def _cn_maintenance_text(text: str, published: datetime) -> str:
    """Prefer an explicitly named outage and exclude event and claim dates."""
    text = text[:900]
    selected = None
    for match in _CN_HOUR_RANGE.finditer(text):
        before = _CN_CLAUSE.split(text[:match.start()].rstrip())[-1]
        after = _CN_CLAUSE.split(text[match.end():], maxsplit=1)[0]
        labels = list(_CN_SCHEDULE.finditer(before))
        suffix = _CN_SCHEDULE.search(after)
        label = labels[-1] if labels else suffix
        # “活动更新将于…进行停服维护” still explicitly names an outage.
        if suffix and suffix["outage"] and after[:suffix.start()].strip() in {"进行", "实施"}:
            label = suffix
        if label and label["other"]:
            continue
        if label or selected is None:
            selected = match.start()
        if label:
            break
    # Keep the rest of the bulletin available for version and compensation parsing.
    return _CN_HOUR_RANGE.sub(
        lambda m: _cn_window(m, published) if m.start() == selected else "", text
    )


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


def _post_cell(node: dict[str, Any]) -> str:
    """Preserve paragraph boundaries between codes in a single GameKee table cell."""
    kind = node.get("type")
    if kind == "text":
        return str(node.get("text") or "").replace("\ufeff", "")
    if kind == "hardBreak":
        return "\n"
    value = "".join(_post_cell(child) for child in node.get("content", ()))
    return value + "\n" if kind == "paragraph" else value


def _guide_codes(
    payload: dict[str, Any], now: datetime
) -> tuple[list[RedeemCode], set[tuple[str, ServerRegion]]]:
    """Read explicitly dated, server-labelled rows only. This is not a retirement list."""
    if (
        str(payload.get("id")) != "170958"
        or payload.get("status") != "published"
        or "兑换码" not in str(payload.get("title"))
    ):
        raise ValueError("GameKee 汇总帖身份或状态异常")
    regions: dict[str, ServerRegion] = {"国服": "cn", "国际服": "global", "外服通用": "global"}
    results: list[RedeemCode] = []
    archived: set[tuple[str, ServerRegion]] = set()
    for table in payload["contentJson"]["content"]:
        if table.get("type") != "table" or not table.get("content"):
            continue
        header, *rows = table["content"]
        columns = [_post_cell(c).strip() for c in header["content"]]
        if columns[:3] != ["服务器", "CDK", "奖励内容"] or len(columns) != 4:
            continue
        for row in rows:
            cells = [_post_cell(c).strip() for c in row["content"]]
            if len(cells) != 4:
                continue
            region, raw, rewards, expiry = cells
            server = regions.get(region)
            if not server or not raw or is_single_use_code_line(" ".join(cells)):
                continue
            if _REGION_ONLY_RE.search(rewards):
                continue
            match = re.fullmatch(
                r"(?:到期时间|截止时间)[：:]\s*(20\d\d/\d{1,2}/\d{1,2})(?:[/ ](\d{1,2}:\d\d))?",
                expiry,
            )
            if not match:
                continue
            # The dated GameKee benefits API uses 00:00 CN on the named day.
            # Match this conservative boundary, without adding a day to a date-only row.
            try:
                end = datetime.strptime(
                    f"{match[1]} {match[2] or '00:00'}", "%Y/%m/%d %H:%M"
                ).replace(tzinfo=CN_TZ)
            except ValueError:
                continue
            lines = raw.splitlines()
            for line in lines:
                code = line.strip().upper()
                if not _is_valid_hayasa_code(code) or (server == "global" and not code.isascii()):
                    continue
                if re.search(r"已失效|已过期|暂[未无]|待定|仅限|专属|邀请码", code + rewards):
                    continue
                if end <= now:
                    archived.add((code, server))
                    continue
                results.append(RedeemCode(
                    game_id="nikke", code=code, server=server, expire_at=end,
                    rewards=rewards if len(lines) == 1 else "",
                    tags=[] if match[2] else ["来源仅标日期"],
                    source_url=GAMEKEE_POST_WEB, source_title="GameKee · CDKEY 汇总帖（社区）",
                    first_seen_at=now, updated_at=now,
                ))
    if not results and not archived:
        raise ValueError("GameKee 汇总帖缺少可核实的分服期限")
    return results, archived.difference((c.code, c.server) for c in results)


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
        if prev.expire_at is not None and "往期" not in prev.tags:
            tags = [tag for tag in tags if tag != "往期"]
        by_key[key] = prev.model_copy(
            update={
                "rewards": rewards,
                "channel": channel,
                "expire_at": expire_at,
                "tags": tags,
            }
        )
    return list(by_key.values())


def _prydwen_issue_dates(page: str, now: datetime) -> _IssueDates:
    """Only corroborate a visible card. Never import codes from page metadata."""
    result: _IssueDates = {}
    for code, date_str, expiry in _PRYDWEN_ISSUE.findall(page.replace(r'\"', '"')):
        day = parse_iso_to_cn(date_str)
        end = parse_iso_to_cn(expiry)
        if day and end and day <= now and day < end:
            result.setdefault(code, set()).add((day, end))
    return result


def _same_issue_disagrees(
    row: RedeemCode, benefits: _IssueDates, cards: _IssueDates, now: datetime,
) -> bool:
    """An earlier deadline for the same release is not evidence of a new issue."""
    if row.server != "global" or not row.expire_at or row.expire_at <= now:
        return False
    if row.source_url == GAMEKEE_WEB:
        benefits, cards = cards, benefits
    elif row.source_url != NIKKE_PRYDWEN:
        return False
    days = {day for day, end in cards.get(row.code, ()) if end == row.expire_at}
    return len(days) == 1 and any(
        day in days and end <= now for day, end in benefits.get(row.code, ())
    )


class NikkeAdapter(BaseGameAdapter):
    """Adapter for GODDESS OF VICTORY: NIKKE (Global / CN)."""

    game_id = "nikke"
    display_name = "胜利女神：妮姬"
    aliases = ("妮姬", "nikke", "胜利女神")
    supported_servers = ("cn", "global")
    icon_filename = "nikke.png"
    authoritative_code_sources = (
        NIKKE_PRYDWEN,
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
        self._news_detail_failed = False
        self._gg_blocked = False

    async def _fetch_nikke_gg_news_articles(self) -> list[tuple[str, str, str]]:
        """Fetch recent relevant nikke.gg news articles as (title, url, text)."""
        if self._news_cache is not None:
            if self._news_detail_failed:
                self.note_issue("global/Nikke.gg-detail")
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
                    self._news_detail_failed = True
                    self.note_issue("global/Nikke.gg-detail")
                    logger.debug("NIKKE news detail failed (%s): %s", url, format_http_error(exc))
                    return None
                return (title, url, strip_style_script_html(page_html))

        loaded = await asyncio.gather(*(_load(t, u) for t, u in candidates))
        articles = [art for art in loaded if art is not None]
        if candidates and not articles:
            raise ValueError("Nikke.gg 公告详情均读取失败")
        self._news_cache = articles
        return articles

    async def _fetch_hayasa_codes(
        self,
    ) -> tuple[list[RedeemCode], set[tuple[str, ServerRegion]]]:
        """Fetch dual-server (CN + Global) structured CDK list from nikke.hayasa.link."""
        payload = await request_json(self.client, "GET", NIKKE_HAYASA_CODES_URL)
        if not isinstance(payload, dict):
            raise ValueError(f"Invalid hayasa.link payload type: {type(payload).__name__}")
        raw_entries = payload.get("cdks")
        if not isinstance(raw_entries, list):
            raise ValueError("Invalid hayasa.link payload: missing or non-list 'cdks'")
        updated = parse_iso_to_cn(str(payload.get("lastUpdate") or ""))
        if updated and self.now - updated > timedelta(days=30):
            raise ValueError(f"Hayasa CDK 列表长期未更新 ({updated.date()})")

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
            if any(_PERMANENT.fullmatch(field) for field in (group_name, name, note)):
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

        if raw_entries and not results and not expired_by_server:
            raise ValueError("Hayasa CDK 列表没有可验证的分服数据")
        return results, expired_by_server

    async def _fetch_gamekee_codes(
        self,
    ) -> tuple[list[RedeemCode], set[tuple[str, ServerRegion]], _IssueDates]:
        """Use exact server names and dated records only. Never infer a server from script."""
        payload = await request_json(self.client, "GET", GAMEKEE_URL)
        rows = payload["config"]["benefits"]
        if not isinstance(rows, list):
            raise ValueError("GameKee 福利列表结构缺失")
        mapping: dict[str, ServerRegion] = {"国服": "cn", "国际服": "global"}
        expired: set[tuple[str, ServerRegion]] = set()
        active: dict[tuple[str, ServerRegion], RedeemCode] = {}
        issue_dates: _IssueDates = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            server = mapping.get(row.get("serverName"))
            code = str(row.get("code") or "").strip().upper()
            end = parse_iso_to_cn(str(row.get("expiresAt") or ""))
            if not server or not _is_valid_hayasa_code(code) or not end:
                continue
            if is_single_use_code_line(str(row.get("label") or "")):
                continue
            key = (code, server)
            date_str = str(row.get("date") or "")
            if server == "global" and re.fullmatch(r"\d{4}-\d\d-\d\d", date_str):
                day = parse_iso_to_cn(date_str)
                if day and day <= self.now and day < end:
                    issue_dates.setdefault(code, set()).add((day, end))
            if end <= self.now:
                expired.add(key)
                continue
            active[key] = RedeemCode(
                game_id=self.game_id, server=server, code=code, expire_at=end,
                source_url=GAMEKEE_WEB, source_title="GameKee · 分服福利（社区）",
                first_seen_at=self.now, updated_at=self.now,
            )
        if rows and not (active or expired):
            raise ValueError("GameKee 未返回可验证的分服期限")
        return list(active.values()), expired.difference(active), issue_dates

    async def _fetch_prydwen_codes(self) -> tuple[list[RedeemCode], set[str], _IssueDates]:
        page = await request_text(self.client, "GET", NIKKE_PRYDWEN)
        updated = re.search(
            r'<p class="codes-edited">\s*Updated\s*<time\s+datetime="(\d{4}-\d\d-\d\d)"',
            page, re.I,
        )
        checked = parse_iso_to_cn(updated[1]) if updated else None
        if not checked or not timedelta(0) <= self.now - checked < timedelta(days=30):
            raise ValueError("Prydwen 妮姬清单核实日期缺失或过旧")
        if "Active NIKKE Codes" not in page:
            raise ValueError("Prydwen 返回了非妮姬清单")
        rows, expired = parse_prydwen_codes(page, now=self.now)
        if not rows and "No active codes are listed" not in page:
            raise ValueError("Prydwen 妮姬活跃区缺失")
        codes: list[RedeemCode] = []
        for code, rewards, channel, tags, end, _ in rows:
            if end is not None and end <= self.now:
                expired.add(code)
                continue
            codes.append(RedeemCode(
                game_id=self.game_id, code=code, server="global", expire_at=end,
                rewards=rewards, channel=channel, tags=tags, source_url=NIKKE_PRYDWEN,
                source_title="Prydwen NIKKE Codes", first_seen_at=self.now, updated_at=self.now,
            ))
        return codes, expired, _prydwen_issue_dates(page, self.now)

    async def _fetch_nikke_gg_codes(self) -> tuple[list[RedeemCode], set[str]]:
        page_html = await request_text(self.client, "GET", NIKKE_GG_CODES_URL)
        if not _TABLE_RE.search(page_html):
            raise ValueError("Nikke.gg 缺少兑换码表")
        checked = re.search(
            r"Last checked:\s*(\w+)\.?\s+(\d{1,2}),\s*(20\d{2})",
            strip_style_script_html(page_html), re.I,
        )
        if checked:
            month = _MONTH_MAP.get(checked[1].lower())
            if not month:
                raise ValueError("Nikke.gg 核验日期缺失月份")
            checked_at = datetime(int(checked[3]), month, int(checked[2]), tzinfo=CN_TZ)
            if not timedelta(0) <= self.now - checked_at <= timedelta(days=30):
                raise ValueError("Nikke.gg 兑换码表长期未核验")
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
                if _PERMANENT.fullmatch(status_lower):
                    tags.append("常驻")
                else:
                    rel_dt = _parse_release_date(release_date)
                    if rel_dt is not None and (self.now - rel_dt).days > get_code_ttl_days():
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

        if not results and not expired_codes:
            raise ValueError("Nikke.gg 未返回可识别的兑换码表")
        return results, expired_codes

    async def _fetch_pockettactics_codes(self) -> list[RedeemCode]:
        return await fetch_pockettactics_codes(self, POCKETTACTICS_CODES_URL, "NIKKE")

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

    async def _livestream_codes(self) -> list[RedeemCode]:
        """Only import numbered codes sharing one explicit deadline in the same post."""
        payload = await _gachafeed.read_feed(self)
        results = {}
        for code, _, end, rewards, post in _gachafeed.candidates(payload, self.game_id, self.now):
            if end is None or code in results:
                continue
            groups = list(_GIFT_BLOCK.finditer(post.text.replace("\r\n", "\n")))
            if len(groups) != 1:
                continue
            block = groups[0]
            numbers = [line.split(".", 1)[1].strip() for line in block["codes"].splitlines()]
            month = _MONTH_MAP.get(block[3].lower())
            if code not in numbers or not month:
                continue
            try:
                deadline = datetime(
                    int(block[4]), month, int(block[2]), int(block[5]), int(block[6]), tzinfo=_UTC9,
                )
            except ValueError:
                continue
            if deadline != end:
                continue
            results[code] = RedeemCode(
                game_id=self.game_id, code=code, server="global", expire_at=end, rewards=rewards,
                source_url=post.url, source_title="妮姬国际服官号（GachaFeed 转载）",
                first_seen_at=post.published, updated_at=self.now,
            )
        return list(results.values())

    async def fetch_codes(self) -> list[RedeemCode]:
        self.reset_authoritative_code_scopes()
        all_codes: list[RedeemCode] = []
        expired_global: set[str] = set()
        succeeded = 0
        hayasa_has_fresh_global = False
        gg_has_fresh_global = False
        last_exc: Exception | None = None
        expired_by_server: set[tuple[str, ServerRegion]] = set()
        gamekee_blocked = False
        disputed: set[tuple[str, ServerRegion]] = set()
        suspended: set[tuple[str, ServerRegion]] = set()
        benefit_dates: _IssueDates = {}
        try:
            dated, expired_by_server, benefit_dates = await self._fetch_gamekee_codes()
            all_codes.extend(dated)
            expired_global.update(code for code, srv in expired_by_server if srv == "global")
            succeeded += 1
        except Exception as exc:
            last_exc = exc
            gamekee_blocked = is_http_status(exc, 403) or is_http_status(exc, 429)
            self.note_issue("cn+global/GameKee")
            logger.info("NIKKE GameKee 跳过：%s", format_http_error(exc))

        # One publisher, two formats. Do not let the guide overwrite a dated
        # benefit, infer a server from the previous row or retire missing codes.
        if not gamekee_blocked:
            try:
                article = await request_json(self.client, "GET", GAMEKEE_POST)
                guide, archived_rows = _guide_codes(article, self.now)
                known = expired_by_server | {(c.code, c.server) for c in all_codes}
                archived_rows.difference_update(known)
                expired_by_server.update(archived_rows)
                expired_global.update(code for code, srv in archived_rows if srv == "global")
                additions = [c for c in guide if (c.code, c.server) not in known]
                all_codes = _merge_codes(all_codes, additions)
                succeeded += 1
            except Exception as exc:
                last_exc = exc
                self.note_issue("cn+global/GameKee-CDK")
                logger.info("NIKKE GameKee 汇总帖跳过：%s", format_http_error(exc))

        try:
            listed, archived, card_dates = await self._fetch_prydwen_codes()
            expired_global.update(archived)
            # v0.3.5 and fresh installs may have missed the earlier conflict.
            # Require two matching issue days and the active card's exact end.
            suspended = {
                (row.code, row.server) for row in (*listed, *all_codes)
                if row.code in expired_global
                and _same_issue_disagrees(row, benefit_dates, card_dates, self.now)
            }
            # GameKee's two formats are a single publisher. Compare its exact
            # regional time with an independent dated listing before deduplication.
            gamekee = {(c.code, c.server): c.expire_at for c in all_codes}
            for row in listed:
                key = (row.code, row.server)
                if not row.expire_at or not gamekee.get(key):
                    continue
                if gamekee[key] == row.expire_at:
                    self.agreed_deadlines.add((*key, row.expire_at))
                else:
                    disputed.add(key)
            all_codes = _merge_codes(all_codes, listed)
            self.mark_authoritative_code_scope(NIKKE_PRYDWEN, "global", codes=listed)
            succeeded += 1
        except Exception as exc:
            last_exc = exc
            self.note_issue("global/Prydwen")
            logger.info("NIKKE Prydwen 跳过：%s", format_http_error(exc))

        # 1. Primary authoritative source: nikke.hayasa.link/cdk-list.json (CN + Global)
        try:
            hayasa_codes, hayasa_expired = await self._fetch_hayasa_codes()
            covered = {c.server for c in hayasa_codes} | {s for _, s in hayasa_expired}
            expired_by_server.update(hayasa_expired)
            hayasa_codes = [
                c for c in hayasa_codes if (c.code, c.server) not in expired_by_server
            ]
            expired_global.update(code for code, srv in hayasa_expired if srv == "global")
            all_codes = _merge_codes(all_codes, hayasa_codes)
            succeeded += 1
            self.mark_authoritative_code_scope(NIKKE_HAYASA_WEB_URL, *covered, codes=hayasa_codes)
            self.mark_authoritative_code_scope(NIKKE_HAYASA_CODES_URL, *covered, codes=hayasa_codes)
            hayasa_has_fresh_global = any(
                c.server == "global" and c.code not in expired_global and "往期" not in c.tags
                for c in hayasa_codes
            )
        except Exception as exc:
            last_exc = exc
            self.note_issue("cn+global/Hayasa")
            log = logger.info if is_http_status(exc, 403) else logger.warning
            log(
                "NIKKE code source %s failed: %s",
                self._fetch_hayasa_codes.__name__,
                format_http_error(exc),
            )

        # 2. Secondary global source: nikke.gg (fallback if hayasa failed or lacks fresh global)
        self._gg_blocked = False
        if not hayasa_has_fresh_global:
            try:
                gg_codes, gg_expired = await self._fetch_nikke_gg_codes()
                expired_global.update(gg_expired)
                filtered_gg = [c for c in gg_codes if c.code not in expired_global]
                all_codes = _merge_codes(all_codes, filtered_gg)
                succeeded += 1
                self.mark_authoritative_code_scope(NIKKE_GG_CODES_URL, "global", codes=filtered_gg)
                gg_has_fresh_global = any("往期" not in c.tags for c in filtered_gg)
            except Exception as exc:
                last_exc = exc
                self.note_issue("global/Nikke.gg-codes")
                self._gg_blocked = is_http_status(exc, 403) or is_http_status(exc, 429)
                log = logger.info if self._gg_blocked else logger.warning
                log(
                    "NIKKE code source %s failed: %s",
                    self._fetch_nikke_gg_codes.__name__,
                    format_http_error(exc),
                )

        # A repost cannot overrule a withdrawal or resolve an existing source conflict.
        posted = []
        try:
            posted = await self._livestream_codes()
            additions = [c for c in posted if (
                c.code not in expired_global and (c.code, c.server) not in disputed
                and (c.code, c.server) not in suspended
            )]
            all_codes = _merge_codes(all_codes, additions)
            succeeded += 1
        except Exception as exc:
            last_exc = exc
            _gachafeed.note_failure(self, exc)

        # 3. Community news fallback if there is no verified dated giveaway.
        if not posted and not self._gg_blocked:
            try:
                news_codes = await self._fetch_news_codes()
                all_codes = _merge_codes(all_codes, news_codes)
                succeeded += 1
            except Exception as exc:
                last_exc = exc
                self.note_issue("global/Nikke.gg-news")
                self._gg_blocked = is_http_status(exc, 403) or is_http_status(exc, 429)
                log = logger.info if self._gg_blocked else logger.warning
                log("NIKKE 新闻兑换码跳过：%s", format_http_error(exc))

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
                self.mark_authoritative_code_scope(
                    POCKETTACTICS_CODES_URL, "global", codes=pt_codes
                )
            except Exception as exc:
                last_exc = exc
                self.note_issue("global/PocketTactics")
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
        if disputed or suspended:
            self.note_issue("global/期限待核实")
            for row in all_codes:
                key = (row.code, row.server)
                if key in disputed or key in suspended:
                    # Neither date can drive a countdown or alert. Once one
                    # matching release expires, keep evidence but pause display.
                    self.listed_codes.add((row.code, row.server, row.source_url))
                    row.expire_at = None
                    row.source_url = NIKKE_PRYDWEN
                    row.source_title = "Prydwen 与 GameKee（期限不一致）"
                    if EXPIRY_CONFLICT not in row.tags:
                        row.tags.append(EXPIRY_CONFLICT)
        # A new issue with an explicit, future deadline supersedes an old archive.
        # Unconfirmed or undated entries must never revive an archived code.
        expired_by_server.update((code, "global") for code in expired_global)
        dated = {
            (c.code, c.server) for c in all_codes
            if c.expire_at and c.expire_at > self.now and c.status == "active"
            and "往期" not in c.tags
        }
        # If history has an unresolved conflict, a source later reporting
        # expiry must suspend that undated entry. Fresh dated issues still win.
        self.hold_undated_keys.update((expired_by_server & dated) | suspended)
        self.expired_code_keys.update(expired_by_server - dated - suspended)
        return [c for c in all_codes if (c.code, c.server) not in self.expired_code_keys]

    async def _fetch_cn_maintenance(self) -> list[MaintenanceInfo]:
        results: list[MaintenanceInfo] = []
        async for title, text, url, published in official_posts(
            self.client, "737341", "type=group_label&group_label_id=2079252",
            re.compile(r"停服更新公告|活动更新公告|停服维护公告|临时维护公告"),
        ):
            if re.search(r"(?:不|无需|无须|不需要)\s*停服|热更新", f"{title}\n{text[:450]}"):
                continue
            if not re.search(r"停服(?:维护|更新)|预计维护时间", text[:450]):
                continue
            info = await self.build_maintenance_from_text(
                title=title, text=_cn_maintenance_text(text, published),
                source_url=url, server="cn",
            )
            if (
                info and info.end_time
                and timedelta(0) < info.end_time - info.start_time <= timedelta(days=1)
                and abs(info.start_time - published) < timedelta(days=14)
            ):
                if reward := re.search(r"发放([^。]+?)作为停服补偿", text):
                    info.compensation = reward[1]
                results.append(info)
        return results

    async def _fetch_global_maintenance(self) -> list[MaintenanceInfo]:
        articles = await self._fetch_nikke_gg_news_articles()

        results: list[MaintenanceInfo] = []
        seen: set[tuple[str, datetime]] = set()
        for title, url, text in articles:
            if not is_en_maintenance_title(title):
                continue
            info = build_english_maintenance(
                game_id=self.game_id, now=self.now, title=title, text=text, source_url=url,
                default_tz=_UTC9, default_hours=4,
            )
            if info and (title, info.start_time) not in seen:
                seen.add((title, info.start_time))
                results.append(info)
        return results

    async def _fetch_official_maintenance(self) -> list[MaintenanceInfo]:
        return await fetch_notices(self.client, self.now, self.note_issue)

    async def fetch_maintenance(self) -> list[MaintenanceInfo]:
        results: list[MaintenanceInfo] = []
        succeeded = False
        for source, fetch in (
            ("global/NIKKE-EN", self._fetch_official_maintenance),
            ("global/Nikke.gg", self._fetch_global_maintenance),
            ("cn", self._fetch_cn_maintenance),
        ):
            if source == "global/Nikke.gg":
                # Never replace an official schedule with an earlier community copy.
                if any(m.status != "completed" for m in results):
                    continue
                if self._gg_blocked and self._news_cache is None:
                    self.note_issue(source)
                    continue
            try:
                known = {(m.server, m.start_time) for m in results}
                for info in await fetch():
                    key = info.server, info.start_time
                    if key not in known:
                        results.append(info)
                        known.add(key)
                succeeded = True
            except Exception as exc:
                self.note_issue(source)
                logger.info("NIKKE %s 维护源跳过：%s", source, format_http_error(exc))
        if not succeeded:
            raise RuntimeError("NIKKE maintenance sources failed")
        return results
