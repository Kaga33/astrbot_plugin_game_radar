from __future__ import annotations

import importlib
import sys
import types
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
import respx

from src.config import now_cn
from src.models import GameData, RadarData, RedeemCode
from src.service import DEFAULT_DATA_URL


def _install_astrbot_stubs(
    monkeypatch: pytest.MonkeyPatch, data_dir: Path
) -> list[tuple[str, str]]:
    sent_messages: list[tuple[str, str]] = []

    astrbot_mod = types.ModuleType("astrbot")
    api_mod = types.ModuleType("astrbot.api")
    event_mod = types.ModuleType("astrbot.api.event")
    star_mod = types.ModuleType("astrbot.api.star")

    class _Logger:
        def info(self, *a, **kw):
            pass

        def warning(self, *a, **kw):
            pass

        def error(self, *a, **kw):
            pass

    class AstrBotConfig(dict):
        pass

    class MessageChain:
        def __init__(self) -> None:
            self.parts: list[str] = []

        def message(self, text: str) -> MessageChain:
            self.parts.append(text)
            return self

    class AstrMessageEvent:
        def __init__(self, umo: str = "qq:group:12345") -> None:
            self.unified_msg_origin = umo

        def plain_result(self, text: str) -> str:
            return text

    class _Filter:
        class PermissionType:
            ADMIN = "admin"

        def command(self, name: str):
            return lambda fn: fn

        def command_group(self, name: str):
            def deco(fn):
                fn.command = lambda sub: (lambda subfn: subfn)
                return fn

            return deco

        def permission_type(self, perm):
            return lambda fn: fn

        def llm_tool(self, name: str | None = None):
            return lambda fn: fn

    class Context:
        async def send_message(self, umo: str, chain: MessageChain) -> None:
            sent_messages.append((umo, "".join(chain.parts)))

    class Star:
        def __init__(self, context: Context) -> None:
            self.context = context

    class StarTools:
        @staticmethod
        def get_data_dir() -> Path:
            return data_dir

    api_mod.AstrBotConfig = AstrBotConfig
    api_mod.logger = _Logger()
    event_mod.AstrMessageEvent = AstrMessageEvent
    event_mod.MessageChain = MessageChain
    event_mod.filter = _Filter()
    star_mod.Context = Context
    star_mod.Star = Star
    star_mod.StarTools = StarTools

    monkeypatch.setitem(sys.modules, "astrbot", astrbot_mod)
    monkeypatch.setitem(sys.modules, "astrbot.api", api_mod)
    monkeypatch.setitem(sys.modules, "astrbot.api.event", event_mod)
    monkeypatch.setitem(sys.modules, "astrbot.api.star", star_mod)
    return sent_messages


def _load_plugin_as_package(monkeypatch: pytest.MonkeyPatch):
    """Simulate AstrBot loading the repo as data.plugins.astrbot_plugin_game_radar.main."""
    root_dir = Path(__file__).resolve().parent.parent
    pkg_name = "data_plugins_test_pkg"
    pkg_mod = types.ModuleType(pkg_name)
    pkg_mod.__path__ = [str(root_dir)]  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, pkg_name, pkg_mod)
    sys.modules.pop(f"{pkg_name}.main", None)
    return importlib.import_module(f"{pkg_name}.main")


async def _collect(agen) -> list[str]:
    return [item async for item in agen]


async def test_astrbot_plugin_commands_llm_tool_and_lifecycle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data_dir = tmp_path / "plugin_data"
    _install_astrbot_stubs(monkeypatch, data_dir)
    plugin_mod = _load_plugin_as_package(monkeypatch)

    from astrbot.api import AstrBotConfig
    from astrbot.api.event import AstrMessageEvent
    from astrbot.api.star import Context

    cfg = AstrBotConfig(
        {
            "fetch_mode": "remote",
            "data_url": DEFAULT_DATA_URL,
            "cache_ttl_minutes": 15,
            "enable_push": True,
            "push_interval_minutes": 30,
            "default_games": ["wuthering_waves", "zzz"],
            "enable_llm_fallback": False,
        }
    )
    plugin = plugin_mod.GameRadarPlugin(Context(), cfg)
    await plugin.initialize()
    assert plugin._push_task is not None

    now = now_cn()
    remote_payload = RadarData(
        generated_at=now,
        games={
            "wuthering_waves": GameData(name="鸣潮", codes=[], maintenance=[]),
            "zzz": GameData(
                name="绝区零",
                codes=[
                    RedeemCode(
                        code="ASTRBOT888",
                        game_id="zzz",
                        server="cn",
                        rewards="菲林×300",
                        expire_at=now + timedelta(days=1),
                        status="active",
                        first_seen_at=now,
                        updated_at=now,
                    )
                ],
                maintenance=[],
            ),
        },
    ).model_dump(mode="json")

    ev = AstrMessageEvent("qq:group:99999")
    with respx.mock() as mock:
        mock.get(DEFAULT_DATA_URL).mock(return_value=httpx.Response(200, json=remote_payload))

        codes_res = await _collect(plugin.cmd_codes(ev, "zzz"))
        assert len(codes_res) == 1
        assert "ASTRBOT888" in codes_res[0]

        maint_res = await _collect(plugin.cmd_maintenance(ev, "鸣潮"))
        assert "暂无近期维护公告" in maint_res[0]

        sub_res = await _collect(plugin.radar_sub(ev, ""))
        assert "wuthering_waves, zzz" in sub_res[0]

        unsub_res = await _collect(plugin.radar_unsub(ev, "鸣潮"))
        assert "zzz" in unsub_res[0]

        refresh_res = await _collect(plugin.radar_refresh(ev))
        assert "数据源：remote" in refresh_res[0]

        llm_out = await plugin.query_game_radar(ev, game="绝区零", topic="codes")
        assert "ASTRBOT888" in llm_out

    await plugin.terminate()
    assert plugin._push_task is None


async def test_astrbot_plugin_llm_toggle_bad_int_config_and_push_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data_dir = tmp_path / "plugin_data2"
    sent_messages = _install_astrbot_stubs(monkeypatch, data_dir)
    plugin_mod = _load_plugin_as_package(monkeypatch)

    from astrbot.api import AstrBotConfig
    from astrbot.api.event import AstrMessageEvent
    from astrbot.api.star import Context

    # Even if host env sets LLM vars, enable_llm_fallback=False must keep llm_parser=None
    monkeypatch.setenv("LLM_API_KEY", "host-secret-key")
    monkeypatch.setenv("LLM_BASE_URL", "https://api.example.com/v1")
    monkeypatch.setenv("LLM_MODEL", "gpt-4o-mini")

    cfg = AstrBotConfig(
        {
            "fetch_mode": "remote",
            "data_url": DEFAULT_DATA_URL,
            "cache_ttl_minutes": "not_an_int",
            "enable_push": False,
            "push_interval_minutes": "bad",
            "enable_llm_fallback": False,
        }
    )
    plugin = plugin_mod.GameRadarPlugin(Context(), cfg)
    assert plugin.service.llm_parser is None
    assert plugin.service.cache_ttl == timedelta(minutes=15)
    assert plugin.push_interval_minutes == 30

    # Subscribe and test real _push_once path
    ev = AstrMessageEvent("qq:group:88888")
    await _collect(plugin.radar_sub(ev, "zzz"))

    now = now_cn()
    payload1 = RadarData(
        generated_at=now,
        games={"zzz": GameData(name="绝区零", codes=[], maintenance=[])},
    ).model_dump(mode="json")
    payload2 = RadarData(
        generated_at=now + timedelta(minutes=5),
        games={
            "zzz": GameData(
                name="绝区零",
                codes=[
                    RedeemCode(
                        code="PUSHNEW99",
                        game_id="zzz",
                        server="cn",
                        rewards="菲林×300",
                        status="active",
                        first_seen_at=now,
                        updated_at=now,
                    )
                ],
                maintenance=[],
            )
        },
    ).model_dump(mode="json")

    with respx.mock() as mock:
        route = mock.get(DEFAULT_DATA_URL).mock(
            side_effect=[
                httpx.Response(200, json=payload1),
                httpx.Response(200, json=payload2),
            ]
        )
        assert await plugin._push_once() == 0
        assert await plugin._push_once() == 1
        assert route.call_count == 2

    assert len(sent_messages) == 1
    assert sent_messages[0][0] == "qq:group:88888"
    assert "PUSHNEW99" in sent_messages[0][1]
