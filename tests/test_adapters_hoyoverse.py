from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import httpx
import pytest
import respx

from src.adapters import discover_adapters
from src.adapters.genshin import GenshinAdapter
from src.adapters.hoyoverse_base import BaseHoyoverseAdapter
from src.adapters.hsr import HSRAdapter
from src.config import CN_TZ

FIXTURES = Path(__file__).parent / "fixtures"


def test_discover_adapters_excludes_hoyoverse_base_and_includes_games() -> None:
    adapters = discover_adapters()
    assert BaseHoyoverseAdapter not in adapters
    by_id = {cls.game_id: cls for cls in adapters}
    assert {"genshin", "hsr", "zzz"}.issubset(by_id)
    assert by_id["genshin"].display_name == "原神"
    assert "ys" in by_id["genshin"].aliases
    assert by_id["genshin"].icon_filename == "genshin.png"
    assert by_id["hsr"].display_name == "崩坏：星穹铁道"
    assert "hsr" in by_id["hsr"].aliases
    assert by_id["hsr"].icon_filename == "hsr.png"


async def test_genshin_adapter_parses_cn_global_miyolive_and_maint_url_upgrade() -> None:
    now = datetime(2026, 11, 2, 20, 0, tzinfo=CN_TZ)
    ann_content = json.loads((FIXTURES / "genshin_ann_content.json").read_text(encoding="utf-8"))

    user_posts = {
        "retcode": 0,
        "data": {
            "list": [
                {
                    "post": {
                        "post_id": "79000101",
                        "subject": "《原神》7.2版本「坏灭肇始之时」前瞻特别节目",
                        "created_at": int(now.timestamp()),
                        "content": (
                            "前往直播间 "
                            "https://webstatic.mihoyo.com/bbs/event/live/index.html?act_id=ea20261102ys"
                        ),
                    }
                },
                {
                    "post": {
                        "post_id": "79000102",
                        "subject": "情报总览丨《原神》7.2版本",
                        "created_at": int(now.timestamp()),
                        "content": "本次前瞻兑换码将于11月4日 12:00失效，请旅行者及时兑换。",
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
                        "post_id": "79322732",
                        "subject": "「坏灭肇始之时」7.2版本更新说明",
                        "created_at": int(now.timestamp()),
                        "content": (
                            "<p>〓更新时间〓</p>"
                            "<p>2026/11/04 06:00开始，预计5个小时完成。</p>"
                        ),
                    }
                }
            ]
        },
    }
    hl_news = {
        "retcode": 0,
        "data": {
            "list": [
                {
                    "post": {
                        "post_id": "38000111",
                        "subject": "原神7.2版本前瞻特别节目兑换码",
                        "created_at": int(now.timestamp()),
                        "content": (
                            "<p>兑换码：GENSHINGL72（原石*100）</p>"
                            "<p>有效期至2026年11月4日 12:00</p>"
                        ),
                    }
                }
            ]
        },
    }

    with respx.mock() as mock:
        mock.get(
            "https://hk4e-ann-api.mihoyo.com/common/hk4e_cn/announcement/api/getAnnContent"
        ).mock(return_value=httpx.Response(200, json=ann_content))
        mock.get("https://bbs-api.miyoushe.com/post/wapi/userPost").mock(
            return_value=httpx.Response(200, json=user_posts)
        )
        mock.get("https://bbs-api.miyoushe.com/painter/wapi/getNewsList").mock(
            side_effect=lambda req: httpx.Response(
                200,
                json=maint_news
                if req.url.params.get("type") == "1"
                else {"retcode": 0, "data": {"list": []}},
            )
        )
        all_my_posts = {
            x["post"]["post_id"]: x["post"]
            for x in user_posts["data"]["list"] + maint_news["data"]["list"]
        }
        mock.get("https://bbs-api.miyoushe.com/post/wapi/getPostFull").mock(
            side_effect=lambda req: httpx.Response(
                200,
                json={
                    "retcode": 0,
                    "data": {"post": {"post": all_my_posts[req.url.params["post_id"]]}},
                },
            )
        )
        mock.get("https://api-takumi.mihoyo.com/event/miyolive/index").mock(
            return_value=httpx.Response(
                200,
                json={
                    "retcode": 0,
                    "data": {"live": {"title": "原神7.2前瞻", "code_ver": "ver72"}},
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
                            {"code": "YS72CODE1", "title": "<span>原石×100</span>"},
                            {"code": "YS72CODE2", "title": "大英雄的经验×5"},
                        ]
                    },
                },
            )
        )
        mock.get("https://bbs-api-os.hoyolab.com/community/post/wapi/getNewsList").mock(
            side_effect=lambda req: httpx.Response(
                200,
                json=hl_news
                if req.url.params.get("type") == "2"
                else {"retcode": 0, "data": {"list": []}},
            )
        )
        mock.get("https://bbs-api-os.hoyolab.com/community/post/wapi/getPostFull").mock(
            return_value=httpx.Response(
                200,
                json={"retcode": 0, "data": {"post": {"post": hl_news["data"]["list"][0]["post"]}}},
            )
        )

        async with httpx.AsyncClient() as client:
            adapter = GenshinAdapter(client=client, llm=None, now=now)
            codes = await adapter.fetch_codes()
            maint = await adapter.fetch_maintenance()

    by_code = {(c.code, c.server): c for c in codes}
    assert ("YS72CODE1", "cn") in by_code
    assert ("YS72CODE2", "cn") in by_code
    assert ("GENSHINGL72", "global") in by_code
    assert by_code[("YS72CODE1", "cn")].channel == "前瞻直播"
    assert by_code[("YS72CODE1", "cn")].expire_at == datetime(2026, 11, 4, 12, 0, tzinfo=CN_TZ)
    assert by_code[("GENSHINGL72", "global")].source_url == "https://www.hoyolab.com/article/38000111"

    assert len(maint) == 1
    assert maint[0].game_id == "genshin"
    assert maint[0].version == "7.2"
    assert maint[0].start_time == datetime(2026, 11, 4, 6, 0, tzinfo=CN_TZ)
    assert maint[0].end_time == datetime(2026, 11, 4, 11, 0, tzinfo=CN_TZ)
    assert maint[0].end_time_estimated is False
    assert "原石*300" in maint[0].compensation
    assert maint[0].source_url == "https://www.miyoushe.com/ys/article/79322732"


async def test_hsr_adapter_parses_cn_filters_cloud_notice_and_tolerates_hoyolab_failure() -> None:
    now = datetime(2026, 11, 9, 20, 0, tzinfo=CN_TZ)
    ann_content = json.loads((FIXTURES / "hsr_ann_content.json").read_text(encoding="utf-8"))

    user_posts = {
        "retcode": 0,
        "data": {
            "list": [
                {
                    "post": {
                        "post_id": "79400001",
                        "subject": "《崩坏：星穹铁道》4.7版本前瞻特别节目兑换码",
                        "created_at": int(now.timestamp()),
                        "content": (
                            "<p>本次前瞻兑换码：HSR47LIVE01：星琼*100</p>"
                            "<p>兑换码将于2026年11月10日 23:59失效。</p>"
                        ),
                    }
                }
            ]
        },
    }
    maint_news = {
        "retcode": 0,
        "data": {
            "list": [
                {
                    "post": {
                        "post_id": "79482328",
                        "subject": "《云•星穹铁道》4.7版本更新说明",
                        "created_at": int(now.timestamp()),
                        "content": (
                            "<p>▌更新时间</p>"
                            "<p>2026/11/11 06:00 开始，预计需要5个小时。</p>"
                        ),
                    }
                },
                {
                    "post": {
                        "post_id": "79482327",
                        "subject": "4.7版本「此刻，将群星付之一笑」版本更新说明",
                        "created_at": int(now.timestamp()),
                        "content": (
                            "<p>■更新时间</p><p>2026/11/11 06:00开始，预计5个小时完成。</p>"
                            "<p>▌版本全新内容</p><p>2026/11/16 04:00 - 2026/12/28 03:59</p>"
                        ),
                    }
                },
            ]
        },
    }

    with respx.mock() as mock:
        mock.get(
            "https://hkrpg-ann-api.mihoyo.com/common/hkrpg_cn/announcement/api/getAnnContent"
        ).mock(return_value=httpx.Response(200, json=ann_content))
        mock.get("https://bbs-api.miyoushe.com/post/wapi/userPost").mock(
            return_value=httpx.Response(200, json=user_posts)
        )
        mock.get("https://bbs-api.miyoushe.com/painter/wapi/getNewsList").mock(
            side_effect=lambda req: httpx.Response(
                200,
                json=maint_news
                if req.url.params.get("type") == "1"
                else {"retcode": 0, "data": {"list": []}},
            )
        )
        all_my_posts = {
            x["post"]["post_id"]: x["post"]
            for x in user_posts["data"]["list"] + maint_news["data"]["list"]
        }
        mock.get("https://bbs-api.miyoushe.com/post/wapi/getPostFull").mock(
            side_effect=lambda req: httpx.Response(
                200,
                json={
                    "retcode": 0,
                    "data": {"post": {"post": all_my_posts[req.url.params["post_id"]]}},
                },
            )
        )
        # Simulate HoYoLAB failure -> CN still succeeds
        mock.get("https://bbs-api-os.hoyolab.com/community/post/wapi/getNewsList").mock(
            return_value=httpx.Response(500, text="hoyolab error")
        )

        async with httpx.AsyncClient() as client:
            adapter = HSRAdapter(client=client, llm=None, now=now)
            codes = await adapter.fetch_codes()
            maint = await adapter.fetch_maintenance()

    assert [c.code for c in codes] == ["HSR47LIVE01"]
    assert codes[0].expire_at == datetime(2026, 11, 10, 23, 59, tzinfo=CN_TZ)
    assert len(maint) == 1
    assert maint[0].game_id == "hsr"
    assert maint[0].version == "4.7"
    assert maint[0].start_time == datetime(2026, 11, 11, 6, 0, tzinfo=CN_TZ)
    assert maint[0].end_time == datetime(2026, 11, 11, 11, 0, tzinfo=CN_TZ)
    assert maint[0].compensation == "星琼*300"
    # Cloud HSR post (79482328) must be skipped, real HSR post (79482327) used for URL upgrade
    assert maint[0].source_url == "https://www.miyoushe.com/sr/article/79482327"


@pytest.mark.parametrize(
    ("adapter_cls", "ann_url"),
    [
        (
            GenshinAdapter,
            "https://hk4e-ann-api.mihoyo.com/common/hk4e_cn/announcement/api/getAnnContent",
        ),
        (
            HSRAdapter,
            "https://hkrpg-ann-api.mihoyo.com/common/hkrpg_cn/announcement/api/getAnnContent",
        ),
    ],
)
async def test_hoyoverse_adapters_all_fail_raises_runtime_error(
    adapter_cls: type[BaseHoyoverseAdapter],
    ann_url: str,
) -> None:
    now = datetime(2026, 11, 10, 20, 0, tzinfo=CN_TZ)
    with respx.mock() as mock:
        mock.get(ann_url).mock(return_value=httpx.Response(500))
        mock.get("https://bbs-api.miyoushe.com/post/wapi/userPost").mock(
            return_value=httpx.Response(500)
        )
        mock.get("https://bbs-api.miyoushe.com/painter/wapi/getNewsList").mock(
            return_value=httpx.Response(500)
        )
        mock.get("https://bbs-api-os.hoyolab.com/community/post/wapi/getNewsList").mock(
            return_value=httpx.Response(500)
        )

        async with httpx.AsyncClient() as client:
            adapter = adapter_cls(client=client, llm=None, now=now)
            with pytest.raises(RuntimeError, match="所有兑换码数据源均抓取失败"):
                await adapter.fetch_codes()
            with pytest.raises(RuntimeError, match="所有维护公告数据源均抓取失败"):
                await adapter.fetch_maintenance()


async def test_hoyoverse_hoyolab_403_short_circuits_and_preserves_cn() -> None:
    now = datetime(2026, 11, 9, 20, 0, tzinfo=CN_TZ)
    user_posts = {
        "retcode": 0,
        "data": {
            "list": [
                {
                    "post": {
                        "post_id": "79400001",
                        "subject": "《崩坏：星穹铁道》4.7版本前瞻特别节目兑换码",
                        "created_at": int(now.timestamp()),
                        "content": (
                            "<p>本次前瞻兑换码：HSR47LIVE01：星琼*100</p>"
                            "<p>兑换码将于2026年11月10日 23:59失效。</p>"
                        ),
                    }
                }
            ]
        },
    }

    with respx.mock() as mock:
        mock.get("https://bbs-api.miyoushe.com/post/wapi/userPost").mock(
            return_value=httpx.Response(200, json=user_posts)
        )
        mock.get("https://bbs-api.miyoushe.com/painter/wapi/getNewsList").mock(
            return_value=httpx.Response(200, json={"retcode": 0, "data": {"list": []}})
        )
        post_obj = user_posts["data"]["list"][0]["post"]
        mock.get("https://bbs-api.miyoushe.com/post/wapi/getPostFull").mock(
            return_value=httpx.Response(
                200,
                json={"retcode": 0, "data": {"post": {"post": post_obj}}},
            )
        )
        hl_route = mock.get("https://bbs-api-os.hoyolab.com/community/post/wapi/getNewsList").mock(
            return_value=httpx.Response(403, text="Forbidden")
        )

        async with httpx.AsyncClient() as client:
            adapter = HSRAdapter(client=client, llm=None, now=now)
            codes = await adapter.fetch_codes()

    assert [c.code for c in codes] == ["HSR47LIVE01"]
    assert hl_route.call_count == 1
