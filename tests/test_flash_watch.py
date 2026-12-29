from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
import respx
from test_astrbot_plugin import _collect, _install_astrbot_stubs, _load_plugin_as_package

from src import main as cli
from src import scheduler
from src.adapters.arknights import AK_CN_DETAIL_URL, AK_CN_NEWS_URL, ArknightsAdapter
from src.config import CN_TZ
from src.flash_watch import FlashWatch
from src.merger import MaintenanceHistory, ScrapeResult, merge, run_adapter
from src.models import GameData, ManualOverride, RadarData
from src.service import RadarService, SubscriptionStore

START = datetime(2026, 12, 23, 20, 30, tzinfo=CN_TZ)
NOW = START - timedelta(minutes=110)
LIST = AK_CN_NEWS_URL + "?category=ANNOUNCEMENT&page=1"


def headline(start=START, cid="6237", minutes=10):
    end = start + timedelta(minutes=minutes)
    return {
        "cid": cid, "displayTime": int((start - timedelta(hours=2)).timestamp()),
        "title": f"[明日方舟]{start:%m月%d日%H:%M}闪断更新公告",
        "brief": f"《明日方舟》计划将于{start:%Y年%m月%d日%H:%M} ~ "
                 f"{end:%H:%M}期间进行服务器闪断更新。届时将造成玩家强制掉线。",
    }


def snapshot():
    return RadarData(generated_at=NOW, games={"arknights": GameData(name="明日方舟")})


@pytest.mark.parametrize(("start", "cid"), [
    (START, "6237"), (datetime(2026, 12, 24, 4, 20, tzinfo=CN_TZ), "4911"),
])
async def test_two_flash_notices_before_during_and_after_no_repeat(tmp_path, start, cid):
    now = start - timedelta(minutes=110)
    watch = FlashWatch(tmp_path / "flash.json")
    url = AK_CN_DETAIL_URL.format(cid=cid)
    with respx.mock() as mock:
        feed = mock.get(LIST).respond(json={"code": 0, "data": {"list": [headline(start, cid)]}})
        article = mock.get(url).respond(503)
        await watch.check(now)
        await watch.check(now + timedelta(minutes=12))
        assert feed.call_count == article.call_count == 1
        await watch.check(now + timedelta(minutes=15))
        assert feed.call_count == 2 and article.call_count == 1
        assert watch.state.issue == "部分详情不可用"
    watch = FlashWatch(watch.path)
    timing = watch.timing(now + timedelta(minutes=15))
    assert "提前 110 分钟识别" in timing and "本机首见" in timing
    assert not watch.timing(now - timedelta(minutes=1))
    assert not watch.timing(now + timedelta(days=3))
    baseline = snapshot()
    store = SubscriptionStore(tmp_path)
    store.subscribe_targets("cn", {"arknights": ["cn"]})
    store.subscribe_targets("gl", {"arknights": ["global"]})
    assert not store.compute_push_payloads(baseline)
    seen = watch.overlay(baseline, now)
    assert not baseline.games["arknights"].maintenance
    row, = seen.games["arknights"].maintenance
    assert row.start_time == start and row.end_time == start + timedelta(minutes=10)
    assert row.status == "upcoming" and row.compensation == "" and "预告" in row.title
    assert list(store.compute_push_payloads(seen)) == ["cn"]
    # Cloud publication of the same window supersedes the summary without a duplicate.
    published = seen.model_copy(deep=True)
    cloud = published.games["arknights"].maintenance[0]
    cloud.title = "正式公告"
    cloud.compensation = "合成玉×200"
    assert watch.overlay(published, now) is published
    assert not store.compute_push_payloads(published)
    ongoing = watch.overlay(baseline, start)
    assert "维护中" in store.compute_push_notifications(ongoing)["cn"]
    assert watch.overlay(baseline, row.end_time) is baseline
    assert not store.compute_push_notifications(baseline)


async def test_detection_is_stable_across_end_time_edits_and_optional_on_upgrade(tmp_path):
    watch = FlashWatch(tmp_path / "flash.json")
    now = START + timedelta(seconds=12)
    with respx.mock() as mock:
        feed = mock.get(LIST).respond(json={"data": {"list": [headline()]}})
        mock.get(AK_CN_DETAIL_URL.format(cid="6237")).respond(503)
        await watch.check(now)
        assert "开始后 不足 1 分钟识别" in watch.timing(now)
        feed.respond(json={"data": {"list": [headline(minutes=30)]}})
        await watch.check(now + timedelta(minutes=15))
    stored = FlashWatch(watch.path)
    row = stored.state.entries["6237"]
    assert row.detected_at == now and row.window.end_time == START + timedelta(minutes=30)
    row.detected_at = None  # older local cache
    assert not stored.timing(now + timedelta(minutes=16))


async def test_old_non_outage_missing_end_and_future_are_not_previews(tmp_path):
    watch = FlashWatch(tmp_path / "flash.json")
    rows = [
        headline(START - timedelta(days=4)),
        {**headline(cid="2"), "title": "不停服更新"},
        {**headline(cid="../3")},
        {**headline(cid="4"), "brief": "计划于2026年12月23日20:30进行服务器闪断更新。"},
        headline(START + timedelta(days=1), cid="5"),
    ]
    with respx.mock() as mock:
        mock.get(LIST).respond(json={"data": {"list": rows}})
        mock.get(AK_CN_DETAIL_URL.format(cid="4")).respond(503)
        await watch.check(NOW)
        assert len(mock.calls) == 2
    assert watch.overlay(snapshot(), NOW) == snapshot()


async def test_missing_end_is_retried_once_detail_recovers_across_restart(tmp_path):
    brief = {**headline(), "brief": "计划于2026年12月23日20:30进行服务器闪断更新。"}
    watch = FlashWatch(tmp_path / "flash.json")
    with respx.mock() as mock:
        mock.get(LIST).respond(json={"data": {"list": [brief]}})
        article = mock.get(AK_CN_DETAIL_URL.format(cid="6237")).mock(side_effect=[
            httpx.Response(503), httpx.Response(200, text=headline()["brief"]),
        ])
        await watch.check(NOW)
        assert not watch.state.entries["6237"].window
        watch = FlashWatch(watch.path)
        await watch.check(NOW + timedelta(minutes=15))
        assert article.call_count == 1
        for m in (30, 45, 60, 90):
            await watch.check(NOW + timedelta(minutes=m))
        assert article.call_count == 2
    entry = FlashWatch(watch.path).state.entries["6237"]
    assert entry.detected_at == NOW + timedelta(minutes=30)
    assert entry.window.start_time == START and not entry.missing_detail
    assert not watch.state.issue and not entry.retry_at


@pytest.mark.parametrize("status,count", [(503, 3), (403, 1), (401, 1)])
async def test_detail_retry_budget_and_precise_excerpt(tmp_path, status, count):
    watch = FlashWatch(tmp_path / "flash.json")
    with respx.mock() as mock:
        mock.get(LIST).respond(json={"data": {"list": [headline()]}})
        article = mock.get(AK_CN_DETAIL_URL.format(cid="6237")).respond(status)
        for m in range(0, 181, 15):
            await watch.check(NOW + timedelta(minutes=m))
        assert article.call_count == count
    row = watch.state.entries["6237"]
    assert row.detected_at == NOW and not row.retry_at
    assert row.window.compensation == "" and not watch.state.issue
    assert watch.overlay(snapshot(), START + timedelta(minutes=10)) == snapshot()


async def test_detail_rate_limit_keeps_preview_and_stops_other_details(tmp_path):
    watch = FlashWatch(tmp_path / "flash.json")
    with respx.mock() as mock:
        feed = mock.get(LIST).respond(json={"data": {"list": [headline(), headline(cid="2")]}})
        first = mock.get(AK_CN_DETAIL_URL.format(cid="6237")).mock(side_effect=[
            httpx.Response(429), httpx.Response(200, text="已取消本次闪断更新"),
        ])
        second = mock.get(AK_CN_DETAIL_URL.format(cid="2")).respond(200, text=headline()["brief"])
        await watch.check(NOW)
        assert watch.state.issue == "限流退避"
        assert len(watch.overlay(snapshot(), NOW).games["arknights"].maintenance) == 1
        await watch.check(NOW + timedelta(minutes=15))
        assert feed.call_count == 1 and not second.called
        await watch.check(NOW + timedelta(minutes=30))
        assert first.call_count == 2 and second.call_count == 1
    assert watch.state.entries["6237"].withdrawn and not watch.state.issue
    assert watch.state.entries["2"].window.start_time == START


async def test_changed_brief_without_window_keeps_last_evidence_and_backs_off(tmp_path):
    watch = FlashWatch(tmp_path / "flash.json")
    with respx.mock() as mock:
        feed = mock.get(LIST).respond(json={"data": {"list": [headline()]}})
        article = mock.get(AK_CN_DETAIL_URL.format(cid="6237")).mock(side_effect=[
            httpx.Response(200, text=headline()["brief"]), httpx.Response(503),
            httpx.Response(200, text=headline(minutes=30)["brief"]),
        ])
        await watch.check(NOW)
        feed.respond(json={"data": {"list": [{**headline(), "brief": "闪断时间调整"}]}})
        await watch.check(NOW + timedelta(minutes=15))
        await watch.check(NOW + timedelta(minutes=30))
        assert article.call_count == 2
        assert watch.state.entries["6237"].window.end_time == START + timedelta(minutes=10)
        await watch.check(NOW + timedelta(minutes=45))
    entry = watch.state.entries["6237"]
    assert entry.window.end_time == START + timedelta(minutes=30)
    assert entry.window.confirmed_revision and entry.detected_at == NOW


@pytest.mark.parametrize("bad", [[], [None, {}], [{**headline(), "title": ""}]])
async def test_empty_or_malformed_feed_cannot_clear_a_valid_notice(tmp_path, bad):
    watch = FlashWatch(tmp_path / "flash.json")
    with respx.mock() as mock:
        feed = mock.get(LIST).respond(json={"data": {"list": [headline()]}})
        mock.get(AK_CN_DETAIL_URL.format(cid="6237")).respond(200, text=headline()["brief"])
        await watch.check(NOW)
        feed.respond(json={"data": {"list": bad}})
        await watch.check(NOW + timedelta(minutes=15))
    restored = FlashWatch(watch.path)
    assert restored.state.checked_at == NOW and restored.state.issue == "列表不可用"
    assert restored.state.next_at == NOW + timedelta(minutes=45)
    assert len(restored.overlay(snapshot(), NOW).games["arknights"].maintenance) == 1


async def test_edited_and_withdrawn_announcement_and_backoff(tmp_path):
    watch = FlashWatch(tmp_path / "flash.json")
    row = headline()
    changed = headline(START + timedelta(minutes=10))
    cancelled = {**changed, "title": "取消闪断更新"}
    responses = [
        httpx.Response(200, json={"data": {"list": [entry]}})
        for entry in [row, changed, cancelled]
    ]
    with respx.mock() as mock:
        route = mock.get(LIST).mock(side_effect=[
            responses[0], httpx.Response(429), responses[1], responses[2],
        ])
        article = mock.get(AK_CN_DETAIL_URL.format(cid="6237")).mock(side_effect=[
            httpx.Response(200, text=entry["brief"]) for entry in (row, changed)
        ])
        await watch.check(NOW)
        first = watch.overlay(snapshot(), NOW)
        assert len(first.games["arknights"].maintenance) == 1
        await watch.check(NOW + timedelta(minutes=15))
        await watch.check(NOW + timedelta(minutes=30))
        assert route.call_count == 2 and watch.state.issue == "限流退避"
        assert watch.overlay(snapshot(), NOW).games["arknights"].maintenance
        await watch.check(NOW + timedelta(minutes=45))
        later, = watch.overlay(first, NOW + timedelta(minutes=45)).games["arknights"].maintenance
        assert later.start_time == START + timedelta(minutes=10)
        await watch.check(NOW + timedelta(minutes=60))
        assert article.call_count == 2
        assert not watch.overlay(first, NOW + timedelta(minutes=60)).games["arknights"].maintenance


async def test_local_tick_never_refreshes_remote(tmp_path, monkeypatch):
    svc = RadarService(tmp_path, fetch_mode="remote", cache_ttl_minutes=0)
    monkeypatch.setattr("src.service.now_cn", lambda: NOW)
    request = AsyncMock(return_value=snapshot().model_dump(mode="json"))
    monkeypatch.setattr("src.service.request_json", request)
    assert await svc.local_data() is None
    await svc.get_data()
    assert (await svc.local_data())[1] == "cache"
    request.assert_awaited_once()


@pytest.mark.parametrize("mode,enabled,subscription,expected", [
    ("auto", True, "cn", True), ("direct", True, "cn", True), ("remote", True, "cn", False),
    ("auto", False, "cn", False), ("auto", True, "global", False), ("auto", True, "", False),
])
async def test_watch_gates_and_private_doctor(
    tmp_path, monkeypatch, mode, enabled, subscription, expected,
):
    _install_astrbot_stubs(monkeypatch, tmp_path)
    module = _load_plugin_as_package(monkeypatch)
    monkeypatch.setattr(module.GameRadarPlugin, "_ensure_push_task", lambda self: None)
    plugin = module.GameRadarPlugin(module.Context(), {
        "fetch_mode": mode, "enable_push": True, "enable_ak_watch": enabled,
        "data_url": "https://user:password@example.org/secret?key=private-token",
    })
    for name in ("group-1", "group-2"):
        if subscription:
            plugin.subscriptions.subscribe_targets(name, {"arknights": [subscription]})
    check = AsyncMock()
    if plugin.service.watch:
        plugin.service.watch.check = check
    plugin.service.get_data = AsyncMock(return_value=(snapshot(), "cache"))
    await plugin._push_once()
    assert check.await_count == int(expected)
    event = module.AstrMessageEvent(message_str="/radar doctor", is_admin=False)
    assert "权限不足" in (await _collect(plugin.cmd_radar(event)))[0]
    event.is_admin = AsyncMock(return_value=True)
    result, = await _collect(plugin.cmd_radar(event))
    assert "雷达诊断" in result and "上游最近检查时间未知" in result
    for secret in ("group-1", "group-2", "password", "example.org", "private-token"):
        assert secret not in result


GLOBAL_FEED = "https://gachafeed.moe/api/feed?games=arknights"
GLOBAL_ID = "2100000000000000001"
GLOBAL_URL = "https://x.com/ArknightsEN/status/" + GLOBAL_ID
GLOBAL_START = datetime(2026, 12, 24, 13, tzinfo=CN_TZ)
GL_NOW = GLOBAL_START - timedelta(minutes=110)
GL_WINDOW = (
    "Dear Doctor, please note that we plan to perform the following server maintenance "
    "on December 23, 2026, 22:00-22:10 (UTC-7)."
)


def social(now=GL_NOW, body=GL_WINDOW, **post):
    return {"generatedAt": now.isoformat(), "games": {"arknights": {"x": [{
        "game": "arknights", "id": GLOBAL_ID, "url": GLOBAL_URL, "title": body,
        "publishedAt": (GLOBAL_START - timedelta(hours=2)).isoformat(), **post,
    }]}}}


async def test_global_early_and_live_notices_are_scoped_and_deduplicated(tmp_path):
    baseline = snapshot()
    store = SubscriptionStore(tmp_path, clock=lambda: GL_NOW)
    for group, scope in (("one", "global"), ("two", "cn"), ("three", "global")):
        store.subscribe_targets(group, {"arknights": [scope]})
    assert not store.compute_push_payloads(baseline)
    watch = FlashWatch(tmp_path / "en.json", server="global")
    with respx.mock() as mock:
        route = mock.get(GLOBAL_FEED).respond(json=social())
        await watch.check(GL_NOW)
        await watch.check(GL_NOW + timedelta(minutes=14))
        assert route.call_count == 1
    watch = FlashWatch(watch.path, server="global")
    text = watch.timing(GL_NOW)
    assert "原帖标注 12-24 11:00" in text and "提前 110 分钟" in text
    upcoming = watch.overlay(baseline, GL_NOW)
    item, = upcoming.games["arknights"].maintenance
    assert item.start_time == GLOBAL_START and item.source_url == GLOBAL_URL
    assert item.server == "global" and item.status == "upcoming"
    assert set(store.compute_push_payloads(upcoming)) == {"one", "three"}
    cloud = upcoming.model_copy(deep=True)
    cloud.games["arknights"].maintenance[0].source_url = "https://www.arknights.global/news/123"
    assert watch.overlay(cloud, GL_NOW) is cloud and not store.compute_push_payloads(cloud)
    running = watch.overlay(baseline, GLOBAL_START)
    assert set(store.compute_push_payloads(running)) == {"one", "three"}
    assert not store.compute_push_payloads(running)
    assert watch.overlay(baseline, item.end_time) is baseline
    assert not baseline.games["arknights"].maintenance


@pytest.mark.parametrize("response", [
    social(GL_NOW - timedelta(minutes=31)),
    social(GL_NOW + timedelta(minutes=6)),
    social(url="https://x.com/Other/status/" + GLOBAL_ID),
    social(body=GL_WINDOW.replace("22:10", "23:30")),
    social(body=GL_WINDOW.replace("UTC-7", "PST")),
    social(body=GL_WINDOW.replace("server maintenance", "event")),
    social(body="Dear Doctor, maintenance has ended."),
    social(publishedAt=(GL_NOW + timedelta(hours=2)).isoformat()),
    {"games": {}},
])
async def test_global_watch_refuses_invalid_old_or_long_notices(tmp_path, response):
    watch = FlashWatch(tmp_path / "en.json", server="global")
    with respx.mock() as mock:
        mock.get(GLOBAL_FEED).respond(json=response)
        await watch.check(GL_NOW)
    assert watch.state.next_at and not watch.state.entries


async def test_edited_global_window_backoff_and_same_post_cancellation(tmp_path):
    watch = FlashWatch(tmp_path / "en.json", server="global")
    later = GL_NOW + timedelta(minutes=45)
    cancelled = later + timedelta(minutes=15)
    with respx.mock() as mock:
        route = mock.get(GLOBAL_FEED).mock(side_effect=[
            httpx.Response(200, json=social()),
            httpx.Response(429),
            httpx.Response(200, json=social(later, GL_WINDOW.replace("22:10", "22:30"))),
            httpx.Response(200, json=social(cancelled, "Dear Doctor, maintenance is cancelled.")),
        ])
        await watch.check(GL_NOW)
        seen = watch.overlay(snapshot(), GL_NOW)
        await watch.check(GL_NOW + timedelta(minutes=15))
        watch = FlashWatch(watch.path, server="global")
        await watch.check(GL_NOW + timedelta(minutes=30))
        assert route.call_count == 2 and watch.state.issue == "限流退避"
        assert watch.state.next_at == later and watch.state.checked_at == GL_NOW
        await watch.check(later)
        changed = watch.overlay(seen, later)
        window, = changed.games["arknights"].maintenance
        assert window.confirmed_revision and window.end_time == GLOBAL_START + timedelta(minutes=30)
        assert watch.state.entries[GLOBAL_ID].detected_at == GL_NOW
        await watch.check(cancelled)
        assert not watch.overlay(changed, cancelled).games["arknights"].maintenance


@pytest.mark.parametrize("mode,enabled,scope,preference,expected", [
    ("remote", True, "global", "全部", False),
    ("auto", False, "global", "全部", False),
    ("auto", True, "cn", "全部", False),
    ("auto", True, "global", "仅新码", False),
    ("direct", True, "global", "暂停", False),
    ("auto", True, "global", "仅维护", True),
    ("direct", True, "global", "全部", True),
])
async def test_global_push_gate_does_not_change_cn_configuration(
    tmp_path, monkeypatch, mode, enabled, scope, preference, expected,
):
    _install_astrbot_stubs(monkeypatch, tmp_path)
    module = _load_plugin_as_package(monkeypatch)
    monkeypatch.setattr(module, "now_cn", lambda: GL_NOW)
    monkeypatch.setattr(module.GameRadarPlugin, "_ensure_push_task", lambda self: None)
    plugin = module.GameRadarPlugin(module.Context(), {
        "enable_push": True, "enable_ak_global_watch": enabled, "fetch_mode": mode,
    })
    assert not plugin.service.watch
    assert not plugin._watch_needed("global")
    plugin.subscriptions.subscribe_targets("one", {"arknights": [scope]})
    plugin.subscriptions.subscribe_targets("two", {"arknights": ["cn"]})
    plugin.subscriptions.configure("one", preference, GL_NOW)
    plugin.subscriptions.compute_push_payloads(snapshot())
    plugin.service.local_data = AsyncMock(return_value=(snapshot(), "cache"))
    plugin._push_maintenance = AsyncMock(return_value=True)
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(GLOBAL_FEED).respond(json=social())
        assert await plugin._push_once(refresh=False) == int(expected)
        assert route.call_count == int(expected)
        if expected:
            assert plugin._push_maintenance.await_args.args[0].umo == "one"
        assert await plugin._push_once(refresh=False) == 0
        assert route.call_count == int(expected)


async def test_direct_watch_uses_completed_shared_fetch_even_on_error(tmp_path):
    from src.adapters import prepare_collection
    from src.adapters.pgr import PGRAdapter

    with respx.mock() as mock:
        route = mock.get(GLOBAL_FEED + ",pgr").mock(side_effect=[
            httpx.Response(200, json=social()), httpx.Response(429),
        ])
        async with httpx.AsyncClient() as client:
            watch = FlashWatch(tmp_path / "en.json", server="global")
            adapter = ArknightsAdapter(client, None, GL_NOW)
            prepare_collection([adapter, PGRAdapter(client, None, GL_NOW)])
            await watch.check(GL_NOW, direct=adapter)
            assert not route.called and watch.due(GL_NOW)
            assert await adapter.global_announcements()
            await watch.check(GL_NOW, direct=adapter)
            assert watch.state.checked_at == GL_NOW and len(watch.state.entries) == 1
            prepare_collection([adapter, PGRAdapter(client, None, GL_NOW)])
            with pytest.raises(httpx.HTTPStatusError):
                await adapter.global_announcements()
            await watch.check(GL_NOW + timedelta(minutes=15), direct=adapter)
            assert watch.state.issue == "限流退避"
            assert route.call_count == len(mock.calls) == 2


@pytest.mark.parametrize("next_post", ["none", "stale_then_revised", "unchanged"])
async def test_force_refresh_retracts_an_older_watch_preview_before_its_next_poll(
    tmp_path, monkeypatch, next_post,
):
    from src.adapters.pgr import PGRAdapter

    now = GLOBAL_START - timedelta(minutes=9 if next_post == "none" else 35)
    monkeypatch.setattr("src.service.now_cn", lambda: now)
    monkeypatch.setattr("src.service.MANUAL_PATH", tmp_path / "none.json")
    monkeypatch.setattr("src.service.discover_adapters", lambda: [ArknightsAdapter, PGRAdapter])

    async def collect(adapter):
        if adapter.game_id != "arknights":
            return adapter.game_id, ScrapeResult(codes=[], maintenance=[])
        for method in (
            "fetch_codes", "_fetch_cn_maintenance", "_fetch_meta_maintenance",
            "_fetch_global_maintenance", "_fetch_global_reposts",
        ):
            setattr(adapter, method, AsyncMock(return_value=[]))
        return await run_adapter(adapter)

    def restart():
        svc = RadarService(tmp_path, fetch_mode="direct")
        svc.global_watch = FlashWatch(tmp_path / "global.json", server="global")
        return svc

    monkeypatch.setattr("src.service.run_adapter", collect)
    store = SubscriptionStore(tmp_path, clock=lambda: now)
    store.subscribe_targets("group", {"arknights": ["global"]})
    with respx.mock() as mock:
        feed = mock.get(GLOBAL_FEED + ",pgr").respond(json=social(now))
        svc = restart()
        data, _ = await svc.get_data()
        assert data.games["arknights"].maintenance and not scheduler.plan(store, data, now)
        now += timedelta(minutes=5)
        assert not svc.global_watch.due(now)
        feed.respond(json=social(now, "Dear Doctor, maintenance is cancelled."))
        data, _ = await svc.get_data(force_refresh=True)
        assert not data.games["arknights"].maintenance
        if next_post != "none":
            # A delayed edit can precede the cancellation. Ignore that copy, but
            # allow a genuine post-cancellation revision with the very same text.
            assert not scheduler.plan(store, data, now)
            short = mock.get(GLOBAL_FEED)
            changed = next_post == "stale_then_revised"
            body = GL_WINDOW.replace("22:10", "22:30") if changed else GL_WINDOW
            for tick, observed in ((20, 32), (5, 5)):
                now = GLOBAL_START - timedelta(minutes=tick)
                short.respond(json=social(GLOBAL_START - timedelta(minutes=observed), body))
                svc = restart()
                assert svc.global_watch.due(now)
                await svc.global_watch.check(now)
                data, _ = await svc.local_data()
                expected = changed and tick == 5
                assert bool(data.games["arknights"].maintenance) is expected
                assert bool(scheduler.plan(store, data, now)) is expected
            assert short.call_count == 2
        now = GLOBAL_START
        local, _ = await restart().local_data()
        if next_post == "stale_then_revised":
            revised, = local.games["arknights"].maintenance
            assert revised.end_time == GLOBAL_START + timedelta(minutes=30)
        else:
            assert not local.games["arknights"].maintenance
            assert not scheduler.plan(SubscriptionStore(tmp_path), local, now)
        assert feed.call_count == 2


async def test_cancelled_preview_cannot_remove_another_server_or_newer_public_evidence(tmp_path):
    watch = FlashWatch(tmp_path / "global.json", server="global")
    later = GL_NOW + timedelta(minutes=15)
    with respx.mock() as mock:
        mock.get(GLOBAL_FEED).mock(side_effect=[
            httpx.Response(200, json=social()),
            httpx.Response(200, json=social(later, "Dear Doctor, maintenance is cancelled.")),
        ])
        await watch.check(GL_NOW)
        published = watch.overlay(snapshot(), GL_NOW)
        await watch.check(later)
    row, = published.games["arknights"].maintenance
    assert not watch.overlay(published, later).games["arknights"].maintenance
    other = row.model_copy(update={"server": "cn"})
    revision = row.model_copy(update={"updated_at": later + timedelta(minutes=1)})
    published.games["arknights"].maintenance = [other, revision]
    restored = FlashWatch(watch.path, server="global")
    assert restored.overlay(published, later + timedelta(minutes=5)) is published
    assert not FlashWatch(watch.path).overlay(snapshot(), GL_NOW).games["arknights"].maintenance


@pytest.fixture
async def global_announcement():
    """Use the normal collection path with only the international social source available."""
    async with httpx.AsyncClient() as client:
        adapter = ArknightsAdapter(client, None, GL_NOW)
        for name in (
            "fetch_codes", "_fetch_cn_maintenance", "_fetch_meta_maintenance",
            "_fetch_global_maintenance", "_fetch_global_reposts",
        ):
            setattr(adapter, name, AsyncMock(return_value=[]))

        with respx.mock() as mock:
            route = mock.get(GLOBAL_FEED).respond(json=social())
            gid, result = await run_adapter(adapter)
            history = merge(None, {gid: result}, ManualOverride(), [ArknightsAdapter], GL_NOW)
            yield adapter, route, history


async def test_same_post_cancellation_retracts_only_its_live_window_from_public_data(
    global_announcement,
):
    adapter, route, history = global_announcement
    gid = adapter.game_id
    later = GL_NOW + timedelta(minutes=15)
    cancelled = "Dear Doctor, maintenance has been cancelled."
    row, = history.games[gid].maintenance
    cn = row.model_copy(update={"server": "cn"})
    other = row.model_copy(update={
        "source_url": "https://www.arknights.global/news/123",
        "start_time": row.start_time - timedelta(hours=1),
    })
    history.games[gid].maintenance.extend([cn, other])
    adapter.now = later
    route.respond(json=social(later, cancelled))
    _, result = await run_adapter(adapter)
    assert GLOBAL_URL in adapter.cancelled_posts
    withdrawn = merge(
        history, {gid: result}, ManualOverride(), [ArknightsAdapter], later,
    )
    assert withdrawn.games[gid].maintenance == [cn, other]
    visible = merge(withdrawn, {}, ManualOverride(), [ArknightsAdapter], GLOBAL_START)
    assert all(
        m.source_url != GLOBAL_URL or m.server != "global"
        for m in visible.games[gid].maintenance
    )

    # The same post can have multiple windows in the historical snapshot.
    # Only a cancellation naming a specific one can resolve that ambiguity.
    multiple = history.model_copy(deep=True)
    second = row.model_copy(update={
        "start_time": row.start_time + timedelta(hours=1),
        "end_time": row.end_time + timedelta(hours=1),
    })
    multiple.games[gid].maintenance.append(second)
    same = merge(multiple, {gid: result}, ManualOverride(), [ArknightsAdapter], later)
    assert row in same.games[gid].maintenance and second in same.games[gid].maintenance
    route.respond(json=social(later, GL_WINDOW + " Maintenance is canceled."))
    _, specific = await run_adapter(adapter)
    one = merge(multiple, {gid: specific}, ManualOverride(), [ArknightsAdapter], later)
    assert one.games[gid].maintenance == [second, cn, other]


@pytest.mark.parametrize("withdrawn", [True, False])
async def test_older_social_feed_cannot_restore_a_cancelled_or_revised_window(
    global_announcement, withdrawn,
):
    adapter, route, history = global_announcement
    gid = adapter.game_id

    async def update(data, when, feed):
        adapter.now = when
        route.respond(json=feed)
        _, result = await run_adapter(adapter)
        merged = merge(data, {gid: result}, ManualOverride(), [ArknightsAdapter], when)
        return RadarData.model_validate_json(merged.model_dump_json())

    later = GL_NOW + timedelta(minutes=15)
    revised = GL_WINDOW.replace("22:10", "22:20")
    body = "Dear Doctor, maintenance has been cancelled." if withdrawn else revised
    changed = await update(history, later, social(later, body))
    assert [m.end_time for m in changed.games[gid].maintenance] == (
        [] if withdrawn else [GLOBAL_START + timedelta(minutes=20)]
    )
    assert await update(changed, later + timedelta(minutes=15), social()) == changed
    # A fresh observation after the withdrawal can supply a new announcement.
    now = later + timedelta(minutes=30)
    current = await update(changed, now, social(now, GL_WINDOW.replace("22:10", "22:30")))
    (row,) = current.games[gid].maintenance
    assert row.end_time == GLOBAL_START + timedelta(minutes=30)


@pytest.mark.parametrize("mode", ["plugin", "cli"])
async def test_repeated_cancellation_advances_only_the_post_clock_across_restarts(
    global_announcement, monkeypatch, tmp_path, mode,
):
    adapter, route, _ = global_announcement
    gid = adapter.game_id
    for module in ("src.main", "src.service"):
        monkeypatch.setattr(module + ".MANUAL_PATH", tmp_path / "none.json")
        monkeypatch.setattr(module + ".now_cn", lambda: adapter.now)
        monkeypatch.setattr(module + ".discover_adapters", lambda: [ArknightsAdapter])
    monkeypatch.setattr(cli, "load_dotenv", lambda: None)
    monkeypatch.setattr(cli.LLMParser, "from_env", lambda: None)
    legacy, full = tmp_path / "latest.json", tmp_path / "latest_v2.json"

    async def update(check, stamp, body, *, dry=False):
        adapter.now = GL_NOW + timedelta(minutes=check)
        route.respond(json=social(GL_NOW + timedelta(minutes=stamp), body))
        result = await run_adapter(adapter)
        for module in ("src.main", "src.service"):
            monkeypatch.setattr(module + ".run_adapter", AsyncMock(return_value=result))
        if mode == "plugin":
            radar = RadarService(tmp_path, fetch_mode="direct")
            data, source = await radar.get_data(force_refresh=True)
            assert source == "direct"
            return data
        assert await cli.run_radar(
            output_path=legacy, full_out=full, no_readme=True, dry_run=dry,
        ) == 0
        assert legacy.read_bytes() == full.read_bytes()
        return RadarData.model_validate_json(full.read_bytes())

    cancel = "Dear Doctor, maintenance has been cancelled."
    revision = GL_WINDOW.replace("22:10", "22:20")
    assert (await update(0, 0, GL_WINDOW)).games[gid].maintenance
    withdrawn = await update(15, 15, cancel)
    assert not withdrawn.games[gid].maintenance
    assert await update(30, 30, cancel) == withdrawn
    if mode == "cli":
        before = {p: p.read_bytes() for p in tmp_path.iterdir()}
        assert await update(31, 31, revision, dry=True) == withdrawn
        assert {p: p.read_bytes() for p in tmp_path.iterdir()} == before
    assert await update(45, 20, revision) == withdrawn
    newer = await update(60, 60, revision)
    (restored,) = newer.games[gid].maintenance
    assert restored.end_time == GLOBAL_START + timedelta(minutes=20)
    assert await update(65, 50, cancel) == newer


async def test_independent_snapshot_change_does_not_block_first_observation(global_announcement):
    adapter, route, _ = global_announcement
    history = RadarData(
        generated_at=GL_NOW + timedelta(minutes=1),
        games={"arknights": GameData(name=adapter.display_name)},
    )
    adapter.now = GL_NOW + timedelta(minutes=5)
    route.respond(json=social())
    gid, fresh = await run_adapter(adapter)
    observations = MaintenanceHistory()
    data = merge(
        history, {gid: fresh}, ManualOverride(), [ArknightsAdapter], adapter.now,
        maintenance_history=observations,
    )
    assert [row.start_time for row in data.games[gid].maintenance] == [GLOBAL_START]
    assert observations.seen == {GLOBAL_URL: GL_NOW}
    observations.prune(GL_NOW + timedelta(days=31))
    assert not observations.seen


async def test_cancellation_compares_feed_times_instead_of_local_request_times(global_announcement):
    adapter, route, history = global_announcement
    gid = adapter.game_id
    row, = history.games[gid].maintenance
    later = GL_NOW + timedelta(minutes=15)
    cancelled = "Dear Doctor, maintenance has been cancelled."
    # A stale copy of the cancellation cannot displace a newer published edit.
    revision = row.model_copy(update={
        "end_time": row.end_time + timedelta(minutes=5),
        "updated_at": later + timedelta(minutes=1),
    })
    newer = history.model_copy(deep=True)
    newer.games[gid].maintenance = [revision]
    now = later + timedelta(minutes=2)
    adapter.now = now
    route.respond(json=social(later, cancelled))
    _, stale = await run_adapter(adapter)
    kept = merge(newer, {gid: stale}, ManualOverride(), [ArknightsAdapter], now)
    assert kept.games[gid].maintenance == [revision]
    live = merge(kept, {}, ManualOverride(), [ArknightsAdapter], GLOBAL_START)
    assert live.generated_at == GLOBAL_START
    assert live.games[gid].maintenance[0].status == "ongoing"
    assert live.games[gid].maintenance[0].updated_at == revision.updated_at

    # The feed was collected before the cancellation, even though this
    # machine did not read either of them until after that edit.
    route.respond(json=social())
    _, late = await run_adapter(adapter)
    initial = merge(None, {gid: late}, ManualOverride(), [ArknightsAdapter], now)
    assert initial.games[gid].maintenance[0].updated_at == GL_NOW
    final = merge(initial, {gid: stale}, ManualOverride(), [ArknightsAdapter], now)
    assert not final.games[gid].maintenance


async def test_partial_or_ambiguous_post_cannot_repeat_a_withdrawal(global_announcement):
    adapter, route, history = global_announcement
    gid = adapter.game_id
    row, = history.games[gid].maintenance
    now = GL_NOW + timedelta(minutes=15)
    adapter.now = now
    cancelled = "Dear Doctor, maintenance has been cancelled."
    route.respond(json=social(now, cancelled))
    _, result = await run_adapter(adapter)
    assert result.cancelled_maintenance
    # Reusing an adapter cannot carry a withdrawal into an inconclusive round.
    for response in (
        httpx.Response(503),
        httpx.Response(200, json=social(now, "Dear Doctor, the event is over.")),
        httpx.Response(200, json=social(now, "Dear Doctor, maintenance is not cancelled.")),
        httpx.Response(200, json=social(now, "Dear Doctor, if maintenance is cancelled.")),
        httpx.Response(200, json=social(
            now, "Dear Doctor, maintenance ends. Event cancelled.",
        )),
        httpx.Response(200, json=social(
            now, cancelled, id=GLOBAL_ID[:-1] + "2", url=GLOBAL_URL[:-1] + "2",
        )),
    ):
        route.mock(return_value=response)
        _, partial = await run_adapter(adapter)
        kept = merge(history, {gid: partial}, ManualOverride(), [ArknightsAdapter], now)
        assert row in kept.games[gid].maintenance


@pytest.mark.parametrize(("edit", "withdrawn"), [
    ("the server maintenance scheduled for December 23, 2026 has been cancelled.", True),
    ("we have cancelled the scheduled server maintenance.", True),
    ("the December 23 maintenance is canceled.", True),
    ("the December 24 maintenance is cancelled.", False),
    ("the 12/25 maintenance is cancelled.", False),
    ("the server maintenance has NOT been cancelled.", False),
    ("server maintenance is cancelled if the update fails.", False),
    ("we have cancelled the planned maintenance unless the update works.", False),
    ("is server maintenance cancelled?", False),
])
async def test_same_post_requires_explicit_cancellation_on_the_server_day(
    global_announcement, tmp_path, edit, withdrawn,
):
    adapter, route, history = global_announcement
    now = GL_NOW + timedelta(minutes=15)
    adapter.now = now
    route.respond(json=social(now, "Dear Doctor, " + edit))
    gid, result = await run_adapter(adapter)
    current = merge(history, {gid: result}, ManualOverride(), [ArknightsAdapter], now)
    # December 23 at UTC-7 is already December 24 in Beijing.
    assert bool(current.games[gid].maintenance) is not withdrawn
    watch = FlashWatch(tmp_path / "cold.json", server="global")
    await watch.check(now)
    restored = FlashWatch(watch.path, server="global")
    assert restored.overlay(history, now).games[gid].maintenance == current.games[gid].maintenance


@pytest.mark.parametrize("withdrawn", [True, False])
async def test_global_watch_rejects_intermediate_draft_after_a_repeated_edit(tmp_path, withdrawn):
    watch = FlashWatch(tmp_path / "en.json", server="global")
    original = "Dear Doctor, maintenance is cancelled." if withdrawn else GL_WINDOW
    with respx.mock() as mock:
        route = mock.get(GLOBAL_FEED)
        for minutes, feed_at, body in (
            (0, 0, GL_WINDOW),
            (15, 15, original),
            (30, 30, original),
            (45, 20, GL_WINDOW.replace("22:10", "22:20")),
        ):
            route.respond(json=social(GL_NOW + timedelta(minutes=feed_at), body))
            await watch.check(GL_NOW + timedelta(minutes=minutes))
            watch = FlashWatch(watch.path, server="global")
    entry = watch.state.entries[GLOBAL_ID]
    assert entry.withdrawn is withdrawn
    if withdrawn:
        assert entry.withdrawn_at == GL_NOW + timedelta(minutes=30)
    else:
        assert entry.detected_at == GL_NOW
        assert entry.window.updated_at == GL_NOW
        assert entry.window.end_time == GLOBAL_START + timedelta(minutes=10)


@pytest.mark.parametrize(("warm", "age"), [(True, 2), (False, 2), (True, 49), (False, 49)])
async def test_cancelled_global_watch_cannot_reappear_on_local_status_tick(
    tmp_path, monkeypatch, warm, age,
):
    now = GL_NOW
    monkeypatch.setattr("src.service.now_cn", lambda: now)
    monkeypatch.setattr("src.service.MANUAL_PATH", tmp_path / "no_shipped.json")
    watch = FlashWatch(tmp_path / "en.json", server="global")
    with respx.mock() as mock:
        published_at = (GLOBAL_START - timedelta(hours=age)).isoformat()
        route = mock.get(GLOBAL_FEED).respond(json=social(publishedAt=published_at))
        await watch.check(now)
        published = watch.overlay(snapshot(), now)
        published.generated_at = now
        request = AsyncMock(return_value=published.model_dump(mode="json"))
        monkeypatch.setattr("src.service.request_json", request)
        radar = RadarService(tmp_path)
        subs = SubscriptionStore(tmp_path, clock=lambda: now)
        subs.subscribe_targets("group", {"arknights": ["global"]})
        data, _ = await radar.get_data()
        assert not scheduler.plan(subs, data, now)
        if not warm:
            # A remote announcement can predate the first local watch check.
            watch = FlashWatch(tmp_path / "cold.json", server="global")
        now += timedelta(minutes=15)
        route.respond(json=social(
            now, "Dear Doctor, maintenance is cancelled.", publishedAt=published_at,
        ))
        await watch.check(now)
        radar.global_watch = FlashWatch(watch.path, server="global")
        # The mirror can still replay a different, older draft of that post.
        now += timedelta(minutes=15)
        route.respond(json=social(
            GL_NOW, GL_WINDOW.replace("22:10", "22:20"), publishedAt=published_at,
        ))
        await radar.global_watch.check(now)
        assert radar.global_watch.state.entries[GLOBAL_ID].withdrawn
        for now in (GLOBAL_START - timedelta(minutes=1), GLOBAL_START):
            data, _ = await radar.local_data()
            assert not data.games["arknights"].maintenance
            assert not scheduler.plan(subs, data, now)
        assert request.await_count == 1 and route.call_count == 3

        if age == 49:
            # The accepted cancellation must also survive cache cleanup after
            # the original post leaves the two-day intake window.
            route.respond(json=social(now, "Dear Doctor, event details.", publishedAt=published_at))
            await radar.global_watch.check(now)
            restored = FlashWatch(watch.path, server="global")
            assert not restored.overlay(published, now).games["arknights"].maintenance
            return

        # A fresh explicit revision is permitted, unlike a change of local status.
        route.respond(json=social(now, GL_WINDOW.replace("22:10", "22:30")))
        await radar.global_watch.check(now)
        data, _ = await radar.local_data()
        revised, = data.games["arknights"].maintenance
        assert revised.end_time == GLOBAL_START + timedelta(minutes=30)
        job, = scheduler.plan(subs, data, now)
        assert job.topic == "maintenance" and "13:30" in job.payload.maintenance_text
        assert not scheduler.plan(subs, data, now)
