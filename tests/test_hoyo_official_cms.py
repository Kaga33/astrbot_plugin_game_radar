"""Offline regression tests for the mainland HoYoverse website news feeds."""

import asyncio
from datetime import datetime

import httpx
import pytest
import respx

from src.adapters import hoyoverse_base as hoyo
from src.adapters.genshin import GenshinAdapter
from src.adapters.hsr import HSRAdapter
from src.adapters.zzz import ZZZAdapter
from src.config import CN_TZ
from src.merger import merge, run_adapter
from src.models import ManualCode, ManualOverride

NOW = datetime(2026, 12, 20, 12, tzinfo=CN_TZ)
YS = "https://act-api-takumi-static.mihoyo.com/content_v2_user/app/16471662a82d418a/getContentList"
SR = "https://act-api-takumi-static.mihoyo.com/content_v2_user/app/1963de8dc19e461c/getContentList"
ZZZ = "https://api-takumi-static.mihoyo.com/content_v2_user/app/706fd13a87294881/getContentList"


def _article(pid, title, html, channel="720", **fields):
    return {
        "iInfoId": pid,
        "sTitle": title,
        "sContent": html,
        "sChanId": [channel],
        "dtStartTime": "2026-12-19 15:00:00",
        "dtEndTime": "2036-12-31 00:00:00",
        **fields,
    }


def _feed(*rows):
    return {"retcode": 0, "data": {"list": list(rows)}}


@pytest.mark.parametrize(
    "cls,url,channel,child,per_page,article_url",
    [
        (GenshinAdapter, YS, "719", "721", "100", "https://ys.mihoyo.com/main/news/detail/"),
        (HSRAdapter, SR, "255", "257", "50", "https://sr.mihoyo.com/news/"),
        (ZZZAdapter, ZZZ, "273", "279", "100", "https://zzz.mihoyo.com/news/"),
    ],
)
async def test_cms_stands_alone_when_all_other_sources_fail(
    cls, url, channel, child, per_page, article_url
):
    gift = _article(
        100,
        "国服通用福利",
        "<p>兑换码：NEWS2026（星琼*50）</p><p>有效期至12月22日 12:00</p>",
        child,
    )
    maintenance = _article(
        101,
        "4.8版本更新公告",
        "<p>【更新时间】</p><p>2026/12/23 06:00开始，预计5个小时完成。</p>"
        "<p>停服更新补偿：星琼*300</p><p>【版本全新内容】</p>"
        "<p>活动时间：2026/12/24 11:00-13:00</p>",
        child,
    )
    with respx.mock() as router:
        cms = router.get(url).respond(200, json=_feed(gift, maintenance))
        router.route().respond(403)
        async with httpx.AsyncClient() as client:
            _, result = await run_adapter(cls(client, None, NOW))
    assert cms.call_count == 1
    params = cms.calls[0].request.url.params
    assert params["iChanId"] == channel and params["iPageSize"] == per_page
    assert params["iPage"] == "1" and params["sLangKey"] == "zh-cn"
    if cls is GenshinAdapter:
        assert params["iAppId"] == "43"
    assert not result.authoritative_code_scopes
    (code,) = result.codes
    assert (code.code, code.server, code.source_url) == ("NEWS2026", "cn", article_url + "100")
    assert code.expire_at == NOW.replace(day=22)
    assert result.official_issues == ((code, NOW.replace(day=19, hour=15)),)
    (m,) = result.maintenance
    assert m.source_url == article_url + "101" and m.server == "cn"
    assert m.start_time == NOW.replace(day=23, hour=6)
    assert m.end_time == NOW.replace(day=23, hour=11)
    assert not m.end_time_estimated and m.compensation == "星琼*300"


@pytest.mark.parametrize("old_post", [True, False])
async def test_new_announcement_deadline_cannot_be_borrowed_or_hidden_by_old_post(old_post):
    html = (
        "<p>兑换码：NEWS2026（原石*50）</p><p>有效期至12月22日 12:00</p>"
        if old_post else
        "<p>上期兑换码：NEWS2026（原石*50）已过期</p>"
        "<p>本次兑换码：NEWER2027（原石*90）</p><p>兑换码有效期至12月22日 12:00</p>"
    )
    post = {"post": {
        "post_id": "321", "subject": "《原神》7.3版本前瞻特别节目",
        "content": "兑换码：NEWS2026（原石*10）。有效期至12月15日 12:00",
        "created_at": int(NOW.replace(day=14).timestamp()),
    }}
    with respx.mock(assert_all_called=False) as router:
        router.get(YS).respond(200, json=_feed(_article(100, "国服通用福利", html, "721")))
        feed = _feed(post) if old_post else _feed()
        router.get(hoyo.MIYOUSHE_USER_POST_URL).respond(200, json=feed)
        router.get(hoyo.MIYOUSHE_NEWS_URL).respond(200, json=_feed())
        router.get(hoyo.MIYOUSHE_POST_FULL_URL).respond(200, json={"retcode": 1034})
        router.route().respond(403)
        async with httpx.AsyncClient() as client:
            _, result = await run_adapter(GenshinAdapter(client, None, NOW))
    manual = ManualOverride(codes=[ManualCode(
        game_id="genshin", code="NEWS2026", expire_at=NOW.replace(day=15),
        source_url="https://ys.mihoyo.com/main/news/detail/99",
    )])
    data = merge(None, {"genshin": result}, manual, [GenshinAdapter], NOW)
    (active,) = [c for c in data.games["genshin"].codes if c.status == "active"]
    assert active.code == ("NEWS2026" if old_post else "NEWER2027")
    assert active.source_url == "https://ys.mihoyo.com/main/news/detail/100"
    assert active.expire_at == NOW.replace(day=22)


@pytest.mark.parametrize("uid", [GenshinAdapter.miyoushe_official_uid, "99999", None])
async def test_only_confirmed_miyoushe_account_can_lift_an_old_deadline(uid):
    post = {"post": {
        "post_id": "321", "uid": uid, "subject": "《原神》7.3版本前瞻特别节目",
        "content": "兑换码：NEWS2026（原石*100）。有效期至12月22日 12:00",
        "created_at": int(NOW.replace(day=19).timestamp()),
    }}
    with respx.mock() as router:
        router.get(YS).respond(200, json=_feed())
        router.get(hoyo.MIYOUSHE_USER_POST_URL).respond(200, json=_feed())
        router.get(hoyo.MIYOUSHE_NEWS_URL).respond(200, json=_feed(post))
        router.get(hoyo.MIYOUSHE_POST_FULL_URL).respond(200, json={"retcode": 1034})
        router.route().respond(403)
        async with httpx.AsyncClient() as client:
            _, result = await run_adapter(GenshinAdapter(client, None, NOW))
    (code,) = result.codes
    assert code.expire_at == NOW.replace(day=22)
    assert bool(result.official_issues) == (uid == GenshinAdapter.miyoushe_official_uid)


async def test_expiry_only_recap_matches_same_version_stream_when_detail_is_blocked():
    title = "《原神》7.3版本前瞻特别节目"
    cms_rows = [
        _article(1, "原神超话7.3版本签到互动", "获得礼包码后，兑换码有效期至2027年1月26日"),
        _article(2, "7.4版本前瞻特别节目", "本次兑换码将于12月24日12:00失效"),
        _article(3, title + "回顾长图", "本次兑换码将于12月21日12:00:00失效"),
        _article(4, title, "本次兑换码将于12月21日12:00:00失效"),
        _article(5, title, "兑换码将于12月25日12:00失效", sLangKey="en-us"),
    ]
    post = {"post": {"post_id": "321", "subject": title, "content": "act_id=sample2026"}}
    with respx.mock() as router:
        router.get(YS).respond(200, json=_feed(*cms_rows))
        router.get(hoyo.MIYOUSHE_USER_POST_URL).respond(200, json=_feed(post))
        router.get(hoyo.MIYOUSHE_NEWS_URL).respond(200, json=_feed())
        router.get(hoyo.MIYOUSHE_POST_FULL_URL).respond(200, json={"retcode": 1034})
        router.get(hoyo.MIYOLIVE_INDEX_URL).respond(
            200, json={"data": {"live": {"code_ver": "5", "title": title}}}
        )
        router.get(hoyo.MIYOLIVE_REFRESH_URL).respond(
            200, json={"data": {"code_list": [{"code": "测试口令", "title": "原石*100"}]}}
        )
        router.route().respond(403)
        async with httpx.AsyncClient() as client:
            adapter = GenshinAdapter(client, None, NOW)
            (code,) = await adapter.fetch_codes()
    assert code.code == "测试口令" and code.server == "cn"
    assert code.source_url == hoyo.MIYOLIVE_WEB_URL.format(act_id="sample2026")
    assert code.expire_at == NOW.replace(day=21)
    assert not adapter.official_issues  # The deadline came from a different post.
    assert "cn/米游社详情" in adapter.source_issues


async def test_personal_other_regions_stale_and_unrelated_dates_are_not_public_codes():
    title = "7.3版本前瞻特别节目"
    rows = [
        _article(1, title, "兑换码：IGNORE99", sLangKey="en-us"),
        _article(2, title, "兑换码：WRONGAPP", channel="278"),
        _article(3, title, "兑换码：STALE123", dtStartTime="2026-09-18 01:00:00"),
        _article(4, title, "兑换码：NOTYET99", dtStartTime="2026-12-21 01:00:00"),
        _article(5, title, "兑换码：FOOXYZ12�"),
        _article(6, title, "兑换码：请前往任务界面查看 ID123456"),
        _article(7, title, "完成听歌活动可获得兑换码：MUSIC999，有效期至12月25日"),
        _article(8, title, "一人一码，兑换码：PRIVATE123"),
        _article(9, title, "兑换码：BADDATE1，有效期至12月40日"),
        _article(10, title, "兑换码：<a href='https://example.org/NOTCODE2'>请查看</a>"),
        _article(11, title, "兑换码：【请查看图片】<script>兑换码：SCRIPT99</script>"),
        _article(12, title, "国服兑换码：NEWS1234<br>国际服兑换码：GLOBAL12"),
        _article(13, "7.4版本前瞻特别节目", "本次兑换码将于12月26日12:00失效"),
        _article(14, "无关活动", "本次兑换码将于12月29日12:00失效"),
        _article(15, title, "兑换码：「测试礼包口令」<p>活动截止12月21日 22:00</p>"),
        _article(16, title, "兑换码：【即将公布】"),
        _article(17, title, "本次兑换码将于12月22日12:00（UTC+89）失效"),
        _article(18, title, "兑换码：GIFTONE7、GIFTTWO7<br>HOME2027 新手下载地址"),
    ]
    with respx.mock() as router:
        router.get(YS).respond(200, json=_feed(*rows))
        router.route().respond(403)
        async with httpx.AsyncClient() as client:
            codes = await GenshinAdapter(client, None, NOW).fetch_codes()
    assert {c.code for c in codes} == {"NEWS1234", "测试礼包口令", "GIFTONE7", "GIFTTWO7"}
    assert all(c.expire_at is None and c.server == "cn" for c in codes)


async def test_download_window_is_not_the_outage_and_cloud_or_hot_updates_do_not_count():
    preview = (
        "<p>【预下载时间】</p><p>2026/12/19 12:00 ~ 2026/12/23 05:50</p>"
        "<p>版本更新维护期间无法登录游戏。</p><p>【版本更新时间】</p>"
        "<p>2026/12/23 06:00 开始，预计需要5个小时。</p>"
        "<p>停服更新补偿：菲林*300</p><p>停服更新补偿范围：2026/12/23 06:00前</p>"
    )
    rows = [
        _article(1, "3.4版本预下载开启&更新通知", preview, "279"),
        _article(2, "《云·绝区零》3.6版本更新公告", preview, "279"),
        _article(3, "3.7版本不停服更新公告", preview, "279"),
        _article(4, "3.8版本更新公告", "无需停服更新" + preview, "279"),
        _article(5, "3.9版本更新公告", "本次为热更新" + preview, "279"),
        _article(6, "4.0版本预下载开启&更新通知", preview.split("【版本更新时间】")[0], "279"),
    ]
    with respx.mock() as router:
        cms = router.get(ZZZ).respond(200, json=_feed(*rows))
        router.route().respond(403)
        async with httpx.AsyncClient() as client:
            inst = ZZZAdapter(client, None, NOW)
            (m,) = await inst.fetch_maintenance()
            assert await inst.fetch_codes() == []
    assert cms.call_count == 1
    assert m.start_time == NOW.replace(day=23, hour=6)
    assert m.end_time == NOW.replace(day=23, hour=11)
    assert m.compensation == "菲林*300" and m.version == "3.4"


async def test_official_cms_fills_missing_details_and_preserves_existing_exact_links():
    subject = "4.8版本更新维护预告"
    post = {
        "post": {
            "post_id": "500",
            "subject": subject,
            "content": "维护时间：2026/12/23 06:00-11:00",
        }
    }
    news = {
        "post": {"post_id": "501", "subject": "4.8版本前瞻特别节目", "content": "兑换码：STAR9999"}
    }
    rows = [
        _article(31, subject, post["post"]["content"] + "<p>维护补偿：星琼*300</p>", "257"),
        _article(32, news["post"]["subject"], "兑换码：STAR9999，12月22日12:00失效", "256"),
    ]
    with respx.mock() as router:
        cms = router.get(SR).respond(200, json=_feed(*rows))
        router.get(hoyo.MIYOUSHE_POST_FULL_URL).respond(200, json={"retcode": 1034})
        router.get(hoyo.MIYOUSHE_NEWS_URL).respond(200, json=_feed(post, news))
        router.route().respond(403)
        async with httpx.AsyncClient() as client:
            _, result = await run_adapter(HSRAdapter(client, None, NOW))
    assert cms.call_count == 1
    (m,) = result.maintenance
    assert (
        m.compensation == "星琼*300" and m.source_url == "https://www.miyoushe.com/sr/article/500"
    )
    (c,) = result.codes
    assert c.source_url == "https://www.miyoushe.com/sr/article/501"
    assert c.expire_at == NOW.replace(day=22)


@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(403),
        httpx.Response(503),
        httpx.Response(200, json={"retcode": 1034, "data": {"list": []}}),
        httpx.Response(200, json={"retcode": 0, "data": {}}),
        httpx.Response(200, json=_feed({"sTitle": "4.8版本更新公告"})),
    ],
)
async def test_failed_feed_is_not_retried_or_mistaken_for_empty_success(reply):
    with respx.mock() as router:
        cms = router.get(YS).mock(return_value=reply)
        router.route().respond(403)
        async with httpx.AsyncClient() as client:
            _, result = await run_adapter(GenshinAdapter(client, None, NOW))
    assert cms.call_count == 1
    assert result.codes is None and result.maintenance is None
    assert "cn/官网新闻" in result.code_issues and "cn/官网新闻" in result.maintenance_issues


async def test_concurrent_requests_share_one_cms_response_and_ambiguous_dates_are_ignored():
    title = "7.3版本前瞻特别节目"
    rows = [
        _article(1, title, "本次兑换码将于12月22日 23:59失效"),
        _article(2, title, "本次兑换码将于12月25日 23:59失效"),
        _article(3, title, "兑换码：<br>ONEABC23<br>TWOABC23<br>THREEABC23"),
    ]

    async def respond(request):
        await asyncio.sleep(0)
        return httpx.Response(200, json=_feed(*rows))

    with respx.mock() as router:
        cms = router.get(YS).mock(side_effect=respond)
        router.route().respond(403)
        async with httpx.AsyncClient() as client:
            inst = GenshinAdapter(client, None, NOW)
            codes, maintenance = await asyncio.gather(inst.fetch_codes(), inst.fetch_maintenance())
    assert cms.call_count == 1
    assert maintenance == []
    assert [c.code for c in codes] == ["ONEABC23", "TWOABC23", "THREEABC23"]
    assert all(c.expire_at is None for c in codes)
