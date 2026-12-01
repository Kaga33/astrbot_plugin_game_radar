from __future__ import annotations

import ast
import importlib
import sys
import types
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
import respx

from src.config import now_cn
from src.logger import _StandaloneLogger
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
        def debug(self, *a, **kw):
            pass

        def info(self, *a, **kw):
            pass

        def warning(self, *a, **kw):
            pass

        def error(self, *a, **kw):
            pass

        def critical(self, *a, **kw):
            pass

        def exception(self, *a, **kw):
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
        def __init__(self, umo: str = "qq:group:12345", message_str: str = "") -> None:
            self.unified_msg_origin = umo
            self.message_str = message_str

        def plain_result(self, text: str) -> str:
            return text

        def image_result(self, url: str) -> str:
            return f"[IMAGE:{url}]"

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
    for mod_name in [k for k in sys.modules if k == pkg_name or k.startswith(f"{pkg_name}.")]:
        monkeypatch.delitem(sys.modules, mod_name, raising=False)
    pkg_mod = types.ModuleType(pkg_name)
    pkg_mod.__path__ = [str(root_dir)]  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, pkg_name, pkg_mod)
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
                    ),
                    RedeemCode(
                        code="ASTRBOTGL1",
                        game_id="zzz",
                        server="global",
                        channel="Discord",
                        rewards="Polychrome×300",
                        expire_at=now + timedelta(days=1),
                        status="active",
                        first_seen_at=now,
                        updated_at=now,
                    ),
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
        assert "ASTRBOTGL1" in codes_res[0]

        codes_gl = await _collect(plugin.cmd_codes(ev, "绝区零", "国际服"))
        assert "ASTRBOTGL1" in codes_gl[0]
        assert "ASTRBOT888" not in codes_gl[0]

        maint_res = await _collect(plugin.cmd_maintenance(ev, "鸣潮"))
        assert "暂无近期维护公告" in maint_res[0]

        games_res = await _collect(plugin.radar_games(ev))
        assert "鸣潮" in games_res[0]
        assert "绝区零" in games_res[0]

        ev.message_str = "/radar sub"
        sub_res = await _collect(plugin.radar_sub(ev))
        assert "wuthering_waves(国服 / 国际服)" in sub_res[0]
        assert "zzz(国服 / 国际服)" in sub_res[0]

        ev.message_str = "/radar unsub 鸣潮 绝区零国服"
        unsub_res = await _collect(plugin.radar_unsub(ev))
        assert "zzz(仅国际服)" in unsub_res[0]

        subs_res = await _collect(plugin.radar_subs(ev))
        assert "绝区零 (`zzz`)：仅国际服" in subs_res[0]

        ev.message_str = "/radar sub 鸣潮国服 绝区零"
        batch_res = await _collect(plugin.radar_sub(ev))
        assert "wuthering_waves(仅国服)" in batch_res[0]
        assert "zzz(国服 / 国际服)" in batch_res[0]

        refresh_res = await _collect(plugin.radar_refresh(ev))
        assert "数据源：remote" in refresh_res[0]

        llm_out = await plugin.query_game_radar(ev, game="绝区零", topic="codes", server="global")
        assert "ASTRBOTGL1" in llm_out
        assert "ASTRBOT888" not in llm_out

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
    ev = AstrMessageEvent("qq:group:88888", message_str="/radar sub zzz国服")
    await _collect(plugin.radar_sub(ev))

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
                    ),
                    RedeemCode(
                        code="PUSHGL99",
                        game_id="zzz",
                        server="global",
                        rewards="Polychrome×300",
                        status="active",
                        first_seen_at=now,
                        updated_at=now,
                    ),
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
    assert "PUSHGL99" not in sent_messages[0][1]


def test_astrbot_mode_uses_astrbot_api_logger_across_all_modules(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _install_astrbot_stubs(monkeypatch, tmp_path / "plugin_data_logger")
    plugin_mod = _load_plugin_as_package(monkeypatch)

    from astrbot.api import logger as api_logger

    assert plugin_mod.logger is api_logger
    pkg_name = "data_plugins_test_pkg"
    for mod_suffix in [
        "src.logger",
        "src.service",
        "src.merger",
        "src.http_client",
        "src.llm_parser",
        "src.adapters.base",
        "src.adapters.hoyoverse_base",
        "src.adapters.kuro_base",
        "src.adapters._web_utils",
        "src.adapters.nikke",
        "src.adapters.blue_archive",
        "src.adapters.arknights",
        "src.adapters.endfield",
        "src.main",
    ]:
        mod = importlib.import_module(f"{pkg_name}.{mod_suffix}")
        assert mod.logger is api_logger


def test_standalone_logger_level_filtering_and_formatting(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    slogger = _StandaloneLogger()
    monkeypatch.setenv("LOG_LEVEL", "WARNING")
    slogger.debug("ignored debug %s", "x")
    slogger.info("ignored info %d", 1)
    slogger.warning("warn code=%s count=%d", "ABC", 3)
    slogger.error("err %s", "boom")

    err = capsys.readouterr().err
    assert "ignored debug" not in err
    assert "ignored info" not in err
    assert "[WARNING] game-pulse-radar: warn code=ABC count=3" in err
    assert "[ERROR] game-pulse-radar: err boom" in err

    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    slogger.debug("visible debug %s", "ok")
    assert "[DEBUG] game-pulse-radar: visible debug ok" in capsys.readouterr().err


def test_runtime_code_forbids_stdlib_logging() -> None:
    root_dir = Path(__file__).resolve().parent.parent
    runtime_files = [root_dir / "main.py", *(root_dir / "src").rglob("*.py")]
    for file_path in runtime_files:
        tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name != "logging", f"forbidden import logging in {file_path}"
            elif isinstance(node, ast.ImportFrom):
                assert node.module != "logging", f"forbidden from logging import in {file_path}"


async def test_astrbot_plugin_prefixed_message_sub_unsub_and_help(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data_dir = tmp_path / "plugin_data_prefix"
    _install_astrbot_stubs(monkeypatch, data_dir)
    plugin_mod = _load_plugin_as_package(monkeypatch)

    from astrbot.api import AstrBotConfig
    from astrbot.api.event import AstrMessageEvent
    from astrbot.api.star import Context

    plugin = plugin_mod.GameRadarPlugin(
        Context(),
        AstrBotConfig({"fetch_mode": "remote", "default_games": ["wuthering_waves", "zzz"]}),
    )

    ev = AstrMessageEvent("qq:group:77777", message_str="[主人(1061779868)] radar sub nikke")
    res = await _collect(plugin.radar_sub(ev))
    assert "nikke(国服 / 国际服)" in res[0]

    ev.message_str = "[主人(1061779868)] radar sub 胜利女神：妮姬"
    res = await _collect(plugin.radar_sub(ev))
    assert "nikke(国服 / 国际服)" in res[0]

    ev.message_str = "[主人(1061779868)] radar sub 蔚蓝档案国服"
    res = await _collect(plugin.radar_sub(ev))
    assert "blue_archive(仅国服)" in res[0]

    ev.message_str = "[sub(123)] radar sub 鸣潮"
    res = await _collect(plugin.radar_sub(ev))
    assert "wuthering_waves(国服 / 国际服)" in res[0]

    ev.message_str = "[主人(1061779868)] radar unsub nikke"
    res = await _collect(plugin.radar_unsub(ev))
    assert "nikke" not in res[0]
    assert "blue_archive(仅国服)" in res[0]

    ev.message_str = "[主人(1061779868)] radar sub"
    res = await _collect(plugin.radar_sub(ev))
    assert "wuthering_waves(国服 / 国际服)" in res[0]
    assert "zzz(国服 / 国际服)" in res[0]

    ev.message_str = "[主人(1061779868)] radar help text"
    help_res = await _collect(plugin.radar_help(ev))
    assert "/radar sub" in help_res[0]
