"""Offline checks for bulletin windows, per-source failures and cached diagnostics."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest
import respx

from src.adapters import arknights as ak
from src.adapters import blue_archive as ba
from src.adapters import endfield, nikke
from src.adapters._taptap import official_posts
from src.config import CN_TZ

NOW = datetime(2026, 12, 22, 12, tzinfo=CN_TZ)
FIXTURES = Path(__file__).parent / "fixtures"


async def test_nexon_special_board_denial_does_not_discard_successful_indexes() -> None:
    with respx.mock() as mock:
        for bid, posts in (
            (3217, [{"threadId": 101, "title": "Maintenance Notice"}]),
            (3218, [{"threadId": 102, "title": "Holiday Coupon"}]),
            (3219, []),
        ):
            mock.get(ba.NEXON_BOARD_URL.format(board_id=bid)).respond(json={"threads": posts})
        denied = mock.get(ba.NEXON_BOARD_URL.format(board_id=3028)).respond(403)
        for tid, text in (
            (101, "<p>1. Time: 12/24 3:00 AM - 5:00 AM (UTC)</p>"),
            (102, "<p>Coupon Code: CHRISTMAS26</p>"),
        ):
            mock.get(ba.NEXON_THREAD_URL.format(thread_id=tid)).respond(json={"content": text})
        async with httpx.AsyncClient() as client:
            adapter = ba.BlueArchiveAdapter(client, None, NOW)
            [code] = await adapter._fetch_en_codes()
            assert code.code == "CHRISTMAS26"
            assert adapter.source_issues == {"global/Nexon-3028"}
            adapter.source_issues.clear()
            [notice] = await adapter._fetch_en_maintenance()
            assert notice.start_time == NOW.replace(day=24, hour=11)
            assert not adapter.source_issues
        assert denied.call_count == 1 and len(mock.calls) == 6


async def test_jp_maintenance_uses_its_own_window_and_skips_broken_rows() -> None:
    pages = [
        ba._Thread("メンテナンス中止", "a", NOW, "実施時間 2026年12月21日 11:00 - 17:00"),
        ba._Thread("メンテナンス", "b", NOW, "イベント 2026年12月22日 11:00 - 12:00"),
        ba._Thread("メンテナンス", "c", NOW, "実施時間 2026年12月22日 11:00 - 2027年1月1日 12:00"),
        ba._Thread(
            "メンテナンス", "d", NOW, "実施時間 2026年12月22日 11:00 - 2026年12月22日 10:00"
        ),
        ba._Thread(
            "メンテナンス",
            "e",
            NOW,
            "<p>イベント 2026年12月22日 11:00 - 12:00</p>"
            "<p>実施時間 2026年12月23日 11:00 - 17:00</p>",
        ),
    ]
    block = {"StartDate": "2026-12-24T11:00:00", "EndDate": "2026-12-24T14:00:00"}
    row = {
        "typeId": 3,
        "id": 15,
        "summary": "メンテナンス",
        "content": pages[-1].html,
        "publishTime": int(NOW.timestamp() * 1000),
    }
    with respx.mock() as mock:
        mock.get(ba.BA_JP_WEB_NEWS_URL).respond(
            json={"data": {"rows": [dict(row, id=12, publishTime="bad"), row]}}
        )
        async with httpx.AsyncClient() as client:
            adapter = ba.BlueArchiveAdapter(client, None, NOW)
            adapter._jp_cache = ({"Maintenance": block}, pages)
            notices = await adapter._fetch_jp_maintenance()
            assert [(n.source_url, n.start_time.day) for n in notices] == [
                ("e", 23),
                (ba.BA_JP_NOTICE_INDEX_URL, 24),
            ]
            [web] = await adapter._fetch_jp_web_maintenance()
            assert web.start_time == NOW.replace(day=23, hour=10)
            assert "global/日服公告日期" in adapter.source_issues


@pytest.mark.parametrize(
    "title,body",
    [
        ("Update Notes", "Event: December 20, 2026, 11:00 - 13:00 (UTC-7)"),
        ("Update Notes", "Date: December 20, 2026, 11:00 - 13:00 (UTC-7)"),
        ("Update Notes", "No maintenance. Date: December 20, 2026, 11:00 - 13:00 (UTC-7)"),
        ("Hotfix Patch Notes", "Maintenance time: December 20, 2026, 11:00 - 13:00 (UTC-7)"),
        ("Maintenance Notice", "Maintenance time: 12/20 01:00 - 01/03 05:00 (UTC)"),
        ("Maintenance Notice", "Maintenance time: 12/20 01:00 - 12/19 16:00 (UTC)"),
    ],
)
async def test_english_update_notes_are_not_always_maintenance(title: str, body: str) -> None:
    async with httpx.AsyncClient() as client:
        arknights = ak.ArknightsAdapter(client, None, NOW)
        arknights._global_rows_cache = [{"title": title, "content": body}]
        assert await arknights._fetch_global_maintenance() == []
        n = nikke.NikkeAdapter(client, None, NOW)
        n._news_cache = [(title, "https://nikke.gg/test/", body)]
        assert await n._fetch_global_maintenance() == []


async def test_nikke_long_patch_notes_prioritize_the_named_outage_over_event_dates() -> None:
    text = (
        "Date: December 24, 2026, 05:00 - 06:00 (UTC+9)\n"
        + "Feature summary. " * 400
        + "\nExpected maintenance duration: December 3, 2026, 11:00:00 – 18:00:00 (UTC+9)"
    )
    async with httpx.AsyncClient() as client:
        adapter = nikke.NikkeAdapter(client, None, NOW)
        adapter._news_cache = [("December 3 Patch Notes", "https://nikke.gg/test/", text)]
        [result] = await adapter._fetch_global_maintenance()
    assert result.start_time == NOW.replace(day=3, hour=10)
    assert result.end_time == NOW.replace(day=3, hour=17)


async def test_ak_publication_age_and_cached_issues(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODE_TTL_DAYS", "14")
    old = int((NOW - timedelta(days=30)).timestamp())
    row = {"cid": "111", "displayTime": old, "title": "兑换码公告"}
    with respx.mock() as mock:
        mock.get(ak.AK_CN_NEWS_URL).mock(
            side_effect=[
                httpx.Response(200, json={"data": {"list": [row]}}),
                httpx.Response(200, json={"error": True}),
                httpx.Response(200, json={"data": {"list": []}}),
            ]
        )
        mock.get(ak.AK_CN_DETAIL_URL.format(cid="111")).respond(text="<p>兑换码：OLDAKCN26</p>")
        async with httpx.AsyncClient() as client:
            adapter = ak.ArknightsAdapter(client, None, NOW)
            assert await adapter._fetch_cn_codes() == []
            assert "cn/ACTIVITY" in adapter.source_issues
            adapter.source_issues.clear()
            await adapter._fetch_cn_maintenance()
            assert "cn/ACTIVITY" in adapter.source_issues
            adapter._global_rows_cache = [
                {"title": "Redeem Code", "publishTime": old * 1000, "content": "Code: OLDGLOBAL26"}
            ]
            assert await adapter._fetch_global_codes() == []


async def test_nikke_abbreviated_last_check_and_cached_partial_news() -> None:
    table = (FIXTURES / "nikke_cd_keys.html").read_text(encoding="utf-8")
    page = "".join(
        f'<h2 class="entry-title"><a href="https://nikke.gg/{i}/">Patch Notes</a></h2>'
        for i in [1, 2]
    )
    with respx.mock() as mock:
        mock.get(nikke.NIKKE_GG_CODES_URL).respond(text="<p>Last checked: Dec 20, 2026</p>" + table)
        mock.get(nikke.NIKKE_GG_NEWS_URL).respond(text=page)
        mock.get("https://nikke.gg/1/").respond(404)
        mock.get("https://nikke.gg/2/").respond(text="Maintenance time: 12/24 08:00 - 11:00")
        async with httpx.AsyncClient() as client:
            adapter = nikke.NikkeAdapter(client, None, NOW)
            codes, _ = await adapter._fetch_nikke_gg_codes()
            assert any(c.code == "NIKKE2026LIVE" for c in codes)
            await adapter._fetch_news_codes()
            adapter.source_issues.clear()
            assert len(await adapter._fetch_global_maintenance()) == 1
            assert "global/Nikke.gg-detail" in adapter.source_issues


async def test_taptap_player_posts_do_not_consume_official_quota() -> None:
    app = "https://www.taptap.cn/app/737341"
    base = "https://www.taptap.cn/moment/"
    with respx.mock() as mock:
        mock.get(app + "/topic").respond(
            text='<a href="/moment/1">活动更新公告</a><a href="/moment/2">活动更新公告</a>'
        )
        for pid, role in [(1, "Person"), (2, "Organization")]:
            payload = {
                "url": base + str(pid),
                "headline": "活动更新公告",
                "author": {"@type": role, "url": app},
                "datePublished": "2026-12-20T08:00:00+08:00",
                "text": "本次无需停服维护。活动时间：2026/12/21 01:00 - 2027/01/04 02:00",
            }
            mock.get(base + str(pid)).respond(
                text='<script data-hid="moment-ld-json">' + json.dumps(payload) + "</script>"
            )
        async with httpx.AsyncClient() as client:
            posts = official_posts(client, "737341", "a=1", re.compile("活动"), limit=1)
            assert [post[2] async for post in posts] == [base + "2"]
            assert await nikke.NikkeAdapter(client, None, NOW)._fetch_cn_maintenance() == []


async def test_endfield_empty_first_page_survives_failure_on_second() -> None:
    with respx.mock() as mock:
        route = mock.get("https://www.taptap.cn/app/232326/topic").mock(
            side_effect=[
                httpx.Response(200, text='<a href="/moment/1">普通信息</a>'),
                httpx.Response(403),
            ]
        )
        async with httpx.AsyncClient() as client:
            adapter = endfield.EndfieldAdapter(client, None, NOW)
            assert await adapter._get_tap_articles() == []
            adapter.source_issues.clear()
            assert await adapter._get_tap_articles() == []
            assert adapter.source_issues == {"cn/TapTap"}
            assert route.call_count == 2
