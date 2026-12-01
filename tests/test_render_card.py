from __future__ import annotations

import ast
import base64
import importlib.util
import re
import struct
import sys
import types
from pathlib import Path

import pytest

from src.adapters.base import BaseGameAdapter
from src.config import ROOT_DIR
from src.main import main as cli_main
from src.render_card import (
    ASSETS_DIR,
    build_help_card_html,
    build_help_text,
    get_project_version,
    load_game_icon_data_uri,
    load_logo_data_uri,
)

EXPECTED_GAME_IDS = (
    "wuthering_waves",
    "zzz",
    "genshin",
    "hsr",
    "pgr",
    "nikke",
    "blue_archive",
    "arknights",
    "endfield",
)


def _read_png_dimensions(path: Path) -> tuple[int, int]:
    raw = path.read_bytes()
    assert raw[:8] == b"\x89PNG\r\n\x1a\n", f"{path} is not a valid PNG"
    assert raw[12:16] == b"IHDR", f"{path} missing IHDR chunk"
    width, height = struct.unpack(">II", raw[16:24])
    return width, height


class _DummyAdapterA(BaseGameAdapter):
    game_id = "wuthering_waves"
    display_name = "鸣潮"
    aliases = ("鸣潮", "mc", "ww")
    supported_servers = ("cn", "global")
    icon_filename = "wuthering_waves.png"

    async def fetch_codes(self):
        return []

    async def fetch_maintenance(self):
        return []


class _DummyXSSAdapter(BaseGameAdapter):
    game_id = "xss_demo"
    display_name = '<script>alert("xss")</script>'
    aliases = ("<b>bad</b>",)
    supported_servers = ("cn",)
    icon_filename = "missing_xss.png"

    async def fetch_codes(self):
        return []

    async def fetch_maintenance(self):
        return []


def test_visual_assets_exist_and_within_budget() -> None:
    logo_svg = ASSETS_DIR / "logo.svg"
    logo_png = ASSETS_DIR / "logo.png"
    assert logo_svg.is_file()
    svg_text = logo_svg.read_text(encoding="utf-8")
    assert "<svg" in svg_text
    assert 'viewBox="0 0 128 128"' in svg_text

    assert logo_png.is_file()
    assert _read_png_dimensions(logo_png) == (256, 256)

    total_bytes = 0
    for gid in EXPECTED_GAME_IDS:
        icon_path = ASSETS_DIR / "icons" / f"{gid}.png"
        assert icon_path.is_file(), f"Missing icon: {icon_path}"
        assert _read_png_dimensions(icon_path) == (96, 96)
        size = icon_path.stat().st_size
        assert size <= 15 * 1024, f"{icon_path.name} exceeds 15 KB ({size} bytes)"
        total_bytes += size

    assert total_bytes < 120 * 1024, f"Total icons size {total_bytes} bytes >= 120 KB"


def test_build_help_card_html_and_escaping(tmp_path: Path) -> None:
    html_doc = build_help_card_html(adapters=[_DummyAdapterA, _DummyXSSAdapter], version="0.2.0")
    assert html_doc.lstrip().startswith("<!DOCTYPE html>")
    assert "<html" in html_doc and "</html>" in html_doc
    assert "游戏前瞻雷达 · Game Pulse Radar" in html_doc
    assert "v0.2.0" in html_doc
    assert "2 款游戏支持" in html_doc
    assert "鸣潮" in html_doc
    assert '<meta name="viewport" content="width=860, initial-scale=1">' in html_doc
    assert "max-width: 860px;" in html_doc

    # Verify XSS escaping
    assert '<script>alert("xss")</script>' not in html_doc
    assert "&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;" in html_doc
    assert "&lt;b&gt;bad&lt;/b&gt;" in html_doc

    # Verify all <img src="..."> use inline base64 data URIs and never http(s) URLs
    img_srcs = re.findall(r'<img[^>]+src="([^"]+)"', html_doc)
    assert len(img_srcs) >= 3  # logo + 2 game icons
    for src in img_srcs:
        assert not src.startswith(("http://", "https://"))
        assert src.startswith("data:image/")
        assert ";base64," in src

    # Missing logo directory falls back cleanly to inline SVG data URI
    fallback_logo = load_logo_data_uri(assets_dir=tmp_path / "no_assets")
    assert fallback_logo.startswith("data:image/svg+xml;base64,")


def test_load_game_icon_fallback_badge(tmp_path: Path) -> None:
    # Existing icon loads as PNG data URI
    existing_uri = load_game_icon_data_uri("wuthering_waves", "鸣潮")
    assert existing_uri.startswith("data:image/png;base64,")

    # Missing icon generates deterministic pastel SVG initial badge
    badge_uri = load_game_icon_data_uri(
        "nonexistent_game",
        "星穹铁道",
        assets_dir=tmp_path / "empty_assets",
    )
    assert badge_uri.startswith("data:image/svg+xml;base64,")
    payload = badge_uri.split(",", 1)[1]
    decoded_svg = base64.b64decode(payload).decode("utf-8")
    assert "<svg" in decoded_svg
    assert ">星</text>" in decoded_svg


def test_build_help_text_contains_commands_and_games() -> None:
    text = build_help_text(adapters=[_DummyAdapterA], version=get_project_version())
    for expected in (
        "/兑换码",
        "/维护",
        "/radar status",
        "/radar codes",
        "/radar maint",
        "/radar games",
        "/radar sub",
        "/radar unsub",
        "/radar subs",
        "/radar refresh",
        "/radar help [text]",
        "鸣潮",
        "wuthering_waves",
    ):
        assert expected in text


def test_cli_export_help_html(tmp_path: Path) -> None:
    out_file = tmp_path / "help_preview.html"
    rc = cli_main(["--export-help-html", str(out_file)])
    assert rc == 0
    assert out_file.is_file()
    content = out_file.read_text(encoding="utf-8")
    assert "<!DOCTYPE html>" in content
    assert "游戏前瞻雷达 · Game Pulse Radar" in content


def test_render_card_pure_stdlib_no_astrbot_or_logging() -> None:
    render_card_path = ROOT_DIR / "src" / "render_card.py"
    tree = ast.parse(render_card_path.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            if node.level == 0:
                imported.add(node.module.split(".")[0])

    assert "astrbot" not in imported
    assert "logging" not in imported
    assert "httpx" not in imported
    assert "pydantic" not in imported


def _install_local_astrbot_stubs(
    monkeypatch: pytest.MonkeyPatch,
    data_dir: Path,
    *,
    with_html_render: bool = True,
) -> list[str]:
    warnings: list[str] = []

    astrbot_mod = types.ModuleType("astrbot")
    api_mod = types.ModuleType("astrbot.api")
    event_mod = types.ModuleType("astrbot.api.event")
    star_mod = types.ModuleType("astrbot.api.star")

    class _Logger:
        def debug(self, *a, **kw):
            pass

        def info(self, *a, **kw):
            pass

        def warning(self, msg, *args, **kw):
            warnings.append(msg % args if args else str(msg))

        def error(self, *a, **kw):
            pass

    class AstrBotConfig(dict):
        pass

    class MessageChain:
        def message(self, text: str) -> MessageChain:
            return self

    class AstrMessageEvent:
        def __init__(self, message_str: str = "") -> None:
            self.unified_msg_origin = "qq:group:help_test"
            self.message_str = message_str

        def plain_result(self, text: str) -> tuple[str, str]:
            return ("plain", text)

        def image_result(self, url: str) -> tuple[str, str]:
            return ("image", url)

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
        pass

    class Star:
        def __init__(self, context: Context) -> None:
            self.context = context

    if with_html_render:

        async def _default_html_render(
            html_str: str, data: dict, options: dict | None = None
        ) -> str:
            return "file:///tmp/help_card.png"

        Star.html_render = _default_html_render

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
    return warnings


def _load_root_plugin_module(monkeypatch: pytest.MonkeyPatch, suffix: str):
    pkg_name = f"test_help_plugin_{suffix}"
    pkg = types.ModuleType(pkg_name)
    pkg.__path__ = [str(ROOT_DIR)]
    monkeypatch.setitem(sys.modules, pkg_name, pkg)

    spec = importlib.util.spec_from_file_location(f"{pkg_name}.main", ROOT_DIR / "main.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, mod)
    spec.loader.exec_module(mod)
    return mod, sys.modules["astrbot.api.event"].AstrMessageEvent, sys.modules["astrbot.api.star"]


async def _collect_results(agen):
    items = []
    async for item in agen:
        items.append(item)
    return items


@pytest.mark.asyncio
async def test_plugin_radar_help_renders_image_and_supports_text_and_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    warnings = _install_local_astrbot_stubs(monkeypatch, tmp_path / "data", with_html_render=True)
    mod, EventCls, star_mod = _load_root_plugin_module(monkeypatch, "with_render")
    plugin = mod.GameRadarPlugin(star_mod.Context(), {})

    # 1. html_render succeeds -> passes high-res options and yields image_result
    rendered_calls: list[tuple[str, dict | None]] = []

    async def fake_render(html_str: str, data: dict, options: dict | None = None) -> str:
        rendered_calls.append((html_str, options))
        return "https://example.invalid/help.png"

    plugin.html_render = fake_render
    res1 = await _collect_results(plugin.radar_help(EventCls("/radar help")))
    assert res1 == [("image", "https://example.invalid/help.png")]
    assert len(rendered_calls) == 1
    assert "游戏前瞻雷达 · Game Pulse Radar" in rendered_calls[0][0]
    assert rendered_calls[0][1] == {
        "type": "jpeg",
        "quality": 92,
        "full_page": True,
        "viewport_width": 860,
        "device_scale_factor_level": "ultra",
    }

    # 2. /radar help text -> skips html_render, yields plain text
    res2 = await _collect_results(plugin.radar_help(EventCls("/radar help text")))
    assert len(res2) == 1
    assert res2[0][0] == "plain"
    assert "/radar help [text]" in res2[0][1]
    assert len(rendered_calls) == 1

    # 3. Extended options rejected -> logs warning & retries with standard compat options
    compat_calls: list[dict | None] = []

    async def compat_fallback_render(
        html_str: str, data: dict, options: dict | None = None
    ) -> str:
        compat_calls.append(options)
        if options and (
            "device_scale_factor_level" in options or "viewport_width" in options
        ):
            raise RuntimeError("422 unsupported options")
        return "https://example.invalid/help_compat.png"

    plugin.html_render = compat_fallback_render
    res_compat = await _collect_results(plugin.radar_help(EventCls("/radar help")))
    assert res_compat == [("image", "https://example.invalid/help_compat.png")]
    assert len(compat_calls) == 2
    assert compat_calls[1] == {
        "type": "jpeg",
        "quality": 92,
        "full_page": True,
    }
    assert any("422 unsupported options" in w for w in warnings)

    # 4. Both render attempts raise RuntimeError -> logs warning & falls back to plain text
    async def failing_render(
        html_str: str, data: dict, options: dict | None = None
    ) -> str:
        raise RuntimeError("playwright crashed")

    plugin.html_render = failing_render
    res3 = await _collect_results(plugin.radar_help(EventCls("/radar help")))
    assert len(res3) == 1
    assert res3[0][0] == "plain"
    assert "/兑换码" in res3[0][1]
    assert any("playwright crashed" in w for w in warnings)


@pytest.mark.asyncio
async def test_plugin_radar_help_missing_html_render_falls_back(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _install_local_astrbot_stubs(monkeypatch, tmp_path / "data", with_html_render=False)
    mod, EventCls, star_mod = _load_root_plugin_module(monkeypatch, "no_render")
    plugin = mod.GameRadarPlugin(star_mod.Context(), {})

    assert not hasattr(plugin, "html_render")
    res = await _collect_results(plugin.radar_help(EventCls("/radar help")))
    assert len(res) == 1
    assert res[0][0] == "plain"
    assert "/radar status" in res[0][1]
