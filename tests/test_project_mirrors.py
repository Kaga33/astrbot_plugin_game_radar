"""Public repositories have interchangeable snapshot clocks, not interchangeable data."""

import asyncio
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest
import respx

from src.briefing import code_list
from src.config import CN_TZ
from src.models import GameData, RadarData, RedeemCode, filter_legacy_compatible_data
from src.service import (
    DEFAULT_DATA_URL,
    DEFAULT_FALLBACK_DATA_URL,
    RadarService,
    derive_v2_data_url,
)
from src.upstream import RUNS_URL

NOW = datetime(2026, 12, 31, 13, tzinfo=CN_TZ)
MIN = timedelta(minutes=1)
API = "https://api.github.com/repos/Kaga33/astrbot_plugin_game_radar"
FULL = API + "/contents/latest_v2.json?ref=data"
LEGACY = API + "/contents/latest.json?ref=data"
REF = API + "/git/ref/heads/data"
SHA = "abcd1234" * 5
COMMIT = {"ref": "refs/heads/data", "object": {"type": "commit", "sha": SHA}}
PIN = DEFAULT_FALLBACK_DATA_URL.replace("@data/", f"@{SHA}/")
RAW = derive_v2_data_url(DEFAULT_DATA_URL)


@pytest.fixture(autouse=True)
def clock(tmp_path, monkeypatch):
    monkeypatch.setattr("src.service.now_cn", lambda: NOW)
    monkeypatch.setattr("src.service.MANUAL_PATH", tmp_path / "absent.json")


def sample(age=5, *, legacy=False, code="NEWITEM1"):
    at = NOW - age * MIN
    rows = [
        RedeemCode(code=name, game_id="zzz", first_seen_at=at, updated_at=at,
                   expire_at=NOW + 180 * MIN)
        for name in (code, "本期兑换码")
    ]
    data = RadarData(generated_at=at, games={
        "zzz": GameData(name="绝区零", codes=rows), "hsr": GameData(name="星铁"),
    })
    if legacy:
        data = filter_legacy_compatible_data(data)
    return data.model_dump(mode="json")


def branch(mock, status=404):
    for url in (DEFAULT_DATA_URL, DEFAULT_FALLBACK_DATA_URL):
        mock.get(derive_v2_data_url(url)).respond(status)
        mock.get(url).respond(status)


@pytest.mark.parametrize("pinned", [False, True])
@pytest.mark.parametrize("legacy", [False, True])
async def test_all_four_read_paths_validate_and_survive_restart(tmp_path, pinned, legacy):
    with respx.mock(assert_all_called=False) as mock:
        branch(mock)
        mock.get(REF).respond(json=COMMIT)
        mock.get(FULL).respond(404)
        mock.get(LEGACY).respond(404)
        mock.get(derive_v2_data_url(PIN)).respond(404)
        path = LEGACY if legacy else FULL
        if pinned:
            path = PIN if legacy else derive_v2_data_url(PIN)
        mock.get(path).respond(json=sample(legacy=legacy))
        svc = RadarService(tmp_path, fetch_mode="remote")
        result, mode = await svc.get_data()
        assert mode == "remote" and result.content_time == NOW - 5 * MIN
        assert svc.snapshot.project and svc.snapshot.has_legacy_gap == legacy
        assert len(code_list(result, NOW)) == (1 if legacy else 2)
        assert svc.full_path.exists() != legacy
        for call in mock.calls:
            request = call.request
            assert "authorization" not in request.headers
            if "/contents/" in request.url.path:
                assert request.headers["Accept"] == "application/vnd.github.raw+json"
        if not legacy and not pinned:
            assert not any(str(call.request.url) == REF for call in mock.calls)
        restored = RadarService(tmp_path, fetch_mode="remote")
        assert (await restored.get_data())[1] == "cache"
        label = "jsDelivr 指定提交" if pinned else "GitHub API"
        assert label in restored.source_report()
        assert label in "".join(restored.diagnostics())
        stored = svc.health_path.read_text(encoding="utf-8")
        assert all(s not in stored for s in (SHA, "NEWITEM1", "https://"))


async def test_unchanged_legacy_cannot_displace_backup_during_cooldown(tmp_path, monkeypatch):
    with respx.mock(assert_all_called=False) as mock:
        branch(mock)
        fallback = mock.get(DEFAULT_DATA_URL).respond(json=sample(legacy=True))
        api = mock.get(FULL).respond(json=sample())
        svc = RadarService(tmp_path, fetch_mode="remote")
        assert (await svc.get_data())[1] == "remote" and svc.snapshot.kind == "full"
        contents = svc.cache_path.read_bytes(), svc.meta_path.read_bytes()
        monkeypatch.setattr("src.service.now_cn", lambda: NOW + MIN)
        svc = RadarService(tmp_path, fetch_mode="remote")
        data, mode = await svc.get_data(force_refresh=True)
        assert mode == "stale" and len(code_list(data, NOW)) == 2
        assert (svc.cache_path.read_bytes(), svc.meta_path.read_bytes()) == contents
        fallback.respond(json=sample(1, code="UPDATE02", legacy=True))
        data, mode = await svc.get_data(force_refresh=True)
        assert mode == "remote" and svc.snapshot.has_legacy_gap
        assert [c.code for c in code_list(data, NOW)] == ["UPDATE02"]
        assert api.call_count == 1


async def test_stale_branch_newer_api_partial_and_pinned_success(tmp_path):
    with respx.mock(assert_all_called=False) as mock:
        branch(mock)
        mock.get(RAW).respond(json=sample(130, code="STALE001"))
        partial = sample(3)
        del partial["games"]["hsr"]
        mock.get(FULL).respond(json=partial)
        mock.get(REF).respond(json=COMMIT)
        mock.get(derive_v2_data_url(PIN)).respond(json=sample())
        svc = RadarService(tmp_path)
        data, mode = await svc.get_data()
        assert mode == "remote" and data.content_time == NOW - 5 * MIN
        assert "缺少已收录游戏" in "".join(svc.snapshot.issues)
        assert b"STALE001" not in svc.cache_path.read_bytes()
        assert len(svc.snapshot.versions) == 1


@pytest.mark.parametrize("ref", [
    {}, {**COMMIT, "ref": "refs/heads/main"},
    {**COMMIT, "object": {"type": "blob", "sha": SHA}},
    {**COMMIT, "object": {"type": "commit", "sha": "https://private.invalid/token"}},
    {**COMMIT, "object": {"type": "commit", "sha": SHA[:7]}},
])
async def test_invalid_ref_and_bad_legacy_leave_original_intact(tmp_path, ref):
    with respx.mock() as mock:
        branch(mock)
        mock.get(RAW).respond(json=sample(150))
        mock.get(FULL).respond(json=sample(-10))
        mock.get(REF).respond(json=ref)
        mock.get(LEGACY).respond(json=sample())  # Chinese code in legacy payload.
        svc = RadarService(tmp_path, fetch_mode="remote")
        result, _ = await svc.get_data()
        assert result.content_time == NOW - 150 * MIN
        assert len(mock.calls) == 7
        assert "private" not in "".join(svc.diagnostics())


@pytest.mark.parametrize("url,age", [
    (DEFAULT_DATA_URL, 5), (RAW + "#fragment", 180),
    (RAW + "?token=private", 180), (RAW.replace("Kaga33", "fork"), 180),
    (DEFAULT_DATA_URL + ",https://private.invalid/feed", 180),
])
async def test_no_new_host_for_other_feeds_or_fresh_full(tmp_path, monkeypatch, url, age):
    request = AsyncMock(return_value=sample(age))
    extra = AsyncMock()
    monkeypatch.setattr("src.service.request_json", request)
    monkeypatch.setattr("src.project_mirrors.fetch", extra)
    await RadarService(tmp_path, data_url=url, fetch_mode="remote").get_data()
    extra.assert_not_awaited()
    request.assert_awaited_once()


@pytest.mark.parametrize("cloud_first", [False, True])
@pytest.mark.parametrize("status", [403, 429])
async def test_api_limit_shared_with_workflow_and_restart(
    tmp_path, monkeypatch, cloud_first, status,
):
    with respx.mock(assert_all_called=False) as mock:
        branch(mock)
        mock.get(RAW).respond(json=sample(130))
        api = mock.get(FULL).respond(status)
        cloud = mock.get(RUNS_URL, params={"branch": "main", "per_page": 8}).respond(status)
        svc = RadarService(tmp_path, enable_delay_fallback=True)
        if cloud_first:
            assert str(status) in await svc.upstream_report()
        assert (await svc.get_data())[1] == "remote"
        monkeypatch.setattr("src.service.now_cn", lambda: NOW + 59 * MIN)
        svc = RadarService(tmp_path, enable_delay_fallback=True)
        assert "暂缓" in await svc.upstream_report()
        assert (await svc.get_data(force_refresh=True))[1] == "remote"
        assert (cloud.call_count, api.call_count) == (int(cloud_first), int(not cloud_first))
        assert sum(c.request.url.host == "api.github.com" for c in mock.calls) == 1
        monkeypatch.setattr("src.service.now_cn", lambda: NOW + 60 * MIN)
        api.respond(json=sample(-59))
        result, _ = await svc.get_data(force_refresh=True)
        assert result.content_time == NOW + 59 * MIN


async def test_backup_budget_keeps_valid_result_and_counts_only_actual_requests(
    tmp_path, monkeypatch,
):
    stopped = asyncio.Event()

    async def slow(client, url):
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monkeypatch.setattr("src.service.request_json", AsyncMock(return_value=sample(120)))
    monkeypatch.setattr("src.project_mirrors.fetch", slow)
    monkeypatch.setattr("src.service.BACKUP_BUDGET", 0.02)
    svc = RadarService(tmp_path)
    async with asyncio.timeout(3):
        result, mode = await svc.get_data()
    assert stopped.is_set() and mode == "remote" and result.content_time == NOW - 120 * MIN
    assert "GitHub API 完整快照 · 失败" in svc.source_report()
    assert "指定提交" not in svc.source_report()


async def test_no_redirect_or_legacy_for_explicit_full(tmp_path):
    with respx.mock() as mock:
        mock.get(RAW).respond(404)
        mock.get(derive_v2_data_url(DEFAULT_FALLBACK_DATA_URL)).respond(404)
        mock.get(FULL).respond(302, headers={"Location": "https://private.invalid/"})
        mock.get(REF).respond(503)
        svc = RadarService(tmp_path, data_url=RAW, fetch_mode="remote")
        with pytest.raises(RuntimeError, match="HTTP 302"):
            await svc.get_data()
        assert len(mock.calls) == 4
        assert not svc.cache_path.exists()
