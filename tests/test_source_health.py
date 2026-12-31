from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import respx
from test_astrbot_plugin import _collect, _install_astrbot_stubs, _load_plugin_as_package

from src.config import CN_TZ
from src.merger import ScrapeResult
from src.models import GameData, RadarData
from src.service import RadarService
from src.source_health import SourceHealth

NOW = datetime(2026, 12, 31, 14, 10, tzinfo=CN_TZ)
MIN = timedelta(minutes=1)
DATA = RadarData(
    generated_at=NOW - 5 * MIN, games={"zzz": GameData(name="绝区零")},
).model_dump(mode="json")


def test_recent_window_and_failure_streak_survive_restart(tmp_path):
    path = tmp_path / "source_health.json"
    log = SourceHealth.load(path, "local")
    log.record("r", NOW, success=True)
    for i in range(1, 24):
        log.record("r", NOW + i * MIN, success=False)
    log.save(path)
    log = SourceHealth.load(path, "local")
    status = log.report({"r": "Raw"})
    assert "0/20 (0%)" in status and "连续失败 23" in status
    assert "上次正常 12-31 14:10" in status and "失败 12-31 14:33" in status
    log.record("r", NOW + 24 * MIN, success=True, partial=True)
    log.record("r", NOW + 25 * MIN, success=True)
    status = log.report({"r": "Raw"})
    assert "1/20 (5%)" in status and "部分 1" in status and "连续失败" not in status
    assert not SourceHealth.load(path, "another").stats
    path.write_text("{invalid", encoding="utf-8")
    assert not SourceHealth.load(path, "local").stats


async def test_history_is_private_scoped_and_independent_of_cache(tmp_path, monkeypatch):
    url = "https://user:private@example.invalid/secret/latest.json?token=testkey"
    now = NOW
    monkeypatch.setattr("src.service.now_cn", lambda: now)
    req = AsyncMock(return_value=DATA)
    monkeypatch.setattr("src.service.request_json", req)
    svc = RadarService(tmp_path, data_url=url, fetch_mode="remote")
    assert not svc.health_path.exists()
    await svc.get_data()
    verified = svc.cache_path.read_bytes(), svc.meta_path.read_bytes()
    now += MIN
    req.side_effect = RuntimeError("private failure")
    assert (await svc.get_data(force_refresh=True))[1] == "stale"
    assert verified == (svc.cache_path.read_bytes(), svc.meta_path.read_bytes())
    raw = svc.health_path.read_bytes()
    restarted = RadarService(tmp_path, data_url=url, fetch_mode="remote")
    assert (await restarted.get_data())[1] == "cache"
    assert restarted.health_path.read_bytes() == raw
    text = restarted.source_report()
    assert "候选 1 完整快照" in text and "成功 1/2 (50%)" in text
    assert "连续失败 1" in text and "内容 12-31 14:05" in text
    for word in ["private", "example.", "secret", "testkey", "user:", "RuntimeError"]:
        assert word not in raw.decode() + text + str(restarted.diagnostics())
    assert "暂无" in RadarService(tmp_path, data_url="https://[bad").source_report()


async def test_direct_breakdown_does_not_confuse_partial_with_failure(tmp_path, monkeypatch):
    monkeypatch.setattr("src.service.MANUAL_PATH", tmp_path / "not-here")
    monkeypatch.setattr("src.service.now_cn", lambda: NOW)
    unavailable = False

    async def fake(adapter):
        result = ScrapeResult()
        if not unavailable:
            result = ScrapeResult(codes=[], maintenance=[])
            if adapter.game_id == "zzz":
                result.code_issues = ("cn/Gachage",)
                result.maintenance = None
                result.authoritative_code_scopes = frozenset({
                    ("https://www.prydwen.gg/zenless/codes", "global"),
                })
        return adapter.game_id, result

    monkeypatch.setattr("src.service.run_adapter", fake)
    svc = RadarService(tmp_path, fetch_mode="direct")
    await svc.get_data()
    text = svc.source_report()
    assert "绝区零 兑换码 · 部分" in text and "绝区零 维护 · 失败" in text
    assert "原神 维护 · 正常" in text and "部分 1" in text
    detail = svc.source_report("绝区零")
    assert "Gachage 国服 · 失败" in detail and "Prydwen 国际服 · 正常" in detail
    assert "原神" not in detail and "Pocket Tactics" not in detail
    unavailable = True
    assert (await svc.get_data(force_refresh=True))[1] == "stale"
    assert "连续失败 2" in RadarService(tmp_path, fetch_mode="direct").source_report()
    assert "连续失败 2" not in svc.source_report("zzz").split("Gachage 国服")[1]


def test_inventory_evidence_is_scoped_and_deduplicated():
    log = SourceHealth(feed="local")
    log.direct("nikke", ScrapeResult(
        codes=[], maintenance=[], code_issues=("global/Nikke.gg-news", "global/Gachage"),
        authoritative_code_scopes=frozenset({
            ("https://nikke.hayasa.link/#/announcement", "global"),
            ("https://nikke.hayasa.link/cdk-list.json", "cn"),
            ("https://www.prydwen.gg/example", "cn"),
            ("https://untrusted.invalid/private?key=secret", "global"),
        }),
    ), NOW)
    report = log.report({}, game="nikke")
    assert "Hayasa · 正常" in report and "1/1" in report
    for name in ["secret", "private", "Nikke.gg", "Gachage", "Prydwen"]:
        assert name not in report + log.model_dump_json()


async def test_statistics_write_problem_cannot_block_an_update(tmp_path, monkeypatch):
    monkeypatch.setattr("src.service.now_cn", lambda: NOW)
    monkeypatch.setattr("src.service.request_json", AsyncMock(return_value=DATA))
    svc = RadarService(tmp_path)
    svc.health_path.mkdir()
    assert (await svc.get_data())[1] == "remote"
    assert "Raw 完整快照" in svc.source_report()
    assert "上次采用的远程来源 Raw 完整快照" in svc.diagnostics()
    assert svc.health_path.is_dir() and svc.cache_path.is_file()


async def test_administrator_only_source_report_is_offline(tmp_path, monkeypatch):
    _install_astrbot_stubs(monkeypatch, tmp_path)
    mod = _load_plugin_as_package(monkeypatch)
    plugin = mod.GameRadarPlugin(mod.Context())

    async def query(command, admin=True):
        event = mod.AstrMessageEvent(message_str=f"/radar {command}", is_admin=admin)
        reply, = await _collect(plugin.cmd_radar(event))
        return reply

    with respx.mock() as router:
        assert "权限不足" in await query("doctor 来源", False)
        assert "暂无检查记录" in await query("doctor 来源")
        assert "来源健康" in await query("诊断 sources")
        assert "暂无该游戏的直采记录" in await query("doctor 来源 星铁")
        assert "权限不足" in await query("诊断 来源 zzz", False)
        assert "用法" in await query("doctor 来源 测试不存在")
        assert not router.calls and not plugin.service.health_path.exists()
