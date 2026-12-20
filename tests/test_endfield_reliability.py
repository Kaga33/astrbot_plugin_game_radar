from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import httpx
import pytest
import respx

from src.adapters.endfield import (
    EF_CN_NEWS_URL,
    EF_GLOBAL_NEWS_URL,
    EF_PRYDWEN_CODES_URL,
    EndfieldAdapter,
)
from src.config import CN_TZ
from src.merger import run_adapter

NOW = datetime(2026, 12, 20, 12, tzinfo=CN_TZ)
FIXTURES = Path(__file__).parent / "fixtures"
TAP_APP = "https://www.taptap.cn/app/232326"
TAP_PAGE = f"{TAP_APP}/topic"
TAP_POST = "https://www.taptap.cn/moment/12345678"


def _fixture(name: str) -> httpx.Response:
    text = (FIXTURES / f"endfield_{name}.html").read_text(encoding="utf-8")
    return httpx.Response(200, text=text)


def _menu(rows: list[dict]) -> httpx.Response:
    payload = json.dumps({"bulletins": rows})
    menu = f"<script>self.__next_f.push([1,{json.dumps(payload)}])</script>"
    return httpx.Response(200, text=menu)


def _tap_post(app: str = TAP_APP) -> httpx.Response:
    post = {
        "headline": "示例版本更新说明 - 明日方舟：终末地综合讨论",
        "author": {"@type": "Organization", "url": app},
        "datePublished": "2026-11-25T09:00:00+08:00",
        "url": TAP_POST,
        "text": (
            "■ 更新维护时间\n2026/11/25 06:00 - 2026/11/25 12:00（UTC+8）\n"
            "· 更新维护补偿内容：【嵌晶玉】×900\n· 问题修复补偿内容：【嵌晶玉】×900"
        ),
    }
    payload = json.dumps(post, ensure_ascii=False)
    return httpx.Response(200, text=f'<script data-hid="moment-ld-json">{payload}</script>')


async def test_endfield_retries_only_missing_detail_and_scopes_actual_requests() -> None:
    with respx.mock() as mock:
        menu = mock.get(EF_CN_NEWS_URL).mock(return_value=_fixture("cn_news"))
        code = mock.get(EF_CN_NEWS_URL + "/0419").mock(return_value=_fixture("cn_code_detail"))
        detail = mock.get(EF_CN_NEWS_URL + "/5979").mock(
            side_effect=[httpx.Response(522), httpx.Response(522), _fixture("cn_maint_detail")]
        )
        mock.get(TAP_PAGE).mock(return_value=httpx.Response(403))
        mock.get(EF_GLOBAL_NEWS_URL).mock(return_value=_fixture("global_news"))
        mock.get(EF_GLOBAL_NEWS_URL + "/0740").mock(return_value=_fixture("global_detail"))
        mock.get(EF_PRYDWEN_CODES_URL).mock(
            return_value=httpx.Response(
                200,
                text='<article class="code-card" data-state="active" data-code="SAMPLE99">'
                "<p>Active</p></article>",
            )
        )
        async with httpx.AsyncClient() as client:
            _, result = await run_adapter(EndfieldAdapter(client=client, llm=None, now=NOW))

    assert menu.call_count == code.call_count == 1
    assert detail.call_count == 3
    assert "cn/官网详情" in result.code_issues
    assert not result.maintenance_issues
    assert {m.server for m in result.maintenance or []} == {"global", "cn"}
    assert result.authoritative_code_scopes == {(EF_PRYDWEN_CODES_URL, "global")}


async def test_endfield_maintenance_uses_verified_publisher_when_cn_list_unavailable() -> None:
    with respx.mock() as mock:
        mock.get(EF_CN_NEWS_URL).mock(return_value=httpx.Response(522))
        mock.get(EF_GLOBAL_NEWS_URL).mock(return_value=httpx.Response(503))
        mock.get(TAP_PAGE).mock(
            side_effect=[
                httpx.Response(200, text='<a href="/moment/11111">角色故事</a>'),
                httpx.Response(200, text='<a href="/moment/22222">网页活动</a>'),
                httpx.Response(200, text='<a href="/moment/12345678">版本更新说明</a>'),
            ]
        )
        mock.get(TAP_POST).mock(return_value=_tap_post())
        async with httpx.AsyncClient() as client:
            adapter = EndfieldAdapter(client=client, llm=None, now=NOW)
            notices = await adapter.fetch_maintenance()
    assert adapter.source_issues == {"cn/官网列表", "global/官网列表"}
    assert len(notices) == 1
    note = notices[0]
    assert note.server == "cn" and note.source_url == TAP_POST
    assert note.start_time == datetime(2026, 11, 25, 6, tzinfo=CN_TZ)
    assert note.end_time == datetime(2026, 11, 25, 12, tzinfo=CN_TZ)
    assert note.compensation == "【嵌晶玉】×900"


async def test_endfield_invalid_responses_and_wrong_publisher_do_not_claim_success() -> None:
    with respx.mock() as mock:
        mock.get(EF_CN_NEWS_URL).mock(return_value=_fixture("cn_news"))
        mock.get(EF_CN_NEWS_URL + "/5979").mock(return_value=httpx.Response(200, text="error"))
        mock.get(EF_GLOBAL_NEWS_URL).mock(return_value=httpx.Response(200, json={"error": 1}))
        mock.get(TAP_PAGE).mock(
            return_value=httpx.Response(200, text='<a href="/moment/12345678">版本更新说明</a>')
        )
        mock.get(TAP_POST).mock(return_value=_tap_post("https://www.taptap.cn/app/999999"))
        async with httpx.AsyncClient() as client:
            adapter = EndfieldAdapter(client=client, llm=None, now=NOW)
            with pytest.raises(RuntimeError, match="All Endfield maintenance"):
                await adapter.fetch_maintenance()
    assert adapter.source_issues == {"cn/官网详情", "cn/TapTap", "global/官网列表"}


async def test_endfield_pre_download_time_is_not_the_outage_or_a_hot_update() -> None:
    rows = [
        {"cid": "001", "title": "版本预下载与更新预告"},
        {"cid": "002", "title": "不停服版本更新公告"},
    ]
    with respx.mock() as mock:
        mock.get(EF_CN_NEWS_URL).mock(return_value=_menu(rows))
        mock.get(EF_CN_NEWS_URL + "/001").mock(
            return_value=httpx.Response(
                200,
                text="<p>预下载时间：2026/11/23 09:00 - 2026/11/24 11:00</p>"
                "<p>更新维护时间：2026/11/25 06:00 - 2026/11/25 12:00</p>",
            )
        )
        mock.get(EF_GLOBAL_NEWS_URL).mock(return_value=httpx.Response(403))
        async with httpx.AsyncClient() as client:
            adapter = EndfieldAdapter(client=client, llm=None, now=NOW)
            notices = await adapter.fetch_maintenance()
    assert [n.start_time for n in notices] == [datetime(2026, 11, 25, 6, tzinfo=CN_TZ)]
    assert adapter.source_issues == {"global/官网列表"}


async def test_endfield_partial_detail_prefers_verified_full_post_over_preload() -> None:
    rows = [
        {"cid": "001", "title": "版本预下载与更新预告"},
        {"cid": "002", "title": "版本更新说明"},
    ]
    with respx.mock() as mock:
        mock.get(EF_CN_NEWS_URL).mock(return_value=_menu(rows))
        mock.get(EF_CN_NEWS_URL + "/001").mock(
            return_value=httpx.Response(
                200, text="<p>更新维护时间：2026/11/25 06:00 - 2026/11/25 12:00</p>"
            )
        )
        mock.get(EF_CN_NEWS_URL + "/002").mock(return_value=httpx.Response(522))
        mock.get(TAP_PAGE).mock(
            return_value=httpx.Response(200, text='<a href="/moment/12345678">版本更新说明</a>')
        )
        mock.get(TAP_POST).mock(return_value=_tap_post())
        mock.get(EF_GLOBAL_NEWS_URL).mock(return_value=_menu([]))
        async with httpx.AsyncClient() as client:
            adapter = EndfieldAdapter(client=client, llm=None, now=NOW)
            notices = await adapter.fetch_maintenance()
    assert adapter.source_issues == {"cn/官网详情"}
    assert [(n.source_url, n.compensation) for n in notices] == [(TAP_POST, "【嵌晶玉】×900")]


async def test_endfield_pinned_undated_announcement_does_not_refresh_a_stale_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CODE_TTL_DAYS", "14")
    rows = [
        {"cid": "1", "title": "兑换码", "displayTime": 1795013400},
        {"cid": "2", "title": "兑换码", "displayTime": 1795013400},
        {"cid": "3", "title": "兑换码", "displayTime": int(NOW.timestamp())},
    ]
    with respx.mock() as mock:
        mock.get(EF_CN_NEWS_URL).mock(return_value=_menu(rows))
        mock.get(EF_CN_NEWS_URL + "/1").mock(
            return_value=httpx.Response(200, text="<p>特别节目兑换码：STALE888</p>")
        )
        mock.get(EF_CN_NEWS_URL + "/2").mock(return_value=_fixture("cn_code_detail"))
        mock.get(EF_CN_NEWS_URL + "/3").mock(
            return_value=httpx.Response(200, text="<p>特别节目兑换码：FRESH888</p>")
        )
        async with httpx.AsyncClient() as client:
            adapter = EndfieldAdapter(client=client, llm=None, now=NOW)
            codes = await adapter._fetch_cn_codes()
    assert {c.code for c in codes} == {"ENDFIELDCN2026", "FRESH888"}
