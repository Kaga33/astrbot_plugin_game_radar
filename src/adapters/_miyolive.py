"""Public mainland program links, publisher recaps and structured live rewards."""

from __future__ import annotations

import html
import json
import re
import unicodedata
from datetime import datetime, timedelta
from html.parser import HTMLParser
from typing import Any, NamedTuple
from urllib.parse import parse_qs, urlsplit

import httpx

from ..config import CN_TZ
from ..extractors import html_to_text
from ..http_client import request_json
from ..models import is_valid_redeem_code
from ._web_utils import is_single_use_code_line, is_valid_promo_code, parse_iso_to_cn

HEADERS = {"Referer": "https://www.miyoushe.com/", "Origin": "https://www.miyoushe.com"}
SEARCH = "https://bbs-api.miyoushe.com/post/wapi/searchPosts"
TOOLS = "https://bbs-api.miyoushe.com/misc/wapi/getUniversalNavigators"
INDEX = "https://api-takumi.mihoyo.com/event/miyolive/index"
REFRESH = "https://api-takumi-static.mihoyo.com/event/miyolive/refreshCode"
WEB = "https://webstatic.mihoyo.com/bbs/event/live/index.html?act_id={act_id}"
_LINK = re.compile(
    r'https://webstatic\.mihoyo\.com/bbs/event/live/index\.html\?[^"<>\\\s，。！？、；「」【】（）]+'
)
_BIZ = {"hsr": "hkrpg", "zzz": "nap", "genshin": "hk4e"}
_NAMES = {"hsr": r"星穹铁道|星铁|崩铁", "zzz": "绝区零", "genshin": "原神"}
_VERSION = re.compile(r"(?<![\d.])(\d+\.\d+)(?![\d.])")
_PREVIEW_BUTTON = re.compile(r"[vV]?\s*[0-9]+\.[0-9]+\s*(?:版本\s*)?前瞻")
_LIMITED = re.compile(r"国际服|海外服|外服|限量|先到先得|抽奖|私信|专属码|邀请码|往期")
_PLACEHOLDER = re.compile(
    r"未公布|暂未|未开放|未开启|未开始|敬请|敬待|暂无|待(?:直播)?(?:公布|揭晓)|"
    r"已(?:失效|过期|结束|领完)|^(?:待定中?|兑换码[一二三123]?|(?:\d{4}年)?\d{1,2}月\d{1,2}日|"
    r"PENDING|COMING(?:SOON)?|WAITING|UNRELEASED|TBD\d*|X{5,})$"
)
_RECAP_INSTRUCTION = re.compile(
    r"请|领取|兑换|获取|登录|点击|查看|前往|图片|下图|长图|视频|详情|入口|"
    r"奖励|有效期|截止|失效|公布|揭晓|稍后|待定|待补|敬候|未发放|未解锁|"
    r"游戏内|直播间|活动页|专属|邀请码"
)
_SHOWTIME = re.compile(
    r"前瞻特别节目\s*,?\s*将于\s*(?:北京时间\s*)?(?:(\d{4})年)?(\d{1,2})月(\d{1,2})日"
    r"\s*(\d{1,2}):(\d{2})\s*(?:正式)?(?:开启|播出|开播)"
)


class Article(NamedTuple):
    title: str
    text: str
    url: str
    published: datetime
    live_ids: frozenset[str] = frozenset()


class Live(NamedTuple):
    title: str
    start: datetime | None
    end: datetime | None
    codes: list[tuple[str, str, None]]


class Restricted(ValueError):
    """A challenge is a signal to stop querying this public source."""


class ConflictingEvents(ValueError):
    """Multiple eligible live links are not evidence of an absent live button."""


def program_version(title: str) -> str | None:
    if not re.search(
        r"前瞻特别节目|情报总览|前瞻直播|版本前瞻|直播兑换码|\d+\.\d+\s*前瞻|special program",
        title, re.I,
    ):
        return None
    versions = set(_VERSION.findall(title))
    return next(iter(versions)) if len(versions) == 1 else None


def recent_program(article: Article, now: datetime) -> bool:
    """Only the program itself or a recap can open the supplementary sources."""
    return (
        timedelta(0) <= now - article.published < timedelta(days=7)
        and bool(program_version(article.title))
        and not re.search(r"预告|抽奖|征集|讨论|报名|二创|预约", article.title)
        and not _LIMITED.search(article.title)
    )


def announced_program(article: Article, now: datetime) -> str | None:
    """A dated teaser opens a search window. Its giveaway never supplies any rewards."""
    if "前瞻特别节目预告" not in article.title or article.published > now:
        return None
    match = _SHOWTIME.search(unicodedata.normalize("NFKC", article.text))
    if not match:
        return None
    month, day, hour, minute = map(int, match.groups()[1:])
    year = int(match[1]) if match[1] else article.published.year + int(
        article.published.month == 12 and month == 1
    )
    try:
        start = datetime(year, month, day, hour, minute, tzinfo=CN_TZ)
    except ValueError:
        return None
    if (
        timedelta(0) <= start - article.published < timedelta(days=14)
        and timedelta(0) <= now - start < timedelta(days=4)
    ):
        return program_version(article.title)
    return None


def is_revealed(code: str) -> bool:
    """Reject status text that happens to fit the public snapshot's code syntax."""
    return (
        is_valid_redeem_code(code) and (not code.isascii() or is_valid_promo_code(code))
        and not _PLACEHOLDER.search(code)
    )


def recap_codes(body: str) -> list[tuple[str, str, None]]:
    """A headline's aggregate reward does not belong to each individual token."""
    text = unicodedata.normalize("NFKC", body)
    label = re.search(
        r"(?:本次|本期)?(?:前瞻)?(?:特别节目|直播)?兑换码(?:\([^\n()]{1,32}\))?[ \t]*:",
        text,
    )
    if not label:
        return []
    lines = text[label.end():].strip().splitlines()
    # Unquoted Chinese phrases also look like ordinary prose. Only a Star Rail
    # reward heading with a bounded list ending at the redemption notice qualifies.
    phrase_list = "星琼" in label[0] and any(
        re.match(r"^[*※\s]*(?:本次|本期)?兑换码(?:将于|有效期|兑换期限)", line)
        for line in lines[1:4]
    )
    found: dict[str, None] = {}
    for line in lines[:3]:
        code = line.strip().upper()
        if not re.fullmatch(r"[A-Z0-9]{6,20}", code):
            if code.startswith("「") and code.endswith("」"):
                code = code[1:-1]
            elif not phrase_list:
                break
            if (
                not re.fullmatch(r"[\u4e00-\u9fff]{4,12}", code)
                or _RECAP_INSTRUCTION.search(code) or _LIMITED.search(code)
                or is_single_use_code_line(code)
            ):
                break
        if not is_revealed(code):
            break
        found[code] = None
    return [(code, "", None) for code in found]


def _data(response: Any, *, legacy: bool = False) -> dict:
    if isinstance(response, dict) and response.get("retcode") in (1034, "1034"):
        raise Restricted("米游社前瞻访问受限")
    if not isinstance(response, dict) or not isinstance(response.get("data"), dict):
        raise ValueError("米游社前瞻数据缺失")
    status = response.get("retcode", 0 if legacy else None)
    if type(status) is not int or status != 0:
        raise ValueError("米游社前瞻接口未成功")
    return response["data"]


def _link_id(url: str, game: str, *, require_biz: bool = False) -> str | None:
    """Never request a supplied URL. Only take a public event key for our fixed API."""
    if not isinstance(url, str) or not _LINK.fullmatch(html.unescape(url)):
        return None
    parts = urlsplit(html.unescape(url))
    query = parse_qs(parts.query, keep_blank_values=True)
    if parts.fragment or (
        ("game_biz" in query or require_biz) and query.get("game_biz") != [_BIZ[game]]
    ):
        return None
    keys = query.get("act_id", [])
    if len(keys) == 1 and re.fullmatch(r"ea[0-9]{18}", keys[0]):
        return keys[0]
    return None


def _ops(post: dict) -> list[dict]:
    try:
        result = json.loads(post.get("structured_content") or "[]")
    except (TypeError, ValueError):
        return []
    return [op for op in result if isinstance(op, dict)] if isinstance(result, list) else []


def structured_body(post: dict) -> str:
    return "".join(
        op["insert"] for op in _ops(post) if isinstance(op.get("insert"), str)
    ).strip()


def is_recap(title: str) -> bool:
    return (
        "版本前瞻节目速览" in title or "情报总览" in title or title.endswith("前瞻特别节目回顾长图")
    ) and bool(program_version(title))


class _ArticleLinks(HTMLParser):
    """Keep visible event URLs and anchors, including linked images."""

    def __init__(self) -> None:
        super().__init__()
        self.urls: list[str] = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "noscript"}:
            self.hidden += 1
        elif tag == "a" and not self.hidden:
            self.urls.extend(value for name, value in attrs if name == "href" and value)

    def handle_endtag(self, tag):
        if tag in {"script", "style", "noscript"} and self.hidden:
            self.hidden -= 1

    def handle_data(self, data):
        if not self.hidden:
            self.urls.extend(_LINK.findall(data))


def post_activities(
    post: dict, game: str, *, legacy: bool = False, require_biz: bool = False,
) -> frozenset[str]:
    """Keep every verified link. Two conflicting IDs must never look like no link."""
    raw = str(post.get("content") or "").strip()
    if "<" in raw and "webstatic.mihoyo.com" in raw:
        parser = _ArticleLinks()
        parser.feed(raw)
        parser.close()
        urls = parser.urls
    else:
        urls = _LINK.findall(raw)
    for op in _ops(post):
        attr = op.get("attributes")
        if isinstance(attr, dict) and isinstance(attr.get("link"), str):
            urls.append(attr["link"])
        if isinstance(op.get("insert"), str):
            urls.extend(_LINK.findall(op["insert"]))
    keys = {key for url in urls if (key := _link_id(url, game, require_biz=require_biz))}
    # Only the original feed supports a bare event field or an older alphanumeric ID.
    if legacy and not require_biz:
        if match := re.fullmatch(r"act_id=([A-Za-z0-9]{1,40})", raw):
            keys.add(match[1])
        for url in urls:
            if match := re.fullmatch(
                r"https://webstatic\.mihoyo\.com/bbs/event/live/index\.html\?"
                r"act_id=(ea[A-Za-z0-9]{1,36})", url,
            ):
                keys.add(match[1])
    return frozenset(keys)


async def navigator(
    client: httpx.AsyncClient, game: str, gids: str, version: str, now: datetime,
) -> str | None:
    """The two public menus have different entries. Stop on any error or challenge."""
    for client_type in ("4", "2"):  # Web, then Android only on a successful miss.
        response = await request_json(
            client, "POST", TOOLS, json={"game_id": int(gids), "types": [4]},
            headers={**HEADERS, "x-rpc-client_type": client_type}, max_retries=0,
        )
        if key := _navigator_key(response, game, version, now):
            return key
    return None


def _navigator_key(response: Any, game: str, version: str, now: datetime) -> str | None:
    groups = _data(response).get("list")
    if not isinstance(groups, list):
        raise ValueError("米游社工具栏列表缺失")
    keys: set[str] = set()
    for group in groups:
        if not isinstance(group, dict) or not group.get("type"):
            raise ValueError("米游社工具栏分组缺失")
        if group["type"] != "WEB_GTOOL_PC":
            continue
        tools = group.get("navigators")
        if not isinstance(tools, list):
            raise ValueError("米游社网页工具列表缺失")
        for row in tools:
            if not isinstance(row, dict) or row.get("is_online") is not True:
                continue
            name = unicodedata.normalize("NFKC", str(row.get("name") or "")).strip()
            # Both ZZZ menus used “3.5前瞻”. Without a code label, require a
            # version in the button name and an explicit game in the link.
            preview = bool(_PREVIEW_BUTTON.fullmatch(name))
            if not preview and not re.search(r"(?:直播|前瞻)(?:兑换|兑)?码", name):
                continue
            if _LIMITED.search(name) or any(v != version for v in _VERSION.findall(name)):
                continue
            start, end = row.get("online_ts"), row.get("offline_ts")
            if not all(re.fullmatch(r"[0-9]{10}", str(t)) for t in (start, end)):
                continue
            if not int(start) <= now.timestamp() < int(end):
                continue
            for field in ("web_path", "app_path"):
                if key := _link_id(row.get(field), game, require_biz=preview):
                    keys.add(key)
    if len(keys) > 1:
        raise ConflictingEvents("米游社直播入口不一致")
    return next(iter(keys), None)


async def _search(
    client: httpx.AsyncClient, gids: str, keyword: str, uid: str, now: datetime,
    *, history: bool = False,
) -> list[tuple[dict, datetime]]:
    response = await request_json(
        client, "GET", SEARCH, headers=HEADERS, max_retries=1,
        params={"gids": gids, "keyword": keyword, "size": 20},
    )
    rows = _data(response).get("posts")
    if not isinstance(rows, list):
        raise ValueError("米游社前瞻搜索列表缺失")
    oldest = (now - timedelta(days=60 if history else 7)).timestamp()
    found = []
    for row in rows[:20]:
        if not isinstance(row, dict):
            continue
        post, user = row.get("post"), row.get("user")
        if not isinstance(post, dict) or not isinstance(user, dict):
            continue
        status = post.get("post_status")
        stamp = post.get("created_at")
        if (
            str(post.get("uid")) != uid or str(user.get("uid")) != uid
            or str(post.get("game_id")) != gids
            or not re.fullmatch(r"[1-9][0-9]{0,19}", str(post.get("post_id")))
            or not isinstance(post.get("subject"), str)
            or post.get("is_deleted") != 0 or not isinstance(status, dict)
            or status.get("is_official") is not True or status.get("post_status") != 0
            or type(stamp) is not int or not oldest < stamp <= now.timestamp()
        ):
            continue
        found.append((post, datetime.fromtimestamp(stamp, CN_TZ)))
    return found


async def recaps(
    client: httpx.AsyncClient, gids: str, uid: str, slug: str, now: datetime,
    *, history: bool = False,
) -> list[Article]:
    """Only take full structured bodies. The search excerpt can truncate a code."""
    keyword = "版本前瞻节目速览" if slug == "sr" else "情报总览"
    posts = await _search(client, gids, keyword, uid, now, history=history)
    result = []
    for post, date in posts:
        title = post["subject"]
        # Some versions (e.g. Star Rail 4.7) have a dated recap image
        # in the very same results, but no text listing all three codes.
        if keyword not in title and not (slug == "sr" and title.endswith("前瞻特别节目回顾长图")):
            continue
        body = structured_body(post)
        links = post_activities(post, "hsr" if slug == "sr" else "zzz")
        # An image anchor or a complete URL in an excerpt is a usable hint.
        # Never promote the excerpt itself into a code or deadline source.
        context = body or html_to_text(str(post.get("content") or ""))
        if (
            not program_version(title) or ("兑换码" not in body and not links)
            or _LIMITED.search(title + context) or is_single_use_code_line(context)
        ):
            continue
        url = f"https://www.miyoushe.com/{slug}/article/{post['post_id']}"
        article = Article(title, body, url, date, links)
        if history or recent_program(article, now):
            result.append(article)
    return result


async def hsr_discussion(
    client: httpx.AsyncClient, version: str, now: datetime,
) -> str | None:
    """The forum operator links to the stream. Its giveaway text is never a code source."""
    posts = await _search(client, "6", "前瞻讨论", "80823548", now)
    keys = set()
    for post, _ in posts:
        if "前瞻讨论" not in post["subject"] or program_version(post["subject"]) != version:
            continue
        keys.update(post_activities(post, "hsr", require_biz=True))
    if len(keys) > 1:
        raise ConflictingEvents("前瞻讨论入口不一致")
    return next(iter(keys), None)


def _rewards(
    entries: Any, now: datetime, start: datetime | None, end: datetime | None,
) -> list[tuple[str, str, None]]:
    if not isinstance(entries, list):
        raise ValueError("直播兑换码清单缺失")
    codes: dict[str, str] = {}
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("code"), str):
            continue
        when = entry.get("to_get_time")
        if when is not None:
            if not re.fullmatch(r"[0-9]{10}", str(when)):
                continue
            if (
                int(when) > now.timestamp() or start and int(when) < start.timestamp()
                or end and int(when) > end.timestamp()
            ):
                continue
        code = entry["code"].strip().upper()
        if not is_revealed(code):
            continue
        title = entry.get("title")
        if not isinstance(title, str):
            continue
        rewards = html_to_text(title)
        if _LIMITED.search(rewards) or is_single_use_code_line(rewards):
            continue
        if codes.setdefault(code, rewards) != rewards:
            raise ValueError("同一直播码对应的奖励不一致")
    return [(code, reward, None) for code, reward in codes.items()]


async def read_live(
    client: httpx.AsyncClient, game: str, key: str, version: str, now: datetime,
    *, discovered: bool,
) -> Live | None:
    """A portal link is only a hint. Verify the actual event before loading rewards."""
    headers = {"x-rpc-act_id": key}
    # Retry a transient transport/5xx failure once per read. The toolbar POST,
    # access restrictions and application-level failures are never retried.
    response = await request_json(client, "GET", INDEX, headers=headers, max_retries=1)
    if isinstance(response, dict) and response.get("retcode") in (-500007, -500012):
        return None  # A retired event, not a current empty inventory.
    data = _data(response, legacy=not discovered)
    live = data.get("live")
    if not isinstance(live, dict):
        raise ValueError("直播活动缺失")
    title = live.get("title")
    if (
        (discovered or "game" in data) and data.get("game") != _BIZ[game]
        or not isinstance(title, str) or program_version(title) != version
        or _LIMITED.search(title)
        or any(re.search(name, title) for gid, name in _NAMES.items() if gid != game)
    ):
        raise ValueError("直播活动与国服游戏或前瞻版本不符")
    start = parse_iso_to_cn(str(live.get("start") or ""))
    end = parse_iso_to_cn(str(live.get("end") or ""))
    if (
        (discovered or live.get("start")) and not start
        or live.get("end") and not end or start and end and end < start
    ):
        raise ValueError("直播时间无效")
    if start and not timedelta(0) <= now - start < timedelta(days=7):
        return None
    code_ver = live.get("code_ver")
    if not code_ver:
        return None
    if not isinstance(code_ver, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", code_ver):
        raise ValueError("直播兑换码批次无效")
    response = await request_json(
        client, "GET", REFRESH, headers=headers, max_retries=1,
        params={"version": code_ver, "time": str(int(now.timestamp()))},
    )
    entries = _data(response, legacy=not discovered).get("code_list")
    return Live(title, start, end, _rewards(entries, now, start, end))
