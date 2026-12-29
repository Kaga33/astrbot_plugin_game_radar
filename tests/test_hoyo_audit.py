import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest
import respx

from src.adapters import hoyoverse_base as hoyo
from src.adapters.hsr import HSRAdapter
from src.code_ranking import is_historical_code
from src.config import CN_TZ
from src.merger import merge, run_adapter
from src.models import ManualOverride

NOW = datetime(2026, 12, 20, 12, tzinfo=CN_TZ)
PANELS = (Path(__file__).parent / "fixtures" / "gachage_regions.html").read_text(encoding="utf8")
EMPTY = {"retcode": 0, "data": {"list": []}}
TITLE = "4.7版本停服更新维护公告"
HSR_CMS = (
    "https://act-api-takumi-static.mihoyo.com/content_v2_user/app/1963de8dc19e461c/getContentList"
)


def _post(pid, title, text=""):
    return {"post": {"post_id": pid, "subject": title, "content": text}}


@pytest.mark.parametrize("status", [200, 403])
async def test_first_restricted_detail_uses_each_remaining_summary_without_more_requests(status):
    async def restricted(request):
        await asyncio.sleep(0)
        return httpx.Response(status, json={"retcode": 1034})

    posts = [_post(str(i), TITLE, f"列表内容{i}")["post"] for i in range(5)]
    with respx.mock() as mock:
        route = mock.get(hoyo.MIYOUSHE_POST_FULL_URL).mock(side_effect=restricted)
        async with httpx.AsyncClient() as client:
            adapter = HSRAdapter(client, None, NOW)
            rows = await adapter._miyoushe_details(posts)
            assert [row[2] for row in rows] == [p["content"] for p in posts]
            assert adapter.source_issues == {"cn/米游社详情"}
            assert route.call_count == 1


async def test_same_version_independent_servers_and_cached_localized_hoyolab_feed():
    cn = _post("101", TITLE, "维护时间：2026年12月19日 06:00-11:00")
    gl = _post("202", TITLE, "维护时间：2026年12月19日 07:00-12:00")
    misleading = _post("303", "4.7版本不停服更新公告")
    with respx.mock(assert_all_called=False) as mock:
        mock.get(HSRAdapter.ann_content_url).respond(200, json=EMPTY)
        mock.get(HSR_CMS).respond(200, json=EMPTY)
        mock.get(hoyo.MIYOUSHE_USER_POST_URL).respond(200, json=EMPTY)
        mock.get(hoyo.MIYOUSHE_POST_FULL_URL).respond(200, json={"data": {"post": cn}})
        detail = mock.get(hoyo.HOYOLAB_POST_FULL_URL).respond(200, json={"data": {"post": gl}})
        cnlist = mock.get(hoyo.MIYOUSHE_NEWS_URL).respond(200, json={"data": {"list": [cn]}})
        posts = mock.get(hoyo.HOYOLAB_NEWS_URL).respond(
            200, json={"data": {"list": [_post("202", TITLE), misleading]}}
        )
        mock.get(HSRAdapter.prydwen_codes_url).respond(
            200, text='<article class="code-card" data-code="CN2026" data-state="active"></article>'
        )
        mock.get(HSRAdapter.cn_codes_url).respond(200, text=PANELS)
        async with httpx.AsyncClient() as client:
            _, observed = await run_adapter(HSRAdapter(client, None, NOW))
    for route in (cnlist, posts):
        queries = [c.request.url.params for c in route.calls]
        assert len(queries) == 3
        assert [q["page_size"] for q in queries if q["type"] == "3"] == ["50"]
    assert detail.call_count == 1
    assert posts.calls[0].request.headers["x-rpc-language"] == "zh-cn"
    assert {(m.server, m.start_time.hour, m.end_time.hour) for m in observed.maintenance} == {
        ("cn", 6, 11),
        ("global", 7, 12),
    }
    assert not observed.code_issues and not observed.maintenance_issues
    assert ("CN2026", "global") in observed.hold_undated_keys
    assert ("OLDGIFT", "cn") in observed.expired_code_keys
    merged = merge(None, {"hsr": observed}, ManualOverride(), [HSRAdapter], NOW)
    assert {(c.code, c.server) for c in merged.games["hsr"].codes} == {
        ("CN2026", "cn"),
        ("CNUNTIL", "cn"),
    }


async def test_cross_check_requires_two_matching_current_international_listings():
    primary = HSRAdapter.prydwen_codes_url
    rows = {("NOTCN99", "global", primary), ("CN2026", "global", primary)}
    with respx.mock() as mock:
        panel = mock.get(HSRAdapter.cn_codes_url).respond(200, text=PANELS)
        async with httpx.AsyncClient() as client:
            adapter = HSRAdapter(client, None, NOW)
            adapter.listed_codes.update(rows)
            await adapter._cn_community_codes()
            assert adapter.corroborated_keys == {("NOTCN99", "global")}
            assert adapter.hold_undated_keys == {("CN2026", "global")}
            adapter.reset_authoritative_code_scopes()
            adapter.listed_codes.update({
                ("NOTCN99", "cn", primary), ("NOTCN99", "global", "https://other.invalid"),
            })
            await adapter._cn_community_codes()
            assert not adapter.corroborated_keys
            adapter.listed_codes.update(rows)
            for invalid in ("待核实", "限量", ""):
                panel.respond(200, text=PANELS.replace("长期码", invalid))
                await adapter._cn_community_codes()
                assert not adapter.corroborated_keys


async def test_missing_or_stale_cn_panel_cannot_retire_and_valid_empty_can():
    url = HSRAdapter.cn_codes_url
    with respx.mock(assert_all_called=False) as mock:
        panel = mock.get(url).mock(
            side_effect=[
                httpx.Response(200, text=t)
                for t in [
                    PANELS,
                    PANELS.replace("2026-12-19", "2026-10-14"),
                    PANELS.replace("data-code-row", "unknown"),
                    "<section>国服</section>",
                    PANELS.replace('class="card code-row"', 'class="card code-row is-expired"'),
                ]
            ]
        )
        mock.route().respond(403)
        async with httpx.AsyncClient() as client:
            state = None
            for i in range(5):
                adapter = HSRAdapter(client, None, NOW)
                _, result = await run_adapter(adapter)
                state = merge(state, {"hsr": result}, ManualOverride(), [HSRAdapter], NOW)
                if i in (0, 4):
                    assert (url, "cn") in result.authoritative_code_scopes
                else:
                    assert not result.authoritative_code_scopes
                active = {c.code for c in state.games["hsr"].codes if c.status == "active"}
                assert active == ({"CN2026", "CNUNTIL"} if i < 4 else set())
        assert panel.call_count == 5
        assert (
            len(
                [
                    call
                    for call in mock.calls
                    if str(call.request.url).startswith(hoyo.HOYOLAB_NEWS_URL)
                ]
            )
            == 5
        )


@pytest.mark.parametrize("seconds", [-1, 0, 1])
async def test_cn_panel_loses_authority_at_thirty_days_even_when_global_is_newer(seconds):
    boundary = datetime(2026, 12, 29, tzinfo=CN_TZ)
    page = PANELS.replace("2026-12-19", "2026-11-29", 1)
    with respx.mock() as mock:
        mock.get(HSRAdapter.cn_codes_url).respond(200, text=page)
        mock.get(HSRAdapter.prydwen_codes_url).respond(
            200,
            text='<article class="code-card" data-code="NOTCN99" data-state="active"></article>',
        )
        mock.route().respond(403)
        async with httpx.AsyncClient() as client:
            _, result = await run_adapter(
                HSRAdapter(client, None, boundary + timedelta(seconds=seconds))
            )
    assert ("cn/Gachage" in result.code_issues) == (seconds >= 0)
    assert ((HSRAdapter.cn_codes_url, "cn") in result.authoritative_code_scopes) == (seconds < 0)
    assert ("NOTCN99", "global") in result.corroborated_keys
    assert {row.code for row in result.codes if row.server == "cn"} == (
        {"CN2026"} if seconds < 0 else set()
    )


@pytest.mark.parametrize("day", [0, 15, 60])
async def test_cold_fetch_does_not_reissue_undated_pinned_post(day):
    async with httpx.AsyncClient() as client:
        adapter = HSRAdapter(client, None, NOW)
        old, dated = await adapter.build_codes_from_text(
            title="活动兑换码",
            text="",
            source_url="https://example.com/news",
            published_at=NOW - timedelta(days=day),
            structured_codes=[
                ("PINNED88", "", None),
                ("EXTEND22", "", NOW + timedelta(days=1)),
            ],
        )
    assert is_historical_code(old) == (day > 14)
    assert not is_historical_code(dated)


async def test_cn_list_supplies_exact_link_without_details_and_keeps_other_failures_visible():
    title = "4.7版本「此刻,将群星付之一笑」版本更新说明"
    ann = {
        "title": title,
        "content": "维护时间：2026年12月19日 06:00-11:00\n维护补偿：星琼*300",
    }
    posts = [
        _post("444", title.replace("4.7", "4.8")),
        _post("555", title.replace(",", "，")),
        _post("666", "4.7版本更新维护预告"),
    ]
    with respx.mock(assert_all_called=False) as mock:
        mock.get(HSRAdapter.ann_content_url).respond(200, json={"data": {"list": [ann]}})
        mock.get(HSR_CMS).respond(200, json=EMPTY)
        mock.get(hoyo.MIYOUSHE_NEWS_URL).respond(200, json={"data": {"list": posts}})
        detail = mock.get(hoyo.MIYOUSHE_POST_FULL_URL).respond(200, json={"retcode": 1034})
        mock.get(hoyo.HOYOLAB_NEWS_URL).respond(200, json=EMPTY)
        async with httpx.AsyncClient() as client:
            adapter = HSRAdapter(client, None, NOW)
            rows = await adapter.fetch_maintenance()
            assert len(rows) == 1
            assert rows[0].source_url == "https://www.miyoushe.com/sr/article/555"
            assert rows[0].server == "cn" and "300" in rows[0].compensation
            assert adapter.source_issues == {"cn/米游社详情"}
            assert "555" not in {c.request.url.params["post_id"] for c in detail.calls}
            calls = detail.call_count
            _, _, text, _, _ = await adapter._fetch_miyoushe_post_detail(
                _post("777", "兑换码", "列表正文")["post"]
            )
            assert text == "列表正文" and detail.call_count == calls


@pytest.mark.parametrize("data", [{}, {"post": _post("999", "错误详情", "兑换码：WRONG123")}])
async def test_invalid_or_mismatched_post_does_not_silently_replace_list_text(data):
    with respx.mock() as mock:
        mock.get(hoyo.HOYOLAB_POST_FULL_URL).respond(200, json={"retcode": 0, "data": data})
        async with httpx.AsyncClient() as client:
            adapter = HSRAdapter(client, None, NOW)
            pid, _, text = await adapter._fetch_hoyolab_post_detail(
                _post("123", "兑换码", "列表正文")["post"]
            )
            assert (pid, text) == ("123", "列表正文")
            assert adapter.source_issues == {"global/HoYoLAB-detail"}


def test_avoid_unrelated_detail_requests_but_keep_explicit_gifts():
    assert not hoyo._code_candidate("【米游币兑换中心】本周上新")
    assert not hoyo._code_candidate("角色前瞻 | 艾莲")
    assert hoyo._code_candidate("角色前瞻 | 直播兑换码")
    assert hoyo._code_candidate("4.8版本前瞻特别节目回顾长图")


async def test_truncated_list_excerpt_never_creates_a_second_code_on_detail_failure():
    text = (
        "前瞻特别节目兑换码（星琼*300）：\nLISTCODE72\nSAMPLE12345C\n"
        "兑换码将于12月22日 00:00失效"
    )
    excerpt = "前瞻特别节目兑换码(星琼*300): LISTCODE72 SAMPLE12345"
    post = _post("888", "4.8版本前瞻", excerpt)["post"]
    post["structured_content"] = json.dumps([{"insert": text}])
    with respx.mock() as mock:
        mock.get(hoyo.MIYOUSHE_POST_FULL_URL).respond(200, json={"retcode": 1034})
        async with httpx.AsyncClient() as client:
            adapter = HSRAdapter(client, None, NOW)
            _, title, result, url, _ = await adapter._fetch_miyoushe_post_detail(post)
            assert result == text
            codes = await adapter.build_codes_from_text(title=title, text=result, source_url=url)
            assert {c.code for c in codes} == {"LISTCODE72", "SAMPLE12345C"}
            assert all(c.expire_at == datetime(2026, 12, 22, tzinfo=CN_TZ) for c in codes)


@pytest.mark.parametrize("status", [403, 429])
async def test_shared_hoyolab_rate_limit_stops_all_games_this_round_only(status, monkeypatch):
    from src.adapters import prepare_collection
    from src.adapters.genshin import GenshinAdapter
    from src.adapters.zzz import ZZZAdapter

    messages = []
    monkeypatch.setattr(hoyo.logger, "info", lambda *args: messages.append(args))
    with respx.mock() as mock:
        listing = mock.get(hoyo.HOYOLAB_NEWS_URL).respond(json=EMPTY)
        detail = mock.get(hoyo.HOYOLAB_POST_FULL_URL).respond(status)
        async with httpx.AsyncClient() as client:
            games = [cls(client, None, NOW) for cls in (GenshinAdapter, HSRAdapter, ZZZAdapter)]
            prepare_collection(games)
            assert games[0].hoyolab.interval > 0
            games[0].hoyolab.interval = 0
            assert await games[0]._get_hoyolab_news(1) == []
            entries = await asyncio.gather(*(
                game._fetch_hoyolab_post_detail(_post(str(index), "兑换码", f"正文{index}")["post"])
                for index, game in enumerate(games)
            ))
            assert detail.call_count == 1 and len(messages) == 1
            assert [text for _, _, text in entries] == ["正文0", "正文1", "正文2"]
            assert all("global/HoYoLAB-detail" in game.source_issues for game in games)
            assert await games[0]._get_hoyolab_news(1) == []
            with pytest.raises(ValueError):
                await games[1]._get_hoyolab_news(2)
            assert listing.call_count == 1
            next_round = HSRAdapter(client, None, NOW + timedelta(hours=1))
            prepare_collection([next_round])
            assert await next_round._get_hoyolab_news(1) == []
            assert listing.call_count == 2 and not next_round.hoyolab.blocked


async def test_limit_on_listing_keeps_earlier_list_but_avoids_further_detail_calls():
    with respx.mock() as mock:
        listing = mock.get(hoyo.HOYOLAB_NEWS_URL).mock(side_effect=[
            httpx.Response(200, json=EMPTY), httpx.Response(429),
        ])
        async with httpx.AsyncClient() as client:
            adapter = HSRAdapter(client, None, NOW)
            await adapter._get_hoyolab_news(1)
            with pytest.raises(httpx.HTTPStatusError):
                await adapter._get_hoyolab_news(2)
            with pytest.raises(ValueError):
                await adapter._get_hoyolab_news(3)
            assert await adapter._get_hoyolab_news(1) == []
            _, _, text = await adapter._fetch_hoyolab_post_detail(
                _post("123", "兑换码", "列表正文")["post"]
            )
            assert text == "列表正文"
        assert len(mock.calls) == listing.call_count == 2
