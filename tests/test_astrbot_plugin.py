from __future__ import annotations

import ast
import importlib
import sys
import types
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from src.config import now_cn
from src.logger import _StandaloneLogger
from src.models import GameData, RadarData, RedeemCode
from src.service import DEFAULT_DATA_URL, derive_v2_data_url

FULL_URL = derive_v2_data_url(DEFAULT_DATA_URL)


def _install_astrbot_stubs(
    monkeypatch: pytest.MonkeyPatch, data_dir: Path
) -> list[tuple[str, Any]]:
    sent_messages: list[tuple[str, Any]] = []

    astrbot_mod = types.ModuleType("astrbot")
    api_mod = types.ModuleType("astrbot.api")
    event_mod = types.ModuleType("astrbot.api.event")
    msg_comp_mod = types.ModuleType("astrbot.api.message_components")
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
        def __init__(self, chain: list[Any] | None = None) -> None:
            self.chain: list[Any] = list(chain) if chain else []
            self.parts: list[str] = []

        def message(self, text: str) -> MessageChain:
            self.parts.append(text)
            self.chain.append(Plain(text))
            return self

    class Plain:
        def __init__(self, text: str) -> None:
            self.text = text

    class Image:
        def __init__(self, file: str = "") -> None:
            self.file = file

        @classmethod
        def fromURL(cls, url: str) -> Image:
            return cls(file=url)

        @classmethod
        def fromFileSystem(cls, path: str) -> Image:
            return cls(file=path)

    class Node:
        def __init__(self, uin: str | int, name: str, content: list[Any]) -> None:
            self.uin = uin
            self.name = name
            self.content = content

    class Nodes:
        def __init__(self, nodes: list[Node]) -> None:
            self.nodes = nodes

    class AstrMessageEvent:
        def __init__(
            self,
            umo: str = "qq:group:12345",
            message_str: str = "",
            *,
            platform_name: str = "aiocqhttp",
            self_id: str = "10086",
            is_admin: bool = True,
            sender_id: str = "1234",
        ) -> None:
            self.unified_msg_origin = umo
            self.message_str = message_str
            self.platform_name = platform_name
            self.self_id = self_id
            self._is_admin = is_admin
            self.sender_id = sender_id

        def get_sender_id(self) -> str:
            return self.sender_id

        def is_admin(self) -> bool:
            return self._is_admin

        def get_platform_name(self) -> str:
            return self.platform_name

        def get_self_id(self) -> str:
            return self.self_id

        def plain_result(self, text: str) -> str:
            return text

        def chain_result(self, chain: list[Any]) -> list[Any]:
            return chain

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
            sent_messages.append((umo, chain))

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
    msg_comp_mod.Plain = Plain
    msg_comp_mod.Image = Image
    msg_comp_mod.Node = Node
    msg_comp_mod.Nodes = Nodes
    star_mod.Context = Context
    star_mod.Star = Star
    star_mod.StarTools = StarTools

    monkeypatch.setitem(sys.modules, "astrbot", astrbot_mod)
    monkeypatch.setitem(sys.modules, "astrbot.api", api_mod)
    monkeypatch.setitem(sys.modules, "astrbot.api.event", event_mod)
    monkeypatch.setitem(sys.modules, "astrbot.api.message_components", msg_comp_mod)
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


async def _collect(agen) -> list[Any]:
    return [item async for item in agen]


def _extract_forward_nodes(result: Any) -> list[tuple[str | int, str, str]]:
    from astrbot.api.message_components import Image, Nodes, Plain

    assert isinstance(result, list)
    assert len(result) == 1
    assert isinstance(result[0], Nodes)
    extracted: list[tuple[str | int, str, str]] = []
    for node in result[0].nodes:
        parts: list[str] = []
        for seg in node.content:
            if isinstance(seg, Plain):
                parts.append(seg.text)
            elif isinstance(seg, Image):
                parts.append(f"[IMAGE:{seg.file}]")
        extracted.append((node.uin, node.name, "".join(parts)))
    return extracted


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
        assert len(codes_res) == 2
        assert isinstance(codes_res[0], str)
        assert "【绝区零】" in codes_res[0]
        assert "2 个有效兑换码" in codes_res[0]
        assert "ASTRBOT888" not in codes_res[0]
        nodes = _extract_forward_nodes(codes_res[1])
        assert len(nodes) == 3
        assert all(uin == "10086" for uin, _, _ in nodes)
        assert "ASTRBOT888" in nodes[0][2]
        assert nodes[1][2] == "ASTRBOT888"
        assert nodes[2][2] == "ASTRBOTGL1"

        codes_gl = await _collect(plugin.cmd_codes(ev, "绝区零", "国际服"))
        assert len(codes_gl) == 2
        assert isinstance(codes_gl[0], str)
        assert "国际服·Discord" in codes_gl[0]
        gl_nodes = _extract_forward_nodes(codes_gl[1])
        assert len(gl_nodes) == 2
        gl_text = "\n".join(text for _, _, text in gl_nodes)
        assert "ASTRBOTGL1" in gl_text
        assert "ASTRBOT888" not in gl_text

        maint_res = await _collect(plugin.cmd_maintenance(ev, "鸣潮"))
        assert "暂无近期维护公告" in maint_res[0]

        games_res = await _collect(plugin.radar_games(ev))
        assert "鸣潮" in games_res[0]
        assert "绝区零" in games_res[0]

        ev.message_str = "/radar sub"
        sub_res = await _collect(plugin.radar_sub(ev))
        assert "鸣潮 · 国服 / 国际服" in sub_res[0]
        assert "绝区零 · 国服 / 国际服" in sub_res[0]

        ev.message_str = "/radar unsub 鸣潮 绝区零国服"
        unsub_res = await _collect(plugin.radar_unsub(ev))
        assert "绝区零 · 国际服" in unsub_res[0]

        subs_res = await _collect(plugin.radar_subs(ev))
        assert "绝区零 (`zzz`)：仅国际服" in subs_res[0]

        ev.message_str = "/radar sub 鸣潮国服 绝区零"
        batch_res = await _collect(plugin.radar_sub(ev))
        assert "鸣潮 · 国服" in batch_res[0]
        assert "绝区零 · 国服 / 国际服" in batch_res[0]

        refresh_res = await _collect(plugin.radar_refresh(ev))
        assert len(refresh_res) == 2
        assert "【全游戏兑换码】" in refresh_res[0]
        assert "ASTRBOT888" not in refresh_res[0]
        refresh_nodes = _extract_forward_nodes(refresh_res[1])
        assert any(text == "ASTRBOT888" for _, _, text in refresh_nodes)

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

    assert len(sent_messages) == 2
    assert sent_messages[0][0] == "qq:group:88888"
    outside_text = "".join(sent_messages[0][1].parts)
    assert "绝区零" in outside_text
    assert "新增 1 个有效兑换码" in outside_text
    assert "PUSHNEW99" not in outside_text

    assert sent_messages[1][0] == "qq:group:88888"
    pushed_nodes = _extract_forward_nodes(sent_messages[1][1].chain)
    pushed_text = "\n".join(text for _, _, text in pushed_nodes)
    assert "PUSHNEW99" in pushed_text
    assert "PUSHGL99" not in pushed_text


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
        "src.source_health",
        "src.merger",
        "src.http_client",
        "src.llm_parser",
        "src.card_renderer",
        "src.adapters.base",
        "src.adapters.hoyoverse_base",
        "src.adapters.kuro_base",
        "src.adapters.pgr",
        "src.adapters.wuthering_waves",
        "src.adapters._web_utils",
        "src.adapters._taptap",
        "src.adapters.nikke",
        "src.adapters.blue_archive",
        "src.adapters.arknights",
        "src.adapters.endfield",
        "src.adapters.nte",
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
    assert "胜利女神：妮姬 · 国服 / 国际服" in res[0]

    ev.message_str = "[主人(1061779868)] radar sub 胜利女神：妮姬"
    res = await _collect(plugin.radar_sub(ev))
    assert "胜利女神：妮姬 · 国服 / 国际服" in res[0]

    ev.message_str = "[主人(1061779868)] radar sub 蔚蓝档案国服"
    res = await _collect(plugin.radar_sub(ev))
    assert "蔚蓝档案 · 国服" in res[0]

    ev.message_str = "[sub(123)] radar sub 鸣潮"
    res = await _collect(plugin.radar_sub(ev))
    assert "鸣潮 · 国服 / 国际服" in res[0]

    ev.message_str = "[主人(1061779868)] radar unsub nikke"
    res = await _collect(plugin.radar_unsub(ev))
    assert "nikke" not in res[0]
    assert "蔚蓝档案 · 国服" in res[0]

    ev.message_str = "[主人(1061779868)] radar sub"
    res = await _collect(plugin.radar_sub(ev))
    assert "鸣潮 · 国服 / 国际服" in res[0]
    assert "绝区零 · 国服 / 国际服" in res[0]

    ev.message_str = "[主人(1061779868)] radar help text"
    help_res = await _collect(plugin.radar_help(ev))
    assert "/radar sub" in help_res[0]


async def test_astrbot_plugin_codes_forward_fallbacks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data_dir = tmp_path / "plugin_data_forward"
    sent_messages = _install_astrbot_stubs(monkeypatch, data_dir)
    plugin_mod = _load_plugin_as_package(monkeypatch)

    from astrbot.api import AstrBotConfig
    from astrbot.api.event import AstrMessageEvent
    from astrbot.api.star import Context

    from src.models import MaintenanceInfo

    now = now_cn() - timedelta(minutes=20)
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
                        channel="前瞻直播",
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

    push_payload_new = RadarData(
        generated_at=now + timedelta(minutes=10),
        games={
            "wuthering_waves": GameData(name="鸣潮", codes=[], maintenance=[]),
            "zzz": GameData(
                name="绝区零",
                codes=[
                    RedeemCode(
                        code="ASTRBOT888",
                        game_id="zzz",
                        server="cn",
                        channel="前瞻直播",
                        rewards="菲林×300",
                        expire_at=now + timedelta(days=1),
                        status="active",
                        first_seen_at=now,
                        updated_at=now,
                    ),
                    RedeemCode(
                        code="PUSHBOTH99",
                        game_id="zzz",
                        server="cn",
                        channel="官方公告",
                        rewards="菲林×100",
                        expire_at=now + timedelta(days=2),
                        status="active",
                        first_seen_at=now,
                        updated_at=now,
                    ),
                ],
                maintenance=[
                    MaintenanceInfo(
                        game_id="zzz",
                        version="3.5",
                        title="3.5维护",
                        start_time=now + timedelta(days=2),
                        end_time=now + timedelta(days=2, hours=5),
                        status="upcoming",
                        updated_at=now,
                    )
                ],
            ),
        },
    ).model_dump(mode="json")

    push_payload_fallback = RadarData(
        generated_at=now + timedelta(minutes=20),
        games={
            "wuthering_waves": GameData(name="鸣潮", codes=[], maintenance=[]),
            "zzz": GameData(
                name="绝区零",
                codes=[
                    RedeemCode(
                        code="FALLBACK77",
                        game_id="zzz",
                        server="cn",
                        channel="B站",
                        rewards="菲林×60",
                        expire_at=now + timedelta(days=2),
                        status="active",
                        first_seen_at=now,
                        updated_at=now,
                    )
                ],
                maintenance=[],
            ),
        },
    ).model_dump(mode="json")

    plugin = plugin_mod.GameRadarPlugin(
        Context(),
        AstrBotConfig({"fetch_mode": "remote", "data_url": DEFAULT_DATA_URL}),
    )

    with respx.mock() as mock:
        mock.get(FULL_URL).mock(return_value=httpx.Response(200, json=remote_payload))

        # All games via /兑换码 and /radar codes return Scheme A (intro + Nodes) on aiocqhttp
        qq_ev = AstrMessageEvent("qq:group:11111", platform_name="aiocqhttp", self_id="bot-abc")
        all_res = await _collect(plugin.cmd_codes(qq_ev))
        assert len(all_res) == 2
        assert isinstance(all_res[0], str)
        assert "全游戏兑换码" in all_res[0]
        assert "绝区零" in all_res[0]
        assert "ASTRBOT888" not in all_res[0]
        all_nodes = _extract_forward_nodes(all_res[1])
        assert len(all_nodes) == 2
        assert all(uin == "10000" for uin, _, _ in all_nodes)
        assert all_nodes[0][0] == "10000"
        assert "ASTRBOT888" in all_nodes[0][2]
        assert all_nodes[1][2] == "ASTRBOT888"

        radar_codes_res = await _collect(plugin.radar_codes(qq_ev, "zzz"))
        assert len(radar_codes_res) == 2
        assert "【绝区零】" in radar_codes_res[0]
        radar_nodes = _extract_forward_nodes(radar_codes_res[1])
        assert len(radar_nodes) == 2
        assert radar_nodes[1][2] == "ASTRBOT888"

        # Empty game falls back to concise plain text even on aiocqhttp
        empty_res = await _collect(plugin.cmd_codes(qq_ev, "鸣潮"))
        assert len(empty_res) == 1
        assert isinstance(empty_res[0], str)
        assert "暂无有效兑换码" in empty_res[0]

        # Non-forward platform falls back to plain text on query
        tg_ev = AstrMessageEvent("tg:group:22222", platform_name="telegram", self_id="999")
        tg_res = await _collect(plugin.cmd_codes(tg_ev, "zzz"))
        assert len(tg_res) == 1
        assert isinstance(tg_res[0], str)
        assert "ASTRBOT888" in tg_res[0]

    # Subscribe both QQ and Telegram, verify push Scheme A + combined maint + fallback
    qq_ev.message_str = "/radar sub zzz国服"
    await _collect(plugin.radar_sub(qq_ev))
    tg_ev.message_str = "/radar sub zzz国服"
    await _collect(plugin.radar_sub(tg_ev))

    with respx.mock() as mock:
        mock.get(FULL_URL).mock(
            side_effect=[
                httpx.Response(200, json=remote_payload),
                httpx.Response(200, json=push_payload_new),
            ]
        )
        assert await plugin._push_once() == 0
        assert await plugin._push_once() == 2

    qq_msgs = [chain for umo, chain in sent_messages if umo == "qq:group:11111"]
    tg_msgs = [chain for umo, chain in sent_messages if umo == "tg:group:22222"]
    assert len(qq_msgs) == 3
    assert "v3.5" in "".join(qq_msgs[0].parts)
    qq_outside = "".join(qq_msgs[1].parts)
    assert "新兑换码推送" in qq_outside
    assert "PUSHBOTH99" not in qq_outside
    qq_push_nodes = _extract_forward_nodes(qq_msgs[2].chain)
    assert all(uin == "10000" for uin, _, _ in qq_push_nodes)
    assert any(text == "PUSHBOTH99" for _, _, text in qq_push_nodes)

    assert len(tg_msgs) == 2
    tg_maint = "".join(tg_msgs[0].parts)
    tg_codes = "".join(tg_msgs[1].parts)
    assert "v3.5" in tg_maint and "PUSHBOTH99" in tg_codes

    # Verify runtime send failure on forward chain falls back to plain code text
    sent_messages.clear()
    orig_send = plugin.context.send_message

    async def flaky_send(umo: str, chain: Any) -> None:
        from astrbot.api.message_components import Nodes

        if umo == "qq:group:11111" and any(isinstance(seg, Nodes) for seg in chain.chain):
            raise RuntimeError("forward rejected")
        await orig_send(umo, chain)

    monkeypatch.setattr(plugin.context, "send_message", flaky_send)
    with respx.mock() as mock:
        mock.get(FULL_URL).mock(
            return_value=httpx.Response(200, json=push_payload_fallback)
        )
        assert await plugin._push_once() == 2

    qq_fallback_msgs = [
        "".join(chain.parts) for umo, chain in sent_messages if umo == "qq:group:11111"
    ]
    assert len(qq_fallback_msgs) == 2
    assert "新兑换码推送" in qq_fallback_msgs[0]
    assert "FALLBACK77" in qq_fallback_msgs[1]


async def test_astrbot_plugin_cmd_radar_routing_status_and_llm_forward(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data_dir = tmp_path / "plugin_data_routing"
    sent_messages = _install_astrbot_stubs(monkeypatch, data_dir)
    plugin_mod = _load_plugin_as_package(monkeypatch)

    from astrbot.api import AstrBotConfig
    from astrbot.api.event import AstrMessageEvent
    from astrbot.api.star import Context

    from src.models import MaintenanceInfo

    now = now_cn()
    many_nikke_codes = [
        RedeemCode(
            code=f"NIKKECODE{i:02d}",
            game_id="nikke",
            server="global",
            channel="社区聚合",
            rewards=f"Gems x{i * 100}",
            status="active",
            first_seen_at=now - timedelta(minutes=i),
            updated_at=now,
        )
        for i in range(1, 13)
    ]
    payload = RadarData(
        generated_at=now,
        games={
            "wuthering_waves": GameData(name="鸣潮", codes=[], maintenance=[]),
            "nikke": GameData(
                name="胜利女神：妮姬",
                codes=many_nikke_codes,
                maintenance=[
                    MaintenanceInfo(
                        game_id="nikke",
                        server="global",
                        title="Update Maintenance",
                        start_time=now - timedelta(hours=3),
                        end_time=now - timedelta(hours=1),
                        status="completed",
                        updated_at=now,
                    )
                ],
            ),
            "zzz": GameData(
                name="绝区零",
                codes=[
                    RedeemCode(
                        code="ZZZGLONE",
                        game_id="zzz",
                        server="global",
                        channel="Discord",
                        rewards="Polychrome x300",
                        status="active",
                        first_seen_at=now,
                        updated_at=now,
                    )
                ],
                maintenance=[],
            ),
        },
    ).model_dump(mode="json")

    plugin = plugin_mod.GameRadarPlugin(
        Context(),
        AstrBotConfig({"fetch_mode": "remote", "data_url": DEFAULT_DATA_URL}),
    )

    with respx.mock() as mock:
        mock.get(FULL_URL).mock(return_value=httpx.Response(200, json=payload))

        # 1. /radar nikke -> shortcut for radar_status(nikke), maint text/card + codes forward
        ev_nikke = AstrMessageEvent("qq:group:33333", message_str="/radar nikke")
        res_nikke = await _collect(plugin.cmd_radar(ev_nikke))
        assert len(res_nikke) == 3
        assert "【胜利女神：妮姬 (nikke)】" in res_nikke[0]
        assert "已完成" in res_nikke[0]
        assert "【胜利女神：妮姬】" in res_nikke[1]
        assert "NIKKECODE01" not in res_nikke[1]
        nikke_nodes = _extract_forward_nodes(res_nikke[2])
        assert nikke_nodes[1][2] == "NIKKECODE12"

        # 2. Prefixed message + server, and identity tag containing 'radar'
        ev_prefixed = AstrMessageEvent(
            "qq:group:33333", message_str="[主人(1061779868)] /radar 绝区零 国际服"
        )
        res_zzz = await _collect(plugin.cmd_radar(ev_prefixed))
        assert len(res_zzz) == 2
        assert "绝区零" in res_zzz[0]
        zzz_nodes = _extract_forward_nodes(res_zzz[1])
        assert zzz_nodes[1][2] == "ZZZGLONE"

        ev_radar_nick = AstrMessageEvent(
            "qq:group:33333", message_str="[radar(123)] /radar 绝区零"
        )
        res_nick = await _collect(plugin.cmd_radar(ev_radar_nick))
        assert len(res_nick) == 2
        assert "绝区零" in res_nick[0]

        # 3. /radar (empty) -> help fallback text
        res_help = await _collect(plugin.cmd_radar(AstrMessageEvent("qq:group:33333", "/radar")))
        assert len(res_help) == 1
        assert "/radar status" in res_help[0]

        # 4. /radar unknown -> friendly hint
        res_unknown = await _collect(
            plugin.cmd_radar(AstrMessageEvent("qq:group:33333", "/radar unknown_xxx"))
        )
        assert len(res_unknown) == 1
        assert "未识别的子命令或游戏" in res_unknown[0]

        # 5. /radar sub via cmd_radar
        res_sub = await _collect(
            plugin.cmd_radar(AstrMessageEvent("qq:group:33333", "/radar sub nikke"))
        )
        assert "胜利女神：妮姬 · 国服 / 国际服" in res_sub[0]

        # 6. /radar refresh admin check
        res_non_admin = await _collect(
            plugin.cmd_radar(
                AstrMessageEvent("qq:group:33333", "/radar refresh", is_admin=False)
            )
        )
        assert "权限不足" in res_non_admin[0]

        res_admin = await _collect(
            plugin.cmd_radar(
                AstrMessageEvent("qq:group:33333", "/radar refresh", is_admin=True)
            )
        )
        assert len(res_admin) == 3
        assert "【胜利女神：妮姬 (nikke)】" in res_admin[0]
        assert "【全游戏兑换码】" in res_admin[1]

        # 7. radar_status on empty game and non-forward platform falls back to plain text
        res_empty_status = await _collect(plugin.radar_status(ev_nikke, "鸣潮"))
        assert len(res_empty_status) == 1
        assert "暂无有效兑换码" in res_empty_status[0]

        tg_ev = AstrMessageEvent("tg:group:44444", platform_name="telegram", self_id="999")
        res_tg_status = await _collect(plugin.radar_status(tg_ev, "绝区零"))
        assert len(res_tg_status) == 1
        assert "ZZZGLONE" in res_tg_status[0]

        # 8. query_game_radar on aiocqhttp with > 5 active codes sends forward card + concise text
        sent_messages.clear()
        llm_fwd = await plugin.query_game_radar(ev_nikke, game="nikke", topic="all")
        assert len(sent_messages) == 1
        assert sent_messages[0][0] == "qq:group:33333"
        fwd_nodes = _extract_forward_nodes(sent_messages[0][1].chain)
        assert fwd_nodes[1][2] == "NIKKECODE12"
        assert "共 12 个（前 5 条预览）" in llm_fwd
        assert "切勿逐条复述兑换码" in llm_fwd

        # 9. query_game_radar on non-forward platform truncates to top 10 items
        llm_tg = await plugin.query_game_radar(tg_ev, game="nikke", topic="codes")
        assert "NIKKECODE12" in llm_tg
        assert "NIKKECODE03" in llm_tg
        assert "NIKKECODE02" not in llm_tg
        assert "其余 2 个有效兑换码已省略" in llm_tg

        # 10. query_game_radar with <= 5 codes does not forward
        sent_messages.clear()
        llm_small = await plugin.query_game_radar(ev_nikke, game="zzz", topic="codes")
        assert sent_messages == []
        assert "ZZZGLONE" in llm_small

        # 11. query_game_radar forward send failure degrades cleanly to truncated text
        async def fail_send(umo: str, chain: Any) -> None:
            raise RuntimeError("send failed")

        monkeypatch.setattr(plugin.context, "send_message", fail_send)
        llm_fallback = await plugin.query_game_radar(ev_nikke, game="nikke", topic="codes")
        assert "NIKKECODE12" in llm_fallback
        assert "NIKKECODE02" not in llm_fallback
        assert "其余 2 个有效兑换码已省略" in llm_fallback


async def test_astrbot_plugin_card_rendering_and_private_fallbacks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data_dir = tmp_path / "plugin_data_cards"
    sent_messages = _install_astrbot_stubs(monkeypatch, data_dir)
    plugin_mod = _load_plugin_as_package(monkeypatch)

    from astrbot.api import AstrBotConfig
    from astrbot.api.event import AstrMessageEvent
    from astrbot.api.message_components import Image
    from astrbot.api.star import Context

    from src.models import MaintenanceInfo
    from src.render_card import load_logo_data_uri

    rendered_calls: list[tuple[str, dict[str, Any] | None]] = []

    async def fake_html_render(
        html_str: str, data: dict[str, Any], options: dict[str, Any] | None = None
    ) -> str:
        rendered_calls.append((html_str, options))
        return f"https://cdn.local/card_{len(rendered_calls)}.jpg"

    now = now_cn()
    payload = RadarData(
        generated_at=now,
        games={
            "wuthering_waves": GameData(name="鸣潮", codes=[], maintenance=[]),
            "zzz": GameData(
                name="绝区零",
                codes=[
                    RedeemCode(
                        code="LOWCODE1",
                        game_id="zzz",
                        server="cn",
                        rewards="丁尼×5000",
                        status="active",
                        first_seen_at=now,
                        updated_at=now,
                    ),
                    RedeemCode(
                        code="TOPCODE9",
                        game_id="zzz",
                        server="cn",
                        channel="前瞻直播",
                        rewards="加密母带×2",
                        status="active",
                        first_seen_at=now,
                        updated_at=now,
                    ),
                    RedeemCode(
                        code="HISTCODE",
                        game_id="zzz",
                        server="cn",
                        tags=["往期"],
                        rewards="菲林×900",
                        status="active",
                        first_seen_at=now,
                        updated_at=now,
                    ),
                ],
                maintenance=[
                    MaintenanceInfo(
                        game_id="zzz",
                        server="cn",
                        version="3.5",
                        title="3.5版本维护",
                        start_time=now + timedelta(hours=2),
                        end_time=now + timedelta(hours=7),
                        status="upcoming",
                        compensation="菲林×300",
                        updated_at=now,
                    )
                ],
            ),
        },
    ).model_dump(mode="json")

    plugin = plugin_mod.GameRadarPlugin(
        Context(),
        AstrBotConfig({"fetch_mode": "remote", "data_url": DEFAULT_DATA_URL}),
    )
    plugin.html_render = fake_html_render

    with respx.mock() as mock:
        mock.get(FULL_URL).mock(return_value=httpx.Response(200, json=payload))

        # 1. Empty game does not call html_render and replies short plain text
        qq_group = AstrMessageEvent("qq:group:55555", platform_name="aiocqhttp", self_id="10086")
        empty_codes = await _collect(plugin.cmd_codes(qq_group, "鸣潮"))
        assert empty_codes == ["【鸣潮】当前暂无有效兑换码。"]
        empty_maint = await _collect(plugin.cmd_maintenance(qq_group, "鸣潮"))
        assert empty_maint == ["【鸣潮】当前暂无近期维护公告。"]
        assert rendered_calls == []

        # 2. OneBot group chat /兑换码 -> outside summary + forward [ImageNode, PureCodeNodes...]
        codes_group = await _collect(plugin.cmd_codes(qq_group, "绝区零"))
        assert len(codes_group) == 2
        assert isinstance(codes_group[0], str) and "2 个有效兑换码" in codes_group[0]
        fwd_nodes = _extract_forward_nodes(codes_group[1])
        assert len(fwd_nodes) == 3
        assert fwd_nodes[0][2].startswith("[IMAGE:https://cdn.local/card_1.jpg]")
        assert fwd_nodes[1][2] == "TOPCODE9"
        assert fwd_nodes[2][2] == "LOWCODE1"
        assert "HISTCODE" not in "\n".join(text for _, _, text in fwd_nodes)
        assert "TOPCODE9" in rendered_calls[0][0]
        assert "HISTCODE" not in rendered_calls[0][0]
        assert load_logo_data_uri() in rendered_calls[0][0]

        # 3. Private chat (QQ FriendMessage) & Telegram -> 1 overview image + 1 pure-code list text
        qq_private = AstrMessageEvent(
            "aiocqhttp:FriendMessage:98765", platform_name="aiocqhttp", self_id="10086"
        )
        codes_private = await _collect(plugin.cmd_codes(qq_private, "绝区零"))
        assert len(codes_private) == 2
        assert codes_private[0].startswith("[IMAGE:https://cdn.local/card_")
        assert codes_private[1] == "TOPCODE9\nLOWCODE1"

        tg_ev = AstrMessageEvent("tg:group:66666", platform_name="telegram", self_id="999")
        codes_tg = await _collect(plugin.cmd_codes(tg_ev, "绝区零"))
        assert len(codes_tg) == 2
        assert codes_tg[0].startswith("[IMAGE:https://cdn.local/card_")
        assert codes_tg[1] == "TOPCODE9\nLOWCODE1"

        # 4. /维护 & /radar games & /radar <游戏> render cards
        maint_res = await _collect(plugin.cmd_maintenance(qq_group, "绝区零"))
        assert len(maint_res) == 1 and maint_res[0].startswith("[IMAGE:https://cdn.local/card_")
        assert "v3.5" in rendered_calls[-1][0]
        assert load_logo_data_uri(pose="soon") in rendered_calls[-1][0]
        assert 'class="sw-sub"' not in rendered_calls[-1][0]

        games_res = await _collect(plugin.radar_games(qq_group))
        assert len(games_res) == 1 and games_res[0].startswith("[IMAGE:https://cdn.local/card_")
        assert load_logo_data_uri(pose="play") in rendered_calls[-1][0]
        games_text_res = await _collect(plugin.radar_games(qq_group, "text"))
        assert len(games_text_res) == 1 and "当前支持的游戏" in games_text_res[0]

        status_res = await _collect(
            plugin.cmd_radar(AstrMessageEvent("qq:group:55555", "/radar 绝区零"))
        )
        assert len(status_res) == 3
        assert status_res[0].startswith("[IMAGE:https://cdn.local/card_")
        assert "【绝区零】" in status_res[1]
        status_nodes = _extract_forward_nodes(status_res[2])
        assert status_nodes[1][2] == "TOPCODE9"

    # 5. Scheduled push with html_render -> sends maintenance card + codes forward/private card
    qq_group.message_str = "/radar sub 绝区零国服"
    await _collect(plugin.radar_sub(qq_group))
    qq_private.message_str = "/radar sub 绝区零国服"
    await _collect(plugin.radar_sub(qq_private))

    # Simulate later publications, retaining the feed's existing game coverage.
    empty_baseline = RadarData(
        generated_at=now + timedelta(seconds=1),
        games={gid: GameData(name=game["name"]) for gid, game in payload["games"].items()},
    ).model_dump(mode="json")

    payload["generated_at"] = (now + timedelta(seconds=2)).isoformat()
    sent_messages.clear()
    rendered_calls.clear()
    with respx.mock() as mock:
        mock.get(FULL_URL).mock(
            side_effect=[
                httpx.Response(200, json=empty_baseline),
                httpx.Response(200, json=payload),
            ]
        )
        assert await plugin._push_once() == 0
        assert await plugin._push_once() == 2

    maint_cards = [doc for doc, _ in rendered_calls if "游戏雷达维护更新播报" in doc]
    code_cards = [doc for doc, _ in rendered_calls if "新增有效兑换码速报" in doc]
    assert maint_cards and code_cards
    for doc in maint_cards:
        assert load_logo_data_uri(pose="soon") in doc
        assert 'class="sw-sub"' not in doc
    for doc in code_cards:
        assert load_logo_data_uri() in doc

    group_chains = [chain for umo, chain in sent_messages if umo == "qq:group:55555"]
    assert len(group_chains) == 3
    assert any(isinstance(seg, Image) for seg in group_chains[0].chain)
    assert "新兑换码推送" in "".join(group_chains[1].parts)
    push_nodes = _extract_forward_nodes(group_chains[2].chain)
    assert push_nodes[0][2].startswith("[IMAGE:https://cdn.local/card_")
    assert push_nodes[1][2] == "TOPCODE9"
    assert push_nodes[2][2] == "LOWCODE1"

    priv_chains = [chain for umo, chain in sent_messages if umo == "aiocqhttp:FriendMessage:98765"]
    assert len(priv_chains) == 3
    assert any(isinstance(seg, Image) for seg in priv_chains[0].chain)
    assert any(isinstance(seg, Image) for seg in priv_chains[1].chain)
    assert "".join(priv_chains[2].parts) == "TOPCODE9\nLOWCODE1"


def test_astrbot_plugin_llm_vision_model_config_wiring(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _install_astrbot_stubs(monkeypatch, tmp_path / "plugin_data_vision")
    plugin_mod = _load_plugin_as_package(monkeypatch)

    from astrbot.api import AstrBotConfig
    from astrbot.api.star import Context

    plugin_text = plugin_mod.GameRadarPlugin(
        Context(),
        AstrBotConfig(
            {
                "fetch_mode": "remote",
                "enable_llm_fallback": True,
                "llm_api_key": "k",
                "llm_base_url": "https://llm.local/v1",
                "llm_model": "gpt-4o-mini",
            }
        ),
    )
    assert plugin_text.service.llm_parser is not None
    assert plugin_text.service.llm_parser.has_text_model is True
    assert plugin_text.service.llm_parser.has_vision_model is False

    plugin_vision = plugin_mod.GameRadarPlugin(
        Context(),
        AstrBotConfig(
            {
                "fetch_mode": "remote",
                "enable_llm_fallback": True,
                "llm_api_key": "k",
                "llm_base_url": "https://llm.local/v1",
                "llm_model": "gpt-4o-mini",
                "llm_vision_model": "qwen-vl-max",
            }
        ),
    )
    assert plugin_vision.service.llm_parser is not None
    assert plugin_vision.service.llm_parser.has_vision_model is True
    assert plugin_vision.service.llm_parser.vision_model == "qwen-vl-max"
