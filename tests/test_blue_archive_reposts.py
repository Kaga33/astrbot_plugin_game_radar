"""The public news mirror and the English feed must agree before a fallback."""

from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
import respx

from src.adapters import _gachafeed
from src.adapters import blue_archive as ba
from src.config import CN_TZ
from src.merger import merge, run_adapter
from src.models import ManualOverride

NOW = datetime(2026, 12, 31, 16, tzinfo=CN_TZ)
END = NOW.replace(hour=22, minute=59)
POST = ba.NEXON_WEB_URL.format(board_id=3028, thread_id=456)
RSS = (Path(__file__).parent / "fixtures/blue_archive_news.xml").read_text(encoding="utf-8")
FEED = _gachafeed.URL + "bluearchive"


def payload():
    return {
        "generatedAt": NOW.isoformat(),
        "games": {"bluearchive": {
            "news": [{
                "id": "nexon:456", "source": "site-news", "game": "bluearchive",
                "title": "Winter & Snow Special Coupon Notice!", "url": POST,
                "publishedAt": "2026-12-25T01:00:00Z",
            }],
            "codes": [{
                "game": "bluearchive", "code": "WINTERGIFT26", "status": "active",
                "reports": 0, "sources": ["nexon-forum"], "rewards": "Pyroxene ×300",
                "firstSeenAt": "2026-12-25T01:04:43Z", "expiresAt": "2026-12-31T14:59:00Z",
            }],
        }},
    }


async def collect(*, data=None, xml=RSS, now=NOW, blocked=403, rss_status=200, partial=True):
    with respx.mock(assert_all_called=False) as mock:
        feed = mock.get(FEED).respond(json=data or payload())
        forum = mock.get(ba.NEXON_BOARD_URL.format(board_id=3217)).respond(blocked)
        backup = mock.get(ba.BA_POCKETTACTICS_CODES_URL).respond(403)
        rss = mock.get(ba.BA_GG_FEED).respond(rss_status, text=xml)
        async with httpx.AsyncClient() as client:
            adapter = ba.BlueArchiveAdapter(client, None, now)
            adapter._fetch_cn_codes = AsyncMock(return_value=[]) if partial else AsyncMock(
                side_effect=TimeoutError()
            )
            adapter._fetch_jp_codes = AsyncMock(side_effect=TimeoutError())
            adapter.fetch_maintenance = AsyncMock(return_value=[])
            _, result = await run_adapter(adapter)
        assert feed.call_count == forum.call_count == backup.call_count == 1
        assert len(mock.calls) == 3 + rss.call_count
        return result, rss.call_count


@pytest.mark.parametrize("blocked", [403, 429])
async def test_repost_requires_restricted_forum_and_unavailable_backup(blocked):
    result, reads = await collect(blocked=blocked, partial=False)
    assert reads == 1
    row, = result.codes
    assert (row.code, row.server, row.rewards) == ("WINTERGIFT26", "global", "Pyroxene x300")
    assert row.source_url == POST and "转载" in row.source_title and row.expire_at == END
    assert not (result.authoritative_code_scopes or result.listed_codes or result.official_issues)
    assert "global/Nexon-3217" in result.code_issues and "pockettactics_codes" in result.code_issues
    batch = {"blue_archive": result}
    first = merge(None, batch, ManualOverride(), [ba.BlueArchiveAdapter], NOW)
    history = first.model_copy(deep=True)
    old = history.games["blue_archive"].codes[0]
    old.source_title = "First party"
    old.expire_at = END - timedelta(hours=1)
    merged = merge(history, batch, ManualOverride(), [ba.BlueArchiveAdapter], NOW)
    assert merged.games["blue_archive"].codes[0].source_title == "First party"
    assert merged.games["blue_archive"].codes[0].expire_at == END - timedelta(hours=1)


@pytest.mark.parametrize("old,new", [
    ("BlueArchive.gg", "Another Feed"), ("en-US", "ja-JP"), ("news-source-top", "comment"),
    ("thread=456", "thread=789"), ("bluearchive-en/", "bluearchive-jp/"),
    ("Winter &amp;amp; Snow", "Another"), ("Blue Archive", "Reader"),
    ("25 Dec 2026", "24 Dec 2026"), ("25 Dec 2026", "29 Dec 2026"),
    ("Event Details", "JP server only"), ("Event Details", "Not available in global"),
    ("Event Details", "For Asia server only"), ("Event Details", "Only for the Japanese version"),
    ("Event Details", "Only for North American players"),
    ("Event Details", "Coupon redemption has ended"),
    ("Event Details", "This coupon will not work on the global server"),
    ("Event Details", "Only for players who pre-registered"),
    ("WINTERGIFT26", '<span style="text-decoration:line-through">WINTERGIFT26</span>'),
    ("Event Details", "Single-use"), ("Event Details", "Coupon cancelled"),
    ("WINTERGIFT26", "OTHERCODE"), ("WINTERGIFT26", "<s>WINTERGIFT26</s>"),
    ("x300", "x600"), ("Event Period", "Mail Period"), ("1:00 AM", "2:00 AM"),
    ("until <b>12/31", "until <b>12/30"), ("(UTC)", "(UTC+9)"),
    ("Redeem the coupon", "Read the mail"), ("<rss ", "<!DOCTYPE rss><rss "),
    ("Redeem the coupon", "You cannot redeem the coupon"),
    ("</rss>", "</bad>"),
])
async def test_reject_unverified_copies(old, new):
    result, reads = await collect(xml=RSS.replace(old, new))
    assert reads == 1 and result.codes == []


@pytest.mark.parametrize("section,edit", [
    ("news", {"withdrawn": True}), ("news", {"publishedAt": "2026-12-25T01:01:00Z"}),
    ("news", {"title": "Coupon cancelled"}), ("news", {"url": POST.replace("en/", "jp/")}),
    ("news", {"status": "withdrawn"}), ("news", {"isDeleted": True}),
    ("codes", {"expiresAt": "2026-12-31T14:59:01Z"}), ("codes", {"status": "expired"}),
    ("codes", {"firstSeenAt": "2026-12-28T05:00:00Z"}), ("codes", {"reports": 1}),
    ("codes", {"sources": ["manual"]}), ("codes", {"rewards": "Pyroxene ×10"}),
    ("codes", {"expiredReason": "reports"}), ("codes", {"game": "pgr"}),
    ("codes", {"server": "jp"}), ("codes", {"isDeleted": True}),
    ("news", {"region": "KR"}), ("codes", {"regions": ["Asia"]}),
])
async def test_reject_inconsistent_or_inactive_feed(section, edit):
    data = payload()
    data["games"]["bluearchive"][section][0].update(edit)
    result, _ = await collect(data=data)
    assert result.codes == []


async def test_missing_evidence_is_not_empty_success_or_authority(monkeypatch):
    data = payload()
    listing = data["games"]["bluearchive"]["codes"]
    listing.append(listing[0] | {"status": "expired"})
    result, _ = await collect(data=data, partial=False)
    assert result.codes is None
    for mode in (403, 429, 302):
        result, reads = await collect(rss_status=mode)
        assert reads == 1 and not result.codes and "global/BlueArchive.gg" in result.code_issues
    result, reads = await collect(now=END)
    assert not reads and not result.codes
    monkeypatch.setattr(ba, "_RSS_LIMIT", 100)
    result, reads = await collect(partial=False)
    assert reads == 1 and result.codes is None


@pytest.mark.parametrize("missing", ["forum", "backup", "stale_feed"])
async def test_do_not_probe_news_without_a_verified_gap(missing):
    data = payload()
    if missing == "stale_feed":
        data["generatedAt"] = (NOW - timedelta(days=2)).isoformat()
    with respx.mock() as mock:
        mock.get(FEED).respond(json=data)
        async with httpx.AsyncClient() as client:
            adapter = ba.BlueArchiveAdapter(client, None, NOW)
            adapter._fetch_cn_codes = AsyncMock(return_value=[])
            adapter._fetch_jp_codes = AsyncMock(return_value=[])
            adapter._fetch_en_codes = AsyncMock(
                return_value=[], side_effect=None if missing == "forum" else TimeoutError(),
            )
            adapter._fetch_pockettactics_codes = AsyncMock(
                return_value=[], side_effect=None if missing == "backup" else TimeoutError(),
            )
            assert await adapter.fetch_codes() == []
            assert len(mock.calls) == 1


@pytest.mark.parametrize("deleted", [True, False])
async def test_later_403_does_not_revive_a_rejected_original(deleted):
    data = payload()
    post = {
        "threadId": 456, "createDate": int(NOW.replace(day=25, hour=9).timestamp()),
        "title": data["games"]["bluearchive"]["news"][0]["title"], "isDelete": deleted,
    }
    with respx.mock(assert_all_called=False) as mock:
        mock.get(FEED).respond(json=data)
        for board in ba.NEXON_BOARDS:
            rows = [post, post | {"threadId": 457, "isDelete": False}] if board == 3028 else []
            mock.get(ba.NEXON_BOARD_URL.format(board_id=board)).respond(json={"threads": rows})
        rejected = mock.get(ba.NEXON_THREAD_URL.format(thread_id=456)).respond(404)
        blocked = mock.get(ba.NEXON_THREAD_URL.format(thread_id=457)).respond(403)
        mock.get(ba.BA_POCKETTACTICS_CODES_URL).respond(403)
        mock.get(ba.BA_GG_FEED).respond(text=RSS)
        async with httpx.AsyncClient() as client:
            adapter = ba.BlueArchiveAdapter(client, None, NOW)
            adapter._fetch_cn_codes = AsyncMock(return_value=[])
            adapter._fetch_jp_codes = AsyncMock(return_value=[])
            assert not await adapter.fetch_codes()
            assert rejected.call_count == int(not deleted) and blocked.call_count == 1


def merged(history, result):
    return merge(history, {"blue_archive": result}, ManualOverride(), [ba.BlueArchiveAdapter], NOW)


@pytest.mark.parametrize("section,edit", [
    ("news", {"withdrawn": True}), ("codes", {"isDeleted": True}),
    ("codes", {"status": "expired", "expiredReason": "invalid"}),
])
async def test_explicit_withdrawal_only_closes_the_same_mirrored_issue(section, edit):
    initial, _ = await collect()
    history = merged(None, initial)
    data = payload()
    data["games"]["bluearchive"][section][0].update(edit)
    revoked, _ = await collect(data=data, partial=False)
    assert not revoked.codes and len(revoked.withdrawn_reposts) == 1
    closed = merged(history, revoked)
    assert closed.games["blue_archive"].codes[0].status == "expired"
    assert merged(closed, initial).games["blue_archive"].codes[0].status == "expired"
    for changes in (
        {"server": "cn"}, {"code": "OTHERGIFT"}, {"source_title": "Original"},
        {"source_url": POST + "9"}, {"expire_at": END + timedelta(hours=1)},
    ):
        other = history.model_copy(deep=True)
        game = other.games["blue_archive"]
        game.codes[0] = game.codes[0].model_copy(update=changes)
        assert merged(other, revoked).games["blue_archive"].codes[0].status == "active"


async def test_repost_missing_never_closes_history_or_reopens_archive():
    initial, _ = await collect()
    history = merged(None, initial)
    missing = payload()
    missing["games"]["bluearchive"]["codes"] = []
    for incomplete, _ in [await collect(data=missing), await collect(rss_status=403)]:
        assert merged(history, incomplete).games["blue_archive"].codes[0].status == "active"
    original = history.games["blue_archive"].codes[0]
    original.status = "expired"
    original.tags = ["已归档"]
    original.source_title = "Original"
    original.expire_at = None
    saved = merged(history, initial).games["blue_archive"].codes[0]
    assert saved.status == "expired" and saved.expire_at is None and "已归档" in saved.tags
