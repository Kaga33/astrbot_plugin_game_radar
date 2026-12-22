from __future__ import annotations

import asyncio
import html
import json
import re
import time
import unicodedata
import weakref
from datetime import UTC, datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import quote, urljoin, urlparse

import httpx

from ..config import CN_TZ
from ..extractors import extract_codes, html_to_text
from ..http_client import format_http_error, is_http_status, url_for_log
from ..logger import logger

if TYPE_CHECKING:
    from ..models import RedeemCode
    from .base import BaseGameAdapter

_SCRIPT_STYLE_RE = re.compile(
    r"<(script|style|noscript)[^>]*>.*?</\1>",
    re.IGNORECASE | re.DOTALL,
)
_NEXT_F_PUSH_RE = re.compile(
    r'self\.__next_f\.push\(\[\s*1\s*,\s*"((?:\\.|[^"\\])*)"\s*\]\)',
    re.DOTALL,
)

_SINGLE_USE_RE = re.compile(
    r"(?:"
    r"single[\s-]*use|"
    r"one[\s-]*time[\s-]*use|"
    r"one[\s-]*per[\s-]*account|"
    r"1\s*per\s*account|"
    r"unique\s*(?:cd[\s-]*)?(?:key|code)|"
    r"personal\s*(?:cd[\s-]*)?(?:key|code)|"
    r"限单账号|"
    r"一人一码|"
    r"单人限用|"
    r"仅限单次|"
    r"专属兑换码"
    r")",
    re.IGNORECASE,
)

_EN_MAINT_TITLE_RE = re.compile(
    r"(?:maintenance|patch\s*notes?|update\s*notices?|update\s*notes?|"
    r"version\s*update|emergency\s*update|メンテナンス)",
    re.IGNORECASE,
)

_EN_COMP_RE = re.compile(
    r"(?:maintenance\s*)?compensation\s*[:：]\s*([^\n]{2,180})",
    re.IGNORECASE,
)

_MONTH_MAP = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}

_TZ_OFFSETS = {
    "UTC": 0.0,
    "GMT": 0.0,
    "JST": 9.0,
    "KST": 9.0,
    "PST": -8.0,
    "PDT": -7.0,
    "EST": -5.0,
    "EDT": -4.0,
    "CST": 8.0,
}

_MONTH_NAMES_EXPR = (
    r"Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
    r"Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?"
)
_EN_WEEKDAY_OPT = r"(?:\s*\(\s*(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)[a-z]*\s*\))?"
_EN_TIME_EXPR = (
    r"(?P<hour>\d{1,2})\s*:\s*(?P<minute>\d{2})"
    r"(?::(?P<second>\d{2}))?(?:\s*(?P<ampm>AM|PM))?"
)

_EN_DT_MONTH_RE = re.compile(
    rf"(?P<month_name>{_MONTH_NAMES_EXPR})\.?\s+(?P<day>\d{{1,2}})"
    rf"(?:\s*,\s*(?P<year>20\d{{2}}))?"
    rf"(?:\s*,|\s+at)?\s+"
    rf"{_EN_TIME_EXPR}",
    re.IGNORECASE,
)
_EN_DT_YMD_RE = re.compile(
    rf"(?P<year>20\d{{2}})\s*[/-]\s*(?P<month>\d{{1,2}})\s*[/-]\s*(?P<day>\d{{1,2}})"
    rf"{_EN_WEEKDAY_OPT}\s*,?\s*{_EN_TIME_EXPR}",
    re.IGNORECASE,
)
_EN_DT_MD_RE = re.compile(
    rf"(?<!\d)(?P<month>\d{{1,2}})\s*/\s*(?P<day>\d{{1,2}})"
    rf"(?:\s*/\s*(?P<year>20\d{{2}}))?"
    rf"{_EN_WEEKDAY_OPT}\s*,?\s*{_EN_TIME_EXPR}",
    re.IGNORECASE,
)
_EN_TIME_ONLY_RE = re.compile(rf"^{_EN_TIME_EXPR}$", re.IGNORECASE)

_EN_DT_TOKEN = (
    rf"(?:(?:{_MONTH_NAMES_EXPR})\.?\s+\d{{1,2}}(?:\s*,\s*20\d{{2}})?(?:\s*,|\s+at)?\s+"
    rf"|\d{{4}}\s*[/-]\s*\d{{1,2}}\s*[/-]\s*\d{{1,2}}{_EN_WEEKDAY_OPT}\s*,?\s*"
    rf"|\d{{1,2}}\s*/\s*\d{{1,2}}(?:\s*/\s*20\d{{2}})?{_EN_WEEKDAY_OPT}\s*,?\s*)"
    rf"\d{{1,2}}\s*:\s*\d{{2}}(?::\d{{2}})?(?:\s*(?:AM|PM))?"
)
_EN_END_TOKEN = (
    rf"(?:{_EN_DT_TOKEN}|\d{{1,2}}\s*:\s*\d{{2}}(?::\d{{2}})?(?:\s*(?:AM|PM))?)"
)
_EN_TZ_TOKEN = r"(?:UTC|GMT)(?:\s*[+-]\s*\d{1,2}(?::\d{2})?)?|JST|KST|PST|PDT|EST|EDT|CST"
_EN_RANGE_RE = re.compile(
    rf"(?P<start>{_EN_DT_TOKEN})(?:\s*\(?(?P<start_tz>{_EN_TZ_TOKEN})\)?)?"
    rf"\s*(?:-|–|—|~|～|\bto\b)\s*(?P<end>{_EN_END_TOKEN})"
    rf"(?:\s*\(?(?P<tz>{_EN_TZ_TOKEN})\)?)?",
    re.IGNORECASE,
)

# Common English / CSS / UI uppercase words that must never be treated as redeem codes
_EN_WORD_BLACKLIST = {
    "ACTIVE",
    "REDEEM",
    "CODES",
    "EXPIRED",
    "WORKING",
    "REPORTED",
    "RELEASE",
    "STATUS",
    "REWARD",
    "REWARDS",
    "UPDATE",
    "UPDATED",
    "PATCH",
    "NOTES",
    "NOTICE",
    "NOTICES",
    "MAINTENANCE",
    "SCHEDULE",
    "SCHEDULED",
    "EXPECTED",
    "DURATION",
    "DETAILS",
    "DETAIL",
    "VERSION",
    "SERVER",
    "SERVERS",
    "GLOBAL",
    "AMERICAS",
    "EUROPE",
    "SINGLE",
    "ACCOUNT",
    "LIMITED",
    "VOUCHER",
    "VOUCHERS",
    "RECRUIT",
    "ADVANCED",
    "GROWTH",
    "MANUAL",
    "MODULE",
    "MODULES",
    "BURST",
    "SKILL",
    "NORMAL",
    "ATTACKER",
    "DEFENDER",
    "SUPPORTER",
    "ELYSION",
    "MISSILIS",
    "TETRA",
    "PILGRIM",
    "ABNORMAL",
    "DARLING",
    "CREDIT",
    "CREDITS",
    "SPECIAL",
    "LAUNCH",
    "OROBERYL",
    "CREDS",
    "BORDER",
    "MARGIN",
    "PADDING",
    "HEIGHT",
    "WIDTH",
    "CENTER",
    "DISPLAY",
    "FLEXBOX",
    "INLINE",
    "SCRIPT",
    "STYLES",
    "HEADER",
    "FOOTER",
    "BUTTON",
    "BANNER",
    "AVATAR",
    "STRONG",
    "TARGET",
    "WINDOW",
    "OBJECT",
    "STRING",
    "NUMBER",
    "RETURN",
    "EXPORT",
    "IMPORT",
    "STATIC",
    "PUBLIC",
    "COMMON",
    "MOBILE",
    "PC",
    "IOS",
    "ANDROID",
    "TIKTOK",
    "INSTAGRAM",
    "YOUTUBE",
    "FACEBOOK",
    "BLUESKY",
    "DISCORD",
    "TWITTER",
    "REDDIT",
    "WEBSITE",
}

_EN_MAINT_CONTEXT_RE = re.compile(
    r"(?:expected\s+maintenance\s+(?:duration|time|period)|"
    r"(?:scheduled|server)\s+maintenance|"
    r"maintenance\s+(?:time|period|schedule|duration|hours)|"
    r"update\s*(?:&|and)?\s*maintenance\s*time)",
    re.IGNORECASE,
)
_EN_DATE_LABEL_RE = re.compile(r"^[ \t]*(?:1\.\s*)?date\s*[:：]", re.I | re.M)

_PT_BLOCK_RE = re.compile(
    r"<(h[1-6]|p|summary|ul)[^>]*>(.*?)</\1>",
    re.IGNORECASE | re.DOTALL,
)
_PT_LI_RE = re.compile(r"<li[^>]*>(.*?)</li>", re.IGNORECASE | re.DOTALL)
_PT_STRONG_CODE_RE = re.compile(
    r"<(strong|b|code)[^>]*>\s*([A-Za-z0-9]{5,32})\s*</\1>",
    re.IGNORECASE,
)
_PT_LEADING_CODE_RE = re.compile(r"^\s*([A-Za-z0-9]{5,32})\s*[-–—:|]\s*(.+)$")
_LIMITED_RE = re.compile(
    r"(?:usage\s*limit|limited\s*(?:quantity|uses?)|限额|限量)",
    re.IGNORECASE,
)


async def request_text(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    max_retries: int = 2,
    **kwargs: Any,
) -> str:
    """Perform an HTTP request and return response text, retrying transport and 5xx errors."""
    last_exc: Exception | None = None
    for attempt in range(max_retries + 1):
        try:
            resp = await client.request(method, url, **kwargs)
            if 400 <= resp.status_code < 500:
                resp.raise_for_status()
            if resp.status_code >= 500:
                raise httpx.HTTPStatusError(
                    f"Server error {resp.status_code}",
                    request=resp.request,
                    response=resp,
                )
            return resp.text
        except (httpx.TransportError, httpx.HTTPStatusError) as exc:
            if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code < 500:
                raise
            last_exc = exc
            if attempt < max_retries:
                delay = float(attempt + 1)
                logger.debug(
                    "HTTP %s %s failed (%s), retrying in %.1fs...",
                    method,
                    url_for_log(url),
                    format_http_error(exc),
                    delay,
                )
                await asyncio.sleep(delay)
    assert last_exc is not None
    raise last_exc


def strip_style_script_html(raw: str) -> str:
    """Strip <script>, <style>, <noscript> blocks and normalize HTML to plain text."""
    if not raw:
        return ""
    cleaned = _SCRIPT_STYLE_RE.sub(" ", raw)
    return html_to_text(cleaned)


def extract_nextjs_flight_chunks(html_text: str) -> list[str]:
    """Extract decoded Next.js App Router self.__next_f.push string payloads."""
    chunks: list[str] = []
    for m in _NEXT_F_PUSH_RE.finditer(html_text):
        raw_str = m.group(1)
        try:
            decoded = json.loads(f'"{raw_str}"')
        except json.JSONDecodeError:
            continue
        if isinstance(decoded, str):
            chunks.append(decoded)
    return chunks


def extract_nextjs_article_html(html_text: str) -> str:
    """Extract the article HTML fragment embedded in Next.js RSC flight data."""
    best = ""
    for chunk in extract_nextjs_flight_chunks(html_text):
        if "<p>" in chunk or "<p " in chunk or "<h3>" in chunk or "<h4>" in chunk:
            if len(chunk) > len(best):
                best = chunk
    return best


def infer_channel(text: str, default: str = "") -> str:
    """Infer distribution channel label from announcement or reward context."""
    normalized = unicodedata.normalize("NFKC", text)
    if re.search(r"livestream|live\s*stream|前瞻|特别节目|直播", normalized, re.IGNORECASE):
        return "前瞻直播"
    if re.search(r"(?<![A-Za-z])discord(?![A-Za-z])", normalized, re.IGNORECASE):
        return "Discord"
    if re.search(
        r"(?<![A-Za-z])(?:twitter|推特|x/twitter|twitter/x)(?![A-Za-z])"
        r"|(?:on|via|from)\s+X(?![A-Za-z0-9])",
        normalized,
        re.IGNORECASE,
    ):
        return "X/推特"
    if re.search(r"(?<![A-Za-z])taptap(?![A-Za-z])", normalized, re.IGNORECASE):
        return "TapTap"
    if re.search(r"b站|bilibili", normalized, re.IGNORECASE):
        return "B站"
    if "媒体合作" in normalized:
        return "媒体合作"
    return default


def is_single_use_code_line(text: str) -> bool:
    """Return True if a code line/row describes a single-use or personal code."""
    normalized = unicodedata.normalize("NFKC", text)
    return bool(_SINGLE_USE_RE.search(normalized))


def is_en_maintenance_title(title: str) -> bool:
    """Return True if an English or Japanese title denotes maintenance/update notes."""
    normalized = unicodedata.normalize("NFKC", title)
    return bool(_EN_MAINT_TITLE_RE.search(normalized))


def extract_en_compensation(text: str) -> str:
    """Extract English maintenance compensation summary from announcement text."""
    normalized = unicodedata.normalize("NFKC", text)
    if m := _EN_COMP_RE.search(normalized):
        comp = m.group(1).strip(" .;-")
        return comp[:200]
    if match := re.search(
        r"compensation will be sent[^\n:]{0,160}:\s*([^\n]{2,180})", normalized, re.I
    ):
        return match[1].strip()
    return ""


def is_valid_promo_code(token: str) -> bool:
    """Filter out common English words, CSS/HTML tokens, and non-code strings."""
    code = token.strip().upper()
    if len(code) < 5 or len(code) > 32:
        return False
    if not re.fullmatch(r"[A-Z0-9]+", code):
        return False
    if not any("A" <= ch <= "Z" for ch in code):
        return False
    if code in _EN_WORD_BLACKLIST:
        return False
    # Reject CSS-like 6-char hex colors if all hex digits and no letters > F
    return not (len(code) == 6 and all(ch in "0123456789ABCDEF" for ch in code))


def parse_iso_to_cn(raw: str | None, *, default_tz: timezone = CN_TZ) -> datetime | None:
    """Parse an ISO-8601 datetime string and normalize it to CN_TZ (+08:00)."""
    if not raw or not raw.strip():
        return None
    cleaned = raw.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=default_tz)
    return dt.astimezone(CN_TZ).replace(microsecond=0)


def _parse_tz_token(raw: str | None, default_tz: timezone) -> timezone | None:
    if not raw:
        return default_tz
    cleaned = raw.strip().upper().replace(" ", "")
    if cleaned in _TZ_OFFSETS:
        return timezone(timedelta(hours=_TZ_OFFSETS[cleaned]))
    m = re.fullmatch(r"(?:UTC|GMT)([+-])(\d{1,2})(?::(\d{2}))?", cleaned)
    if m:
        sign = 1 if m.group(1) == "+" else -1
        hours = int(m.group(2))
        minutes = int(m.group(3) or 0)
        if hours >= 24 or minutes >= 60:
            return None
        return timezone(sign * timedelta(hours=hours, minutes=minutes))
    return default_tz


def _to_24h(hour: int, ampm: str | None) -> int:
    if not ampm:
        return hour
    up = ampm.upper()
    if up == "PM" and hour < 12:
        return hour + 12
    if up == "AM" and hour == 12:
        return 0
    return hour


def _closest_year_tz(
    month: int,
    day: int,
    hour: int,
    minute: int,
    second: int,
    tz: timezone,
    ref: datetime,
) -> datetime | None:
    ref_tz = ref.astimezone(tz)
    candidates: list[datetime] = []
    for yr in (ref_tz.year - 1, ref_tz.year, ref_tz.year + 1):
        try:
            candidates.append(datetime(yr, month, day, hour, minute, second, tzinfo=tz))
        except ValueError:
            continue
    if not candidates:
        return None
    return min(candidates, key=lambda dt: abs((dt - ref_tz).total_seconds()))


def _english_clock(match: re.Match[str]) -> tuple[int, int, int] | None:
    hour = int(match["hour"])
    if match["ampm"] and not 1 <= hour <= 12:
        return None
    hour = _to_24h(hour, match["ampm"])
    minute, second = int(match["minute"]), int(match["second"] or 0)
    if hour > 24 or minute > 59 or second > 59 or (hour == 24 and (minute or second)):
        return None
    return hour, minute, second


def _parse_en_dt(raw: str, tz: timezone | None, ref: datetime) -> datetime | None:
    if tz is None:
        return None
    s = unicodedata.normalize("NFKC", raw).strip()
    m = _EN_DT_MONTH_RE.search(s) or _EN_DT_YMD_RE.search(s) or _EN_DT_MD_RE.search(s)
    if not m or not (clock := _english_clock(m)):
        return None
    month_name = m.groupdict().get("month_name")
    month = _MONTH_MAP[month_name.lower()] if month_name else int(m["month"])
    day = int(m["day"])
    hour, minute, second = clock
    if m["year"]:
        try:
            dt = datetime(int(m["year"]), month, day, hour % 24, minute, second, tzinfo=tz)
        except ValueError:
            return None
    else:
        dt = _closest_year_tz(month, day, hour % 24, minute, second, tz, ref)
    return dt + timedelta(days=1) if dt and hour == 24 else dt


def parse_english_maintenance_range(
    text: str,
    ref: datetime,
    *,
    default_tz: timezone = UTC,
    require_context: bool = False,
    allow_date_label: bool = True,
) -> tuple[datetime | None, datetime | None]:
    """Parse English maintenance datetime ranges (e.g. UTC / UTC+9 / UTC+8) into CN_TZ."""
    normalized = unicodedata.normalize("NFKC", text)
    matches = list(_EN_RANGE_RE.finditer(normalized))
    if not matches:
        return None, None

    # Prefer ranges that appear near explicit maintenance timing headers
    candidate_matches: list[re.Match[str]] = []
    for label in (_EN_MAINT_CONTEXT_RE, _EN_DATE_LABEL_RE):
        if label is _EN_DATE_LABEL_RE and not allow_date_label:
            break
        for kw in label.finditer(normalized):
            nearby = [m for m in matches if 0 <= m.start() - kw.start() <= 180]
            if nearby:
                candidate_matches.extend(nearby)
                break
        if candidate_matches:
            break

    if not candidate_matches:
        if require_context:
            return None, None
        candidate_matches = matches

    # Within selected candidates, prefer Asia / UTC+8 / UTC+9 over Americas/Europe lines
    chosen = candidate_matches[0]
    for m in candidate_matches:
        line_start = normalized.rfind("\n", 0, m.start()) + 1
        line_end = normalized.find("\n", m.end())
        line_slice = normalized[line_start : len(normalized) if line_end == -1 else line_end]
        tz_str = (m["tz"] or m["start_tz"] or "").upper()
        if "ASIA" in line_slice.upper() or "UTC+8" in tz_str or "UTC+9" in tz_str:
            chosen = m
            break

    tz = _parse_tz_token(chosen["start_tz"] or chosen["tz"], default_tz)
    if tz is None:
        return None, None
    end_tz = _parse_tz_token(chosen["tz"], tz)
    start_local = _parse_en_dt(chosen["start"], tz, ref)
    if start_local is None or end_tz is None:
        return None, None

    end_raw = chosen["end"].strip()
    if tm := _EN_TIME_ONLY_RE.fullmatch(end_raw):
        clock = _english_clock(tm)
        if clock is None:
            return None, None
        hour, minute, second = clock
        end_local = start_local.astimezone(end_tz).replace(
            hour=hour % 24, minute=minute, second=second
        )
        if hour == 24 or end_local < start_local:
            end_local += timedelta(days=1)
    else:
        end_local = _parse_en_dt(end_raw, end_tz, start_local)
    if end_local is None or end_local <= start_local:
        return None, None
    return start_local.astimezone(CN_TZ), end_local.astimezone(CN_TZ)


_REGION_ONLY_RE = re.compile(
    r"\b(?:taiwan(?:ese)?|tw|china|cn|japan(?:ese)?|jp|korea(?:n)?|kr|sea|hk)"
    r"[\s-]*(?:server|region|only|exclusive)\b|"
    r"\b(?:only|exclusive(?:ly)?)\s+(?:on|in|for|to)\s+(?:the\s+)?"
    r"(?:taiwan|tw|china|cn|japan|jp|korea|kr|sea|hk)\b|"
    r"\b(?:not (?:available )?(?:on |in |for )?global|global excluded)\b|"
    r"\b(?:america|europe|asia|eu|na|us|latam)[\s-]+(?:only|exclusive)\b|"
    r"(?:台服|港澳台|日服|韩服|国服|美服|欧服|亚服)(?:限定|专属|可用)|"
    r"仅限?(?:台服|港澳台|日服|韩服|国服|美服|欧服|亚服)",
    re.IGNORECASE,
)
_NON_GLOBAL_CARD = re.compile(
    r"(?:cn|china|taiwan|tw|hongkong|hk|jp|japan|kr|korea|asia|na|eu|america|europe)"
    r"(?:[-_ ]only)?", re.I,
)
_PT_MODIFIED = re.compile(
    r"""(?:<meta\b(?=[^>]*article:modified_time["'])[^>]*\bcontent\s*=\s*|dateModified["']\s*:\s*)"""
    r"""["']([^"']+)["']""", re.IGNORECASE,
)


def parse_pockettactics_codes(
    page_html: str, *, now: datetime | None = None,
) -> list[tuple[str, str, str, list[str], str]]:
    """Parse active code entries from PocketTactics code guide HTML.

    Returns a list of (code, reward, channel, tags, raw_line_text).
    """
    results: list[tuple[str, str, str, list[str], str]] = []
    seen: set[str] = set()
    in_active = False
    entered_expired_section = False
    explicit_empty = False
    in_other_region = False
    if now is not None and (stamp := _PT_MODIFIED.search(page_html)):
        modified = parse_iso_to_cn(stamp.group(1))
        if modified is None or now - modified > timedelta(days=30):
            raise ValueError(f"PocketTactics 列表长期未更新 ({stamp.group(1)[:10]})")

    content = re.sub(
        r"<(nav|header|footer|aside)\b[^>]*>.*?</\1>", "", page_html, flags=re.I | re.S
    )
    for m in _PT_BLOCK_RE.finditer(content):
        tag = m.group(1).lower()
        inner = m.group(2)
        if tag != "ul":
            heading = " ".join(strip_style_script_html(inner).split()).lower()
            is_heading_tag = tag.startswith("h")
            if (
                not in_other_region and not _REGION_ONLY_RE.search(heading)
                and re.search(r"\bno (?:active|working|new) (?:[\w: -]{1,40} )?codes\b", heading)
            ):
                explicit_empty = True
            is_short_label = len(heading) <= 60 and (
                heading.endswith(":")
                or "<strong" in inner.lower()
                or "<b>" in inner.lower()
                or tag == "summary"
                or re.fullmatch(
                    r"(?:active|working|new|expired|inactive|old)\s+[^.!?\n]{0,40}codes?:?",
                    heading,
                )
                is not None
            )
            if not (is_heading_tag or is_short_label):
                continue
            if _REGION_ONLY_RE.search(heading):
                if is_heading_tag or heading.endswith(":") or len(heading.split()) <= 5:
                    in_other_region = True
                continue
            if "global" in heading or (
                is_heading_tag and re.fullmatch(r"(?:active|working|new) codes:?", heading)
            ):
                in_other_region = False

            if "expired" in heading or (
                is_heading_tag
                and any(
                    stop in heading
                    for stop in ("what are ", "how do i ", "how to redeem", "more ", "related")
                )
            ):
                in_active = False
                if "expired" in heading:
                    entered_expired_section = True
            elif (
                "expired" not in heading
                and "how" not in heading
                and "what" not in heading
                and (
                    re.search(r"\b(?:active|working)\b", heading)
                    or (not entered_expired_section and re.search(
                        r"\b(?:latest|new|global)\b.*\bcodes?\b", heading
                    ))
                )
            ):
                in_active = True
            continue

        if not in_active or in_other_region:
            continue

        for li_raw in _PT_LI_RE.findall(inner):
            li_text = " ".join(strip_style_script_html(li_raw).split())
            if not li_text or is_single_use_code_line(li_text) or _REGION_ONLY_RE.search(li_text):
                continue

            code = ""
            reward = ""
            for sm in _PT_STRONG_CODE_RE.finditer(li_raw):
                cand = sm.group(2)
                if is_valid_promo_code(cand):
                    code = cand.upper()
                    tail = " ".join(strip_style_script_html(li_raw[sm.end() :]).split())
                    reward = tail.lstrip(" -–—:|")[:120]
                    break
            if not code and (lm := _PT_LEADING_CODE_RE.match(li_text)):
                cand = lm.group(1)
                if is_valid_promo_code(cand):
                    code = cand.upper()
                    reward = lm.group(2).strip()[:120]

            if not code or code in seen:
                continue
            seen.add(code)

            channel = infer_channel(li_text, default="")
            tags = ["限额"] if _LIMITED_RE.search(li_text) else []
            results.append((code, reward, channel, tags, li_text))

    if now is not None and not results and not (explicit_empty and entered_expired_section):
        raise ValueError("PocketTactics 未找到有效兑换码列表结构")
    return results


async def fetch_pockettactics_codes(
    adapter: BaseGameAdapter, url: str, game_label: str
) -> list[RedeemCode]:
    """Build a complete list before the caller publishes any per-server evidence."""
    page_html = await request_text(adapter.client, "GET", url)
    listing: list[RedeemCode] = []
    for code, reward, channel, tags, text in parse_pockettactics_codes(page_html, now=adapter.now):
        listing.extend(
            await adapter.build_codes_from_text(
                title=f"PocketTactics {game_label} Codes",
                text=text,
                source_url=url,
                server="global",
                channel=channel,
                tags=tags,
                structured_codes=[(code, reward, None)],
            )
        )
    return listing


# ---------------------------------------------------------------------------
# Shared Prydwen codes parser (NTE, WW, Endfield, Genshin, HSR, ZZZ)
# ---------------------------------------------------------------------------

_PRYDWEN_CARD_RE = re.compile(
    r'<article\b(?=[^>]*\bclass="[^"]*\bcode-card\b)([^>]*)>(.*?)</article>',
    re.IGNORECASE | re.DOTALL,
)
_PRYDWEN_ATTR_RE = re.compile(r'([\w-]+)="([^"]*)"')
_PRYDWEN_REWARDS_P_RE = re.compile(
    r'<p\s+class="code-rewards"[^>]*>(.*?)</p>',
    re.IGNORECASE | re.DOTALL,
)
_PRYDWEN_REWARD_SPAN_SPLIT_RE = re.compile(r'<span\s+class="code-reward"[^>]*>', re.IGNORECASE)
_PRYDWEN_ARCHIVE_CODE_RE = re.compile(
    r'<(?P<tag>[\w-]+)\b(?P<attrs>[^>]*\bdata-archive-code="[^"]+"[^>]*)>'
    r'(?:(?P<body>.*?)</(?P=tag)>)?', re.I | re.S,
)


def _clean_html_line(raw_html: str) -> str:
    return " ".join(strip_style_script_html(raw_html).split())


def _prydwen_global_entry(attrs: dict[str, str], text: str) -> bool:
    # "Not available on CN server" is positive international evidence.
    restriction = re.sub(
        r"\b(?:not (?:available|valid|redeemable)|except|excludes?)\s+"
        r"(?:(?:on|in|for)\s+)?(?:the\s+)?(?:cn|china)\b", "", text, flags=re.I
    )
    return not (
        is_single_use_code_line(text)
        or any(_NON_GLOBAL_CARD.fullmatch(attrs.get(k, "")) for k in ("data-region", "data-server"))
        or _REGION_ONLY_RE.search(restriction)
    )


def parse_prydwen_codes(
    page_html: str, *, now: datetime | None = None,
) -> tuple[list[tuple[str, str, str, list[str], datetime | None, str]], set[str]]:
    """Parse active and archived redeem codes from any Prydwen /codes page HTML."""
    expired_codes: set[str] = set()
    for entry in _PRYDWEN_ARCHIVE_CODE_RE.finditer(page_html):
        attrs = {
            k.lower(): html.unescape(v).strip()
            for k, v in _PRYDWEN_ATTR_RE.findall(entry["attrs"])
        }
        cand = attrs.get("data-archive-code", "").upper()
        if is_valid_promo_code(cand) and _prydwen_global_entry(
            attrs, _clean_html_line(entry["body"] or "")
        ):
            expired_codes.add(cand)

    active: dict[str, tuple[str, str, str, list[str], datetime | None, str]] = {}
    for attrs_raw, body in _PRYDWEN_CARD_RE.findall(page_html):
        attrs = {
            k.lower(): html.unescape(v).strip()
            for k, v in _PRYDWEN_ATTR_RE.findall(attrs_raw)
        }
        classes = attrs.get("class", "").lower().split()
        if "code-card" not in classes:
            continue
        raw_code = attrs.get("data-code", "")
        if not raw_code:
            raise ValueError("Prydwen 卡片缺少兑换码字段")
        if not is_valid_promo_code(raw_code):
            continue
        code = raw_code.upper()
        card_text = _clean_html_line(body)
        if not _prydwen_global_entry(attrs, card_text):
            continue
        state = attrs.get("data-state", "").lower()
        manually_expired = attrs.get("data-manually-expired", "").lower() == "true"
        if manually_expired or state in {"expired", "inactive"} or "is-expired" in classes:
            expired_codes.add(code)
            continue
        if state != "active":
            raise ValueError("Prydwen 兑换码缺少可识别的状态")

        reward_parts: list[str] = []
        if rp_match := _PRYDWEN_REWARDS_P_RE.search(body):
            chunks = _PRYDWEN_REWARD_SPAN_SPLIT_RE.split(rp_match.group(1))
            for chunk in chunks[1:]:
                cleaned_reward = _clean_html_line(chunk)
                if cleaned_reward:
                    reward_parts.append(cleaned_reward)
        rewards = ", ".join(reward_parts)

        expire_at = parse_iso_to_cn(attrs.get("data-expires-at", ""))
        if attrs.get("data-expires-at") and expire_at is None:
            raise ValueError("Prydwen 截止时间格式无效")
        code_group = attrs.get("data-code-group", "").lower()
        if any(kw in code_group for kw in ("live", "stream")):
            channel = "前瞻直播"
        else:
            channel = infer_channel(f"{code_group} {card_text}", default="")

        tags = ["限额"] if _LIMITED_RE.search(card_text) else []
        if code not in active or (now and expire_at and expire_at > now):
            active[code] = (code, rewards, channel, tags, expire_at, card_text)

    if not active and not expired_codes:
        raise ValueError("Prydwen 未返回可识别的活跃或归档列表")
    if now is not None:
        # A fresh, explicitly dated reissue wins regardless of where archived rows occur.
        expired_codes.difference_update(
            code for code, row in active.items() if row[4] is not None and row[4] > now
        )
    return [row for key, row in active.items() if key not in expired_codes], expired_codes


async def fetch_prydwen_codes(
    client: httpx.AsyncClient,
    url: str,
    *,
    now: datetime,
) -> tuple[list[tuple[str, str, str, list[str], datetime | None, str]], set[str]]:
    """Fetch and parse a Prydwen /codes page."""
    page_html = await request_text(client, "GET", url)
    return parse_prydwen_codes(page_html, now=now)


# ---------------------------------------------------------------------------
# Shared Ali213 CN plain-text backup (clause-level CN isolation + global rate limiter)
# ---------------------------------------------------------------------------

ALI213_SEARCH_BASE_URL = "https://so.ali213.net/s/c?keyword="
_ALI213_MIN_INTERVAL_SEC = 1.2
_ALI213_429_COOLDOWN_SEC = 3.0
_ALI213_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)
_ALI213_NEXT_ALLOWED_MONO: float = 0.0

_ALI213_YMD_RE = re.compile(r"(20\d{2})[-/.](\d{1,2})[-/.](\d{1,2})")
_ALI213_GLLIST_RE = re.compile(
    r'<ul[^>]*class="[^"]*glList[^"]*"[^>]*>(.*?)</ul>',
    re.IGNORECASE | re.DOTALL,
)
_ALI213_LI_RE = re.compile(r"<li[^>]*>(.*?)</li>", re.IGNORECASE | re.DOTALL)
_ALI213_TITLE_LINK_RE = re.compile(
    r'<a[^>]*href="([^"]+)"[^>]*class="[^"]*glTitle[^"]*"[^>]*>(.*?)</a>'
    r'|<a[^>]*class="[^"]*glTitle[^"]*"[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
    re.IGNORECASE | re.DOTALL,
)
_ALI213_FRONT_TAG_RE = re.compile(
    r'<span[^>]*class="[^"]*titleFront[^"]*"[^>]*>.*?</span>',
    re.IGNORECASE | re.DOTALL,
)
_ALI213_LINK_TIME_RE = re.compile(
    r'class="[^"]*glLinkTime[^"]*"[^>]*>.*?(20\d{2}-\d{1,2}-\d{1,2})',
    re.IGNORECASE | re.DOTALL,
)
_ALI213_CONTENTBOX_RE = re.compile(
    r'<div[^>]*class="[^"]*contentbox[^"]*"[^>]*>(.*)',
    re.IGNORECASE | re.DOTALL,
)
_ALI213_CONTENT_CUT_RE = re.compile(
    r'(?:<table[^>]*class="[^"]*hidden-table|<div[^>]*class="[^"]*(?:page|newsapp|related|comment)|'
    r"热门攻略|相关推荐)",
    re.IGNORECASE,
)
_ALI213_META_DESC_RE = re.compile(
    r'<meta[^>]*name="description"[^>]*content="([^"]*)"'
    r'|<meta[^>]*content="([^"]*)"[^>]*name="description"',
    re.IGNORECASE,
)
_ALI213_PUBDATE_RE = re.compile(r'"pubDate"\s*:\s*"(20\d{2}-\d{1,2}-\d{1,2})')
_ALI213_SUMMARY_REWARD_RE = re.compile(
    r"(?:全部兑换)?(?:合计|共|总计)?(?:可(?:领取|获得))?\s*([^，。,.\n]{2,40}?奖励)"
)

_CN_SERVER_RE = re.compile(r"(?:国服|中国大陆服|简中服|国内服|大陆服)")
_CN_NEGATED_RE = re.compile(
    r"(?:非\s*(?:国服|中国大陆服|简中服|国内服|大陆服)"
    r"|(?:与|和|同)\s*(?:国服|中国大陆服|简中服|国内服|大陆服)\s*(?:暂)?(?:不通用|不互通|不同|无关)"
    r"|(?:国服|中国大陆服|简中服|国内服|大陆服)\s*"
    r"(?:暂不可用|暂不支持|暂无|不可用|无法使用|不能用|不可兑换|无法兑换|不能兑换|"
    r"不适用|不支持|无效|除外|不行|不通用|不互通)"
    r"|(?:暂)?(?:不适用于?|不支持)\s*(?:国服|中国大陆服|简中服|国内服|大陆服)"
    r"|仅限?\s*(?:国际服|外服|海外服|全球服|美服|欧服|亚服|日服|韩服|台服|港澳台服|东南亚服))"
)
_GLOBAL_SERVER_RE = re.compile(
    r"(?:国际服|外服|海外服|全球服|美服|欧服|亚服|日服|韩服|台服|港澳台服|东南亚服|"
    r"(?<![a-z])global(?![a-z]))",
    re.IGNORECASE,
)
_BOTH_NEGATED_RE = re.compile(r"(?:暂|并)?(?:不|非|不可|不能|无法)\s*(?:通用|互通)")
_BOTH_SERVER_RE = re.compile(r"(?<!不)(?<!非)(?:通用|全服|双服|互通)")
_ALI213_STOP_SECTION_RE = re.compile(
    r"^(?:[一二三四五六七八九十0-9]+[、.．)）]\s*|【|\[|#+)?\s*"
    r"(?:使用方法|兑换方法|兑换流程|领取方法|领取流程|使用教程|热门攻略|相关推荐)"
)
_SERVER_MARKER_HINT = (
    r"(?:国服|中国大陆服|简中服|国内服|大陆服|国际服|外服|海外服|全球服|"
    r"美服|欧服|亚服|日服|韩服|台服|港澳台服|东南亚服|通用|全服|双服|"
    r"不通用|不可用|暂不可用|暂不支持|仅限?|非国服)"
)
_SERVER_MARKER_HINT_RE = re.compile(_SERVER_MARKER_HINT, re.IGNORECASE)
_CODE_ANCHOR_PREFIX_RE = re.compile(
    r"^(?:[\d一二三四五六七八九十]+[、.．)）]\s*)?"
    r"(?:(?:国服|中国大陆服|简中服|国内服|大陆服|国际服|外服|海外服|全球服|"
    r"美服|欧服|亚服|日服|韩服|台服|港澳台服|东南亚服|非国服|"
    r"仅限?(?:国际服|外服|海外服|全球服)|通用|双服|全服)\s*(?:专属|限定|通用)?)?"
    r"(?:兑换码|礼包码|福利码|口令码|激活码|CDK|code)\s*\d*\s*[:：]",
    re.IGNORECASE,
)
_CODE_ANCHOR_ANY_RE = re.compile(
    r"(?:兑换码|礼包码|福利码|口令码|激活码|CDK|code)\s*\d*\s*[:：]",
    re.IGNORECASE,
)
_SERVER_LABEL_COLON_PREFIX_RE = re.compile(
    r"^(?:[\d一二三四五六七八九十]+[、.．)）]\s*)?"
    r"(?:国服|中国大陆服|简中服|国内服|大陆服|国际服|外服|海外服|全球服|"
    r"美服|欧服|亚服|日服|韩服|台服|港澳台服|东南亚服|非国服|"
    r"仅限?(?:国际服|外服|海外服|全球服)|通用码?|双服|全服)"
    r"\s*(?:专属|限定|通用)?(?:兑换码|礼包码|码)?\s*\d*\s*[:：]",
    re.IGNORECASE,
)
_BARE_SERVER_LABEL_RE = re.compile(
    r"^(?:[\d一二三四五六七八九十]+[、.．)）]\s*)?"
    r"(?:国服|中国大陆服|简中服|国内服|大陆服|国际服|外服|海外服|全球服|"
    r"美服|欧服|亚服|日服|韩服|台服|港澳台服|东南亚服|非国服|通用|双服|全服)"
    r"(?:\s*[/、,，]\s*(?:国服|中国大陆服|简中服|国内服|大陆服|国际服|外服|海外服|全球服|"
    r"美服|欧服|亚服|日服|韩服|台服|港澳台服|东南亚服|通用|双服|全服))*$",
    re.IGNORECASE,
)
_CN_SHORT_LABEL_ANCHOR_RE = re.compile(
    r"^(?:[\d一二三四五六七八九十]+[、.．)）]\s*)?"
    r"(?:国服|中国大陆服|简中服|国内服|大陆服|通用|双服|全服)"
    r"(?:专属|限定|通用)?(?:兑换码|礼包码|码)?\s*\d*\s*[:：]\s*(.+)$"
)


def _get_ali213_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _ALI213_LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _ALI213_LOCKS[loop] = lock
    return lock


async def ali213_request_text(client: httpx.AsyncClient, url: str) -> str | None:
    """Rate-limited GET helper for Ali213 that prevents HTTP 429 across concurrent adapters."""
    global _ALI213_NEXT_ALLOWED_MONO
    lock = _get_ali213_lock()
    async with lock:
        now_mono = time.monotonic()
        if _ALI213_NEXT_ALLOWED_MONO > now_mono:
            await asyncio.sleep(_ALI213_NEXT_ALLOWED_MONO - now_mono)
        try:
            text = await request_text(client, "GET", url, max_retries=1)
        except Exception as exc:
            if is_http_status(exc, 429):
                _ALI213_NEXT_ALLOWED_MONO = time.monotonic() + _ALI213_429_COOLDOWN_SEC
                logger.info("Ali213 返回 HTTP 429（频率受限），已退避冷却并跳过：%s", url)
                return None
            _ALI213_NEXT_ALLOWED_MONO = time.monotonic() + _ALI213_MIN_INTERVAL_SEC
            raise
        _ALI213_NEXT_ALLOWED_MONO = time.monotonic() + _ALI213_MIN_INTERVAL_SEC
        return text


def build_ali213_search_url(keyword: str) -> str:
    return f"{ALI213_SEARCH_BASE_URL}{quote(keyword, safe='+')}"


def _is_valid_ali213_article_url(raw_url: str) -> bool:
    try:
        parsed = urlparse(raw_url.strip())
        host = parsed.hostname or ""
        if parsed.scheme not in {"http", "https"} or parsed.username or parsed.port:
            return False
    except ValueError:
        return False
    if not (host == "ali213.net" or host.endswith(".ali213.net")) or host.startswith("patch."):
        return False
    path = (parsed.path or "").strip().rstrip("/").lower()
    if not path or path.endswith(("/index.html", "/index.htm", "index.html", "index.htm")):
        return False
    return True


def _parse_ymd_cn(raw_date: str | None) -> datetime | None:
    if not raw_date:
        return None
    if m := _ALI213_YMD_RE.search(raw_date):
        try:
            return datetime(
                int(m.group(1)), int(m.group(2)), int(m.group(3)), 0, 0, 0, tzinfo=CN_TZ
            )
        except ValueError:
            return None
    return None


def has_positive_cn_signal(text: str) -> bool:
    """Return True iff text contains positive CN server evidence (ignoring negated CN phrases)."""
    without_negations = _CN_NEGATED_RE.sub("", text)
    return bool(_CN_SERVER_RE.search(without_negations))


def has_positive_both_signal(text: str) -> bool:
    """Return True iff text contains positive universal/dual-server phrasing (never 不通用)."""
    cleaned = _CN_NEGATED_RE.sub("", text)
    cleaned = _BOTH_NEGATED_RE.sub("", cleaned)
    return bool(_BOTH_SERVER_RE.search(cleaned))


_INLINE_PAREN_TAG_RE = re.compile(r"[（(\[【][^）)\]】]{1,24}[）)\]】]")


def _clause_has_per_code_server_tag(clause: str) -> bool:
    """Return True if a clause carries an inline per-code server tag (e.g. '（国服）')."""
    if _SERVER_LABEL_COLON_PREFIX_RE.match(clause):
        return False
    for m in _INLINE_PAREN_TAG_RE.finditer(clause):
        tag = m.group(0)
        if (
            _CN_NEGATED_RE.search(tag)
            or has_positive_cn_signal(tag)
            or _GLOBAL_SERVER_RE.search(tag)
            or has_positive_both_signal(tag)
        ):
            return True
    return False


def _split_server_clauses(line: str) -> list[str]:
    """Split a line into per-code / server-scoped clauses without breaking parenthetical tags."""
    open_brackets = {"(", "（", "[", "【"}
    close_brackets = {")", "）", "]", "】"}
    hard_seps = {";", "；", "|", "。"}
    soft_seps = {",", "，", "、"}

    def _next_top_level_segment(text: str, start_idx: int) -> str:
        depth = 0
        for idx in range(start_idx, len(text)):
            ch = text[idx]
            if ch in open_brackets:
                depth += 1
            elif ch in close_brackets and depth > 0:
                depth -= 1
            elif depth == 0 and (ch in hard_seps or ch in soft_seps):
                return text[start_idx:idx]
        return text[start_idx:]

    clauses: list[str] = []
    buf: list[str] = []
    depth = 0
    n = len(line)
    i = 0

    def _flush() -> None:
        cleaned = "".join(buf).strip(" \t,，、;；|。/")
        if cleaned:
            clauses.append(cleaned)
        buf.clear()

    while i < n:
        ch = line[i]
        if ch in open_brackets:
            depth += 1
            buf.append(ch)
            i += 1
            continue
        if ch in close_brackets:
            if depth > 0:
                depth -= 1
            buf.append(ch)
            i += 1
            continue

        if depth == 0:
            if ch in hard_seps:
                _flush()
                i += 1
                continue

            if ch in soft_seps:
                current = "".join(buf).strip()
                next_seg = _next_top_level_segment(line, i + 1).strip()
                if (
                    current
                    and next_seg
                    and not _BARE_SERVER_LABEL_RE.match(current)
                    and (
                        _CODE_ANCHOR_ANY_RE.search(next_seg)
                        or _SERVER_MARKER_HINT_RE.search(next_seg)
                        or _clause_has_per_code_server_tag(current)
                    )
                ):
                    _flush()
                    i += 1
                    continue

            if ch == "/":
                rest = line[i + 1 :].lstrip()
                if _SERVER_LABEL_COLON_PREFIX_RE.match(rest) or _CODE_ANCHOR_PREFIX_RE.match(rest):
                    _flush()
                    i += 1
                    continue

            if ch.isspace():
                j = i
                while j < n and line[j].isspace():
                    j += 1
                current = "".join(buf).strip()
                rest = line[j:]
                if current and (
                    _SERVER_LABEL_COLON_PREFIX_RE.match(rest) or _CODE_ANCHOR_PREFIX_RE.match(rest)
                ):
                    _flush()
                    i = j
                    continue

        buf.append(ch)
        i += 1

    _flush()
    return clauses or [line]


def extract_ali213_cn_scoped_text(
    title: str,
    text: str,
    *,
    require_explicit_cn: bool = True,
) -> str:
    """Strictly isolate CN/universal clauses from an Ali213 article, excluding Global/non-CN."""
    norm_title = unicodedata.normalize("NFKC", title)
    norm_text = unicodedata.normalize("NFKC", text)
    combined = f"{norm_title}\n{norm_text}"

    has_any_positive_cn = has_positive_cn_signal(combined) or has_positive_both_signal(combined)
    has_non_cn_anywhere = bool(
        _GLOBAL_SERVER_RE.search(combined) or _CN_NEGATED_RE.search(combined)
    )

    if require_explicit_cn and not has_any_positive_cn:
        return ""
    if not require_explicit_cn and has_non_cn_anywhere and not has_any_positive_cn:
        return ""

    lines = [ln.strip() for ln in norm_text.splitlines() if ln.strip()]
    split_lines = [(ln, _split_server_clauses(ln)) for ln in lines]
    has_inline_tags = any(
        any(_clause_has_per_code_server_tag(c) for c in cs)
        for _, cs in split_lines
    )

    if not has_non_cn_anywhere and not has_inline_tags:
        cn_lines: list[str] = []
        for ln in lines:
            if _ALI213_STOP_SECTION_RE.match(ln):
                break
            cn_lines.append(ln)
        return "\n".join(cn_lines)

    title_is_pure_cn = (
        has_positive_cn_signal(norm_title)
        and not _GLOBAL_SERVER_RE.search(norm_title)
        and not _CN_NEGATED_RE.search(norm_title)
    )
    scope: Literal["none", "cn", "global", "both"] = (
        "cn" if title_is_pure_cn and not has_inline_tags else "none"
    )
    if _GLOBAL_SERVER_RE.search(norm_title) and not has_positive_cn_signal(norm_title):
        scope = "global"
    kept: list[str] = []

    for ln, clauses in split_lines:
        if _ALI213_STOP_SECTION_RE.match(ln):
            break

        is_inline_tagged_line = any(_clause_has_per_code_server_tag(c) for c in clauses)

        if is_inline_tagged_line:
            last_clause_scope: Literal["none", "cn", "global", "both"] = "none"
            for clause in clauses:
                negates_cn = bool(_CN_NEGATED_RE.search(clause))
                has_cn = has_positive_cn_signal(clause)
                has_global = bool(_GLOBAL_SERVER_RE.search(clause))
                is_both = has_positive_both_signal(clause)

                clause_scope: Literal["none", "cn", "global", "both"] = "none"
                if negates_cn:
                    clause_scope = "global"
                elif has_cn and not has_global:
                    clause_scope = "cn"
                elif has_global and not has_cn:
                    clause_scope = "global"
                elif has_cn and has_global:
                    clause_scope = "both" if is_both else "none"
                elif is_both and (scope != "global" or "双服" in clause):
                    clause_scope = "both"

                last_clause_scope = clause_scope
                if not negates_cn and clause_scope in {"cn", "both"}:
                    kept.append(clause)

            if last_clause_scope == "global":
                scope = "global"
            elif scope != "global":
                scope = "none"
            continue

        for clause in clauses:
            negates_cn = bool(_CN_NEGATED_RE.search(clause))
            has_cn = has_positive_cn_signal(clause)
            has_global = bool(_GLOBAL_SERVER_RE.search(clause))
            is_both = has_positive_both_signal(clause)

            # 1. Update scope FIRST from clause-level signals (negation always takes precedence).
            if negates_cn:
                scope = "global"
            elif has_cn and not has_global:
                scope = "cn"
            elif has_global and not has_cn:
                scope = "global"
            elif has_cn and has_global:
                scope = "both" if is_both else "none"
            elif is_both and (scope != "global" or "双服" in clause):
                scope = "both"

            # 2. Keep clause only if in CN/both scope and NOT negated.
            if not negates_cn and scope in {"cn", "both"}:
                kept.append(clause)

            # 3. Per-code trailing parenthetical tag (e.g. "兑换码1：AAA（国服/国际服通用）")
            # should not leak CN/both scope onto an untagged sibling clause on the same line.
            if (
                len(clauses) > 1
                and scope in {"cn", "both"}
                and _CODE_ANCHOR_PREFIX_RE.match(clause)
                and not _SERVER_LABEL_COLON_PREFIX_RE.match(clause)
                and clause.rstrip().endswith((")", "）", "]", "】"))
            ):
                scope = "none"

    return "\n".join(kept)


def extract_ali213_codes(cn_scoped_text: str) -> list[tuple[str, str | None]]:
    """Extract redeem codes from CN-scoped Ali213 text, including short '国服：CODE' forms."""
    filtered_lines = [
        ln for ln in cn_scoped_text.splitlines() if not is_single_use_code_line(ln)
    ]
    filtered = "\n".join(filtered_lines)
    results: list[tuple[str, str | None]] = []
    seen: set[str] = set()

    def _add(items: list[tuple[str, str | None]]) -> None:
        for code, reward in items:
            up = code.strip().upper()
            if up and up not in seen:
                seen.add(up)
                results.append((up, reward))

    _add(extract_codes(filtered))
    for ln in filtered_lines:
        norm = unicodedata.normalize("NFKC", ln).strip()
        if m := _CN_SHORT_LABEL_ANCHOR_RE.match(norm):
            _add(extract_codes(f"兑换码：{m.group(1)}"))
    if not results and filtered.strip():
        _add(extract_codes(f"国服兑换码：\n{filtered}"))
    return results


def parse_ali213_search_html(
    page_html: str,
    now: datetime,
    *,
    game_keyword: str,
    max_age_days: int = 45,
) -> list[tuple[str, str, datetime | None]]:
    """Parse recent redeem-code guide links for `game_keyword` from Ali213 search HTML."""
    ul_match = _ALI213_GLLIST_RE.search(page_html)
    scope = ul_match.group(1) if ul_match else page_html

    results: list[tuple[str, str, datetime | None]] = []
    seen_urls: set[str] = set()
    for li_html in _ALI213_LI_RE.findall(scope):
        m_link = _ALI213_TITLE_LINK_RE.search(li_html)
        if not m_link:
            continue
        raw_href = html.unescape(m_link.group(1) or m_link.group(3) or "").strip()
        raw_title_html = m_link.group(2) or m_link.group(4) or ""
        title_no_front = _ALI213_FRONT_TAG_RE.sub("", raw_title_html)
        title = _clean_html_line(title_no_front)
        if not title or not raw_href:
            continue

        if raw_href.startswith("http://"):
            url = "https://" + raw_href[len("http://") :]
        else:
            url = urljoin("https://so.ali213.net/", raw_href)

        if not _is_valid_ali213_article_url(url) or url in seen_urls:
            continue

        norm_title = unicodedata.normalize("NFKC", title)
        if game_keyword not in norm_title or not any(
            kw in norm_title for kw in ("兑换码", "礼包码", "前瞻", "CDK", "福利码")
        ):
            continue
        if _GLOBAL_SERVER_RE.search(norm_title) and not has_positive_cn_signal(norm_title):
            continue
        if _CN_NEGATED_RE.search(norm_title) and not has_positive_cn_signal(norm_title):
            continue

        pub_dt: datetime | None = None
        if m_date := _ALI213_LINK_TIME_RE.search(li_html):
            pub_dt = _parse_ymd_cn(m_date.group(1))
        if pub_dt is not None:
            age = now - pub_dt
            if age > timedelta(days=max_age_days) or age < -timedelta(days=2):
                continue

        seen_urls.add(url)
        results.append((title, url, pub_dt))

    results.sort(
        key=lambda item: item[2].timestamp() if item[2] is not None else 0.0,
        reverse=True,
    )
    return results


def extract_ali213_article_text(page_html: str) -> tuple[str, datetime | None]:
    """Extract main content text and optional publish date from an Ali213 guide detail page."""
    pub_dt: datetime | None = None
    if m_pub := _ALI213_PUBDATE_RE.search(page_html):
        pub_dt = _parse_ymd_cn(m_pub.group(1))

    meta_desc = ""
    if m_desc := _ALI213_META_DESC_RE.search(page_html):
        meta_desc = html.unescape(m_desc.group(1) or m_desc.group(2) or "").strip()

    body_html = page_html
    if m_box := _ALI213_CONTENTBOX_RE.search(page_html):
        body_html = m_box.group(1)
        if m_cut := _ALI213_CONTENT_CUT_RE.search(body_html):
            body_html = body_html[: m_cut.start()]

    body_text = strip_style_script_html(body_html)
    if meta_desc and meta_desc[:24] not in body_text:
        body_text = f"{meta_desc}\n{body_text}".strip()
    return body_text, pub_dt


def extract_ali213_summary_reward(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text)
    if m := _ALI213_SUMMARY_REWARD_RE.search(normalized):
        return m.group(1).strip(" ，。,.:：")
    return ""


async def fetch_ali213_cn_articles(
    client: httpx.AsyncClient,
    *,
    search_url: str,
    game_keyword: str,
    now: datetime,
    max_age_days: int = 45,
    max_articles: int = 3,
) -> list[tuple[str, str, str, datetime | None]]:
    """Fetch recent Ali213 guide details with global rate limiting & 429 graceful downgrade."""
    search_html = await ali213_request_text(client, search_url)
    if not search_html:
        raise ValueError("Ali213 搜索未返回正文或触发限速")
    listings = parse_ali213_search_html(
        search_html,
        now,
        game_keyword=game_keyword,
        max_age_days=max_age_days,
    )
    if not listings:
        return []

    articles: list[tuple[str, str, str, datetime | None]] = []
    loaded = 0
    last_error: Exception | None = None
    for title, url, pub_dt in listings[:max_articles]:
        try:
            detail_html = await ali213_request_text(client, url)
        except Exception as exc:
            last_error = exc
            logger.debug("Ali213 detail %s failed: %s", url, format_http_error(exc))
            if is_http_status(exc, 403):
                break
            continue
        if not detail_html:
            continue
        text, parsed_pub = extract_ali213_article_text(detail_html)
        if not text:
            continue
        loaded += 1
        final_pub = pub_dt or parsed_pub
        if final_pub is not None:
            age = now - final_pub
            if age > timedelta(days=max_age_days) or age < -timedelta(days=2):
                continue
        articles.append((title, url, text, final_pub))
    if not loaded:
        raise last_error or ValueError("Ali213 详情全部不可用")
    return articles
