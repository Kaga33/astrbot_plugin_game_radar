"""Remote publication and plugin cache clocks must be independent."""

from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from src import scheduler
from src.adapters import discover_adapters
from src.briefing import code_page, lookup, page_data, scoped_data, today
from src.claims import ClaimStore
from src.code_ranking import is_valid_active_code
from src.config import CN_TZ
from src.merger import ScrapeResult
from src.models import GameData, RadarData, RedeemCode
from src.render_card import (
    _derive_game_status,
    build_codes_card_html,
    build_subs_card_html,
    build_today_card_html,
)
from src.service import (
    DEFAULT_DATA_URL,
    RadarService,
    SubscriptionStore,
    build_codes_forward_bundle,
    format_codes_message,
    format_llm_radar_result,
    format_maintenance_message,
    format_overview_message,
)
from src.snapshots import direct_code_gaps

NOW = datetime(2026, 12, 27, 12, tzinfo=CN_TZ)


@pytest.fixture(autouse=True)
def clock(monkeypatch, tmp_path):
    monkeypatch.setattr("src.project_mirrors.fetch", AsyncMock(side_effect=TimeoutError()))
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
    request = AsyncMock(side_effect=[
        snapshot(), TimeoutError(), TimeoutError(), legacy, TimeoutError(),
    ])
    monkeypatch.setattr("src.service.request_json", request)
    svc = service(tmp_path)
    first, _ = await svc.get_data()
    assert first.content_time == NOW - timedelta(minutes=30)
    assert first.generated_at == NOW  # local merge adds game placeholders
    full = svc.full_path.read_bytes()
    fallback, source = await svc.get_data(force_refresh=True)
    assert source == "remote" and svc.snapshot.kind == "legacy"
    # A two-hour-old legacy response also checks the other compatible mirror.
    assert request.await_count == 5 and "cdn.jsdelivr.net" in request.await_args.args[2]
    restored, source = await service(tmp_path).get_data()
    assert source == "cache" and request.await_count == 5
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


async def test_project_full_mirror_cannot_erase_a_newer_legacy_retry(tmp_path, monkeypatch):
    old = snapshot("", minutes=90)
    current = snapshot("NEWCODE", minutes=5)
    request = AsyncMock(side_effect=[
        old, TimeoutError(), TimeoutError(), current,  # New delta first seen on legacy.
        old, current, current,  # Stale Raw, up-to-date full mirror, then current Raw.
    ])
    monkeypatch.setattr("src.service.request_json", request)
    store = SubscriptionStore(tmp_path, clock=lambda: NOW)
    store.subscribe_targets("group", {"nikke": ["cn"]})
    first = RadarService(tmp_path)
    assert not scheduler.plan(store, (await first.get_data())[0], NOW)
    legacy, _ = await first.get_data(force_refresh=True)
    assert first.snapshot.kind == "legacy"
    job, = scheduler.plan(store, legacy, NOW)
    scheduler.finish(store, job, NOW, refused=True)

    # Both the publication clock and the refused job must survive a restart.
    later = NOW + timedelta(minutes=1)
    monkeypatch.setattr("src.service.now_cn", lambda: later)
    recovered = RadarService(tmp_path)
    store = SubscriptionStore(tmp_path, clock=lambda: later)
    full, source = await recovered.get_data(force_refresh=True)
    assert source == "remote" and recovered.snapshot.kind == "full"
    assert full.content_time == legacy.content_time and not full._snapshot_notice
    assert request.await_count == 6 and "cdn.jsdelivr.net" in request.await_args.args[2]
    assert any(c.code == "NEWCODE" and is_valid_active_code(c) for c in full.games["nikke"].codes)
    retry, = scheduler.plan(store, full, later)
    assert retry.keys == job.keys and retry.attempt == 1
    scheduler.finish(store, retry, later)
    refreshed, _ = await recovered.get_data(force_refresh=True)
    assert not scheduler.plan(store, refreshed, later)


@pytest.mark.parametrize("topic", ["codes", "expiry"])
@pytest.mark.parametrize("fresh_mirror", [False, True])
async def test_stale_legacy_cannot_erase_an_ascii_retry_from_full(
    tmp_path, monkeypatch, topic, fresh_mirror,
):
    old = snapshot("", minutes=90)
    current = snapshot("NEWCODE", minutes=5)
    request = AsyncMock(side_effect=[
        old if topic == "codes" else current, current,
        TimeoutError(), TimeoutError(), old, current if fresh_mirror else old, current,
    ])
    monkeypatch.setattr("src.service.request_json", request)
    store = SubscriptionStore(tmp_path, clock=lambda: NOW)
    store.subscribe_targets("group", {"nikke": ["cn"]})
    first = service(tmp_path)
    assert not scheduler.plan(store, (await first.get_data())[0], NOW)
    if topic == "expiry":
        store.configure("group", "临期 1天", NOW)
    full, _ = await first.get_data(force_refresh=True)
    job, = scheduler.plan(store, full, NOW)
    assert job.topic == topic
    scheduler.finish(store, job, NOW, refused=True)

    later = NOW + timedelta(minutes=2)
    monkeypatch.setattr("src.service.now_cn", lambda: later)
    restarted = service(tmp_path)
    store = SubscriptionStore(tmp_path, clock=lambda: later)
    view, source = await restarted.get_data(force_refresh=True)
    assert request.await_count == 6 and "cdn.jsdelivr.net" in request.await_args.args[2]
    assert source == ("remote" if fresh_mirror else "stale")
    assert restarted.snapshot.kind == ("legacy" if fresh_mirror else "full")
    assert "NEWCODE" in format_codes_message(view)
    assert "NEWCODE" not in restarted.meta_path.read_text(encoding="utf-8")
    retry, = scheduler.plan(store, view, later)
    assert retry.keys == job.keys and retry.attempt == 1
    scheduler.finish(store, retry, later)
    restored, _ = await service(tmp_path).get_data(force_refresh=True)
    assert not scheduler.plan(SubscriptionStore(tmp_path), restored, later)


@pytest.mark.parametrize("upgrade", [False, True])
async def test_older_legacy_must_match_the_full_ascii_content(tmp_path, monkeypatch, upgrade):
    raw = snapshot("KEEPME", minutes=120)
    full = snapshot(minutes=10)
    # A cache written by the old merger uses the publisher's canonical game name.
    raw["games"]["nikke"]["name"] = full["games"]["nikke"]["name"] = "胜利女神：妮姬"
    full["games"]["nikke"]["codes"].extend(raw["games"]["nikke"]["codes"])
    stale = RadarData.model_validate(raw)
    stale.games["nikke"].codes[0].expire_at = NOW - timedelta(minutes=1)
    request = AsyncMock(side_effect=[
        full, TimeoutError(), TimeoutError(), stale.model_dump(mode="json"), raw,
    ])
    monkeypatch.setattr("src.service.request_json", request)
    svc = service(tmp_path)
    if not upgrade:
        # The publisher, not a local reward override, defines the ASCII projection.
        svc.manual_path.write_text(
            '{"codes":[{"game_id":"nikke","code":"KEEPME","rewards":"本地补充"}]}',
            encoding="utf-8",
        )
    await svc.get_data()
    if upgrade:
        # Simulate the last version's digest-bound, post-merge full cache.
        svc.meta_path.write_text(
            svc.snapshot.model_dump_json(exclude={"project_legacy_digest"}), encoding="utf-8",
        )
    restarted = service(tmp_path)
    assert (await restarted.get_data())[1] == "cache"
    data, source = await restarted.get_data(force_refresh=True)
    assert source == "remote" and restarted.snapshot.kind == "legacy"
    assert request.await_count == 5
    assert data.content_time == NOW - timedelta(minutes=120)
    row, = data.games["nikke"].codes
    assert row.code == "KEEPME"
    if not upgrade:
        assert row.rewards == "本地补充"


async def test_project_ascii_digest_does_not_limit_a_third_party_legacy(tmp_path, monkeypatch):
    url = DEFAULT_DATA_URL + ",https://example.invalid/latest.json"
    request = AsyncMock(side_effect=[
        snapshot("NEWCODE", minutes=5), TimeoutError(), TimeoutError(),
        snapshot("STALE1", minutes=60), snapshot("FORK1", minutes=90),
    ])
    monkeypatch.setattr("src.service.request_json", request)
    svc = service(tmp_path, url)
    await svc.get_data()
    data, source = await svc.get_data(force_refresh=True)
    assert source == "remote" and not svc.snapshot.project and svc.snapshot.kind == "legacy"
    assert "FORK1" in format_codes_message(data) and request.await_count == 5


@pytest.mark.parametrize("upgrade", [False, True])
async def test_project_projection_survives_direct_fallback_and_restart(
    tmp_path, monkeypatch, upgrade,
):
    svc, request, scrape = await to_direct(tmp_path, monkeypatch, extra=False)
    assert svc.snapshot.direct_changed_at is None
    if upgrade:
        svc.meta_path.write_text(
            svc.snapshot.model_dump_json(exclude={"project_legacy_digest"}), encoding="utf-8",
        )
    request.side_effect = [
        TimeoutError(), TimeoutError(), snapshot("", minutes=90), snapshot("OLD1"),
    ]
    restarted = RadarService(tmp_path)
    view, source = await restarted.get_data(force_refresh=True)
    assert source == "remote" and restarted.snapshot.kind == "legacy"
    assert request.await_count == 4 and "OLD1" in format_codes_message(view)
    scrape.assert_not_awaited()


async def test_explicit_project_full_url_retains_the_legacy_clock(tmp_path, monkeypatch):
    legacy = snapshot("RECENT", minutes=5)
    request = AsyncMock(side_effect=[TimeoutError(), TimeoutError(), legacy])
    monkeypatch.setattr("src.service.request_json", request)
    svc = service(tmp_path)
    await svc.get_data()
    assert svc.snapshot.kind == "legacy"
    request.side_effect = None
    request.return_value = snapshot("STALE1", minutes=15)
    full = service(tmp_path, DEFAULT_DATA_URL.replace("latest.json", "latest_v2.json"))
    view, source = await full.get_data(force_refresh=True)
    assert source == "stale" and view._snapshot_notice
    assert "RECENT" in format_codes_message(view)
    request.return_value = legacy
    _, source = await full.get_data(force_refresh=True)
    assert source == "remote" and full.snapshot.kind == "full"


async def test_legacy_clock_survives_direct_grace_but_does_not_block_equal_full(
    tmp_path, monkeypatch,
):
    start = NOW - timedelta(hours=6)
    monkeypatch.setattr("src.service.now_cn", lambda: start)
    current = snapshot("LEGACY1", minutes=370)
    old = snapshot("", minutes=400)
    request = AsyncMock(side_effect=[TimeoutError(), TimeoutError(), current])
    monkeypatch.setattr("src.service.request_json", request)
    svc = RadarService(tmp_path)
    assert (await svc.get_data())[1] == "remote" and svc.snapshot.kind == "legacy"

    rows = RadarData.model_validate(snapshot("DIRECT1", minutes=360)).games["nikke"].codes

    async def partial(adapter):
        return adapter.game_id, ScrapeResult(codes=rows if adapter.game_id == "nikke" else [])

    monkeypatch.setattr("src.service.run_adapter", partial)
    request.side_effect = TimeoutError()
    assert (await svc.get_data(force_refresh=True))[1] == "direct"
    assert svc.snapshot.direct_changed_at == start
    request.side_effect = [old, current, current, current, old, current]
    protected, source = await svc.get_data(force_refresh=True)
    assert source == "stale" and "DIRECT1" in format_codes_message(protected)
    monkeypatch.setattr("src.service.now_cn", lambda: NOW)
    restarted = RadarService(tmp_path)
    full, source = await restarted.get_data(force_refresh=True)
    assert source == "remote" and restarted.snapshot.kind == "full"
    assert full.content_time == NOW - timedelta(minutes=370)
    assert "LEGACY1" in format_codes_message(full) and "DIRECT1" not in format_codes_message(full)


async def test_project_legacy_clock_is_independent_of_other_publishers(tmp_path, monkeypatch):
    url = DEFAULT_DATA_URL + ",https://example.invalid/latest.json"
    request = AsyncMock(side_effect=[
        TimeoutError(), TimeoutError(), snapshot("LEGACY1", minutes=10),
        snapshot("STALE1", minutes=60), snapshot("FORK1", minutes=90),
    ])
    monkeypatch.setattr("src.service.request_json", request)
    svc = service(tmp_path, url)
    assert (await svc.get_data())[1] == "remote" and svc.snapshot.kind == "legacy"
    full, source = await svc.get_data(force_refresh=True)
    assert source == "remote" and not svc.snapshot.project
    assert "FORK1" in format_codes_message(full) and request.await_count == 5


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


@pytest.mark.parametrize("delivery", ["quiet", "refused", "accepted", "expiry_retry"])
@pytest.mark.parametrize("skew", [-4, 4])
async def test_one_issue_across_direct_and_remote(tmp_path, monkeypatch, delivery, skew):
    store = SubscriptionStore(tmp_path, clock=lambda: NOW)
    store.subscribe_targets("group", {"nikke": ["cn"]})
    baseline = "NEW2" if delivery == "expiry_retry" else "OLD1"
    assert not scheduler.plan(store, RadarData.model_validate(snapshot(baseline)), NOW)
    if delivery == "quiet":
        store.configure("group", "免打扰 11:58-12:05", NOW)
    if delivery in {"accepted", "expiry_retry"}:
        store.configure("group", "临期 1天", NOW)
    svc, request, _ = await to_direct(tmp_path, monkeypatch)
    local = svc.cached_view()
    local.games["nikke"].codes = [c for c in local.games["nikke"].codes if c.code == "NEW2"]
    (original,) = local.games["nikke"].codes
    ClaimStore(tmp_path).set("owner", original, NOW, undo=False)
    jobs = scheduler.plan(store, local, NOW)
    expected = "expiry" if delivery == "expiry_retry" else "codes"
    assert [j.topic for j in jobs] == ([] if delivery == "quiet" else [expected])
    for job in jobs:
        scheduler.finish(store, job, NOW, refused=delivery != "accepted")

    now = NOW + timedelta(minutes=5)
    monkeypatch.setattr("src.service.now_cn", lambda: now)
    remote = RadarData.model_validate(snapshot("NEW2", minutes=skew))
    remote.generated_at = now
    remote.games["nikke"].codes[0].rewards = "珠宝×100"
    request.return_value = remote.model_dump(mode="json")
    for source in ("remote", "cache", "remote"):
        svc = RadarService(tmp_path)
        data, actual = await svc.get_data(force_refresh=source == "remote")
        assert source == actual
        (row,) = data.games["nikke"].codes
        assert row.model_dump() == remote.games["nikke"].codes[0].model_dump()
        assert ClaimStore(tmp_path).matching("owner", [row]) == [row]
        assert scheduler.event_key(original, expected) == scheduler.event_key(row, expected)
    saved = RadarData.model_validate_json(svc.cache_path.read_bytes())
    assert saved.games["nikke"].codes[0].first_seen_at == NOW - timedelta(minutes=skew)
    store = SubscriptionStore(tmp_path, clock=lambda: now)
    retries = scheduler.plan(store, svc.cached_view(), now)
    assert [j.topic for j in retries] == ([] if delivery == "accepted" else [expected])
    for job in retries:
        assert job.attempt == int(delivery != "quiet")
        scheduler.finish(store, job, now, refused=False)
    assert not scheduler.plan(SubscriptionStore(tmp_path), data, now + timedelta(minutes=1))
    ClaimStore(tmp_path).set("owner", row, now, undo=True)
    assert not ClaimStore(tmp_path).has("owner", original)


@pytest.mark.parametrize("new_period", [False, True])
async def test_repost_of_a_verified_reissue_respects_the_original_window(
    tmp_path, monkeypatch, new_period,
):
    store = SubscriptionStore(tmp_path, clock=lambda: NOW)
    store.subscribe_targets("group", {"nikke": ["cn"]})
    assert not scheduler.plan(store, RadarData.model_validate(snapshot("")), NOW)

    def announcement(at, posted, url):
        raw = snapshot("SAMECODE", minutes=0)
        raw["generated_at"] = at.isoformat()
        raw["games"]["nikke"]["codes"][0].update(
            tags=[f"官方重发 {posted:%Y-%m-%d %H:%M:%S}"], source_url=url,
            first_seen_at=at.isoformat(), updated_at=at.isoformat(),
            expire_at=(at + timedelta(minutes=10)).isoformat(),
        )
        return raw

    first = announcement(NOW, NOW - timedelta(minutes=3), "https://example.org/1")
    request = AsyncMock(return_value=first)
    monkeypatch.setattr("src.service.request_json", request)
    data, _ = await service(tmp_path).get_data()
    (row,) = data.games["nikke"].codes
    ClaimStore(tmp_path).set("owner", row, NOW, undo=False)
    (job,) = scheduler.plan(store, data, NOW)
    scheduler.finish(store, job, NOW, refused=True)

    later = NOW + timedelta(minutes=12 if new_period else 4)
    monkeypatch.setattr("src.service.now_cn", lambda: later)
    posted = later - timedelta(minutes=1)
    request.return_value = announcement(later, posted, "https://example.org/2")
    updated, _ = await service(tmp_path).get_data(force_refresh=True)
    (reposted,) = updated.games["nikke"].codes
    assert reposted.reissue_published_at == posted
    assert ClaimStore(tmp_path).has("owner", reposted) != new_period
    (next_job,) = scheduler.plan(SubscriptionStore(tmp_path), updated, later)
    assert (next_job.topic, next_job.attempt) == ("codes", 0 if new_period else 1)


async def test_undated_archive_closes_the_local_issue_even_when_first_seen_changed(
    tmp_path, monkeypatch,
):
    raw = snapshot("SAMECODE", minutes=20)
    raw["games"]["nikke"]["codes"][0]["expire_at"] = None
    request = AsyncMock(return_value=raw)
    monkeypatch.setattr("src.service.request_json", request)
    data, _ = await service(tmp_path).get_data()
    ClaimStore(tmp_path).set("owner", data.games["nikke"].codes[0], NOW, undo=False)
    archived = snapshot("SAMECODE", minutes=5)
    archived["games"]["nikke"]["codes"][0].update(
        expire_at=None, tags=["已归档"], status="expired", updated_at=NOW.isoformat(),
    )
    request.return_value = archived
    data, _ = await service(tmp_path).get_data(force_refresh=True)
    assert ClaimStore(tmp_path).has("owner", data.games["nikke"].codes[0])
    later = NOW + timedelta(days=35)
    monkeypatch.setattr("src.service.now_cn", lambda: later)
    new = snapshot("SAMECODE", minutes=0)
    new["generated_at"] = later.isoformat()
    new["games"]["nikke"]["codes"][0].update(
        first_seen_at=later.isoformat(), updated_at=later.isoformat(),
        expire_at=(later + timedelta(days=1)).isoformat(),
    )
    request.return_value = new
    data, _ = await service(tmp_path).get_data(force_refresh=True)
    assert not ClaimStore(tmp_path).has("owner", data.games["nikke"].codes[0])


@pytest.mark.parametrize("topic", ["codes", "expiry"])
async def test_legacy_then_failed_direct_preserves_only_the_pending_issue(
    tmp_path, monkeypatch, topic,
):
    store = SubscriptionStore(tmp_path, clock=lambda: NOW)
    store.subscribe_targets("group", {"nikke": ["cn"]})
    baseline = snapshot("" if topic == "codes" else "新的中文码")
    assert not scheduler.plan(store, RadarData.model_validate(baseline), NOW)
    if topic == "expiry":
        store.configure("group", "临期 1天", NOW)
    request = AsyncMock(side_effect=[
        snapshot(), TimeoutError(), TimeoutError(), snapshot("", minutes=10),
    ])
    monkeypatch.setattr("src.service.request_json", request)
    svc = RadarService(tmp_path)
    data, _ = await svc.get_data()
    ClaimStore(tmp_path).set("owner", data.games["nikke"].codes[0], NOW, undo=False)
    (job,) = scheduler.plan(store, data, NOW)
    assert job.topic == topic
    scheduler.finish(store, job, NOW, refused=True)
    later = NOW + timedelta(minutes=2)
    monkeypatch.setattr("src.service.now_cn", lambda: later)
    legacy, _ = await svc.get_data(force_refresh=True)
    assert legacy._snapshot_notice and not scheduler.plan(store, legacy, later)

    async def partial(adapter):
        return adapter.game_id, ScrapeResult(codes=None if adapter.game_id == "nikke" else [])

    monkeypatch.setattr("src.service.run_adapter", partial)
    request.side_effect = TimeoutError()
    missing, source = await svc.get_data(force_refresh=True)
    assert source == "direct" and not missing.games["nikke"].codes
    assert not scheduler.plan(store, missing, later)
    request.side_effect = None
    request.return_value = snapshot(minutes=1)
    recovered, _ = await RadarService(tmp_path).get_data(force_refresh=True)
    (row,) = recovered.games["nikke"].codes
    assert ClaimStore(tmp_path).has("owner", row)
    (retry,) = scheduler.plan(SubscriptionStore(tmp_path), recovered, later)
    assert retry.keys == job.keys and retry.attempt == 1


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


@pytest.mark.parametrize(("codes", "issues", "regions"), [
    ([], (), []),
    ([], ("global/Gachage", "global/HoYoLAB", "cn/米游社详情"), []),
    ([], ("cn/Gachage",), ["cn"]),
    ([], ("global/Prydwen",), ["global"]),
    ([], ("cn/Gachage", "global/Prydwen"), ["cn", "global"]),
    (None, (), ["cn", "global"]),
])
def test_only_missing_inventories_or_total_failures_warn(codes, issues, regions):
    result = ScrapeResult(codes=codes, code_issues=issues, maintenance_issues=("cn/Gachage",))
    assert direct_code_gaps({"hsr": result}) == [("hsr", r) for r in regions]


@pytest.mark.parametrize("warm", [False, True])
async def test_direct_incomplete_list_scoped_restored_and_cleared(tmp_path, monkeypatch, warm):
    observed = NOW - timedelta(days=8)
    cn = RedeemCode(
        game_id="hsr", code="COMMON", server="cn", first_seen_at=observed, updated_at=observed,
        source_url="https://gachage.win/zh/hsr/codes/",
    )
    international = cn.model_copy(update={"server": "global", "source_url": ""})
    fail = False

    async def collect(adapter):
        result = ScrapeResult(codes=[], maintenance=[])
        if adapter.game_id == "hsr":
            result.codes = [international] if fail else [international, cn]
            if fail:
                result.authoritative_code_scopes = frozenset()
                result.code_issues = ("cn/Gachage", "https://private.invalid/?token=secret")
            else:
                result.authoritative_code_scopes = frozenset({(cn.source_url, "cn")})
                result.listed_codes = frozenset({(cn.code, "cn", cn.source_url)})
        return adapter.game_id, result

    monkeypatch.setattr("src.service.run_adapter", collect)
    svc = RadarService(tmp_path, fetch_mode="direct")
    if warm:
        monkeypatch.setattr("src.service.now_cn", lambda: observed)
        initial, _ = await svc.get_data()
        assert not initial.code_notice()
        assert "在架" in next(c.tags for c in initial.games["hsr"].codes if c.server == "cn")
        monkeypatch.setattr("src.service.now_cn", lambda: NOW)
    fail = True
    data, source = await svc.get_data(force_refresh=True)
    assert source == "direct"
    assert "secret" not in svc.meta_path.read_text(encoding="utf-8")
    assert "code_gaps" not in svc.cache_path.read_text(encoding="utf-8")
    assert not svc._memory_data._code_gaps
    restart = RadarService(tmp_path, fetch_mode="direct")
    cached, source = await restart.get_data()
    assert source == "cache"
    for view in (data, svc.cached_view(), cached):
        assert set(view.model_dump()) == {"games", "schema_version", "generated_at"}
        assert not view._snapshot_notice
        assert set(view._code_gaps) == {("hsr", "cn")}
        warning = view.code_notice("hsr", "cn")
        assert "星穹铁道 · 国服" in warning and "可能不全" in warning
        assert not view.code_notice("hsr", "global") and not view.code_notice("zzz")
        local = scoped_data(view, "hsr", "cn")
        assert [c.code for c in local.games["hsr"].codes] == (["COMMON"] if warm else [])
        if warm:
            assert local.games["hsr"].codes[0].updated_at == observed
            assert "待复核" in format_codes_message(view, "hsr", server="cn")
            card = build_codes_card_html(radar_data=view, game_id="hsr", server="cn")
            assert "待复核" in card and "收录 1 条" in card
            assert "有效码" not in card and "有效兑换码" not in card
            assert "有效码" not in build_subs_card_html({"hsr": ["cn"]}, radar_data=view)
            assert "在架" in local.games["hsr"].codes[0].tags
        for output in (
            format_codes_message(view, "hsr", server="cn"),
            format_overview_message(view, "hsr", server="cn"),
            format_llm_radar_result(view, "hsr", server="cn"),
            format_llm_radar_result(view, "hsr", server="cn", forwarded_codes=True),
            build_codes_card_html(radar_data=view, game_id="hsr", server="cn"),
            lookup(local, "COMMON", NOW), lookup(view, "COMMON", NOW),
            code_page(local, [], "临期")[0],
        ):
            assert warning in output and "有效兑换码" not in output and "secret" not in output
        assert "清单待核实" in build_subs_card_html({"hsr": ["cn"]}, radar_data=view)
        assert "清单待核实" not in build_subs_card_html({"hsr": ["global"]}, radar_data=view)
        both = build_codes_forward_bundle(view, "hsr")
        assert warning in both.intro and both.pure_codes_text == "COMMON"
        assert warning in both.text_overview_node[1] and "有效兑换码" not in both.intro
        assert "有效兑换码" in build_codes_forward_bundle(view, "hsr", server="global").intro
        assert warning not in build_codes_card_html(radar_data=view, is_delta=True)
        assert warning not in format_maintenance_message(view, "hsr")
        assert warning not in format_codes_message(view, "hsr", server="global")
        assert warning not in build_codes_card_html(radar_data=view, server="global")
        assert not scoped_data(view, targets={"hsr": ["global"]}).code_notice()
        assert not scoped_data(view, targets={"zzz": ["cn"]}).code_notice()
        assert not scoped_data(view, region="jp").code_notice()
        assert page_data(view, None, None, 1, codes=True)[0].code_notice() == warning
        report = today(scoped_data(view, targets={"hsr": ["cn"]}), NOW, "订阅")
        assert warning in report.text(NOW)
        assert warning in build_today_card_html(report, radar_data=view, now=NOW)
        assert warning not in today(view, NOW, "仅维护", codes=False).text(NOW)
    monkeypatch.setattr("src.service.now_cn", lambda: observed + timedelta(days=15))
    later = restart.cached_view()
    assert later.code_notice("hsr", "cn")
    assert "COMMON" not in format_codes_message(later, "hsr", server="cn")
    monkeypatch.setattr("src.service.now_cn", lambda: NOW)
    fail = False
    recovered, _ = await restart.get_data(force_refresh=True)
    assert not recovered.code_notice() and not restart.snapshot.code_gaps
    assert not RadarService(tmp_path, fetch_mode="direct").cached_view().code_notice()
    assert data.code_notice()  # no mutation of a view already delivered
