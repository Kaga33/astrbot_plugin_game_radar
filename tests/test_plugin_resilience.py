"""Plugin regressions using only stubbed AstrBot components and in-memory snapshots."""

from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from test_astrbot_plugin import _collect, _install_astrbot_stubs, _load_plugin_as_package

from src.config import CN_TZ
from src.models import GameData, MaintenanceInfo, RadarData, RedeemCode
from src.service import DEFAULT_DATA_URL

NOW = datetime(2026, 12, 21, 12, tzinfo=CN_TZ)


@pytest.fixture
def plugin_module(monkeypatch, tmp_path):
    _install_astrbot_stubs(monkeypatch, tmp_path)
    module = _load_plugin_as_package(monkeypatch)
    monkeypatch.setattr(module, "now_cn", lambda: NOW)
    return module


def _data(count=2):
    codes = [
        RedeemCode(
            game_id="zzz",
            code=f"CODE{i:04}",
            server="cn" if i == 0 else "global",
            first_seen_at=NOW,
            updated_at=NOW,
        )
        for i in range(count)
    ]
    maintenance = MaintenanceInfo(
        game_id="zzz",
        title="更新维护",
        version="3.5",
        server="global",
        start_time=NOW + timedelta(hours=1),
        end_time=NOW + timedelta(hours=3),
        status="upcoming",
        updated_at=NOW,
        compensation="菲林×300",
    )
    return RadarData(
        generated_at=NOW,
        games={"zzz": GameData(name="绝区零", codes=codes, maintenance=[maintenance])},
    )


def _plugin(module, *, source="direct", count=2):
    plugin = module.GameRadarPlugin(module.Context())
    plugin.service.get_data = AsyncMock(return_value=(_data(count), source))
    plugin.html_render = AsyncMock(return_value="https://example.invalid/card.jpg")
    return plugin


def test_nullable_settings_do_not_activate_models_or_drop_defaults(plugin_module):
    cfg = {
        "data_url": None,
        "default_games": [None, "", "   "],
        "enable_push": "false",
        "enable_llm_fallback": True,
        "llm_api_key": "test-key",
        "llm_model": "text",
        "llm_base_url": "https://example.invalid/v1",
        "llm_vision_model": None,
    }

    def build(**changes):
        return plugin_module.GameRadarPlugin(plugin_module.Context(), {**cfg, **changes})

    plugin = build()
    assert not plugin.enable_push and plugin.service.data_url == DEFAULT_DATA_URL
    assert plugin.default_games == ["wuthering_waves", "zzz"]
    assert plugin.service.llm_parser.has_text_model
    assert not plugin.service.llm_parser.has_vision_model
    assert not build(llm_vision_model=False).service.llm_parser.has_vision_model
    assert build(llm_api_key=None).service.llm_parser is None
    assert build(llm_model=None).service.llm_parser is None
    assert build(enable_llm_fallback="false").service.llm_parser is None
    assert build(default_games=[" ", " 原神 ", None]).default_games == ["原神"]


async def test_shortcut_bound_and_raw_third_argument_and_identity_tags(plugin_module):
    plugin = _plugin(plugin_module)
    event = plugin_module.AstrMessageEvent(message_str="[text light radar sub ] /radar")
    assert (await _collect(plugin.cmd_radar(event)))[0].startswith("[IMAGE:")
    assert 'class="theme-dark"' in plugin.html_render.await_args.args[0]
    event.message_str = "[radar sub 异环(1234)] /radar sub 绝区零/global"
    await _collect(plugin.cmd_radar(event))
    assert plugin.subscriptions.get_subscription_details(event.unified_msg_origin) == {
        "zzz": ["global"]
    }
    event.message_str = "[主人(1234)] /兑换码 绝区零 国际服 text"
    (result,) = await _collect(plugin.cmd_codes(event, "绝区零", "国际服"))
    assert "CODE0001" in result and "CODE0000" not in result
    event.message_str = "[身份(99)] /兑换码"
    (result,) = await _collect(plugin.cmd_codes(event, "绝区零", "国际服", "text"))
    assert "CODE0001" in result and "CODE0000" not in result
    event.message_str = "[维护 text ] /维护 绝区零 国际服 light"
    assert (await _collect(plugin.cmd_maintenance(event)))[0].startswith("[IMAGE:")
    assert 'class="theme-light"' in plugin.html_render.await_args.args[0]
    event.message_str = ""
    (codes,) = await _collect(plugin.cmd_codes(event, "绝区零", "国服", "text"))
    assert "CODE0000" in codes and "CODE0001" not in codes
    (maint,) = await _collect(plugin.cmd_maintenance(event, "绝区零", "国际服", "text"))
    assert "菲林×300" in maint


@pytest.mark.parametrize("token", ["双服", "全区服"])
async def test_unsub_all_aliases_and_no_match(plugin_module, token):
    plugin = _plugin(plugin_module)
    event = plugin_module.AstrMessageEvent(message_str="/radar sub 原神")
    await _collect(plugin.cmd_radar(event))
    event.message_str = "/radar unsub 异环"
    assert "没有匹配" in (await _collect(plugin.cmd_radar(event)))[0]
    assert plugin.subscriptions.list_targets()
    event.message_str = f"[radar unsub 原神(123)] /radar unsub {token}"
    assert "/radar unsub 确认" in (await _collect(plugin.cmd_radar(event)))[0]
    assert plugin.subscriptions.list_targets()
    event.message_str = "/radar unsub 确认"
    assert "已清空" in (await _collect(plugin.cmd_radar(event)))[0]
    assert not plugin.subscriptions.list_targets()


@pytest.mark.parametrize(("zh", "en"), [("兑换码", "codes"), ("维护", "maint")])
async def test_radar_chinese_subcommands_preserve_server_and_flags(plugin_module, zh, en):
    plugin = _plugin(plugin_module)
    event = plugin_module.AstrMessageEvent()

    async def query(subcommand, mode):
        event.message_str = f"[主人(1234)] /radar {subcommand} 绝区零/国际服 {mode}"
        return await _collect(plugin.cmd_radar(event))

    chinese = await query(zh, "text")
    assert chinese == await query(en, "text")
    assert ("CODE0001" if en == "codes" else "菲林×300") in chinese[0]
    assert "CODE0000" not in chinese[0]
    await query(zh, "light")
    assert 'class="theme-light"' in plugin.html_render.await_args.args[0]


async def test_refresh_requires_confirmed_admin_and_errors_are_private(plugin_module):
    plugin = _plugin(plugin_module)
    event = plugin_module.AstrMessageEvent(message_str="/radar refresh")
    for check in (None, AsyncMock(return_value=False), AsyncMock(side_effect=RuntimeError)):
        event.is_admin = check
        assert "权限不足" in (await _collect(plugin.cmd_radar(event)))[0]
    plugin.service.get_data.assert_not_awaited()
    event.is_admin = AsyncMock(return_value=True)
    plugin.service.get_data.side_effect = RuntimeError("https://example.invalid/?key=fake-token")
    for command in (
        plugin.cmd_codes,
        plugin.cmd_maintenance,
        plugin.radar_status,
        plugin.cmd_radar,
    ):
        (message,) = await _collect(command(event))
        assert (
            "失败" in message and "example.invalid" not in message and "fake-token" not in message
        )
    tool = await plugin.query_game_radar(event)
    assert "失败" in tool and "fake-token" not in tool


def test_file_uri_preserves_posix_and_windows_paths(plugin_module):
    build = plugin_module._build_image_component
    assert build("file:///C:/Game%20Radar/card.jpg").file == "C:/Game Radar/card.jpg"
    assert build("file://C:/Game%20Radar/card.jpg").file == "C:/Game Radar/card.jpg"
    assert build("file:///tmp/Game%20Radar/card.jpg").file == "/tmp/Game Radar/card.jpg"


@pytest.mark.parametrize("rejected", ["maintenance", "codes", "pure"])
async def test_push_refused_images_and_pure_codes_use_only_affected_fallback(
    plugin_module, rejected
):
    plugin = _plugin(plugin_module, source="stale")
    plugin.subscriptions.subscribe("test:FriendMessage:123", ["zzz"])
    plugin.subscriptions.compute_push_payloads(RadarData(generated_at=NOW))
    # Maintenance card, codes card, then copyable code text if the card was accepted.
    refusal = {"maintenance": 0, "codes": 1, "pure": 2}[rejected]
    sends = []

    async def send(umo, chain):
        sends.append(chain)
        return len(sends) - 1 != refusal

    plugin.context.send_message = send
    assert await plugin._push_once() == 1
    assert await plugin._push_once() == 0
    fallback = "".join(sends[refusal + 1].parts)
    if rejected == "maintenance":
        assert "菲林×300" in fallback and "CODE0000" not in fallback
        assert len(sends) == 4 and sends[-1].parts == ["CODE0000\nCODE0001"]
    else:
        assert "CODE0000" in fallback and "CODE0001" in fallback and "菲林×300" not in fallback
        assert len(sends) == refusal + 2
    assert plugin.html_render.await_count == 2
    for call in plugin.html_render.await_args_list:
        assert "离线缓存" in call.args[0] and "远程最新" not in call.args[0]


async def test_push_failure_isolated_by_topic_and_session(plugin_module):
    plugin = _plugin(plugin_module)
    for umo in ("bad", "healthy"):
        plugin.subscriptions.subscribe(umo, ["zzz"])
    plugin.subscriptions.compute_push_payloads(RadarData(generated_at=NOW))
    attempts = {"bad": [], "healthy": []}

    async def send(umo, chain):
        attempts[umo].append(chain)
        # Refuse both the maintenance image and its fallback in just one session.
        return umo == "healthy" or len(attempts[umo]) > 2

    plugin.context.send_message = send
    assert await plugin._push_once() == 1
    assert len(attempts["bad"]) == 4 and len(attempts["healthy"]) == 3
    assert attempts["bad"][-1].parts == ["CODE0000\nCODE0001"]
    assert all("直连采集" in call.args[0] for call in plugin.html_render.await_args_list)
    await plugin._push_once()
    assert len(attempts["healthy"]) == 3


async def test_last_unsubscribe_during_fetch_preserves_baseline_reset(plugin_module):
    plugin = _plugin(plugin_module)
    plugin.subscriptions.subscribe("paused", ["zzz"])
    plugin.subscriptions.compute_push_payloads(_data(1))

    async def unsubscribe_during_fetch(**kwargs):
        plugin.subscriptions.unsubscribe("paused")
        return _data(2), "direct"

    plugin.service.get_data = unsubscribe_during_fetch
    assert await plugin._push_once() == 0
    assert not plugin.subscriptions.initialized
    plugin.subscriptions.subscribe("paused", ["zzz"])
    plugin.service.get_data = AsyncMock(return_value=(_data(7), "direct"))
    plugin.context.send_message = AsyncMock()
    assert await plugin._push_once() == 0
    plugin.context.send_message.assert_not_awaited()


async def test_recheck_queued_sessions_and_regions_after_render_and_send(plugin_module):
    plugin = _plugin(plugin_module)
    for umo in ("first", "withdrawn", "changed"):
        plugin.subscriptions.subscribe(umo, ["zzz"])
    plugin.subscriptions.compute_push_payloads(RadarData(generated_at=NOW))
    sends = []

    async def send(umo, chain):
        sends.append((umo, chain))
        plugin.subscriptions.unsubscribe("withdrawn")

    async def render(*args, **kwargs):
        if len(sends) >= 3:
            plugin.subscriptions.unsubscribe_targets("changed", {"zzz": ["global"]})
        return "https://example.invalid/card.jpg"

    plugin.html_render = render
    plugin.context.send_message = send
    assert await plugin._push_once() == 2
    assert [umo for umo, _ in sends] == ["first"] * 3 + ["changed"] * 2
    assert sends[2][1].parts == ["CODE0000\nCODE0001"]
    assert sends[-1][1].parts == ["CODE0000"]
    assert await plugin._push_once() == 0


async def test_partial_unsubscribe_rebuilds_both_private_fallbacks(plugin_module, tmp_path):
    plugin = _plugin(plugin_module)
    data = _data()
    data.games["genshin"] = GameData(
        name="原神",
        codes=[data.games["zzz"].codes[0].model_copy(update={
            "game_id": "genshin", "code": "GONEGAME",
        })],
        maintenance=[data.games["zzz"].maintenance[0].model_copy(update={
            "game_id": "genshin", "title": "退订公告", "compensation": "原石×300",
        })],
    )
    plugin.service.get_data = AsyncMock(return_value=(data, "remote"))
    umo = "qq:FriendMessage:123"
    plugin.subscriptions.subscribe(umo, ["zzz", "genshin"])
    plugin.subscriptions.compute_push_payloads(RadarData(generated_at=NOW))
    attempts = []

    async def send(target, chain):
        attempts.append(chain)
        if len(attempts) == 1:  # The maintenance image was rejected during a partial withdrawal.
            plugin.subscriptions.unsubscribe(target, ["genshin"])
            return False
        if len(attempts) == 3:  # The codes image was rejected during a region change.
            plugin.subscriptions.unsubscribe_targets(target, {"zzz": ["global"]})
            return False
        return True

    plugin.context.send_message = send
    assert await plugin._push_once() == 1
    assert len(attempts) == 4
    maintenance, codes = attempts[1].parts[0], attempts[3].parts[0]
    assert "菲林×300" in maintenance and "原石" not in maintenance
    assert "CODE0000" in codes and "CODE0001" not in codes
    assert "GONEGAME" not in codes and "GONEGAME" not in plugin.html_render.await_args.args[0]
    assert await plugin._push_once() == 0
    assert plugin_module.SubscriptionStore(tmp_path).compute_push_payloads(data) == {}


async def test_unsubscribe_after_private_image_sends_only_remaining_pure_codes(plugin_module):
    plugin = _plugin(plugin_module)
    data = _data()
    data.games["zzz"].maintenance.clear()
    plugin.service.get_data = AsyncMock(return_value=(data, "remote"))
    umo = "qq:FriendMessage:123"
    plugin.subscriptions.subscribe(umo, ["zzz"])
    plugin.subscriptions.compute_push_payloads(RadarData(generated_at=NOW))
    sent = []

    async def send(target, chain):
        sent.append(chain)
        plugin.subscriptions.unsubscribe_targets(target, {"zzz": ["cn"]})

    plugin.context.send_message = send
    assert await plugin._push_once() == 1
    assert len(sent) == 2 and sent[-1].parts == ["CODE0001"]


async def test_push_rejecting_all_paths_does_not_count_as_success(plugin_module):
    plugin = _plugin(plugin_module)
    for umo in ("test:FriendMessage:123", "aiocqhttp:group:456"):
        plugin.subscriptions.subscribe(umo, ["zzz"])
    plugin.subscriptions.compute_push_payloads(RadarData(generated_at=NOW))
    plugin.context.send_message = AsyncMock(return_value=False)
    assert await plugin._push_once() == 0
    assert plugin.context.send_message.await_count >= 8


async def test_tool_partial_forward_includes_maintenance_when_requested(plugin_module):
    plugin = _plugin(plugin_module, count=52)
    event = plugin_module.AstrMessageEvent()
    plugin.context.send_message = AsyncMock(side_effect=[True, False, False])
    result = await plugin.query_game_radar(event, topic="all")
    assert "其余 2 个未能发送" in result and "菲林×300" in result
    assert "CODE0000" not in result
