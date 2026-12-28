"""Read a single public feed per collection. Each adapter verifies its own evidence."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Iterator, Sequence
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, NamedTuple

import httpx

from ..http_client import format_http_error, is_http_status, request_json
from ..logger import logger
from ._web_utils import (
    _REGION_ONLY_RE,
    is_single_use_code_line,
    is_valid_promo_code,
    parse_iso_to_cn,
)

if TYPE_CHECKING:
    from .base import BaseGameAdapter

URL = "https://gachafeed.moe/api/feed?games="
_KEYS = {
    "arknights": "arknights", "blue_archive": "bluearchive", "genshin": "genshin",
    "nikke": "nikke", "pgr": "pgr",
}
_ACCOUNTS = {
    "arknights": "ArknightsEN", "genshin": "GenshinImpact", "nikke": "NIKKE_en",
    "pgr": "PGR_GLOBAL",
}


class Post(NamedTuple):
    url: str
    published: datetime
    text: str


class FeedBatch:
    """A short-lived shared result, including failures. Do not retry a blocked host per game."""

    def __init__(self, keys: set[str]):
        self.url = URL + ",".join(sorted(keys))
        self._lock = asyncio.Lock()
        self._data: dict | None = None
        self._error: Exception | None = None
        self.logged = False

    @property
    def ready(self) -> bool:
        return self._data is not None or self._error is not None

    async def read(self, client: httpx.AsyncClient) -> dict:
        async with self._lock:
            if self._error:
                raise self._error
            if self._data is None:
                try:
                    raw = await request_json(
                        client, "GET", self.url, max_retries=0, follow_redirects=False,
                    )
                    if not isinstance(raw, dict):
                        raise ValueError("GachaFeed 响应格式无效")
                    self._data = raw
                except Exception as exc:
                    self._error = exc
                    raise
            return self._data


def share_feed(instances: Sequence[BaseGameAdapter]) -> None:
    selected = [a for a in instances if a.game_id in _KEYS]
    if len(selected) > 1:
        batch = FeedBatch({_KEYS[a.game_id] for a in selected})
        for adapter in selected:
            adapter.feed_batch = batch


async def read_feed(adapter: BaseGameAdapter) -> dict:
    batch = adapter.feed_batch or FeedBatch({_KEYS[adapter.game_id]})
    return await batch.read(adapter.client)


def note_failure(adapter: BaseGameAdapter, exc: Exception) -> None:
    """Mark each affected game but report a shared network failure only once."""
    adapter.note_issue("global/GachaFeed")
    batch = adapter.feed_batch
    if batch and exc is batch._error:
        if batch.logged:
            return
        batch.logged = True
    log = logger.info if is_http_status(exc, 403) or is_http_status(exc, 429) else logger.debug
    log("[%s] GachaFeed 跳过：%s", adapter.game_id, format_http_error(exc))


def timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not re.search(r"(?:Z|[+-]\d\d:\d\d)$", value):
        return None
    return parse_iso_to_cn(value)


def game_feed(
    payload: dict, game_id: str, now: datetime, *, max_age: timedelta = timedelta(days=1),
) -> dict:
    stamp = timestamp(payload.get("generatedAt"))
    if not stamp or not -timedelta(minutes=5) <= now - stamp <= max_age:
        raise ValueError("GachaFeed 获取时间缺失或过旧")
    games = payload.get("games")
    key = _KEYS[game_id]
    if not isinstance(games, dict) or not isinstance(games.get(key), dict):
        raise ValueError("GachaFeed 游戏数据缺失")
    return games[key]


def official_posts(feed: dict, game_id: str, now: datetime) -> list[Post]:
    """Reports, replies, social mirrors and feed headers cannot establish account identity."""
    posts = feed.get("x")
    if not isinstance(posts, list):
        raise ValueError("GachaFeed 官号列表缺失")
    account = _ACCOUNTS[game_id]
    official = []
    for post in posts[:100]:
        if not isinstance(post, dict) or post.get("game") != _KEYS[game_id]:
            continue
        url = str(post.get("url") or "")
        ident = str(post.get("id") or "")
        if not re.fullmatch("[0-9]{1,20}", ident) or url != f"https://x.com/{account}/status/{ident}":
            continue
        published = timestamp(post.get("publishedAt"))
        text = post.get("title")
        if (
            not isinstance(text, str) or not text.strip() or len(text) > 10000
            or not published or not timedelta(0) <= now - published <= timedelta(days=30)
        ):
            continue
        official.append(Post(url, published, text))
    if not official:
        raise ValueError("GachaFeed 未含可核实的国际服原帖")
    return sorted(official, key=lambda post: post.published, reverse=True)


class Candidate(NamedTuple):
    code: str
    first: datetime
    end: datetime | None
    rewards: str
    post: Post


def candidates(payload: dict, game_id: str, now: datetime) -> Iterator[Candidate]:
    """Require a current listing and nearby matching public post. Callers check exact labels."""
    feed = game_feed(payload, game_id, now)
    rows = feed.get("codes")
    if not isinstance(rows, list):
        raise ValueError("GachaFeed 兑换码列表缺失")
    posts = official_posts(feed, game_id, now)
    for row in rows[:200]:
        if (
            not isinstance(row, dict) or row.get("game") != _KEYS[game_id]
            or row.get("status") != "active" or row.get("reports") != 0 or row.get("expiredReason")
            or not isinstance(row.get("sources"), list) or "x-codes" not in row["sources"]
        ):
            continue
        code = str(row.get("code") or "").strip()
        first, end = timestamp(row.get("firstSeenAt")), timestamp(row.get("expiresAt"))
        if (
            not is_valid_promo_code(code) or code != code.upper() or not first or first > now
            or (row.get("expiresAt") is not None and (not end or end <= now))
        ):
            continue
        rewards = str(row.get("rewards") or "").strip()
        if len(rewards) > 200 or re.search(r"https?://|…|\.\.\.", rewards, re.I):
            rewards = ""
        for post in posts:
            text = post.text
            if (
                abs(first - post.published) > timedelta(days=2) or code not in text.upper()
                or _REGION_ONLY_RE.search(text) or is_single_use_code_line(text)
                or re.search(
                    r"\b(?:CN|TW|JP|KR|expired|invalid|cancel(?:led|ed)|unavailable|"
                    r"referral|invite code|returning player|"
                    r"(?:not|no longer) (?:valid|available|redeemable))\b", text, re.I,
                )
            ):
                continue
            yield Candidate(code, first, end, rewards, post)
