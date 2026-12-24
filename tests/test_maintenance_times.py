"""Offline maintenance-window samples for Blue Archive JP and NIKKE CN."""

from __future__ import annotations

from datetime import datetime, timedelta

import httpx
import pytest
import respx

from src.adapters import blue_archive as ba
from src.adapters import nikke
from src.config import CN_TZ

NOW = datetime(2026, 12, 30, 12, tzinfo=CN_TZ)


@pytest.mark.parametrize(
    "window",
    [
        "2026年12月24日(木) 22:00 ～ 12月25日(金) 04:00",
        "2026年12月24日（木）22：00 〜 2026年12月25日（金）04：00",
        "2026年12月24日 22:00 - 04:00",
    ],
)
def test_jp_overnight_keeps_jst_until_both_dates_are_resolved(window):
    assert ba._parse_jp_maintenance_range(window) == (
        NOW.replace(day=24, hour=21),
        NOW.replace(day=25, hour=3),
    )


@pytest.mark.parametrize(
    "end",
    [
        "12月24日 04:00",  # explicit same day, not an overnight shorthand
        "12月23日 23:00",
        "12月25日 22:01",
        "12月32日 04:00",
        "12月25日 04:60",
        "2027年12月25日 04:00",
    ],
)
def test_jp_invalid_explicit_dates_never_roll_forward(end):
    assert ba._parse_jp_maintenance_range(f"2026年12月24日 22:00 ～ {end}") == (None, None)


def test_jp_does_not_borrow_an_event_date_after_an_empty_heading():
    text = "実施時間：未定。イベント開催期間：2026年12月24日 22:00 ～ 12月25日 04:00"
    assert ba._parse_jp_maintenance_range(text) == (None, None)


async def _jp_sources(html, *, index_data=None):
    row = {
        "typeId": 3, "id": 12, "summary": "メンテナンス", "content": html,
        "publishTime": int(NOW.timestamp() * 1000),
    }
    with respx.mock() as mock:
        mock.get(ba.BA_JP_WEB_NEWS_URL).respond(json={"data": {"rows": [row]}})
        async with httpx.AsyncClient() as client:
            adapter = ba.BlueArchiveAdapter(client, None, NOW)
            adapter._jp_cache = (index_data or {}, [ba._Thread(row["summary"], "index", NOW, html)])
            return await adapter._fetch_jp_maintenance(), await adapter._fetch_jp_web_maintenance()


async def test_jp_index_and_web_use_the_same_new_year_window():
    [index], [web] = await _jp_sources(
        "<p>イベント 2026年12月30日 12:00 ～ 15:00</p>"
        "<p>実施時間</p><p>2026年12月31日（木）23:00 ～ 1月1日（金）00:30</p>"
    )
    for item in (index, web):
        assert item.region_key == "global:jp"
        assert item.start_time == NOW.replace(day=31, hour=22)
        assert item.end_time == NOW.replace(day=31, hour=23, minute=30)


@pytest.mark.parametrize("heading", ["イベント実施時間", "キャンペーンの実施時間", "実施時間"])
async def test_jp_prefers_named_maintenance_over_an_earlier_window(heading):
    [index], [web] = await _jp_sources(
        f"{heading}：2026年12月31日（木）23:00 ～ 1月1日（金）00:30。"
        "メンテナンス実施時間：2026年12月31日 10:00 - 17:00"
    )
    for item in (index, web):
        assert item.start_time == NOW.replace(day=31, hour=9)
        assert item.end_time == NOW.replace(day=31, hour=16)


@pytest.mark.parametrize(
    "notice",
    [
        "イベント実施時間：",
        "メンテナンス実施時間：未定。イベント実施時間：",
        "メンテナンスを伴わない更新。実施時間：",
        "メンテナンス中止。実施時間：",
    ],
)
async def test_jp_no_outage_in_index_and_web(notice):
    assert await _jp_sources(notice + "2026年12月31日 10:00 - 17:00") == ([], [])


async def test_jp_cancellation_also_suppresses_its_matching_index_block():
    block = {"StartDate": "2026-12-31T10:00:00", "EndDate": "2026-12-31T17:00:00"}
    assert await _jp_sources(
        "メンテナンス中止。実施時間：2026年12月31日 10:00 - 17:00",
        index_data={"Maintenance": block},
    ) == ([], [])


async def _nikke_post(monkeypatch, text):
    async def posts(*args, **kwargs):
        yield "临时维护公告", text, "https://example.invalid/post", NOW

    monkeypatch.setattr(nikke, "official_posts", posts)
    async with httpx.AsyncClient() as client:
        return await nikke.NikkeAdapter(client, None, NOW)._fetch_cn_maintenance()


@pytest.mark.parametrize(
    "window,start,end",
    [
        ("凌晨12点至3点", 0, 3),
        ("上午6点至9点", 6, 9),
        ("上午11点至下午2点", 11, 14),
        ("上午11:00至1:00", 11, 13),
        ("中午11点至1点", 11, 13),
        ("中午12点到2点", 12, 14),
        ("正午12点至下午1点", 12, 13),
        ("（周四） 下午 2 点 ～ 晚上 7 点", 14, 19),
        ("下午2点至5点", 14, 17),
        ("下午2:00至5:00", 14, 17),
        ("晚上7点至10点", 19, 22),
        ("晚上7:00至10:00", 19, 22),
        ("下午5点至晚上8点", 17, 20),
        ("晚上10点至12点", 22, 24),
        ("晚上10点至午夜12点", 22, 24),
        ("晚上10点至2点", 22, 26),
        ("晚上10点至次日凌晨2点", 22, 26),
        ("晚上12点至次日凌晨2点", 24, 26),
        ("23点至1月1日凌晨2点", 23, 26),
        ("23点至2点", 23, 26),
        ("14:00至17:00", 14, 17),
    ],
)
async def test_nikke_cn_point_hours_preserve_date_period_and_compensation(
    monkeypatch, window, start, end
):
    [info] = await _nikke_post(
        monkeypatch, f"预计维护时间：12月31日{window}。发放珠宝*300作为停服补偿。"
    )
    midnight = NOW.replace(day=31, hour=0)
    assert info.server == "cn" and info.status == "upcoming"
    assert info.start_time == midnight + timedelta(hours=start)
    assert info.end_time == midnight + timedelta(hours=end)
    assert not info.end_time_estimated and info.compensation == "珠宝*300"


@pytest.mark.parametrize(
    "body",
    [
        "不停服更新，12月31日下午2点至5点。",
        "停服更新结束。活动时间：12月31日下午2点至5点。",
        "停服更新结束。活动时间：北京时间12月31日下午2点至5点。",
        "停服维护时间待定。活动将于12月31日下午2点至5点开放。",
        "停服维护时间待定。预下载将于北京时间12月31日14:00至17:00开放。",
        "停服维护时间待定。领取时间：北京时间12月31日14:00。",
        "停服维护已完成，补偿领取时间：12月31日晚上7点至10点。",
        "临时停服更新另行公告，活动开启时间：12月31日下午2点至3点。",
        "停服维护已结束，补偿领取截止时间：12月31日下午3点至7点。",
        "停服维护时间待定。领奖时间：12月31日19:00至23:00。",
        "停服更新另行通知。预下载时间为12月31日13点至15点。",
        "预计维护时间：12月31日下午2点至5点半。",
        "预计维护时间：12月31日中午12点至12点。",
        "预计维护时间：12月31日14点至26点。",
        "预计维护时间：12月31日晚上10点至12月31日凌晨2点。",
        "预计维护时间：12月31日14点至次日17点。",
    ],
)
async def test_nikke_cn_does_not_invent_an_outage(monkeypatch, body):
    assert await _nikke_post(monkeypatch, body) == []


@pytest.mark.parametrize(
    "body",
    [
        "活动时间：12月30日13点至17点。停服更新，12月31日下午2点至5点。"
        "补偿领取时间：12月31日18:00至23:00。",
        "活动时间：北京时间12月30日下午2点至5点。停服维护时间：12月31日下午2点至5点。",
        "活动时间：\n北京时间12月30日13:00至17:00。"
        "将于北京时间12月31日下午2点至5点进行停服维护。",
        "本次活动更新将于北京时间12月31日下午2点至5点进行停服维护。",
        "12月30日 12:00-19:00。预计维护时间：北京时间12月31日14:00-17:00。",
    ],
)
async def test_nikke_cn_picks_outage_instead_of_neighbouring_activity(monkeypatch, body):
    [info] = await _nikke_post(monkeypatch, body)
    assert info.start_time == NOW.replace(day=31, hour=14)
    assert info.end_time == NOW.replace(day=31, hour=17)


async def test_nikke_cn_period_with_minutes_and_seconds(monkeypatch):
    [info] = await _nikke_post(
        monkeypatch, "停服维护时间：2026/12/31 下午2:15:30至5:40:15。"
    )
    assert info.start_time == NOW.replace(day=31, hour=14, minute=15, second=30)
    assert info.end_time == NOW.replace(day=31, hour=17, minute=40, second=15)
