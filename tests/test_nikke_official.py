import json
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
import respx

from src.adapters import _nikke_official as official
from src.adapters.nikke import NIKKE_GG_NEWS_URL, NikkeAdapter
from src.briefing import _public_link, maintenance_history
from src.config import CN_TZ
from src.models import GameData, RadarData

NOW = datetime(2026, 12, 1, 12, tzinfo=CN_TZ)
DETAIL = json.loads((Path(__file__).parent / "fixtures" / "nikke_en_notice.json").read_bytes())
POST = {k: v for k, v in DETAIL.items() if k not in {"content", "language"}}
CONTENT = DETAIL["content"]


def response(**data):
    return {"code": 0, "data": {"result": 0, **data}}


@pytest.mark.parametrize("content", [
    CONTENT, CONTENT.replace(
        "December 3, 2026, 11:00:00 – 18:00:00 (UTC+9)",
        "11:00:00 - 18:00:00, Dec 3, 2026 (UTC +9)",
    ),
])
async def test_official_notice_wins_over_gg_and_uses_public_detail_link(content):
    with respx.mock() as mock:
        listing = mock.post(official.LIST).respond(json=response(info_content=[POST, POST]))
        detail = mock.post(official.DETAIL).respond(json=response(**{**DETAIL, "content": content}))
        async with httpx.AsyncClient() as client:
            instance = NikkeAdapter(client, None, NOW)
            instance._fetch_cn_maintenance = AsyncMock(return_value=[])
            instance._news_cache = [(
                "Patch Notes", "https://nikke.gg/patch/",
                "Maintenance time: December 3, 2026, 12:00 – 14:00 (UTC+9)",
            )]
            item, = await instance.fetch_maintenance()
            assert not instance.source_issues
        assert len(mock.calls) == 2
        assert json.loads(listing.calls.last.request.content)["secondary_label_id"] == 892
        assert listing.calls.last.request.headers["X-Language"] == "en"
        assert json.loads(detail.calls.last.request.content) == {"content_id": POST["content_id"]}
    assert item.status == "upcoming" and item.server == "global" and not item.end_time_estimated
    assert item.start_time == NOW.replace(day=3, hour=10)
    assert item.end_time == NOW.replace(day=3, hour=17)
    assert item.source_url == official.ARTICLE + POST["content_id"]
    item.status = "completed"
    item.source_url += "&key=secret#fragment"
    snapshot = RadarData(
        generated_at=NOW, games={"nikke": GameData(name="妮姬", maintenance=[item])},
    )
    text = maintenance_history(snapshot)
    assert official.ARTICLE + POST["content_id"] in text
    assert "secret" not in text and "fragment" not in text
    assert "content_id" not in _public_link(item.source_url.replace(".com/", ".com.invalid/"))
    assert "content_id" not in _public_link(official.ARTICLE + "not-a-public-id")


@pytest.mark.parametrize("content", [
    CONTENT.replace("Expected maintenance duration:", "Recruitment period:"),
    CONTENT.replace("December 3, 2026", "December 8, 2026"),
    CONTENT.replace("December 3, 2026", "December 3, 2025"),
    CONTENT.replace("11:00:00", "28:00:00"),
    CONTENT.replace("(UTC+9)", ""),
    CONTENT.replace("UTC+9", "UTC-9"),
    CONTENT.replace("Servers will be offline", "No maintenance"),
    "The update &amp; maintenance is over and the server has reopened." + CONTENT,
    "<script>" + CONTENT + "</script>Maintenance compensation: 12/03 03:00 - 09:00 (UTC+9)",
    "Maintenance cancelled. " + CONTENT,
    "Major Updates: " + CONTENT,
    CONTENT.split("Major Updates")[0] + CONTENT,
])
def test_no_outage_from_reopening_events_or_mismatched_dates(content):
    assert official.parse_notice(POST["title"], POST["content_id"], content, NOW, NOW) is None


@pytest.mark.parametrize("changes", [
    {"content_id": "f" * 36}, {"primary_label_ids": [308]}, {"secondary_label_ids": [496]},
    {"language": "ko"}, {"title": "Update on December 4"}, {"pub_timestamp": 1796027500},
    {"content": " "},
])
async def test_bad_details_do_not_disable_other_sources(changes):
    with respx.mock() as mock:
        mock.post(official.LIST).respond(json=response(info_content=[POST]))
        mock.post(official.DETAIL).respond(json=response(**{**DETAIL, **changes}))
        async with httpx.AsyncClient() as client:
            instance = NikkeAdapter(client, None, NOW)
            instance._fetch_cn_maintenance = AsyncMock(return_value=[])
            instance._news_cache = [(
                "Patch Notes", "https://nikke.gg/test/", "Maintenance time: 12/03 11:00 - 16:00",
            )]
            row, = await instance.fetch_maintenance()
            assert row.source_url == "https://nikke.gg/test/"
            assert "global/NIKKE-EN-detail" in instance.source_issues


async def test_blocked_community_does_not_disable_public_official_source():
    with respx.mock() as mock:
        mock.post(official.LIST).respond(json=response(info_content=[POST]))
        mock.post(official.DETAIL).respond(json=response(**DETAIL))
        async with httpx.AsyncClient() as client:
            instance = NikkeAdapter(client, None, NOW)
            instance._gg_blocked = True
            instance._fetch_cn_maintenance = AsyncMock(side_effect=ValueError("offline"))
            row, = await instance.fetch_maintenance()
            assert instance.source_issues == {"cn"}
            assert row.source_url.startswith(official.ARTICLE)
        assert len(mock.calls) == 2


async def test_failed_second_detail_keeps_healthy_first_and_limits_requests():
    posts = [
        {**POST, "content_id": str(i) * 36, "pub_timestamp": str(int(POST["pub_timestamp"]) - i)}
        for i in range(3)
    ]
    with respx.mock() as mock:
        mock.post(official.LIST).respond(json=response(info_content=posts))
        mock.post(official.DETAIL).mock(side_effect=[
            httpx.Response(200, json=response(**{**DETAIL, **posts[0]})), httpx.Response(403),
        ])
        async with httpx.AsyncClient() as client:
            issues = []
            result, = await official.fetch_notices(client, NOW, issues.append)
            assert issues == ["global/NIKKE-EN-detail"]
            assert result.source_url == official.ARTICLE + posts[0]["content_id"]
        assert len(mock.calls) == 3


async def test_no_follow_up_for_unrelated_stale_future_or_foreign_posts():
    posts = [
        {**POST, "title": "Optimization on December 3"},
        {**POST, "pub_timestamp": str(int((NOW - timedelta(days=18)).timestamp()))},
        {**POST, "pub_timestamp": str(int((NOW + timedelta(hours=1)).timestamp()))},
        {**POST, "content_id": "https://other.invalid/"},
        {**POST, "secondary_label_ids": [496]},
    ]
    with respx.mock() as mock:
        mock.post(official.LIST).respond(json=response(info_content=posts))
        async with httpx.AsyncClient() as client:
            assert not await official.fetch_notices(client, NOW, pytest.fail)
        assert len(mock.calls) == 1


async def test_restricted_or_stale_official_source_cannot_mask_complete_failure():
    with respx.mock() as mock:
        mock.post(official.LIST).mock(side_effect=[
            httpx.Response(200, json=response(info_content=[POST])), httpx.Response(200, json={}),
            httpx.Response(
                200, json=response(info_content=[{**POST, "pub_timestamp": "1700000000"}]),
            ),
        ])
        detail = mock.post(official.DETAIL).respond(403)
        news = mock.get(NIKKE_GG_NEWS_URL).respond(403)
        async with httpx.AsyncClient() as client:
            for _ in range(3):
                instance = NikkeAdapter(client, None, NOW)
                instance._fetch_cn_maintenance = AsyncMock(side_effect=ValueError("offline"))
                with pytest.raises(RuntimeError, match="NIKKE maintenance"):
                    await instance.fetch_maintenance()
        assert detail.call_count == 1 and news.call_count == 3
