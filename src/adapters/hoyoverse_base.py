from __future__ import annotations

import asyncio
import json
import re
import unicodedata
from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, ClassVar, NamedTuple

import httpx

from ..extractors import (
    extract_code_expire_at,
    extract_codes,
    extract_version,
    html_to_text,
    is_code_related,
    is_maintenance_title,
)
from ..http_client import format_http_error, is_http_status, request_json
from ..logger import logger
from ..models import MaintenanceInfo, RedeemCode, is_valid_redeem_code
from . import _gachafeed
from ._web_utils import (
    extract_ali213_cn_scoped_text,
    fetch_prydwen_codes,
    is_single_use_code_line,
    is_valid_promo_code,
    parse_iso_to_cn,
    request_text,
    strip_style_script_html,
)
from .base import BaseGameAdapter

if TYPE_CHECKING:
    from ..llm_parser import LLMParser

MIYOUSHE_NEWS_URL = "https://bbs-api.miyoushe.com/painter/wapi/getNewsList"
MIYOUSHE_USER_POST_URL = "https://bbs-api.miyoushe.com/post/wapi/userPost"
MIYOUSHE_POST_FULL_URL = "https://bbs-api.miyoushe.com/post/wapi/getPostFull"
MIYOUSHE_POST_WEB_URL = "https://www.miyoushe.com/{slug}/article/{pid}"
MIYOUSHE_HEADERS = {
    "Referer": "https://www.miyoushe.com/",
    "Origin": "https://www.miyoushe.com",
}

MIYOLIVE_INDEX_URL = "https://api-takumi.mihoyo.com/event/miyolive/index"
MIYOLIVE_REFRESH_URL = "https://api-takumi-static.mihoyo.com/event/miyolive/refreshCode"
MIYOLIVE_WEB_URL = "https://webstatic.mihoyo.com/bbs/event/live/index.html?act_id={act_id}"

HOYOLAB_NEWS_URL = "https://bbs-api-os.hoyolab.com/community/post/wapi/getNewsList"
HOYOLAB_POST_FULL_URL = "https://bbs-api-os.hoyolab.com/community/post/wapi/getPostFull"
HOYOLAB_POST_WEB_URL = "https://www.hoyolab.com/article/{pid}"
HOYOLAB_HEADERS = {
    "x-rpc-language": "zh-cn",
    "Referer": "https://www.hoyolab.com/",
    "Origin": "https://www.hoyolab.com",
}

_ACT_ID_RE = re.compile(r"act_id=([A-Za-z0-9]+)")
_PATCH_NOTES_BODY_RE = re.compile(r"\n(?:【版本全新内容】|〓本次更新内容〓|▌版本全新内容)")

# Public news feeds used by the three mainland websites. Each app has its own
# parent channel and child channels. The listing already contains the full HTML.
_CN_CMS = {
    "genshin": ("act-api-takumi-static", "16471662a82d418a", 719, {"720", "721", "723"}),
    "hsr": ("act-api-takumi-static", "1963de8dc19e461c", 255, {"256", "257", "258", "260", "321"}),
    "zzz": ("api-takumi-static", "706fd13a87294881", 273, {"278", "279", "280"}),
}
_FOREIGN_SERVER = re.compile(
    r"国际服|海外服|全球服|台服|外服|日服|韩服|美服|欧服|亚服|非国服|\bglobal\b", re.I
)
_EXCLUDED_NEWS = re.compile(
    r"《云|云[·•・]|云游戏|云原神|"
    r"(?:不|无须|无需)\s*停(?:服|机)|不停止服务|热更新"
)
_CODE_LABEL = re.compile(r"(?:兑换码|礼包码|福利码|直播码)\s*\d*\s*:")
_CODE_LINE = re.compile(
    r"(?:国服\s*)?(?:[「【“]([\u4e00-\u9fffA-Za-z0-9]{2,32})[」】”]|"
    r"([A-Za-z0-9]{6,20})(?![A-Za-z0-9_./=]))"
)


class _CNArticle(NamedTuple):
    title: str
    text: str
    url: str
    published: datetime


def _program_version(title: str) -> str | None:
    if not re.search(
        r"前瞻特别节目|情报总览|前瞻直播|版本前瞻|直播兑换码|\d+\.\d+\s*前瞻|special program",
        title, re.I,
    ):
        return None
    match = re.search(r"(?<![\d.])(\d+\.\d+)(?![\d.])", title)
    return match[1] if match else None


def _cms_code_text(article: _CNArticle) -> str:
    text = article.text
    if not re.search(r"兑换码|礼包码|福利码|直播码", text):
        return ""
    context = f"{article.title}\n{text}"
    if is_single_use_code_line(context) or re.search(
        r"限量|数量有限|先到先得|签到互动|听歌|随机生成|个人专属|完成任务后领取", context
    ):
        return ""
    scoped = extract_ali213_cn_scoped_text(article.title, text, require_explicit_cn=False)
    # A registration or event window is not a code redemption window.
    return re.sub(
        r"(?:活动|报名|投稿|预约)(?:时间|有效期|截止|截至)[^。\n;]*?(?=兑换码|[。\n;]|$)",
        "", scoped,
    )


def _program_deadlines(posts: list[_CNArticle]) -> dict[str, str]:
    """Only a code-specific deadline can corroborate a same-version CN program."""
    dates: dict[str, dict[datetime, str]] = {}
    for article in posts:
        version = _program_version(article.title)
        if not version:
            continue
        for line in re.split(r"[\n。!?]", _cms_code_text(article)):
            if "兑换码" not in line or _CODE_LABEL.search(line):
                continue
            if not re.search("失效|过期|有效期|兑换期限", line):
                continue
            try:
                date = extract_code_expire_at(line, article.published, require_code_context=True)
            except ValueError:
                # A malformed UTC offset on one post must not disable the other feeds.
                continue
            if date and timedelta(0) <= date - article.published <= timedelta(days=14):
                dates.setdefault(version, {})[date] = line
    return {v: next(iter(d.values())) for v, d in dates.items() if len(d) == 1}


def _cms_codes(text: str) -> list[tuple[str, str, None]]:
    """Only read explicitly labelled tokens. Never infer a code from a video or image."""
    found: dict[str, str] = {}
    for match in _CODE_LABEL.finditer(text):
        body = text[match.end():]
        # Only a stand-alone heading introduces a list of codes on subsequent lines.
        limit = 3 if body.startswith("\n") else 1
        for line in body.lstrip().split("\n", limit)[:limit]:
            if not _CODE_LINE.match(line):
                break
            for part in re.split(r"\s*[,、|]\s*", line):
                hit = _CODE_LINE.match(part)
                if not hit:
                    break
                token = hit[1] or hit[2]
                if re.search(r"[\u4e00-\u9fff]", token):
                    if not re.search(
                        r"请|领取|查看|前往|获取|登录|兑换码|活动页面|待定|公布|暂无|图片", token
                    ):
                        found.setdefault(token, "")
                elif is_valid_promo_code(token):
                    for code, reward in extract_codes(f"兑换码：{part}"):
                        if code == token.upper():
                            found.setdefault(code, reward or "")
    return [(code, reward, None) for code, reward in found.items()]


def _news_list(response: dict[str, Any]) -> list[dict[str, Any]]:
    rows = (response.get("data") or {}).get("list")
    if response.get("retcode", 0) != 0 or not isinstance(rows, list):
        raise ValueError("资讯接口未返回有效列表")
    return rows


def _post_priority(title: str) -> int:
    if re.search(r"兑换码|特别节目|special program|redeem", title, re.I):
        return 0
    return 2 if "角色前瞻" in title or "养成前瞻" in title else 1


def _code_candidate(title: str) -> bool:
    if re.search(r"兑换码|礼包码|redeem|special program", title, re.I):
        return True
    if re.search(r"角色前瞻|养成前瞻|前瞻讨论|米游币兑换中心|免费兑换.{0,6}角色", title):
        return False
    return is_code_related(title) or any(kw in title for kw in ("福利", "情报总览", "兑换"))


def _compact_text(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))


def _published(post: dict[str, Any], now: datetime) -> datetime | None:
    created = post.get("created_at")
    return datetime.fromtimestamp(float(created), tz=now.tzinfo) if created else None


def _same_program(first: str, second: str) -> bool:
    version = _program_version(first)
    return version is not None and version == _program_version(second)


def _is_hoyoverse_maintenance_title(title: str) -> bool:
    if _EXCLUDED_NEWS.search(title):
        return False
    return (
        is_maintenance_title(title)
        or ("版本" in title and "更新公告" in title)
        or ("版本更新说明" in title)
    )


def _trim_maintenance_patch_notes(text: str, title: str = "") -> str:
    """Keep the maintenance schedule/compensation header before long patch notes."""
    if m := _PATCH_NOTES_BODY_RE.search(text):
        prefix = text[: m.start()]
        if "更新时间" in prefix or "更新开始时间" in prefix:
            text = prefix
    if "预下载" in title or "预下载时间" in text:
        # A multi-day download period is not the outage. This also applies to
        # in-game announcements and community copies of the website's notice.
        heading = re.search(r"更新时间|更新开始时间|维护时间|更新维护信息", text)
        if not heading:
            return ""
        text = re.split(r"预下载时间|停服更新补偿范围", text[heading.start():], maxsplit=1)[0]
    return text


def _cms_maintenance_text(article: _CNArticle) -> str:
    if not _is_hoyoverse_maintenance_title(article.title) and not re.search(
        r"预下载.*更新(?:通知|预告)", article.title
    ):
        return ""
    text = article.text
    if _EXCLUDED_NEWS.search(text[:400]) or _FOREIGN_SERVER.search(text[:400]) or not re.search(
        r"停服更新|更新维护|停服维护|维护时间|维护期间|更新开始时间", text[:1800]
    ):
        return ""
    return _trim_maintenance_patch_notes(text, article.title)


def _gachage_cards(panel: str) -> Iterator[str]:
    """Bound each card to its own closing div, including nested reward blocks."""
    start = depth = 0
    for token in re.finditer(r"</?div\b[^>]*>", panel, re.I):
        if depth:
            depth += -1 if token[0].startswith("</") else 1
            if not depth:
                yield panel[start:token.start()]
        elif opening := re.match(r'<div\b[^>]*class="card code-row\b', token[0]):
            start = token.start() + opening.end()
            depth = 1
    if depth:
        raise ValueError("Gachage 码卡片内容不完整")


def _extract_post_text(post: dict[str, Any]) -> str:
    parts: list[str] = []
    raw_content = str(post.get("content") or "").strip()
    if raw_content and raw_content not in {"zh-cn", "en-us"}:
        parts.append(html_to_text(raw_content))

    structured = post.get("structured_content")
    if isinstance(structured, str) and structured.strip().startswith("["):
        try:
            ops = json.loads(structured)
            buf: list[str] = []
            for op in ops:
                if isinstance(op, dict) and isinstance(op.get("insert"), str):
                    buf.append(op["insert"])
            st_text = "".join(buf).strip()
            if st_text:
                # userPost's 100-character excerpt can end in the middle of a
                # code. Prefer the structured body over a matching short prefix.
                excerpt = _compact_text("\n".join(parts))
                body = _compact_text(st_text)
                if body.startswith(excerpt):
                    return st_text
                if body not in excerpt:
                    parts.append(st_text)
        except ValueError:
            pass
    return "\n".join(p for p in parts if p).strip()


class HoYoLabRequests:
    """Keep one request in flight for this public host and stop on a rate limit."""

    def __init__(self, interval: float = 0.0):
        self.interval = interval
        self._lock = asyncio.Lock()
        self._next = 0.0
        self.blocked = False

    async def get(self, client: httpx.AsyncClient, url: str, params: dict) -> dict:
        async with self._lock:
            if self.blocked:
                raise ValueError("本轮已停止访问 HoYoLAB")
            clock = asyncio.get_running_loop().time
            delay = self._next - clock()
            if delay > 0:
                await asyncio.sleep(delay)
            self._next = clock() + self.interval
            try:
                return await request_json(
                    client, "GET", url, params=params, headers=HOYOLAB_HEADERS, max_retries=1,
                )
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code in (403, 429):
                    self.blocked = True
                    logger.info("HoYoLAB 本轮暂停访问：%s", format_http_error(exc))
                raise


class BaseHoyoverseAdapter(BaseGameAdapter):
    """Shared adapter for HoYoverse games (in-game announcements, Miyoushe, miyolive, HoYoLAB)."""

    game_id: ClassVar[str] = ""
    display_name: ClassVar[str] = ""

    ann_content_url: ClassVar[str] = ""
    ann_params: ClassVar[dict[str, str]] = {}
    official_site_url: ClassVar[str] = ""
    miyoushe_gids: ClassVar[str] = ""
    miyoushe_official_uid: ClassVar[str] = ""
    miyoushe_board_slug: ClassVar[str] = ""
    hoyolab_gids: ClassVar[str] = ""
    prydwen_codes_url: ClassVar[str] = ""
    cn_codes_url: ClassVar[str] = ""
    livestream_default_title: ClassVar[str] = "前瞻特别节目"

    def __init__(
        self,
        client: httpx.AsyncClient,
        llm: LLMParser | None,
        now: datetime,
    ) -> None:
        super().__init__(client, llm, now)
        self._miyoushe_news_cache: dict[int, list[dict[str, Any]]] = {}
        self._sem = asyncio.Semaphore(3)
        self._hoyolab_news: dict[int, list[dict[str, Any]]] = {}
        self.hoyolab = HoYoLabRequests()
        self._blocked_details: set[str] = set()
        self._cms_lock = asyncio.Lock()
        self._cms_articles: list[_CNArticle] | None = None
        self._cms_failed = False

    async def _load_cn_cms(self) -> list[_CNArticle]:
        host, app, channel, children = _CN_CMS[self.game_id]
        response = await request_json(
            self.client, "GET",
            f"https://{host}.mihoyo.com/content_v2_user/app/{app}/getContentList",
            params={
                "iChanId": channel, "iPageSize": 50 if self.game_id == "hsr" else 100,
                "iPage": 1, "sLangKey": "zh-cn",
                **({"iAppId": 43} if self.game_id == "genshin" else {}),
            },
            max_retries=0,
        )
        if not isinstance(response, dict) or response.get("retcode") != 0:
            raise ValueError("官网新闻接口未成功")
        rows = _news_list(response)
        path = "main/news/detail/" if self.game_id == "genshin" else "news/"
        valid = 0
        posts: list[_CNArticle] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            channels = row.get("sChanId")
            pid = str(row.get("iInfoId", ""))
            if (
                not re.fullmatch(r"[1-9]\d*", pid)
                or not isinstance(channels, list)
                or not children.intersection(map(str, channels))
                or row.get("sLangKey", "zh-cn") != "zh-cn"
                or not isinstance(row.get("sTitle"), str)
                or not isinstance(row.get("sContent"), str)
            ):
                continue
            published = parse_iso_to_cn(str(row.get("dtStartTime") or ""))
            title = html_to_text(row["sTitle"])
            if not published or not title or "\ufffd" in title or "\ufffd" in row["sContent"]:
                continue
            valid += 1
            if not timedelta(0) <= self.now - published <= timedelta(days=60):
                continue
            if _EXCLUDED_NEWS.search(title) or _FOREIGN_SERVER.search(title):
                continue
            text = strip_style_script_html(row["sContent"])
            if text:
                url = f"{self.official_site_url}{path}{pid}"
                posts.append(_CNArticle(title, text, url, published))
        if rows and not valid:
            raise ValueError("官网新闻没有可核实的国服条目")
        return sorted(posts, key=lambda p: p.published, reverse=True)

    async def _cn_cms(self) -> list[_CNArticle] | None:
        """Share a single attempt, including failures, between codes and maintenance."""
        async with self._cms_lock:
            if self._cms_articles is None and not self._cms_failed:
                try:
                    self._cms_articles = await self._load_cn_cms()
                except Exception as exc:
                    self._cms_failed = True
                    logger.info("[%s] 国服官网新闻已跳过：%s", self.game_id, format_http_error(exc))
            if self._cms_failed:
                self.note_issue("cn/官网新闻")
            return self._cms_articles

    async def _get_hoyolab_news(self, news_type: int) -> list[dict[str, Any]]:
        if news_type in self._hoyolab_news:
            return self._hoyolab_news[news_type]
        response = await self.hoyolab.get(
            self.client, HOYOLAB_NEWS_URL,
            {
                "gids": self.hoyolab_gids, "page_size": 50 if news_type == 3 else 20,
                "type": news_type,
            },
        )
        self._hoyolab_news[news_type] = _news_list(response)
        return self._hoyolab_news[news_type]

    async def _get_miyoushe_news(self, news_type: int) -> list[dict[str, Any]]:
        if news_type in self._miyoushe_news_cache:
            return self._miyoushe_news_cache[news_type]
        resp = await request_json(
            self.client,
            "GET",
            MIYOUSHE_NEWS_URL,
            params={
                "gids": self.miyoushe_gids,
                "page_size": "50" if news_type == 3 else "20",
                "type": str(news_type),
            },
            headers=MIYOUSHE_HEADERS,
        )
        items = _news_list(resp)
        self._miyoushe_news_cache[news_type] = items
        return items

    async def _collect_miyoushe_posts(self) -> list[dict[str, Any]]:
        """Collect recent CN official posts from userPost and painter getNewsList."""
        cutoff_ts = (self.now - timedelta(days=30)).timestamp()
        posts_by_id: dict[str, dict[str, Any]] = {}
        ok_calls = 0
        last_exc: Exception | None = None

        try:
            resp = await request_json(
                self.client,
                "GET",
                MIYOUSHE_USER_POST_URL,
                params={"uid": self.miyoushe_official_uid, "size": "20"},
                headers=MIYOUSHE_HEADERS,
            )
            rows = _news_list(resp)
            for item in rows:
                post = item.get("post") or {}
                pid = str(post.get("post_id", ""))
                created = float(post.get("created_at") or 0)
                if pid and (created == 0 or created >= cutoff_ts):
                    posts_by_id[pid] = post
            ok_calls += 1
        except Exception as exc:
            last_exc = exc
            self.note_issue("cn/米游社官号")
            logger.warning("[%s] 官号动态获取失败：%s", self.game_id, format_http_error(exc))

        for news_type in (1, 2, 3):
            try:
                items = await self._get_miyoushe_news(news_type)
                for item in items:
                    post = item.get("post") or {}
                    pid = str(post.get("post_id", ""))
                    created = float(post.get("created_at") or 0)
                    if pid and pid not in posts_by_id and (created == 0 or created >= cutoff_ts):
                        posts_by_id[pid] = post
                ok_calls += 1
            except Exception as exc:
                last_exc = exc
                self.note_issue(f"cn/米游社-{news_type}")
                logger.warning(
                    "[%s] 资讯 type=%d 获取失败：%s",
                    self.game_id,
                    news_type,
                    format_http_error(exc),
                )

        if ok_calls == 0:
            raise last_exc or RuntimeError("Miyoushe post list failed")

        return list(posts_by_id.values())

    async def _read_post_detail(
        self, p: dict[str, Any], *, international: bool
    ) -> tuple[str, str | None]:
        """Use list text as a fallback, including for HTTP 200 with an API error."""
        url = HOYOLAB_POST_FULL_URL if international else MIYOUSHE_POST_FULL_URL
        scope = "global/HoYoLAB-detail" if international else "cn/米游社详情"
        pid = str(p.get("post_id", ""))
        match = _ACT_ID_RE.search(json.dumps(p, ensure_ascii=False))
        act_id = match[1] if match else None
        async with self._sem:
            if url in self._blocked_details or (international and self.hoyolab.blocked):
                self.note_issue(scope)
                return _extract_post_text(p), act_id
            retcode = None
            try:
                if international:
                    full_resp = await self.hoyolab.get(self.client, url, {"post_id": pid})
                else:
                    full_resp = await request_json(
                        self.client, "GET", url, params={"post_id": pid}, headers=MIYOUSHE_HEADERS,
                    )
                retcode = full_resp.get("retcode", 0)
                if retcode != 0:
                    raise ValueError(f"retcode={retcode}")
                full_post = ((full_resp.get("data") or {}).get("post") or {}).get("post")
                if not isinstance(full_post, dict) or not full_post:
                    raise ValueError("详情未返回帖子")
                if full_post.get("post_id") and str(full_post["post_id"]) != pid:
                    raise ValueError("详情与列表的帖子编号不符")
                if not international and not act_id:
                    if found := _ACT_ID_RE.search(json.dumps(full_resp, ensure_ascii=False)):
                        act_id = found[1]
                return _extract_post_text(full_post) or _extract_post_text(p), act_id
            except Exception as exc:
                self.note_issue(scope)
                if international and self.hoyolab.blocked:
                    return _extract_post_text(p), act_id
                reason = format_http_error(exc)
                if (
                    is_http_status(exc, 403) or is_http_status(exc, 429)
                    or retcode in (1034, "1034")
                ):
                    if url not in self._blocked_details:
                        logger.info("[%s] %s 已跳过：%s", self.game_id, scope, reason)
                    self._blocked_details.add(url)
                else:
                    logger.warning("[%s] %s %s：%s", self.game_id, scope, pid, reason)
                return _extract_post_text(p), act_id

    async def _fetch_miyoushe_post_detail(
        self, p: dict[str, Any]
    ) -> tuple[str, str, str, str, str | None]:
        pid = str(p.get("post_id", ""))
        subj = str(p.get("subject", ""))
        text, found_act_id = await self._read_post_detail(p, international=False)
        url = MIYOUSHE_POST_WEB_URL.format(slug=self.miyoushe_board_slug, pid=pid)
        return pid, subj, text, url, found_act_id

    async def _miyoushe_details(
        self, posts: list[dict[str, Any]]
    ) -> list[tuple[str, str, str, str, str | None]]:
        if not posts:
            return []
        # An initial 1034/403 applies to the endpoint. Check one post before
        # starting concurrent reads so the others fall back to their list text.
        first = await self._fetch_miyoushe_post_detail(posts[0])
        others = await asyncio.gather(
            *(self._fetch_miyoushe_post_detail(p) for p in posts[1:])
        )
        return [first, *others]

    async def _fetch_hoyolab_post_detail(self, p: dict[str, Any]) -> tuple[str, str, str]:
        text, _ = await self._read_post_detail(p, international=True)
        return str(p.get("post_id", "")), str(p.get("subject", "")), text

    def _community_panel(
        self, page: str, region: str
    ) -> tuple[list[tuple[str, str, datetime | None]], set[str]]:
        section = re.search(
            rf'<section\b[^>]*data-panel="{re.escape(region)}"[^>]*>(.*?)</section>', page, re.S
        )
        if not section:
            raise ValueError(f"Gachage {region}分区缺失")
        checked = re.search(r"最近核实[：:]\s*(\d{4}-\d{2}-\d{2})", html_to_text(section[1]))
        verified = parse_iso_to_cn(checked[1]) if checked else None
        if not verified or not timedelta(0) <= self.now - verified < timedelta(days=30):
            raise ValueError(f"Gachage {region}清单检查日期缺失或过旧")

        cards = list(_gachage_cards(section[1]))
        if not cards:
            raise ValueError(f"Gachage {region}码清单缺失")
        results: list[tuple[str, str, datetime | None]] = []
        expired: set[str] = set()
        for card in cards:
            row = re.match(
                r'([^"]*)"\s+data-code-row="([^"]+)"\s+data-expires(?:="([^"]*)")?>', card
            )
            rewards = re.search(r'<div class="rewards">(.*?)</div>', card, re.S)
            if not row or not rewards or not is_valid_redeem_code(row[2]):
                raise ValueError(f"Gachage {region}码字段缺失")
            code = row[2].strip().upper()
            expiry = parse_iso_to_cn(row[3])
            if row[3] and not expiry:
                raise ValueError(f"Gachage {region}码日期异常")
            if (
                "is-expired" in row[1].split()
                or re.search(r'class="[^"]*expired-tag"(?![^>]*\bhidden\b)', card)
                or (expiry and expiry <= self.now)
            ):
                expired.add(code)
                continue
            if re.search(r"unverified|待核实|仅限|限量|国际服专属", card):
                continue
            if expiry or re.search("长期码|全服通用", card):
                results.append((code, html_to_text(rewards[1]), expiry))
        return results, expired

    async def _cn_community_codes(self) -> list[RedeemCode]:
        """Only import CN rows. The international panel can cross-check the primary."""
        page = await request_text(self.client, "GET", self.cn_codes_url)
        if 'data-panel="国际服"' in page:
            try:
                current, conflicts = self._community_panel(page, "国际服")
                self.cross_check_listing(
                    self.prydwen_codes_url, "global", (code for code, _, _ in current), conflicts,
                )
            except ValueError as exc:
                self.note_issue("global/Gachage")
                logger.info("[%s] 国际服交叉核验已跳过：%s", self.game_id, exc)

        rows, expired = self._community_panel(page, "国服")
        listing = [
            RedeemCode(
                code=code, server="cn", game_id=self.game_id, expire_at=expiry,
                rewards=rewards, source_url=self.cn_codes_url,
                source_title="Gachage · 国服清单（社区）",
                first_seen_at=self.now, updated_at=self.now,
            )
            for code, rewards, expiry in rows
        ]
        self.record_expired(expired, "cn")
        return listing

    async def _global_supplement(self) -> list[RedeemCode] | None:
        return None

    async def fetch_codes(self) -> list[RedeemCode]:
        self.reset_authoritative_code_scopes()
        codes_by_key: dict[str, RedeemCode] = {}
        source_success = 0
        last_exc: Exception | None = None
        articles = await self._cn_cms()
        deadlines = _program_deadlines(articles or [])

        def deadline_for(title: str) -> list[str]:
            hint = deadlines.get(_program_version(title) or "")
            return [hint] if hint else []

        # Source 1 (CN): Miyoushe posts + miyolive structured endpoint
        try:
            posts = await self._collect_miyoushe_posts()
            candidates = [p for p in posts if _code_candidate(str(p.get("subject", "")))]
            candidates.sort(key=lambda p: _post_priority(str(p.get("subject") or "")))
            candidates = candidates[:10]
            published = {str(p.get("post_id")): _published(p, self.now) for p in candidates}
            # A game news category alone does not establish the issuing account.
            official_ids = {
                str(p.get("post_id")) for p in candidates
                if str(p.get("uid") or "") == self.miyoushe_official_uid
            }

            detail_results = await self._miyoushe_details(candidates)
            fetched_posts: list[tuple[str, str, str, str]] = []
            act_id: str | None = None
            act_title = ""
            for pid, subj, text, url, hit_act_id in detail_results:
                if act_id is None and hit_act_id is not None:
                    act_id = hit_act_id
                    act_title = subj
                fetched_posts.append((pid, subj, text, url))

            # 1a: Structured miyolive livestream codes if act_id discovered
            if act_id:
                try:
                    idx = await request_json(
                        self.client,
                        "GET",
                        MIYOLIVE_INDEX_URL,
                        headers={"x-rpc-act_id": act_id},
                    )
                    live = (idx.get("data") or {}).get("live") or {}
                    code_ver = live.get("code_ver")
                    live_title = str(
                        live.get("title") or act_title or self.livestream_default_title
                    )
                    if code_ver:
                        rc = await request_json(
                            self.client,
                            "GET",
                            MIYOLIVE_REFRESH_URL,
                            params={"version": code_ver, "time": str(int(self.now.timestamp()))},
                            headers={"x-rpc-act_id": act_id},
                        )
                        code_list = (rc.get("data") or {}).get("code_list") or []
                        structured: list[tuple[str, str, None]] = []
                        for entry in code_list:
                            c = str(entry.get("code") or "").strip().upper()
                            if not c:
                                continue
                            rewards = html_to_text(str(entry.get("title") or ""))
                            structured.append((c, rewards, None))

                        if structured:
                            live_end = parse_iso_to_cn(live.get("end"))
                            parsed = await self.build_codes_from_text(
                                title=live_title,
                                text="",
                                source_url=MIYOLIVE_WEB_URL.format(act_id=act_id),
                                server="cn",
                                channel="前瞻直播",
                                extra_expiry_texts=deadline_for(live_title) + [
                                    t for _, subject, t, _ in fetched_posts
                                    if _same_program(live_title, subject)
                                ],
                                structured_codes=structured,
                            )
                            for item in parsed:
                                if (live_end and self.now - live_end > timedelta(days=2)
                                        and item.expire_at is None):
                                    item.tags.append("往期")
                                codes_by_key.setdefault(item.code, item)
                except Exception as exc:
                    self.note_issue("cn/miyolive")
                    logger.warning(
                        "[%s] miyolive 直播兑换码接口失败（act_id=%s）：%s",
                        self.game_id,
                        act_id,
                        format_http_error(exc),
                    )

            # 1b: Regex + 4-layer extraction on CN posts
            for idx, (pid, subj, text, url) in enumerate(fetched_posts):
                others = deadline_for(subj) + [
                    t for j, (_, other, t, _) in enumerate(fetched_posts)
                    if j != idx and _same_program(subj, other)
                ]
                parsed = await self.build_codes_from_text(
                    title=subj,
                    text=text,
                    source_url=url,
                    server="cn",
                    extra_expiry_texts=others,
                    published_at=published.get(pid),
                    official_post=pid in official_ids,
                )
                for item in parsed:
                    codes_by_key.setdefault(item.code, item)
            source_success += 1
        except Exception as exc:
            last_exc = exc
            self.note_issue("cn/米游社")
            logger.warning("[%s] 国服兑换码抓取失败：%s", self.game_id, format_http_error(exc))

        # Mainland website articles are independent of Miyoushe detail availability.
        if articles is not None:
            cms_ok = True
            for article in articles:
                text = _cms_code_text(article)
                tokens = _cms_codes(text)
                if not tokens:
                    continue
                try:
                    parsed = await self.build_codes_from_text(
                        title=article.title, text=text, source_url=article.url,
                        channel="前瞻直播" if _program_version(article.title) else "",
                        structured_codes=tokens, extra_expiry_texts=deadline_for(article.title),
                        published_at=article.published,
                        official_post=True,
                    )
                except Exception as exc:
                    cms_ok = False
                    last_exc = exc
                    self.note_issue("cn/官网兑换码")
                    logger.warning(
                        "[%s] 官网兑换码解析失败：%s", self.game_id, format_http_error(exc)
                    )
                    continue
                for item in parsed:
                    if item.expire_at is None and (
                        "往期" in item.tags or re.search("有效期|失效|过期", text)
                    ):
                        continue
                    existing = codes_by_key.setdefault(item.code, item)
                    if (
                        existing.expire_at is None and item.expire_at
                        and _same_program(existing.source_title, article.title)
                    ):
                        codes_by_key[item.code] = self.fill_code_deadline(existing, item)
            if cms_ok or codes_by_key:
                source_success += 1

        # Source 2 (Global): HoYoLAB news list
        try:
            cutoff_ts = (self.now - timedelta(days=30)).timestamp()
            gl_posts: dict[str, dict[str, Any]] = {}
            gl_ok = 0
            gl_exc: Exception | None = None
            for news_type in (1, 2, 3):
                try:
                    items = await self._get_hoyolab_news(news_type)
                    for item in items:
                        post = item.get("post") or {}
                        pid = str(post.get("post_id", ""))
                        created = float(post.get("created_at") or 0)
                        subj = str(post.get("subject", ""))
                        if (
                            pid
                            and (created == 0 or created >= cutoff_ts)
                            and _code_candidate(subj)
                        ):
                            gl_posts[pid] = post
                    gl_ok += 1
                except Exception as exc:
                    gl_exc = exc
                    self.note_issue(f"global/HoYoLAB-{news_type}")
                    if self.hoyolab.blocked:
                        logger.debug(
                            "[%s] HoYoLAB 资讯 type=%d 受限，跳过其余分类：%s",
                            self.game_id,
                            news_type,
                            format_http_error(exc),
                        )
                        break
                    logger.warning(
                        "[%s] HoYoLAB 资讯 type=%d 获取失败：%s",
                        self.game_id,
                        news_type,
                        format_http_error(exc),
                    )

            if gl_ok == 0:
                raise gl_exc or RuntimeError("HoYoLAB news list failed")
            gl_fetched = await asyncio.gather(
                *(self._fetch_hoyolab_post_detail(p) for p in sorted(
                    gl_posts.values(), key=lambda p: _post_priority(str(p.get("subject") or ""))
                )[:8])
            )
            for idx, (pid, subj, text) in enumerate(gl_fetched):
                others = [
                    t for j, (_, other, t) in enumerate(gl_fetched)
                    if j != idx and _same_program(subj, other)
                ]
                parsed = await self.build_codes_from_text(
                    title=subj,
                    text=text,
                    source_url=HOYOLAB_POST_WEB_URL.format(pid=pid),
                    server="global",
                    extra_expiry_texts=others,
                    published_at=_published(gl_posts[pid], self.now),
                )
                for item in parsed:
                    codes_by_key.setdefault(f"global:{item.code}", item)
            source_success += 1
        except Exception as exc:
            last_exc = exc
            self.note_issue("global/HoYoLAB")
            if not self.hoyolab.blocked:
                logger.warning(
                    "[%s] HoYoLAB 国际服兑换码抓取失败：%s",
                    self.game_id,
                    format_http_error(exc),
                )

        # Source 3 (Global supplement): Prydwen codes page (official HoYoLAB takes priority)
        if self.prydwen_codes_url:
            try:
                parsed_pw, pw_expired = await fetch_prydwen_codes(
                    self.client, self.prydwen_codes_url, now=self.now
                )
                listing = []
                for code, reward, channel, tags, expire_at, card_text in parsed_pw:
                    built = await self.build_codes_from_text(
                        title=f"Prydwen {self.display_name} Codes",
                        text=card_text,
                        source_url=self.prydwen_codes_url,
                        server="global",
                        channel=channel,
                        tags=tags,
                        structured_codes=[(code, reward, expire_at)],
                    )
                    listing.extend(built)
                self.mark_authoritative_code_scope(self.prydwen_codes_url, "global", codes=listing)
                self.record_expired(pw_expired, "global")
                for item in listing:
                    key = f"global:{item.code}"
                    existing = codes_by_key.get(key)
                    codes_by_key[key] = (
                        self.fill_code_deadline(existing, item) if existing else item
                    )
                source_success += 1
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
                    logger.warning(
                        "[%s] Prydwen 国际服兑换码抓取失败：%s",
                        self.game_id,
                        summary,
                    )

        if self.cn_codes_url:
            try:
                additional = await self._cn_community_codes()
                for item in additional:
                    codes_by_key.setdefault(item.code, item)
                self.mark_authoritative_code_scope(self.cn_codes_url, "cn", codes=additional)
                source_success += 1
            except Exception as exc:
                last_exc = exc
                self.note_issue("cn/Gachage")
                logger.info("[%s] 国服补充源跳过：%s", self.game_id, format_http_error(exc))

        try:
            supplement = await self._global_supplement()
            if supplement is not None:
                for item in supplement:
                    if (item.code, "global") not in self.expired_code_keys:
                        codes_by_key.setdefault(f"global:{item.code}", item)
                source_success += 1
        except Exception as exc:
            last_exc = exc
            _gachafeed.note_failure(self, exc)

        if source_success == 0:
            raise RuntimeError(
                f"[{self.game_id}] 所有兑换码数据源均抓取失败：{last_exc}"
            ) from last_exc

        deduped: dict[tuple[str, str], RedeemCode] = {}
        for item in codes_by_key.values():
            deduped.setdefault((item.code, item.server), item)
        return list(deduped.values())

    def _add_cn_maintenance(
        self, results: dict[str, MaintenanceInfo], info: MaintenanceInfo
    ) -> None:
        key = info.start_time.isoformat()
        existing = results.get(key)
        if existing is None:
            results[key] = info
            return
        updates: dict[str, Any] = {}
        if existing.source_url == self.official_site_url and info.source_url:
            updates["source_url"] = info.source_url
        if not existing.version and info.version:
            updates["version"] = info.version
        if not existing.compensation and info.compensation:
            updates["compensation"] = info.compensation
        if existing.end_time_estimated and info.end_time and not info.end_time_estimated:
            updates.update(end_time=info.end_time, end_time_estimated=False, status=info.status)
        if updates:
            results[key] = existing.model_copy(update=updates)

    async def fetch_maintenance(self) -> list[MaintenanceInfo]:
        results_by_key: dict[str, MaintenanceInfo] = {}
        source_success = 0
        last_exc: Exception | None = None

        # Source 1: In-game announcement API (primary)
        try:
            resp = await request_json(
                self.client,
                "GET",
                self.ann_content_url,
                params=self.ann_params,
            )
            ann_list = _news_list(resp)
            for ann in ann_list:
                title = html_to_text(str(ann.get("title", "")))
                text = html_to_text(str(ann.get("content", "")))
                if _EXCLUDED_NEWS.search(title):
                    continue
                if not (_is_hoyoverse_maintenance_title(title) or "更新开始时间" in text):
                    continue
                info = await self.build_maintenance_from_text(
                    title=title,
                    text=_trim_maintenance_patch_notes(text, title),
                    source_url=self.official_site_url,
                )
                if info is not None:
                    self._add_cn_maintenance(results_by_key, info)
            source_success += 1
        except Exception as exc:
            last_exc = exc
            self.note_issue("cn/游戏内公告")
            logger.warning("[%s] 公告接口维护抓取失败：%s", self.game_id, format_http_error(exc))

        # Source 2: Miyoushe type=1 official announcements (backup / newer preview / exact URL)
        try:
            cutoff_ts = (self.now - timedelta(days=60)).timestamp()
            items = await self._get_miyoushe_news(1)
            maint_posts: list[dict[str, Any]] = []
            for item in items:
                post = item.get("post") or {}
                subj = str(post.get("subject", ""))
                created = float(post.get("created_at") or 0)
                if created and created < cutoff_ts:
                    continue
                if not post.get("post_id") or not _is_hoyoverse_maintenance_title(subj):
                    continue
                # The CN game API has the full content. The matching public list
                # already supplies a direct link even when details are restricted.
                version = extract_version(subj)
                existing = next((
                    m for m in results_by_key.values() if m.server == "cn" and version
                    and m.version == version and _compact_text(m.title) == _compact_text(subj)
                ), None)
                if existing:
                    if existing.source_url == self.official_site_url:
                        link = MIYOUSHE_POST_WEB_URL.format(
                            slug=self.miyoushe_board_slug, pid=post["post_id"]
                        )
                        key = existing.start_time.isoformat()
                        results_by_key[key] = existing.model_copy(update={"source_url": link})
                    if existing.compensation and not existing.end_time_estimated:
                        continue
                maint_posts.append(post)
                if len(maint_posts) >= 3:
                    break

            details = await self._miyoushe_details(maint_posts)
            for _pid, subj, text, url, _ in details:
                info = await self.build_maintenance_from_text(
                    title=subj,
                    text=_trim_maintenance_patch_notes(text, subj),
                    source_url=url,
                )
                if info is not None:
                    self._add_cn_maintenance(results_by_key, info)
            source_success += 1
        except Exception as exc:
            last_exc = exc
            self.note_issue("cn/米游社")
            logger.warning("[%s] 米游社维护抓取失败：%s", self.game_id, format_http_error(exc))

        articles = await self._cn_cms()
        if articles is not None:
            cms_ok = True
            for article in articles:
                text = _cms_maintenance_text(article)
                if not text:
                    continue
                try:
                    info = await self.build_maintenance_from_text(
                        title=article.title, text=text, source_url=article.url,
                    )
                except Exception as exc:
                    cms_ok = False
                    last_exc = exc
                    self.note_issue("cn/官网维护")
                    logger.warning(
                        "[%s] 官网维护解析失败：%s", self.game_id, format_http_error(exc)
                    )
                    continue
                if info is not None:
                    self._add_cn_maintenance(results_by_key, info)
            if cms_ok or results_by_key:
                source_success += 1

        # HoYoLAB's zh-cn feed is localized international content. A CN announcement
        # with the same version or time must never overwrite these rows.
        try:
            items = await self._get_hoyolab_news(1)
            cutoff = (self.now - timedelta(days=60)).timestamp()
            posts = [item.get("post") or {} for item in items]
            eligible = [
                p for p in posts if p.get("post_id")
                and (not p.get("created_at") or float(p["created_at"]) >= cutoff)
                and _is_hoyoverse_maintenance_title(str(p.get("subject", "")))
            ]
            details = await asyncio.gather(
                *(self._fetch_hoyolab_post_detail(p) for p in eligible[:4])
            )
            for pid, title, text in details:
                if not re.search(r"更新维护|停服|维护时间|更新开始时间|维护期间", text[:1800]):
                    continue
                info = await self.build_maintenance_from_text(
                    title=title, text=_trim_maintenance_patch_notes(text, title),
                    source_url=HOYOLAB_POST_WEB_URL.format(pid=pid), server="global",
                )
                if info:
                    key = "global:" + info.start_time.isoformat()
                    results_by_key.setdefault(key, info)
            source_success += 1
        except Exception as exc:
            last_exc = exc
            self.note_issue("global/HoYoLAB")
            if not self.hoyolab.blocked:
                logger.warning(
                    "[%s] HoYoLAB 维护读取失败：%s", self.game_id, format_http_error(exc)
                )

        if source_success == 0:
            raise RuntimeError(
                f"[{self.game_id}] 所有维护公告数据源均抓取失败：{last_exc}"
            ) from last_exc

        return list(results_by_key.values())
