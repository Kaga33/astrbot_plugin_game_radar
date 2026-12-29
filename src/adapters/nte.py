from __future__ import annotations

import asyncio
import html
import json
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from urllib.parse import urljoin, urlparse

import httpx

from ..code_ranking import is_valid_active_code
from ..config import CN_TZ
from ..extractors import extract_codes, extract_time_range, is_code_related, is_maintenance_title
from ..http_client import format_http_error, is_http_status
from ..logger import logger
from ..models import MaintenanceInfo, RedeemCode, ServerRegion
from ._web_utils import (
    build_ali213_search_url,
    extract_ali213_cn_scoped_text,
    extract_ali213_codes,
    extract_ali213_summary_reward,
    fetch_ali213_cn_articles,
    fetch_pockettactics_codes,
    infer_channel,
    is_single_use_code_line,
    is_valid_promo_code,
    parse_prydwen_codes,
    request_text,
    strip_style_script_html,
)
from .base import BaseGameAdapter, compute_maintenance_status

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
NTE_ALI213_SEARCH_URL = build_ali213_search_url("异环+兑换码")
NTE_CN_PREVIEW_URL = "https://sifangshangxia.cn/preview.html"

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
_LIST_NEWS_START_RE = re.compile(
    r"""<div\b[^>]*\bclass\s*=\s*["'][^"']*\blistNews\b[^"']*["'][^>]*>""", re.I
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
_YMD_STR_RE = re.compile(
    r"(20\d{2})[-/.](\d{1,2})[-/.](\d{1,2})(?:[ T](\d{1,2}):(\d{2})(?::(\d{2}))?)?"
)
_IMG_TAG_RE = re.compile(r"<img\b([^>]+)>", re.IGNORECASE)
_HTML_ATTR_RE = re.compile(r'([\w:-]+)\s*=\s*(?:"([^"]*)"|\'([^\']*)\')')
_NON_CONTENT_IMG_RE = re.compile(
    r"(?:^|[/._-])(?:logo|icon|qrcode|qr[_-]?code|ewm|erweima|avatar|emoji|"
    r"spacer|loading|badge|footer|header|btn|button|arrow|divider|wechat|weibo|favicon)"
    r"(?:$|[/._-])",
    re.IGNORECASE,
)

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

_parse_prydwen_codes = parse_prydwen_codes
_extract_ali213_cn_scoped_text = extract_ali213_cn_scoped_text


@dataclass(frozen=True)
class _NTEArticle:
    title: str
    url: str
    text: str
    html_fragment: str
    published_at: datetime | None = None


@dataclass(frozen=True)
class _CNPreview:
    version: str
    published: datetime
    launch: datetime
    official_url: str

    @property
    def section(self) -> str:
        return "v" + self.version.replace(".", "")


def _cn_preview_batch(articles: list[_NTEArticle], now: datetime) -> _CNPreview | None:
    """Bind a community preview to the mainland site's version and actual launch date."""
    for article in articles:
        published = article.published_at
        if (
            not published or not timedelta(0) <= now - published <= timedelta(days=30)
            or not article.url.startswith(NTE_CN_BASE_URL + "/news/")
        ):
            continue
        version = re.search(r"(\d+\.\d+)\s*版本前瞻特别节目", article.title)
        release = re.search(
            r"将于\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日\s*版本(?:停服)?更新后", article.text
        )
        if not version or not release:
            continue
        month, day = int(release[1]), int(release[2])
        try:
            year = published.year + int(month < published.month)
            launch = datetime(year, month, day, tzinfo=CN_TZ)
        except ValueError:
            continue
        if timedelta(0) < launch - published <= timedelta(days=30):
            return _CNPreview(version[1], published, launch, article.url)
    return None


def _parse_cn_preview(page: str, batch: _CNPreview) -> list[tuple[str, str, datetime]]:
    """Read only the matching static preview. Other sections include previous versions."""
    if len(page) > 1_000_000 or not re.search(r"<title>[^<]*异环[^<]*</title>", page):
        raise ValueError("四方上下异环页面标识缺失")
    sections = dict(re.findall(
        r'<section\b[^>]*\bid="(v\d+-(?:summary|s2))"[^>]*>(.*?)</section>', page, re.S
    ))
    summary = _clean_text(sections.get(f"{batch.section}-summary", ""))
    block = sections.get(f"{batch.section}-s2", "")
    text = _clean_text(block)
    version = re.escape(batch.version)
    launch = re.search(r"开服\s*(\d+)\s*月\s*(\d+)\s*日\s*版本(?:停服)?更新后", summary)
    if (
        not re.search(rf"版本\s*{version}(?!\d)", summary)
        or not launch or (int(launch[1]), int(launch[2])) != (batch.launch.month, batch.launch.day)
        or not re.search(rf"(?<![\d.]){version}\s*(?:版本)?前瞻特别节目", text)
        or re.search(
            r"国际服|海外服|外服|全球服|港澳台|日服|韩服|global|国服不可用|仅限|渠道专属",
            summary + text, re.I,
        )
    ):
        raise ValueError("四方上下前瞻与国服版本或开服日期不符")
    deadline = re.search(
        r"有效期至\s*(20\d\d-\d\d-\d\d \d\d:\d\d(?::\d\d)?)"
        r"(?:\s*\((?:UTC\+8|北京时间)\))?\s*(?=[。；，,;]|$)", text
    )
    if (
        not deadline or text.count("有效期至") != 1
        or re.search(r"UTC\s*(?!\+8\b)[+-]\d+", text, re.I)
    ):
        raise ValueError("四方上下缺少国服精确截止时间")
    expiry = datetime.fromisoformat(deadline[1]).replace(tzinfo=CN_TZ)
    if not batch.published < expiry <= min(batch.launch, batch.published + timedelta(days=14)):
        raise ValueError("四方上下截止时间超出对应前瞻批次")

    rows: list[tuple[str, str, datetime]] = []
    for card in re.findall(r'<div class="codecard">(.*?)</div>', block, re.S):
        code = re.search(
            r'<button\b[^>]*\bdata-code="([a-zA-Z0-9]+)"[^>]*>(.*?)</button>', card, re.S
        )
        if (
            not code or not is_valid_promo_code(code[1])
            or _clean_text(code[2]).removesuffix("点复制").strip() != code[1]
            or is_single_use_code_line(_clean_text(card))
        ):
            continue
        rewards = [_clean_text(line) for line in re.findall(r"<li>(.*?)</li>", card, re.S)]
        if rewards and all(re.fullmatch(r"[\u4e00-\u9fff]{1,24}×[1-9]\d{0,8}", r) for r in rewards):
            rows.append((code[1], "、".join(rewards), expiry))
    if not rows:
        raise ValueError("四方上下未返回可核对的前瞻码及奖励")
    return rows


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
                    int(m[1]), int(m[2]), int(m[3]), int(m[4] or 0), int(m[5] or 0),
                    int(m[6] or 0), tzinfo=CN_TZ,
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
        or _is_revision(normalized)
        or "停服维护" in normalized
        or ("版本" in normalized and "更新公告" in normalized)
    )


def _is_revision(title: str) -> bool:
    return any(key in title for key in (
        "延迟开服", "延期开服", "维护延长", "维护延期", "维护结束", "维护完成", "开服时间更新",
    ))


_REVISED_TIME = re.compile(
    r"(?:延长至|延迟至|延期至|开服时间(?:调整)?为|(?:已于|将于)(?=[^。,，\n]{0,20}(?:结束|开服|完成)))"
    r"\s*(今日|今天|次日|翌日|明日|明天)?\s*(\d{1,2}):(\d{2})(?!\d)"
)


def _revised_end(text: str, published: datetime, start: datetime) -> datetime | None:
    """Only take a reopening time from the outage clause, never the reward deadline."""
    for clause in re.split(r"[。；！\n]", text):
        for match in _REVISED_TIME.finditer(clause):
            context = re.split(r"[，,]", clause[:match.start()])[-1]
            if re.search(r"补偿|邮件|领取|发放|活动|奖励|截止", context):
                continue
            outcome = clause[match.end():][:18]
            if re.search(r"结束发放|领取结束|发送完成|发放完成", outcome):
                continue
            if match[0].startswith(("已于", "将于")) and not re.search(
                r"开服|维护|服务器", context + outcome
            ):
                continue
            day, hour, minute = match[1], int(match[2]), int(match[3])
            if hour > 24 or minute > 59 or (hour == 24 and minute):
                continue
            days = int(day in {"次日", "翌日", "明日", "明天"})
            end = published.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(
                days=days, hours=hour, minutes=minute
            )
            if end > start:
                return end
    return None


def _apply_revision(
    article: _NTEArticle, results: list[MaintenanceInfo], now: datetime, server: ServerRegion
) -> None:
    """Match a revision to a single same-server window, never to a reward cutoff."""
    published = article.published_at
    if not published:
        return
    text = unicodedata.normalize("NFKC", article.text)
    schedule = re.search(
        r"原定于?(?:今日|今天)?\s*(\d{1,2}:\d{2})\s*[-~至—]\s*(\d{1,2}:\d{2})", text
    )
    if schedule:
        start, _ = extract_time_range(f"{published:%Y-%m-%d} {schedule[1]}-{schedule[2]}", now)
        matches = [m for m in results if m.server == server and m.start_time == start]
        if start and not matches and "维护" in text:
            # The first post may have fallen off the list or its detail may have failed.
            matches = [MaintenanceInfo(
                game_id="nte", server=server, title=article.title,
                start_time=start, status="ongoing", updated_at=now,
            )]
    else:
        matches = [
            m for m in results if m.server == server and m.start_time.date() == published.date()
        ]
    if len(matches) != 1:
        return
    original = matches[0]
    end = _revised_end(text, published, original.start_time)
    if end is None and not re.search("延迟|延期|延长", article.title):
        return
    extra = re.search(r"每延迟\s*\d+\s*小时[^,。\n]{0,40}追加[^,。\n]{1,50}", text)
    compensation = original.compensation
    if extra and extra[0] not in compensation:
        compensation = "，".join(filter(None, (compensation, extra[0])))
    # The 24h horizon retires only the notification, never invent an actual reopening time.
    status = compute_maintenance_status(
        now, original.start_time, end or original.start_time + timedelta(days=1)
    )
    revision = original.model_copy(update={
        "title": article.title if end is None else f"{article.title}（开服时间更新）",
        "source_url": article.url,
        "compensation": compensation,
        "end_time": end,
        "end_time_estimated": end is None,
        "status": status,
    })
    if original not in results:
        results.append(revision)
    elif not original.confirmed_revision or end is not None:
        results[results.index(original)] = revision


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
    section = parsed.get(section_key) if isinstance(parsed, dict) else None
    categories = ("news", "gamebroad", "gamenews", "gameevent")
    if not isinstance(section, dict) or not any(
        isinstance(section.get(name), list) for name in categories
    ):
        raise ValueError("异环官网公告索引结构缺失")

    items: list[tuple[str, str, datetime | None]] = []
    seen_titles: set[tuple[str, datetime | None]] = set()
    seen_urls: set[str] = set()
    for category in categories:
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
            pub_dt = _parse_article_date(str(entry.get("time") or ""), url)
            if url in seen_urls or (
                not _is_revision(title) and (norm_title, pub_dt) in seen_titles
            ):
                continue
            seen_titles.add((norm_title, pub_dt))
            seen_urls.add(url)
            items.append((title, url, pub_dt))
    return items


def _parse_list_html(page_html: str) -> list[tuple[str, str, datetime | None]]:
    """Fallback HTML parser extracting news items strictly inside <div class="listNews">."""
    section_match = _LIST_NEWS_SECTION_RE.search(page_html)
    scope = section_match.group(1) if section_match else ""
    if not scope:
        start = _LIST_NEWS_START_RE.search(page_html)
        if not start:
            raise ValueError("异环官网 HTML 列表结构缺失")
        idx = start.end()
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
        raise ValueError("NTEBuild 兑换码表缺失")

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

    if not active and not expired_codes:
        raise ValueError("NTEBuild 未返回可验证的兑换码行")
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
        self._cn_mixed_case: set[str] = set()
        self._site_issues: dict[str, set[str]] = {}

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
        js_succeeded = False
        self._site_issues[base_url] = set()

        def partial(kind: str) -> None:
            issue = f"{urlparse(base_url).hostname}/{kind}"
            self._site_issues[base_url].add(issue)
            self.note_issue(issue)

        try:
            raw_js = await request_text(self.client, "GET", js_url)
            listings = _parse_newsdata_js(raw_js, section_key)
            js_succeeded = True
        except Exception as exc:
            last_exc = exc
            partial("index")
            logger.debug("NTE newsData JS %s failed: %s", js_url, format_http_error(exc))

        if not listings:
            html_succeeded = False
            seen_titles: set[tuple[str, datetime | None]] = set()
            for list_url in html_fallback_urls:
                try:
                    page_html = await request_text(self.client, "GET", list_url)
                    for title, href, pub_dt in _parse_list_html(page_html):
                        norm_title = " ".join(unicodedata.normalize("NFKC", title).split())
                        if _is_revision(title) or (norm_title, pub_dt) not in seen_titles:
                            seen_titles.add((norm_title, pub_dt))
                            listings.append((title, href, pub_dt))
                    html_succeeded = True
                except Exception as exc:
                    last_exc = exc
                    partial("list")
                    logger.debug("NTE HTML listing %s failed: %s", list_url, format_http_error(exc))
            if not js_succeeded and not html_succeeded and last_exc is not None:
                raise last_exc

        candidates: list[tuple[str, str, datetime | None]] = []
        seen_urls: set[str] = set()
        for title, raw_href, pub_dt in listings:
            if not _is_relevant_news_title(title):
                continue
            abs_url = urljoin(base_url, raw_href)
            if urlparse(abs_url).hostname != urlparse(base_url).hostname:
                continue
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
                    partial("detail")
                    logger.debug("NTE detail %s failed: %s", url, format_http_error(exc))
                    return None
                fragment = _extract_article_fragment(detail_html)
                return _NTEArticle(
                    title=title,
                    url=url,
                    text=strip_style_script_html(fragment),
                    html_fragment=fragment,
                    published_at=pub_dt,
                )

        # Lists come from separate categories with independent ordering.
        candidates.sort(key=lambda c: c[2] or datetime.min.replace(tzinfo=CN_TZ), reverse=True)
        loaded = await asyncio.gather(*(_load(t, u, d) for t, u, d in candidates[:6]))
        if loaded and not any(loaded):
            raise ValueError("异环候选公告详情全部读取失败")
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
            self.source_issues.update(self._site_issues.get(NTE_CN_BASE_URL, ()))
            return self._cn_articles_cache

        if self._global_articles_cache is None:
            self._global_articles_cache = await self._fetch_site_articles(
                base_url=NTE_GLOBAL_BASE_URL,
                js_url=NTE_GLOBAL_NEWS_JS_URL,
                section_key="cn",
                html_fallback_urls=NTE_GLOBAL_BOARD_HTML_URLS,
            )
        self.source_issues.update(self._site_issues.get(NTE_GLOBAL_BASE_URL, ()))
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
            if article.published_at and article.published_at > self.now:
                continue
            is_recent = article.published_at is not None and (
                self.now - article.published_at <= timedelta(days=_CN_RECAP_MAX_AGE_DAYS)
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
                        published_at=article.published_at,
                        official_post=True,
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
                            published_at=article.published_at,
                            structured_codes=structured,
                        )

            if article_codes:
                results.extend(article_codes)
                if any(
                    is_valid_active_code(c) and (is_recent or c.expire_at is not None)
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
        """Fetch CN redeem codes from Ali213 plain-text guides with strict CN clause isolation."""
        articles = await fetch_ali213_cn_articles(
            self.client,
            search_url=NTE_ALI213_SEARCH_URL,
            game_keyword="异环",
            now=self.now,
            max_age_days=_ALI213_MAX_AGE_DAYS,
        )
        if not articles:
            return []

        reward_lookup = global_rewards_by_code or {}
        results: list[RedeemCode] = []
        seen_codes: set[str] = set()

        for title, url, text, pub_dt in articles:
            cn_scoped = extract_ali213_cn_scoped_text(title, text, require_explicit_cn=True)
            if not cn_scoped:
                continue

            extracted = extract_ali213_codes(cn_scoped)
            summary_reward = extract_ali213_summary_reward(cn_scoped)
            structured: list[tuple[str, str, datetime | None]] = []
            for raw_code, raw_reward in extracted:
                code = raw_code.strip().upper()
                if (
                    not is_valid_promo_code(code) or code in seen_codes
                    or code in self._cn_mixed_case or (code, "cn") in self.expired_code_keys
                ):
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
                    published_at=pub_dt,
                    structured_codes=structured,
                )
            )

        return results

    async def _fetch_cn_preview_codes(
        self, batch: _CNPreview, official_undated: set[str]
    ) -> list[RedeemCode]:
        page = await request_text(
            self.client, "GET", NTE_CN_PREVIEW_URL, max_retries=1, follow_redirects=False,
        )
        current: list[tuple[str, str, datetime]] = []
        for code, reward, deadline in _parse_cn_preview(page, batch):
            if deadline <= self.now:
                # Expired batches can retire a known CN code, never create an entry.
                self.record_expired([code], "cn")
                if code in official_undated:
                    current.append((code, reward, deadline))
            elif code != code.upper():
                # The guide says case matters, while the public code model uppercases.
                self._cn_mixed_case.add(code.upper())
            else:
                current.append((code, reward, deadline))
        return await self.build_codes_from_text(
            title=f"四方上下 · 异环 {batch.version} 版本前瞻特别节目（国服）",
            text="",
            source_url=f"{NTE_CN_PREVIEW_URL}#{batch.section}-s2",
            server="cn", channel="前瞻直播", structured_codes=current,
            published_at=batch.published,
        )

    async def _fetch_official_maintenance(self, server: ServerRegion) -> list[MaintenanceInfo]:
        articles = await self._get_articles(server)
        results: list[MaintenanceInfo] = []
        for article in articles:
            if not _is_maint_news_title(article.title) or _is_revision(article.title):
                continue
            info = await self.build_maintenance_from_text(
                title=article.title,
                text=article.text,
                source_url=article.url,
                server=server,
            )
            if info is not None:
                results.append(info)
        # An update can appear in more than one board and arbitrary category order.
        # On equal timestamps preserve the original feed's newest-first order.
        for article in sorted(
            reversed(articles),
            key=lambda row: row.published_at or datetime.min.replace(tzinfo=CN_TZ),
        ):
            if _is_revision(article.title):
                _apply_revision(article, results, self.now, server)
        return results

    async def _fetch_prydwen_codes(self) -> tuple[list[RedeemCode], set[str]]:
        page_html = await request_text(self.client, "GET", NTE_PRYDWEN_CODES_URL)
        parsed, expired_codes = _parse_prydwen_codes(page_html, now=self.now)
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
        return await fetch_pockettactics_codes(self, NTE_POCKETTACTICS_CODES_URL, "NTE")

    def _log_source_error(
        self, source_name: str, exc: Exception, *, allow_403_info: bool = False
    ) -> None:
        self.note_issue(source_name.removeprefix("_fetch_"))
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
        self.reset_authoritative_code_scopes()
        self._cn_mixed_case.clear()
        all_codes: dict[tuple[str, ServerRegion], RedeemCode] = {}
        expired_codes: set[str] = set()
        succeeded = 0
        last_exc: Exception | None = None
        agg_succeeded = False
        agg_codes: list[RedeemCode] = []

        def _append_unique(items: list[RedeemCode]) -> None:
            for item in items:
                # The global archive says nothing about CN or a newly dated issue.
                if item.server == "global" and item.code in expired_codes and not (
                    item.expire_at and item.expire_at > self.now and is_valid_active_code(item)
                ):
                    continue
                key = (item.code, item.server)
                prev = all_codes.get(key)
                if prev is None:
                    all_codes[key] = item
                elif item.server == "global" and prev.expire_at is None and item.expire_at:
                    # Preserve a known global deadline even when the official page is undated.
                    all_codes[key] = self.fill_code_deadline(prev, item)
                elif not prev.rewards and item.rewards and is_valid_active_code(item):
                    all_codes[key] = prev.model_copy(update={"rewards": item.rewards})

        try:
            prydwen_codes, prydwen_expired = await self._fetch_prydwen_codes()
            expired_codes.update(prydwen_expired)
            self.record_expired(prydwen_expired, "global")
            agg_codes.extend(prydwen_codes)
            succeeded += 1
            agg_succeeded = True
            self.mark_authoritative_code_scope(NTE_PRYDWEN_CODES_URL, "global", codes=prydwen_codes)
        except Exception as exc:
            last_exc = exc
            self._log_source_error(self._fetch_prydwen_codes.__name__, exc, allow_403_info=True)

        if agg_codes and all(item.expire_at is None for item in agg_codes):
            # An entirely undated list warrants an archive cross-check. Do not
            # add backup-only codes or treat it as a full replacement listing.
            try:
                current, archived = await self._fetch_ntebuild_codes()
                self.cross_check_listing(
                    NTE_PRYDWEN_CODES_URL, "global",
                    (c.code for c in current if c.server == "global" and is_valid_active_code(c)),
                    {item.code for item in agg_codes if item.code in archived},
                )
            except Exception as exc:
                self._log_source_error("NTEBuild/check", exc, allow_403_info=True)
        elif not agg_succeeded or not agg_codes:
            try:
                ntebuild_codes, ntebuild_expired = await self._fetch_ntebuild_codes()
                expired_codes.update(ntebuild_expired)
                self.record_expired(ntebuild_expired, "global")
                agg_codes.extend(ntebuild_codes)
                succeeded += 1
                agg_succeeded = True
                self.mark_authoritative_code_scope(
                    NTE_NTEBUILD_CODES_URL, "global", codes=ntebuild_codes
                )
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
                self.mark_authoritative_code_scope(
                    NTE_POCKETTACTICS_CODES_URL, "global", codes=pt_codes
                )
            except Exception as exc:
                last_exc = exc
                self._log_source_error(
                    self._fetch_pockettactics_codes.__name__, exc, allow_403_info=True
                )

        global_rewards_by_code = {c.code: c.rewards for c in agg_codes if c.rewards}

        needs_cn_backup = True
        for server in ("cn", "global"):
            try:
                official_codes, server_needs_backup = await self._fetch_official_codes(server)
                if server == "cn":
                    needs_cn_backup = server_needs_backup
                _append_unique(official_codes)
                succeeded += 1
            except Exception as exc:
                last_exc = exc
                self._log_source_error(f"_fetch_official_codes({server})", exc)

        # Keep the official link and deadline when the same code is also aggregated.
        _append_unique(agg_codes)
        batch = _cn_preview_batch(self._cn_articles_cache or [], self.now)
        undated = {
            item.code for item in all_codes.values()
            if batch and item.server == "cn" and item.source_url == batch.official_url
            and item.expire_at is None
        }
        if batch and (needs_cn_backup or undated):
            try:
                preview = await self._fetch_cn_preview_codes(batch, undated)
                for item in preview:
                    if item.code in undated:
                        official = all_codes[item.code, "cn"]
                        all_codes[item.code, "cn"] = self.fill_code_deadline(official, item)
                if needs_cn_backup:
                    _append_unique(preview)
                succeeded += 1
            except Exception as exc:
                last_exc = exc
                self._log_source_error("cn/四方上下", exc, allow_403_info=True)
        if needs_cn_backup:
            try:
                ali213_codes = await self._fetch_ali213_cn_codes(
                    global_rewards_by_code=global_rewards_by_code
                )
                _append_unique(ali213_codes)
                succeeded += 1
            except Exception as exc:
                last_exc = exc
                self._log_source_error(
                    self._fetch_ali213_cn_codes.__name__, exc, allow_403_info=True
                )

        if succeeded == 0 and last_exc is not None:
            raise RuntimeError(
                f"All NTE code sources failed: {format_http_error(last_exc)}"
            ) from last_exc
        return list(all_codes.values())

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
                self.note_issue(server)
                logger.warning(
                    "NTE maintenance source (%s) failed: %s",
                    server,
                    format_http_error(exc),
                )

        if succeeded == 0 and last_exc is not None:
            raise RuntimeError(
                f"All NTE maintenance sources failed: {format_http_error(last_exc)}"
            ) from last_exc
        return all_maint
