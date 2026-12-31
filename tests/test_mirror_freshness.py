"""Use one real publisher clock across the project's two public snapshot formats."""

import asyncio
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest

from src.briefing import code_list
from src.config import CN_TZ
from src.models import GameData, RadarData, RedeemCode
from src.service import (
    DEFAULT_DATA_URL,
    DEFAULT_FALLBACK_DATA_URL,
    RadarService,
    derive_v2_data_url,
)

NOW = datetime(2026, 12, 31, 14, 5, tzinfo=CN_TZ)
RAW, CDN = DEFAULT_DATA_URL, DEFAULT_FALLBACK_DATA_URL
FULL, MIRROR = derive_v2_data_url(RAW), derive_v2_data_url(CDN)


@pytest.fixture(autouse=True)
def clock(tmp_path, monkeypatch):
    monkeypatch.setattr("src.project_mirrors.fetch", AsyncMock(side_effect=TimeoutError()))
    monkeypatch.setattr("src.service.now_cn", lambda: NOW)
    monkeypatch.setattr("src.service.MANUAL_PATH", tmp_path / "no-shipped.json")


def sample(minutes, code="NEWITEM1"):
    at = NOW - timedelta(minutes=minutes)
    row = RedeemCode(
        game_id="zzz", code=code, first_seen_at=at, updated_at=at,
        expire_at=NOW + timedelta(hours=1),
    )
    return RadarData(generated_at=at, games={
        "zzz": GameData(name="绝区零", codes=[row]), "hsr": GameData(name="星铁"),
    }).model_dump(mode="json")


def routes(monkeypatch, feeds):
    async def get(client, method, url, **kwargs):
        reply = feeds[url]
        if isinstance(reply, Exception):
            raise reply
        if callable(reply):
            return await reply()
        return reply

    fetch = AsyncMock(side_effect=get)
    monkeypatch.setattr("src.service.request_json", fetch)
    return fetch


@pytest.mark.parametrize("winner,kind", [(MIRROR, "full"), (RAW, "legacy"), (CDN, "legacy")])
async def test_old_first_response_is_not_the_publication_clock(tmp_path, monkeypatch, winner, kind):
    feeds = {
        FULL: sample(160, "OLDRAW01") if winner == MIRROR else TimeoutError(),
        MIRROR: sample(130, "OLDCDN01"), RAW: sample(160, "OLDRAW01"),
        CDN: sample(130, "OLDCDN01"),
    }
    feeds[winner] = sample(10)
    fetch = routes(monkeypatch, feeds)
    svc = RadarService(tmp_path, fetch_mode="remote")
    view, mode = await svc.get_data()
    assert mode == "remote" and svc.snapshot.kind == kind
    assert view.content_time == NOW - timedelta(minutes=10)
    assert [c.code for c in code_list(view, NOW)] == ["NEWITEM1"]
    assert bool(view._snapshot_notice) == (kind == "legacy")
    assert sorted(c.args[2] for c in fetch.await_args_list) == sorted(feeds)
    if kind == "legacy":
        assert not svc.full_path.exists()
    # The losing response cannot reset the publication clock at the next startup.
    feeds[winner] = TimeoutError()
    restarted = RadarService(tmp_path, fetch_mode="remote")
    cached, mode = await restarted.get_data(force_refresh=True)
    assert mode == "stale" and [c.code for c in code_list(cached, NOW)] == ["NEWITEM1"]


async def test_same_stamp_prefers_complete_and_preserves_only_winner(tmp_path, monkeypatch):
    routes(monkeypatch, {
        FULL: sample(180, "OLDRAW01"), MIRROR: sample(15, "示例中文码"),
        RAW: sample(15), CDN: sample(16),
    })
    svc = RadarService(tmp_path)
    view, _ = await svc.get_data()
    assert [c.code for c in code_list(view, NOW)] == ["示例中文码"]
    assert svc.snapshot.kind == "full" and len(svc.snapshot.versions) == 1
    assert b"OLDRAW01" not in svc.full_path.read_bytes()


async def test_comparison_is_bounded_and_may_not_reduce_coverage(tmp_path, monkeypatch):
    slow_cancelled = asyncio.Event()

    async def slow():
        try:
            await asyncio.Event().wait()
        finally:
            slow_cancelled.set()

    partial = sample(5)
    del partial["games"]["hsr"]
    monkeypatch.setattr("src.service.MIRROR_BUDGET", 0.05)
    routes(monkeypatch, {
        FULL: sample(250), MIRROR: slow, RAW: partial, CDN: sample(-20),
    })
    svc = RadarService(tmp_path)
    async with asyncio.timeout(3):
        view, _ = await svc.get_data()
    assert view.content_time == NOW - timedelta(minutes=250) and slow_cancelled.is_set()
    assert "hsr" in svc.snapshot.coverage
    assert "项目快照缺少已收录游戏" in "".join(svc.snapshot.issues)


@pytest.mark.parametrize("url,age", [
    (RAW, 8), (RAW + "?key=private", 180), (RAW + ",https://example.org/custom", 180),
    (RAW.replace("Kaga33", "fork"), 180),
])
async def test_no_probes_for_fresh_primary_or_private_publishers(tmp_path, monkeypatch, url, age):
    fetch = routes(monkeypatch, {derive_v2_data_url(url.split(",")[0]): sample(age)})
    await RadarService(tmp_path, data_url=url, fetch_mode="remote").get_data()
    fetch.assert_awaited_once()


@pytest.mark.parametrize("status", [403, 429])
async def test_no_extra_requests_to_restricted_host(tmp_path, monkeypatch, status):
    req = httpx.Request("GET", FULL)
    failure = httpx.HTTPStatusError("blocked", request=req, response=httpx.Response(status))
    fetch = routes(monkeypatch, {FULL: failure, MIRROR: sample(190), CDN: sample(100)})
    view, _ = await RadarService(tmp_path, fetch_mode="remote").get_data()
    assert view.content_time == NOW - timedelta(minutes=100)
    assert [a.args[2] for a in fetch.await_args_list] == [FULL, MIRROR, CDN]


@pytest.mark.parametrize("mode", ["remote", "auto"])
@pytest.mark.parametrize("status", [403, 404])
@pytest.mark.parametrize("full,legacy", [(FULL, RAW), (MIRROR, CDN)])
async def test_denied_full_path_still_allows_required_legacy_fallback(
    tmp_path, monkeypatch, mode, status, full, legacy,
):
    failure = httpx.HTTPStatusError(
        "unavailable", request=httpx.Request("GET", full), response=httpx.Response(status),
    )
    feeds = dict.fromkeys([FULL, MIRROR, RAW, CDN], TimeoutError())
    feeds.update({full: failure, legacy: sample(10)})
    fetch = routes(monkeypatch, feeds)
    svc = RadarService(tmp_path, fetch_mode=mode)
    svc._fetch_direct = AsyncMock(side_effect=AssertionError("unexpected direct collection"))
    view, source = await svc.get_data()
    assert source == "remote" and svc.snapshot.kind == "legacy"
    assert [c.code for c in code_list(view, NOW)] == ["NEWITEM1"]
    assert [a.args[2] for a in fetch.await_args_list] == (
        [FULL, MIRROR, RAW] if legacy == RAW else [FULL, MIRROR, RAW, CDN]
    )
    svc._fetch_direct.assert_not_awaited()


async def test_rate_limit_also_skips_required_fallback_on_same_host(tmp_path, monkeypatch):
    failure = httpx.HTTPStatusError(
        "limited", request=httpx.Request("GET", FULL), response=httpx.Response(429),
    )
    fetch = routes(monkeypatch, {FULL: failure, MIRROR: TimeoutError(), CDN: sample(10)})
    view, source = await RadarService(tmp_path, fetch_mode="remote").get_data()
    assert source == "remote" and [c.code for c in code_list(view, NOW)] == ["NEWITEM1"]
    assert [a.args[2] for a in fetch.await_args_list] == [FULL, MIRROR, CDN]


@pytest.mark.parametrize("legacy", [False, True])
async def test_403_does_not_skip_an_explicit_sibling_path(tmp_path, monkeypatch, legacy):
    alt = RAW.replace("/data/", "/refs/heads/data/")
    alt_full = derive_v2_data_url(alt)
    denied = RAW if legacy else FULL
    failure = httpx.HTTPStatusError(
        "denied", request=httpx.Request("GET", denied), response=httpx.Response(403),
    )
    feeds = {FULL: TimeoutError(), alt_full: TimeoutError()} if legacy else {}
    feeds.update({denied: failure, alt if legacy else alt_full: sample(10)})
    fetch = routes(monkeypatch, feeds)
    svc = RadarService(tmp_path, data_url=f"{RAW},{alt}", fetch_mode="remote")
    view, source = await svc.get_data()
    assert source == "remote" and [c.code for c in code_list(view, NOW)] == ["NEWITEM1"]
    assert [a.args[2] for a in fetch.await_args_list] == list(feeds)
