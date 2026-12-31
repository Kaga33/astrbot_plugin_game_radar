"""The publisher may be quiet, late or unavailable. Only one needs an extra check."""

import asyncio
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from test_astrbot_plugin import _install_astrbot_stubs, _load_plugin_as_package

from src import scheduler
from src.briefing import code_list
from src.config import CN_TZ
from src.merger import ScrapeResult
from src.models import GameData, RadarData, RedeemCode
from src.service import DEFAULT_DATA_URL, RadarService, SubscriptionStore
from src.upstream import WorkflowCheck

NOW = datetime(2026, 12, 31, 16, tzinfo=CN_TZ)
MIN = timedelta(minutes=1)
LATE = WorkflowCheck(NOW, (), delayed=True)


def code(name, at=NOW):
    return RedeemCode(
        game_id="zzz", server="cn", code=name, first_seen_at=at, updated_at=at,
        expire_at=NOW + 300 * MIN,
    )


def remote(age=180, *, recovered=False):
    t = NOW - age * MIN
    codes = [code("CACHED01", NOW - 180 * MIN)]
    if recovered:
        codes.append(code("LOCAL001", t))
    return RadarData(
        generated_at=t, games={"zzz": GameData(name="绝区零", codes=codes)},
    ).model_dump(mode="json")


@pytest.fixture(autouse=True)
def clock(tmp_path, monkeypatch):
    monkeypatch.setattr("src.service.now_cn", lambda: NOW)
    monkeypatch.setattr("src.service.MANUAL_PATH", tmp_path / "empty")
    monkeypatch.setattr("src.service.request_json", AsyncMock(return_value=remote()))


@pytest.mark.parametrize("kwargs", [
    {}, {"enable_delay_fallback": True, "fetch_mode": "remote"},
    {"enable_delay_fallback": True, "data_url": DEFAULT_DATA_URL + "?secret=1"},
    {"enable_delay_fallback": True, "data_url": DEFAULT_DATA_URL + ",https://other.invalid"},
    {"enable_delay_fallback": True, "data_url": DEFAULT_DATA_URL.replace("Kaga33", "fork")},
])
async def test_default_remote_or_custom_never_start_cloud_checks(tmp_path, kwargs):
    service = RadarService(tmp_path, **kwargs)
    service._upstream.check = AsyncMock(return_value=LATE)
    service._fetch_direct = AsyncMock()
    assert (await service.get_data())[1] == "remote"
    service._upstream.check.assert_not_awaited()
    service._fetch_direct.assert_not_awaited()


@pytest.mark.parametrize("age,reply", [
    (10, LATE), (180, WorkflowCheck(NOW, ())), (180, WorkflowCheck(NOW, (), available=False)),
    (180, RuntimeError("private")),
])
async def test_unchanged_data_requires_independent_evidence(tmp_path, monkeypatch, age, reply):
    service = RadarService(tmp_path, enable_delay_fallback=True)
    probe = AsyncMock(side_effect=[reply])
    service._upstream.check = probe
    service._fetch_direct = AsyncMock()
    monkeypatch.setattr("src.service.request_json", AsyncMock(return_value=remote(age)))
    assert (await service.get_data())[1] == "remote"
    assert probe.await_count == int(age > 10)
    service._fetch_direct.assert_not_awaited()
    assert service.health.last_supplement is None


async def test_delay_check_shared_no_llm_and_no_duplicate_after_remote_returns(
    tmp_path, monkeypatch,
):
    store = SubscriptionStore(tmp_path, clock=lambda: NOW)
    store.subscribe_targets("one", {"zzz": ["cn"]})
    store.subscribe_targets("two", {"zzz": ["global"]})
    assert not scheduler.plan(store, RadarData.model_validate(remote()), NOW)
    seen = []

    async def collect(adapter):
        assert adapter.llm is None
        seen.append(adapter.game_id)
        rows = [code("LOCAL001")] if adapter.game_id == "zzz" else []
        return adapter.game_id, ScrapeResult(codes=rows, maintenance=[])

    monkeypatch.setattr("src.service.run_adapter", collect)
    service = RadarService(tmp_path, enable_delay_fallback=True, llm_parser=object())
    service._upstream.check = AsyncMock(return_value=LATE)
    results = await asyncio.gather(*(service.get_data() for _ in range(4)))
    assert [mode for _, mode in results] == ["direct", "cache", "cache", "cache"]
    assert seen.count("zzz") == 1 and service.health.last_supplement == NOW
    service._upstream.check.assert_awaited_once()
    first = results[0][0]
    assert {row.code for row in code_list(first, NOW)} == {"CACHED01", "LOCAL001"}
    job, = scheduler.plan(store, first, NOW)
    assert job.umo == "one" and job.topic == "codes" and len(job.keys) == 1
    scheduler.finish(store, job, NOW)

    # Repeated pulls of the unchanged version must preserve the direct find.
    second = RadarService(tmp_path, enable_delay_fallback=True)
    second._upstream.check = AsyncMock(return_value=LATE)
    monkeypatch.setattr("src.service.now_cn", lambda: NOW + 59 * MIN)
    protected, mode = await second.get_data(force_refresh=True)
    assert mode == "stale" and "LOCAL001" in {c.code for c in code_list(protected, NOW)}
    assert not scheduler.plan(store, protected, NOW + 59 * MIN)
    second._upstream.check.assert_not_awaited()
    monkeypatch.setattr("src.service.now_cn", lambda: NOW + 60 * MIN)
    assert (await second.get_data(force_refresh=True))[1] == "direct"
    assert seen.count("zzz") == 2
    second._upstream.check.assert_awaited_once()
    now = NOW + 70 * MIN
    monkeypatch.setattr("src.service.now_cn", lambda: now)
    monkeypatch.setattr(
        "src.service.request_json", AsyncMock(return_value=remote(-61, recovered=True)),
    )
    restored, mode = await second.get_data(force_refresh=True)
    assert mode == "remote" and second.snapshot.kind == "full"
    assert not scheduler.plan(SubscriptionStore(tmp_path), restored, now)
    assert restored.games["zzz"].codes[-1].first_seen_at != NOW
    assert "LOCAL001" in {c.code for c in code_list(restored, now)}


async def test_full_failure_keeps_usable_remote_and_persistent_cooldown(tmp_path, monkeypatch):
    async def down(adapter):
        return adapter.game_id, ScrapeResult()

    monkeypatch.setattr("src.service.run_adapter", down)
    svc = RadarService(tmp_path, enable_delay_fallback=True)
    svc._upstream.check = AsyncMock(return_value=LATE)
    data, mode = await svc.get_data()
    assert mode == "remote" and len(code_list(data, NOW)) == 1
    assert svc.snapshot.kind == "full"
    assert "失败" in "".join(svc.diagnostics())
    restored = RadarService(tmp_path, enable_delay_fallback=True)
    restored._upstream.check = AsyncMock(return_value=LATE)
    restored._fetch_direct = AsyncMock()
    assert (await restored.get_data(force_refresh=True))[1] == "remote"
    restored._fetch_direct.assert_not_awaited()
    restored._upstream.check.assert_not_awaited()


async def test_cancellation_preserves_a_valid_cache_without_a_second_crawl(tmp_path):
    svc = RadarService(tmp_path, enable_delay_fallback=True)
    svc._upstream.check = AsyncMock(return_value=LATE)
    started = asyncio.Event()

    async def wait(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()

    svc._fetch_direct = wait
    task = asyncio.create_task(svc.get_data())
    async with asyncio.timeout(3):
        await started.wait()
    assert svc.cached_view().games["zzz"].codes
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    restarted = RadarService(tmp_path, enable_delay_fallback=True)
    assert restarted.health.last_supplement == NOW
    assert restarted.snapshot.kind == "full"
    assert (await restarted.get_data())[1] == "cache"


def test_plugin_setting_requires_explicit_auto_opt_in(tmp_path, monkeypatch):
    _install_astrbot_stubs(monkeypatch, tmp_path)
    mod = _load_plugin_as_package(monkeypatch)
    for mode, flag, allowed in [
        ("auto", "true", True), ("auto", "false", False), ("remote", True, False),
        ("direct", True, False), ("auto", None, False),
    ]:
        plugin = mod.GameRadarPlugin(mod.Context(), {
            "fetch_mode": mode, "enable_delay_fallback": flag,
        })
        assert plugin.service.enable_delay_fallback is allowed
