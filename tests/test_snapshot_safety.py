"""Remote publication and plugin cache clocks must be independent."""

from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from src.adapters import discover_adapters
from src.briefing import lookup, scoped_data
from src.config import CN_TZ
from src.merger import ScrapeResult
from src.models import GameData, RadarData, RedeemCode
from src.render_card import _derive_game_status, build_codes_card_html, build_subs_card_html
from src.service import (
    DEFAULT_DATA_URL,
    RadarService,
    format_codes_message,
    format_llm_radar_result,
    format_overview_message,
)

NOW = datetime(2026, 12, 27, 12, tzinfo=CN_TZ)


@pytest.fixture(autouse=True)
def clock(monkeypatch, tmp_path):
    monkeypatch.setattr("src.service.MANUAL_PATH", tmp_path / "no_shipped.json")
    monkeypatch.setattr("src.service.now_cn", lambda: NOW)


def snapshot(code="新的中文码", *, minutes=30, second_game=False):
    posted = NOW - timedelta(minutes=minutes)
    rows = [RedeemCode(
        code=code, game_id="nikke", first_seen_at=posted, updated_at=posted,
        expire_at=NOW + timedelta(minutes=10),
    )] if code else []
    games = {"nikke": GameData(name="妮姬", codes=rows)}
    if second_game:
        games["hsr"] = GameData(name="星铁")
    return RadarData(generated_at=posted, games=games).model_dump(mode="json")


def service(path, url=DEFAULT_DATA_URL):
    return RadarService(path, fetch_mode="remote", data_url=url)


@pytest.mark.parametrize("damage", [
    "empty", "only_placeholders", "wrong_game", "future", "partial", "old", "schema",
])
async def test_bad_200_does_not_replace_good_cache(tmp_path, monkeypatch, damage):
    good = snapshot(second_game=True)
    bad = snapshot("NOPE", minutes=10, second_game=True)
    match damage:
        case "empty":
            bad["games"] = {}
        case "only_placeholders":
            bad = snapshot("", minutes=10, second_game=True)
            bad["games"] = {
                cls.game_id: GameData(name=cls.game_id).model_dump(mode="json")
                for cls in discover_adapters()
            }
        case "wrong_game":
            bad["games"]["nikke"]["codes"][0]["game_id"] = "zzz"
        case "future":
            bad["generated_at"] = (NOW + timedelta(days=1)).isoformat()
        case "partial":
            del bad["games"]["hsr"]
        case "old":
            bad = snapshot("NOPE", minutes=31, second_game=True)
        case "schema":
            bad["schema_version"] = 2
    request = AsyncMock(side_effect=[good, TimeoutError(), bad, TimeoutError(), TimeoutError()])
    monkeypatch.setattr("src.service.request_json", request)
    first = service(tmp_path)
    assert (await first.get_data())[1] == "remote"
    saved = first.cache_path.read_bytes()
    restarted = service(tmp_path)
    data, source = await restarted.get_data(force_refresh=True)
    assert request.await_count == 5 and source == "stale"
    assert first.cache_path.read_bytes() == saved
    assert "新的中文码" in format_codes_message(data, "nikke")
    assert restarted.get_last_checked_at() == NOW
    assert restarted.sync_errors
    monkeypatch.setattr("src.service.now_cn", lambda: NOW + timedelta(minutes=10))
    data, _ = await restarted.get_data()
    assert "新的中文码" not in format_codes_message(data, "nikke")


async def test_legacy_warning_survives_reload_without_reinserting_codes(tmp_path, monkeypatch):
    legacy = snapshot("", minutes=120)
    request = AsyncMock(side_effect=[snapshot(), TimeoutError(), TimeoutError(), legacy])
    monkeypatch.setattr("src.service.request_json", request)
    svc = service(tmp_path)
    first, _ = await svc.get_data()
    assert first.content_time == NOW - timedelta(minutes=30)
    assert first.generated_at == NOW  # local merge adds game placeholders
    full = svc.full_path.read_bytes()
    fallback, source = await svc.get_data(force_refresh=True)
    assert source == "remote" and svc.snapshot.kind == "legacy"
    restored, source = await service(tmp_path).get_data()
    assert source == "cache" and request.await_count == 4
    for data in (fallback, restored):
        assert not data.games["nikke"].codes
        assert data.content_time == NOW - timedelta(minutes=120)
        assert set(data.model_dump()) == {"games", "schema_version", "generated_at"}
        for output in (
            format_codes_message(data, "nikke"), format_overview_message(data, "nikke"),
            format_llm_radar_result(data, "nikke"), build_codes_card_html(radar_data=data),
        ):
            assert "中文码暂无法确认" in output and "11:30" in output
            assert "新的中文码" not in output
    assert svc.full_path.read_bytes() == full
    earlier = service(tmp_path).previous_full()
    assert earlier
    result = lookup(restored, "新的中文码", NOW, previous=earlier)
    assert "仅作历史核对" in result and "妮姬 · 国服" in result and "无法确认" in result
    assert "妮姬" not in lookup(
        restored, "新的中文码", NOW, previous=scoped_data(earlier, region="global"),
    )
    svc.full_path.write_bytes(b"{}")
    assert svc.previous_full() is None
    assert "暂无有效码" not in build_subs_card_html({"nikke": ["cn"]}, radar_data=restored)
    assert "当前暂无有效兑换码" not in build_codes_card_html(radar_data=restored)


async def test_try_next_mirror_and_allow_empty_per_game(tmp_path, monkeypatch):
    malformed = {**snapshot(), "games": {}}
    request = AsyncMock(side_effect=[snapshot(), malformed, snapshot("", minutes=20)])
    monkeypatch.setattr("src.service.request_json", request)
    svc = service(tmp_path)
    await svc.get_data()
    data, source = await svc.get_data(force_refresh=True)
    assert source == "remote" and not data.games["nikke"].codes
    assert svc.snapshot.issues and not data._snapshot_notice
    assert _derive_game_status("nikke", ["cn", "global"], data).overall == "unknown"
    assert _derive_game_status("hsr", ["cn"], data).overall == "unknown"


async def test_source_isolation_and_unchanged_content_sync_time(tmp_path, monkeypatch):
    request = AsyncMock(side_effect=[snapshot(), snapshot("FORK", minutes=120),
                                     snapshot("FORK", minutes=120)])
    monkeypatch.setattr("src.service.request_json", request)
    await service(tmp_path).get_data()
    fork_url = "https://example.invalid/x/latest.json?key=private-value"
    fork = service(tmp_path, fork_url)
    assert await fork.local_data() is None
    assert fork.get_last_checked_at() is None
    data, kind = await fork.get_data()
    assert kind == "remote"
    assert set(data.games) == {"nikke"}
    assert "FORK" in format_codes_message(data)
    monkeypatch.setattr("src.service.now_cn", lambda: NOW + timedelta(minutes=2))
    await fork.get_data(force_refresh=True)
    assert "private-value" not in fork.meta_path.read_text(encoding="utf-8")
    restarted = service(tmp_path, fork_url)
    assert not restarted._use_shipped_rules
    assert restarted.get_last_checked_at() == NOW + timedelta(minutes=2)
    assert restarted.snapshot.published_at == NOW - timedelta(minutes=120)


async def test_partial_custom_feed_can_clear_all_its_own_games(tmp_path, monkeypatch):
    url = "https://example.invalid/latest.json"
    request = AsyncMock(side_effect=[
        snapshot(second_game=True), snapshot("", minutes=10, second_game=True),
    ])
    monkeypatch.setattr("src.service.request_json", request)
    svc = service(tmp_path, url)
    await svc.get_data()
    result, source = await svc.get_data(force_refresh=True)
    assert source == "remote" and set(result.games) == {"nikke", "hsr"}
    assert all(not game.codes and not game.maintenance for game in result.games.values())


async def test_direct_fallback_cannot_follow_a_custom_feed_change(tmp_path, monkeypatch):
    url = "https://example.invalid/private/latest.json?key=private-value"
    monkeypatch.setattr("src.service.request_json", AsyncMock(return_value=snapshot("FORK")))
    svc = RadarService(tmp_path, data_url=url)
    assert (await svc.get_data())[1] == "remote"

    async def partial(adapter):
        # A successful unrelated source leaves the old publisher's codes in history.
        result = ScrapeResult(maintenance=[] if adapter.game_id == "zzz" else None)
        return adapter.game_id, result

    monkeypatch.setattr("src.service.request_json", AsyncMock(side_effect=TimeoutError()))
    monkeypatch.setattr("src.service.run_adapter", partial)
    data, source = await svc.get_data(force_refresh=True)
    assert source == "direct" and "FORK" in format_codes_message(data)
    assert "private-value" not in svc.meta_path.read_text(encoding="utf-8")
    same = RadarService(tmp_path, data_url=url)
    assert "FORK" in format_codes_message((await same.local_data())[0])
    assert await RadarService(tmp_path).local_data() is None
    assert await RadarService(tmp_path, data_url=url, fetch_mode="remote").local_data() is None


async def to_direct(tmp_path, monkeypatch, *, extra=True, url=DEFAULT_DATA_URL):
    request = AsyncMock(return_value=snapshot("OLD1"))
    monkeypatch.setattr("src.service.request_json", request)
    svc = RadarService(tmp_path, data_url=url)
    assert (await svc.get_data())[1] == "remote"

    async def partial(adapter):
        result = ScrapeResult()
        if adapter.game_id == "nikke":
            fresh = RadarData.model_validate(snapshot("NEW2", minutes=0))
            result.codes = fresh.games["nikke"].codes if extra else []
        return adapter.game_id, result

    scrape = AsyncMock(side_effect=partial)
    monkeypatch.setattr("src.service.run_adapter", scrape)
    request.side_effect = TimeoutError()
    data, source = await svc.get_data(force_refresh=True)
    assert source == "direct" and ("NEW2" in format_codes_message(data)) == extra
    request.reset_mock(side_effect=True)
    scrape.reset_mock()
    return svc, request, scrape


async def test_auto_does_not_lose_direct_results_on_old_mirrors(tmp_path, monkeypatch):
    svc, request, scrape = await to_direct(tmp_path, monkeypatch)
    before = svc.cache_path.read_bytes(), svc.meta_path.read_bytes()
    assert svc.snapshot.direct_changed_at == NOW
    restarted = RadarService(tmp_path)
    monkeypatch.setattr("src.service.now_cn", lambda: NOW + timedelta(minutes=1))
    data, source = await restarted.get_data(force_refresh=True)
    assert source == "stale" and "NEW2" in format_codes_message(data)
    assert request.await_count == 4
    scrape.assert_not_awaited()
    assert restarted.get_last_checked_at() == NOW
    assert (svc.cache_path.read_bytes(), svc.meta_path.read_bytes()) == before
    assert "暂用直连缓存" in "".join(restarted.diagnostics())
    # The local expiry clock keeps advancing even while we are holding a newer copy.
    monkeypatch.setattr("src.service.now_cn", lambda: NOW + timedelta(minutes=10))
    assert "NEW2" not in format_codes_message((await restarted.get_data(force_refresh=True))[0])
    # Protection is bounded even if an upstream change is never published.
    monkeypatch.setattr("src.service.now_cn", lambda: NOW + timedelta(hours=6))
    assert (await restarted.get_data(force_refresh=True))[1] == "remote"
    assert restarted.snapshot.direct_changed_at is None
    scrape.assert_not_awaited()


async def test_auto_tries_updated_mirror_and_respects_removal(tmp_path, monkeypatch):
    svc, request, scrape = await to_direct(tmp_path, monkeypatch)
    request.side_effect = [snapshot("OLD1"), snapshot("", minutes=1)]
    data, source = await svc.get_data(force_refresh=True)
    assert request.await_count == 2 and source == "remote"
    assert svc.snapshot.kind == "full" and svc.snapshot.direct_changed_at is None
    assert not data.games["nikke"].codes
    scrape.assert_not_awaited()


@pytest.mark.parametrize("extra,url", [
    (False, DEFAULT_DATA_URL), (True, "https://example.invalid/custom/latest.json"),
])
async def test_no_delay_without_local_change_or_for_a_fork(tmp_path, monkeypatch, extra, url):
    svc, request, scrape = await to_direct(tmp_path, monkeypatch, extra=extra, url=url)
    assert svc.snapshot.direct_changed_at is None
    data, source = await svc.get_data(force_refresh=True)
    assert source == "remote" and "NEW2" not in format_codes_message(data)
    assert request.await_count == 1
    scrape.assert_not_awaited()


async def test_mismatched_cache_and_metadata_block_reuse(tmp_path, monkeypatch):
    request = AsyncMock(side_effect=[snapshot(), snapshot("NEWCODE", minutes=5)])
    monkeypatch.setattr("src.service.request_json", request)
    first = service(tmp_path)
    await first.get_data()
    first.cache_path.write_text(RadarData.model_validate(snapshot("OTHER")).model_dump_json())
    restarted = service(tmp_path)
    assert await restarted.local_data() is None
    data, kind = await restarted.get_data()
    assert kind == "remote" and "NEWCODE" in format_codes_message(data)


async def test_legacy_warning_also_applies_to_long_llm_previews(tmp_path, monkeypatch):
    legacy = snapshot("", second_game=True)
    row = snapshot("LONGENTRY")["games"]["nikke"]["codes"][0]
    legacy["games"]["hsr"]["codes"] = [{**row, "game_id": "hsr"}]
    request = AsyncMock(side_effect=[TimeoutError(), TimeoutError(), legacy])
    monkeypatch.setattr("src.service.request_json", request)
    data, _ = await service(tmp_path).get_data()
    for forwarded in (False, True):
        text = format_llm_radar_result(data, plain_max_codes=0, forwarded_codes=forwarded)
        assert "中文码暂无法确认" in text
        assert "暂无有效兑换码" not in text and "共 0 个" not in text
