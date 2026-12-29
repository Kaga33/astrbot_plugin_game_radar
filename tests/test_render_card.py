from __future__ import annotations

import ast
import base64
import importlib.util
import re
import struct
import subprocess
import sys
import types
from datetime import datetime, timedelta
from pathlib import Path
from textwrap import dedent
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.adapters.base import BaseGameAdapter
from src.briefing import today
from src.card_renderer import export_card_artifact
from src.config import CN_TZ, ROOT_DIR, now_cn
from src.main import main as cli_main
from src.models import GameData, MaintenanceInfo, RadarData, RedeemCode
from src.render_card import (
    ASSETS_DIR,
    build_codes_card_html,
    build_games_card_html,
    build_help_card_html,
    build_help_text,
    build_maintenance_card_html,
    build_subs_card_html,
    build_today_card_html,
    get_project_version,
    load_game_icon_data_uri,
    load_logo_data_uri,
    resolve_card_theme,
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
    "nte",
)


def _read_png_dimensions(path: Path) -> tuple[int, int]:
    raw = path.read_bytes()
    assert raw[:8] == b"\x89PNG\r\n\x1a\n", f"{path} is not a valid PNG"
    assert raw[12:16] == b"IHDR", f"{path} missing IHDR chunk"
    width, height = struct.unpack(">II", raw[16:24])
    return width, height


def _assert_bunny(doc: str, pose: str) -> None:
    path = ASSETS_DIR / "logo.svg" if pose == "star" else ASSETS_DIR / "bunny" / f"{pose}.png"
    mime = "svg+xml" if pose == "star" else "png"
    sources = re.findall(r'<img class="sw-logo" src="([^"]+)"', doc)
    assert sources == [f"data:image/{mime};base64," + base64.b64encode(path.read_bytes()).decode()]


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

    for path in (logo_png, ROOT_DIR / "logo.png"):
        assert path.is_file()
        assert _read_png_dimensions(path) == (256, 256)
        assert path.read_bytes()[25] == 6  # PNG IHDR color type 6 supports RGBA.
    assert logo_png.read_bytes() == (ROOT_DIR / "logo.png").read_bytes()
    poses = {logo_png.read_bytes()}
    for name in ("guide", "play", "listen", "nap", "soon", "maint", "check"):
        path = ASSETS_DIR / "bunny" / f"{name}.png"
        assert _read_png_dimensions(path) == (256, 256)
        raw = path.read_bytes()
        assert raw[25] == 6
        poses.add(raw)
    assert len(poses) == 8

    total_bytes = 0
    for gid in EXPECTED_GAME_IDS:
        icon_path = ASSETS_DIR / "icons" / f"{gid}.png"
        assert icon_path.is_file(), f"Missing icon: {icon_path}"
        assert _read_png_dimensions(icon_path) == (96, 96)
        size = icon_path.stat().st_size
        assert size <= 15 * 1024, f"{icon_path.name} exceeds 15 KB ({size} bytes)"
        total_bytes += size

    assert total_bytes < 120 * 1024, f"Total icons size {total_bytes} bytes >= 120 KB"


def test_resolve_card_theme() -> None:
    assert resolve_card_theme(None) == "dark"
    assert resolve_card_theme("dark") == "dark"
    assert resolve_card_theme("深色") == "dark"
    assert resolve_card_theme("light") == "light"
    assert resolve_card_theme("浅色") == "light"

    day_dt = datetime(2026, 6, 1, 13, 0, tzinfo=CN_TZ)
    night_dt = datetime(2026, 6, 1, 22, 0, tzinfo=CN_TZ)
    assert resolve_card_theme("auto", now=day_dt) == "light"
    assert resolve_card_theme("自动", now=night_dt) == "dark"


def test_build_help_card_html_and_escaping(tmp_path: Path) -> None:
    now = now_cn()
    sample_data = RadarData(
        generated_at=now,
        games={
            "wuthering_waves": GameData(
                name="鸣潮",
                codes=[
                    RedeemCode(
                        code="WWLIVE999",
                        game_id="wuthering_waves",
                        server="cn",
                        rewards="星声×100",
                        status="active",
                        first_seen_at=now,
                        updated_at=now,
                    )
                ],
                maintenance=[
                    MaintenanceInfo(
                        game_id="wuthering_waves",
                        server="cn",
                        version="3.5",
                        title="3.5版本维护",
                        start_time=now - timedelta(hours=1),
                        end_time=now + timedelta(hours=3),
                        status="ongoing",
                        updated_at=now,
                    )
                ],
            ),
        },
    )

    html_doc = build_help_card_html(
        adapters=[_DummyAdapterA, _DummyXSSAdapter],
        version="0.2.0",
        radar_data=sample_data,
        data_source="cache",
        subscriptions={"wuthering_waves": ["cn"]},
        enable_push=True,
        theme="dark",
    )
    _assert_bunny(html_doc, "guide")
    assert html_doc.lstrip().startswith("<!DOCTYPE html>")
    assert '<html lang="zh-CN" class="theme-dark">' in html_doc
    assert "游戏前瞻雷达 · Game Pulse Radar" in html_doc
    assert "v0.2.0" in html_doc
    assert "2 款游戏支持" in html_doc
    assert "已订阅 1 款 · 推送已开" in html_doc
    assert "鸣潮" in html_doc
    assert "维护中" in html_doc
    assert "未知" in html_doc
    assert "1 码" in html_doc
    assert "数据更新时间：" in html_doc
    assert "本地缓存(实时状态)" in html_doc
    assert 'class="badge-label"' in html_doc
    assert "M2.0 5.6L4.6 8.2L10.0 2.8" in html_doc
    assert '<meta name="viewport" content="width=860, initial-scale=1">' in html_doc
    assert "max-width: 860px;" in html_doc

    # When checked_at differs from generated_at, footer shows both sync & content change times
    synced_doc = build_help_card_html(
        adapters=[_DummyAdapterA],
        version="0.2.5",
        radar_data=sample_data,
        data_source="cache",
        checked_at=now + timedelta(hours=5),
        theme="dark",
    )
    assert "最近同步：" in synced_doc
    assert "内容变更：" in synced_doc

    # When checked_at equals generated_at, footer keeps 数据更新时间：
    equal_sync_doc = build_help_card_html(
        adapters=[_DummyAdapterA],
        version="0.2.5",
        radar_data=sample_data,
        data_source="cache",
        checked_at=now,
        theme="dark",
    )
    assert "数据更新时间：" in equal_sync_doc
    assert "最近同步：" not in equal_sync_doc

    # Light theme & no data fallback
    light_doc = build_help_card_html(
        adapters=[_DummyAdapterA],
        version="0.2.0",
        radar_data=None,
        theme="light",
    )
    assert '<html lang="zh-CN" class="theme-light">' in light_doc
    assert "实时状态暂未同步（拉取失败），游戏状态标记为未知" in light_doc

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


def test_build_subs_card_html_active_and_empty() -> None:
    now = now_cn()
    sample_data = RadarData(
        generated_at=now,
        games={
            "wuthering_waves": GameData(
                name="鸣潮",
                codes=[
                    RedeemCode(
                        code="SUBCODE1",
                        game_id="wuthering_waves",
                        server="cn",
                        rewards="星声×100",
                        status="active",
                        first_seen_at=now,
                        updated_at=now,
                    )
                ],
                maintenance=[
                    MaintenanceInfo(
                        game_id="wuthering_waves",
                        server="global",
                        version="3.5",
                        title="Global Maintenance",
                        start_time=now + timedelta(hours=2),
                        end_time=now + timedelta(hours=7),
                        end_time_estimated=True,
                        compensation="Astrite×300",
                        status="upcoming",
                        updated_at=now,
                    )
                ],
            ),
        },
    )

    subs_html = build_subs_card_html(
        {"wuthering_waves": ["cn", "global"], '<script>bad</script>': ["cn"]},
        radar_data=sample_data,
        data_source="remote",
        enable_push=True,
        push_interval_minutes=15,
        adapters=[_DummyAdapterA],
        version="0.2.5",
        theme="dark",
    )
    assert '<html lang="zh-CN" class="theme-dark">' in subs_html
    assert "当前会话订阅看板 · Radar Subscriptions" in subs_html
    assert "定时推送已开启" in subs_html
    assert "每 15 分钟自动检查" in subs_html
    assert "共订阅 2 款游戏" in subs_html
    assert "即将维护" in subs_html
    assert "1 个有效码" in subs_html
    assert "(预计)" in subs_html
    assert "远程最新" in subs_html
    assert '<script>bad</script>' not in subs_html
    assert "&lt;script&gt;bad&lt;/script&gt;" in subs_html

    img_srcs = re.findall(r'<img[^>]+src="([^"]+)"', subs_html)
    assert len(img_srcs) >= 2
    for src in img_srcs:
        assert src.startswith("data:image/")
        assert ";base64," in src

    empty_html = build_subs_card_html({}, enable_push=False, theme="light")
    _assert_bunny(subs_html, "listen")
    _assert_bunny(empty_html, "nap")
    assert '<html lang="zh-CN" class="theme-light">' in empty_html
    assert "当前会话暂未订阅任何游戏" in empty_html
    assert "定时推送未开启" in empty_html


def test_subscriptions_only_count_visible_codes_on_subscribed_servers() -> None:
    game = _DummyAdapterA.game_id
    codes = [
        {"server": "global", "code": "GLOBAL1", "status": "active"},
        {"server": "cn", "code": "EXPIRED1", "status": "expired"},
        {"server": "cn", "code": "HISTORY1", "status": "active", "tags": ["往期"]},
    ]
    data = {"games": {game: {"codes": codes}}}
    cn = build_subs_card_html({game: ["cn"]}, radar_data=data, adapters=[_DummyAdapterA])
    _assert_bunny(cn, "guide")  # Saved subscriptions, but scheduled delivery is disabled.
    _assert_bunny(build_subs_card_html({game: []}, enable_push=True), "nap")
    assert cn.count("暂无有效码") == 2  # Game header and the only subscribed server row.
    assert "1 个有效码" not in cn
    both = build_subs_card_html(
        {game: ["cn", "global"]}, radar_data=data, adapters=[_DummyAdapterA]
    )
    assert both.count("1 个有效码") == 2
    assert both.count("暂无有效码") == 1


@pytest.mark.parametrize("theme", ["dark", "light"])
def test_maintenance_unconfirmed_delay_has_neutral_status(theme: str) -> None:
    delayed = {
        "server": "cn",
        "title": "延迟开服公告",
        "status": "completed",
        "start_time": "2026-12-17T06:00:00+08:00",
        "end_time": None,
        "end_time_estimated": True,
    }
    doc = build_maintenance_card_html(
        maint_by_game=[("nte", "异环", [delayed])],
        theme=theme,
        now=datetime(2026, 12, 19, 8, tzinfo=CN_TZ),
    )
    _assert_bunny(doc, "check")
    assert "延期，开服时间未确认" in doc
    assert "维护已完成" not in doc
    for cls in ("maint-game-block", "maint-item-row", "maint-countdown"):
        assert f'class="{cls} status-unknown"' in doc
        style = doc.split(f".{cls}.status-unknown {{", 1)[1].split("}", 1)[0]
        if cls == "maint-countdown":
            assert "var(--status-unknown-bg)" in style
            assert "var(--status-unknown-text)" in style
        else:
            assert "var(--status-unknown-dot)" in style


def test_today_bunny_only_uses_visible_rows_of_the_selected_page() -> None:
    now = datetime(2026, 12, 1, 9, tzinfo=CN_TZ)
    game = GameData(name="绝区零", codes=[
        RedeemCode(game_id="zzz", code=f"FRESH{i}", first_seen_at=now, updated_at=now)
        for i in range(6)
    ], maintenance=[MaintenanceInfo(
        game_id="zzz", title="维护", status="ongoing",
        start_time=now - timedelta(hours=1), updated_at=now,
    )])
    data = RadarData(generated_at=now, games={"zzz": game})

    def card(**kwargs) -> str:
        report = today(data, now, "绝区零", **kwargs)
        return build_today_card_html(report, radar_data=data, now=now)

    _assert_bunny(card(), "maint")
    _assert_bunny(card(page=2), "star")
    game.maintenance[0].title = "维护延期"
    game.maintenance[0].end_time_estimated = True
    delayed = card()
    _assert_bunny(delayed, "check")
    assert "延期，开服时间未确认" in delayed
    game.codes[0].expire_at = now + timedelta(hours=2)
    _assert_bunny(card(maintenance=False), "soon")
    game.codes.clear()
    _assert_bunny(card(maintenance=False), "nap")


def test_bunny_is_selected_from_displayed_maintenance_windows() -> None:
    now = datetime(2026, 12, 1, 9, tzinfo=CN_TZ)
    schedule = {"server": "cn", "status": "upcoming", "start_time": now + timedelta(hours=1)}
    repair = {"server": "global", "status": "ongoing", "start_time": now - timedelta(hours=1)}
    delay = {**repair, "title": "停服维护延期", "end_time_estimated": True, "end_time": None}
    data = {"games": {"nte": {"name": "异环", "maintenance": [schedule, repair]}}}
    _assert_bunny(build_maintenance_card_html(radar_data=data, now=now), "maint")
    _assert_bunny(build_maintenance_card_html(radar_data=data, server="cn", now=now), "soon")

    # The push payload can cover fewer games and servers than the source snapshot.
    def push(*records):
        return build_maintenance_card_html(
            radar_data=data,
            maint_by_game=[("nte", "异环", records)],
            title_override="游戏雷达维护更新播报",
            now=now,
        )

    _assert_bunny(push(delay), "check")
    _assert_bunny(push({**delay, "end_time": now + timedelta(hours=1)}), "maint")
    _assert_bunny(push(schedule, delay), "check")
    _assert_bunny(push(delay, {**repair, "server": "cn"}), "maint")
    _assert_bunny(push({**repair, "status": "completed", "end_time": now}), "guide")
    _assert_bunny(push(), "guide")


def test_maintenance_header_omits_empty_subtitles_and_escapes_custom_text() -> None:
    for value in (None, "", "  "):
        doc = build_maintenance_card_html(subtitle_override=value, server="cn", adapters=[])
        header = doc.split("</header>", 1)[0]
        assert 'class="sw-sub"' not in header
        assert "突出维护状态色块" not in doc and "范围：" not in header
        assert "国服 · 0 款游戏" in header
        assert "北京时间" in doc.split("</header>", 1)[1]
    custom = build_maintenance_card_html(subtitle_override=" <公告> & 提醒 ", adapters=[])
    assert '<div class="sw-sub">&lt;公告&gt; &amp; 提醒</div>' in custom


def test_bunny_fallback_stays_within_injected_assets(tmp_path: Path) -> None:
    (tmp_path / "bunny").mkdir()
    (tmp_path / "bunny" / "guide.png").write_bytes(b"not a PNG")
    (tmp_path / "logo.png").write_bytes((ASSETS_DIR / "logo.png").read_bytes())
    star = load_logo_data_uri(tmp_path)
    assert star.startswith("data:image/png;base64,")
    assert load_logo_data_uri(tmp_path, pose="guide") == star
    assert load_logo_data_uri(tmp_path, pose="play") == star
    (tmp_path / "logo.svg").write_bytes((ASSETS_DIR / "logo.svg").read_bytes())
    _assert_bunny(build_help_card_html(assets_dir=tmp_path, adapters=[]), "star")
    assert load_logo_data_uri(tmp_path, pose="../logo") == load_logo_data_uri(tmp_path)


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


def test_game_icon_rejects_outside_paths_and_non_images(tmp_path: Path) -> None:
    icons = tmp_path / "icons"
    icons.mkdir()
    outside = tmp_path / "other.png"
    outside.write_bytes(b"outside")
    (icons / "other.png").write_bytes(b"inside")
    (icons / "data.txt").write_text("private", encoding="utf-8")
    for gid, filename in [
        ("../other", ""),
        (r"..\other", ""),
        (str(outside.with_suffix("")), ""),
        ("other", "../other.png"),
        ("other", str(outside)),
        ("other", "data.txt"),
    ]:
        uri = load_game_icon_data_uri(gid, "演示", filename, tmp_path)
        assert uri.startswith("data:image/svg+xml;base64,")


def test_game_icon_rejects_links_outside_icon_directory(tmp_path: Path) -> None:
    icons = tmp_path / "icons"
    icons.mkdir()
    outside = tmp_path / "other.png"
    outside.write_bytes(b"outside")
    try:
        (icons / "link.png").symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"Cannot create symlinks in this environment: {exc}")
    uri = load_game_icon_data_uri("link", "演示", assets_dir=tmp_path)
    assert uri.startswith("data:image/svg+xml;base64,")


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
        "/radar subs [dark|light|text]",
        "/radar refresh",
        "/radar help [dark|light|text]",
        "鸣潮",
        "wuthering_waves",
    ):
        assert expected in text


def test_cli_export_help_and_subs_html(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("src.main.LATEST_PATH", tmp_path / "missing.json")
    help_file = tmp_path / "help_preview.html"
    rc = cli_main(["--export-help-html", str(help_file), "--card-theme", "light"])
    assert rc == 0
    assert help_file.is_file()
    content = help_file.read_text(encoding="utf-8")
    assert "<!DOCTYPE html>" in content
    assert 'class="theme-light"' in content
    assert "游戏前瞻雷达 · Game Pulse Radar" in content
    assert "实时状态暂未同步" in content
    assert f"{len(EXPECTED_GAME_IDS)} 款游戏支持" in content

    subs_file = tmp_path / "subs_preview.html"
    rc_subs = cli_main(["--export-subs-html", str(subs_file), "--card-theme", "dark"])
    assert rc_subs == 0
    assert subs_file.is_file()
    subs_content = subs_file.read_text(encoding="utf-8")
    assert 'class="theme-dark"' in subs_content
    assert "当前会话订阅看板 · Radar Subscriptions" in subs_content


def test_render_card_pure_stdlib_no_astrbot_or_logging() -> None:
    for rel_path in ("render_card.py", "code_ranking.py", "card_renderer.py"):
        module_path = ROOT_DIR / "src" / rel_path
        tree = ast.parse(module_path.read_text(encoding="utf-8"))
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


def test_all_card_templates_work_without_site_packages() -> None:
    # A fresh interpreter also catches transitive imports hidden by the pytest process.
    script = dedent("""
        import sys
        from types import SimpleNamespace
        sys.path.insert(0, sys.argv[1])
        from src import render_card as card

        assert 'src.adapters' not in sys.modules
        game = SimpleNamespace(game_id='sample', display_name='Injected')
        assert 'Injected' in card.build_help_text(adapters=[game])
        assert 'Injected' in card.build_games_card_html(adapters=[game])
        data = {'games': {'sample': {
            'name': 'Snapshot',
            'codes': [{'code': 'DEMO1234', 'server': 'global', 'status': 'active'}],
            'maintenance': [{'title': 'Update', 'server': 'cn', 'status': 'ongoing'}],
        }}}
        for builder in (
            card.build_help_card_html, card.build_games_card_html, card.build_codes_card_html,
            card.build_maintenance_card_html,
        ):
            assert 'Snapshot' in builder(radar_data=data)
        subs = card.build_subs_card_html({'sample': ['cn']}, radar_data=data)
        assert 'Snapshot' in subs and '1 个有效码' not in subs
        assert not {'src.models', 'src.llm_parser', 'httpx', 'pydantic'} & sys.modules.keys()
    """)
    subprocess.run(
        [sys.executable, "-I", "-B", "-S", "-X", "utf8", "-c", script, str(ROOT_DIR)],
        check=True,
    )


def test_build_codes_maint_and_games_cards_html_and_filtering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = now_cn()
    data = RadarData(
        generated_at=now,
        games={
            "zzz": GameData(
                name="绝区零",
                codes=[
                    RedeemCode(
                        code="ZZZSMALL",
                        game_id="zzz",
                        server="cn",
                        rewards="丁尼×5000",
                        expire_at=None,
                        status="active",
                        first_seen_at=now,
                        updated_at=now,
                    ),
                    RedeemCode(
                        code="ZZZTOP",
                        game_id="zzz",
                        server="cn",
                        channel="前瞻直播",
                        rewards="菲林×300",
                        expire_at=now + timedelta(hours=10),
                        status="active",
                        first_seen_at=now,
                        updated_at=now,
                    ),
                    RedeemCode(
                        code="ZZZHIST",
                        game_id="zzz",
                        server="cn",
                        tags=["往期"],
                        rewards="菲林×600",
                        status="active",
                        first_seen_at=now,
                        updated_at=now,
                    ),
                    RedeemCode(
                        code="ZZZEXP",
                        game_id="zzz",
                        server="cn",
                        rewards="菲林×100",
                        status="expired",
                        first_seen_at=now - timedelta(days=3),
                        updated_at=now,
                    ),
                ],
                maintenance=[
                    MaintenanceInfo(
                        game_id="zzz",
                        server="cn",
                        version="3.5",
                        title="3.5版本停服维护",
                        start_time=now + timedelta(hours=3),
                        end_time=now + timedelta(hours=8),
                        end_time_estimated=True,
                        compensation="菲林×300",
                        status="upcoming",
                        updated_at=now,
                    )
                ],
            )
        },
    )

    # 1. Codes card: excludes historical/expired, sorts top first, omits '未公布'
    codes_html = build_codes_card_html(radar_data=data, game_id="zzz", theme="dark", now=now)
    _assert_bunny(codes_html, "star")
    assert "<!DOCTYPE html>" in codes_html
    assert "ZZZTOP" in codes_html
    assert "ZZZSMALL" in codes_html
    assert "ZZZHIST" not in codes_html
    assert "ZZZEXP" not in codes_html
    assert "未公布" not in codes_html
    assert codes_html.index("ZZZTOP") < codes_html.index("ZZZSMALL")
    assert "菲林×300" in codes_html

    # 2. Maintenance card: shows status badge, countdown, time range & compensation
    maint_html = build_maintenance_card_html(radar_data=data, game_id="zzz", theme="light", now=now)
    _assert_bunny(maint_html, "soon")
    assert 'class="sw-sub"' not in maint_html
    assert "北京时间" in maint_html
    assert '<html lang="zh-CN" class="theme-light">' in maint_html
    assert "即将维护" in maint_html
    assert "距开始 3小时" in maint_html
    assert "v3.5" in maint_html
    assert "补偿：菲林×300" in maint_html

    # 3. Games card & help card active code counts exclude '[往期]'
    games_html = build_games_card_html(
        adapters=[_DummyAdapterA, _DummyXSSAdapter],
        radar_data=data,
        subscriptions={"wuthering_waves": ["cn"]},
    )
    assert "支持游戏与区服清单" in games_html
    _assert_bunny(games_html, "play")
    assert "&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;" in games_html
    help_html = build_help_card_html(adapters=[_DummyAdapterA], radar_data=data)
    assert "游戏前瞻雷达" in help_html

    # 4. CLI export commands for codes / maint / games
    history = tmp_path / "sample.json"
    history.write_text(data.model_dump_json(), encoding="utf-8")
    monkeypatch.setattr("src.main.LATEST_PATH", history)
    codes_out = tmp_path / "codes.html"
    maint_out = tmp_path / "maint.html"
    games_out = tmp_path / "games.html"
    assert cli_main(["--export-codes-html", str(codes_out), "--card-theme", "dark"]) == 0
    assert cli_main(["--export-maint-html", str(maint_out), "--card-theme", "light"]) == 0
    assert cli_main(["--export-games-html", str(games_out)]) == 0
    assert codes_out.is_file() and maint_out.is_file() and games_out.is_file()
    assert "ZZZTOP" in codes_out.read_text(encoding="utf-8")
    assert "3.5版本停服维护" in maint_out.read_text(encoding="utf-8")
    _assert_bunny(maint_out.read_text(encoding="utf-8"), "soon")
    assert "绝区零" in games_out.read_text(encoding="utf-8")


def test_new_commands_are_discoverable_in_both_help_formats():
    from src.render_card import build_help_card_html, build_help_text

    for output in (build_help_card_html(), build_help_text()):
        for command in (
            "今日", "临期", "临期 7天 未领", "查码", "已领", "已领列表", "撤销", "未领",
            "维护历史", "推送设置", "doctor",
        ):
            assert "/radar " + command in output
        assert "日服" in output and "第2页" in output and "确认" in output


def test_cli_maintenance_card_keeps_a_window_for_each_region(tmp_path, monkeypatch):
    now = datetime(2026, 12, 22, 12, tzinfo=CN_TZ)
    records = []
    for days, (server, title) in enumerate([
        ("global", "国际服最近维护"), ("cn", "国服最近维护"), ("global", "国际服上次维护"),
        ("global", "国际服更早维护"), ("global", "[日服] 最近维护"),
    ], start=1):
        start = now - timedelta(days=days)
        records.append(MaintenanceInfo(
            game_id="blue_archive", server=server, title=title, start_time=start,
            end_time=start + timedelta(hours=2), status="completed", updated_at=now,
        ))
    data = RadarData(generated_at=now, games={
        "blue_archive": GameData(name="蔚蓝档案", maintenance=records),
    })
    full = tmp_path / "latest_v2.json"
    full.write_text(data.model_dump_json(), encoding="utf-8")
    monkeypatch.setattr("src.main.LATEST_PATH", tmp_path / "latest.json")
    target = tmp_path / "maint.html"
    args = ["--export-maint-html", str(target), "--game", "蔚蓝档案", "--card-time", "snapshot"]
    assert cli_main(args) == 0
    html = target.read_text(encoding="utf-8")
    assert "日服" in html and "国际服更早维护" not in html
    assert html.index("国服最近维护") < html.index("[日服]") < html.index("国际服上次维护")

    assert cli_main([*args, "--server", "国服"]) == 0
    html = target.read_text(encoding="utf-8")
    assert "国服最近维护" in html and "日服" not in html and "国际服最近维护" not in html


@pytest.mark.asyncio
async def test_card_renderer_adapter_backend_and_fallback(tmp_path: Path) -> None:
    class _FakeBackend:
        name = "fake_playwright"

        async def render(
            self,
            html: str,
            output_path: Path,
            *,
            viewport_width: int = 860,
            image_type: str = "jpeg",
            quality: int = 92,
        ) -> Path:
            output_path.write_bytes(b"FAKEJPEG")
            return output_path

    class _FailBackend:
        name = "broken"

        async def render(self, html: str, output_path: Path, **kwargs) -> Path:
            raise RuntimeError("browser crashed")

    # 1. Working backend exports image
    img_out = tmp_path / "card.jpg"
    res_img = await export_card_artifact(
        "<html><body>ok</body></html>",
        img_out,
        fallback_text="fallback",
        render_image=True,
        backend=_FakeBackend(),
    )
    assert res_img.mode == "image"
    assert res_img.image_path == img_out
    assert img_out.read_bytes() == b"FAKEJPEG"

    # 2. Failing backend degrades to .html
    fail_out = tmp_path / "degraded.jpg"
    res_html = await export_card_artifact(
        "<html><body>fallback_html</body></html>",
        fail_out,
        fallback_text="fallback",
        render_image=True,
        backend=_FailBackend(),
    )
    assert res_html.mode == "html"
    assert res_html.html_path == tmp_path / "degraded.html"
    assert res_html.html_path.is_file()

    # 3. No output_path degrades to text
    res_text = await export_card_artifact(
        "<html></html>",
        None,
        fallback_text="plain text output",
        render_image=False,
    )
    assert res_text.mode == "text"
    assert res_text.text == "plain text output"


@pytest.mark.parametrize(
    ("name", "expected", "image_type"),
    [
        ("preview.html", "preview.jpg", "jpeg"),
        ("preview.HTM", "preview.jpg", "jpeg"),
        ("preview.PNG", "preview.PNG", "png"),
        ("preview.jpeg", "preview.jpeg", "jpeg"),
    ],
)
def test_cli_image_export_uses_correct_extension_and_playwright_options(
    name: str, expected: str, image_type: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("src.main.LATEST_PATH", tmp_path / "missing.json")
    monkeypatch.setattr("src.card_renderer.detect_local_image_backend", lambda: "playwright")
    page = AsyncMock()
    browser = AsyncMock()
    browser.new_page.return_value = page
    driver = MagicMock()
    driver.__aenter__.return_value.chromium.launch = AsyncMock(return_value=browser)
    api = types.ModuleType("playwright.async_api")
    api.async_playwright = lambda: driver
    monkeypatch.setitem(sys.modules, "playwright.async_api", api)

    requested = tmp_path / name
    if name != expected:
        requested.write_text("existing HTML", encoding="utf-8")
    assert cli_main(["--export-help-html", str(requested), "--render-image"]) == 0
    if name != expected:
        assert requested.read_text(encoding="utf-8") == "existing HTML"
    browser.new_page.assert_awaited_once_with(
        viewport={"width": 860, "height": 1}, device_scale_factor=2
    )
    page.set_content.assert_awaited_once()
    assert "<!DOCTYPE html>" in page.set_content.await_args.args[0]
    page.screenshot.assert_awaited_once_with(
        path=str(tmp_path / expected),
        type=image_type,
        full_page=True,
        **({"quality": 92} if image_type == "jpeg" else {}),
    )
    browser.close.assert_awaited_once()


def test_cli_missing_renderer_exports_html(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("src.main.LATEST_PATH", tmp_path / "missing.json")
    monkeypatch.setattr("src.card_renderer.detect_local_image_backend", lambda: None)
    requested = tmp_path / "preview.html"
    assert cli_main(["--export-help-html", str(requested), "--render-image"]) == 0
    assert "<!DOCTYPE html>" in requested.read_text(encoding="utf-8")
    assert not requested.with_suffix(".jpg").exists()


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
    plugin = mod.GameRadarPlugin(star_mod.Context(), {"fetch_mode": "remote"})
    assert plugin.card_theme == "dark"

    now = now_cn()
    sample_radar = RadarData(
        generated_at=now,
        games={
            "wuthering_waves": GameData(
                name="鸣潮",
                codes=[
                    RedeemCode(
                        code="HELP999",
                        game_id="wuthering_waves",
                        server="cn",
                        rewards="星声×100",
                        status="active",
                        first_seen_at=now,
                        updated_at=now,
                    )
                ],
                maintenance=[],
            )
        },
    )

    async def fake_get_data(*, force_refresh: bool = False):
        return sample_radar, "cache"

    monkeypatch.setattr(plugin.service, "get_data", fake_get_data)
    plugin.subscriptions.subscribe_targets("qq:group:help_test", {"wuthering_waves": ["cn"]})

    # 1. html_render succeeds -> defaults to dark theme, embeds live status + sub highlights
    rendered_calls: list[tuple[str, dict | None]] = []

    async def fake_render(html_str: str, data: dict, options: dict | None = None) -> str:
        rendered_calls.append((html_str, options))
        return "https://example.invalid/help.png"

    plugin.html_render = fake_render
    res1 = await _collect_results(plugin.radar_help(EventCls("/radar help")))
    assert res1 == [("image", "https://example.invalid/help.png")]
    assert len(rendered_calls) == 1
    assert 'class="theme-dark"' in rendered_calls[0][0]
    assert "已订阅 1 款" in rendered_calls[0][0]
    assert "1 码" in rendered_calls[0][0]
    assert "游戏前瞻雷达 · Game Pulse Radar" in rendered_calls[0][0]
    assert rendered_calls[0][1] == {
        "type": "jpeg",
        "quality": 92,
        "full_page": True,
        "viewport_width": 860,
        "device_scale_factor_level": "ultra",
    }

    # 1b. /radar help light -> overrides theme to light
    res_light = await _collect_results(plugin.radar_help(EventCls("/radar help light")))
    assert res_light == [("image", "https://example.invalid/help.png")]
    assert 'class="theme-light"' in rendered_calls[-1][0]

    # 1c. /radar subs -> renders dedicated subscription card; /radar subs light -> light theme
    res_subs = await _collect_results(plugin.radar_subs(EventCls("/radar subs")))
    assert res_subs == [("image", "https://example.invalid/help.png")]
    assert "当前会话订阅看板 · Radar Subscriptions" in rendered_calls[-1][0]
    assert 'class="theme-dark"' in rendered_calls[-1][0]
    assert "1 个有效码" in rendered_calls[-1][0]

    res_subs_light = await _collect_results(plugin.radar_subs(EventCls("/radar subs light")))
    assert res_subs_light == [("image", "https://example.invalid/help.png")]
    assert 'class="theme-light"' in rendered_calls[-1][0]

    # 2. /radar help text & /radar subs text -> skip html_render, yield plain text
    calls_before_text = len(rendered_calls)
    res2 = await _collect_results(plugin.radar_help(EventCls("/radar help text")))
    assert len(res2) == 1
    assert res2[0][0] == "plain"
    assert "/radar help [dark|light|text]" in res2[0][1]

    res2_subs = await _collect_results(plugin.radar_subs(EventCls("/radar subs text")))
    assert len(res2_subs) == 1
    assert res2_subs[0][0] == "plain"
    assert "wuthering_waves" in res2_subs[0][1]
    assert len(rendered_calls) == calls_before_text

    # 2b. get_data failure degrades gracefully to 未知 while still rendering card image
    async def broken_get_data(*, force_refresh: bool = False):
        raise RuntimeError("network unreachable")

    monkeypatch.setattr(plugin.service, "get_data", broken_get_data)
    res_degraded = await _collect_results(plugin.radar_help(EventCls("/radar help")))
    assert res_degraded == [("image", "https://example.invalid/help.png")]
    assert "实时状态暂未同步（拉取失败），游戏状态标记为未知" in rendered_calls[-1][0]
    assert any("network unreachable" in w for w in warnings)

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

    res3_subs = await _collect_results(plugin.radar_subs(EventCls("/radar subs")))
    assert len(res3_subs) == 1
    assert res3_subs[0][0] == "plain"
    assert "鸣潮 (`wuthering_waves`)" in res3_subs[0][1]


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
