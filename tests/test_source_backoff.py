from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from email.utils import format_datetime

import httpx
import pytest

from src.adapters.hoyoverse_base import HOYOLAB_NEWS_URL, HoYoLabRequests
from src.adapters.pgr import PGRAdapter
from src.config import CN_TZ
from src.http_client import format_http_error, request_json
from src.merger import ScrapeResult
from src.source_backoff import SourceBackoff, SourcePaused
from src.source_health import SourceHealth

NOW = datetime(2026, 12, 31, 10, tzinfo=CN_TZ)
PT = "www.pockettactics.com"
URL = f"https://{PT}/nikke/codes?private=secret"


@pytest.mark.parametrize("status", [403, 429])
async def test_shared_site_one_request_and_recovery_after_restart(status):
    calls = []

    async def send(request):
        calls.append(request.url.host)
        await asyncio.sleep(0)
        return httpx.Response(status if len(calls) == 1 else 200, text="private-body")

    state = SourceBackoff()
    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
        wrapped = state.wrap(client, NOW)
        result, skipped = await asyncio.gather(
            wrapped.get(URL), wrapped.get(f"https://{PT}/blue-archive/codes"),
            return_exceptions=True,
        )
        assert result.status_code == status
        assert isinstance(skipped, SourcePaused)
        assert "本次未请求" in format_http_error(skipped)
        assert state.skipped_hosts == state.attempted_hosts == {PT}
        assert state.inventory_skipped("blue_archive", PT)
        assert not state.inventory_skipped("nikke", PT)
        persisted = state.model_dump_json()
        for private in ("private", "secret", "https://", PT):
            assert private not in persisted + str(state.report(NOW)) + str(skipped)
        assert "10:30" in state.report(NOW)[0]
        state = SourceBackoff.model_validate_json(persisted)
        with pytest.raises(SourcePaused):
            await request_json(state.wrap(client, NOW + timedelta(minutes=29)), "GET", URL)
        assert state.inventory_skipped("nikke", PT)
        assert not state.attempted_hosts
        assert calls == [PT]
        assert (await state.wrap(client, NOW + timedelta(minutes=30)).get(URL)).is_success
        assert not state.failures and not state.skipped_hosts
        assert calls == [PT, PT]


async def test_retry_backoff_cap_and_retry_after():
    now = NOW
    header = "bad retry time"

    def send(request):
        return httpx.Response(429, headers={"Retry-After": header})

    state = SourceBackoff()
    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
        for minutes in (30, 60, 120, 240, 240):
            await state.wrap(client, now).get(URL)
            now += timedelta(minutes=minutes)
            assert state.failures["Pocket Tactics"].retry_at == now
        for value, minutes in (
            ("3600", 60), (format_datetime(now + timedelta(minutes=70)), 70), ("999999", 240),
        ):
            header = value
            state = SourceBackoff()
            await state.wrap(client, now).get(URL)
            assert state.failures["Pocket Tactics"].retry_at == now + timedelta(minutes=minutes)


@pytest.mark.parametrize("timeout", [False, True])
async def test_transient_errors_count_rounds_not_retries(timeout):
    attempts = 0

    def send(request):
        nonlocal attempts
        attempts += 1
        if attempts == 8:
            return httpx.Response(200, json={"ok": True})
        if timeout:
            raise httpx.ReadTimeout("do not persist", request=request)
        return httpx.Response(503)

    state = SourceBackoff()
    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
        for minutes in (0, 10):
            wrapped = state.wrap(client, NOW + timedelta(minutes=minutes))
            with pytest.raises(httpx.ReadTimeout if timeout else httpx.HTTPStatusError):
                await request_json(wrapped, "GET", URL)
        assert attempts == 6
        assert state.failures["Pocket Tactics"].streak == 2
        with pytest.raises(SourcePaused):
            await state.wrap(client, NOW + timedelta(minutes=39)).get(URL)
        assert attempts == 6
        wrapped = state.wrap(client, NOW + timedelta(minutes=40))
        assert await request_json(wrapped, "GET", URL) == {"ok": True}
        assert not state.failures and attempts == 8


async def test_independent_sites_and_models_remain_available():
    calls = []

    def send(request):
        calls.append(request.url.host)
        return httpx.Response(403)

    state = SourceBackoff()
    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
        wrapped = state.wrap(client, NOW)
        await wrapped.get("https://nikke.gg/news/")
        with pytest.raises(SourcePaused):
            await wrapped.get("https://nikke.gg/cd-keys-guide/")
        assert state.inventory_skipped("nikke", "nikke.gg")
        await wrapped.get("https://forum.nexon.com/api/v1/thread/123")
        await wrapped.get("https://arknights-global-news.tumblr.com/rss")
        for _ in range(2):
            await wrapped.post("https://nikke.gg/v1/chat/completions")
            await wrapped.get("https://cdn.jsdelivr.net/gh/test/latest.json")
            await wrapped.get("https://raw.githubusercontent.com/test/latest.json")
            await wrapped.get("https://nikke.gg.example.org/data")
        assert len(calls) == 11
        assert set(state.failures) == {"Nikke.gg", "Nexon", "Tumblr"}


async def test_stream_and_hoyolab_queue_use_same_client():
    feed = "https://bluearchive.gg/feed/"
    calls = []

    def send(request):
        calls.append(request.url.host)
        return httpx.Response(403)

    state = SourceBackoff()
    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
        wrapped = state.wrap(client, NOW)
        async with wrapped.stream("GET", feed, follow_redirects=False, timeout=6) as response:
            assert response.status_code == 403
        with pytest.raises(SourcePaused):
            async with wrapped.stream("GET", feed):
                pytest.fail("unexpected request")
        for _ in range(2):
            queue = HoYoLabRequests()
            with pytest.raises(httpx.HTTPStatusError):
                await queue.get(wrapped, HOYOLAB_NEWS_URL, {})
            assert queue.blocked
        assert calls == ["bluearchive.gg", "bbs-api-os.hoyolab.com"]


async def test_paused_fallback_cannot_confirm_inventory_or_hide_total_failure():
    calls = []

    def send(request):
        calls.append(request.url.host)
        return httpx.Response(403)

    state = SourceBackoff()
    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
        await state.wrap(client, NOW).get(URL)
        later = NOW + timedelta(minutes=10)
        adapter = PGRAdapter(state.wrap(client, later), None, later)
        with pytest.raises(RuntimeError, match="所有兑换码数据源均抓取失败"):
            await adapter.fetch_codes()
        assert calls.count(PT) == 1
        assert state.inventory_skipped("pgr", PT)
        assert "global/PocketTactics" in adapter.source_issues
        assert not adapter.get_succeeded_authoritative_code_scopes()


async def test_health_persists_retry_time_without_counting_skipped_checks(tmp_path):
    path = tmp_path / "health.json"
    health = SourceHealth(feed="local")
    result = ScrapeResult(code_issues=("global/PocketTactics",))
    transport = httpx.MockTransport(lambda request: httpx.Response(403))
    async with httpx.AsyncClient(transport=transport) as client:
        await health.backoff.wrap(client, NOW).get(URL)
        health.direct("nikke", result, NOW)
        health.save(path)
        assert "secret" not in path.read_text(encoding="utf-8")
        health = SourceHealth.load(path, "local")
        later = NOW + timedelta(minutes=10)
        with pytest.raises(SourcePaused):
            await health.backoff.wrap(client, later).get(URL)
        health.direct("nikke", result, later)
        stats = health.stats["nikke/Pocket Tactics 国际服"]
        assert stats.checked == NOW and stats.samples == "-" and stats.failures == 1
