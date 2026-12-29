import asyncio
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
import respx

from src.adapters import _gachafeed as gf
from src.adapters import blue_archive as ba
from src.adapters import pgr
from src.adapters.arknights import ArknightsAdapter
from src.adapters.genshin import GenshinAdapter
from src.adapters.nikke import NikkeAdapter
from src.config import CN_TZ
from src.merger import ScrapeResult, merge
from src.models import ManualOverride

NOW = datetime(2026, 12, 24, 11, 10, tzinfo=CN_TZ)
POSTED = NOW.replace(minute=0)
ID = "2100000000000000001"
AK_WINDOW = (
    "Dear Doctor, please note that we plan to perform the following server maintenance "
    "on December 23, 2026, 22:00-22:10 (UTC-7)."
)


def social(game, account, text):
    return {
        "id": ID, "url": f"https://x.com/{account}/status/{ID}",
        "game": game, "publishedAt": POSTED.isoformat(), "title": text,
    }


def listing(game, code, **kwargs):
    return {
        "game": game, "code": code, "status": "active", "firstSeenAt": POSTED.isoformat(),
        "sources": ["x-codes"], "reports": 0, **kwargs,
    }


def payload():
    return {"generatedAt": NOW.isoformat(), "games": {
        "genshin": {
            "codes": [listing("genshin", "GIFT2026", rewards="Mora ×10,000")],
            "x": [social("genshin", "GenshinImpact", "Redemption Code: Gift2026")],
        },
        "nikke": {
            "codes": [listing("nikke", "NEWGIFT", expiresAt="2027-01-27T14:59:00Z")],
            "x": [social("nikke", "NIKKE_en", (
                "🎁 Redemption Codes\n1. NEWGIFT\n2. OTHERGIFT\n\n"
                "📅 Redemption Period\nUntil 27 Jan, 2027, at 23:59 (UTC+9)"
            ))],
        },
        "arknights": {"x": [social("arknights", "ArknightsEN", AK_WINDOW)]},
        "pgr": {"x": [social("pgr", "PGR_GLOBAL", "A new event")], "codes": []},
        "bluearchive": {"news": [{
            "source": "site-news", "game": "bluearchive", "id": "nexon:123",
            "title": "Special Coupon Notice!", "publishedAt": POSTED.isoformat(),
            "url": ba.NEXON_WEB_URL.format(board_id=3028, thread_id=123),
        }]},
    }}


async def test_collect_once_validate_each_repost_and_keep_the_original_post_time():
    with respx.mock() as mock:
        route = mock.get(gf.URL + "arknights,bluearchive,genshin,nikke,pgr").respond(json=payload())
        async with httpx.AsyncClient() as client:
            gi, n, ak, blue, pg = [
                cls(client, None, NOW) for cls in (
                    GenshinAdapter, NikkeAdapter, ArknightsAdapter,
                    ba.BlueArchiveAdapter, pgr.PGRAdapter,
                )
            ]
            gf.share_feed([gi, n, ak, blue, pg])
            gi_codes, gifts, windows, coupons, feed = await asyncio.gather(
                gi._global_supplement(), n._livestream_codes(), ak.global_announcements(),
                blue._coupon_index(), gf.read_feed(pg),
            )
            assert not pgr._verified_global_codes(feed, NOW)
            assert route.call_count == len(mock.calls) == 1
    code, = gi_codes
    assert code.first_seen_at == POSTED and code.code == "GIFT2026" and not code.expire_at
    assert code.server == "global" and code.source_url == f"https://x.com/GenshinImpact/status/{ID}"
    gift, = gifts
    assert gift.code == "NEWGIFT"
    assert gift.expire_at == datetime(2027, 1, 27, 22, 59, tzinfo=CN_TZ)
    (window, published), = windows
    assert published == POSTED and window.start_time - published == timedelta(hours=2)
    assert window.end_time - window.start_time == timedelta(minutes=10)
    assert coupons == [(3028, 123, "Special Coupon Notice!", POSTED)]
    assert not any(a.get_succeeded_authoritative_code_scopes() for a in (gi, n, ak, blue, pg))
    # Re-reading the social listing alone must not renew an undated giveaway.
    batch = {"genshin": ScrapeResult(codes=[code])}
    saved = merge(None, batch, ManualOverride(), [GenshinAdapter], NOW)
    later = merge(saved, batch, ManualOverride(), [GenshinAdapter], NOW + timedelta(days=15))
    assert later.games["genshin"].codes[0].status == "expired"


async def test_cross_game_batch_failure_is_limited_to_one_request_and_one_info(monkeypatch):
    logs = []
    monkeypatch.setattr(gf.logger, "info", lambda *args: logs.append(args))
    with respx.mock() as mock:
        route = mock.get(gf.URL + "genshin,nikke").respond(403)
        async with httpx.AsyncClient() as client:
            adapters = [GenshinAdapter(client, None, NOW), NikkeAdapter(client, None, NOW)]
            gf.share_feed(adapters)
            for instance in adapters:
                with pytest.raises(httpx.HTTPStatusError) as err:
                    await gf.read_feed(instance)
                gf.note_failure(instance, err.value)
                assert "global/GachaFeed" in instance.source_issues
        assert route.call_count == 1 and len(logs) == 1


@pytest.mark.parametrize("edit", [
    {"game": "hsr"}, {"id": "1"}, {"url": f"https://x.com/GenshinImpact/status/{ID}?extra"},
    {"url": f"https://x.com/OtherAccount/status/{ID}"},
    {"publishedAt": "2026-12-24T13:00:00+08:00"}, {"publishedAt": "2026-12-24T11:00:00"},
    {"title": ""}, {"publishedAt": "2026-10-01T11:00:00+08:00"},
])
def test_wrong_identity_date_and_missing_text_do_not_count_as_posts(edit):
    data = payload()
    data["games"]["genshin"]["x"][0].update(edit)
    with pytest.raises(ValueError):
        list(gf.candidates(data, "genshin", NOW))
    # A bad section in a valid response does not poison another game.
    assert len(list(gf.candidates(data, "nikke", NOW))) == 1


@pytest.mark.parametrize("stamp", [None, "2026-10-01T11:00:00Z", "2026-12-29T03:00:00Z"])
def test_only_recent_feeds_can_contribute_codes(stamp):
    with pytest.raises(ValueError):
        gf.game_feed({**payload(), "generatedAt": stamp}, "genshin", NOW)


@pytest.mark.parametrize(("text", "edit"), [
    ("Redemption Code: Gift2026extra", {}), ("My code: GIFT2026", {}),
    ("Redemption Code: GIFT2026\nJP only", {}), ("Redemption Code: GIFT2026\nExpired", {}),
    ("Redemption Code: GIFT2026\nExpires tomorrow", {}),
    ("Redemption Code: GIFT2026\nOne per account", {}),
    ("Redemption Code: GIFT2026", {"expiresAt": "2026-12-28T00:00:00Z"}),
    ("Redemption Code: GIFT2026", {"sources": ["x-fan"]}),
    ("Redemption Code: GIFT2026", {"reports": 1}),
    ("Redemption Code: GIFT2026", {"firstSeenAt": "2026-12-20T01:00:00Z"}),
    ("Redemption Code: GIFT2026", {"game": "nikke"}),
])
async def test_social_post_alone_cannot_confirm_an_undated_code(text, edit):
    data = payload()
    data["games"]["genshin"]["x"][0]["title"] = text
    data["games"]["genshin"]["codes"][0].update(edit)
    with respx.mock() as mock:
        mock.get(gf.URL + "genshin").respond(json=data)
        async with httpx.AsyncClient() as client:
            assert not await GenshinAdapter(client, None, NOW)._global_supplement()


@pytest.mark.parametrize(("old", "new"), [
    ("23:59", "22:59"), ("UTC+9", "UTC+8"), ("27 Jan", "31 Feb"), ("NEWGIFT", "NEWGIFT2"),
    ("Redemption Period", "Event Period"), ("Redemption Codes", "Event Items"),
])
async def test_mismatched_giveaways_are_not_confirmation(old, new):
    data = payload()
    post = data["games"]["nikke"]["x"][0]
    post["title"] = post["title"].replace(old, new)
    with respx.mock() as mock:
        mock.get(gf.URL + "nikke").respond(json=data)
        async with httpx.AsyncClient() as client:
            assert not await NikkeAdapter(client, None, NOW)._livestream_codes()


def nexon_detail():
    return {
        "boardId": "3028", "threadId": "123", "communityId": "314", "isDelete": False,
        "title": "Special Coupon Notice!", "createDate": int(POSTED.timestamp()),
        "content": (
            "<table><tr><td>Coupon Code</td></tr><tr><td>WINTERGIFT</td></tr></table>"
            "<p>You can redeem the coupon until 12/28 (Mon) 2:59 PM (UTC).</p>"
        ),
    }


async def test_secondary_index_recovers_only_the_matching_first_party_coupon():
    data = payload()
    data["games"]["bluearchive"]["codes"] = [{"code": "UNVERIFIED", "status": "active"}]
    with respx.mock() as mock:
        mock.get(gf.URL + "bluearchive").respond(json=data)
        for board in ba.NEXON_BOARDS:
            mock.get(ba.NEXON_BOARD_URL.format(board_id=board)).respond(json={"threads": []})
        route = mock.get(ba.NEXON_THREAD_URL.format(thread_id=123)).respond(json=nexon_detail())
        async with httpx.AsyncClient() as client:
            adapter = ba.BlueArchiveAdapter(client, None, NOW)
            adapter._fetch_cn_codes = AsyncMock(return_value=[])
            adapter._fetch_jp_codes = AsyncMock(return_value=[])
            adapter._fetch_pockettactics_codes = AsyncMock(return_value=[])
            code, = await adapter.fetch_codes()
            adapter._fetch_pockettactics_codes.assert_not_awaited()
            assert not adapter.get_succeeded_authoritative_code_scopes()
            assert not adapter.source_issues and route.call_count == 1
            assert code.code == "WINTERGIFT" and code.server == "global"
            assert code.source_url == ba.NEXON_WEB_URL.format(board_id=3028, thread_id=123)
            assert code.expire_at == NOW.replace(day=28, hour=22, minute=59)


@pytest.mark.parametrize("edit", [
    {"title": "Other Coupon Notice"}, {"communityId": "1"}, {"boardId": "3217"},
    {"createDate": 0}, {"createDate": int(NOW.timestamp())}, {"isDelete": True},
    {"content": ""}, {"threadId": "999"},
])
async def test_secondary_index_requires_original_creation_date_and_identity(edit):
    with respx.mock() as mock:
        mock.get(gf.URL + "bluearchive").respond(json=payload())
        mock.get(ba.NEXON_THREAD_URL.format(thread_id=123)).respond(json=nexon_detail() | edit)
        async with httpx.AsyncClient() as client:
            adapter = ba.BlueArchiveAdapter(client, None, NOW)
            adapter._coupon_rows = await adapter._coupon_index()
            adapter._get_en_index = AsyncMock(return_value=[])
            with pytest.raises(ValueError):
                await adapter._fetch_en_codes()


@pytest.mark.parametrize("status", [403, 429])
async def test_reposts_do_not_trigger_detail_requests_when_nexon_is_restricted(status):
    with respx.mock() as mock:
        mock.get(gf.URL + "bluearchive").respond(json=payload())
        mock.get(ba.NEXON_BOARD_URL.format(board_id=3217)).respond(status)
        async with httpx.AsyncClient() as client:
            adapter = ba.BlueArchiveAdapter(client, None, NOW)
            adapter._coupon_rows = await adapter._coupon_index()
            with pytest.raises(httpx.HTTPStatusError):
                await adapter._fetch_en_codes()
        assert len(mock.calls) == 2


async def test_pgr_uses_pocket_tactics_only_as_a_backup(monkeypatch):
    async def no_cn_posts(*args):
        for item in []:
            yield item

    monkeypatch.setattr(pgr, "official_posts", no_cn_posts)
    backup = AsyncMock(return_value=[])
    monkeypatch.setattr(pgr, "fetch_pockettactics_codes", backup)
    with respx.mock() as mock:
        mock.get(gf.URL + "pgr").respond(json=payload())
        async with httpx.AsyncClient() as client:
            adapter = pgr.PGRAdapter(client, None, NOW)
            adapter._global_articles = AsyncMock(return_value=[])
            await adapter._fetch_extra_codes([])
            backup.assert_not_awaited()
            assert not adapter.get_succeeded_authoritative_code_scopes()
            adapter._global_articles = AsyncMock(side_effect=ValueError("offline"))
            await adapter._fetch_extra_codes([])
            backup.assert_awaited_once()


@pytest.mark.parametrize("text", [
    AK_WINDOW.replace("maintenance", "maintenance cancelled"),
    AK_WINDOW.replace("UTC-7", "UTC+9"), AK_WINDOW + " JP server only.",
    AK_WINDOW.replace("Dear Doctor", "Summary"), AK_WINDOW + " " + AK_WINDOW,
    AK_WINDOW.replace("December 23", "November 23"),
    "Dear Doctor, maintenance has ended. " + AK_WINDOW,
])
async def test_social_maintenance_refuses_other_regions_and_ambiguous_or_closed_windows(text):
    data = payload()
    data["games"]["arknights"]["x"][0]["title"] = text
    with respx.mock() as mock:
        mock.get(gf.URL + "arknights").respond(json=data)
        async with httpx.AsyncClient() as client:
            assert not await ArknightsAdapter(client, None, NOW).global_announcements()
