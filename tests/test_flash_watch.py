from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
import respx
from test_astrbot_plugin import _collect, _install_astrbot_stubs, _load_plugin_as_package

from src.adapters.arknights import AK_CN_DETAIL_URL, AK_CN_NEWS_URL
from src.config import CN_TZ
from src.flash_watch import FlashWatch
from src.models import GameData, RadarData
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
