from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
import respx

from src.adapters import arknights as ak
from src.adapters import nte
from src.config import CN_TZ
from src.merger import merge, run_adapter
from src.models import ManualOverride

NOW = datetime(2026, 12, 20, 12, tzinfo=CN_TZ)
OWNER = "arknights-global-news"
CN_RECAP = "https://yh.wanmei.com/news/gamebroad/20261209/265463.html"


def _post(pid: int, day: datetime, window: str) -> dict:
    return {
        "id": str(pid),
        "tumblelog": {"name": OWNER},
        "type": "regular",
        "is-submission": False,
        "url": f"https://{OWNER}.tumblr.com/post/{pid}",
        "unix-timestamp": int(day.timestamp()),
        "regular-body": (
            f"<p>We plan to perform the following server maintenance on {window}.</p>"
            '<a href="https://twitter.com/ArknightsEN/status/1234567890123456789">Original</a>'
        ),
    }


def _page(posts: list[dict], start: int = 0, total: int = 75) -> str:
    envelope = {
        "tumblelog": {"name": OWNER},
        "posts-start": start,
        "posts-total": total,
        "posts": posts,
    }
    return "var tumblr_api_read = " + json.dumps(envelope) + ";\n"


async def test_ak_two_pages_capture_short_windows_and_merge_update_reminders() -> None:
    recent = _post(1, NOW.replace(day=16), "December 17 from 04:00 to 08:00 (UTC-7)")
    prior = _post(2, NOW.replace(day=12), "December 17 from 04:00 to 08:00 (UTC-7)")
    prior["regular-body"] = prior["regular-body"].replace(
        "We plan to perform the following server maintenance on", "Maintenance period:"
    )
    short = _post(3, NOW.replace(day=9), "December 10, 2026, 08:00-08:10 (UTC-7)")
    others = [_post(i, NOW.replace(day=7), "a future date") for i in range(4, 51)]
    older = [
        _post(51, NOW.replace(month=11, day=29), "November 30, 2026, 08:00-08:10 (UTC-7)"),
        _post(52, NOW.replace(month=11, day=22), "November 23, 2026, 08:00-08:10 (UTC-7)"),
        _post(53, NOW.replace(month=11, day=15), "November 16, 2026, 08:00-08:10 (UTC-7)"),
    ]
    with respx.mock() as mock:
        mock.get(ak.AK_GLOBAL_REPOST_JSON + "?num=50").respond(
            200, text=_page([recent, prior, short, *others])
        )
        mock.get(ak.AK_GLOBAL_REPOST_JSON + "?start=50&num=50").respond(
            200, text=_page(older, 50)
        )
        async with httpx.AsyncClient() as client:
            adapter = ak.ArknightsAdapter(client, None, NOW)
            notices = await adapter._fetch_global_reposts()
        assert len(mock.calls) == 2
    assert not adapter.source_issues
    assert len(notices) == 4
    assert {m.server for m in notices} == {"global"}
    long = next(m for m in notices if m.start_time.day == 17)
    assert long.source_url == recent["url"]
    assert long.start_time == NOW.replace(day=17, hour=19)
    assert long.end_time == NOW.replace(day=17, hour=23)
    for item in notices:
        if item is not long:
            assert item.start_time.day in {10, 23, 30}
            assert item.start_time.hour == 23
            assert item.end_time == item.start_time + timedelta(minutes=10)


async def test_ak_reposts_reject_untrusted_accounts_unsupported_times_and_cancellations() -> None:
    post = _post(1, NOW.replace(day=16), "December 17 from 04:00 to 08:00 (UTC-7)")
    invalid = [
        {**post, "tumblelog": {"name": "not-the-feed"}},
        {**post, "id": "not-a-match"},
        {**post, "is-submission": True},
        {**post, "url": "https://fake.example/post/1"},
        {**post, "unix-timestamp": int((NOW + timedelta(days=1)).timestamp())},
        {**post, "unix-timestamp": int(NOW.replace(month=10).timestamp())},
    ]
    invalid.extend(
        {**post, "regular-body": post["regular-body"].replace(old, new)}
        for old, new in (
            ("ArknightsEN", "ArknightsJP"),
            ("twitter.com", "twitter.com.not-a-source.example"),
            ("UTC-7", "UTC+8"),
            ("perform", "not perform"),
            ("perform", "cancelled, perform"),
            ("server maintenance", "event"),
        )
    )
    with respx.mock() as mock:
        mock.get(ak.AK_GLOBAL_REPOST_JSON).respond(200, text=_page(invalid))
        async with httpx.AsyncClient() as client:
            assert not await ak.ArknightsAdapter(client, None, NOW)._fetch_global_reposts()
        assert len(mock.calls) == 1


async def test_ak_archive_failure_keeps_valid_page_and_forbidden_skips_rss() -> None:
    page = _page([
        _post(i, NOW.replace(day=9), "December 10, 2026, 08:00-08:10 (UTC-7)")
        for i in range(1, 51)
    ])
    with respx.mock() as mock:
        mock.get(ak.AK_GLOBAL_REPOST_JSON).mock(
            side_effect=[httpx.Response(200, text=page), httpx.Response(403), httpx.Response(403)]
        )
        async with httpx.AsyncClient() as client:
            adapter = ak.ArknightsAdapter(client, None, NOW)
            assert len(await adapter._fetch_global_reposts()) == 1
            assert "global/Tumblr 分页" in adapter.source_issues
            with pytest.raises(httpx.HTTPStatusError):
                await adapter._fetch_global_reposts()
        assert len(mock.calls) == 3


def _preview() -> str:
    def card(code: str) -> str:
        return (
            f'<div class="codecard"><button data-code="{code}"><span>{code}</span>'
            "<span>点复制</span></button><ul><li><b>环石</b>×100</li></ul></div>"
        )

    return (
        "<title>1.6前瞻｜异环</title>"
        '<section id="v16-summary">版本1.6 开服 12 月 17 日版本更新后</section>'
        '<section id="v16-s2">1.6 版本前瞻特别节目 有效期至 2026-12-13 23:59。'
        + card("SAMPLE1217") + card("Mixed777")
        + '</section><section id="v15-s2">' + card("OLDPREVIEW") + "</section>"
    )


def _recap() -> nte._NTEArticle:
    return nte._NTEArticle(
        title="《异环》1.6版本前瞻特别节目 | 情报回顾",
        url=CN_RECAP,
        text="《异环》1.6版本将于12月17日版本更新后开启！",
        html_fragment="<img>",
        published_at=NOW.replace(day=9, hour=0),
    )


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("12 月 17 日", "12 月 23 日"),
        ("1.6 版本前瞻", "1.5 版本前瞻"),
        ("1.6 版本前瞻", "国际服 1.6 版本前瞻"),
        ("2026-12-13 23:59", "2026-12-13"),
        ("23:59", "23:59 (UTC-7)"),
        ("23:59", "23:59 PST"),
        ("23:59", "23:59:015"),
        ("2026-12-13", "2027-12-13"),
        ("有效期至", "活动结束时间"),
    ],
)
def test_nte_preview_requires_cn_version_release_and_precise_deadline(
    before: str, after: str
) -> None:
    batch = nte._cn_preview_batch([_recap()], NOW)
    assert batch is not None
    with pytest.raises(ValueError):
        nte._parse_cn_preview(_preview().replace(before, after), batch)


@pytest.mark.parametrize("expired", [True, False])
async def test_nte_preview_never_promotes_expired_mixed_case_or_global_only_codes(
    monkeypatch: pytest.MonkeyPatch, expired: bool,
) -> None:
    now = NOW if expired else NOW.replace(day=10)
    monkeypatch.setattr(nte, "fetch_ali213_cn_articles", AsyncMock(return_value=[]))
    with respx.mock() as mock:
        mock.get(nte.NTE_PRYDWEN_CODES_URL).respond(
            200, text='<article class="code-card" data-code="SAMPLE1217" data-state="active" '
            'data-expires-at="2026-12-23T12:00:00Z"></article>'
        )
        preview = mock.get(nte.NTE_CN_PREVIEW_URL).respond(200, text=_preview())
        async with httpx.AsyncClient() as client:
            adapter = nte.NTEAdapter(client, None, now)
            adapter._cn_articles_cache = [_recap()]
            adapter._global_articles_cache = []
            _, result = await run_adapter(adapter)
    assert preview.call_count == 1 and not result.code_issues
    assert result.authoritative_code_scopes == {(nte.NTE_PRYDWEN_CODES_URL, "global")}
    data = merge(None, {"nte": result}, ManualOverride(), [nte.NTEAdapter], now)
    keys = {(c.code, c.server): c for c in data.games["nte"].codes}
    assert ("SAMPLE1217", "global") in keys
    if expired:
        assert set(keys) == {("SAMPLE1217", "global")}
        assert result.expired_code_keys == {("SAMPLE1217", "cn"), ("MIXED777", "cn")}
    else:
        assert set(keys) == {("SAMPLE1217", "global"), ("SAMPLE1217", "cn")}
        found = keys["SAMPLE1217", "cn"]
        assert found.rewards == "环石×100" and found.channel == "前瞻直播"
        assert found.expire_at == NOW.replace(day=13, hour=23, minute=59)
        assert found.source_url.endswith("preview.html#v16-s2")


@pytest.mark.parametrize(("day", "official_date"), [(10, False), (20, False), (10, True)])
async def test_nte_fills_only_missing_expiry_for_same_official_code(
    day: int, official_date: bool,
) -> None:
    now = NOW.replace(day=day)
    recap = _recap()
    text = recap.text + "\n兑换码：SAMPLE1217：环石×200"
    if official_date:
        text += "\n有效期至2026年12月14日11:59"
    with respx.mock() as mock:
        mock.get(nte.NTE_PRYDWEN_CODES_URL).respond(
            200, text='<article class="code-card" data-code="TEST2026" data-state="active" '
            'data-expires-at="2026-12-23T12:00:00Z"></article>'
        )
        if not official_date:
            mock.get(nte.NTE_CN_PREVIEW_URL).respond(200, text=_preview())
        async with httpx.AsyncClient() as client:
            adapter = nte.NTEAdapter(client, None, now)
            adapter._cn_articles_cache = [replace(recap, text=text)]
            adapter._global_articles_cache = []
            codes = await adapter.fetch_codes()
        assert not adapter.source_issues
        assert len(mock.calls) == (1 if official_date else 2)
    (item,) = [c for c in codes if c.server == "cn"]
    assert item.code == "SAMPLE1217" and item.source_url == CN_RECAP
    assert item.source_title == recap.title and "环石×200" in item.rewards
    expected = (14, 11) if official_date else (13, 23)
    assert item.expire_at == NOW.replace(day=expected[0], hour=expected[1], minute=59)
    assert item.status == ("expired" if day == 20 else "active")


async def test_nte_preview_failure_does_not_block_existing_cn_guide(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(nte, "fetch_ali213_cn_articles", AsyncMock(return_value=[
        ("异环国服前瞻", "https://m.ali213.net/news/test.html", "国服兑换码：FRESH777", NOW)
    ]))
    with respx.mock() as mock:
        mock.get(nte.NTE_PRYDWEN_CODES_URL).respond(
            200,
            text='<article class="code-card" data-code="TESTARCH" data-state="expired"></article>'
        )
        mock.get(nte.NTE_NTEBUILD_CODES_URL).respond(403)
        mock.get(nte.NTE_POCKETTACTICS_CODES_URL).respond(403)
        mock.get(nte.NTE_CN_PREVIEW_URL).respond(403)
        async with httpx.AsyncClient() as client:
            adapter = nte.NTEAdapter(client, None, NOW)
            adapter._cn_articles_cache = [_recap()]
            adapter._global_articles_cache = []
            codes = await adapter.fetch_codes()
    assert [(c.code, c.server) for c in codes] == [("FRESH777", "cn")]
    assert "cn/四方上下" in adapter.source_issues
