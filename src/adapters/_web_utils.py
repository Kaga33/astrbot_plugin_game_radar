from __future__ import annotations

import asyncio
import json
import re
import unicodedata
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import httpx

from ..config import CN_TZ
from ..extractors import html_to_text
from ..logger import logger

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
_EN_RANGE_RE = re.compile(
    rf"(?P<start>{_EN_DT_TOKEN})\s*(?:-|–|—|~|～|\bto\b)\s*(?P<end>{_EN_END_TOKEN})"
    rf"(?:\s*\(?(?P<tz>(?:UTC|GMT)\s*[+-]\s*\d{{1,2}}(?::\d{{2}})?|UTC|GMT|JST|KST|PST|PDT|EST|EDT)\)?)?",
    re.IGNORECASE,
)

# Common English / CSS / UI uppercase words that must never be treated as redeem codes
_EN_WORD_BLACKLIST = {
    "ACTIVE",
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
    r"scheduled\s+maintenance|"
    r"maintenance\s+(?:time|period|schedule|duration|hours)|"
    r"update\s*(?:&|and)?\s*maintenance\s*time|"
    r"\bdate\s*[:：])",
    re.IGNORECASE,
)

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
                    url,
                    exc,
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


def _parse_tz_token(raw: str | None, default_tz: timezone) -> timezone:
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


def _parse_en_dt(raw: str, tz: timezone, ref: datetime) -> datetime | None:
    s = unicodedata.normalize("NFKC", raw).strip()
    if m := _EN_DT_MONTH_RE.search(s):
        month = _MONTH_MAP[m.group("month_name").lower()]
        day = int(m.group("day"))
        hour = _to_24h(int(m.group("hour")), m.group("ampm"))
        minute = int(m.group("minute"))
        second = int(m.group("second") or 0)
        if m.group("year"):
            try:
                return datetime(int(m.group("year")), month, day, hour, minute, second, tzinfo=tz)
            except ValueError:
                return None
        return _closest_year_tz(month, day, hour, minute, second, tz, ref)

    if m := _EN_DT_YMD_RE.search(s):
        try:
            return datetime(
                int(m.group("year")),
                int(m.group("month")),
                int(m.group("day")),
                _to_24h(int(m.group("hour")), m.group("ampm")),
                int(m.group("minute")),
                int(m.group("second") or 0),
                tzinfo=tz,
            )
        except ValueError:
            return None

    if m := _EN_DT_MD_RE.search(s):
        month = int(m.group("month"))
        day = int(m.group("day"))
        hour = _to_24h(int(m.group("hour")), m.group("ampm"))
        minute = int(m.group("minute"))
        second = int(m.group("second") or 0)
        if m.group("year"):
            try:
                return datetime(int(m.group("year")), month, day, hour, minute, second, tzinfo=tz)
            except ValueError:
                return None
        return _closest_year_tz(month, day, hour, minute, second, tz, ref)

    return None


def parse_english_maintenance_range(
    text: str,
    ref: datetime,
    *,
    default_tz: timezone = UTC,
    require_context: bool = False,
) -> tuple[datetime | None, datetime | None]:
    """Parse English maintenance datetime ranges (e.g. UTC / UTC+9 / UTC+8) into CN_TZ."""
    normalized = unicodedata.normalize("NFKC", text)
    matches = list(_EN_RANGE_RE.finditer(normalized))
    if not matches:
        return None, None

    # Prefer ranges that appear near explicit maintenance timing headers
    candidate_matches: list[re.Match[str]] = []
    for kw in _EN_MAINT_CONTEXT_RE.finditer(normalized):
        nearby = [m for m in matches if 0 <= m.start() - kw.start() <= 180]
        if nearby:
            candidate_matches.extend(nearby)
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
        tz_str = (m.group("tz") or "").upper()
        if "ASIA" in line_slice.upper() or "UTC+8" in tz_str or "UTC+9" in tz_str:
            chosen = m
            break

    tz = _parse_tz_token(chosen.group("tz"), default_tz)
    start_local = _parse_en_dt(chosen.group("start"), tz, ref)
    if start_local is None:
        return None, None

    end_raw = chosen.group("end").strip()
    end_local = _parse_en_dt(end_raw, tz, start_local)
    if end_local is None:
        if tm := _EN_TIME_ONLY_RE.fullmatch(end_raw):
            hour = _to_24h(int(tm.group("hour")), tm.group("ampm"))
            minute = int(tm.group("minute"))
            second = int(tm.group("second") or 0)
            try:
                end_local = start_local.replace(hour=hour, minute=minute, second=second)
                if end_local <= start_local:
                    end_local += timedelta(days=1)
            except ValueError:
                end_local = None

    start_cn = start_local.astimezone(CN_TZ).replace(microsecond=0)
    end_cn = end_local.astimezone(CN_TZ).replace(microsecond=0) if end_local is not None else None
    return start_cn, end_cn


def parse_pockettactics_codes(
    page_html: str,
) -> list[tuple[str, str, str, list[str], str]]:
    """Parse active code entries from PocketTactics code guide HTML.

    Returns a list of (code, reward, channel, tags, raw_line_text).
    """
    results: list[tuple[str, str, str, list[str], str]] = []
    seen: set[str] = set()
    in_expired = False
    entered_expired_section = False

    for m in _PT_BLOCK_RE.finditer(page_html):
        tag = m.group(1).lower()
        inner = m.group(2)
        if tag != "ul":
            heading = " ".join(strip_style_script_html(inner).split()).lower()
            if "expired" in heading or (
                tag.startswith("h")
                and any(
                    stop in heading
                    for stop in ("what are ", "how do i ", "how to redeem", "more ", "related")
                )
            ):
                in_expired = True
                if "expired" in heading:
                    entered_expired_section = True
            elif (
                tag.startswith("h")
                and "expired" not in heading
                and "how" not in heading
                and "what" not in heading
                and (
                    any(kw in heading for kw in ("active", "working"))
                    or (not entered_expired_section and "new " in heading)
                )
            ):
                in_expired = False
            continue

        if in_expired:
            continue

        for li_raw in _PT_LI_RE.findall(inner):
            li_text = " ".join(strip_style_script_html(li_raw).split())
            if not li_text or is_single_use_code_line(li_text):
                continue

            code = ""
            reward = ""
            if sm := _PT_STRONG_CODE_RE.search(li_raw):
                cand = sm.group(2)
                if is_valid_promo_code(cand):
                    code = cand.upper()
                    tail = " ".join(strip_style_script_html(li_raw[sm.end() :]).split())
                    reward = tail.lstrip(" -–—:|")[:120]
            elif lm := _PT_LEADING_CODE_RE.match(li_text):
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

    return results
