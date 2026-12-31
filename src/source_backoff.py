"""Bounded, local backoff for selected public sites during direct collection."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr

from .models import CNDateTime, normalize_cn_datetime

# The persisted key is a fixed label. Never persist a URL, query, response or error.
_Site = Literal["HoYoLAB", "Nexon", "Pocket Tactics", "Tumblr", "Nikke.gg", "BlueArchive.gg"]
_SITES: dict[str, _Site] = {
    "bbs-api-os.hoyolab.com": "HoYoLAB",
    "forum.nexon.com": "Nexon",
    "www.pockettactics.com": "Pocket Tactics",
    "arknights-global-news.tumblr.com": "Tumblr",
    "nikke.gg": "Nikke.gg",
    "bluearchive.gg": "BlueArchive.gg",
}
_INVENTORIES = {
    ("Nikke.gg", "/cd-keys-guide"): "nikke",
    ("Pocket Tactics", "/punishing-gray-raven/codes"): "pgr",
    ("Pocket Tactics", "/neverness-to-everness/codes"): "nte",
    ("Pocket Tactics", "/arknights-endfield/codes"): "endfield",
    ("Pocket Tactics", "/blue-archive/codes"): "blue_archive",
    ("Pocket Tactics", "/nikke/codes"): "nikke",
}
_LIMIT = timedelta(hours=4)


class SourcePaused(httpx.HTTPStatusError):
    """A local refusal. Use the adapters' existing stop-on-limit paths without retrying."""

    def __init__(self, host: str, state: _Failure):
        request = httpx.Request("GET", f"https://{host}/")
        super().__init__(
            f"{_SITES[host]} 本地退避至 {state.retry_at:%m-%d %H:%M}，本次未请求",
            request=request,
            response=httpx.Response(403 if state.reason == "403" else 429, request=request),
        )


class _Failure(BaseModel):
    checked: CNDateTime
    retry_at: CNDateTime
    streak: int = Field(ge=1, le=5)
    reason: Literal["403", "429", "超时或服务异常"]

    def active(self, now: datetime) -> bool:
        return self.checked <= now < self.retry_at and self.retry_at - self.checked <= _LIMIT


def _retry_after(value: str, now: datetime) -> timedelta:
    try:
        if value.isascii() and value.isdecimal():
            return timedelta(seconds=min(int(value), _LIMIT.total_seconds()))
        if value:
            return parsedate_to_datetime(value) - now
    except (ValueError, TypeError, OverflowError):
        pass
    return timedelta()


class SourceBackoff(BaseModel):
    model_config = ConfigDict(extra="forbid")
    failures: dict[_Site, _Failure] = Field(default_factory=dict)
    _attempted: set[tuple[str, str]] = PrivateAttr(default_factory=set)
    _skipped: set[tuple[str, str]] = PrivateAttr(default_factory=set)

    def wrap(self, client: httpx.AsyncClient, now: datetime) -> _CollectionClient:
        self._attempted.clear()
        self._skipped.clear()
        return _CollectionClient(client, self, normalize_cn_datetime(now))

    @property
    def skipped_hosts(self) -> set[str]:
        return {host for host, _ in self._skipped}

    @property
    def attempted_hosts(self) -> set[str]:
        return {host for host, _ in self._attempted}

    def inventory_skipped(self, gid: str, host: str) -> bool:
        return (host, gid) in self._skipped and (host, gid) not in self._attempted

    def report(self, now: datetime) -> list[str]:
        now = normalize_cn_datetime(now)
        return [
            f"{site} · 上次检查 {state.checked:%m-%d %H:%M}（{state.reason}）"
            f" · 暂缓至 {state.retry_at:%m-%d %H:%M}"
            for site, state in sorted(self.failures.items()) if state.active(now)
        ]


class _CollectionClient:
    """Forward to the original client so TLS, timeouts and connection pooling are unchanged."""

    def __init__(self, client: httpx.AsyncClient, state: SourceBackoff, now: datetime):
        self._client = client
        self._state = state
        self._now = now
        self._locks = {host: asyncio.Lock() for host in _SITES}
        self._observed: set[_Site] = set()
        self._paused = {
            site for site, failure in state.failures.items() if failure.active(now)
        }

    def __getattr__(self, name: str) -> Any:
        # Model POSTs and unrelated client operations go straight to httpx.
        return getattr(self._client, name)

    def _record(self, site: _Site, response: httpx.Response | None) -> None:
        status = response.status_code if response is not None else None
        limited = status in (403, 429)
        if status is not None and status < 500 and not limited:
            # A response such as a missing article is not a continuing outage.
            # Its own status and any parsing errors still reach the adapter.
            self._observed.add(site)
            self._state.failures.pop(site, None)
            return
        if limited:
            self._paused.add(site)
        elif site in self._observed:
            # Retries and multiple endpoints count at most once per round.
            return

        previous = self._state.failures.get(site)
        streak = 1
        if (
            previous and self._now >= previous.checked
            and limited == (previous.reason in ("403", "429"))
        ):
            streak = min(previous.streak + 1, 5)
        self._observed.add(site)
        # Start immediately for a restriction, after two unsuccessful rounds
        # for transient outages. A successful retry clears the tentative failure.
        step = streak if limited else streak - 1
        delay = timedelta(minutes=30 * 2 ** (step - 1)) if step else timedelta()
        if limited and response is not None:
            delay = max(delay, _retry_after(response.headers.get("retry-after", ""), self._now))
        self._state.failures[site] = _Failure(
            checked=self._now, retry_at=self._now + min(delay, _LIMIT), streak=streak,
            reason="403" if status == 403 else "429" if status == 429 else "超时或服务异常",
        )

    @asynccontextmanager
    async def _observe(
        self, method: str, url: httpx.URL | str,
    ) -> AsyncIterator[Callable[[httpx.Response], None]]:
        parsed = httpx.URL(url)
        host = parsed.host
        site = _SITES.get(host)
        if method.upper() != "GET" or parsed.scheme != "https" or parsed.port or not site:
            yield lambda _: None
            return
        key = host, _INVENTORIES.get((site, parsed.path.rstrip("/")), "")
        # A shared site needs only one probe after expiry. Do not block other sites.
        async with self._locks[host]:
            if site in self._paused:
                self._state._skipped.add(key)
                raise SourcePaused(host, self._state.failures[site])
            self._state._attempted.add(key)
            try:
                yield lambda response: self._record(site, response)
            except (httpx.TimeoutException, httpx.NetworkError, TimeoutError):
                self._record(site, None)
                raise

    async def request(self, method: str, url: httpx.URL | str, **kwargs: Any) -> httpx.Response:
        async with self._observe(method, url) as record:
            response = await self._client.request(method, url, **kwargs)
            record(response)
            return response

    async def get(self, url: httpx.URL | str, **kwargs: Any) -> httpx.Response:
        return await self.request("GET", url, **kwargs)

    @asynccontextmanager
    async def stream(
        self, method: str, url: httpx.URL | str, **kwargs: Any,
    ) -> AsyncIterator[httpx.Response]:
        async with self._observe(method, url) as record:
            async with self._client.stream(method, url, **kwargs) as response:
                if not response.is_success:
                    record(response)
                yield response
                if response.is_success:
                    record(response)
