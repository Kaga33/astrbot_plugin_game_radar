from __future__ import annotations

from datetime import datetime, timedelta

import httpx
import pytest
import respx

from src.adapters import blue_archive as ba
from src.config import CN_TZ
from src.merger import ScrapeResult, merge, run_adapter
from src.models import ManualOverride
from src.service import count_active_codes, format_maintenance_message

NOW = datetime(2026, 12, 20, 12, tzinfo=CN_TZ)


def _post(tid: int, title: str, age: int = 1) -> dict:
    return {
        "threadId": tid,
        "title": title,
        "createDate": int((NOW - timedelta(days=age)).timestamp()),
    }


def _board(mock, bid: int, posts: list[dict]):
    return mock.get(ba.NEXON_BOARD_URL.format(board_id=bid)).respond(json={"threads": posts})


def _detail(mock, tid: int, html: str):
    return mock.get(ba.NEXON_THREAD_URL.format(thread_id=tid)).respond(
        json={"threadId": tid, "content": html}
    )


async def test_nexon_separate_maintenance_and_coupon_selection() -> None:
    with respx.mock() as mock:
        _board(
            mock,
            3217,
            [
                _post(101, "12/14 (Mon) Temporary Maintenance", 6),
                _post(102, "12/15 (Tue) Temporary Maintenance", 5),
                *[_post(i, "December Patch Notes") for i in range(1, 10)],
            ],
        )
        events = _board(
            mock,
            3218,
            [
                *[_post(i, "Login Event") for i in range(11, 29)],
                _post(103, "Anniversary Celebration Coupon", 42),
                _post(104, "On-Time Consolation Gifts"),
            ],
        )
        _board(mock, 3219, [])
        _board(mock, 3028, [])
        _detail(
            mock,
            101,
            """
            <p>1. Time: 12/14 (Mon), 3:30 AM ~ <s>5:30 AM</s> 5:20 AM (UTC)</p>
            <p>3. Rewards: Pyroxene <s>x360</s> x240</p>
            <p>Claim: 12/14 (Mon) 6:00 AM ~ 12/21 (Mon) 6:00 AM (UTC)</p>""",
        )
        _detail(
            mock,
            102,
            """
            <p>1. Time: 12/15 (Tue), 6:00 AM ~ 9:00 AM (UTC)</p>
            <p>3. Compensation: 360 Pyroxene, 1 Total Assault Ticket</p>""",
        )
        for i in range(1, 5):
            _detail(mock, i, "<p>Story event: 12/1 3:00 AM – 12/22 4:00 AM (UTC)</p>")
        _detail(
            mock,
            103,
            """
            <p>Event Period</p><p>11/8 After Live Release – 11/24 (Tue) 2:59 PM (UTC)</p>
            <table><tr><td>Anniversary Celebration Coupon Code</td></tr>
            <tr><td>PASTANNIVERSARY</td></tr></table>
            <p>Event Rewards</p>
            <table><tr><td><p>Pyroxene x600</p><p>Beautiful Bouquet x5</p></td></tr></table>
            <p>Coupon Instructions</p>
            <p>Redeem the coupon once per account until 11/24 (Tue) 2:59 PM (UTC).</p>
            <p>Mail is valid for 7 days.</p>""",
        )
        _detail(
            mock,
            104,
            """
            <p>Event Schedule</p><p>- 12/19 (Sat) 9:00 AM – 1/2 (Sat) 1:59 AM (UTC)</p>
            <table><tr><th>Category</th><th>Coupon Code</th><th>Rewards</th></tr>
            <tr><td>First</td><td>WINTERCOUPON</td><td>Pyroxene x600</td></tr>
            <tr><td>Second</td><td>WINTERBONUS</td><td>Gift Box x10</td></tr>
            <tr><td>TW server only</td><td>TAIWAN2026</td><td>Gift Box x30</td></tr>
            <tr><td>Single-use</td><td>PERSONAL2026</td><td>Gift Box x30</td></tr></table>""",
        )
        async with httpx.AsyncClient() as client:
            adapter = ba.BlueArchiveAdapter(client, None, NOW)
            codes = {c.code: c for c in await adapter._fetch_en_codes()}
            notices = await adapter._fetch_en_maintenance()
        assert events.call_count == 1
        assert int(events.calls[0].request.url.params["pageSize"]) >= 20
        assert not adapter.source_issues

    assert set(codes) == {"PASTANNIVERSARY", "WINTERCOUPON", "WINTERBONUS"}
    assert not adapter.official_issues  # The two active coupons share an event schedule.
    assert {c.server for c in codes.values()} == {"global"}
    expired = codes["PASTANNIVERSARY"]
    assert expired.status == "expired"
    assert expired.expire_at == datetime(2026, 11, 24, 22, 59, tzinfo=CN_TZ)
    assert expired.rewards == "Pyroxene x600, Beautiful Bouquet x5"
    for name in ("WINTERCOUPON", "WINTERBONUS"):
        assert codes[name].expire_at == datetime(2027, 1, 2, 9, 59, tzinfo=CN_TZ)
        assert codes[name].status == "active"
    assert codes["WINTERBONUS"].rewards == "Gift Box x10"
    assert [(m.start_time, m.end_time) for m in notices] == [
        (
            datetime(2026, 12, 14, 11, 30, tzinfo=CN_TZ),
            datetime(2026, 12, 14, 13, 20, tzinfo=CN_TZ),
        ),
        (datetime(2026, 12, 15, 14, tzinfo=CN_TZ), datetime(2026, 12, 15, 17, tzinfo=CN_TZ)),
    ]
    assert all(m.server == "global" and not m.end_time_estimated for m in notices)
    assert "x240" in notices[0].compensation and "x360" not in notices[0].compensation
    assert "360 Pyroxene" in notices[1].compensation


async def test_nexon_special_board_expired_surprise_excluded_from_active_codes() -> None:
    with respx.mock() as mock:
        _board(mock, 3217, [_post(11, "Maintenance Notice")])
        _board(mock, 3218, [])
        _board(mock, 3219, [])
        special = _board(
            mock,
            3028,
            [
                *[_post(i, "Soundtrack Release") for i in range(1, 11)],
                _post(12, "Eri's Spooky Halloween Surprise!", 51),
                _post(13, "Surprise! New recruitment notice"),
                _post(14, "Maintenance Notice"),
                _post(15, "Anniversary Coupon", 70),
                dict(_post(16, "Surprise!"), communityId="111"),
            ],
        )
        _detail(mock, 11, "<p>1. Time: 12/22 (Tue), 2:00 AM ~ 6:00 AM (UTC)</p>")
        _detail(
            mock,
            12,
            """
            <p>Event Period</p><p>10/30 (Fri) 1:00 AM – 11/9 (Mon) 2:59 PM (UTC)</p>
            <table><tr><td>Halloween Surprise Special Coupon Code</td></tr>
            <tr><td>MAGICALPUMPKIN</td></tr></table>
            <p>Event Rewards</p><p>Pyroxene x600</p>
            <p>Coupon Instructions</p><p>Redeem the coupon until 11/9 (Mon) 2:59 PM (UTC).</p>
            """,
        )
        async with httpx.AsyncClient() as client:
            adapter = ba.BlueArchiveAdapter(client, None, NOW)
            assert len(await adapter._fetch_en_maintenance()) == 1
            assert not special.called
            [code] = await adapter._fetch_en_codes()
            assert not adapter.source_issues
        assert special.call_count == 1 and len(mock.calls) == 6
    assert code.source_url.endswith("board=3028&thread=12")
    assert code.code == "MAGICALPUMPKIN" and code.rewards == "Pyroxene x600"
    assert code.expire_at == datetime(2026, 11, 9, 22, 59, tzinfo=CN_TZ)
    assert code.status == "expired" and code.server == "global"
    data = merge(
        None,
        {"blue_archive": ScrapeResult(codes=[code])},
        ManualOverride(),
        [ba.BlueArchiveAdapter],
        NOW,
    )
    assert count_active_codes(data, "blue_archive", server="global") == 0


async def test_nexon_special_board_requires_dated_coupon_table_and_matching_region() -> None:
    table = "<table><tr><td>Coupon Code</td></tr><tr><td>WINTERGIFT</td></tr></table>"
    until = "<p>You can redeem the coupon until 12/28 (Mon) 2:59 PM (UTC).</p>"
    with respx.mock() as mock:
        _board(mock, 3217, [])
        _board(mock, 3218, [])
        _board(mock, 3219, [])
        _board(mock, 3028, [_post(i, "Special Coupon") for i in range(1, 7)])
        _detail(mock, 1, "<p>Coupon Code: NONTABLECODE</p>" + until)
        _detail(mock, 2, table.replace("WINTERGIFT", "NODATECODE"))
        _detail(
            mock, 3, "<p>TW server only</p>" + table.replace("WINTERGIFT", "TAIWANONLY") + until
        )
        _detail(mock, 4, "<p>Special Gift! Just log in.</p>" + until)
        _detail(mock, 5, table + until)
        _detail(
            mock,
            6,
            "<p>Not available on Global</p>" + table.replace("WINTERGIFT", "NOINTL") + until,
        )
        async with httpx.AsyncClient() as client:
            adapter = ba.BlueArchiveAdapter(client, None, NOW)
            [code] = await adapter._fetch_en_codes()
    assert code.code == "WINTERGIFT" and code.status == "active" and code.server == "global"
    assert code.expire_at == datetime(2026, 12, 28, 22, 59, tzinfo=CN_TZ)
    assert adapter.official_issues == [(code, NOW - timedelta(days=1))]


async def test_nexon_detail_failure_keeps_other_threads_and_blocks_repeated_403() -> None:
    with respx.mock() as mock:
        _board(mock, 3217, [_post(1, "Maintenance Notice")])
        _board(mock, 3218, [_post(i, "Coupon") for i in range(2, 7)])
        _board(mock, 3219, [])
        _board(mock, 3028, [])
        _detail(mock, 2, "")
        _detail(mock, 3, "<p>Coupon Code: GOODCOUPON</p>")
        mock.get(ba.NEXON_THREAD_URL.format(thread_id=4)).respond(
            json={"boardId": 1122, "content": "<p>Coupon Code: OTHERGAME</p>"}
        )
        denied = mock.get(ba.NEXON_THREAD_URL.format(thread_id=5)).respond(403)
        async with httpx.AsyncClient() as client:
            adapter = ba.BlueArchiveAdapter(client, None, NOW)
            assert [c.code for c in await adapter._fetch_en_codes()] == ["GOODCOUPON"]
            with pytest.raises(httpx.HTTPStatusError):
                await adapter._fetch_en_maintenance()
        assert "global/Nexon-detail" in adapter.source_issues
        assert denied.call_count == 1
        assert len(mock.calls) == 8


async def test_no_revival_from_old_or_restricted_posts() -> None:
    with respx.mock() as mock:
        _board(mock, 3217, [])
        _board(
            mock,
            3218,
            [
                _post(1, "Coupon Code", 45),
                _post(2, "Coupon - JP only"),
                _post(3, "Coupon Event"),
                _post(4, "Outdated Coupon", 270),
            ],
        )
        _board(mock, 3219, [])
        _board(mock, 3028, [])
        _detail(mock, 1, "<p>Redeem code: STALECOUPON</p>")
        _detail(mock, 2, "<p>Redeem code: JPONLY2026</p>")
        _detail(
            mock,
            3,
            """
            <p>Only for the Korea server</p>
            <table><tr><td>Special Coupon Code</td></tr><tr><td>KRONLY2026</td></tr></table>""",
        )
        mock.get(ba.BA_CN_NEWS_LIST_URL).respond(
            json={
                "data": {
                    "rows": [
                        {
                            "id": 1,
                            "title": "不定期不停服更新公告",
                            "content": "维护时间：12月20日 12:00 ~ 15:00",
                        },
                        {
                            "id": 2,
                            "title": "兑换码",
                            "content": "兑换码：OLDCNCODE",
                            "publishTime": int((NOW - timedelta(days=40)).timestamp() * 1000),
                        },
                    ]
                }
            }
        )
        async with httpx.AsyncClient() as client:
            adapter = ba.BlueArchiveAdapter(client, None, NOW)
            assert not await adapter._fetch_en_codes()
            assert not await adapter._fetch_cn_codes()
            assert not await adapter._fetch_cn_maintenance()
            assert not adapter.source_issues


async def test_invalid_200_does_not_mask_all_sources_failing() -> None:
    with respx.mock() as mock:
        for url in (
            ba.BA_CN_NEWS_LIST_URL,
            ba.BA_JP_NOTICE_INDEX_URL,
            ba.BA_POCKETTACTICS_CODES_URL,
            *(ba.NEXON_BOARD_URL.format(board_id=b) for b in ba.NEXON_BOARDS),
        ):
            mock.get(url).respond(json={"error": "unavailable"})
        async with httpx.AsyncClient() as client:
            _, result = await run_adapter(ba.BlueArchiveAdapter(client, None, NOW))
    assert result.codes is None and result.maintenance is None
    assert result.code_issues and result.maintenance_issues


async def test_jp_detail_403_still_uses_index_maintenance_window() -> None:
    url = "https://prod-notice.bluearchiveyostar.com/prod/123/code.html"
    index = {
        "Maintenance": {"StartDate": "2026-12-09T11:00:00", "EndDate": "2026-12-09T17:00:00"},
        "Notices": [{"Title": "お知らせ"} for _ in range(9)],
        "Events": [
            {"Title": "シリアルコード", "Url": url},
            {"Title": "イベント", "Url": url.replace("123", "456")},
        ],
    }
    with respx.mock() as mock:
        mock.get(ba.BA_JP_NOTICE_INDEX_URL).respond(json=index)
        denied = mock.get(url).respond(403)
        async with httpx.AsyncClient() as client:
            adapter = ba.BlueArchiveAdapter(client, None, NOW)
            with pytest.raises(httpx.HTTPStatusError):
                await adapter._fetch_jp_codes()
            adapter.source_issues.clear()
            [notice] = await adapter._fetch_jp_maintenance()
            assert "global/日服详情" in adapter.source_issues
        assert denied.call_count == 1 and len(mock.calls) == 2
    assert notice.server == "global" and notice.title.startswith("[日服]")
    assert notice.start_time == datetime(2026, 12, 9, 10, tzinfo=CN_TZ)
    assert notice.end_time == datetime(2026, 12, 9, 16, tzinfo=CN_TZ)


async def test_jp_archive_restores_cold_history_and_keeps_simultaneous_nexon_window():
    row = {
        "id": 717,
        "typeId": 3,
        "summary": "メンテナンスのお知らせ",
        "publishTime": int(NOW.replace(month=11, day=24).timestamp() * 1000),
        "content": (
            "<p>イベント 2026年11月26日(木) 12:00 ~ 13:00</p>"
            "<p>▼実施時間</p><p>2026年11月25日(水) 11:00 ~ 2026年11月25日(水) 19:00</p>"
        ),
    }
    rows = [row, dict(row, id=718, typeId=2), dict(row, id=719, summary="メンテナンス中止")]
    with respx.mock() as mock:
        mock.get(
            ba.BA_JP_WEB_NEWS_URL, params={"typeId": 3, "pageNum": 16, "pageIndex": 1}
        ).respond(json={"data": {"rows": rows}})
        async with httpx.AsyncClient() as client:
            (jp,) = await ba.BlueArchiveAdapter(client, None, NOW)._fetch_jp_web_maintenance()
    assert jp.start_time == NOW.replace(month=11, day=25, hour=10)
    assert jp.end_time == NOW.replace(month=11, day=25, hour=18)
    assert jp.source_url.endswith("/717")
    intl = jp.model_copy(
        update={"title": "Maintenance Notice", "end_time": jp.end_time - timedelta(hours=1)}
    )
    result = merge(
        None,
        {"blue_archive": ScrapeResult(maintenance=[jp, intl])},
        ManualOverride(),
        [ba.BlueArchiveAdapter],
        NOW,
    )
    assert len(result.games["blue_archive"].maintenance) == 2
    text = format_maintenance_message(result, "blue_archive", server="global")
    assert "[日服]" in text and "[国际服]" in text
