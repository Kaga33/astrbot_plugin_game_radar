import asyncio
from datetime import datetime, timedelta

import httpx
import pytest
import respx
from test_astrbot_plugin import _collect, _install_astrbot_stubs, _load_plugin_as_package

from src.config import CN_TZ
from src.main import main
from src.service import RadarService
from src.upstream import RUNS_URL, UpstreamProbe

NOW = datetime(2026, 12, 28, 6, 40, tzinfo=CN_TZ)
MIN = timedelta(minutes=1)
SUCCESS = {
    "head_branch": "main", "path": ".github/workflows/update.yml",
    "event": "schedule", "status": "completed", "conclusion": "success",
    "run_started_at": "2026-12-27T20:01:32Z", "updated_at": "2026-12-27T20:03:05Z",
    "display_title": "private body", "html_url": "https://example.invalid/?token=private",
}


def endpoint(mock):
    return mock.get(RUNS_URL, params={"per_page": 8, "branch": "main"})


@pytest.mark.parametrize("status,conclusion,expected", [
    ("completed", "failure", "失败"), ("completed", "cancelled", "已取消"),
    ("in_progress", None, "运行中"), ("queued", None, "排队中"),
])
async def test_one_request_and_separate_recent_and_last_success(
    status, conclusion, expected, monkeypatch,
):
    monkeypatch.setenv("GH_TOKEN", "private")
    latest = {
        **SUCCESS, "event": "workflow_dispatch", "status": status, "conclusion": conclusion,
        "created_at": "2026-12-27T22:22:00Z", "run_started_at": None,
        "updated_at": "2026-12-27T22:26:00Z",
    }
    with respx.mock() as mock:
        route = endpoint(mock).respond(json={"workflow_runs": [SUCCESS, latest]})
        probe = UpstreamProbe()
        results = await asyncio.gather(*(probe.check(NOW) for _ in range(5)))
        assert route.call_count == 1 and all(x.available for x in results)
        assert "authorization" not in route.calls[0].request.headers
        text = results[0].report()
        assert f"12-28 06:22 · 手动 · {expected}" in text
        assert "最近成功结束 12-28 04:03" in text
        assert "private" not in text and "example.invalid" not in text
        assert (await probe.check(NOW + 9 * MIN)) == results[0]
        route.respond(json={"workflow_runs": [latest]})
        assert "没有成功记录" in (await probe.check(NOW + 10 * MIN)).report()
        assert route.call_count == 2
        await probe.check(NOW)
        assert route.call_count == 3


@pytest.mark.parametrize("change", [
    {"head_branch": "data"}, {"path": ".github/workflows/ci.yml"},
    {"event": "pull_request"}, {"updated_at": "2026-12-27T20:03:05"},
    {"updated_at": "2026-12-27T19:01:00Z"}, {"updated_at": "2026-12-29T01:00:00Z"},
    {"status": "private body"}, {"conclusion": "private body"},
])
async def test_wrong_workflow_or_untrusted_response_does_not_report_success(change):
    with respx.mock() as mock:
        endpoint(mock).respond(json={"workflow_runs": [{**SUCCESS, **change}]})
        result = await UpstreamProbe().check(NOW)
    assert not result.available
    assert "无法核实" in result.report() and "private" not in result.report()


@pytest.mark.parametrize("status", [403, 429])
async def test_rate_limit_cooldown_and_recovery(status):
    with respx.mock() as mock:
        route = endpoint(mock).respond(status, text="private response")
        probe = UpstreamProbe()
        result = await probe.check(NOW)
        assert not result.available and str(status) in result.report()
        assert "private" not in result.report() and "07:40" in result.report()
        route.respond(json={"workflow_runs": [SUCCESS]})
        assert not (await probe.check(NOW + 59 * MIN)).available and route.call_count == 1
        assert (await probe.check(NOW + 60 * MIN)).available and route.call_count == 2


def run_ago(minutes, *, event="schedule", state="success"):
    stamp = (NOW - minutes * MIN).isoformat()
    busy = state in ("in_progress", "queued")
    return {
        **SUCCESS, "created_at": stamp, "run_started_at": stamp, "updated_at": stamp,
        "event": event, "status": state if busy else "completed",
        "conclusion": None if busy else state,
    }


@pytest.mark.parametrize("runs,late", [
    ([run_ago(91)], True),
    ([run_ago(89)], False),
    ([run_ago(100, state="failure"), run_ago(10, state="failure")], True),
    ([run_ago(20, state="failure")], False),
    ([run_ago(240), run_ago(5, state="in_progress")], False),
    ([run_ago(240), run_ago(60, state="queued")], True),
    ([run_ago(240), run_ago(2, event="workflow_dispatch")], False),
    ([run_ago(240), run_ago(2, state="failure")], True),
])
async def test_only_confirmed_delays_allow_supplementary_collection(runs, late):
    with respx.mock() as mock:
        endpoint(mock).respond(json={"workflow_runs": runs})
        check = await UpstreamProbe().check(NOW)
        assert check.available and check.delayed == late
        assert ("长时间未成功" in check.report()) == late


async def test_intervals_exclude_manual_runs_and_use_their_actual_trigger_times():
    rows = [
        run_ago(381), run_ago(3, event="workflow_dispatch"), run_ago(644),
        run_ago(9, state="failure"),
    ]
    with respx.mock() as mock:
        endpoint(mock).respond(json={"workflow_runs": rows})
        result = await UpstreamProbe().check(NOW)
        assert "定时触发间隔 263～372 分钟" in result.report()
        assert "定时" in result.report() and "手动" in result.report()
        assert not result.delayed


async def test_custom_and_direct_modes_send_no_cloud_requests(tmp_path):
    with respx.mock() as mock:
        for svc in (
            RadarService(tmp_path, fetch_mode="direct"),
            RadarService(tmp_path, data_url="https://example.invalid/secret/latest.json"),
        ):
            text = await svc.upstream_report()
            assert "未查询" in text and "secret" not in text
        assert not mock.calls


async def test_explicit_admin_command_only_and_failure_keeps_local_status(tmp_path, monkeypatch):
    _install_astrbot_stubs(monkeypatch, tmp_path)
    mod = _load_plugin_as_package(monkeypatch)
    plugin = mod.GameRadarPlugin(mod.Context())

    async def query(command, admin=True):
        event = mod.AstrMessageEvent(message_str=f"[主人(uid)] /radar {command}", is_admin=admin)
        (reply,) = await _collect(plugin.cmd_radar(event))
        return reply

    with respx.mock() as mock:
        route = endpoint(mock).mock(side_effect=httpx.ReadTimeout("private timeout"))
        assert "权限不足" in await query("doctor 云端", admin=False)
        assert "用法" in await query("诊断 参数错误")
        assert "上游最近检查时间未知" in await query("doctor")
        assert not route.called
        text = await query("诊断 云端")
        assert "无法核实" in text and "最近成功同步" in text and "private" not in text
        assert "无法核实" in await query("doctor upstream")
        assert route.call_count == 1
    assert not plugin.service.cache_path.exists() and not plugin.service.last_attempt


def test_cli_is_read_only_and_does_not_mix_modes(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("src.main.now_cn", lambda: NOW)
    monkeypatch.chdir(tmp_path)
    args = ["--audit-upstream"]
    with respx.mock() as mock:
        route = endpoint(mock).respond(json={"workflow_runs": [SUCCESS]})
        for extra in (["--snapshot", "secret"], ["--audit-genshin"], ["--out", "foo"]):
            assert main([*args, *extra]) == 2
        assert not route.called and main(args) == 0
        result = capsys.readouterr().out
        assert "定时 · 成功" in result and "北京时间" in result
        route.respond(json={"workflow_runs": []})
        assert main(args) == 1 and route.call_count == 2
    assert not list(tmp_path.iterdir())
