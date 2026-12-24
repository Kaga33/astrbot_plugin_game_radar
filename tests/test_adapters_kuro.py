from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import httpx
import pytest
import respx

from src.adapters import discover_adapters
from src.adapters.kuro_base import BaseKuroAdapter
from src.adapters.pgr import PGRAdapter
from src.config import CN_TZ

FIXTURES = Path(__file__).parent / "fixtures"

PGR_MENU_URL = (
    "https://media-cdn-zspms.kurogame.com/pnswebsite/website2.0/json/G144/ArticleMenu.json"
)
PGR_ARTICLE_5682_URL = (
    "https://media-cdn-zspms.kurogame.com/pnswebsite/website2.0/json/G144/article/5682.json"
)
PGR_ARTICLE_5690_URL = (
    "https://media-cdn-zspms.kurogame.com/pnswebsite/website2.0/json/G144/article/5690.json"
)


def test_discover_adapters_excludes_kuro_base_and_includes_games() -> None:
    adapters = discover_adapters()
    assert BaseKuroAdapter not in adapters
    by_id = {cls.game_id: cls for cls in adapters}
    assert {"pgr", "wuthering_waves"}.issubset(by_id)
    assert by_id["pgr"].display_name == "战双帕弥什"
    assert "战双" in by_id["pgr"].aliases
    assert by_id["pgr"].icon_filename == "pgr.png"
    assert by_id["wuthering_waves"].display_name == "鸣潮"


@pytest.mark.parametrize("author_uid", ["10001001", ""])
async def test_pgr_adapter_parses_cdn_and_kurobbs_codes_and_maintenance(author_uid) -> None:
    now = datetime(2026, 11, 22, 20, 0, tzinfo=CN_TZ)
    menu = json.loads((FIXTURES / "pgr_article_menu.json").read_text(encoding="utf-8"))
    maint_art = json.loads((FIXTURES / "pgr_maint_article.json").read_text(encoding="utf-8"))
    code_art = json.loads((FIXTURES / "pgr_code_article.json").read_text(encoding="utf-8"))

    bbs_list_resp = {
        "code": 200,
        "data": {
            "postList": [
                {
                    "postId": "157000111",
                    "userId": author_uid,
                    "userName": "战双帕弥什",
                    "postTitle": "【直播福利】周年特别节目兑换码掉落",
                    "createTimestamp": int(now.timestamp() * 1000),
                },
                {
                    "postId": "157000999",
                    "userId": "99999999",
                    "userName": "普通玩家",
                    "postTitle": "我的兑换码分享FAKECODE99",
                    "createTimestamp": int(now.timestamp() * 1000),
                },
            ]
        },
    }
    bbs_detail_resp = {
        "code": 200,
        "data": {
            "postDetail": {
                "postId": "157000111",
                "postTitle": "【直播福利】周年特别节目兑换码掉落",
                "postContent": [
                    {"contentType": 1, "content": "前瞻直播兑换码：PGRBBS01：黑卡*150"},
                    {"contentType": 1, "content": "有效期至2026年12月1日 23:59"},
                ],
            }
        },
    }

    with respx.mock() as mock:
        mock.get(PGR_MENU_URL).mock(return_value=httpx.Response(200, json=menu))
        mock.get(PGR_ARTICLE_5682_URL).mock(return_value=httpx.Response(200, json=maint_art))
        mock.get(PGR_ARTICLE_5690_URL).mock(return_value=httpx.Response(200, json=code_art))
        mock.post("https://api.kurobbs.com/forum/companyEvent/findEventList").mock(
            return_value=httpx.Response(500, text="fallback to list")
        )
        mock.post("https://api.kurobbs.com/forum/list").mock(
            return_value=httpx.Response(200, json=bbs_list_resp)
        )
        mock.post("https://api.kurobbs.com/forum/getPostDetail").mock(
            return_value=httpx.Response(200, json=bbs_detail_resp)
        )
        mock.get("https://www.pockettactics.com/punishing-gray-raven/codes").mock(
            return_value=httpx.Response(200, text="<html></html>")
        )

        async with httpx.AsyncClient() as client:
            adapter = PGRAdapter(client=client, llm=None, now=now)
            codes = await adapter.fetch_codes()
            maint = await adapter.fetch_maintenance()

    by_code = {c.code: c for c in codes}
    assert set(by_code) == {"PGR7ANNI01", "PGR7ANNI02", "PGRBBS01"}
    assert by_code["PGR7ANNI01"].source_url == "https://pns.kurogames.com/news/5690"
    assert by_code["PGR7ANNI01"].expire_at == datetime(2026, 12, 5, 23, 59, tzinfo=CN_TZ)
    assert by_code["PGRBBS01"].source_url == "https://www.kurobbs.com/pns/post/157000111"
    assert by_code["PGRBBS01"].expire_at == datetime(2026, 12, 1, 23, 59, tzinfo=CN_TZ)
    assert any(c.code == "PGRBBS01" for c, _ in adapter.official_issues) == bool(author_uid)

    assert len(maint) == 1
    assert maint[0].game_id == "pgr"
    assert maint[0].start_time == datetime(2026, 11, 5, 5, 0, tzinfo=CN_TZ)
    assert maint[0].end_time == datetime(2026, 11, 5, 11, 0, tzinfo=CN_TZ)
    assert maint[0].end_time_estimated is False
    assert "黑卡 * 800" in maint[0].compensation
    assert maint[0].source_url == "https://pns.kurogames.com/news/5682"


async def test_pgr_adapter_falls_back_to_kurobbs_when_cdn_fails() -> None:
    now = datetime(2026, 11, 22, 20, 0, tzinfo=CN_TZ)
    bbs_list_resp = {
        "code": 200,
        "data": {
            "postList": [
                {
                    "postId": "157000222",
                    "userId": "10001001",
                    "userName": "战双帕弥什",
                    "postTitle": "《流光抛诸寰宇》版本更新公告",
                    "createTimestamp": int(now.timestamp() * 1000),
                },
                {
                    "postId": "157000333",
                    "userId": "10001001",
                    "userName": "战双帕弥什",
                    "postTitle": "特别节目兑换码汇总",
                    "createTimestamp": int(now.timestamp() * 1000),
                },
            ]
        },
    }

    def detail_side_effect(request: httpx.Request) -> httpx.Response:
        body = request.content.decode("utf-8")
        if "157000222" in body:
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "data": {
                        "postDetail": {
                            "postId": "157000222",
                            "postTitle": "《流光抛诸寰宇》版本更新公告",
                            "postContent": [
                                {
                                    "contentType": 1,
                                    "content": (
                                        "我们将于2026年11月5日05:00 - 11:00进行停服维护。"
                                        "\n补偿内容：黑卡 * 800"
                                    ),
                                }
                            ],
                        }
                    },
                },
            )
        return httpx.Response(
            200,
            json={
                "code": 200,
                "data": {
                    "postDetail": {
                        "postId": "157000333",
                        "postTitle": "特别节目兑换码汇总",
                        "postContent": [
                            {"contentType": 1, "content": "兑换码：PGRBACKUP1：黑卡*100"}
                        ],
                    }
                },
            },
        )

    with respx.mock() as mock:
        mock.get(PGR_MENU_URL).mock(return_value=httpx.Response(500, text="cdn down"))
        mock.post("https://api.kurobbs.com/forum/companyEvent/findEventList").mock(
            return_value=httpx.Response(500, text="fallback to list")
        )
        mock.post("https://api.kurobbs.com/forum/list").mock(
            return_value=httpx.Response(200, json=bbs_list_resp)
        )
        mock.post("https://api.kurobbs.com/forum/getPostDetail").mock(
            side_effect=detail_side_effect
        )
        mock.get("https://www.pockettactics.com/punishing-gray-raven/codes").mock(
            return_value=httpx.Response(500, text="pt down")
        )

        async with httpx.AsyncClient() as client:
            adapter = PGRAdapter(client=client, llm=None, now=now)
            codes = await adapter.fetch_codes()
            maint = await adapter.fetch_maintenance()

    assert [c.code for c in codes] == ["PGRBACKUP1"]
    assert len(maint) == 1
    assert maint[0].source_url == "https://www.kurobbs.com/pns/post/157000222"
    assert maint[0].start_time == datetime(2026, 11, 5, 5, 0, tzinfo=CN_TZ)


async def test_pgr_adapter_tolerates_kurobbs_failure_when_cdn_succeeds() -> None:
    now = datetime(2026, 11, 22, 20, 0, tzinfo=CN_TZ)
    menu = json.loads((FIXTURES / "pgr_article_menu.json").read_text(encoding="utf-8"))
    maint_art = json.loads((FIXTURES / "pgr_maint_article.json").read_text(encoding="utf-8"))
    code_art = json.loads((FIXTURES / "pgr_code_article.json").read_text(encoding="utf-8"))

    with respx.mock() as mock:
        mock.get(PGR_MENU_URL).mock(return_value=httpx.Response(200, json=menu))
        mock.get(PGR_ARTICLE_5682_URL).mock(return_value=httpx.Response(200, json=maint_art))
        mock.get(PGR_ARTICLE_5690_URL).mock(return_value=httpx.Response(200, json=code_art))
        mock.post("https://api.kurobbs.com/forum/companyEvent/findEventList").mock(
            return_value=httpx.Response(500, text="kurobbs down")
        )
        mock.post("https://api.kurobbs.com/forum/list").mock(
            return_value=httpx.Response(500, text="kurobbs down")
        )
        mock.get("https://www.pockettactics.com/punishing-gray-raven/codes").mock(
            return_value=httpx.Response(500, text="pt down")
        )

        async with httpx.AsyncClient() as client:
            adapter = PGRAdapter(client=client, llm=None, now=now)
            codes = await adapter.fetch_codes()
            maint = await adapter.fetch_maintenance()

    assert [c.code for c in codes] == ["PGR7ANNI01", "PGR7ANNI02"]
    assert len(maint) == 1


async def test_pgr_adapter_all_fail_raises_runtime_error_and_caches_menu() -> None:
    now = datetime(2026, 11, 22, 20, 0, tzinfo=CN_TZ)
    with respx.mock() as mock:
        mock.get(PGR_MENU_URL).mock(return_value=httpx.Response(500))
        mock.post("https://api.kurobbs.com/forum/companyEvent/findEventList").mock(
            return_value=httpx.Response(500)
        )
        mock.post("https://api.kurobbs.com/forum/list").mock(return_value=httpx.Response(500))
        mock.get("https://www.pockettactics.com/punishing-gray-raven/codes").mock(
            return_value=httpx.Response(500)
        )

        async with httpx.AsyncClient() as client:
            adapter = PGRAdapter(client=client, llm=None, now=now)
            with pytest.raises(RuntimeError, match="所有兑换码数据源均抓取失败"):
                await adapter.fetch_codes()
            with pytest.raises(RuntimeError, match="所有维护公告数据源均抓取失败"):
                await adapter.fetch_maintenance()

    menu = json.loads((FIXTURES / "pgr_article_menu.json").read_text(encoding="utf-8"))
    with respx.mock() as mock:
        menu_route = mock.get(PGR_MENU_URL).mock(return_value=httpx.Response(200, json=menu))
        mock.get(PGR_ARTICLE_5682_URL).mock(return_value=httpx.Response(500))
        mock.get(PGR_ARTICLE_5690_URL).mock(return_value=httpx.Response(500))
        mock.post("https://api.kurobbs.com/forum/companyEvent/findEventList").mock(
            return_value=httpx.Response(200, json={"code": 200, "data": {"list": []}})
        )
        mock.post("https://api.kurobbs.com/forum/list").mock(
            return_value=httpx.Response(200, json={"code": 200, "data": {"postList": []}})
        )
        mock.get("https://www.pockettactics.com/punishing-gray-raven/codes").mock(
            return_value=httpx.Response(200, text="<html></html>")
        )

        async with httpx.AsyncClient() as client:
            adapter = PGRAdapter(client=client, llm=None, now=now)
            codes = await adapter.fetch_codes()
            maint = await adapter.fetch_maintenance()

    assert menu_route.call_count == 1
    assert codes == []
    assert maint == []


async def test_pgr_find_event_list_primary_and_pockettactics_global_codes() -> None:
    now = datetime(2026, 12, 15, 12, 0, tzinfo=CN_TZ)
    event_list_resp = {
        "code": 200,
        "data": {
            "list": [
                {
                    "postId": "1582042071",
                    "postTitle": "七周年特别节目直播兑换码福利",
                    "publishTime": int(now.timestamp() * 1000),
                }
            ]
        },
    }
    detail_resp = {
        "code": 200,
        "data": {
            "postDetail": {
                "postId": "1582042071",
                "postTitle": "七周年特别节目直播兑换码福利",
                "postContent": [
                    {"contentType": 1, "content": "兑换码：PGR7EVENT1：黑卡×250"},
                    {"contentType": 1, "content": "有效期至2026年12月31日 23:59"},
                ],
            }
        },
    }
    pgr_pt_html = (
        "<html><body>"
        "<p>We update this Punishing Gray Raven code list with all active and expired codes.</p>"
        "<h2>Here are the latest Punishing Gray Raven codes</h2>"
        "<p><strong>Active codes:</strong></p>"
        "<ul>"
        "<li><strong>pbnia6p0g</strong> - 100 black cards</li>"
        "<li><strong>pbsz5dd0g</strong> - 30k overclock</li>"
        "</ul>"
        "<p><strong>Expired codes:</strong></p>"
        "<ul><li>C2b83fm30g</li></ul>"
        "</body></html>"
    )

    with respx.mock(assert_all_called=False) as mock:
        mock.get(PGR_MENU_URL).mock(return_value=httpx.Response(200, json=[]))
        ev_route = mock.post("https://api.kurobbs.com/forum/companyEvent/findEventList").mock(
            return_value=httpx.Response(200, json=event_list_resp)
        )
        list_route = mock.post("https://api.kurobbs.com/forum/list").mock(
            return_value=httpx.Response(200, json={"code": 200, "data": {"postList": []}})
        )
        mock.post("https://api.kurobbs.com/forum/getPostDetail").mock(
            return_value=httpx.Response(200, json=detail_resp)
        )
        mock.get("https://www.pockettactics.com/punishing-gray-raven/codes").mock(
            return_value=httpx.Response(200, text=pgr_pt_html)
        )

        async with httpx.AsyncClient() as client:
            adapter = PGRAdapter(client=client, llm=None, now=now)
            codes = await adapter.fetch_codes()

    assert ev_route.call_count == 1
    # findEventList returned official posts -> legacy forum/list must not be called
    assert list_route.call_count == 0
    by_key = {(c.code, c.server): c for c in codes}
    assert ("PGR7EVENT1", "cn") in by_key
    assert ("PBNIA6P0G", "global") in by_key
    assert ("PBSZ5DD0G", "global") in by_key
    assert ("C2B83FM30G", "global") not in by_key


async def test_ww_ali213_generic_guide_and_inline_mixed_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.adapters import _web_utils as web_utils_mod
    from src.adapters.wuthering_waves import (
        WW_ALI213_SEARCH_URL,
        WW_PRYDWEN_CODES_URL,
        WutheringWavesAdapter,
    )

    ww_menu_url = WutheringWavesAdapter.article_menu_url

    now = datetime(2026, 12, 15, 12, 0, tzinfo=CN_TZ)
    monkeypatch.setattr(web_utils_mod, "_ALI213_NEXT_ALLOWED_MONO", 0.0)

    # Case 1: Generic non-livestream guide with untagged WUTHERINGGIFT -> CN must be EMPTY!
    search_generic = (
        '<ul class="glList"><li>'
        '<a href="https://m.ali213.net/news/gl2612/1839001.html" class="glTitle">'
        "鸣潮最新可用兑换码汇总2026</a>"
        '<span class="glLinkTime">2026-12-14</span>'
        "</li></ul>"
    )
    detail_generic = (
        '<div class="contentbox">'
        "<p>鸣潮长期可用礼包码分享</p>"
        "<p>兑换码：WUTHERINGGIFT</p>"
        "</div>"
    )

    with respx.mock(assert_all_called=False) as mock:
        mock.get(ww_menu_url).mock(return_value=httpx.Response(200, json=[]))
        mock.post("https://api.kurobbs.com/forum/companyEvent/findEventList").mock(
            return_value=httpx.Response(200, json={"code": 200, "data": {"list": []}})
        )
        mock.post("https://api.kurobbs.com/forum/list").mock(
            return_value=httpx.Response(200, json={"code": 200, "data": {"postList": []}})
        )
        mock.get(WW_PRYDWEN_CODES_URL).mock(return_value=httpx.Response(200, text="<html></html>"))
        mock.get(WW_ALI213_SEARCH_URL).mock(return_value=httpx.Response(200, text=search_generic))
        mock.get("https://m.ali213.net/news/gl2612/1839001.html").mock(
            return_value=httpx.Response(200, text=detail_generic)
        )

        async with httpx.AsyncClient() as client:
            adapter = WutheringWavesAdapter(client=client, llm=None, now=now)
            codes_generic = await adapter.fetch_codes()

    cn_generic = [c for c in codes_generic if c.server == "cn"]
    assert cn_generic == []

    # Case 2: Livestream guide with 、/。 mixed inline codes -> only universal kept, global excluded
    monkeypatch.setattr(web_utils_mod, "_ALI213_NEXT_ALLOWED_MONO", 0.0)
    search_live = (
        '<ul class="glList"><li>'
        '<a href="https://m.ali213.net/news/gl2612/1839002.html" class="glTitle">'
        "鸣潮4.0前瞻兑换码大全</a>"
        '<span class="glLinkTime">2026-12-14</span>'
        "</li></ul>"
    )
    detail_live = (
        '<div class="contentbox">'
        "<p>兑换码1：CRAZYPUKALAND（国服/国际服通用）、兑换码2：COMEBACK（国际服）</p>"
        "<p>兑换码3：WWLIVECN88（国服/国际服通用）。兑换码4：GLOBALONLY99（国际服）</p>"
        "</div>"
    )

    with respx.mock(assert_all_called=False) as mock:
        mock.get(ww_menu_url).mock(return_value=httpx.Response(200, json=[]))
        mock.post("https://api.kurobbs.com/forum/companyEvent/findEventList").mock(
            return_value=httpx.Response(200, json={"code": 200, "data": {"list": []}})
        )
        mock.post("https://api.kurobbs.com/forum/list").mock(
            return_value=httpx.Response(200, json={"code": 200, "data": {"postList": []}})
        )
        mock.get(WW_PRYDWEN_CODES_URL).mock(return_value=httpx.Response(200, text="<html></html>"))
        mock.get(WW_ALI213_SEARCH_URL).mock(return_value=httpx.Response(200, text=search_live))
        mock.get("https://m.ali213.net/news/gl2612/1839002.html").mock(
            return_value=httpx.Response(200, text=detail_live)
        )

        async with httpx.AsyncClient() as client:
            adapter = WutheringWavesAdapter(client=client, llm=None, now=now)
            codes_live = await adapter.fetch_codes()

    cn_live_codes = {c.code for c in codes_live if c.server == "cn"}
    assert cn_live_codes == {"CRAZYPUKALAND", "WWLIVECN88"}
    assert "COMEBACK" not in cn_live_codes
    assert "GLOBALONLY99" not in cn_live_codes

    # Case 3: Partially tagged inline list WITHOUT any "国际服" keyword anywhere
    monkeypatch.setattr(web_utils_mod, "_ALI213_NEXT_ALLOWED_MONO", 0.0)
    search_partial = (
        '<ul class="glList"><li>'
        '<a href="https://m.ali213.net/news/gl2612/1839003.html" class="glTitle">'
        "鸣潮最新兑换码大全</a>"
        '<span class="glLinkTime">2026-12-14</span>'
        "</li></ul>"
    )
    detail_partial = (
        '<div class="contentbox">'
        "<p>兑换码1：CNONLY99（国服）、兑换码2：WUTHERINGGIFT</p>"
        "</div>"
    )

    with respx.mock(assert_all_called=False) as mock:
        mock.get(ww_menu_url).mock(return_value=httpx.Response(200, json=[]))
        mock.post("https://api.kurobbs.com/forum/companyEvent/findEventList").mock(
            return_value=httpx.Response(200, json={"code": 200, "data": {"list": []}})
        )
        mock.post("https://api.kurobbs.com/forum/list").mock(
            return_value=httpx.Response(200, json={"code": 200, "data": {"postList": []}})
        )
        mock.get(WW_PRYDWEN_CODES_URL).mock(return_value=httpx.Response(200, text="<html></html>"))
        mock.get(WW_ALI213_SEARCH_URL).mock(return_value=httpx.Response(200, text=search_partial))
        mock.get("https://m.ali213.net/news/gl2612/1839003.html").mock(
            return_value=httpx.Response(200, text=detail_partial)
        )

        async with httpx.AsyncClient() as client:
            adapter = WutheringWavesAdapter(client=client, llm=None, now=now)
            codes_partial = await adapter.fetch_codes()

    cn_partial_codes = {c.code for c in codes_partial if c.server == "cn"}
    assert cn_partial_codes == {"CNONLY99"}
    assert "WUTHERINGGIFT" not in cn_partial_codes
