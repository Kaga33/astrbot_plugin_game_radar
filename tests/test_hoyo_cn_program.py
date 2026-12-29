"""Isolated replays of the mainland live and publisher fallback paths."""

import json
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest
import respx

from src.adapters import _bwiki, _miyolive
from src.adapters import hoyoverse_base as hoyo
from src.adapters.hsr import HSRAdapter
from src.adapters.zzz import ZZZAdapter
from src.config import CN_TZ
from src.merger import merge, run_adapter
from src.models import GameData, ManualOverride, RadarData, filter_legacy_compatible_data
from src.render_card import build_codes_card_html
from src.service import SubscriptionStore, build_codes_forward_bundle, format_codes_message

FIXTURES = Path(__file__).parent / "fixtures"
TABLE = (FIXTURES / "hoyo_cn_table.html").read_text(encoding="utf-8")
HSR_NOW = datetime(2026, 12, 11, 22, tzinfo=CN_TZ)
ZZZ_NOW = datetime(2026, 11, 21, 17, tzinfo=CN_TZ)
HSR_END = datetime(2026, 12, 14, tzinfo=CN_TZ)
ZZZ_END = datetime(2026, 11, 22, 23, 59, 59, tzinfo=CN_TZ)
KEY = "ea202601010000000001"
CMS = "https://api-takumi-static.mihoyo.com/content_v2_user/app/706fd13a87294881/getContentList"
SR_CMS = "https://act-api-takumi-static.mihoyo.com/content_v2_user/app/1963de8dc19e461c/getContentList"
EMPTY = {"retcode": 0, "data": {"list": []}}


@pytest.fixture
def sample():
    return json.loads((FIXTURES / "hoyo_cn_program.json").read_text(encoding="utf-8"))


def _search(*rows):
    return {"retcode": 0, "data": {"posts": list(rows)}}


def _main_sources(router, *posts):
    router.get(hoyo.MIYOUSHE_USER_POST_URL).respond(
        200, json={"retcode": 0, "data": {"list": list(posts)}},
    )
    router.get(hoyo.MIYOUSHE_NEWS_URL).respond(200, json=EMPTY)
    router.get(hoyo.HOYOLAB_NEWS_URL).respond(200, json=EMPTY)
    router.get(CMS).respond(200, json=EMPTY)
    router.get(SR_CMS).respond(200, json=EMPTY)


def _check_delivery(cls, result, now, deadline, expected, tmp_path):
    gid = cls.game_id
    baseline = RadarData(
        generated_at=now - timedelta(minutes=1), games={gid: GameData(name=cls.display_name)},
    )
    store = SubscriptionStore(tmp_path, clock=lambda: now)
    store.subscribe_targets("mainland", {gid: ["cn"]})
    store.subscribe_targets("other", {gid: ["global"]})
    assert not store.compute_push_notifications(baseline)
    data = merge(baseline, {gid: result}, ManualOverride(), [cls], now)
    assert not result.authoritative_code_scopes and not result.listed_codes
    assert not result.official_issues
    assert {(c.code, c.server, c.expire_at) for c in data.games[gid].codes} == {
        (code, "cn", deadline) for code in expected
    }
    assert {c.code for c in filter_legacy_compatible_data(data).games[gid].codes} == expected
    remote = RadarData.model_validate_json(data.model_dump_json())
    reread = merge(remote, {}, ManualOverride(), [cls], now + timedelta(seconds=1))
    assert reread == data
    bundle = build_codes_forward_bundle(reread, gid, server="cn")
    assert set(bundle.pure_codes_text.splitlines()) == expected
    assert not build_codes_forward_bundle(reread, gid, server="global")
    messages = store.compute_push_notifications(reread)
    assert messages.keys() == {"mainland"}
    assert not store.compute_push_notifications(reread)
    expired = merge(remote, {}, ManualOverride(), [cls], deadline)
    assert not build_codes_forward_bundle(expired, gid, server="cn")
    for state, clock, present in [(reread, now, True), (expired, deadline, False)]:
        card = build_codes_card_html(radar_data=state, game_id=gid, server="cn", now=clock)
        message = format_codes_message(state, gid, server="cn")
        for code in expected:
            assert (code in message) == (code in card) == present
            assert code in messages["mainland"]


async def test_search_recovers_full_official_recap_when_detail_restricted(sample, tmp_path):
    publisher = sample["hsr"]
    post = publisher["post"]
    # getNewsList can carry just an id/title. The search excerpt ends mid-token.
    pointer = {"post": {k: post[k] for k in ("created_at", "subject", "post_id")}}
    with respx.mock(assert_all_called=False) as router:
        _main_sources(router)
        router.get(hoyo.MIYOUSHE_NEWS_URL).respond(200, json={"data": {"list": [pointer]}})
        detail = router.get(hoyo.MIYOUSHE_POST_FULL_URL).respond(200, json={"retcode": 1034})
        search = router.get(_miyolive.SEARCH).respond(200, json=_search(publisher))
        nav = router.post(_miyolive.TOOLS).respond(429)
        router.route().respond(403)
        async with httpx.AsyncClient() as client:
            _, result = await run_adapter(HSRAdapter(client, None, HSR_NOW))
    assert detail.call_count == search.call_count == 1 and not nav.calls
    assert search.calls[0].request.url.params["gids"] == "6"
    assert "cn/米游社详情" in result.code_issues
    assert {row.source_url for row in result.codes} == {"https://www.miyoushe.com/sr/article/10010"}
    assert all(not row.rewards for row in result.codes)  # 300 total, not 300 per code
    _check_delivery(
        HSRAdapter, result, HSR_NOW, HSR_END,
        {"SAMPLEHSR101", "SAMPLEHSR102", "SAMPLEHSR103"}, tmp_path,
    )


@pytest.mark.parametrize("source", ["list", "search", "neither", "older", "conflict"])
async def test_related_deadline_never_validates_a_cut_off_list_excerpt(sample, source):
    # Both are official posts. The second confirms the deadline but contains no codes.
    primary = deepcopy(sample["hsr"])
    if source != "list":
        primary["post"].pop("structured_content")
    recap = deepcopy(primary)
    recap["post"].update(
        post_id="10011", subject="4.8版本前瞻特别节目回顾长图",
        content="本次特别节目中的兑换码将于2026年12月14日 00:00失效。",
        structured_content="[]",
    )
    if source == "conflict":
        recap["post"]["content"] = recap["post"]["content"].replace("00:00", "12:00")
    now = HSR_NOW + timedelta(days=8) if source == "older" else HSR_NOW
    with respx.mock(assert_all_called=False) as router:
        _main_sources(router, primary, recap)
        router.get(hoyo.MIYOUSHE_POST_FULL_URL).respond(200, json={"retcode": 1034})
        search = router.get(_miyolive.SEARCH).respond(200, json=_search(sample["hsr"]))
        if source == "neither":
            search.respond(503)
        router.route().respond(403)
        async with httpx.AsyncClient() as client:
            _, result = await run_adapter(HSRAdapter(client, None, now))
    assert search.call_count == {"list": 0, "older": 0, "neither": 2}.get(source, 1)
    valid = {"SAMPLEHSR101", "SAMPLEHSR102", "SAMPLEHSR103"}
    assert {r.code for r in result.codes} == (valid if source in ("list", "search") else set())
    assert all(r.expire_at == HSR_END and not r.rewards for r in result.codes)
    assert ("cn/前瞻期限不一" in result.code_issues) == (source == "conflict")


@pytest.mark.parametrize("change", [
    {"uid": "999"}, {"game_id": 8}, {"post_id": "../10010"},
    {"post_status": {"post_status": 0, "is_official": False}}, {"is_deleted": 1},
    {"created_at": int(HSR_NOW.timestamp()) + 1}, {"created_at": "invalid"},
    {"created_at": int((HSR_NOW - timedelta(days=7)).timestamp())},
    {"subject": "4.8版本前瞻节目速览（抽奖）"}, {"structured_content": "[]"},
    {"structured_content": '[{"insert":"国际服兑换码：GLOBAL001"}]'},
    {"structured_content": '[{"insert":"一人一码，兑换码：UNIQUE001"}]'},
])
async def test_recap_requires_complete_current_official_identity(sample, change):
    sample["hsr"]["post"].update(change)
    other = deepcopy(sample["hsr"])
    other["user"]["uid"] = "42"
    with respx.mock() as router:
        router.get(_miyolive.SEARCH).respond(200, json=_search({}, other, sample["hsr"]))
        async with httpx.AsyncClient() as client:
            assert not await _miyolive.recaps(client, "6", "288909600", "sr", HSR_NOW)


async def test_zzz_navigator_checks_public_game_and_reveal_before_publishing(sample, tmp_path):
    with respx.mock(assert_all_called=False) as router:
        _main_sources(router)
        router.get(_miyolive.SEARCH).respond(200, json=_search(sample["zzz"]))
        tools = router.post(_miyolive.TOOLS).respond(200, json=sample["tools"])
        index = router.get(_miyolive.INDEX).respond(200, json=sample["index"])
        refresh = router.get(_miyolive.REFRESH).respond(200, json=sample["refresh"])
        wiki = router.get(_bwiki.URLS["zzz"]).respond(200, text=TABLE)
        router.route().respond(403)
        async with httpx.AsyncClient() as client:
            _, result = await run_adapter(ZZZAdapter(client, None, ZZZ_NOW))
    assert not wiki.calls
    assert tools.call_count == index.call_count == refresh.call_count == 1
    assert json.loads(tools.calls[0].request.content) == {"game_id": 8, "types": [4]}
    assert tools.calls[0].request.headers["x-rpc-client_type"] == "4"
    for route in (tools, index, refresh):
        assert "cookie" not in route.calls[0].request.headers
    for route in (index, refresh):
        assert route.calls[0].request.headers["x-rpc-act_id"] == KEY
    assert refresh.calls[0].request.url.params["version"] == "sample34"
    (code,) = result.codes
    assert code.rewards == "菲林*300\n丁尼*30000"
    assert code.source_url == _miyolive.WEB.format(act_id=KEY)
    _check_delivery(ZZZAdapter, result, ZZZ_NOW, ZZZ_END, {"SAMPLEZZZ001"}, tmp_path)


async def test_mobile_menu_can_fill_a_missing_web_button(sample):
    web = deepcopy(sample["tools"])
    web["data"]["list"][0]["navigators"].pop()
    mobile = sample["tools"]
    row = mobile["data"]["list"][0]["navigators"][1]
    row["app_path"] = row.pop("web_path")
    with respx.mock() as router:
        nav = router.post(_miyolive.TOOLS).mock(side_effect=[
            httpx.Response(200, json=web), httpx.Response(200, json=mobile),
        ])
        async with httpx.AsyncClient() as client:
            assert await _miyolive.navigator(client, "zzz", "8", ZZZ_NOW) == KEY
    assert [c.request.headers["x-rpc-client_type"] for c in nav.calls] == ["4", "2"]
    assert all(json.loads(c.request.content) == {"game_id": 8, "types": [4]} for c in nav.calls)


async def test_retired_activity_in_the_same_news_feed_does_not_mask_this_program(sample):
    old = deepcopy(sample["zzz"])
    old["post"].update(
        subject="绝区零3.3版本前瞻特别节目", post_id="9991",
        created_at=int((ZZZ_NOW - timedelta(days=18)).timestamp()),
        structured_content="[]", content=_miyolive.WEB.format(act_id="ea202601010000000009"),
    )
    with respx.mock(assert_all_called=False) as router:
        _main_sources(router, old, sample["zzz"])
        router.get(hoyo.MIYOUSHE_POST_FULL_URL).respond(200, json={"retcode": 1034})
        router.post(_miyolive.TOOLS).respond(200, json=sample["tools"])
        index = router.get(_miyolive.INDEX).respond(200, json=sample["index"])
        router.get(_miyolive.REFRESH).respond(200, json=sample["refresh"])
        router.route().respond(403)
        async with httpx.AsyncClient() as client:
            (row,) = await ZZZAdapter(client, None, ZZZ_NOW).fetch_codes()
    assert row.code == "SAMPLEZZZ001" and row.expire_at == ZZZ_END
    assert [c.request.headers["x-rpc-act_id"] for c in index.calls] == [KEY]


async def test_official_details_survive_a_disappearing_live_button(sample, tmp_path):
    # The wiki only lists the pull currency. Do not drop other official rewards
    # or change the snapshot timestamp as the live button comes and goes.
    now = ZZZ_NOW
    data = RadarData(generated_at=now, games={"zzz": GameData(name="绝区零")})
    store = SubscriptionStore(tmp_path, clock=lambda: now)
    store.subscribe_targets("room", {"zzz": ["cn"]})
    assert not store.compute_push_notifications(data)
    with respx.mock(assert_all_called=False) as router:
        _main_sources(router)
        router.get(_miyolive.SEARCH).respond(200, json=_search(sample["zzz"]))
        nav = router.post(_miyolive.TOOLS)
        router.get(_miyolive.INDEX).respond(200, json=sample["index"])
        router.get(_miyolive.REFRESH).respond(200, json=sample["refresh"])
        wiki = router.get(_bwiki.URLS["zzz"]).respond(200, text=TABLE)
        router.route().respond(403)
        async with httpx.AsyncClient() as client:
            for step, menu in enumerate([EMPTY, sample["tools"], EMPTY, sample["tools"]]):
                now += timedelta(minutes=10)
                nav.respond(200, json=menu)
                _, result = await run_adapter(ZZZAdapter(client, None, now))
                previous = RadarData.model_validate_json(data.model_dump_json())
                data = merge(previous, {"zzz": result}, ManualOverride(), [ZZZAdapter], now)
                (row,) = data.games["zzz"].codes
                assert row.expire_at == ZZZ_END
                assert bool(store.compute_push_notifications(data)) == (step == 0)
                if step == 0:
                    assert row.source_url == _bwiki.URLS["zzz"]
                else:
                    assert row.source_url == _miyolive.WEB.format(act_id=KEY)
                    assert "丁尼" in row.rewards
                if step > 1:
                    assert data == previous
    assert wiki.call_count == 2


@pytest.mark.parametrize("status", [403, 429, 503, 1034, "malformed"])
async def test_toolbar_does_not_retry_a_restriction_or_failed_response(status):
    with respx.mock() as router:
        nav = router.post(_miyolive.TOOLS)
        if status == "malformed":
            nav.respond(200, json={"retcode": 0, "data": {"list": [None]}})
        elif status == 1034:
            nav.respond(200, json={"retcode": 1034})
        else:
            nav.respond(status)
        async with httpx.AsyncClient() as client:
            with pytest.raises((ValueError, httpx.HTTPStatusError)):
                await _miyolive.navigator(client, "zzz", "8", ZZZ_NOW)
    assert nav.call_count == 1


@pytest.mark.parametrize("change", [
    {"is_online": False}, {"online_ts": "1795363199"}, {"offline_ts": "1795159801"},
    {"name": "签到"}, {"web_path": "https://example.org/?act_id=" + KEY},
    {"web_path": _miyolive.WEB.format(act_id=KEY) + "&game_biz=hkrpg"},
    {"web_path": _miyolive.WEB.format(act_id=KEY) + "&act_id=" + KEY},
    {"web_path": _miyolive.WEB.format(act_id=KEY) + "#game_biz=nap"},
    {"web_path": _miyolive.WEB.format(act_id="not-a-real-id")},
])
async def test_navigator_rejects_unrelated_inactive_or_malformed_entries(sample, change):
    sample["tools"]["data"]["list"][0]["navigators"][1].update(change)
    with respx.mock() as router:
        router.post(_miyolive.TOOLS).respond(200, json=sample["tools"])
        async with httpx.AsyncClient() as client:
            assert not await _miyolive.navigator(client, "zzz", "8", ZZZ_NOW)


@pytest.mark.parametrize("change", [
    {"retcode": 1034}, {"retcode": -1}, {"game": "hkrpg"}, {"game": None},
    {"title": "绝区零3.3前瞻"}, {"title": "星穹铁道3.4前瞻"}, {"title": "国际服3.4前瞻"},
    {"start": "bad"}, {"end": "2026-11-20 17:00"}, {"code_ver": ["wrong"]},
])
async def test_bad_live_event_never_triggers_refresh(sample, change):
    data = sample["index"]
    for key, value in change.items():
        target = {"retcode": data, "game": data["data"]}.get(key, data["data"]["live"])
        target[key] = value
    with respx.mock() as router:
        router.get(_miyolive.INDEX).respond(200, json=data)
        async with httpx.AsyncClient() as client:
            with pytest.raises(ValueError):
                await _miyolive.read_live(client, "zzz", KEY, "3.4", ZZZ_NOW, discovered=True)
        assert len(router.calls) == 1


@pytest.mark.parametrize("offset,count", [(-1, 0), (0, 1), (1, 1)])
async def test_live_only_reveals_each_code_from_its_own_timestamp(sample, offset, count):
    now = datetime.fromtimestamp(1795172190 + offset, CN_TZ)
    sample["refresh"]["data"]["code_list"].extend([
        {"code": "PRIVATE01", "title": "一人一码"},
        {"code": "OLDKEY01", "title": "菲林", "to_get_time": "1695172190"},
        {"code": "FUTURE01", "title": "菲林", "to_get_time": "1795172400"},
        {"code": "INVALID01", "title": "菲林", "to_get_time": "bad"},
        {"code": "GLOBAL01", "title": "国际服限定"},
        {"code": "12345678", "title": "数字"},
        {"code": {}, "title": "字段损坏"}, None,
    ])
    with respx.mock() as router:
        router.get(_miyolive.INDEX).respond(200, json=sample["index"])
        router.get(_miyolive.REFRESH).respond(200, json=sample["refresh"])
        async with httpx.AsyncClient() as client:
            result = await _miyolive.read_live(client, "zzz", KEY, "3.4", now, discovered=True)
    assert [row[0] for row in result.codes] == ["SAMPLEZZZ001"] * count


@pytest.mark.parametrize("token", [
    "PENDING", "COMINGSOON", "XXXXXXXX", "TBD123", "UNRELEASED", "已过期", "已领完",
    "待直播公布", "12月13日", "兑换码一", "未开放领取",
])
def test_program_status_strings_are_not_redemption_codes(token):
    assert not _miyolive.is_revealed(token)
    assert not _miyolive.recap_codes("本次前瞻兑换码：" + token)
    assert _miyolive.is_revealed("星海相约再会")


def test_a_raffle_or_private_prize_cannot_supply_a_public_expiry():
    for label in ["抽奖兑换码", "中奖福利兑换码", "私信专属兑换码"]:
        article = _miyolive.Article(
            "4.8版本前瞻节目速览", f"{label}将于12月14日 00:00失效。",
            "https://www.miyoushe.com/sr/article/11", HSR_NOW,
        )
        assert not hoyo._program_deadlines([article])


@pytest.mark.parametrize("headline", ["4.8版本前瞻节目速览", "4.8版本「示例」前瞻特别节目回顾长图"])
async def test_hsr_operator_post_supplies_only_the_link(sample, headline):
    recap = sample["hsr"]
    recap["post"]["subject"] = headline
    recap["post"]["structured_content"] = json.dumps([
        {"insert": "本次节目兑换码将于2026年12月14日00:00失效。"},
    ])
    club = deepcopy(recap)
    club["post"].update(
        uid="80823548", post_id="444", subject="4.8版本前瞻讨论活动开启",
        structured_content=json.dumps([{
            "insert": "抽奖兑换码：IGNORE88，报名截止12月13日 22:00",
            "attributes": {"link": _miyolive.WEB.format(act_id=KEY) + "&game_biz=hkrpg"},
        }]),
    )
    club["user"]["uid"] = "80823548"
    foreign = deepcopy(club)
    foreign["post"]["structured_content"] = foreign["post"]["structured_content"].replace(
        KEY, "ea202601010000000002",
    ).replace("hkrpg", "nap")
    sample["index"]["data"].update(game="hkrpg", live={
        "title": "星铁4.8前瞻", "start": "2026-12-11 19:00:00",
        "end": "2026-12-11 20:32:00", "code_ver": "v48",
    })
    batch = {"code_list": [{"title": "星琼×100", "code": "STAR001"}]}
    with respx.mock(assert_all_called=False) as router:
        _main_sources(router)
        search = router.get(_miyolive.SEARCH).mock(side_effect=[
            httpx.Response(200, json=_search(recap)),
            httpx.Response(200, json=_search(foreign, club)),
        ])
        index = router.get(_miyolive.INDEX).respond(200, json=sample["index"])
        router.get(_miyolive.REFRESH).respond(200, json={"retcode": 0, "data": batch})
        router.route().respond(403)
        async with httpx.AsyncClient() as client:
            (code,) = await HSRAdapter(client, None, HSR_NOW).fetch_codes()
    assert [req.request.url.params["keyword"] for req in search.calls] == [
        "版本前瞻节目速览", "前瞻讨论",
    ]
    assert index.calls[0].request.headers["x-rpc-act_id"] == KEY
    assert (code.code, code.expire_at) == ("STAR001", HSR_END)


@pytest.mark.parametrize("delta,visible", [(-1, True), (0, False), (1, False)])
async def test_missing_button_uses_only_a_timed_cn_wiki_match(sample, delta, visible):
    now = ZZZ_END + timedelta(seconds=delta)
    with respx.mock(assert_all_called=False) as router:
        _main_sources(router)
        router.get(_miyolive.SEARCH).respond(200, json=_search(sample["zzz"]))
        nav = router.post(_miyolive.TOOLS).respond(200, json=EMPTY)
        wiki = router.get(_bwiki.URLS["zzz"]).respond(200, text=TABLE)
        router.route().respond(403)
        async with httpx.AsyncClient() as client:
            _, result = await run_adapter(ZZZAdapter(client, None, now))
    assert nav.call_count == 2 * int(visible)
    assert wiki.call_count == int(visible)
    assert result.codes is not None and not result.authoritative_code_scopes
    assert not result.official_issues and not result.expired_code_keys
    assert [(r.code, r.expire_at, r.source_url) for r in result.codes] == (
        [("SAMPLEZZZ001", ZZZ_END, _bwiki.URLS["zzz"])] if visible else []
    )


@pytest.mark.parametrize("before,after", [
    ("3.4前瞻", "3.3前瞻"), ("3.4前瞻", "3.4礼包"),
    ("2026/11/22 23:59:59", "2026/11/22 23:59:58"),
    ("2026/11/22 23:59:59", "永久有效"), ("国服</td>", "通用</td>"),
    ("国服</td>", "国际服</td>"), ("国服</td>", "</td>"),
    ("<td></td>", "<td>限量</td>"), ("2026-11-21", "2026-11-15"),
    ("菲林", "星琼"), ("SAMPLEZZZ001", "PENDING"),
])
async def test_community_table_cannot_guess_server_reward_version_or_time(before, after):
    with respx.mock() as router:
        router.get(_bwiki.URLS["zzz"]).respond(200, text=TABLE.replace(before, after))
        async with httpx.AsyncClient() as client:
            assert not await _bwiki.zzz_preview(client, ZZZ_NOW, "3.4", ZZZ_END)


@pytest.mark.parametrize("change", ["header", "partial", "future", "wrong_game", "span", "same"])
def test_malformed_or_ambiguous_table_fails_closed(change):
    page = {
        "header": TABLE.replace("有效期", "使用限制"),
        "partial": TABLE.replace("<td>国服</td>", ""),
        "future": TABLE.replace("2026-11-21T", "2026-11-25T"),
        "wrong_game": TABLE.replace("/zzz/", "/sr/"),
        "span": TABLE.replace("<td>国服", '<td rowspan="2">国服'),
        "same": TABLE.replace("WAIT99", "SAMPLEZZZ001"),
    }[change]
    with pytest.raises(ValueError):
        _bwiki.parse_listing(page, "zzz", ZZZ_NOW)


@pytest.mark.parametrize("mismatch", ["", "author", "app", "url", "version", "old", "unrelated"])
async def test_taptap_only_supplies_matching_publisher_deadline(sample, mismatch):
    app = "https://www.taptap.cn/app/234493"
    url = "https://www.taptap.cn/moment/1111"
    row = {
        "headline": "情报总览丨《绝区零》3.4版本 - 讨论",
        "author": {"@type": "Organization", "url": app},
        "url": url,
        "datePublished": "2026-11-20T19:35:00+08:00",
        "text": "本次特别节目中的兑换码将于11月22日 23:59:59失效。兑换码：IGNORE11",
    }
    if mismatch == "author":
        row["author"]["@type"] = "Person"
    elif mismatch == "app":
        row["author"]["url"] = "https://www.taptap.cn/app/224267"
    elif mismatch == "url":
        row["url"] += "2"
    elif mismatch == "version":
        row["headline"] = "情报总览丨绝区零3.3版本"
    elif mismatch == "old":
        row["datePublished"] = "2025-11-20T19:35:00+08:00"
    elif mismatch == "unrelated":
        row["text"] = "兑换码福利。投稿活动截止11月22日 23:59:59"
    post = sample["zzz"]
    post["post"]["structured_content"] = '[{"insert":"节目现已结束，记得及时领取兑换码。"}]'
    with respx.mock(assert_all_called=False) as router:
        _main_sources(router)
        router.get(_miyolive.SEARCH).respond(200, json=_search(post))
        router.get(f"{app}/topic?type=official").respond(
            200, text='<a href="/moment/1111">情报总览</a>',
        )
        detail = router.get(url).respond(
            200, text=f'<script data-hid="moment-ld-json">{json.dumps(row)}</script>',
        )
        nav = router.post(_miyolive.TOOLS).respond(200, json=EMPTY)
        router.get(_bwiki.URLS["zzz"]).respond(200, text=TABLE)
        router.route().respond(403)
        async with httpx.AsyncClient() as client:
            result = await ZZZAdapter(client, None, ZZZ_NOW).fetch_codes()
    assert detail.call_count == 1
    assert nav.call_count == 2 * int(not mismatch)
    assert [item.code for item in result] == ([] if mismatch else ["SAMPLEZZZ001"])


@pytest.mark.parametrize("shift,open_window", [(-1, False), (0, True), (86400 * 4, False)])
async def test_only_a_started_dated_teaser_can_trigger_the_backup(sample, shift, open_window):
    post = deepcopy(sample["zzz"])
    start = datetime(2026, 11, 20, 18, 30, tzinfo=CN_TZ)
    now = start + timedelta(seconds=shift)
    post["post"].update(
        subject="【转发抽奖】《绝区零》3.4版本「示例」前瞻特别节目预告",
        structured_content=json.dumps([{
            "insert": "《绝区零》3.4版本前瞻特别节目，将于11月20日 18:30正式开启！\n"
                      "兑换码：PRIVATE999\n抽奖兑换码将于11月23日 22:00失效。",
        }]),
        created_at=int((start - timedelta(days=4)).timestamp()),
    )
    with respx.mock(assert_all_called=False) as router:
        _main_sources(router, post)
        router.get(hoyo.MIYOUSHE_POST_FULL_URL).respond(200, json={"data": {"post": post}})
        search = router.get(_miyolive.SEARCH).respond(200, json=_search(sample["zzz"]))
        nav = router.post(_miyolive.TOOLS).respond(200, json=sample["tools"])
        router.route().respond(403)
        async with httpx.AsyncClient() as client:
            codes = await ZZZAdapter(client, None, now).fetch_codes()
    assert search.call_count == int(open_window)
    assert not nav.calls and not codes  # Future recap and teaser prizes are both excluded.


def test_program_start_rolls_new_year_without_using_signup_or_missing_time():
    post = _miyolive.Article(
        "星铁4.8版本前瞻特别节目预告", "前瞻特别节目将于1月2日19:30正式播出",
        "https://www.miyoushe.com/sr/article/1", datetime(2026, 12, 29, tzinfo=CN_TZ),
    )
    now = datetime(2027, 1, 2, 19, 31, tzinfo=CN_TZ)
    assert _miyolive.announced_program(post, now) == "4.8"
    for text in ["投稿将于1月2日 19:30正式开启", "前瞻特别节目将于1月32日19:30正式播出"]:
        assert _miyolive.announced_program(post._replace(text=text), now) is None


@pytest.mark.parametrize("state", [
    "no_code", "future", "retired", "wrong_event", "conflict", "multiple_links",
])
async def test_official_hold_or_disagreement_cannot_be_overridden_by_the_wiki(sample, state):
    posts = [sample["zzz"]]
    if state == "no_code":
        sample["refresh"]["data"]["code_list"] = []
    elif state == "future":
        sample["index"]["data"]["live"]["start"] = "2026-11-22 18:00"
        sample["index"]["data"]["live"]["end"] = "2026-11-22 19:00"
    elif state == "retired":
        sample["index"] = {"retcode": -500007, "data": None}
    elif state == "wrong_event":
        sample["index"]["data"]["game"] = "hkrpg"
    elif state == "multiple_links":
        nav = sample["tools"]["data"]["list"][0]["navigators"][1]
        nav["app_path"] = nav["web_path"].replace(KEY, "ea202601010000000003")
    else:
        other = deepcopy(posts[0])
        other["post"]["post_id"] = "10021"
        original = other["post"]["structured_content"]
        other["post"]["structured_content"] = original.replace("23:59:59", "17:00:00")
        posts.append(other)
    with respx.mock(assert_all_called=False) as router:
        _main_sources(router)
        router.get(_miyolive.SEARCH).respond(200, json=_search(*posts))
        router.post(_miyolive.TOOLS).respond(200, json=sample["tools"])
        index = router.get(_miyolive.INDEX).respond(200, json=sample["index"])
        router.get(_miyolive.REFRESH).respond(200, json=sample["refresh"])
        wiki = router.get(_bwiki.URLS["zzz"]).respond(200, text=TABLE)
        router.route().respond(403)
        async with httpx.AsyncClient() as client:
            _, result = await run_adapter(ZZZAdapter(client, None, ZZZ_NOW))
    assert not wiki.calls and result.codes == []
    assert index.call_count == int(state not in ("conflict", "multiple_links"))
    assert ("cn/前瞻期限不一" in result.code_issues) == (state == "conflict")


@pytest.mark.parametrize("status", [403, 429, 1034])
async def test_restriction_ends_board_lookups_and_leaves_other_sources_intact(sample, status):
    recap = sample["hsr"]
    recap["post"]["structured_content"] = '[{"insert":"本次兑换码将于12月14日00:00失效。"}]'
    panel = (FIXTURES / "gachage_regions.html").read_text(encoding="utf-8")
    with respx.mock(assert_all_called=False) as router:
        _main_sources(router, recap)
        router.get(hoyo.MIYOUSHE_POST_FULL_URL).respond(200, json={"data": {"post": recap}})
        search = router.get(_miyolive.SEARCH)
        if status == 1034:
            search.respond(200, json={"retcode": 1034})
        else:
            search.respond(status)
        nav = router.post(_miyolive.TOOLS).respond(200, json=EMPTY)
        router.get(HSRAdapter.cn_codes_url).respond(
            200, text=panel.replace("2026-12-19", "2026-12-10"),
        )
        router.route().respond(403)
        async with httpx.AsyncClient() as client:
            _, result = await run_adapter(HSRAdapter(client, None, HSR_NOW))
    assert search.call_count == 1 and not nav.calls
    assert "cn/米游社前瞻速览" in result.code_issues
    assert {c.code for c in result.codes} == {"CN2026", "CNUNTIL"}
    assert result.authoritative_code_scopes == {(HSRAdapter.cn_codes_url, "cn")}


async def test_category_pointer_alone_cannot_issue_a_code_or_borrow_a_live_link(sample):
    pointer = deepcopy(sample["hsr"])
    post = pointer["post"]
    post.update(uid="0", game_id=0, content=_miyolive.WEB.format(act_id=KEY))
    with respx.mock(assert_all_called=False) as router:
        _main_sources(router)
        router.get(hoyo.MIYOUSHE_NEWS_URL).respond(200, json={"data": {"list": [pointer]}})
        router.get(hoyo.MIYOUSHE_POST_FULL_URL).respond(200, json={"retcode": 1034})
        router.get(_miyolive.SEARCH).respond(200, json=_search())
        live = router.get(_miyolive.INDEX).respond(200, json=sample["index"])
        router.route().respond(403)
        async with httpx.AsyncClient() as client:
            assert not await HSRAdapter(client, None, HSR_NOW).fetch_codes()
    assert not live.calls
