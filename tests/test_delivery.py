import sys
from datetime import datetime, timedelta
from types import ModuleType
from unittest.mock import AsyncMock, Mock

import pytest
from test_astrbot_plugin import (
    _collect,
    _extract_forward_nodes,
    _install_astrbot_stubs,
    _load_plugin_as_package,
)

from src import scheduler
from src.config import CN_TZ
from src.delivery import Preferences
from src.models import GameData, MaintenanceInfo, RadarData, RedeemCode
from src.service import SubscriptionStore

NOW = datetime(2026, 12, 27, 21, 30, tzinfo=CN_TZ)
MIN = timedelta(minutes=1)
DAY = timedelta(days=1)


def snapshot(count=2, *, maint=False, lifetime=DAY * 3):
    window = MaintenanceInfo(
        game_id="zzz", title="维护公告", status="upcoming", start_time=NOW + MIN * 60,
        end_time=NOW + MIN * 70, updated_at=NOW, compensation="菲林×50",
    )
    game = GameData(
        name="绝区零",
        codes=[
            RedeemCode(
                game_id="zzz", code=f"CODE{i:04}", first_seen_at=NOW, updated_at=NOW,
                rewards=f"菲林×{count - i}", expire_at=NOW + lifetime if lifetime else None,
            )
            for i in range(count)
        ],
        maintenance=[window] if maint else [],
    )
    return RadarData(generated_at=NOW, games={"zzz": game})


def test_legacy_first_sync_recovers_only_new_chinese_codes_across_restarts(tmp_path):
    store = SubscriptionStore(tmp_path)
    store.subscribe_targets("group", {"zzz": ["cn"]})
    legacy = snapshot(1)
    legacy.generated_at = NOW - DAY
    legacy._snapshot_notice = "兼容数据，中文码暂无法确认"
    assert not scheduler.plan(store, legacy, NOW)
    # Multiple v1 reads and a partial direct recovery must not shift the boundary.
    assert not scheduler.plan(store, legacy, NOW + MIN * 2)
    assert not scheduler.plan(store, snapshot(1), NOW + MIN * 3)
    full = snapshot(5)
    old, fresh, reissued = full.games["zzz"].codes[2:]
    old.code = "旧码归来"
    fresh.code = "真正新码"
    fresh.first_seen_at = NOW + MIN
    reissued.code = "官方重发"
    reissued.tags = ["官方重发 2026-12-27 21:32:00"]
    reissued.source_url = "https://example.invalid/issue"
    reissued.first_seen_at = NOW + MIN * 3
    restored = SubscriptionStore(tmp_path)
    (job,) = scheduler.plan(restored, full, NOW + MIN * 4)
    assert set(job.keys) == {
        scheduler.event_key(c, "codes") for c in (full.games["zzz"].codes[1], fresh, reissued)
    }
    assert "zzz:cn:旧码归来" in SubscriptionStore(tmp_path).pushed_codes
    assert not scheduler.plan(SubscriptionStore(tmp_path), full, NOW + MIN * 5)


def test_legacy_interruption_after_full_baseline_does_not_hide_codes(tmp_path):
    store = SubscriptionStore(tmp_path)
    store.subscribe_targets("group", {"zzz": ["cn"]})
    assert not scheduler.plan(store, snapshot(0), NOW)
    legacy = snapshot(0)
    legacy._snapshot_notice = "兼容数据，中文码暂无法确认"
    assert not scheduler.plan(store, legacy, NOW + MIN * 3)
    full = snapshot(1)
    full.games["zzz"].codes[0].code = "刚刚上架"
    full.games["zzz"].codes[0].first_seen_at = NOW + MIN
    assert len(scheduler.plan(SubscriptionStore(tmp_path), full, NOW + MIN * 5)) == 1


def test_legacy_baseline_follows_transaction_and_last_unsubscribe(tmp_path, monkeypatch):
    store = SubscriptionStore(tmp_path)
    store.subscribe_targets("group", {"zzz": ["cn"]})
    legacy = snapshot(0)
    legacy._snapshot_notice = "兼容数据，中文码暂无法确认"
    with monkeypatch.context() as patch:
        patch.setattr(store, "_save", Mock(side_effect=OSError))
        with pytest.raises(OSError):
            scheduler.plan(store, legacy, NOW)
    assert not store.initialized and store.legacy_baseline_at is None
    assert not scheduler.plan(store, legacy, NOW)
    store.unsubscribe("group")
    assert SubscriptionStore(tmp_path).legacy_baseline_at is None
    store.subscribe_targets("other", {"zzz": ["cn"]})
    assert not scheduler.plan(store, snapshot(0), NOW + MIN)
    assert store.legacy_baseline_at is None


async def test_damaged_file_pauses_push_and_blocks_subscription_changes(tmp_path, monkeypatch):
    _install_astrbot_stubs(monkeypatch, tmp_path)
    module = _load_plugin_as_package(monkeypatch)
    path = tmp_path / "subscriptions.json"
    damaged = b'{"targets":{"private-session":'
    path.write_bytes(damaged)
    plugin = module.GameRadarPlugin(module.Context())
    plugin.service.get_data = AsyncMock()
    assert await plugin._push_once() == 0
    for command in ("sub 绝区零", "unsub", "subs", "推送设置 日报 09:00", "doctor"):
        event = module.AstrMessageEvent(message_str=f"/radar {command}", is_admin=True)
        (message,) = await _collect(plugin.cmd_radar(event))
        assert "保留原文件" in message and "private-session" not in message
    assert path.read_bytes() == damaged
    plugin.service.get_data.assert_not_awaited()


@pytest.fixture
def setup(tmp_path, monkeypatch):
    _install_astrbot_stubs(monkeypatch, tmp_path)
    module = _load_plugin_as_package(monkeypatch)
    clock = [NOW]
    monkeypatch.setattr(module, "now_cn", lambda: clock[0])

    def build(data, *, group=True):
        plugin = module.GameRadarPlugin(module.Context())
        plugin.service.get_data = AsyncMock(return_value=(data, "remote"))
        plugin.html_render = AsyncMock(return_value="https://example.invalid/card.jpg")
        if not plugin.subscriptions.targets:
            for name in ("bad", "healthy"):
                plugin.subscriptions.subscribe_targets(
                    name, {"zzz": ["cn"]}, platform_name="aiocqhttp" if group else "other",
                )
            plugin.subscriptions.compute_push_payloads(snapshot(0))
        return plugin

    return module, build, clock


@pytest.fixture
def onebot(monkeypatch):
    """Match aiocqhttp 1.4's public error contract without a runtime dependency."""
    host = ModuleType("aiocqhttp")
    errors = ModuleType("aiocqhttp.exceptions")

    class ActionFailed(RuntimeError):
        def __init__(self, result):
            self.result = result

    errors.ActionFailed = ActionFailed
    errors.NetworkError = type("NetworkError", (OSError,), {})
    errors.HttpFailed = type("HttpFailed", (RuntimeError,), {})
    errors.ApiNotAvailable = type("ApiNotAvailable", (Exception,), {})
    host.exceptions = errors
    monkeypatch.setitem(sys.modules, "aiocqhttp", host)
    monkeypatch.setitem(sys.modules, "aiocqhttp.exceptions", errors)
    return errors


async def test_onebot_explicit_refusal_retries_only_the_rejected_group(setup, onebot):
    _, build, clock = setup
    data = snapshot()
    plugin = build(data)

    async def send(umo, chain):
        if umo == "bad":
            raise onebot.ActionFailed({"status": "failed", "retcode": 100, "msg": "sensitive"})
        return True

    plugin.context.send_message = AsyncMock(side_effect=send)
    assert await plugin._push_once() == 1
    state = plugin.subscriptions.delivery["bad"]
    assert not state.uncertain and len(state.pending) == 2
    assert "sensitive" not in plugin.subscriptions.path.read_text(encoding="utf-8")
    clock[0] += MIN
    plugin = build(data)
    plugin.context.send_message = AsyncMock(return_value=True)
    assert await plugin._push_once() == 1
    plugin.context.send_message.assert_awaited_once()
    assert plugin.context.send_message.await_args.args[0] == "bad"
    assert not plugin.subscriptions.delivery["bad"].pending


@pytest.mark.parametrize("step", ["intro", "forward", "card", "pure", "fallback"])
async def test_onebot_network_timeout_stops_at_that_step(setup, onebot, step):
    _, build, clock = setup
    plugin = build(snapshot())
    plugin.subscriptions.unsubscribe("healthy")
    replies = {
        "intro": [], "forward": [True], "card": [True, False],
        "pure": [True, False, True], "fallback": [True, False, True, False],
    }[step]
    replies.append(onebot.NetworkError("WebSocket API call timeout"))
    plugin.context.send_message = AsyncMock(side_effect=replies)
    assert await plugin._push_once() == 0
    assert plugin.context.send_message.await_count == len(replies)
    state = plugin.subscriptions.delivery["bad"]
    assert state.uncertain == 1 and not state.pending
    clock[0] += MIN * 10
    assert await plugin._push_once() == 0
    assert plugin.context.send_message.await_count == len(replies)


@pytest.mark.parametrize("kind", ["HttpFailed", "ApiNotAvailable", "ActionFailed"])
async def test_onebot_ambiguous_errors_in_private_chat_never_trigger_fallback(setup, onebot, kind):
    _, build, _ = setup
    plugin = build(snapshot(), group=False)
    plugin.subscriptions.unsubscribe("healthy")
    error = getattr(onebot, kind)({"status": "async"})
    plugin.context.send_message = AsyncMock(side_effect=error)
    assert await plugin._push_once() == 0
    plugin.context.send_message.assert_awaited_once()
    assert plugin.subscriptions.delivery["bad"].uncertain == 1


async def test_unconfirmed_llm_forward_does_not_repeat_codes_in_the_reply(setup, onebot):
    module, build, _ = setup
    plugin = build(snapshot(59))
    plugin.context.send_message = AsyncMock(side_effect=[True, onebot.NetworkError()])
    event = module.AstrMessageEvent("bad")
    note = await plugin.query_game_radar(event, topic="codes")
    assert "未确认" in note and "CODE0" not in note
    assert plugin.context.send_message.await_count == 2


async def test_two_groups_refusal_is_retried_only_in_bad_group_after_restart(setup):
    module, build, clock = setup
    data = snapshot()
    plugin = build(data)
    attempts = []

    async def send(target, chain):
        attempts.append(target)
        return target == "healthy"

    plugin.context.send_message = send
    assert await plugin._push_once() == 1
    assert attempts.count("healthy") == 2 and attempts.count("bad") >= 3
    assert plugin.html_render.await_count == 1  # one identical overview across both groups
    assert len(plugin.subscriptions.delivery["bad"].pending) == 2
    assert not plugin.subscriptions.delivery["healthy"].pending
    assert "宿主返回成功" in plugin.subscriptions.delivery_summary("healthy")
    assert "明确拒收" in plugin.subscriptions.delivery_summary("bad")
    assert "下次补发最早 12-27 21:31:00" in plugin.subscriptions.delivery_summary("bad")
    plugin = build(data)
    plugin.context.send_message = AsyncMock(return_value=True)
    assert await plugin._push_once() == 0  # backoff, even after restart
    clock[0] += MIN
    assert await plugin._push_once() == 1
    target, chain = plugin.context.send_message.await_args.args
    assert target == "bad"
    nodes = _extract_forward_nodes(chain.chain)
    assert [row[2] for row in nodes[1:]] == ["CODE0000", "CODE0001"]
    assert plugin.context.send_message.await_count == 1
    assert "成功补发 1 批" in plugin.subscriptions.delivery_summary("bad")
    assert await plugin._push_once() == 0
    assert not build(data).subscriptions.delivery["bad"].pending
    report, = await _collect(plugin.cmd_radar(module.AstrMessageEvent("bad", "/radar doctor")))
    assert "待补发 0 项" in report and "healthy" not in report
    assert "最近新码推送 12-27 21:31:00 · 第 1 次补发 · 宿主返回成功" in report
    assert "CODE0000" not in report and "下次补发" not in report


async def test_receipts_batch_all_successes_and_survive_reload(setup, monkeypatch):
    _, build, _ = setup
    data = snapshot(maint=True)
    plugin = build(data)
    plugin.context.send_message = AsyncMock(return_value=True)
    writer = Mock(wraps=plugin.subscriptions.save_receipts)
    monkeypatch.setattr(plugin.subscriptions, "save_receipts", writer)
    assert await plugin._push_once() == 2
    writer.assert_called_once_with()
    restored = build(data)
    for target in ("bad", "healthy"):
        summary = restored.subscriptions.delivery_summary(target)
        assert "最近新码推送" in summary and "最近维护推送" in summary
        assert summary.count("宿主返回成功") == 2 and "CODE0000" not in summary
    assert await restored._push_once() == 0


async def test_receipt_disk_error_does_not_block_next_target(setup, monkeypatch):
    _, build, clock = setup
    data = snapshot()
    plugin = build(data)
    store = plugin.subscriptions
    original = store._save

    async def send(target, chain):
        if target == "bad":
            monkeypatch.setattr(store, "_save", Mock(side_effect=OSError("disk full")))
            return False
        return True

    plugin.context.send_message = AsyncMock(side_effect=send)
    assert await plugin._push_once() == 1
    assert len(store.delivery["bad"].pending) == 2
    assert "宿主返回成功" in store.delivery_summary("healthy")
    monkeypatch.setattr(store, "_save", original)
    clock[0] += MIN
    plugin.context.send_message = AsyncMock(return_value=True)
    assert await plugin._push_once() == 1
    assert [call.args[0] for call in plugin.context.send_message.await_args_list] == ["bad"]


async def test_rejected_second_batch_only_retries_suffix_never_the_overview(setup):
    _, build, clock = setup
    data = snapshot(107)
    plugin = build(data)
    plugin.subscriptions.unsubscribe("healthy")
    # Intro, first 50, second batch rejected, second batch text rejected.
    plugin.context.send_message = AsyncMock(side_effect=[True, True, False, False])
    assert await plugin._push_once() == 0
    assert len(plugin.subscriptions.delivery["bad"].pending) == 57
    clock[0] += MIN
    plugin = build(data)
    plugin.context.send_message = AsyncMock(return_value=True)
    assert await plugin._push_once() == 1
    calls = plugin.context.send_message.await_args_list
    assert len(calls) == 2
    nodes = [r for call in calls for r in _extract_forward_nodes(call.args[1].chain)]
    assert [r[2] for r in nodes] == [f"CODE{i:04}" for i in range(50, 107)]
    plugin.html_render.assert_not_awaited()


async def test_deadline_and_unsubscribe_remove_queued_items(setup):
    _, build, clock = setup
    plugin = build(snapshot(lifetime=MIN), group=False)
    plugin.context.send_message = AsyncMock(return_value=False)
    assert await plugin._push_once() == 0
    plugin.subscriptions.unsubscribe("healthy")
    clock[0] += MIN
    assert "healthy" not in plugin.subscriptions.delivery
    plugin.context.send_message = AsyncMock(return_value=True)
    assert await plugin._push_once() == 0
    plugin.context.send_message.assert_not_awaited()
    assert not plugin.subscriptions.delivery["bad"].pending


async def test_timeout_unknown_never_queued_and_explicit_retries_stop(setup):
    _, build, clock = setup
    plugin = build(snapshot(), group=False)

    async def send(target, chain):
        if target == "healthy":
            raise TimeoutError("unconfirmed")
        return False

    plugin.context.send_message = AsyncMock(side_effect=send)
    for minute in (0, 1, 2, 6, 7, 60):
        clock[0] = NOW + MIN * minute
        assert await plugin._push_once() == 0
    attempts = [call.args[0] for call in plugin.context.send_message.await_args_list]
    assert attempts.count("bad") == 6 and attempts.count("healthy") == 1
    assert plugin.subscriptions.delivery["bad"].exhausted == 1
    assert plugin.subscriptions.delivery["healthy"].uncertain == 1
    assert all(not state.pending for state in plugin.subscriptions.delivery.values())


def store_for(tmp_path, *options):
    store = SubscriptionStore(tmp_path)
    store.subscribe("one", ["zzz"])
    for setting in options:
        store.configure("one", setting, NOW)
    assert scheduler.plan(store, snapshot(0), NOW) == []
    return store


async def test_private_retry_never_sends_an_already_accepted_image(setup):
    _, build, clock = setup
    data = snapshot()
    plugin = build(data, group=False)
    plugin.subscriptions.unsubscribe("healthy")
    plugin.context.send_message = AsyncMock(side_effect=[True, False, False])
    assert await plugin._push_once() == 0
    clock[0] += MIN
    plugin = build(data, group=False)
    plugin.context.send_message = AsyncMock(return_value=True)
    assert await plugin._push_once() == 1
    plugin.html_render.assert_not_awaited()
    plugin.context.send_message.assert_awaited_once()
    assert plugin.context.send_message.await_args.args[1].parts == ["CODE0000\nCODE0001"]


async def test_group_quiet_hours_start_between_batches_keeps_unsent_suffix(setup):
    _, build, clock = setup
    data = snapshot(107)
    plugin = build(data)
    plugin.subscriptions.unsubscribe("healthy")
    plugin.subscriptions.configure("bad", "免打扰 21:31-22:00", NOW)

    async def send(umo, chain):
        if _extract_forward_nodes(chain.chain):
            clock[0] = NOW + MIN
        return True

    plugin.context.send_message = AsyncMock(side_effect=send)
    await plugin._push_once()
    assert plugin.context.send_message.await_count == 2
    plugin = build(data)
    state = plugin.subscriptions.delivery["bad"]
    assert len(state.pending) == 57 and all(not p.attempt for p in state.pending.values())
    plugin.context.send_message = AsyncMock(return_value=True)
    assert await plugin._push_once() == 0
    clock[0] = NOW + MIN * 30
    assert await plugin._push_once() == 1
    calls = plugin.context.send_message.await_args_list
    assert len(calls) == 2
    nodes = [r for call in calls for r in _extract_forward_nodes(call.args[1].chain)]
    assert [r[2] for r in nodes] == [f"CODE{i:04}" for i in range(50, 107)]
    plugin.html_render.assert_not_awaited()
    assert not build(data).subscriptions.delivery["bad"].pending


@pytest.mark.parametrize("step", ["render", "intro"])
async def test_quiet_hours_before_first_batch_do_not_repeat_intro(setup, step):
    _, build, clock = setup
    data = snapshot()
    plugin = build(data)
    plugin.subscriptions.unsubscribe("healthy")
    plugin.subscriptions.configure("bad", "免打扰 21:31-22:00", NOW)

    async def cross(*args, **kwargs):
        clock[0] = NOW + MIN
        return "https://example.invalid/test.jpg" if step == "render" else True

    plugin.context.send_message = AsyncMock(return_value=True)
    if step == "render":
        plugin.html_render = AsyncMock(side_effect=cross)
    else:
        plugin.context.send_message.side_effect = cross
    assert not await plugin._push_once()
    assert plugin.context.send_message.await_count == (0 if step == "render" else 1)
    plugin = build(data)
    assert len(plugin.subscriptions.delivery["bad"].pending) == 2
    clock[0] = NOW + MIN * 30
    plugin.context.send_message = AsyncMock(return_value=True)
    assert await plugin._push_once() == 1
    assert plugin.context.send_message.await_count == (2 if step == "render" else 1)
    _, chain = plugin.context.send_message.await_args.args
    nodes = _extract_forward_nodes(chain.chain)
    assert [node[2] for node in nodes[1:]] == ["CODE0000", "CODE0001"]


async def test_private_quiet_between_image_and_text_and_before_next_group(setup):
    _, build, clock = setup
    data = snapshot()
    plugin = build(data, group=False)
    for target in plugin.subscriptions.targets:
        plugin.subscriptions.configure(target, "免打扰 21:31-22:00", NOW)

    async def send(umo, chain):
        clock[0] = NOW + MIN
        return True

    plugin.context.send_message = AsyncMock(side_effect=send)
    assert not await plugin._push_once()
    assert plugin.context.send_message.await_count == 1
    plugin = build(data, group=False)
    assert all(len(state.pending) == 2 for state in plugin.subscriptions.delivery.values())
    clock[0] = NOW + MIN * 30
    plugin.context.send_message = AsyncMock(return_value=True)
    assert await plugin._push_once() == 2
    again = plugin.context.send_message.await_args_list
    assert [call.args[0] for call in again] == ["bad", "healthy", "healthy"]
    assert again[0].args[1].parts == ["CODE0000\nCODE0001"]
    assert not await plugin._push_once()


async def test_refresh_payload_when_only_one_code_expires_during_render(setup):
    _, build, clock = setup
    data = snapshot()
    data.games["zzz"].codes[0].expire_at = NOW + MIN
    plugin = build(data)
    plugin.subscriptions.unsubscribe("healthy")

    async def render(*args, **kwargs):
        clock[0] += MIN
        return "https://example.invalid/card.jpg"

    plugin.html_render = AsyncMock(side_effect=render)
    plugin.context.send_message = AsyncMock(return_value=True)
    assert await plugin._push_once() == 1
    assert plugin.html_render.await_count == 2
    assert "CODE0000" not in plugin.html_render.await_args.args[0]
    nodes = _extract_forward_nodes(plugin.context.send_message.await_args.args[1].chain)
    assert [row[2] for row in nodes[1:]] == ["CODE0001"]


def test_new_short_lived_codes_never_trigger_two_notices(tmp_path):
    store = store_for(tmp_path, "临期 1天")
    data = snapshot(lifetime=MIN * 10)
    job, = scheduler.plan(store, data, NOW)
    assert job.topic == "codes"
    scheduler.finish(store, job, NOW, refused=True)
    retry, = scheduler.plan(SubscriptionStore(tmp_path), data, NOW + MIN)
    assert retry.topic == "codes" and retry.attempt == 1
    assert not scheduler.plan(SubscriptionStore(tmp_path), data, NOW + 2 * MIN)


def test_deadline_rechecked_before_sending_scheduled_text(tmp_path):
    store = store_for(tmp_path)
    data = snapshot(lifetime=MIN)
    scheduler.plan(store, data, NOW)
    store.configure("one", "临期 1天", NOW)
    job, = scheduler.plan(store, data, NOW)
    assert scheduler.current_text(job, store, data, NOW) == job.text
    assert not scheduler.current_text(job, store, data, NOW + MIN)


def test_rejected_disk_change_keeps_old_preferences(tmp_path, monkeypatch):
    store = store_for(tmp_path, "仅维护")
    monkeypatch.setattr(store, "_save", lambda: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        store.configure("one", "暂停", NOW)
    assert store.preferences("one").mode == "maintenance"
    assert store.preferences("one") == SubscriptionStore(tmp_path).preferences("one")


async def test_subscription_write_failure_rolls_back_even_confirmed_clear(setup, monkeypatch):
    module, build, _ = setup
    plugin = build(snapshot())
    store = plugin.subscriptions
    store.unsubscribe("healthy")
    store.configure("bad", "免打扰 21:00-08:00", NOW)
    store.subscribe_targets("bad", {"hsr": ["global"]})
    assert not await plugin._push_once()
    assert len(store.delivery["bad"].pending) == 2
    original = store.path.read_bytes()
    previous = store.list_target_details()
    meta = store.get_session_meta("bad")
    monkeypatch.setattr(store, "_save", Mock(side_effect=OSError("disk full")))

    async def command(text):
        evt = module.AstrMessageEvent("bad", "/radar " + text, sender_id="42")
        answer, = await _collect(plugin.cmd_radar(evt))
        return answer

    assert "订阅未更改" in await command("sub 原神")
    assert "订阅未更改" in await command("unsub 绝区零")
    assert "60 秒" in await command("unsub")
    assert "订阅未更改" in await command("unsub 确认")
    assert store.initialized and store.path.read_bytes() == original
    assert store.list_target_details() == previous and store.get_session_meta("bad") == meta
    assert len(store.delivery["bad"].pending) == 2


def test_discovery_and_quiet_queue_are_one_atomic_write(tmp_path, monkeypatch):
    store = store_for(tmp_path, "免打扰 21:00-08:00")
    data = snapshot()
    writer = Mock(wraps=store._save)
    monkeypatch.setattr(store, "_save", writer)
    assert not scheduler.plan(store, data, NOW)
    writer.assert_called_once_with()
    recovered = SubscriptionStore(tmp_path)
    assert len(recovered.delivery["one"].pending) == 2
    assert not scheduler.plan(recovered, data, NOW + MIN)
    wake = NOW.replace(hour=8, minute=0) + DAY
    job, = scheduler.plan(recovered, data, wake)
    assert len(job.keys) == 2 and job.attempt == 0
    assert not scheduler.plan(SubscriptionStore(tmp_path), data, wake + MIN)


def test_failed_reservation_retries_after_disk_recovery(tmp_path, monkeypatch):
    store = store_for(tmp_path)
    data = snapshot()
    untouched = store.path.read_bytes()
    with monkeypatch.context() as mp:
        mp.setattr(store, "_save", Mock(side_effect=OSError("disk full")))
        with pytest.raises(OSError):
            scheduler.plan(store, data, NOW)
    assert store.path.read_bytes() == untouched
    job, = scheduler.plan(store, data, NOW + MIN)
    assert len(job.keys) == 2
    scheduler.finish(store, job, NOW + MIN, refused=True)
    with monkeypatch.context() as mp:
        mp.setattr(store, "_save", Mock(side_effect=OSError("disk full")))
        with pytest.raises(OSError):
            scheduler.plan(store, data, NOW + MIN * 2)
    assert len(store.delivery["one"].pending) == 2
    retry, = scheduler.plan(store, data, NOW + MIN * 3)
    assert retry.attempt == 1 and retry.keys == job.keys
    scheduler.finish(store, retry, NOW + MIN * 3)
    assert not scheduler.plan(SubscriptionStore(tmp_path), data, NOW + MIN * 4)


def test_quiet_hours_hold_then_discard_finished_windows(tmp_path):
    store = store_for(tmp_path, "免打扰 21:00-08:00")
    data = snapshot(2, maint=True)
    assert scheduler.plan(store, data, NOW) == []
    assert len(store.delivery["one"].pending) == 3
    store = SubscriptionStore(tmp_path)
    wake = NOW.replace(hour=8, minute=0) + DAY
    assert not scheduler.plan(store, data, wake - MIN)
    jobs = scheduler.plan(store, data, wake)
    assert len(jobs) == 1 and jobs[0].topic == "codes"
    assert jobs[0].payload.codes_pure_text == "CODE0000\nCODE0001"
    assert not scheduler.plan(SubscriptionStore(tmp_path), data, wake + MIN)


def test_quiet_end_and_maintenance_revision_do_not_replay_old_time(tmp_path):
    store = store_for(tmp_path, "免打扰 21:00-22:00", "仅维护")
    data = snapshot(0, maint=True)
    assert not scheduler.plan(store, data, NOW)
    row = data.games["zzz"].maintenance[0]
    row.title = "维护时间延长"
    row.end_time = None
    row.end_time_estimated = True
    assert not scheduler.plan(store, data, NOW + MIN * 5)
    jobs = scheduler.plan(store, data, NOW + MIN * 30)
    assert len(jobs) == 1 and len(jobs[0].keys) == 1 and ":delay" in jobs[0].keys[0]
    assert "开服时间未确认" in jobs[0].payload.maintenance_text


def test_expiry_requires_real_deadline_and_dedupes_retries_after_restart(tmp_path):
    store = store_for(tmp_path, "临期 1天")
    unknown = snapshot(lifetime=None)
    assert [j.topic for j in scheduler.plan(store, unknown, NOW)] == ["codes"]
    data = snapshot(lifetime=DAY + MIN)
    assert not scheduler.plan(store, data, NOW)
    job, = scheduler.plan(store, data, NOW + MIN)
    assert job.topic == "expiry" and "临期提醒" in job.text and "CODE0001" in job.text
    scheduler.finish(store, job, NOW + MIN, refused=True)
    retry, = scheduler.plan(SubscriptionStore(tmp_path), data, NOW + 2 * MIN)
    assert retry.attempt == 1 and retry.keys == job.keys
    assert not scheduler.plan(SubscriptionStore(tmp_path), data, NOW + MIN * 30)


def test_schedule_reuses_content_per_scope_and_keeps_receipts_independent(tmp_path, monkeypatch):
    store = SubscriptionStore(tmp_path)
    data = snapshot(2, lifetime=DAY * 2)
    data.games["zzz"].codes[1].server = "global"
    for name, server, days in [
        ("a", "cn", 3), ("b", "cn", 3), ("c", "cn", 1), ("d", "global", 3),
    ]:
        store.subscribe_targets(name, {"zzz": [server]})
        store.configure(name, f"临期 {days}天", NOW)
        store.configure(name, "日报 21:31", NOW)
    assert not scheduler.plan(store, data, NOW)
    scope = Mock(wraps=scheduler.scoped_data)
    expiry = Mock(wraps=scheduler.expiring)
    daily = Mock(wraps=scheduler.today)
    monkeypatch.setattr(scheduler, "scoped_data", scope)
    monkeypatch.setattr(scheduler, "expiring", expiry)
    monkeypatch.setattr(scheduler, "today", daily)
    jobs = scheduler.plan(store, data, NOW + MIN)
    assert scope.call_count == daily.call_count == 2 and expiry.call_count == 3
    reminders = {j.umo: j for j in jobs if j.topic == "expiry"}
    assert set(reminders) == {"a", "b", "d"}
    assert "CODE0000" in reminders["a"].text and "CODE0001" not in reminders["a"].text
    assert "CODE0001" in reminders["d"].text and "CODE0000" not in reminders["d"].text
    assert reminders["a"] is not reminders["b"]
    scheduler.finish(store, reminders["a"], NOW + MIN, refused=True)
    assert not store.delivery["b"].pending
    retry, = scheduler.plan(SubscriptionStore(tmp_path), data, NOW + 2 * MIN)
    assert retry.umo == "a" and retry.attempt == 1
    assert scope.call_count == 4 and expiry.call_count == 6
    # No cached events can survive into a later plan with a new deadline.
    data.games["zzz"].codes[0].expire_at = NOW + MIN * 4
    jobs = scheduler.plan(store, data, NOW + MIN * 3)
    assert {j.umo for j in jobs} == {"a", "b", "c"}
    assert all(len(j.keys) == 1 and "CODE0000" in j.keys[0] for j in jobs)


def test_discovery_reuses_matched_scopes_with_independent_batches(tmp_path, monkeypatch):
    from src import service

    store = SubscriptionStore(tmp_path)
    for name, server in (("a", "cn"), ("b", "cn"), ("c", "global")):
        store.subscribe_targets(name, {"zzz": [server]})
    assert not store.compute_push_payloads(snapshot(0))
    build = Mock(wraps=service._build_push_payload)
    monkeypatch.setattr(service, "_build_push_payload", build)
    items = store.compute_push_payloads(snapshot(2, maint=True))
    assert set(items) == {"a", "b"} and build.call_count == 2
    assert items["a"] == items["b"]
    items["a"].codes_nodes.clear()
    items["a"].codes_by_game[0][2].clear()
    items["a"].maintenance_by_game[0][2].clear()
    assert len(items["b"].codes_nodes) == len(items["b"].codes_by_game[0][2]) == 2
    assert len(items["b"].maintenance_by_game[0][2]) == 1
    assert not store.compute_push_payloads(snapshot(2, maint=True))


def test_digest_is_opt_in_once_per_day_no_restart_repeat_or_unchanged_content(tmp_path):
    store = store_for(tmp_path, "日报 22:00", "仅日报")
    data = snapshot(lifetime=DAY * 6)
    assert not scheduler.plan(store, data, NOW)
    when = NOW + MIN * 30
    first, = scheduler.plan(store, data, when)
    assert first.topic == "daily" and "2 条新码" in first.text
    assert not scheduler.plan(SubscriptionStore(tmp_path), data, when + MIN)
    second, = scheduler.plan(SubscriptionStore(tmp_path), data, when + DAY)
    assert "7 天" in second.text
    assert not scheduler.plan(SubscriptionStore(tmp_path), data, when + 2 * DAY)
    assert not scheduler.plan(SubscriptionStore(tmp_path), snapshot(0), when + 3 * DAY)


@pytest.mark.parametrize("bad", [
    "免打扰 25:00-02:00", "免打扰 23:00-23:00", "免打扰 11:30",
    "日报 23:60", "仅日报", "临期 0天", "临期 31天", "不存在",
])
def test_reject_invalid_settings(bad):
    with pytest.raises(ValueError):
        Preferences().changed(bad)


async def test_settings_group_routing_permissions_and_filtering(setup):
    module, build, _ = setup
    plugin = build(snapshot(1, maint=True))
    event = module.AstrMessageEvent("bad", "/radar 推送设置 仅维护", is_admin=False)
    plugin.group_admin_only = True
    assert "权限不足" in (await _collect(plugin.cmd_radar(event)))[0]
    event._is_admin = True
    assert "当前会话推送 · 仅维护" in (await _collect(plugin.cmd_radar(event)))[0]
    assert plugin.subscriptions.preferences("healthy").mode == "all"
    plugin.context.send_message = AsyncMock(return_value=True)
    assert await plugin._push_once() == 2
    targets = [call.args[0] for call in plugin.context.send_message.await_args_list]
    assert targets.count("bad") == 1 and targets.count("healthy") == 3
    event.message_str = "/radar settings 恢复默认"
    await _collect(plugin.cmd_radar(event))
    assert plugin.subscriptions.preferences("bad").mode == "all"
