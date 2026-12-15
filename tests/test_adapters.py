from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import httpx
import pytest
import respx

from src.adapters import discover_adapters
from src.adapters.wuthering_waves import WutheringWavesAdapter
from src.adapters.zzz import ZZZAdapter
from src.config import CN_TZ

FIXTURES = Path(__file__).parent / "fixtures"


def test_discover_adapters_finds_both_games() -> None:
    adapters = discover_adapters()
    ids = [a.game_id for a in adapters]
    assert ids == [
        "arknights",
        "blue_archive",
        "endfield",
        "genshin",
        "hsr",
        "nikke",
        "nte",
        "pgr",
        "wuthering_waves",
        "zzz",
    ]
    names = {a.__name__ for a in adapters}
    assert "BaseHoyoverseAdapter" not in names
    assert "BaseKuroAdapter" not in names


async def test_ww_adapter_parses_cdn_and_tolerates_kurobbs_failure() -> None:
    now = datetime(2026, 11, 28, 22, 0, tzinfo=CN_TZ)
    menu = json.loads((FIXTURES / "ww_article_menu.json").read_text(encoding="utf-8"))
    maint_art = json.loads((FIXTURES / "ww_maint_article.json").read_text(encoding="utf-8"))
    code_art = json.loads((FIXTURES / "ww_code_article.json").read_text(encoding="utf-8"))

    with respx.mock() as mock:
        mock.get(
            "https://media-cdn-mingchao.kurogame.com/akiwebsite/website2.0/json/G152/zh/ArticleMenu.json"
        ).mock(return_value=httpx.Response(200, json=menu))
        mock.get(
            "https://media-cdn-mingchao.kurogame.com/akiwebsite/website2.0/json/G152/zh/article/5723.json"
        ).mock(return_value=httpx.Response(200, json=maint_art))
        mock.get(
            "https://media-cdn-mingchao.kurogame.com/akiwebsite/website2.0/json/G152/zh/article/5730.json"
        ).mock(return_value=httpx.Response(200, json=code_art))
        # Simulate KuroBBS 500 error -> adapter still returns CDN data
        mock.post("https://api.kurobbs.com/forum/companyEvent/findEventList").mock(
            return_value=httpx.Response(500, text="server down")
        )
        mock.post("https://api.kurobbs.com/forum/list").mock(
            return_value=httpx.Response(500, text="server down")
        )
        mock.get("https://www.prydwen.gg/wuthering-waves/codes").mock(
            return_value=httpx.Response(500, text="prydwen down")
        )
        mock.get(
            "https://hw-media-cdn-mingchao.kurogame.com/akiwebsite/website2.0/json/G152/zh-tw/ArticleMenu.json"
        ).mock(return_value=httpx.Response(500, text="tw down"))
        mock.get(
            "https://hw-media-cdn-mingchao.kurogame.com/akiwebsite/website2.0/json/G152/en/ArticleMenu.json"
        ).mock(return_value=httpx.Response(500, text="en down"))

        async with httpx.AsyncClient() as client:
            adapter = WutheringWavesAdapter(client=client, llm=None, now=now)
            codes = await adapter.fetch_codes()
            maint = await adapter.fetch_maintenance()

    assert [c.code for c in codes] == ["WW38LIVE01", "WW38LIVE02"]
    assert codes[0].expire_at == datetime(2026, 12, 5, 23, 59, tzinfo=CN_TZ)
    assert len(maint) == 1
    assert maint[0].version == "3.8"
    assert maint[0].start_time == datetime(2026, 11, 12, 4, 0, tzinfo=CN_TZ)
    assert maint[0].end_time == datetime(2026, 11, 12, 11, 0, tzinfo=CN_TZ)
    assert "星声*300" in maint[0].compensation


async def test_zzz_adapter_parses_ann_and_miyolive_with_related_expiry() -> None:
    now = datetime(2026, 11, 20, 20, 0, tzinfo=CN_TZ)
    ann_content = json.loads((FIXTURES / "zzz_ann_content.json").read_text(encoding="utf-8"))

    user_posts = {
        "retcode": 0,
        "data": {
            "list": [
                {
                    "post": {
                        "post_id": "79679825",
                        "subject": "《绝区零》3.4 版本「长日终尽」前瞻特别节目",
                        "created_at": int(now.timestamp()),
                        "content": "前往直播间 https://webstatic.mihoyo.com/bbs/event/live/index.html?act_id=ea20261120test",
                    }
                },
                {
                    "post": {
                        "post_id": "79679827",
                        "subject": "情报总览丨《绝区零》3.4 版本「长日终尽」",
                        "created_at": int(now.timestamp()),
                        "content": (
                            "本次特别节目中的兑换码将于11月22日 23:59:59失效，记得尽快兑换哦~"
                        ),
                    }
                },
            ]
        },
    }

    with respx.mock() as mock:
        mock.get(
            "https://announcement-api.mihoyo.com/common/nap_cn/announcement/api/getAnnContent"
        ).mock(return_value=httpx.Response(200, json=ann_content))
        mock.get("https://bbs-api.miyoushe.com/post/wapi/userPost").mock(
            return_value=httpx.Response(200, json=user_posts)
        )
        mock.get("https://bbs-api.miyoushe.com/painter/wapi/getNewsList").mock(
            return_value=httpx.Response(200, json={"retcode": 0, "data": {"list": []}})
        )
        mock.get("https://bbs-api.miyoushe.com/post/wapi/getPostFull").mock(
            side_effect=lambda req: httpx.Response(
                200,
                json={
                    "retcode": 0,
                    "data": {
                        "post": {
                            "post": next(
                                x["post"]
                                for x in user_posts["data"]["list"]
                                if x["post"]["post_id"] == req.url.params.get("post_id")
                            )
                        }
                    },
                },
            )
        )
        mock.get("https://api-takumi.mihoyo.com/event/miyolive/index").mock(
            return_value=httpx.Response(
                200,
                json={
                    "retcode": 0,
                    "data": {"live": {"title": "绝区零3.4前瞻", "code_ver": "ver34"}},
                },
            )
        )
        mock.get("https://api-takumi-static.mihoyo.com/event/miyolive/refreshCode").mock(
            return_value=httpx.Response(
                200,
                json={
                    "retcode": 0,
                    "data": {
                        "code_list": [
                            {"code": "ZZZ34GIFT", "title": "<span>菲林×300</span>"},
                            {"code": "", "title": "未公布"},
                        ]
                    },
                },
            )
        )
        # Simulate HoYoLAB 500 error -> CN data still succeeds
        mock.get("https://bbs-api-os.hoyolab.com/community/post/wapi/getNewsList").mock(
            return_value=httpx.Response(500, text="hoyolab err")
        )
        mock.get("https://www.prydwen.gg/zenless/codes").mock(
            return_value=httpx.Response(500, text="prydwen err")
        )

        async with httpx.AsyncClient() as client:
            adapter = ZZZAdapter(client=client, llm=None, now=now)
            codes = await adapter.fetch_codes()
            maint = await adapter.fetch_maintenance()

    assert len(codes) == 1
    assert codes[0].code == "ZZZ34GIFT"
    assert codes[0].channel == "前瞻直播"
    assert codes[0].rewards == "菲林×300"
    assert codes[0].expire_at == datetime(2026, 11, 22, 23, 59, 59, tzinfo=CN_TZ)
    assert len(maint) == 1
    assert maint[0].version == "3.3"
    assert maint[0].start_time == datetime(2026, 10, 21, 6, 0, tzinfo=CN_TZ)
    assert maint[0].end_time == datetime(2026, 10, 21, 11, 0, tzinfo=CN_TZ)
    assert maint[0].end_time_estimated is False
    assert "菲林*300" in maint[0].compensation


async def test_ww_adapter_raises_when_all_sources_fail_and_caches_menu(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.adapters import _web_utils as web_utils_mod
    from src.adapters.wuthering_waves import WW_ALI213_SEARCH_URL

    monkeypatch.setattr(web_utils_mod, "_ALI213_MIN_INTERVAL_SEC", 0.0)
    monkeypatch.setattr(web_utils_mod, "_ALI213_NEXT_ALLOWED_MONO", 0.0)

    now = datetime(2026, 11, 28, 22, 0, tzinfo=CN_TZ)
    with respx.mock() as mock:
        mock.get(
            "https://media-cdn-mingchao.kurogame.com/akiwebsite/website2.0/json/G152/zh/ArticleMenu.json"
        ).mock(return_value=httpx.Response(500, text="cdn down"))
        mock.post("https://api.kurobbs.com/forum/companyEvent/findEventList").mock(
            return_value=httpx.Response(500, text="kurobbs down")
        )
        mock.post("https://api.kurobbs.com/forum/list").mock(
            return_value=httpx.Response(500, text="kurobbs down")
        )
        mock.get("https://www.prydwen.gg/wuthering-waves/codes").mock(
            return_value=httpx.Response(500, text="prydwen down")
        )
        mock.get(WW_ALI213_SEARCH_URL).mock(return_value=httpx.Response(500, text="ali213 down"))
        mock.get(
            "https://hw-media-cdn-mingchao.kurogame.com/akiwebsite/website2.0/json/G152/zh-tw/ArticleMenu.json"
        ).mock(return_value=httpx.Response(500, text="tw down"))
        mock.get(
            "https://hw-media-cdn-mingchao.kurogame.com/akiwebsite/website2.0/json/G152/en/ArticleMenu.json"
        ).mock(return_value=httpx.Response(500, text="en down"))

        async with httpx.AsyncClient() as client:
            adapter = WutheringWavesAdapter(client=client, llm=None, now=now)
            with pytest.raises(RuntimeError, match="所有兑换码数据源均抓取失败"):
                await adapter.fetch_codes()
            with pytest.raises(RuntimeError, match="所有维护公告数据源均抓取失败"):
                await adapter.fetch_maintenance()

    # Single-run list caching & detail failure tolerance
    menu = json.loads((FIXTURES / "ww_article_menu.json").read_text(encoding="utf-8"))
    with respx.mock() as mock:
        menu_route = mock.get(
            "https://media-cdn-mingchao.kurogame.com/akiwebsite/website2.0/json/G152/zh/ArticleMenu.json"
        ).mock(return_value=httpx.Response(200, json=menu))
        mock.get(
            "https://media-cdn-mingchao.kurogame.com/akiwebsite/website2.0/json/G152/zh/article/5723.json"
        ).mock(return_value=httpx.Response(500, text="detail fail"))
        mock.get(
            "https://media-cdn-mingchao.kurogame.com/akiwebsite/website2.0/json/G152/zh/article/5730.json"
        ).mock(return_value=httpx.Response(500, text="detail fail"))
        mock.post("https://api.kurobbs.com/forum/companyEvent/findEventList").mock(
            return_value=httpx.Response(200, json={"code": 200, "data": {"list": []}})
        )
        mock.post("https://api.kurobbs.com/forum/list").mock(
            return_value=httpx.Response(200, json={"code": 200, "data": {"postList": []}})
        )
        mock.get("https://www.prydwen.gg/wuthering-waves/codes").mock(
            return_value=httpx.Response(200, text="<html></html>")
        )
        mock.get(WW_ALI213_SEARCH_URL).mock(return_value=httpx.Response(200, text="<html></html>"))
        mock.get(
            "https://hw-media-cdn-mingchao.kurogame.com/akiwebsite/website2.0/json/G152/zh-tw/ArticleMenu.json"
        ).mock(return_value=httpx.Response(200, json=[]))
        mock.get(
            "https://hw-media-cdn-mingchao.kurogame.com/akiwebsite/website2.0/json/G152/en/ArticleMenu.json"
        ).mock(return_value=httpx.Response(200, json=[]))

        async with httpx.AsyncClient() as client:
            adapter = WutheringWavesAdapter(client=client, llm=None, now=now)
            codes = await adapter.fetch_codes()
            maint = await adapter.fetch_maintenance()

    assert menu_route.call_count == 1
    assert codes == []
    assert maint == []


async def test_ww_global_g152_maint_prydwen_livestream_sync_and_ali213(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.adapters import _web_utils as web_utils_mod
    from src.adapters.wuthering_waves import WW_ALI213_SEARCH_URL

    monkeypatch.setattr(web_utils_mod, "_ALI213_MIN_INTERVAL_SEC", 0.0)
    monkeypatch.setattr(web_utils_mod, "_ALI213_NEXT_ALLOWED_MONO", 0.0)

    now = datetime(2026, 12, 12, 20, 0, tzinfo=CN_TZ)
    prydwen_html = (
        '<article class="code-card" data-code="WUTHERINGGIFT" data-code-group="general" '
        'data-expires-at="" data-manually-expired="false" data-state="active">'
        '<p class="code-rewards"><span class="code-reward"><span>Astrite ×50</span></span></p>'
        "</article>"
        '<article class="code-card" data-code="NEWFEDERATION" data-code-group="livestream" '
        'data-expires-at="2026-12-13T15:59:00Z" data-manually-expired="false" data-state="active">'
        '<p class="code-rewards"><span class="code-reward"><span>Astrite ×100</span></span></p>'
        "</article>"
    )
    tw_menu = [
        {
            "articleId": 5708,
            "articleTitle": "《鳴潮》3.8版本更新維護預告",
            "startTime": "2026-11-07 16:00:00",
        }
    ]
    tw_detail = {
        "articleContent": (
            "<p>【維護時間&補償說明】</p>"
            "<p>✦更新維護時間:2026年11月12日04:00 ~ 2026年11月12日11:00(UTC+8)</p>"
            "<p>✦更新維護補償:星聲*300、結晶溶劑*2</p>"
            "<p>✦補償領取條件:2026年11月12日04:00(UTC+8)前創建角色</p>"
        )
    }

    with respx.mock(assert_all_called=False) as mock:
        mock.get(
            "https://media-cdn-mingchao.kurogame.com/akiwebsite/website2.0/json/G152/zh/ArticleMenu.json"
        ).mock(return_value=httpx.Response(200, json=[]))
        mock.post("https://api.kurobbs.com/forum/companyEvent/findEventList").mock(
            return_value=httpx.Response(200, json={"code": 200, "data": {"list": []}})
        )
        mock.post("https://api.kurobbs.com/forum/list").mock(
            return_value=httpx.Response(200, json={"code": 200, "data": {"postList": []}})
        )
        mock.get("https://www.prydwen.gg/wuthering-waves/codes").mock(
            return_value=httpx.Response(200, text=prydwen_html)
        )
        # Ali213 empty -> Prydwen livestream code syncs to CN, WUTHERINGGIFT stays global-only
        mock.get(WW_ALI213_SEARCH_URL).mock(return_value=httpx.Response(200, text="<html></html>"))
        mock.get(
            "https://hw-media-cdn-mingchao.kurogame.com/akiwebsite/website2.0/json/G152/zh-tw/ArticleMenu.json"
        ).mock(return_value=httpx.Response(200, json=tw_menu))
        mock.get(
            "https://hw-media-cdn-mingchao.kurogame.com/akiwebsite/website2.0/json/G152/zh-tw/article/5708.json"
        ).mock(return_value=httpx.Response(200, json=tw_detail))

        async with httpx.AsyncClient() as client:
            adapter = WutheringWavesAdapter(client=client, llm=None, now=now)
            codes = await adapter.fetch_codes()
            maint = await adapter.fetch_maintenance()

    by_key = {(c.code, c.server): c for c in codes}
    assert ("WUTHERINGGIFT", "global") in by_key
    assert ("WUTHERINGGIFT", "cn") not in by_key
    assert ("NEWFEDERATION", "global") in by_key
    assert ("NEWFEDERATION", "cn") in by_key
    assert by_key[("NEWFEDERATION", "cn")].channel == "前瞻直播"

    assert len(maint) == 1
    assert maint[0].server == "global"
    assert maint[0].version == "3.8"
    assert maint[0].start_time == datetime(2026, 11, 12, 4, 0, tzinfo=CN_TZ)
    assert maint[0].end_time == datetime(2026, 11, 12, 11, 0, tzinfo=CN_TZ)
    assert "星聲*300" in maint[0].compensation


async def test_zzz_adapter_all_fail_unrelated_expiry_and_url_upgrade() -> None:
    now = datetime(2026, 11, 20, 20, 0, tzinfo=CN_TZ)

    # 1. All sources fail -> raise RuntimeError
    with respx.mock() as mock:
        mock.get(
            "https://announcement-api.mihoyo.com/common/nap_cn/announcement/api/getAnnContent"
        ).mock(return_value=httpx.Response(500))
        mock.get("https://bbs-api.miyoushe.com/post/wapi/userPost").mock(
            return_value=httpx.Response(500)
        )
        mock.get("https://bbs-api.miyoushe.com/painter/wapi/getNewsList").mock(
            return_value=httpx.Response(500)
        )
        mock.get("https://bbs-api-os.hoyolab.com/community/post/wapi/getNewsList").mock(
            return_value=httpx.Response(500)
        )
        mock.get("https://www.prydwen.gg/zenless/codes").mock(
            return_value=httpx.Response(500)
        )

        async with httpx.AsyncClient() as client:
            adapter = ZZZAdapter(client=client, llm=None, now=now)
            with pytest.raises(RuntimeError, match="所有兑换码数据源均抓取失败"):
                await adapter.fetch_codes()
            with pytest.raises(RuntimeError, match="所有维护公告数据源均抓取失败"):
                await adapter.fetch_maintenance()

    # 2. Unrelated activity signup deadline must NOT leak to miyolive code + L5 URL upgrade
    ann_content = json.loads((FIXTURES / "zzz_ann_content.json").read_text(encoding="utf-8"))
    user_posts = {
        "retcode": 0,
        "data": {
            "list": [
                {
                    "post": {
                        "post_id": "79679825",
                        "subject": "《绝区零》3.4 版本前瞻特别节目",
                        "created_at": int(now.timestamp()),
                        "content": "act_id=ea20261120test",
                    }
                },
                {
                    "post": {
                        "post_id": "79679828",
                        "subject": "前瞻福利创作征集活动",
                        "created_at": int(now.timestamp()),
                        "content": "投稿报名截止时间：12月15日 23:59。",
                    }
                },
            ]
        },
    }
    maint_news = {
        "retcode": 0,
        "data": {
            "list": [
                {
                    "post": {
                        "post_id": "99001122",
                        "subject": "3.3版本「重返天空的旅程」更新公告",
                        "created_at": int(now.timestamp()),
                        "content": "<p>【更新开始时间】</p><p>2026/10/21 06:00</p>",
                    }
                }
            ]
        },
    }

    with respx.mock() as mock:
        mock.get(
            "https://announcement-api.mihoyo.com/common/nap_cn/announcement/api/getAnnContent"
        ).mock(return_value=httpx.Response(200, json=ann_content))
        mock.get("https://bbs-api.miyoushe.com/post/wapi/userPost").mock(
            return_value=httpx.Response(200, json=user_posts)
        )
        news_route = mock.get("https://bbs-api.miyoushe.com/painter/wapi/getNewsList").mock(
            side_effect=lambda req: httpx.Response(
                200,
                json=maint_news
                if req.url.params.get("type") == "1"
                else {"retcode": 0, "data": {"list": []}},
            )
        )
        mock.get("https://bbs-api.miyoushe.com/post/wapi/getPostFull").mock(
            return_value=httpx.Response(500, text="detail down")
        )
        mock.get("https://api-takumi.mihoyo.com/event/miyolive/index").mock(
            return_value=httpx.Response(
                200,
                json={
                    "retcode": 0,
                    "data": {"live": {"title": "绝区零3.4前瞻", "code_ver": "ver34"}},
                },
            )
        )
        mock.get("https://api-takumi-static.mihoyo.com/event/miyolive/refreshCode").mock(
            return_value=httpx.Response(
                200,
                json={
                    "retcode": 0,
                    "data": {"code_list": [{"code": "ZZZ34GIFT", "title": "菲林×300"}]},
                },
            )
        )
        mock.get("https://bbs-api-os.hoyolab.com/community/post/wapi/getNewsList").mock(
            return_value=httpx.Response(200, json={"retcode": 0, "data": {"list": []}})
        )
        mock.get("https://www.prydwen.gg/zenless/codes").mock(
            return_value=httpx.Response(200, text="<html></html>")
        )

        async with httpx.AsyncClient() as client:
            adapter = ZZZAdapter(client=client, llm=None, now=now)
            codes = await adapter.fetch_codes()
            maint = await adapter.fetch_maintenance()

    # type=1 news list cached across fetch_codes & fetch_maintenance (1 call per type = 3 total)
    assert news_route.call_count == 3
    assert len(codes) == 1
    assert codes[0].expire_at is None
    assert len(maint) == 1
    assert maint[0].source_url == "https://www.miyoushe.com/zzz/article/99001122"


def test_discover_adapters_recursive_intermediate_base() -> None:
    import abc

    from src.adapters.base import BaseGameAdapter

    class _Intermediate(BaseGameAdapter, abc.ABC):
        pass

    class _Child(_Intermediate):
        game_id = "test_grandchild"
        display_name = "测试孙子类"

        async def fetch_codes(self):
            return []

        async def fetch_maintenance(self):
            return []

    _Child.__module__ = "src.adapters._test_virtual"
    try:
        adapters = discover_adapters()
        assert any(a.game_id == "test_grandchild" for a in adapters)
    finally:
        _Child.__module__ = __name__
