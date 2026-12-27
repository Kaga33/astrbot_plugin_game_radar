from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from test_astrbot_plugin import _collect, _install_astrbot_stubs, _load_plugin_as_package

from src.config import CN_TZ
from src.models import GameData, MaintenanceInfo, RadarData, RedeemCode
from src.render_card import (
    _derive_game_status,
    build_codes_card_html,
    build_maintenance_card_html,
    build_subs_card_html,
)
from src.service import (
    SubscriptionStore,
    build_codes_forward_bundle,
    collect_maintenance_by_game,
    format_codes_message,
    format_llm_radar_result,
    parse_game_and_server,
    parse_subscription_targets,
)

NOW = datetime(2026, 12, 27, 12, tzinfo=CN_TZ)
BA = "blue_archive"


def data():
    common = dict(game_id=BA, server="global", updated_at=NOW)
    codes = [
        RedeemCode(**common, code=code, first_seen_at=NOW, tags=tags)
        for code, tags in (("NEXON88", []), ("JPONLY", ["日服"]), ("TAIWAN", ["台服"]))
    ]
    notices = [
        MaintenanceInfo(
            **common, status="upcoming", title=title, start_time=NOW + timedelta(hours=offset),
            end_time=NOW + timedelta(hours=offset + 2), compensation=gift,
        )
        for offset, title, gift in (
            (1, "[日服] 维护公告", "日服补偿"), (2, "国际服维护公告", "其他奖励"),
        )
    ]
    return RadarData(
        generated_at=NOW, games={BA: GameData(name="蔚蓝档案", codes=codes, maintenance=notices)}
    )


def test_regions_restrict_codes_maintenance_and_cards_even_with_preselected_rows():
    snapshot = data()
    game = snapshot.games[BA]
    for syntax in ("蔚蓝档案日服", "日服 BA", "ba:jp", "蔚蓝档案/jp"):
        assert parse_game_and_server(syntax) == (BA, "jp")
    with pytest.raises(ValueError):
        parse_game_and_server("BA日服", "国际服")
    assert collect_maintenance_by_game(snapshot, BA, server="jp")[0][2] == game.maintenance[:1]
    assert build_codes_forward_bundle(snapshot, BA, server="jp").pure_codes_text == "JPONLY"
    for doc in (
        build_codes_card_html(radar_data=snapshot, server="jp"),
        build_codes_card_html(codes_by_game=[(BA, "蔚蓝档案", game.codes)], server="jp"),
        format_llm_radar_result(snapshot, BA, server="jp"),
        format_codes_message(snapshot, BA, server="jp"),
    ):
        assert "JPONLY" in doc and "日服" in doc
        assert "NEXON88" not in doc and "TAIWAN" not in doc
    doc = build_maintenance_card_html(radar_data=snapshot, server="jp", now=NOW)
    assert "日服补偿" in doc and "其他奖励" not in doc
    doc = build_subs_card_html({BA: ["jp"]}, radar_data=snapshot, now=NOW)
    assert "日服" in doc
    counts = _derive_game_status(BA, ("global", "jp"), snapshot)
    assert counts.total_active_codes == 3 and counts.servers["jp"].active_codes == 1
    assert "确认适用于韩服" in format_codes_message(snapshot, BA, server="kr")
    assert "TAIWAN" in format_codes_message(snapshot, BA, server="tw")


def test_exact_subscriptions_and_legacy_global_push_do_not_leak(tmp_path):
    store = SubscriptionStore(tmp_path)
    store.subscribe_targets("jp", parse_subscription_targets("BA 日服"))
    store.subscribe_targets("broad", parse_subscription_targets("BA 国际服"))
    store.compute_push_payloads(RadarData(generated_at=NOW))
    store = SubscriptionStore(tmp_path)
    assert store.get_subscription_details("jp") == {BA: ["jp"]}
    snapshot = data()
    payloads = store.compute_push_payloads(snapshot)
    exact, broad = payloads["jp"], payloads["broad"]
    assert exact.codes_pure_text == "JPONLY" and "其他奖励" not in exact.maintenance_text
    assert len(broad.codes_nodes) == 3 and "其他奖励" in broad.maintenance_text
    assert not store.compute_push_payloads(snapshot)
    assert store.remaining_push("jp", snapshot, broad).codes_pure_text == "JPONLY"
    assert not store.unsubscribe_targets("jp", parse_subscription_targets("BA全服"))
    assert store.remaining_push("jp", snapshot, exact) is None
    with pytest.raises(ValueError, match="暂不支持精确订阅台服"):
        parse_subscription_targets("BA台服")


@pytest.fixture
def module(tmp_path, monkeypatch):
    _install_astrbot_stubs(monkeypatch, tmp_path)
    return _load_plugin_as_package(monkeypatch)


async def test_real_command_route_and_llm_no_nexon_codes_for_japan(module):
    plugin = module.GameRadarPlugin(module.Context())
    snap = data()
    snap.games[BA].codes = snap.games[BA].codes[:1]
    plugin.service.get_data = AsyncMock(return_value=(snap, "remote"))
    ev = module.AstrMessageEvent(message_str="[主人(999)] /radar 兑换码 蔚蓝档案 日服 text")
    command, = await _collect(plugin.cmd_radar(ev))
    tool = await plugin.query_game_radar(ev, game="ba", server="jp", topic="codes")
    assert command == tool and "确认适用于日服" in command
    assert "NEXON88" not in command
    ev.message_str = "/radar sub BA日服"
    assert "蔚蓝档案 · 日服" in (await _collect(plugin.cmd_radar(ev)))[0]
    ev.message_str = "/radar sub BA台服"
    assert "未修改订阅" in (await _collect(plugin.cmd_radar(ev)))[0]
    assert plugin.subscriptions.get_subscription_details(ev.unified_msg_origin) == {BA: ["jp"]}


async def test_group_clear_is_bound_to_sender_group_time_and_targets(module, monkeypatch):
    plugin = module.GameRadarPlugin(module.Context())
    event = module.AstrMessageEvent(is_admin=False)
    clock = [10.0]
    # Replace the module binding, not the event loop's monotonic clock.
    monkeypatch.setattr(module, "time", type("Clock", (), {"monotonic": lambda: clock[0]}))

    async def command(args, sender="a"):
        event.sender_id = sender
        event.message_str = f"/radar {args}"
        return (await _collect(plugin.cmd_radar(event)))[0]

    await command("sub BA 日服")
    assert "本人" in await command("unsub")
    assert "无效" in await command("unsub 确认", "b")
    assert "已清空" in await command("unsub 确认")
    await command("sub BA")
    await command("unsub")
    clock[0] += 60
    assert "无效" in await command("unsub 确认")
    await command("unsub")
    await command("sub 绝区零")
    assert "无效" in await command("unsub 确认")
    assert "身份" in await command("unsub", "")
    assert len(plugin.subscriptions.list_targets()[event.unified_msg_origin]) == 2


async def test_group_admin_setting_and_private_shortcut(module):
    plugin = module.GameRadarPlugin(module.Context(), {"group_admin_only": True})
    event = module.AstrMessageEvent(message_str="/radar sub zzz", is_admin=False)
    assert "权限不足" in (await _collect(plugin.cmd_radar(event)))[0]
    event.is_admin = AsyncMock(return_value=True)
    await _collect(plugin.cmd_radar(event))
    event.is_admin = AsyncMock(return_value=False)
    event.message_str = "/radar unsub 绝区零"
    assert "权限不足" in (await _collect(plugin.cmd_radar(event)))[0]
    private = module.AstrMessageEvent("qq:private:77", "/radar sub BA", is_admin=False)
    await _collect(plugin.cmd_radar(private))
    private.message_str = "/radar unsub"
    assert "已清空" in (await _collect(plugin.cmd_radar(private)))[0]
    assert plugin.subscriptions.list_targets() == {event.unified_msg_origin: ["zzz"]}
