from datetime import datetime, timedelta
from unittest.mock import AsyncMock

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
    assert "healthy" not in plugin.subscriptions.delivery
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
