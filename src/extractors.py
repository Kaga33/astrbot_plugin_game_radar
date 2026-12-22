from __future__ import annotations

import html
import re
import unicodedata
from bisect import bisect_right
from datetime import UTC, datetime, timedelta, timezone

from .config import CN_TZ

_TAG_NEWLINE_RE = re.compile(r"<(?:br\s*/?|/p|/div|/li|/h[1-6]|tr)[^>]*>", re.IGNORECASE)
_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_MULTI_SPACE_RE = re.compile(r"[ \t\r\f\v]+")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")

# Full datetime patterns with optional weekday / period of day
_WEEKDAY_OPT = r"(?:\s*[（(]?\s*(?:周|星期)[一二三四五六日天]\s*[）)]?)?"
_PERIOD_OPT = r"(?:\s*(?P<period>凌晨|上午|中午|下午|晚上|晚间))?"
_TIME_PART = r"(?P<hour>\d{1,2})\s*[:：]\s*(?P<minute>\d{2})(?:\s*[:：]\s*(?P<second>\d{2}))?"

_FULL_DT_RE = re.compile(
    r"(?P<year>20\d{2})\s*(?:年|[/-])\s*(?P<month>\d{1,2})\s*(?:月|[/-])\s*(?P<day>\d{1,2})\s*日?"
    + _WEEKDAY_OPT
    + _PERIOD_OPT
    + r"\s*"
    + _TIME_PART
)
_MD_DT_RE = re.compile(
    r"(?<!\d)(?P<month>\d{1,2})\s*月\s*(?P<day>\d{1,2})\s*日"
    + _WEEKDAY_OPT
    + _PERIOD_OPT
    + r"\s*"
    + _TIME_PART
)
_FULL_DATE_ONLY_RE = re.compile(
    r"(?P<year>20\d{2})\s*(?:年|[/-])\s*(?P<month>\d{1,2})\s*(?:月|[/-])\s*(?P<day>\d{1,2})\s*日?"
)
_MD_DATE_ONLY_RE = re.compile(r"(?<!\d)(?P<month>\d{1,2})\s*月\s*(?P<day>\d{1,2})\s*日")
_TIME_ONLY_RE = re.compile(_PERIOD_OPT + r"\s*" + _TIME_PART)

# Any single datetime token for range detection
_DT_EXPR = (
    r"(?:20\d{2}\s*(?:年|[/-])\s*\d{1,2}\s*(?:月|[/-])\s*\d{1,2}\s*日?"
    r"|\d{1,2}\s*月\s*\d{1,2}\s*日)"
    + _WEEKDAY_OPT
    + r"(?:\s*(?:凌晨|上午|中午|下午|晚上|晚间))?"
    + r"\s*\d{1,2}\s*[:：]\s*\d{2}(?:\s*[:：]\s*\d{2})?"
)
_END_EXPR = (
    r"(?:"
    + _DT_EXPR
    + r"|(?:凌晨|上午|中午|下午|晚上|晚间)?\s*\d{1,2}\s*[:：]\s*\d{2}(?:\s*[:：]\s*\d{2})?"
    + r")"
)
_RANGE_RE = re.compile(
    rf"(?P<start>{_DT_EXPR})\s*(?:~|～|-|—|–|至|到)\s*(?P<end>{_END_EXPR})"
)
_MAINT_CONTEXT_RE = re.compile(
    r"(?:更新维护时间|维护时间|更新时间|停服时间|维护时段|停服维护|更新开始时间|维护开始时间|"
    r"更新維護時間|維護時間|更新時間|停服時間|維護時段|停服維護|更新開始時間|維護開始時間)"
)

_DURATION_RE = re.compile(
    r"(?:预计|預計)(?:维护|維護|停服|更新)?(?:时间|時間|时长|時長)?(?:约|約|为|為|需要)?\s*(\d+(?:\.\d+)?)\s*(?:个|個)?(?:小时|小時)"
)
_VERSION_RE = re.compile(r"(?:(?<!\d)(\d+\.\d+)\s*版本|版本\s*(\d+\.\d+)(?!\d))")
_COMPENSATION_RE = re.compile(
    r"(?:停服|更新)?(?:维护|維護)?(?:补偿|補償)(?:内容|內容|说明|說明)?\s*[：:]\s*([^\n]+(?:\n(?![\n【■◆●✦])[^\n]+){0,3})"
)
_COMPENSATION_STOP_RE = re.compile(
    r"(?:补偿对象|补偿范围|问题修复补偿|领取时间|领取方式|领取条件|发放时间|发放范围|"
    r"補償對象|領取時間|領取方式|領取條件|發放時間|發放範圍|※)"
)

# Redeem code extraction
_CODE_KEYWORD_RE = re.compile(
    r"(?:兑换码|礼包码|激活码|福利码|兑奖码|前瞻码|直播码|口令码|"
    r"(?<![A-Za-z0-9])CDK(?![A-Za-z0-9])|redeem\s*codes?|gift\s*codes?)",
    re.IGNORECASE,
)
_STRONG_CODE_ANCHOR_RE = re.compile(
    r"(?:"
    r"(?:兑换码|礼包码|激活码|福利码|兑奖码|前瞻码|直播码|口令码)\s*\d*"
    r"|(?<![A-Za-z0-9])CDK\s*\d*"
    r"|(?<![A-Za-z0-9])(?:redeem|gift|promo|bonus|live(?:stream)?)\s*codes?\s*\d*"
    r"|(?P<bare_code>(?:^\s*(?:(?:\d+\s*[.、)）]\s*|[-*•·]\s*))?"
    r"|(?<=[\u4e00-\u9fff|;,，、])\s*)code\s*\d*)"
    r")\s*:",
    re.IGNORECASE,
)
_CODE_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])[A-Z0-9]{6,20}(?![A-Za-z0-9])")
_ANCHORED_FIRST_TOKEN_RE = re.compile(
    r"\s*[\[\]【】「」『』\"'`]?\s*([A-Za-z0-9]{6,20})(?![A-Za-z0-9])"
)
_ANCHORED_NEXT_TOKEN_RE = re.compile(
    r"\s*[\[\]【】「」『』\"'`]?\s*[,，、/|]\s*[\[\]【】「」『』\"'`]?\s*"
    r"([A-Za-z0-9]{6,20})(?![A-Za-z0-9])"
)
_TITLECASE_ALPHA_RE = re.compile(r"^[A-Z][a-z]+$")
_CONSECUTIVE_UPPER_RE = re.compile(r"[A-Z]{2,}")
_URL_SPAN_RE = re.compile(
    r"(?:https?://|ftp://|www\.)\S+"
    r"|(?<![a-z0-9.-])(?:[a-z0-9-]+\.)+"
    r"(?:com|cn|net|org|gg|io|jp|kr|tw|hk|gov|edu|app|dev|xyz|tv|me|co|uk)\b"
    r"(?:/\S*)?"
    r"|(?<![A-Za-z0-9])/(?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]*"
    r"|(?<![A-Za-z0-9._/-])[A-Za-z0-9._/-]+\."
    r"(?:html?|php|aspx?|jsp|json|xml|css|js|png|jpe?g|webp|gif|svg|ico|pdf|zip)\b",
    re.IGNORECASE,
)
_CODE_REWARD_AFTER_RE = re.compile(r"^\s*[：:—\-|]?\s*(.+)$")
_CODE_BLACKLIST = {
    "HTTP",
    "HTTPS",
    "WWW",
    "COM",
    "HTML",
    "JSON",
    "CODE",
    "CODES",
    "UID",
    "IOS",
    "ANDROID",
    "PC",
    "PS5",
    "MAC",
    "APP",
    "VERSION",
    "UPDATE",
    "SERVER",
    "GLOBAL",
    "BILIBILI",
    "MIHOYO",
    "HOYOVERSE",
    "HOYOLAB",
    "MIYOUSHE",
    "KUROGAME",
    "KUROBBS",
    "OFFICIAL",
    "SPECIAL",
    "PROGRAM",
    "REDEEM",
    "WEGAME",
    "TAPTAP",
    "PLAYSTATION",
    "XBOX",
    "STEAM",
    "EPICGAMES",
    "NINTENDO",
    "SWITCH",
    "YOUTUBE",
    "TWITTER",
    "DISCORD",
    "FACEBOOK",
    "INSTAGRAM",
    "TIKTOK",
    "WEIBO",
    "WECHAT",
    "DOUYIN",
    "REDDIT",
    "WINDOWS",
    "IPHONE",
    "IPAD",
    "MOBILE",
    "CHROME",
    "SAFARI",
    "GOOGLE",
    "APPLE",
    "EMAIL",
    "SUPPORT",
    "NOTICE",
    "SYSTEM",
    "EVENTS",
    "REWARD",
    "REWARDS",
    "DETAIL",
    "DETAILS",
    "PREVIEW",
    "LIVESTREAM",
    "STREAM",
    "GITHUB",
    "JAVASCRIPT",
    "TYPESCRIPT",
    "APPSTORE",
    "GOOGLEPLAY",
    "GAMECENTER",
    "LOCALHOST",
    "CLASSNAME",
    "INNERHTML",
    "OUTERHTML",
    "CONTENTTYPE",
    "BADGATEWAY",
    "NOTFOUND",
    "FORBIDDEN",
    "BADREQUEST",
    "TIMEOUTERROR",
    "UNAUTHORIZED",
    "INTERNALERROR",
    "ACCESSDENIED",
    "INVALIDTOKEN",
    "SERVICEUNAVAILABLE",
    "GATEWAYTIMEOUT",
    "METHODNOTALLOWED",
    "NOTIMPLEMENTED",
    "TOOMANYREQUESTS",
}

# Expiry extraction patterns
_EXPIRE_CODE_CONTEXT_RE = re.compile(
    r"(?:兑换码|礼包码|激活码|福利码|兑奖码|前瞻|特别节目|直播)"
)
_EXPIRE_NON_CODE_RE = re.compile(
    r"(?:报名|征集|投稿|问卷|抽奖|投票|招募|测试资格|预约)"
)

# Expiry extraction patterns
_OPT_TZ_PAREN = r"(?:\s*[（(]\s*(?P<tz>[^）)\n]{1,20})\s*[）)])?"
_TZ_OFFSET_RE = re.compile(
    r"(?:UTC|GMT)\s*(?P<sign>[+-])\s*(?P<hours>\d{1,2})(?::(?P<minutes>\d{2}))?",
    re.IGNORECASE,
)
_DATE_OR_DT_EXPR = (
    r"(?:20\d{2}\s*(?:年|[/-])\s*\d{1,2}\s*(?:月|[/-])\s*\d{1,2}\s*日?|\d{1,2}\s*月\s*\d{1,2}\s*日)"
    + _WEEKDAY_OPT
    + r"(?:\s*(?:凌晨|上午|中午|下午|晚上|晚间)?\s*\d{1,2}\s*[:：]\s*\d{2}(?:\s*[:：]\s*\d{2})?)?"
)
_EXPIRE_RANGE_RE = re.compile(
    rf"(?:有效期|兑换期限|兑换期间)\s*[:：]?\s*(?:从|自)?\s*(?P<start>{_DATE_OR_DT_EXPR})"
    rf"(?:\s*\((?P<start_tz>[^)\n]{{1,20}})\))?\s*(?:至|到|~|～|-|—|–)\s*"
    rf"(?P<end>{_DATE_OR_DT_EXPR}|{_TIME_ONLY_RE.pattern}){_OPT_TZ_PAREN}"
)
_EXPIRE_PATTERNS = [
    re.compile(
        rf"有效期(?:至|到|截止|截至)?\s*[：:]?\s*(?:即日起)?\s*(?:至|到|~|～|-|—)?\s*({_DATE_OR_DT_EXPR}){_OPT_TZ_PAREN}"
    ),
    re.compile(
        rf"(?:截止|截至|过期|失效)(?:时间|日期)?\s*[：:]?\s*({_DATE_OR_DT_EXPR}){_OPT_TZ_PAREN}"
    ),
    re.compile(
        rf"({_DATE_OR_DT_EXPR}){_OPT_TZ_PAREN}\s*"
        r"(?:(?:前|之前)\s*(?:兑换|领取|使用|失效|过期|截止|有效)|(?:失效|过期|截止))"
    ),
    re.compile(
        rf"兑换(?:有效)?期[限间]?\s*[：:]?[^\n]{{0,25}}?(?:至|到|~|～|-|—)\s*({_DATE_OR_DT_EXPR}){_OPT_TZ_PAREN}"
    ),
]


def html_to_text(raw: str) -> str:
    """Convert HTML announcement content into clean normalized plain text."""
    if not raw:
        return ""
    text = _TAG_NEWLINE_RE.sub("\n", raw)
    text = _TAG_STRIP_RE.sub("", text)
    text = html.unescape(text)
    text = unicodedata.normalize("NFKC", text)
    lines = [_MULTI_SPACE_RE.sub(" ", line).strip() for line in text.splitlines()]
    cleaned = "\n".join(lines)
    return _MULTI_NEWLINE_RE.sub("\n\n", cleaned).strip()


def _apply_period(hour: int, period: str | None) -> int:
    if hour == 24:
        return 24
    if period in {"下午", "晚上", "晚间"} and hour < 12:
        return hour + 12
    if period in {"晚上", "晚间"} and hour == 12:
        return 24
    if period == "中午" and 1 <= hour <= 2:
        return hour + 12
    if period == "凌晨" and hour == 12:
        return 0
    return hour


def _build_cn_datetime(
    year: int, month: int, day: int, hour: int, minute: int, second: int
) -> datetime | None:
    if hour == 24 and minute == 0 and second == 0:
        try:
            return datetime(year, month, day, 0, 0, 0, tzinfo=CN_TZ) + timedelta(days=1)
        except ValueError:
            return None
    try:
        return datetime(year, month, day, hour, minute, second, tzinfo=CN_TZ)
    except ValueError:
        return None


def _pick_closest_year(
    month: int, day: int, hour: int, minute: int, second: int, ref: datetime
) -> datetime | None:
    candidates: list[datetime] = []
    for yr in (ref.year - 1, ref.year, ref.year + 1):
        dt = _build_cn_datetime(yr, month, day, hour, minute, second)
        if dt is not None:
            candidates.append(dt)
    if not candidates:
        return None
    return min(candidates, key=lambda dt: abs((dt - ref).total_seconds()))


def parse_cn_datetime(
    s: str, ref: datetime, *, default_end_of_day: bool = False
) -> datetime | None:
    """Parse Chinese datetime or date string into +08:00 datetime."""
    if not s:
        return None
    text = unicodedata.normalize("NFKC", s).strip()

    if m := _FULL_DT_RE.search(text):
        hour = _apply_period(int(m.group("hour")), m.group("period"))
        minute = int(m.group("minute"))
        second = int(m.group("second") or 0)
        return _build_cn_datetime(
            int(m.group("year")),
            int(m.group("month")),
            int(m.group("day")),
            hour,
            minute,
            second,
        )

    if m := _MD_DT_RE.search(text):
        hour = _apply_period(int(m.group("hour")), m.group("period"))
        minute = int(m.group("minute"))
        second = int(m.group("second") or 0)
        return _pick_closest_year(
            int(m.group("month")), int(m.group("day")), hour, minute, second, ref
        )

    if default_end_of_day:
        if m := _FULL_DATE_ONLY_RE.search(text):
            try:
                return datetime(
                    int(m.group("year")),
                    int(m.group("month")),
                    int(m.group("day")),
                    23,
                    59,
                    59,
                    tzinfo=CN_TZ,
                )
            except ValueError:
                return None
        if m := _MD_DATE_ONLY_RE.search(text):
            return _pick_closest_year(int(m.group("month")), int(m.group("day")), 23, 59, 59, ref)

    return None


def _time_only_end(raw: str, start: datetime) -> datetime | None:
    if not (match := _TIME_ONLY_RE.fullmatch(raw.strip())):
        return None
    hour = _apply_period(int(match["hour"]), match["period"])
    minute = int(match["minute"])
    second = int(match["second"] or 0)
    if hour == 24 and minute == second == 0:
        return start.replace(hour=0, minute=0, second=0) + timedelta(days=1)
    try:
        end = start.replace(hour=hour, minute=minute, second=second)
    except ValueError:
        return None
    return end + timedelta(days=1) if end < start else end


def extract_time_range(text: str, ref: datetime) -> tuple[datetime | None, datetime | None]:
    """Extract maintenance start and optional end datetime from announcement text."""
    normalized = unicodedata.normalize("NFKC", text)
    matches = list(_RANGE_RE.finditer(normalized))
    if not matches:
        # Fallback: single datetime near maintenance keyword
        for kw in _MAINT_CONTEXT_RE.finditer(normalized):
            window = normalized[kw.start() : kw.start() + 120]
            dt = parse_cn_datetime(window, ref)
            if dt is not None:
                return dt, None
        return None, None

    # Prefer range near a maintenance keyword if multiple ranges exist
    chosen = matches[0]
    for kw in _MAINT_CONTEXT_RE.finditer(normalized):
        nearby = [m for m in matches if 0 <= m.start() - kw.start() <= 160]
        if nearby:
            chosen = nearby[0]
            break

    start = parse_cn_datetime(chosen.group("start"), ref)
    if start is None:
        return None, None

    end_raw = chosen.group("end")
    end = parse_cn_datetime(end_raw, start) or _time_only_end(end_raw, start)
    if end is None or end <= start:
        return None, None
    return start, end


def extract_duration_hours(text: str) -> float | None:
    normalized = unicodedata.normalize("NFKC", text)
    if m := _DURATION_RE.search(normalized):
        try:
            val = float(m.group(1))
            if 0.5 <= val <= 48:
                return val
        except ValueError:
            return None
    return None


def extract_version(text: str) -> str | None:
    normalized = unicodedata.normalize("NFKC", text)
    if m := _VERSION_RE.search(normalized):
        return m.group(1) or m.group(2)
    return None


def _truncate_compensation(raw: str) -> str:
    parts: list[str] = []
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stop_m := _COMPENSATION_STOP_RE.search(stripped):
            prefix = stripped[: stop_m.start()].strip(" \t：:，,;；")
            if prefix:
                parts.append(prefix)
            if parts:
                break
            continue
        parts.append(stripped)
    joined = " ".join(parts).strip(" \t：:，,;；")
    if not joined:
        joined = " ".join(line.strip() for line in raw.splitlines() if line.strip())
    if stop_m := _COMPENSATION_STOP_RE.search(joined):
        prefix = joined[: stop_m.start()].strip(" \t：:，,;；")
        if prefix:
            joined = prefix
    return joined.rstrip(" ·•")[:300]


def extract_compensation(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text)
    if reward := re.search(
        r"(?:维护补偿|維護補償)[】\s:]*\s*(?:以邮件的形式)?发放【([^】\n]+)】作为补偿", normalized
    ):
        return reward[1]
    if m := _COMPENSATION_RE.search(normalized):
        return _truncate_compensation(m.group(1))
    lines = normalized.splitlines()
    for index, line in enumerate(lines):
        stripped = line.strip()
        if re.fullmatch(
            r"[【■◆●✦]?(?:停服|更新)?(?:维护|維護)?(?:补偿|補償)(?:说明|内容)?】?:?", stripped
        ):
            following = next((s.strip() for s in lines[index + 1:] if s.strip()), "")
            if following and not re.match(r"[【■◆●✦]", following) and not (
                _COMPENSATION_STOP_RE.match(following)
            ):
                return _truncate_compensation(following)
            continue
        if ("补偿" in stripped or "補償" in stripped) and len(stripped) > 4:
            if _COMPENSATION_STOP_RE.match(stripped):
                continue
            return _truncate_compensation(stripped)
    return ""


def _is_valid_code_token(
    token: str,
    line: str,
    start: int,
    end: int,
    *,
    urls: list[tuple[int, int]],
    allow_mixed_case: bool = False,
    strict_bare_code_anchor: bool = False,
    allow_leading_slash: bool = False,
    allow_trailing_slash: bool = False,
) -> bool:
    upper = token.upper()
    if upper in _CODE_BLACKLIST:
        return False
    # Must contain at least one ASCII letter (exclude pure digits)
    if not any("A" <= ch <= "Z" for ch in upper):
        return False
    if allow_mixed_case:
        # Exclude plain all-lowercase words (e.g. "available", "lowercasecode") and
        # standard TitleCase English words (e.g. "Welcome", "Please", "Example")
        if token.isalpha() and (token.islower() or _TITLECASE_ALPHA_RE.fullmatch(token)):
            return False
        # Under bare "Code:" anchors, reject generic PascalCase words (e.g. "BadGateway",
        # "NotFound", "CustomError") unless the code contains digits or consecutive uppercase
        # letters like "RVRomance" or "NTEGift".
        if strict_bare_code_anchor and token != upper:
            if not (any(ch.isdigit() for ch in token) or _CONSECUTIVE_UPPER_RE.search(token)):
                return False
    elif token != upper:
        return False
    index = bisect_right(urls, (start, len(line)))
    if index and urls[index - 1][1] >= end:
        return False
    # Exclude tokens that are part of URLs, file names, version strings, or HTML attributes/tags
    prefix = line[max(0, start - 10) : start].lower()
    suffix = line[end : end + 4].lower()
    prefix_r = prefix.rstrip()
    if "://" in prefix or prefix.endswith(("<", "</")) or suffix.startswith("."):
        return False
    if not allow_leading_slash and prefix.endswith("/"):
        return False
    if not allow_trailing_slash and suffix.startswith("/"):
        return False
    if prefix_r.endswith(("=", '="', "='")) or suffix.lstrip().startswith("="):
        return False
    return True


def _extract_anchored_tokens(
    line: str, urls: list[tuple[int, int]]
) -> list[tuple[int, int, str]]:
    """Extract mixed-case code tokens immediately following explicit code anchors."""
    matches: list[tuple[int, int, str]] = []
    for anchor in _STRONG_CODE_ANCHOR_RE.finditer(line):
        is_bare_code = bool(anchor.group("bare_code"))
        cursor = anchor.end()
        first = _ANCHORED_FIRST_TOKEN_RE.match(line, cursor)
        if not first:
            continue
        tok = first.group(1)
        tok_start, tok_end = first.span(1)
        if not _is_valid_code_token(
            tok,
            line,
            tok_start,
            tok_end,
            urls=urls,
            allow_mixed_case=True,
            strict_bare_code_anchor=is_bare_code,
            allow_leading_slash=False,
            allow_trailing_slash=True,
        ):
            continue
        matches.append((tok_start, tok_end, tok))
        cursor = tok_end
        while True:
            nxt = _ANCHORED_NEXT_TOKEN_RE.match(line, cursor)
            if not nxt:
                break
            ntok = nxt.group(1)
            nstart, nend = nxt.span(1)
            if not _is_valid_code_token(
                ntok,
                line,
                nstart,
                nend,
                urls=urls,
                allow_mixed_case=True,
                strict_bare_code_anchor=is_bare_code,
                allow_leading_slash=True,
                allow_trailing_slash=True,
            ):
                break
            matches.append((nstart, nend, ntok))
            cursor = nend
    return matches


def extract_codes(text: str) -> list[tuple[str, str | None]]:
    """Extract candidate redeem codes and optional reward descriptions from text."""
    normalized = unicodedata.normalize("NFKC", text)
    lines = normalized.splitlines()
    results: list[tuple[str, str | None]] = []
    seen: set[str] = set()
    active_window = 0

    for line in lines:
        stripped = line.strip()
        if not stripped:
            active_window = 0
            continue
        has_strong_anchor = bool(_STRONG_CODE_ANCHOR_RE.search(stripped))
        if _CODE_KEYWORD_RE.search(stripped) or has_strong_anchor:
            active_window = 3
        elif stripped.startswith("【"):
            active_window = 0
            continue
        if active_window <= 0:
            continue
        active_window -= 1

        urls = [m.span() for m in _URL_SPAN_RE.finditer(line)]
        token_spans: list[tuple[int, int, str]] = (
            _extract_anchored_tokens(line, urls) if has_strong_anchor else []
        )
        anchored = {(start, end) for start, end, _ in token_spans}
        for m in _CODE_TOKEN_RE.finditer(line):
            m_start, m_end = m.start(), m.end()
            if (m_start, m_end) in anchored:
                continue
            token = m.group(0)
            if _is_valid_code_token(token, line, m_start, m_end, urls=urls):
                token_spans.append((m_start, m_end, token))
        token_spans.sort(key=lambda item: item[0])

        found_valid = False
        for idx, (_start, end, raw_token) in enumerate(token_spans):
            token = raw_token.upper()
            found_valid = True
            if token in seen:
                continue
            seen.add(token)

            reward: str | None = None
            # Only grab trailing text as reward if there are no more code tokens on the same line
            if idx == len(token_spans) - 1:
                tail = line[end:].strip()
                if rm := _CODE_REWARD_AFTER_RE.match(tail):
                    candidate = rm.group(1).strip(" ：:—-|()（）")
                    if candidate and not _CODE_TOKEN_RE.search(candidate):
                        reward = candidate[:120]
            results.append((token, reward))

        if found_valid:
            active_window = max(active_window, 2)

    return results


def _parse_paren_tz(tz_raw: str | None) -> timezone | None:
    if not tz_raw:
        return None
    cleaned = tz_raw.strip().upper()
    if m := _TZ_OFFSET_RE.search(cleaned):
        sign = 1 if m.group("sign") == "+" else -1
        hours = int(m.group("hours"))
        minutes = int(m.group("minutes") or 0)
        if hours >= 24 or minutes >= 60:
            return None
        return timezone(sign * timedelta(hours=hours, minutes=minutes))
    if cleaned in {"UTC", "GMT"}:
        return UTC
    if cleaned in {"JST", "KST"}:
        return timezone(timedelta(hours=9))
    if "北京" in cleaned or "东八" in cleaned or "CST" in cleaned:
        return CN_TZ
    return None


def extract_expire_at(text: str, ref: datetime) -> datetime | None:
    """Extract code expiration datetime from announcement text, or None if not stated."""
    normalized = unicodedata.normalize("NFKC", text)
    if span := _EXPIRE_RANGE_RE.search(normalized):
        start = parse_cn_datetime(span["start"], ref, default_end_of_day=True)
        if start is None:
            return None
        if not _TIME_ONLY_RE.search(span["start"]):
            start = start.replace(hour=0, minute=0, second=0)
        end = parse_cn_datetime(span["end"], start, default_end_of_day=True)
        end = end or _time_only_end(span["end"], start)
        if end is None:
            return None
        for zone in (span["start_tz"], span["tz"]):
            if _TZ_OFFSET_RE.search(zone or "") and _parse_paren_tz(zone) is None:
                return None
        start_tz = _parse_paren_tz(span["start_tz"] or span["tz"]) or CN_TZ
        end_tz = _parse_paren_tz(span["tz"]) or start_tz
        deadline = end.replace(tzinfo=end_tz).astimezone(CN_TZ)
        return deadline if deadline > start.replace(tzinfo=start_tz) else None
    for pattern in _EXPIRE_PATTERNS:
        if m := pattern.search(normalized):
            dt = parse_cn_datetime(m.group(1), ref, default_end_of_day=True)
            if dt is not None:
                explicit_tz = _parse_paren_tz(m.group("tz"))
                if explicit_tz is None and _TZ_OFFSET_RE.search(m.group("tz") or ""):
                    return None
                if explicit_tz is not None and explicit_tz != CN_TZ:
                    dt = dt.replace(tzinfo=explicit_tz).astimezone(CN_TZ)
                return dt
    return None


def _is_non_code_expiry_line(line: str) -> bool:
    return bool(_EXPIRE_NON_CODE_RE.search(line) and not _EXPIRE_CODE_CONTEXT_RE.search(line))


def extract_code_expire_at(
    text: str,
    ref: datetime,
    *,
    code: str | None = None,
    require_code_context: bool = False,
) -> datetime | None:
    """Extract redeem code expiration datetime with code-proximity & context filtering."""
    normalized = unicodedata.normalize("NFKC", text)
    lines = [ln.strip() for ln in normalized.splitlines() if ln.strip()]
    # Remove a standalone contest deadline following an unrelated heading
    # before both the proximity scan and the primary-text fallback.
    lines = [
        line for i, line in enumerate(lines)
        if not (
            i and _EXPIRE_NON_CODE_RE.search(lines[i - 1])
            and not _EXPIRE_CODE_CONTEXT_RE.search(line)
            and re.match(r"^(?:截止|截至|有效期|结束时间|[0-9])", line)
            and extract_expire_at(line, ref) is not None
        )
    ]
    if not lines:
        return None

    # 1. Near the target code line (if code is given and present in text)
    if code:
        code_upper = code.strip().upper()
        code_re = re.compile(rf"(?<![A-Za-z0-9]){re.escape(code_upper)}(?![A-Za-z0-9])", re.I)
        for idx, ln in enumerate(lines):
            if not code_re.search(ln):
                continue
            if not _is_non_code_expiry_line(ln):
                if dt := extract_expire_at(ln, ref):
                    return dt
            win_lines: list[str] = []
            if idx > 0 and not _is_non_code_expiry_line(lines[idx - 1]):
                win_lines.append(lines[idx - 1])
            if not _is_non_code_expiry_line(ln):
                win_lines.append(ln)
            for j in range(idx + 1, min(len(lines), idx + 4)):
                nxt = lines[j]
                if nxt.startswith("【") and not _EXPIRE_CODE_CONTEXT_RE.search(nxt):
                    break
                if not _is_non_code_expiry_line(nxt):
                    win_lines.append(nxt)
            if win_lines:
                if dt := extract_expire_at("\n".join(win_lines), ref):
                    return dt

    # 2. Lines with explicit redeem-code / livestream context
    for idx, ln in enumerate(lines):
        if _is_non_code_expiry_line(ln):
            continue
        if _EXPIRE_CODE_CONTEXT_RE.search(ln):
            if dt := extract_expire_at(ln, ref):
                return dt
        elif idx > 0 and _EXPIRE_CODE_CONTEXT_RE.search(lines[idx - 1]):
            if not _EXPIRE_NON_CODE_RE.search(lines[idx - 1]):
                if dt := extract_expire_at(f"{lines[idx - 1]}\n{ln}", ref):
                    return dt
    if require_code_context:
        return None

    # 3. Primary-text fallback: exclude obvious non-code activity deadline lines
    filtered = [ln for ln in lines if not _is_non_code_expiry_line(ln)]
    if not filtered:
        return None
    return extract_expire_at("\n".join(filtered), ref)


def is_maintenance_title(title: str) -> bool:
    t = unicodedata.normalize("NFKC", title)
    if re.search(r"(?:不|无须|无需|無須|無需)\s*停(?:服|机|機)|(?:热|熱)更新", t):
        return False
    return ("维护" in t or "維護" in t) and any(
        kw in t for kw in ("更新", "版本", "停服", "预告", "預告", "说明", "說明")
    )


def is_code_related(text: str) -> bool:
    t = unicodedata.normalize("NFKC", text)
    return any(kw in t for kw in ("兑换码", "礼包码", "前瞻", "特别节目"))
