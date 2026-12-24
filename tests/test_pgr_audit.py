from __future__ import annotations

import json
from datetime import datetime

import httpx
import pytest
import respx

from src.adapters.pgr import PGR_GLOBAL_CDN, PGR_POCKETTACTICS_CODES_URL, PGRAdapter
from src.config import CN_TZ

_NOW = datetime(2026, 12, 20, 12, tzinfo=CN_TZ)
_APP = "https://www.taptap.cn/app/130651"
_TAP = f"{_APP}/topic?type=official"
_MENU = f"{PGR_GLOBAL_CDN}/ArticleMenu.json"


def _row(aid, title, published="2026-12-15"):
    return {"articleId": aid, "articleTitle": title, "startTime": f"{published} 18:00:00"}


def _article(mock, aid, content, game="G167"):
    return mock.get(f"{PGR_GLOBAL_CDN}/article/{aid}.json").respond(
        json={"articleId": aid, "articleContent": content, "gameId": game}
    )


def _post(mock, pid, body, published="2026-12-15", official=True):
    url = f"https://www.taptap.cn/moment/{pid}"
    post = {
        "headline": "周年前瞻直播 - 战双帕弥什",
        "url": url,
        "text": body,
        "datePublished": f"{published}T19:00:00+08:00",
        "author": {"@type": "Organization" if official else "Person", "url": _APP},
    }
    mock.get(url).respond(text=f'<script data-hid="moment-ld-json">{json.dumps(post)}</script>')


async def test_pgr_global_menu_is_reused_only_within_one_adapter_instance() -> None:
    async with httpx.AsyncClient() as client, respx.mock() as mock:
        menu = mock.get(_MENU).respond(json=[_row(1, "Fan Art")])
        adapter = PGRAdapter(client, None, _NOW)
        await adapter._global_articles(maintenance=False)
        await adapter._global_articles(maintenance=True)
        assert menu.call_count == 1
        await PGRAdapter(client, None, _NOW)._global_articles(maintenance=False)
        assert menu.call_count == 2


async def test_pgr_maintenance_g167_sorted_utc_and_partial_failures() -> None:
    with respx.mock() as mock:
        mock.get(_MENU).respond(
            json=[
                _row(1, "Maintenance", "2025-02-01"),
                _row(2, "Update Note - without downtime"),
                _row(3, "Maintenance Notice", "2026-12-10"),
                _row(4, "Update Notes", "2026-12-16"),
                _row(5, "VERSION UPDATE NOTE"),
            ]
        )
        _article(mock, 3, "No server maintenance. 2026/12/14 03:00 – 06:00 (UTC)")
        _article(mock, 4, "Maintenance 2026/12/14 01:00 – 09:00 (UTC)", game="G144")
        _article(
            mock,
            5,
            """
            <p>We will be performing server maintenance for the version update on
            2026/12/16, 23:00 – 2026/12/17, <s>04:00</s> 05:00 (UTC).</p>
            <p>Claim the following compensation via mail:</p><p>Black Card x600, Cog x100,000</p>
            <p>Event Period 2026/12/17 06:00 – 2027/01/10 05:00 (UTC)</p>""",
        )
        async with httpx.AsyncClient() as client:
            adapter = PGRAdapter(client, None, _NOW)
            notices, ok, error = await adapter._fetch_extra_maintenance()
        assert ok == 1 and error is None
        assert "global/G167详情" in adapter.source_issues
        assert len(mock.calls) == 4
    [notice] = notices
    assert notice.server == "global"
    assert notice.start_time == datetime(2026, 12, 17, 7, tzinfo=CN_TZ)
    assert notice.end_time == datetime(2026, 12, 17, 13, tzinfo=CN_TZ)
    assert not notice.end_time_estimated
    assert notice.compensation == "Black Card x600, Cog x100,000"


async def test_pgr_cn_official_coupon_expiry_no_invite_or_region_leakage() -> None:
    # Synthetic publisher response to exercise the two historical values and an invitation.
    # The archived post with these codes was written by a player.
    with respx.mock() as mock:
        mock.get(_TAP).respond(
            text="".join(f'<a href="/moment/{i}">周年前瞻直播</a>' for i in range(1, 5))
        )
        _post(
            mock,
            1,
            "【限时礼包码】\nHAPPY7BIRTHDAY\nGRAYRAVEN1205\n"
            "兑换码有效期至2026年12月16日 23:59\n回归邀请码：\nHG01234567",
        )
        _post(mock, 2, "台服专属兑换码：OTHERREGION")
        _post(mock, 3, "兑换码：PLAYERPOST", official=False)
        _post(mock, 4, "兑换码：OLDPOST123", published="2026-11-30")
        mock.get(_MENU).respond(json=[])
        mock.get(PGR_POCKETTACTICS_CODES_URL).respond(
            text="""
            <meta property="article:modified_time" content="2022-01-14T00:00:00Z">
            <p><strong>Active codes:</strong></p>
            <ul><li><strong>OLDGLOBAL</strong> - 100 black cards</li></ul>"""
        )
        async with httpx.AsyncClient() as client:
            adapter = PGRAdapter(client, None, _NOW)
            [existing] = await adapter.build_codes_from_text(
                title="国服兑换码",
                text="兑换码：OTHERLIVE",
                source_url="https://pns.kurogames.com/news/1",
            )
            codes, ok, error = await adapter._fetch_extra_codes([existing])
    assert ok == 2 and isinstance(error, ValueError)
    assert not adapter.get_succeeded_authoritative_code_scopes()
    assert {c.code for c in codes if "往期" in c.tags} == {"OLDPOST123"}
    codes = [c for c in codes if "往期" not in c.tags]
    assert {c.code for c in codes} == {"HAPPY7BIRTHDAY", "GRAYRAVEN1205"}
    assert all(c.server == "cn" and c.status == "expired" for c in codes)
    assert {c.expire_at for c in codes} == {datetime(2026, 12, 16, 23, 59, tzinfo=CN_TZ)}


async def test_pgr_day_only_deadline_cannot_reactivate_and_live_bonus_is_kept() -> None:
    with respx.mock() as mock:
        mock.get(_TAP).respond(text='<a href="/moment/1">兑换码</a><a href="/moment/2">福利码</a>')
        _post(mock, 1, "（截止12月16号）周年庆兑换码：\nCLOSED1234\n回归邀请码：\nHG01234567")
        _post(mock, 2, "福利码：LIVECN1234\n回归组队码：\nHG01234567")
        mock.get(_MENU).respond(json=[])
        mock.get(PGR_POCKETTACTICS_CODES_URL).respond(403)
        async with httpx.AsyncClient() as client:
            adapter = PGRAdapter(client, None, _NOW)
            codes, ok, error = await adapter._fetch_extra_codes([])
        assert ok == 2 and isinstance(error, httpx.HTTPStatusError)
        assert [(c.code, c.server) for c in codes] == [("LIVECN1234", "cn")]


async def test_pgr_global_coupon_expiry_region_and_freshness() -> None:
    with respx.mock() as mock:
        mock.get(_TAP).respond(text='<a href="/moment/1">玩法介绍</a>')
        mock.get(_MENU).respond(
            json=[
                _row(1, "Livestream", "2026-11-25"),
                _row(2, "Coupon Code"),
                _row(3, "Gift code"),
            ]
        )
        _article(mock, 1, "<p>Gift code: STALEPOST</p>")
        _article(
            mock, 2, "<p>Coupon code: GLOBAL2026</p><p>Valid until 2026/12/26, 18:59 (UTC)</p>"
        )
        _article(mock, 3, "<p>Only for the Taiwan server</p><p>Gift code: TWONLYGIFT</p>")
        mock.get(PGR_POCKETTACTICS_CODES_URL).respond(
            text="""
            <h2>Active codes</h2><ul>
            <li><strong>GR777</strong> - only available on Taiwan server</li>
            <li><strong>PTGLOBAL</strong> - 100 Black Cards</li>
            </ul><p><strong>Expired codes:</strong></p><ul><li>ENDGLOBAL</li></ul>"""
        )
        async with httpx.AsyncClient() as client:
            adapter = PGRAdapter(client, None, _NOW)
            codes, ok, error = await adapter._fetch_extra_codes([])
    assert ok == 3 and error is None
    assert {c.code for c in codes if "往期" in c.tags} == {"STALEPOST"}
    codes = [c for c in codes if "往期" not in c.tags]
    assert {c.code for c in codes} == {"GLOBAL2026", "PTGLOBAL"}
    assert {c.server for c in codes} == {"global"}
    assert codes[0].expire_at == datetime(2026, 12, 27, 2, 59, tzinfo=CN_TZ)
    assert adapter.get_succeeded_authoritative_code_scopes() == {
        (PGR_POCKETTACTICS_CODES_URL, "global")
    }


@pytest.mark.parametrize("status", [200, 403])
async def test_pgr_bad_global_detail_does_not_count_as_success(status: int) -> None:
    with respx.mock() as mock:
        menu = mock.get(_MENU).respond(json=[_row(1, "Maintenance Notice"), _row(2, "Maintenance")])
        mock.get(f"{PGR_GLOBAL_CDN}/article/1.json").respond(status, json={"error": "blocked"})
        if status == 200:
            _article(mock, 2, "")
        async with httpx.AsyncClient() as client:
            adapter = PGRAdapter(client, None, _NOW)
            notices, ok, error = await adapter._fetch_extra_maintenance()
            assert not notices and not ok and isinstance(error, ValueError)
            if status == 403:
                with pytest.raises(ValueError):
                    await adapter._global_articles(maintenance=False)
                assert len(mock.calls) == 2
        assert menu.call_count == 1
