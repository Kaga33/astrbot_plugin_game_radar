from __future__ import annotations

import asyncio
import html
import json
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Literal
from urllib.parse import urljoin, urlparse

import httpx

from ..config import CN_TZ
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
NTE_ALI213_SEARCH_URL = (
    "https://so.ali213.net/s/c?keyword=%E5%BC%82%E7%8E%AF+%E5%85%91%E6%8D%A2%E7%A0%81"
)

_CN_RECAP_MAX_AGE_DAYS = 30
_ALI213_MAX_AGE_DAYS = 45
_OFFICIAL_MAX_VISION_IMAGES = 3
_MIN_CONTENT_IMG_DIM = 200

_JS_VAR_PREFIX_RE = re.compile(r"^\s*var\s+\w+\s*=\s*")
_TRAILING_COMMA_RE = re.compile(r",\s*([}\]])")
_LIST_NEWS_SECTION_RE = re.compile(
    r'<div\s+class="listNews"[^>]*>(.*?)</div>\s*</div>\s*<div\s+class="[^"]*listPage',
    re.IGNORECASE | re.DOTALL,
)
_LIST_NEWS_ITEM_RE = re.compile(
    r'<a[^>]*href="([^"]+)"[^>]*>(?:(?!</a>).)*?<h2[^>]*class="title"[^>]*>(.*?)</h2>',
    re.IGNORECASE | re.DOTALL,
)
_ARTICLE_CONTENT_RE = re.compile(
    r'<div\s+class="articleContent"[^>]*>(.*?)</div>\s*<div\s+class="rel\s+articleBottom"',
    re.IGNORECASE | re.DOTALL,
)
_URL_YMD_RE = re.compile(r"/(\d{4})(\d{2})(\d{2})/")
_YMD_STR_RE = re.compile(r"(20\d{2})[-/.](\d{1,2})[-/.](\d{1,2})")
_IMG_TAG_RE = re.compile(r"<img\b([^>]+)>", re.IGNORECASE)
_HTML_ATTR_RE = re.compile(r'([\w:-]+)\s*=\s*(?:"([^"]*)"|\'([^\']*)\')')
_NON_CONTENT_IMG_RE = re.compile(
    r"(?:^|[/._-])(?:logo|icon|qrcode|qr[_-]?code|ewm|erweima|avatar|emoji|"
    r"spacer|loading|badge|footer|header|btn|button|arrow|divider|wechat|weibo|favicon)"
    r"(?:$|[/._-])",
    re.IGNORECASE,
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
_CODE_TITLE_KEYWORDS = ("前瞻", "直播", "情报回顾", "兑换", "礼包", "福利", "答谢", "CDK")
_LIVESTREAM_RECAP_KEYWORDS = ("前瞻", "直播", "特别节目", "情报回顾")

# Ali213 CN plain-text backup patterns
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
    r"(?:全部兑换)?(?:合计|共)?可(?:领取|获得)\s*([^，。,.\n]{2,40}?奖励)"
)

_CN_SERVER_RE = re.compile(r"(?:国服|中国大陆服|简中服|国内服|大陆服)")
_CN_NEGATED_RE = re.compile(
    r"(?:非\s*(?:国服|中国大陆服|简中服|国内服|大陆服)"
    r"|(?:国服|中国大陆服|简中服|国内服|大陆服)\s*(?:不可用|无法使用|不能用|不适用|不支持|无效|除外|不行)"
    r"|(?:不适用于?|不支持)\s*(?:国服|中国大陆服|简中服|国内服|大陆服)"
    r"|仅限?\s*(?:国际服|外服|海外服|全球服|美服|欧服|亚服|日服|韩服|台服|港澳台服|东南亚服))"
)
_GLOBAL_SERVER_RE = re.compile(
    r"(?:国际服|外服|海外服|全球服|美服|欧服|亚服|日服|韩服|台服|港澳台服|东南亚服|"
    r"(?<![a-z])global(?![a-z]))",
    re.IGNORECASE,
)
_BOTH_SERVER_RE = re.compile(r"(?:通用|全服|双服)")
_ALI213_STOP_SECTION_RE = re.compile(
    r"^(?:[一二三四五六七八九十0-9]+[、.．)）]\s*|【|\[|#+)?\s*"
    r"(?:使用方法|兑换方法|兑换流程|领取方法|领取流程|使用教程|热门攻略|相关推荐)"
)


@dataclass(frozen=True)
class _NTEArticle:
    title: str
    url: str
    text: str
    html_fragment: str
    published_at: datetime | None = None


def _clean_text(raw_html: str) -> str:
    return " ".join(strip_style_script_html(raw_html).split())


def _is_valid_article_url(raw_url: str) -> bool:
    """Reject root URLs, directory index pages (e.g. /index.html), and non-HTTP links."""
    cleaned = raw_url.strip()
    if not cleaned or cleaned.startswith(("#", "javascript:", "mailto:")):
        return False
    parsed = urlparse(cleaned)
    if parsed.scheme and parsed.scheme.lower() not in {"http", "https"}:
        return False
    path = (parsed.path or "").strip()
    if not path or path == "/":
        return False
    lower_path = path.rstrip("/").lower()
    if not lower_path:
        return False
    return not lower_path.endswith(("/index.html", "/index.htm", "index.html", "index.htm"))


def _parse_article_date(raw_date: str | None, url: str) -> datetime | None:
    if raw_date:
        if m := _YMD_STR_RE.search(raw_date):
            try:
                return datetime(
                    int(m.group(1)), int(m.group(2)), int(m.group(3)), 0, 0, 0, tzinfo=CN_TZ
                )
            except ValueError:
                pass
    if m := _URL_YMD_RE.search(url):
        try:
            return datetime(
                int(m.group(1)), int(m.group(2)), int(m.group(3)), 0, 0, 0, tzinfo=CN_TZ
            )
        except ValueError:
            pass
    return None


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


def _is_livestream_recap_title(title: str) -> bool:
    normalized = unicodedata.normalize("NFKC", title)
    return any(kw in normalized for kw in _LIVESTREAM_RECAP_KEYWORDS)


def _is_relevant_news_title(title: str) -> bool:
    return _is_maint_news_title(title) or _is_code_news_title(title)


def _parse_newsdata_js(raw_js: str, section_key: str) -> list[tuple[str, str, datetime | None]]:
    """Parse Perfect World newsData*.js payload into deduplicated (title, url, date) tuples."""
    body = _JS_VAR_PREFIX_RE.sub("", raw_js.strip()).rstrip(";").strip()
    body = _TRAILING_COMMA_RE.sub(r"\1", body)
    parsed = json.loads(body)
    if not isinstance(parsed, dict):
        return []
    section = parsed.get(section_key)
    if not isinstance(section, dict):
        return []

    items: list[tuple[str, str, datetime | None]] = []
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
            if not title or not _is_valid_article_url(url):
                continue
            norm_title = " ".join(unicodedata.normalize("NFKC", title).split())
            if norm_title in seen_titles or url in seen_urls:
                continue
            seen_titles.add(norm_title)
            seen_urls.add(url)
            pub_dt = _parse_article_date(str(entry.get("time") or ""), url)
            items.append((title, url, pub_dt))
    return items


def _parse_list_html(page_html: str) -> list[tuple[str, str, datetime | None]]:
    """Fallback HTML parser extracting news items strictly inside <div class="listNews">."""
    section_match = _LIST_NEWS_SECTION_RE.search(page_html)
    scope = section_match.group(1) if section_match else ""
    if not scope:
        idx = page_html.find('class="listNews"')
        if idx == -1:
            return []
        end_idx = page_html.find("listPage", idx)
        scope = page_html[idx : end_idx if end_idx != -1 else len(page_html)]

    items: list[tuple[str, str, datetime | None]] = []
    seen: set[str] = set()
    for href, raw_title in _LIST_NEWS_ITEM_RE.findall(scope):
        url = html.unescape(href).strip()
        title = _clean_text(raw_title)
        if not title or not _is_valid_article_url(url) or url in seen:
            continue
        seen.add(url)
        items.append((title, url, _parse_article_date(None, url)))
    return items


def _extract_article_fragment(page_html: str) -> str:
    match = _ARTICLE_CONTENT_RE.search(page_html)
    return match.group(1) if match else page_html


def _extract_article_text(page_html: str) -> str:
    return strip_style_script_html(_extract_article_fragment(page_html))


def _extract_article_image_urls(
    fragment_html: str,
    base_url: str,
    *,
    max_images: int = _OFFICIAL_MAX_VISION_IMAGES,
) -> list[str]:
    """Extract candidate long-image HTTPS URLs from article HTML, preferring the last 2-3 images."""
    if not fragment_html or max_images <= 0:
        return []

    candidates: list[str] = []
    seen: set[str] = set()
    for m in _IMG_TAG_RE.finditer(fragment_html):
        attrs: dict[str, str] = {}
        for k, v1, v2 in _HTML_ATTR_RE.findall(m.group(1)):
            attrs[k.lower()] = html.unescape(v1 or v2).strip()

        raw_src = attrs.get("src") or attrs.get("data-src") or attrs.get("data-original") or ""
        if not raw_src or raw_src.startswith("data:"):
            continue
        abs_url = urljoin(base_url, raw_src)
        parsed = urlparse(abs_url)
        if parsed.scheme.lower() != "https" or not parsed.netloc:
            continue

        path_lower = (parsed.path or "").lower()
        if path_lower.endswith((".svg", ".gif", ".ico")):
            continue
        if _NON_CONTENT_IMG_RE.search(path_lower):
            continue

        # Skip small decorative/icon images when explicit dimensions are small
        too_small = False
        for dim_key in ("width", "height"):
            raw_dim = attrs.get(dim_key, "").strip().lower().removesuffix("px").strip()
            if raw_dim.isdigit() and int(raw_dim) < _MIN_CONTENT_IMG_DIM:
                too_small = True
                break
        if too_small:
            continue

        if abs_url not in seen:
            seen.add(abs_url)
            candidates.append(abs_url)

    return candidates[-max_images:]


def _parse_ali213_search_html(
    page_html: str,
    now: datetime,
    *,
    max_age_days: int = _ALI213_MAX_AGE_DAYS,
) -> list[tuple[str, str, datetime | None]]:
    """Parse recent NTE redeem-code guide links from Ali213 search HTML."""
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
        title = _clean_text(title_no_front)
        if not title or not raw_href:
            continue

        if raw_href.startswith("http://"):
            url = "https://" + raw_href[len("http://") :]
        else:
            url = urljoin("https://so.ali213.net/", raw_href)

        parsed = urlparse(url)
        host = (parsed.netloc or "").lower()
        if "ali213.net" not in host or host.startswith("patch."):
            continue
        if not _is_valid_article_url(url) or url in seen_urls:
            continue

        norm_title = unicodedata.normalize("NFKC", title)
        if "异环" not in norm_title or not any(
            kw in norm_title for kw in ("兑换码", "礼包码", "前瞻", "CDK", "福利码")
        ):
            continue
        if _GLOBAL_SERVER_RE.search(norm_title) and not _CN_SERVER_RE.search(norm_title):
            continue

        pub_dt: datetime | None = None
        if m_date := _ALI213_LINK_TIME_RE.search(li_html):
            pub_dt = _parse_article_date(m_date.group(1), url)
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


def _extract_ali213_article_text(page_html: str) -> tuple[str, datetime | None]:
    """Extract main content text and optional publish date from an Ali213 guide detail page."""
    pub_dt: datetime | None = None
    if m_pub := _ALI213_PUBDATE_RE.search(page_html):
        pub_dt = _parse_article_date(m_pub.group(1), "")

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


def _has_positive_cn_signal(text: str) -> bool:
    """Return True iff text contains positive CN server evidence (ignoring negated CN phrases)."""
    without_negations = _CN_NEGATED_RE.sub("", text)
    return bool(_CN_SERVER_RE.search(without_negations))


def _extract_ali213_cn_scoped_text(title: str, text: str) -> str:
    """Strictly isolate CN-only sections from an Ali213 article, excluding Global/non-CN parts."""
    norm_title = unicodedata.normalize("NFKC", title)
    norm_text = unicodedata.normalize("NFKC", text)
    combined = f"{norm_title}\n{norm_text}"

    # Must contain positive CN evidence somewhere; negated phrases like "国服不可用" never qualify.
    if not _has_positive_cn_signal(combined):
        return ""

    has_non_cn_anywhere = bool(
        _GLOBAL_SERVER_RE.search(combined) or _CN_NEGATED_RE.search(combined)
    )
    lines = [ln.strip() for ln in norm_text.splitlines() if ln.strip()]

    if not has_non_cn_anywhere:
        cn_lines: list[str] = []
        for ln in lines:
            if _ALI213_STOP_SECTION_RE.match(ln):
                break
            cn_lines.append(ln)
        return "\n".join(cn_lines)

    # Article contains Global or CN-negated signals -> update scope BEFORE deciding code inclusion.
    title_is_pure_cn = (
        _has_positive_cn_signal(norm_title)
        and not _GLOBAL_SERVER_RE.search(norm_title)
        and not _CN_NEGATED_RE.search(norm_title)
    )
    scope: Literal["none", "cn", "global", "both"] = "cn" if title_is_pure_cn else "none"
    cn_lines = []
    for ln in lines:
        if _ALI213_STOP_SECTION_RE.match(ln):
            scope = "none"
            continue

        negates_cn = bool(_CN_NEGATED_RE.search(ln))
        has_cn = _has_positive_cn_signal(ln)
        has_global = bool(_GLOBAL_SERVER_RE.search(ln))
        is_both = bool(_BOTH_SERVER_RE.search(ln))

        # 1. Update section scope first from any server/negation signals on the current line.
        if negates_cn and not has_cn:
            scope = "global"
        elif has_cn and not has_global and not negates_cn:
            scope = "cn"
        elif has_global and not has_cn:
            scope = "global"
        elif has_cn and has_global:
            if is_both and not negates_cn:
                scope = "both"
            else:
                scope = "none"

        # 2. Only retain lines in CN/both scope and never retain CN-negated lines.
        if negates_cn and not (has_cn and is_both):
            continue
        if scope in {"cn", "both"}:
            cn_lines.append(ln)

    return "\n".join(cn_lines)


def _extract_ali213_summary_reward(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text)
    if m := _ALI213_SUMMARY_REWARD_RE.search(normalized):
        return m.group(1).strip(" ，。,.:：")
    return ""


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
    """Adapter for Neverness to Everness / 异环 (CN Official + Ali213 CN Backup + Global)."""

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
        self._cn_articles_cache: list[_NTEArticle] | None = None
        self._global_articles_cache: list[_NTEArticle] | None = None

    async def _fetch_site_articles(
        self,
        *,
        base_url: str,
        js_url: str,
        section_key: str,
        html_fallback_urls: tuple[str, ...],
    ) -> list[_NTEArticle]:
        """Fetch relevant official news articles with plain text, HTML fragment, and date."""
        listings: list[tuple[str, str, datetime | None]] = []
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
                    for title, href, pub_dt in _parse_list_html(page_html):
                        norm_title = " ".join(unicodedata.normalize("NFKC", title).split())
                        if norm_title not in seen_titles:
                            seen_titles.add(norm_title)
                            listings.append((title, href, pub_dt))
                except Exception as exc:
                    last_exc = exc
                    logger.debug("NTE HTML listing %s failed: %s", list_url, exc)
            if not html_succeeded and last_exc is not None:
                raise last_exc

        candidates: list[tuple[str, str, datetime | None]] = []
        seen_urls: set[str] = set()
        for title, raw_href, pub_dt in listings:
            if not _is_relevant_news_title(title):
                continue
            abs_url = urljoin(base_url, raw_href)
            if not _is_valid_article_url(abs_url) or abs_url in seen_urls:
                continue
            seen_urls.add(abs_url)
            candidates.append((title, abs_url, pub_dt or _parse_article_date(None, abs_url)))

        async def _load(
            title: str, url: str, pub_dt: datetime | None
        ) -> _NTEArticle | None:
            async with self._sem:
                try:
                    detail_html = await request_text(self.client, "GET", url)
                except Exception as exc:
                    logger.debug("NTE detail %s failed: %s", url, exc)
                    return None
                fragment = _extract_article_fragment(detail_html)
                return _NTEArticle(
                    title=title,
                    url=url,
                    text=strip_style_script_html(fragment),
                    html_fragment=fragment,
                    published_at=pub_dt,
                )

        loaded = await asyncio.gather(*(_load(t, u, d) for t, u, d in candidates[:6]))
        return [art for art in loaded if art is not None]

    async def _get_articles(self, server: ServerRegion) -> list[_NTEArticle]:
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

    async def _fetch_official_codes(
        self, server: ServerRegion
    ) -> tuple[list[RedeemCode], bool]:
        """Fetch official codes; returns (codes, needs_cn_backup)."""
        articles = await self._get_articles(server)
        results: list[RedeemCode] = []
        recent_recap_count = 0
        unextracted_recent_recap = False
        has_fresh_active_code = False

        for article in articles:
            is_recent = article.published_at is None or (
                (self.now - article.published_at) <= timedelta(days=_CN_RECAP_MAX_AGE_DAYS)
            )
            is_recent_recap = (
                server == "cn" and is_recent and _is_livestream_recap_title(article.title)
            )
            if is_recent_recap:
                recent_recap_count += 1

            article_codes: list[RedeemCode] = []
            if is_code_related(article.title) or is_code_related(article.text):
                filtered = "\n".join(
                    ln for ln in article.text.splitlines() if not is_single_use_code_line(ln)
                )
                candidates = [
                    (code, reward or "", None)
                    for code, reward in extract_codes(filtered)
                    if is_valid_promo_code(code)
                ]
                if candidates:
                    channel = infer_channel(f"{article.title}\n{filtered}", default="")
                    article_codes = await self.build_codes_from_text(
                        title=article.title,
                        text=filtered,
                        source_url=article.url,
                        server=server,
                        channel=channel,
                        structured_codes=candidates,
                    )

            # Optional VLM long-image extraction for recent CN livestream/recap posts
            if (
                not article_codes
                and is_recent_recap
                and self.llm is not None
                and self.llm.has_vision_model
            ):
                image_urls = _extract_article_image_urls(
                    article.html_fragment,
                    article.url,
                    max_images=_OFFICIAL_MAX_VISION_IMAGES,
                )
                if image_urls:
                    vision_items = await self.llm.parse_images(
                        self.client,
                        image_urls,
                        self.now,
                        article_title=article.title,
                        publish_date=article.published_at,
                        max_images=_OFFICIAL_MAX_VISION_IMAGES,
                    )
                    structured = [
                        (item.code, item.rewards or "", item.expire_at)
                        for item in vision_items
                        if is_valid_promo_code(item.code)
                    ]
                    if structured:
                        source_title = (
                            article.title
                            if "官网" in article.title
                            else f"异环官网 · {article.title}"
                        )
                        article_codes = await self.build_codes_from_text(
                            title=source_title,
                            text=article.text,
                            source_url=article.url,
                            server="cn",
                            channel="前瞻直播",
                            structured_codes=structured,
                        )

            if article_codes:
                results.extend(article_codes)
                if any(
                    c.status == "active" and (is_recent or c.expire_at is not None)
                    for c in article_codes
                ):
                    has_fresh_active_code = True
            elif is_recent_recap:
                unextracted_recent_recap = True

        if server != "cn":
            return results, False

        # Trigger Ali213 CN backup whenever any recent recap yielded no codes,
        # or when no recent recap exists and official CN has no active non-stale code.
        needs_cn_backup = unextracted_recent_recap or (
            recent_recap_count == 0 and not has_fresh_active_code
        )
        return results, needs_cn_backup

    async def _fetch_ali213_cn_codes(
        self,
        *,
        global_rewards_by_code: dict[str, str] | None = None,
    ) -> list[RedeemCode]:
        """Fetch CN redeem codes from Ali213 plain-text guides with strict CN section isolation."""
        search_html = await request_text(self.client, "GET", NTE_ALI213_SEARCH_URL)
        listings = _parse_ali213_search_html(search_html, self.now)
        if not listings:
            return []

        reward_lookup = global_rewards_by_code or {}
        results: list[RedeemCode] = []
        seen_codes: set[str] = set()

        async def _load_detail(
            title: str, url: str, pub_dt: datetime | None
        ) -> tuple[str, str, str, datetime | None] | None:
            async with self._sem:
                try:
                    detail_html = await request_text(self.client, "GET", url)
                except Exception as exc:
                    logger.debug("NTE Ali213 detail %s failed: %s", url, exc)
                    return None
                text, parsed_pub = _extract_ali213_article_text(detail_html)
                return (title, url, text, pub_dt or parsed_pub)

        loaded = await asyncio.gather(*(_load_detail(t, u, d) for t, u, d in listings[:3]))
        for entry in loaded:
            if entry is None:
                continue
            title, url, text, pub_dt = entry
            if pub_dt is not None:
                age = self.now - pub_dt
                if age > timedelta(days=_ALI213_MAX_AGE_DAYS) or age < -timedelta(days=2):
                    continue

            cn_scoped = _extract_ali213_cn_scoped_text(title, text)
            if not cn_scoped:
                continue

            filtered = "\n".join(
                ln for ln in cn_scoped.splitlines() if not is_single_use_code_line(ln)
            )
            extracted = extract_codes(filtered)
            if not extracted:
                extracted = extract_codes(f"国服兑换码：\n{filtered}")

            summary_reward = _extract_ali213_summary_reward(cn_scoped)
            structured: list[tuple[str, str, datetime | None]] = []
            for raw_code, raw_reward in extracted:
                code = raw_code.strip().upper()
                if not is_valid_promo_code(code) or code in seen_codes:
                    continue
                seen_codes.add(code)
                reward = (raw_reward or "").strip()
                if not reward:
                    if code in reward_lookup:
                        reward = reward_lookup[code]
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
            results.extend(
                await self.build_codes_from_text(
                    title=source_title,
                    text=cn_scoped,
                    source_url=url,
                    server="cn",
                    channel=channel,
                    structured_codes=structured,
                )
            )

        return results

    async def _fetch_official_maintenance(self, server: ServerRegion) -> list[MaintenanceInfo]:
        articles = await self._get_articles(server)
        results: list[MaintenanceInfo] = []
        for article in articles:
            if not _is_maint_news_title(article.title):
                continue
            info = await self.build_maintenance_from_text(
                title=article.title,
                text=article.text,
                source_url=article.url,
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
        global_rewards_by_code = {c.code: c.rewards for c in agg_codes if c.rewards}

        needs_cn_backup = True
        for server in ("cn", "global"):
            try:
                official_codes, server_needs_backup = await self._fetch_official_codes(server)
                if server == "cn":
                    needs_cn_backup = server_needs_backup
                _append_unique(official_codes, exclude_expired=(server == "global"))
                succeeded += 1
            except Exception as exc:
                last_exc = exc
                self._log_source_error(f"_fetch_official_codes({server})", exc)

        if needs_cn_backup:
            try:
                ali213_codes = await self._fetch_ali213_cn_codes(
                    global_rewards_by_code=global_rewards_by_code
                )
                _append_unique(ali213_codes, exclude_expired=False)
                succeeded += 1
            except Exception as exc:
                last_exc = exc
                self._log_source_error(
                    self._fetch_ali213_cn_codes.__name__, exc, allow_403_info=True
                )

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
