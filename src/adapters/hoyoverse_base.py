from __future__ import annotations

import asyncio
import re
import unicodedata
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, ClassVar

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
from ..models import MaintenanceInfo, RedeemCode
from . import _bwiki, _gachafeed, _gachage, _hoyo_global, _hsr_preview, _miyolive, _taptap
from ._miyolive import Article as _CNArticle
from ._miyolive import program_version as _program_version
from ._web_utils import (
    extract_ali213_cn_scoped_text,
    fetch_prydwen_codes,
    is_single_use_code_line,
    is_valid_promo_code,
    parse_iso_to_cn,
    request_text,
    strip_style_script_html,
)
from .base import BaseGameAdapter, PreviewCutoff

if TYPE_CHECKING:
    from ..llm_parser import LLMParser

MIYOUSHE_NEWS_URL = "https://bbs-api.miyoushe.com/painter/wapi/getNewsList"
MIYOUSHE_USER_POST_URL = "https://bbs-api.miyoushe.com/post/wapi/userPost"
MIYOUSHE_POST_FULL_URL = "https://bbs-api.miyoushe.com/post/wapi/getPostFull"
MIYOUSHE_POST_WEB_URL = "https://www.miyoushe.com/{slug}/article/{pid}"
MIYOUSHE_HEADERS = _miyolive.HEADERS

MIYOLIVE_INDEX_URL = _miyolive.INDEX
MIYOLIVE_REFRESH_URL = _miyolive.REFRESH
MIYOLIVE_WEB_URL = _miyolive.WEB

HOYOLAB_NEWS_URL = "https://bbs-api-os.hoyolab.com/community/post/wapi/getNewsList"
HOYOLAB_POST_FULL_URL = "https://bbs-api-os.hoyolab.com/community/post/wapi/getPostFull"
HOYOLAB_POST_WEB_URL = "https://www.hoyolab.com/article/{pid}"
HOYOLAB_HEADERS = {
    "x-rpc-language": "zh-cn",
    "Referer": "https://www.hoyolab.com/",
    "Origin": "https://www.hoyolab.com",
}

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


_PROGRAM_APPS = {"hsr": "224267", "zzz": "234493"}


def _cms_code_text(article: _CNArticle) -> str:
    text = article.text
    if not re.search(r"兑换码|礼包码|福利码|直播码", text):
        return ""
    context = f"{article.title}\n{text}"
    if is_single_use_code_line(context) or re.search(
        r"限量|数量有限|先到先得|签到互动|听歌|随机生成|个人专属|完成任务后领取|"
        r"(?:抽奖|私信|中奖)(?:专属|福利|活动)?(?:兑换码|礼包码)", context
    ):
        return ""
    scoped = extract_ali213_cn_scoped_text(article.title, text, require_explicit_cn=False)
    # A registration or event window is not a code redemption window.
    return re.sub(
        r"(?:活动|报名|投稿|预约)(?:时间|有效期|截止|截至)[^。\n;]*?(?=兑换码|[。\n;]|$)",
        "", scoped,
    )


def _program_deadlines(posts: list[_CNArticle]) -> dict[str, dict[datetime, str]]:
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
    return dates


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
    try:
        return datetime.fromtimestamp(float(created), tz=now.tzinfo) if created else None
    except (OverflowError, OSError, ValueError, TypeError):
        return None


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


_gachage_cards = _gachage.iter_cards


def _extract_post_text(post: dict[str, Any]) -> str:
    parts: list[str] = []
    raw_content = str(post.get("content") or "").strip()
    if raw_content and raw_content not in {"zh-cn", "en-us"}:
        parts.append(html_to_text(raw_content))

    st_text = _miyolive.structured_body(post)
    if st_text:
        # A short excerpt can end mid-token or predate a correction.
        excerpt = _compact_text("\n".join(parts))
        body = _compact_text(st_text)
        if body.startswith(excerpt) or (
            body not in excerpt and "兑换码" in st_text
            and _program_version(str(post.get("subject") or ""))
        ):
            return st_text
        if body not in excerpt:
            parts.append(st_text)
    return "\n".join(p for p in parts if p).strip()


def _repeats_truncated_recap(original: dict, detail: dict) -> bool:
    """A repeated list excerpt cannot establish where its last code ends."""
    excerpt = original.get("content")
    if (
        not isinstance(excerpt, str) or not excerpt or detail.get("content") != excerpt
        or _miyolive.structured_body(detail)
        or not _miyolive.is_recap(str(original.get("subject") or ""))
    ):
        return False
    body = _miyolive.structured_body(original)
    if not body:
        # Even a successful detail response may just echo the list. A separate
        # dated article establishes a time but cannot validate a partial token.
        text = html_to_text(excerpt)
        return any(text.upper().endswith(code) for code, _, _ in _miyolive.recap_codes(text))
    full = " ".join(unicodedata.normalize("NFKC", body).split())
    short = " ".join(html_to_text(excerpt).split())
    if not short or not full.startswith(short):
        return False
    codes = {code for code, _, _ in _miyolive.recap_codes(body)}
    return any(
        token.start() < len(short) < token.end() and token[0].upper() in codes
        for token in re.finditer(r"[A-Za-z0-9]+|[\u4e00-\u9fff]+", full)
    )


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

    @classmethod
    def is_primary_preview(cls, row: RedeemCode) -> bool:
        return (
            cls.game_id in _PROGRAM_APPS and row.server == "cn"
            and bool(_program_version(row.source_title))
            and row.source_url.startswith((
                f"https://www.miyoushe.com/{cls.miyoushe_board_slug}/article/",
                cls.official_site_url, MIYOLIVE_WEB_URL.partition("{")[0],
            ))
        )

    @classmethod
    def keep_primary_deadline(cls, previous: RedeemCode, incoming: RedeemCode) -> bool:
        # Gachage has no evidence of a new issue. A new official post still wins.
        return incoming.source_url == cls.cn_codes_url and cls.is_primary_preview(previous)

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
        self._program_blocked = False
        self._publisher_posts: set[str] = set()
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
            links = frozenset()
            if self.game_id in _PROGRAM_APPS and _program_version(title):
                links = _miyolive.post_activities({"content": row["sContent"]}, self.game_id)
            if text or links:
                url = f"{self.official_site_url}{path}{pid}"
                posts.append(_CNArticle(title, text, url, published, links))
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

    def _matching_publisher_copy(self, item: dict, original: dict) -> bool:
        """Verify that both representations belong to the same official post."""
        post = item["post"]
        status, user = post.get("post_status", {}), item.get("user", {})
        title = str(post.get("subject") or "")
        return (
            self._cn_identity_matches(post)
            and str(post.get("post_id")) == str(original.get("post_id"))
            and str(post.get("uid")) == self.miyoushe_official_uid
            and str(post.get("game_id")) == self.miyoushe_gids
            and isinstance(user, dict)
            and str(user.get("uid", self.miyoushe_official_uid)) == self.miyoushe_official_uid
            and isinstance(status, dict) and status.get("is_official", True) is True
            and status.get("post_status", 0) == 0
            and bool(_program_version(title))
            and _compact_text(title) == _compact_text(str(original.get("subject") or ""))
            and bool(post.get("created_at"))
            and _published(post, self.now) == _published(original, self.now)
        )

    async def _collect_miyoushe_posts(
        self,
    ) -> tuple[list[dict[str, Any]], dict[str, frozenset[str]]]:
        """Collect recent CN official posts from userPost and painter getNewsList."""
        cutoff_ts = (self.now - timedelta(days=30)).timestamp()
        posts_by_id: dict[str, dict[str, Any]] = {}
        extra_links: dict[str, frozenset[str]] = {}
        self._publisher_posts.clear()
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
                    self._publisher_posts.add(pid)
            ok_calls += 1
        except Exception as exc:
            last_exc = exc
            if is_http_status(exc, 403) or is_http_status(exc, 429):
                self._program_blocked = True
            self.note_issue("cn/米游社官号")
            logger.warning("[%s] 官号动态获取失败：%s", self.game_id, format_http_error(exc))

        for news_type in (1, 2, 3):
            try:
                items = await self._get_miyoushe_news(news_type)
                for item in items:
                    post = item.get("post") or {}
                    pid = str(post.get("post_id", ""))
                    created = float(post.get("created_at") or 0)
                    if not pid or (created and created < cutoff_ts):
                        continue
                    previous = posts_by_id.get(pid)
                    if previous is None:
                        posts_by_id[pid] = post
                    elif (
                        self.game_id in _PROGRAM_APPS
                        and self._matching_publisher_copy(item, previous)
                    ):
                        # Keep the original publisher body and fetch details only once.
                        extra_links[pid] = extra_links.get(pid, frozenset()) | (
                            _miyolive.post_activities(post, self.game_id, legacy=True)
                        )
                ok_calls += 1
            except Exception as exc:
                last_exc = exc
                if is_http_status(exc, 403) or is_http_status(exc, 429):
                    self._program_blocked = True
                self.note_issue(f"cn/米游社-{news_type}")
                logger.warning(
                    "[%s] 资讯 type=%d 获取失败：%s",
                    self.game_id,
                    news_type,
                    format_http_error(exc),
                )

        if ok_calls == 0:
            raise last_exc or RuntimeError("Miyoushe post list failed")

        return list(posts_by_id.values()), extra_links

    async def _read_post_detail(
        self, p: dict[str, Any], *, international: bool
    ) -> tuple[str, frozenset[str]]:
        """Use list text as a fallback, including for HTTP 200 with an API error."""
        url = HOYOLAB_POST_FULL_URL if international else MIYOUSHE_POST_FULL_URL
        scope = "global/HoYoLAB-detail" if international else "cn/米游社详情"
        pid = str(p.get("post_id", ""))
        live_ids = frozenset() if international else _miyolive.post_activities(
            p, self.game_id, legacy=True,
        )
        fallback = _extract_post_text(p)
        if (
            not international and self.game_id in _PROGRAM_APPS
            and _miyolive.is_recap(str(p.get("subject") or ""))
        ):
            # List excerpts can stop in the middle of the second code. Keep
            # complete deadline-only lines, never take a token from an excerpt.
            fallback = _miyolive.structured_body(p) or "\n".join(
                line for line in fallback.splitlines()
                if re.search(r"兑换码将于[^。\n]{1,48}(?:失效|过期)", line)
                and not re.search(r"[a-zA-Z0-9]{6,}", line)
            )
        async with self._sem:
            if url in self._blocked_details or (international and self.hoyolab.blocked):
                self.note_issue(scope)
                return fallback, live_ids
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
                if not international:
                    if self.game_id in _PROGRAM_APPS and not self._cn_identity_matches(full_post):
                        raise ValueError("详情与游戏或官方账号不符")
                    if (
                        str(full_post.get("post_id")) == pid
                        and str(full_post.get("uid")) == self.miyoushe_official_uid
                        and str(full_post.get("game_id")) == self.miyoushe_gids
                    ):
                        if _program_version(str(p.get("subject") or "")) != _program_version(
                            str(full_post.get("subject") or "")
                        ):
                            raise ValueError("前瞻详情与列表的版本不符")
                        self._publisher_posts.add(pid)
                    live_ids |= _miyolive.post_activities(full_post, self.game_id, legacy=True)
                    if self.game_id in _PROGRAM_APPS and _repeats_truncated_recap(p, full_post):
                        if _miyolive.structured_body(p) and not (
                            str(p.get("uid")) == self.miyoushe_official_uid
                            and str(p.get("game_id")) == self.miyoushe_gids
                            and self._matching_publisher_copy(full_resp["data"]["post"], p)
                        ):
                            return "", live_ids
                        return fallback, live_ids
                return _extract_post_text(full_post) or fallback, live_ids
            except Exception as exc:
                self.note_issue(scope)
                if international and self.hoyolab.blocked:
                    return fallback, live_ids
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
                return fallback, live_ids

    def _cn_identity_matches(self, post: dict[str, Any]) -> bool:
        # The news index uses 0 for both fields. Never override a known mismatch.
        uid = str(post.get("uid") or "0")
        game = str(post.get("game_id") or "0")
        return (
            uid in ("0", self.miyoushe_official_uid)
            and game in ("0", self.miyoushe_gids) and not post.get("is_deleted")
        )

    async def _fetch_miyoushe_post_detail(
        self, p: dict[str, Any]
    ) -> tuple[str, str, str, str, frozenset[str]]:
        pid = str(p.get("post_id", ""))
        subj = str(p.get("subject", ""))
        text, live_ids = await self._read_post_detail(p, international=False)
        url = MIYOUSHE_POST_WEB_URL.format(slug=self.miyoushe_board_slug, pid=pid)
        return pid, subj, text, url, live_ids

    async def _miyoushe_details(
        self, posts: list[dict[str, Any]]
    ) -> list[tuple[str, str, str, str, frozenset[str]]]:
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
        self, page: str, region: str,
    ) -> tuple[list[tuple[str, str, datetime | None]], set[str]]:
        panel = _gachage.inspect_panel(page, region, self.now)
        if not panel.fresh(self.now):
            raise ValueError(f"Gachage {region}清单检查日期缺失或过旧")
        return panel.listed, panel.expired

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

    def _program_issue(self, source: str, exc: Exception) -> None:
        self.note_issue(f"cn/{source}")
        if source.startswith("米游社") and (
            isinstance(exc, _miyolive.Restricted)
            or is_http_status(exc, 403) or is_http_status(exc, 429)
        ):
            self._program_blocked = True
        logger.info("[%s] %s 已跳过：%s", self.game_id, source, format_http_error(exc))

    async def _live_codes(
        self, key: str, version: str, *, deadline: datetime | None = None,
        related: list[str] | None = None,
    ) -> list[RedeemCode]:
        try:
            live = await _miyolive.read_live(
                self.client, self.game_id, key, version, self.now, discovered=related is None,
            )
            if not live or not live.codes:
                return []
            rows = await self.build_codes_from_text(
                title=live.title, text="", source_url=MIYOLIVE_WEB_URL.format(act_id=key),
                server="cn", channel="前瞻直播", published_at=live.start,
                extra_expiry_texts=related or (),
                structured_codes=[(code, reward, deadline) for code, reward, _ in live.codes],
            )
            for item in rows:
                if not item.expire_at and live.end and self.now - live.end > timedelta(days=2):
                    item.tags.append("往期")
            return rows
        except Exception as exc:
            self._program_issue("miyolive", exc)
            return []

    def _apply_program_dates(
        self, codes: dict[str, RedeemCode], deadlines: dict[str, dict[datetime, str]],
    ) -> None:
        """Reconcile only same-version CN rows, before any community inventories."""
        for key, row in list(codes.items()):
            dates = deadlines.get(_program_version(row.source_title) or "")
            if not dates or row.server != "cn":
                continue
            if len(dates) > 1:
                self.note_issue("cn/前瞻期限不一")
                del codes[key]
            elif row.expire_at is None:
                deadline = next(iter(dates))
                codes[key] = row.model_copy(update={
                    "expire_at": deadline, "status": "active" if deadline > self.now else "expired",
                })

    async def _recover_program(
        self, articles: list[_CNArticle], codes: dict[str, RedeemCode],
        *, lists_available: bool,
    ) -> tuple[list[RedeemCode], datetime | None]:
        """Return publisher rows and the deadline reserved for official reveals."""
        recent = [a for a in articles if _miyolive.recent_program(a, self.now)]
        direct = any(
            a.live_ids and a.url.startswith("https://www.miyoushe.com/") for a in recent
        )
        teasers = [
            (version, a) for a in articles
            if (version := _miyolive.announced_program(a, self.now))
        ]
        if not recent and not teasers and lists_available:
            return [], None
        deadlines = _program_deadlines(recent)
        self._apply_program_dates(codes, deadlines)

        # Prefer the full publisher recap if the news index rolled over or the
        # detail API only supplied a truncated excerpt.
        recaps = [
            a for a in recent
            if _miyolive.is_recap(a.title) and _miyolive.recap_codes(_cms_code_text(a))
        ]
        search_available = True
        # A website or feed can establish the deadline while omitting the
        # event link. Check the publisher's recap before considering BWIKI.
        needs_link = (
            self.game_id == "zzz" and not any(a.live_ids for a in recent)
            and not any(a.live_ids for _, a in teasers)
            and any(
                self.now < d <= self.now + timedelta(days=4)
                for dates in deadlines.values() for d in dates
            )
        )
        # An image recap can reveal only one code. Still check for a fuller
        # publisher summary before settling on that partial list.
        needs_summary = self.game_id == "hsr" and not any(
            "版本前瞻节目速览" in article.title for article in recaps
        )
        if not self._program_blocked and (not deadlines or needs_summary or needs_link):
            try:
                fetched = await _miyolive.recaps(
                    self.client, self.miyoushe_gids, self.miyoushe_official_uid,
                    self.miyoushe_board_slug, self.now,
                )
                recent.extend(fetched)
                recaps.extend(a for a in fetched if _miyolive.is_recap(a.title))
            except Exception as exc:
                self._program_issue("米游社前瞻速览", exc)
                search_available = False
        deadlines = _program_deadlines(recent)
        if not deadlines:
            # These are the publisher's own cross-posts. Do not parse player
            # comments, video descriptions or picture URLs as codes.
            try:
                async for title, body, url, date in _taptap.official_posts(
                    self.client, _PROGRAM_APPS[self.game_id], "type=official",
                    re.compile("前瞻特别节目回顾|情报总览"), limit=2,
                ):
                    item = _CNArticle(title, body, url, date)
                    if _miyolive.recent_program(item, self.now):
                        recent.append(item)
            except Exception as exc:
                self._program_issue("TapTap前瞻", exc)
            deadlines = _program_deadlines(recent)
        versions = {v for v, _ in teasers} | {_program_version(a.title) for a in recent}
        if len(versions) != 1 or not (version := next(iter(versions))):
            return [], None
        dates = deadlines.get(version, {})
        self._apply_program_dates(codes, deadlines)
        if len(dates) > 1:
            self.note_issue("cn/前瞻期限不一")
            return [], None
        deadline = next(iter(dates), None)
        if self.game_id == "hsr" and deadline and deadline <= self.now + timedelta(days=4):
            self.preview_cutoff = PreviewCutoff(version, deadline)
        # A partial website or live response cannot replace the rest of a recap.
        # Keep explicit expired rows too, so a later community date cannot revive
        # them. The aggregate reward in the heading says nothing about each code.
        recovered: dict[str, RedeemCode] = {}
        if deadline and deadline <= self.now + timedelta(days=4):
            for article in recaps:
                for code, _, _ in _miyolive.recap_codes(_cms_code_text(article)):
                    recovered.setdefault(code, RedeemCode(
                        game_id=self.game_id, code=code, server="cn", channel="前瞻直播",
                        source_title=article.title, source_url=article.url, expire_at=deadline,
                        status="active" if deadline > self.now else "expired",
                        first_seen_at=self.now, updated_at=self.now,
                    ))

        # Compare IDs before choosing an endpoint. A disagreement within a post,
        # between its list and detail views, or across posts is never a missing button.
        links = {key for a in recent for key in a.live_ids}
        links.update(key for _, a in teasers for key in a.live_ids)
        if len(links) > 1:
            self.note_issue("cn/前瞻入口不一")
            return list(recovered.values()), deadline
        key = next(iter(links), None)
        if key and direct:
            # Only the original publisher feed supports older response formats.
            related = [a.text for a in recent if a.url.startswith("https://www.miyoushe.com/")]
            live = await self._live_codes(key, version, deadline=deadline, related=related)
            for row in live:
                recovered[row.code] = row
            return list(recovered.values()), deadline
        if not deadline or not self.now < deadline <= self.now + timedelta(days=4):
            return list(recovered.values()), None
        if recovered or any(
            row.server == "cn" and row.expire_at and row.expire_at > self.now
            and _program_version(row.source_title) == version
            for row in codes.values()
        ):
            reserved = deadline if key or self.game_id == "hsr" else None
            return list(recovered.values()), reserved
        if not key and self.game_id == "hsr" and search_available and not self._program_blocked:
            try:
                key = await _miyolive.hsr_discussion(self.client, version, self.now)
            except Exception as exc:
                self._program_issue("米游社前瞻讨论", exc)
                search_available = False
                if isinstance(exc, _miyolive.ConflictingEvents):
                    return [], deadline
        if not key and not self._program_blocked:
            try:
                key = await _miyolive.navigator(
                    self.client, self.game_id, self.miyoushe_gids, version, self.now,
                )
            except Exception as exc:
                self._program_issue("米游社直播入口", exc)
                search_available = False
                if isinstance(exc, _miyolive.ConflictingEvents):
                    return [], deadline
        if key:
            # A community row cannot override a missing reveal or mismatched event.
            live = await self._live_codes(key, version, deadline=deadline)
            return live, deadline
        if self.preview_cutoff and search_available and not self._program_blocked:
            try:
                batch = await _hsr_preview.preview(
                    self.client, self.now, deadline,
                    other_deadlines=self.preview_cutoff.other_deadlines,
                )
                # These feeds have no reward text to send to the language model.
                fallback = [
                    RedeemCode(
                        game_id=self.game_id, code=code, server="cn", channel="前瞻直播",
                        source_title=f"星铁 {version} 前瞻 · 三月七助手与 StarRailCopilot（社区）",
                        source_url=_hsr_preview.SOURCE, expire_at=deadline,
                        first_seen_at=self.now, updated_at=self.now,
                    )
                    for code in batch
                ]
                # Reserve this one cutoff only when both lists confirmed a full batch.
                return fallback, deadline if fallback else None
            except Exception as exc:
                self._program_issue("星铁前瞻清单", exc)
                if isinstance(exc, _hsr_preview.Disagreement):
                    return [], deadline
        if self.game_id == "zzz":
            try:
                rows = await _bwiki.zzz_preview(self.client, self.now, version, deadline)
                fallback = await self.build_codes_from_text(
                    title=f"绝区零 {version} 前瞻 · BWIKI 国服（社区）",
                    text="", source_url=_bwiki.URLS["zzz"], server="cn",
                    channel="前瞻直播", structured_codes=rows,
                )
                return fallback, None
            except Exception as exc:
                self._program_issue("BWIKI前瞻", exc)
        return [], None

    async def fetch_codes(self) -> list[RedeemCode]:
        self.reset_authoritative_code_scopes()
        codes_by_key: dict[str, RedeemCode] = {}
        source_success = 0
        last_exc: Exception | None = None
        articles = await self._cn_cms()
        deadlines = _program_deadlines(articles or [])
        program_posts = list(articles or [])
        posts: list[dict[str, Any]] = []
        article_links: dict[tuple[str, str], str] = {}

        def deadline_for(title: str) -> list[str]:
            dates = deadlines.get(_program_version(title) or "", {})
            return list(dates.values()) if len(dates) == 1 else []

        # Source 1 (CN): Miyoushe posts + miyolive structured endpoint
        try:
            posts, extra_links = await self._collect_miyoushe_posts()
            candidates = [
                p for p in posts if _code_candidate(str(p.get("subject", "")))
                and (
                    self.game_id not in _PROGRAM_APPS or (
                        self._cn_identity_matches(p)
                        and re.fullmatch(r"[1-9][0-9]{0,19}", str(p.get("post_id")))
                    )
                )
            ]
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
            live_links: dict[str, str] = {}
            for pid, subj, text, url, live_ids in detail_results:
                live_ids |= extra_links.get(pid, frozenset())
                date = published.get(pid)
                if date and date > self.now:
                    continue
                if self.game_id in _PROGRAM_APPS:
                    if "前瞻特别节目预告" in subj:
                        if date and (pid in self._publisher_posts or pid in official_ids):
                            program_posts.append(_CNArticle(subj, text, url, date, live_ids))
                        continue
                    if re.search(r"抽奖|征集|前瞻讨论|私信|邀请码", subj):
                        continue
                    text = _cms_code_text(_CNArticle(subj, text, url, date or self.now))
                    if pid not in self._publisher_posts and pid not in official_ids:
                        # Keep a display link only if the website independently
                        # supplies the very same title and code below.
                        for token, _, _ in _cms_codes(text):
                            article_links[_compact_text(subj), token] = url
                        text, live_ids = "", frozenset()
                    if date:
                        program_posts.append(_CNArticle(subj, text, url, date, live_ids))
                elif version := _program_version(subj):
                    # Games without supplemental recaps can resolve the primary links now.
                    for key in live_ids:
                        live_links[key] = version
                fetched_posts.append((pid, subj, text, url))

            if self.game_id in _PROGRAM_APPS:
                deadlines = _program_deadlines([
                    a for a in program_posts if "前瞻特别节目预告" not in a.title
                ])

            # 1a: Only follow an unambiguous link from a versioned post.
            if len(live_links) > 1:
                self.note_issue("cn/前瞻入口不一")
            elif len(live_links) == 1:
                act_id, version = next(iter(live_links.items()))
                related = [
                    t for _, title, t, _ in fetched_posts if _program_version(title) == version
                ]
                dates = deadlines.get(version, {})
                if len(dates) <= 1:
                    for item in await self._live_codes(
                        act_id, version, deadline=next(iter(dates), None), related=related,
                    ):
                        codes_by_key.setdefault(item.code, item)

            # 1b: Regex + 4-layer extraction on CN posts
            for idx, (pid, subj, text, url) in enumerate(fetched_posts):
                if self.game_id in _PROGRAM_APPS and _miyolive.is_recap(subj):
                    # Use the same labeled, dated program path as search results.
                    continue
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
                if self.game_id in _PROGRAM_APPS and "前瞻特别节目预告" in article.title:
                    continue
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
                    if link := article_links.get((_compact_text(article.title), item.code)):
                        item = item.model_copy(update={"source_url": link})
                    existing = codes_by_key.setdefault(item.code, item)
                    if (
                        existing.expire_at is None and item.expire_at
                        and _same_program(existing.source_title, article.title)
                    ):
                        codes_by_key[item.code] = self.fill_code_deadline(existing, item)
            if cms_ok or codes_by_key:
                source_success += 1

        if self.game_id in _PROGRAM_APPS:
            try:
                recovered, official_deadline = await self._recover_program(
                    program_posts, codes_by_key,
                    lists_available=articles is not None and bool(posts),
                )
                if (
                    official_deadline
                    and self.now < official_deadline <= self.now + timedelta(days=4)
                ):
                    self.official_preview_deadline = official_deadline
                for item in recovered:
                    old = codes_by_key.get(item.code)
                    if old is None:
                        codes_by_key[item.code] = item
                    elif _same_program(old.source_title, item.source_title):
                        # Keep a per-code live reward when the website only named the code.
                        if (
                            item.rewards and not old.rewards
                            and item.source_url not in self.dated_fallback_sources
                        ):
                            old, item = item, old
                        codes_by_key[old.code] = self.fill_code_deadline(old, item)
                if recovered:
                    source_success += 1
            except Exception as exc:
                last_exc = exc
                self._program_issue("国服前瞻", exc)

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
                cutoff = self.preview_cutoff
                for item in additional:
                    if (
                        cutoff and item.code in cutoff.other_deadlines
                        and self.is_community_preview(item, cutoff.deadline)
                    ):
                        self.note_issue("cn/星铁前瞻清单")
                        continue
                    # A partial reveal confirms only the individual codes already
                    # in codes_by_key. Gachage also cites BWIKI for this event.
                    if (
                        self.official_preview_deadline
                        and self.is_community_preview(item, self.official_preview_deadline)
                    ):
                        continue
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

        # A blocked community feed need not imply that the game's public
        # announcement service is down. Do not replace an existing global
        # window, including a revised one recovered from a list excerpt.
        if self.hoyolab.blocked or self.source_issues.intersection(
            {"global/HoYoLAB", "global/HoYoLAB-detail"}
        ):
            try:
                backup = await _hoyo_global.maintenance(self.client, self.game_id, self.now)
                for info in backup:
                    if any(
                        old.server == "global" and old.version == info.version
                        for old in results_by_key.values()
                    ):
                        continue
                    results_by_key.setdefault("global:" + info.start_time.isoformat(), info)
                source_success += 1
            except Exception as exc:
                last_exc = exc
                self.note_issue("global/游戏内公告")
                logger.info(
                    "[%s] 国际服游戏内公告已跳过：%s", self.game_id, format_http_error(exc)
                )

        if source_success == 0:
            raise RuntimeError(
                f"[{self.game_id}] 所有维护公告数据源均抓取失败：{last_exc}"
            ) from last_exc

        return list(results_by_key.values())
