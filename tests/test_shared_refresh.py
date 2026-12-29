"""Concurrent interactive reads, slow connections and plugin teardown."""

import asyncio
import sys
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_astrbot_plugin import _collect, _install_astrbot_stubs, _load_plugin_as_package
from test_plugin_resilience import NOW, _data


@pytest.fixture
def slow(tmp_path, monkeypatch):
    _install_astrbot_stubs(monkeypatch, tmp_path)
    module = _load_plugin_as_package(monkeypatch)
    service = sys.modules[module.RadarService.__module__]
    monkeypatch.setattr(module, "now_cn", lambda: NOW)
    monkeypatch.setattr(service, "now_cn", lambda: NOW)
    # Expire the interactive deadline deterministically. Tests that need
    # a waiting caller below re-enable the wait until their event fires.
    monkeypatch.setattr(module, "_CARD_DATA_TIMEOUT_SECONDS", 0.0)
    plugin = module.GameRadarPlugin(module.Context(), {"fetch_mode": "remote"})
    started, finish = asyncio.Event(), asyncio.Event()
    latest = service.RadarData.model_validate_json(_data(3).model_dump_json())

    async def fetch(now):
        started.set()
        await finish.wait()
        return latest

    plugin.service._fetch_remote = AsyncMock(side_effect=fetch)
    plugin.service._fetch_direct = AsyncMock(side_effect=AssertionError("remote-only"))
    return module, plugin, started, finish, latest


async def _run(module, plugin, command):
    event = module.AstrMessageEvent(message_str=f"/radar {command}")
    return await _collect(plugin.cmd_radar(event))


async def test_first_sync_is_shared_and_never_sends_a_second_reply(slow):
    module, plugin, _, finish, _ = slow
    plugin.context.send_message = AsyncMock()
    queries = ["今日 text", "兑换码 绝区零", "维护", "查码 CODE0001", "临期", "绝区零"]
    try:
        results = await asyncio.wait_for(
            asyncio.gather(*[_run(module, plugin, q) for q in queries * 3]), 2,
        )
        assert all(r == [module._SYNC_WAIT] for r in results)
        assert await plugin._fetch_card_data() == (None, "unavailable")
        assert await _run(module, plugin, "refresh") == [module._SYNC_WAIT]
        assert "后台同步进行中" in (await _run(module, plugin, "doctor"))[0]
        assert await plugin.query_game_radar(module.AstrMessageEvent()) == module._SYNC_WAIT
        pending = plugin._sync_task
        assert not pending.done()
        plugin.service._fetch_remote.assert_awaited_once()
        finish.set()
        await asyncio.wait_for(pending, 2)
        assert plugin._sync_task is None
        assert "后台同步进行中" not in (await _run(module, plugin, "doctor"))[0]
        assert "CODE0002" in (await _run(module, plugin, "兑换码 绝区零 text"))[0]
        plugin.service._fetch_remote.assert_awaited_once()
        plugin.service._fetch_direct.assert_not_awaited()
        plugin.context.send_message.assert_not_awaited()
    finally:
        await plugin.terminate()


async def test_slow_refresh_recomputes_expiry_without_touching_freshness_or_pure_codes(slow):
    module, plugin, _, finish, latest = slow
    service = plugin.service
    cached = latest.model_copy(deep=True)
    cached.games["zzz"].codes.pop()
    cached.games["zzz"].codes[0].expire_at = NOW
    checked = NOW - timedelta(hours=2)
    service._save_cache(cached, checked)
    original = service.cache_path.read_bytes()
    try:
        for command in (
            "今日 text", "兑换码 绝区零 text", "维护 text", "绝区零 text",
            "维护历史", "临期 7天", "未领 text", "查码 CODE0001",
        ):
            lines = await asyncio.wait_for(_run(module, plugin, command), 2)
            text = "\n".join(lines)
            assert "缓存" in text and "同步" in text, (command, lines)
            assert "CODE0000" not in text and "CODE0002" not in text
        assert "CODE0001" in (await _run(module, plugin, "兑换码 绝区零 text"))[-1]
        assert await _run(module, plugin, "refresh") == [module._SYNC_WAIT]
        preview, source = await plugin._fetch_card_data()
        assert source == module._SYNCING and not preview._snapshot_notice
        assert preview.games["zzz"].codes[-1].status == "expired"
        for topic in ("codes", "maintenance", "all"):
            answer = await plugin.query_game_radar(module.AstrMessageEvent(), "绝区零", topic)
            assert "缓存" in answer and "CODE0000" not in answer
        assert service.get_last_checked_at() == checked
        assert service.cache_path.read_bytes() == original
        assert service._memory_data.games["zzz"].codes[0].status == "active"
        assert service._lock.locked()
        pending = plugin._sync_task
        finish.set()
        await asyncio.wait_for(pending, 2)
        assert service.get_last_checked_at() == NOW
        service._fetch_remote.assert_awaited_once()
        assert "CODE0002" in (await _run(module, plugin, "兑换码 绝区零 text"))[0]
    finally:
        await plugin.terminate()


async def test_stopping_one_waiter_does_not_cancel_the_refresh_or_the_scheduler(
    slow, monkeypatch,
):
    module, plugin, started, finish, latest = slow
    monkeypatch.setattr(module, "_CARD_DATA_TIMEOUT_SECONDS", 60.0)
    plugin.context.send_message = AsyncMock(return_value=True)
    plugin.subscriptions.subscribe_targets("queue", {"zzz": ["global"]})
    caller = asyncio.create_task(plugin._read_radar())
    try:
        await asyncio.wait_for(started.wait(), 2)
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        monkeypatch.setattr(module, "_CARD_DATA_TIMEOUT_SECONDS", 0.0)
        push = asyncio.create_task(plugin._push_once())
        assert await _run(module, plugin, "今日 text") == [module._SYNC_WAIT]
        assert not push.done() and not plugin.subscriptions.initialized
        finish.set()
        assert await asyncio.wait_for(push, 2) == 0
        assert plugin.subscriptions.initialized
        assert plugin.service._memory_data == latest
        plugin.service._fetch_remote.assert_awaited_once()
        plugin.context.send_message.assert_not_awaited()
    finally:
        await plugin.terminate()


async def test_force_refresh_joins_a_network_call_but_does_not_accept_a_cache_hit(
    slow, monkeypatch,
):
    module, plugin, started, _, latest = slow
    monkeypatch.setattr(module, "_CARD_DATA_TIMEOUT_SECONDS", 60.0)
    ordinary = asyncio.Event()

    async def get(*, force_refresh=False):
        if not force_refresh:
            started.set()
            await ordinary.wait()
            return latest, "cache"
        return latest, "remote"

    plugin.service.get_data = AsyncMock(side_effect=get)
    first = asyncio.create_task(plugin._read_radar())
    await asyncio.wait_for(started.wait(), 2)
    other = asyncio.create_task(plugin._read_radar(force_refresh=True))
    await asyncio.sleep(0)
    ordinary.set()
    assert [row[1] for row in await asyncio.gather(first, other)] == ["cache", "remote"]
    assert plugin.service.get_data.await_count == 2


@pytest.mark.parametrize("replace", [False, True])
async def test_unload_or_reinstall_stops_pending_refresh_without_a_push_loop(slow, replace):
    module, plugin, _, _, _ = slow
    assert await _run(module, plugin, "今日 text") == [module._SYNC_WAIT]
    task = plugin._sync_task
    assert task is not None and plugin._push_task is None
    if replace:
        plugin.context.get_registered_star = lambda _: SimpleNamespace(star_cls=plugin)
        new = module.GameRadarPlugin(plugin.context)
        await new.initialize()
        await new.terminate()
    else:
        await plugin.terminate()
    assert task.cancelled() and plugin._sync_task is None
    assert not plugin.service._lock.locked() and not plugin.service.cache_path.exists()


@pytest.mark.parametrize("bundled", [False, True])
async def test_background_failure_is_consumed_and_does_not_poison_the_next_request(
    slow, tmp_path, monkeypatch, bundled,
):
    module, plugin, _, finish, latest = slow
    service = sys.modules[module.RadarService.__module__]
    # A CLI snapshot in the developer's checkout is absent from a release ZIP.
    # Exercise both scenarios using only files owned by this test.
    fallback = tmp_path / "bundled.json"
    plugin.service.bundled_latest_path = fallback
    if bundled:
        fallback.write_text(_data(2).model_dump_json(), encoding="utf-8")

    async def failed(*args):
        await finish.wait()
        raise ValueError("secret-from-provider")

    plugin.service._fetch_remote = AsyncMock(side_effect=failed)
    assert await _run(module, plugin, "今日 text") == [module._SYNC_WAIT]
    finish.set()
    await asyncio.wait({plugin._sync_task}, timeout=1)
    assert plugin._sync_task is None
    plugin.service._fetch_remote = AsyncMock(return_value=latest)
    if bundled:
        cached = await _run(module, plugin, "兑换码 绝区零 text")
        assert "CODE0001" in cached[0] and "CODE0002" not in cached[0] and "secret" not in cached[0]
        plugin.service._fetch_remote.assert_not_awaited()
        later = NOW + service.FALLBACK_FAIL_COOLDOWN
        monkeypatch.setattr(module, "now_cn", lambda: later)
        monkeypatch.setattr(service, "now_cn", lambda: later)
    result = await _run(module, plugin, "兑换码 绝区零 text")
    assert "CODE0002" in result[0] and "secret" not in result[0]
    plugin.service._fetch_remote.assert_awaited_once()


async def test_slow_refresh_retains_legacy_notice_and_onebot_pure_code_nodes(slow):
    from test_astrbot_plugin import _extract_forward_nodes

    module, plugin, _, _, data = slow
    service = plugin.service
    service.snapshot.kind = "legacy"
    service.snapshot.coverage = ["zzz"]
    service.snapshot.full_at = NOW - timedelta(hours=3)
    service.snapshot.published_at = NOW - timedelta(hours=2)
    service._save_cache(data, NOW - timedelta(hours=2))
    try:
        event = module.AstrMessageEvent(message_str="/兑换码 绝区零 国际服")
        intro, chain = await _collect(plugin.cmd_codes(event))
        assert "缓存" in intro and "兼容数据，中文码暂无法确认" in intro
        assert [row[2] for row in _extract_forward_nodes(chain)[1:]] == ["CODE0001", "CODE0002"]
        result, = await _run(module, plugin, "已领 测试中文码 绝区零 国服")
        assert "中文码暂无法确认" in result and "未修改" in result
        assert not plugin.claims.path.exists()
        published = service.snapshot.published_at
        cached = service.cached_view()
        assert cached.content_time == published and set(cached.games) == {"zzz"}
    finally:
        await plugin.terminate()
