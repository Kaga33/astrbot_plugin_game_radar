from __future__ import annotations

import json
from datetime import datetime, timedelta

import httpx
import pytest
import respx

from src.adapters import nte
from src.config import CN_TZ
from src.merger import ScrapeResult, merge, run_adapter
from src.models import MaintenanceInfo, ManualOverride

NOW = datetime(2026, 12, 22, 12, tzinfo=CN_TZ)
START = NOW.replace(hour=6)


def _article(
    title: str,
    text: str,
    hour: int = 9,
    server: str = "cn",
) -> nte._NTEArticle:
    domain = nte.NTE_CN_BASE_URL if server == "cn" else nte.NTE_GLOBAL_BASE_URL
    return nte._NTEArticle(
        title, f"{domain}/news/gamebroad/20261222/{hour}.html", text, "", NOW.replace(hour=hour)
    )


async def test_official_global_deadline_beats_undated_and_archived_listings() -> None:
    official = _article(
        "兑换码公告",
        "兑换码：NEWLIVE123\n兑换码：REISSUE88\n有效期至12月25日23:59",
        server="global",
    )
    cn = _article("兑换码公告", "兑换码：REISSUE88")
    with respx.mock() as mock:
        mock.get(nte.NTE_PRYDWEN_CODES_URL).respond(
            text=(
                '<article class="code-card" data-code="NEWLIVE123" data-state="active"></article>'
                '<article class="code-card" data-code="REISSUE88" data-state="expired"></article>'
            )
        )
        mock.get(nte.NTE_NTEBUILD_CODES_URL).respond(403)
        async with httpx.AsyncClient() as client:
            adapter = nte.NTEAdapter(client, None, NOW)
            adapter._cn_articles_cache = [cn]
            adapter._global_articles_cache = [official]
            _, result = await run_adapter(adapter)
    data = merge(None, {"nte": result}, ManualOverride(), [nte.NTEAdapter], NOW)
    codes = {(code.code, code.server): code for code in data.games["nte"].codes}
    assert set(codes) == {("NEWLIVE123", "global"), ("REISSUE88", "global"), ("REISSUE88", "cn")}
    for code in ("NEWLIVE123", "REISSUE88"):
        entry = codes[code, "global"]
        assert entry.source_url == official.url
        assert entry.expire_at == NOW.replace(day=25, hour=23, minute=59)
        assert entry.status == "active"
    assert codes["REISSUE88", "cn"].expire_at is None


async def test_undated_listing_survives_official_dedup_and_renews_only_its_own_history():
    old_time = NOW - timedelta(days=15)
    cn = _article("兑换码公告", "兑换码：CNCODE77")
    official = _article("兑换码公告", "兑换码：NEWLIVE123", server="global")
    url = nte.NTE_PRYDWEN_CODES_URL
    with respx.mock() as mock:
        mock.get(url).respond(
            text='<article class="code-card" data-code="NEWLIVE123" data-state="active"></article>'
        )
        mock.get(nte.NTE_NTEBUILD_CODES_URL).respond(403)
        async with httpx.AsyncClient() as client:
            adapter = nte.NTEAdapter(client, None, NOW)
            adapter._cn_articles_cache = [cn]
            adapter._global_articles_cache = [official]
            _, result = await run_adapter(adapter)
    [shown] = [item for item in result.codes if item.server == "global"]
    assert shown.source_url == official.url
    assert result.listed_codes == frozenset({("NEWLIVE123", "global", url)})
    original = shown.model_copy(update={
        "source_url": url, "first_seen_at": old_time, "updated_at": old_time,
    })
    first = merge(None, {"nte": ScrapeResult(
        codes=[original], authoritative_code_scopes=frozenset({(url, "global")}),
    )}, ManualOverride(), [nte.NTEAdapter], old_time)
    snapshot = merge(first, {"nte": result}, ManualOverride(), [nte.NTEAdapter], NOW)
    [refreshed] = [c for c in snapshot.games["nte"].codes if c.server == "global"]
    assert refreshed.status == "active" and "在架" in refreshed.tags
    assert refreshed.first_seen_at == old_time
    assert refreshed.updated_at == NOW
    assert refreshed.source_url == url


@pytest.mark.parametrize(
    "text,end",
    [
        ("补偿发放说明：补偿邮件将于23:59结束发放。", None),
        ("补偿领取期限延长至23:59。", None),
        ("补偿领取条件：\n将于19:00结束。", None),
        ("维护延长至次日01:00。", NOW.replace(day=23, hour=1)),
        ("开服时间调整为24：00。", NOW.replace(day=23, hour=0)),
        ("预计将于明日00:40完成维护。", NOW.replace(day=23, hour=0, minute=40)),
        ("维护延长至24:15。", None),
    ],
)
def test_revision_requires_a_reopening_time(text: str, end: datetime | None) -> None:
    incoming = _article("延迟开服公告", "原定于今日6:00-11:00进行的版本更新维护将延长。" + text)
    rows: list[MaintenanceInfo] = []
    nte._apply_revision(incoming, rows, NOW, "cn")
    assert rows[0].start_time == START
    assert rows[0].end_time == end
    assert rows[0].unresolved_delay == (end is None)


async def test_categories_ordered_by_revision_timestamp_not_board_order() -> None:
    path = "/news/gamebroad/20261222/"
    entries = [
        {"title": "开服时间更新", "url": path + "1.html", "time": "2026-12-22 09:00:00"},
        {"title": "开服时间更新", "url": path + "2.html", "time": "2026-12-22 10:30:00"},
        {"title": "停服维护公告", "url": path + "3.html", "time": "2026-12-22 04:00:00"},
    ]
    feed = {"pc": {"news": [entries[0]], "gamebroad": entries[1:]}}
    with respx.mock() as mock:
        mock.get(nte.NTE_CN_NEWS_JS_URL).respond(text=json.dumps(feed))
        for row, body in zip(
            entries,
            [
                "开服时间调整为12:00。",
                "开服时间调整为13:00。",
                "维护时间：12月22日 06:00 - 11:00",
            ],
            strict=True,
        ):
            mock.get(nte.NTE_CN_BASE_URL + row["url"]).respond(text=f"<p>{body}</p>")
        async with httpx.AsyncClient() as client:
            adapter = nte.NTEAdapter(client, None, NOW)
            [notice] = await adapter._fetch_official_maintenance("cn")
            assert notice.end_time == NOW + timedelta(hours=1)
            assert notice.source_url.endswith("/2.html")


async def test_invalid_fallback_pages_are_failures_and_valid_empty_page_replays_issues() -> None:
    with respx.mock() as mock:
        mock.get(nte.NTE_CN_NEWS_JS_URL).respond(json={"error": True})
        mock.get(nte.NTE_CN_BOARD_HTML_URLS[0]).respond(text="<html>Denied</html>")
        second = mock.get(nte.NTE_CN_BOARD_HTML_URLS[1]).mock(
            side_effect=[
                httpx.Response(200, text="Access restricted"),
                httpx.Response(200, text='<div class="listNews"></div>'),
            ]
        )
        async with httpx.AsyncClient() as client:
            adapter = nte.NTEAdapter(client, None, NOW)
            with pytest.raises(ValueError):
                await adapter._get_articles("cn")
            assert await adapter._get_articles("cn") == []
            adapter.source_issues.clear()
            assert await adapter._fetch_official_maintenance("cn") == []
            assert adapter.source_issues == {"yh.wanmei.com/index", "yh.wanmei.com/list"}
        assert second.call_count == 2
