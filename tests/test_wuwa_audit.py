from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
import respx

from src.adapters import wuthering_waves as ww
from src.adapters.kuro_base import (
    KUROBBS_DETAIL_URL,
    KUROBBS_EVENT_LIST_URL,
    KUROBBS_LIST_URL,
)
from src.config import CN_TZ

NOW = datetime(2026, 12, 20, 12, tzinfo=CN_TZ)
WW = ww.WutheringWavesAdapter
TW, EN = ww.WW_GLOBAL_CDN_SOURCES
GUIDE = "https://m.ali213.net/news/gl2612/1234567.html"


def _card(
    code: str,
    group: str = "livestream",
    deadline: str = "2026-12-22T16:00:00Z",
    text: str = "",
    state: str = "active",
) -> str:
    extra = " is-expired" if state == "expired" else ""
    return (
        f'<article class="code-card{extra}" data-code="{code}" data-code-group="{group}" '
        f'data-expires-at="{deadline}" data-state="{state}"><p>{text}</p></article>'
    )


async def test_ww_mirrors_only_current_unrestricted_livestreams(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page = (
        '<article class="codes-page">'
        + _card("WUTHERINGGIFT", "general", "")
        + _card("DUALSERVE1")
        + _card("EXCLUSIVE1", text="Global server only")
        + _card("EXCLUSIVE2", text="仅限国际服")
        + _card("EXCLUSIVE3", text="Not available on CN server")
        + _card("UNKNOWN44", deadline="")
        + _card("STALE444", deadline="2026-12-13T16:00:00Z")
        + _card("ORDINARY2", group="program")
        + '<section id="livestream-codes" data-program-state="active">'
        + '<p data-program-deadline="2026-12-22T16:00:00Z">Livestream Codes</p>'
        + _card("PROGRAM44", "program", "")
        + "</section></article>"
    )
    guide = ("鸣潮前瞻直播码汇总", GUIDE, "兑换码：WUTHERINGGIFT", NOW)
    monkeypatch.setattr(ww, "fetch_ali213_cn_articles", AsyncMock(return_value=[guide]))
    with respx.mock() as mock:
        source = mock.get(ww.WW_PRYDWEN_CODES_URL).mock(return_value=httpx.Response(200, text=page))
        async with httpx.AsyncClient() as client:
            adapter = WW(client, None, NOW)
            codes, _, _ = await adapter._fetch_extra_codes([])
    assert source.call_count == 1
    assert {c.code for c in codes if c.server == "cn"} == {"DUALSERVE1", "PROGRAM44"}
    assert {c.code for c in codes if c.server == "global"} == {
        "WUTHERINGGIFT",
        "DUALSERVE1",
        "EXCLUSIVE1",
        "EXCLUSIVE2",
        "EXCLUSIVE3",
        "UNKNOWN44",
        "ORDINARY2",
        "PROGRAM44",
    }
    assert adapter.expired_code_keys == {("STALE444", "global")}
    assert adapter.get_succeeded_authoritative_code_scopes() == {
        (ww.WW_PRYDWEN_CODES_URL, "global")
    }


async def test_ww_midnight_deadline_overrides_only_date_only_same_program_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deadline = "2026-12-13T16:00:00Z"
    codes = ["NEWFEDERATION", "CHAPTEROFTHEYEAR", "MECHREADY"]
    page = (
        '<section id="livestream-codes" data-program-state="expired">'
        + "".join(_card(c, "program", deadline, state="expired") for c in codes + ["GLARCHIVE1"])
        + "</section>"
    )
    text = f"前瞻兑换码：{'、'.join(codes)}，总计300星声奖励，兑换码有效期至12月14日。"
    article = ("鸣潮4.0前瞻兑换码大全", GUIDE, text, NOW - timedelta(days=9))
    monkeypatch.setattr(ww, "fetch_ali213_cn_articles", AsyncMock(return_value=[article]))
    with respx.mock() as mock:
        mock.get(ww.WW_PRYDWEN_CODES_URL).mock(return_value=httpx.Response(200, text=page))
        async with httpx.AsyncClient() as client:
            adapter = WW(client, None, datetime(2026, 12, 14, tzinfo=CN_TZ))
            items, _, _ = await adapter._fetch_extra_codes([])
    assert {c.code for c in items} == set(codes)
    for item in items:
        assert item.expire_at == datetime(2026, 12, 14, tzinfo=CN_TZ)
        assert item.server == "cn" and item.status == "expired"
        assert "300" not in item.rewards
        assert (item.code, "cn") in adapter.expired_code_keys
        assert (item.code, "global") in adapter.expired_code_keys
    assert ("GLARCHIVE1", "cn") not in adapter.expired_code_keys


async def test_ww_old_undated_guides_and_past_sections_do_not_reissue_codes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CODE_TTL_DAYS", "14")
    title = "鸣潮前瞻兑换码"
    articles = [
        (title, GUIDE, "兑换码：OLD99999", NOW - timedelta(days=20)),
        (title, GUIDE, "兑换码：UNKNOWN2", None),
        (title, GUIDE, "兑换码：EXCLUSIVE3", NOW),
        (title, GUIDE, "兑换码：FRESH888\n往期兑换码\n兑换码：HISTORY8", NOW),
        (title, GUIDE, "兑换码：DUAL8888\n有效期至2026年12月23日 09:00", NOW),
    ]
    monkeypatch.setattr(ww, "fetch_ali213_cn_articles", AsyncMock(return_value=articles))
    page = _card("EXCLUSIVE3", text="Global-exclusive") + _card("DUAL8888")
    with respx.mock() as mock:
        mock.get(ww.WW_PRYDWEN_CODES_URL).mock(return_value=httpx.Response(200, text=page))
        async with httpx.AsyncClient() as client:
            adapter = WW(client, None, NOW)
            codes, _, _ = await adapter._fetch_extra_codes([])
    cn = {c.code: c for c in codes if c.server == "cn"}
    assert set(cn) == {"FRESH888", "DUAL8888"}
    assert cn["DUAL8888"].expire_at == datetime(2026, 12, 23, 9, tzinfo=CN_TZ)


def _entry(aid: int, title: str) -> dict:
    return {"articleId": aid, "articleTitle": title, "startTime": "2026-12-15 12:00:00"}


def _detail(text: str) -> httpx.Response:
    return httpx.Response(200, json={"articleContent": f"<p>{text}</p>"})


async def test_ww_partial_cdn_details_recover_from_bbs_and_english_while_skipping_hotfixes() -> (
    None
):
    cn_menu = [
        _entry(1, "4.0版本更新维护预告"),
        _entry(2, "3.8版本更新维护预告"),
        _entry(3, "不停服版本更新公告"),
    ]
    tw_menu = [
        _entry(11, "4.0版本更新維護預告"),
        _entry(12, "3.8版本更新維護預告"),
        _entry(13, "4.1版本更新公告"),
    ]
    bbs_list = {
        "code": 200,
        "data": {
            "list": [
                {"postId": "444", "postTitle": "4.0版本停服更新维护公告"},
            ]
        },
    }
    bbs_detail = {
        "code": 200,
        "data": {
            "postDetail": {
                "postId": "444",
                "postNewH5Content": "维护时间 2026年12月22日 04:00 - 11:00",
            }
        },
    }
    with respx.mock() as mock:
        mock.get(WW.article_menu_url).mock(return_value=httpx.Response(200, json=cn_menu))
        mock.get(WW.article_detail_url.format(aid=1)).mock(return_value=httpx.Response(522))
        mock.get(WW.article_detail_url.format(aid=2)).mock(
            return_value=_detail("维护时间 2026年11月12日 04:00 - 11:00")
        )
        mock.post(KUROBBS_EVENT_LIST_URL).mock(return_value=httpx.Response(200, json=bbs_list))
        mock.post(KUROBBS_DETAIL_URL).mock(return_value=httpx.Response(200, json=bbs_detail))
        mock.get(TW[1]).mock(return_value=httpx.Response(200, json=tw_menu))
        mock.get(TW[2].format(aid=11)).mock(return_value=httpx.Response(200, json={"error": 1}))
        mock.get(TW[2].format(aid=12)).mock(
            return_value=_detail("維護時間 2026年11月12日 04:00 - 11:00")
        )
        mock.get(TW[2].format(aid=13)).mock(
            return_value=_detail("本次更新無需停服，活動時間 2026年12月28日 04:00 - 11:00")
        )
        en_menu = [_entry(14, "Version 4.0 Maintenance Notice"), _entry(15, "Update Notice")]
        mock.get(EN[1]).mock(return_value=httpx.Response(200, json=en_menu))
        mock.get(EN[2].format(aid=14)).mock(
            return_value=_detail(
                "Maintenance Time: Dec. 22, 2026 at 04:00 – Dec. 22, 2026 at 11:00 (UTC+8)"
            )
        )
        mock.get(EN[2].format(aid=15)).mock(
            return_value=_detail(
                "No server downtime. Maintenance time: Dec. 28, 2026 at 04:00 – 11:00 (UTC+8)"
            )
        )
        async with httpx.AsyncClient() as client:
            adapter = WW(client, None, NOW)
            notices = await adapter.fetch_maintenance()
    assert len(notices) == 4
    assert {(m.server, m.start_time.day) for m in notices} == {
        ("cn", 12),
        ("cn", 22),
        ("global", 12),
        ("global", 22),
    }
    assert adapter.source_issues == {"cn/官网详情", "global/G152-zh-tw详情"}


async def test_ww_invalid_lists_are_failures_and_bbs_403_is_not_retried() -> None:
    with respx.mock() as mock:
        mock.get(WW.article_menu_url).mock(return_value=httpx.Response(200, json={"error": 1}))
        bbs = mock.post(KUROBBS_EVENT_LIST_URL).mock(return_value=httpx.Response(403))
        mock.get(TW[1]).mock(return_value=httpx.Response(200, json=[{}]))
        mock.get(EN[1]).mock(return_value=httpx.Response(200, json={"error": 2}))
        async with httpx.AsyncClient() as client:
            adapter = WW(client, None, NOW)
            for _ in range(2):
                with pytest.raises(RuntimeError, match="所有维护公告"):
                    await adapter.fetch_maintenance()
    assert bbs.call_count == 1
    assert not any(str(call.request.url) == KUROBBS_LIST_URL for call in mock.calls)
    assert {"cn/官网", "cn/库街区", "global/G152-zh-tw", "global/G152-en"} <= adapter.source_issues
