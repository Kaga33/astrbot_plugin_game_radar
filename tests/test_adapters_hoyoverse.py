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
        mock.get("https://www.prydwen.gg/genshin-impact/codes").mock(
            return_value=httpx.Response(200, text="<html></html>")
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
        mock.get("https://www.prydwen.gg/star-rail/codes").mock(
            return_value=httpx.Response(500, text="prydwen error")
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
        if adapter_cls.prydwen_codes_url:
            mock.get(adapter_cls.prydwen_codes_url).mock(return_value=httpx.Response(500))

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
        mock.get("https://www.prydwen.gg/star-rail/codes").mock(
            return_value=httpx.Response(403, text="Forbidden")
        )

        async with httpx.AsyncClient() as client:
            adapter = HSRAdapter(client=client, llm=None, now=now)
            codes = await adapter.fetch_codes()

    assert [c.code for c in codes] == ["HSR47LIVE01"]
    assert hl_route.call_count == 1


async def test_genshin_73_chinese_miyolive_codes_and_prydwen_global_priority() -> None:
    from pydantic import ValidationError

    from src.code_ranking import filter_and_sort_codes
    from src.models import ManualCode, RedeemCode
    from src.render_card import build_codes_card_html

    # Validate CJK code bounds
    with pytest.raises(ValidationError):
        ManualCode(code="原", game_id="genshin")
    with pytest.raises(ValidationError):
        ManualCode(code="原 石", game_id="genshin")
    with pytest.raises(ValidationError):
        ManualCode(code="原石！", game_id="genshin")

    now = datetime(2026, 12, 12, 20, 0, tzinfo=CN_TZ)
    user_posts = {
        "retcode": 0,
        "data": {
            "list": [
                {
                    "post": {
                        "post_id": "81000101",
                        "subject": "《原神》7.3版本前瞻特别节目",
                        "created_at": int(now.timestamp()),
                        "content": "act_id=ea20261212ys",
                    }
                },
                {
                    "post": {
                        "post_id": "81000102",
                        "subject": "情报总览丨《原神》7.3版本",
                        "created_at": int(now.timestamp()),
                        "content": "本次前瞻兑换码将于2026年12月14日12:00:00（UTC+8）失效。",
                    }
                },
            ]
        },
    }
    hl_news = {
        "retcode": 0,
        "data": {
            "list": [
                {
                    "post": {
                        "post_id": "48000111",
                        "subject": "原神7.3前瞻特别节目兑换码",
                        "created_at": int(now.timestamp()),
                        "content": "兑换码：YS73GLCODE（官方原石×100）",
                    }
                }
            ]
        },
    }
    prydwen_html = (
        '<article class="code-card" data-code="YS73GLCODE" data-code-group="livestream" '
        'data-expires-at="" data-manually-expired="false" data-state="active">'
        '<p class="code-rewards"><span class="code-reward"><span>Prydwen Dup</span></span></p>'
        "</article>"
        '<article class="code-card" data-code="PJ2KEBRAYSRM" data-code-group="general" '
        'data-expires-at="" data-manually-expired="false" data-state="active">'
        '<p class="code-rewards"><span class="code-reward"><span>Primogem ×60</span></span></p>'
        "</article>"
    )

    with respx.mock() as mock:
        mock.get("https://bbs-api.miyoushe.com/post/wapi/userPost").mock(
            return_value=httpx.Response(200, json=user_posts)
        )
        mock.get("https://bbs-api.miyoushe.com/painter/wapi/getNewsList").mock(
            return_value=httpx.Response(200, json={"retcode": 0, "data": {"list": []}})
        )
        by_pid = {x["post"]["post_id"]: x["post"] for x in user_posts["data"]["list"]}
        mock.get("https://bbs-api.miyoushe.com/post/wapi/getPostFull").mock(
            side_effect=lambda req: httpx.Response(
                200,
                json={"retcode": 0, "data": {"post": {"post": by_pid[req.url.params["post_id"]]}}},
            )
        )
        mock.get("https://api-takumi.mihoyo.com/event/miyolive/index").mock(
            return_value=httpx.Response(
                200,
                json={"retcode": 0, "data": {"live": {"title": "原神7.3前瞻", "code_ver": "v73"}}},
            )
        )
        mock.get("https://api-takumi-static.mihoyo.com/event/miyolive/refreshCode").mock(
            return_value=httpx.Response(
                200,
                json={
                    "retcode": 0,
                    "data": {
                        "code_list": [
                            {"code": "她所眷爱的世界", "title": "原石×100"},
                            {"code": "冰之女皇安娜丝塔夏", "title": "原石×100"},
                            {"code": "冬宫侍影达妮卡", "title": "原石×100"},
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
        mock.get("https://www.prydwen.gg/genshin-impact/codes").mock(
            return_value=httpx.Response(200, text=prydwen_html)
        )

        async with httpx.AsyncClient() as client:
            adapter = GenshinAdapter(client=client, llm=None, now=now)
            codes = await adapter.fetch_codes()

    by_key = {(c.code, c.server): c for c in codes}
    for cn_code in ("她所眷爱的世界", "冰之女皇安娜丝塔夏", "冬宫侍影达妮卡"):
        assert (cn_code, "cn") in by_key
        assert by_key[(cn_code, "cn")].expire_at == datetime(2026, 12, 14, 12, 0, 0, tzinfo=CN_TZ)
        assert isinstance(by_key[(cn_code, "cn")], RedeemCode)
    # Official HoYoLAB wins over Prydwen on duplicate global code; Prydwen adds extra global code
    assert by_key[("YS73GLCODE", "global")].rewards == "官方原石×100"
    assert ("PJ2KEBRAYSRM", "global") in by_key

    ranked = filter_and_sort_codes(codes)
    assert len(ranked) == 5
    html_card = build_codes_card_html(radar_data=None)
    assert isinstance(html_card, str)


async def test_hsr_hoyolab_utc8_paren_expiry_and_stale_cross_post_guard() -> None:
    now = datetime(2026, 12, 13, 12, 0, tzinfo=CN_TZ)
    hl_posts = [
        {
            "post": {
                "post_id": "47758481",
                "subject": "4.8前瞻特别节目情报总结",
                "created_at": int(now.timestamp()),
                "content": (
                    "本次前瞻兑换码：HSR48CODE1（星琼×100）\n"
                    "兑换码将于2026年12月14日00:00:00（UTC+8）失效"
                ),
            }
        },
        {
            "post": {
                "post_id": "47758499",
                "subject": "4.8前瞻特别节目无期限贴",
                "created_at": int(now.timestamp()),
                "content": "本次前瞻兑换码：HSR48NOEXP（星琼×100）",
            }
        },
        {
            "post": {
                "post_id": "47758400",
                "subject": "HoYoFair前瞻福利活动",
                "created_at": int(now.timestamp()),
                "content": "前瞻兑换码有效期至2025年12月17日 23:59（笔误旧年份）",
            }
        },
    ]

    with respx.mock() as mock:
        mock.get("https://bbs-api.miyoushe.com/post/wapi/userPost").mock(
            return_value=httpx.Response(200, json={"retcode": 0, "data": {"list": []}})
        )
        mock.get("https://bbs-api.miyoushe.com/painter/wapi/getNewsList").mock(
            return_value=httpx.Response(200, json={"retcode": 0, "data": {"list": []}})
        )
        mock.get("https://bbs-api-os.hoyolab.com/community/post/wapi/getNewsList").mock(
            side_effect=lambda req: httpx.Response(
                200,
                json={"retcode": 0, "data": {"list": hl_posts}}
                if req.url.params.get("type") == "2"
                else {"retcode": 0, "data": {"list": []}},
            )
        )
        by_pid = {x["post"]["post_id"]: x["post"] for x in hl_posts}
        mock.get("https://bbs-api-os.hoyolab.com/community/post/wapi/getPostFull").mock(
            side_effect=lambda req: httpx.Response(
                200,
                json={"retcode": 0, "data": {"post": {"post": by_pid[req.url.params["post_id"]]}}},
            )
        )
        mock.get("https://www.prydwen.gg/star-rail/codes").mock(
            return_value=httpx.Response(200, text="<html></html>")
        )

        async with httpx.AsyncClient() as client:
            adapter = HSRAdapter(client=client, llm=None, now=now)
            codes = await adapter.fetch_codes()

    by_code = {c.code: c for c in codes}
    assert by_code["HSR48CODE1"].expire_at == datetime(2026, 12, 14, 0, 0, 0, tzinfo=CN_TZ)
    assert by_code["HSR48CODE1"].status == "active"

    # Separate run with ONLY the undated post + stale 2025 HoYoFair post:
    # Layer 3b MUST ignore the stale 2025-12-17 date and keep expire_at=None!
    stale_only_posts = hl_posts[1:]
    with respx.mock() as mock:
        mock.get("https://bbs-api.miyoushe.com/post/wapi/userPost").mock(
            return_value=httpx.Response(200, json={"retcode": 0, "data": {"list": []}})
        )
        mock.get("https://bbs-api.miyoushe.com/painter/wapi/getNewsList").mock(
            return_value=httpx.Response(200, json={"retcode": 0, "data": {"list": []}})
        )
        mock.get("https://bbs-api-os.hoyolab.com/community/post/wapi/getNewsList").mock(
            side_effect=lambda req: httpx.Response(
                200,
                json={"retcode": 0, "data": {"list": stale_only_posts}}
                if req.url.params.get("type") == "2"
                else {"retcode": 0, "data": {"list": []}},
            )
        )
        stale_by_pid = {x["post"]["post_id"]: x["post"] for x in stale_only_posts}
        mock.get("https://bbs-api-os.hoyolab.com/community/post/wapi/getPostFull").mock(
            side_effect=lambda req: httpx.Response(
                200,
                json={
                    "retcode": 0,
                    "data": {"post": {"post": stale_by_pid[req.url.params["post_id"]]}},
                },
            )
        )
        mock.get("https://www.prydwen.gg/star-rail/codes").mock(
            return_value=httpx.Response(200, text="<html></html>")
        )

        async with httpx.AsyncClient() as client:
            adapter = HSRAdapter(client=client, llm=None, now=now)
            stale_codes = await adapter.fetch_codes()

    stale_by_code = {c.code: c for c in stale_codes}
    assert stale_by_code["HSR48NOEXP"].expire_at is None
    assert stale_by_code["HSR48NOEXP"].status == "active"
