"""A same-cutoff pair may fill a missing Star Rail preview, never confirm a full inventory."""

import json
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest
import respx

from src.adapters import _hsr_preview as preview
from src.adapters import _miyolive as live
from src.adapters import hoyoverse_base as hoyo
from src.adapters.hsr import HSRAdapter
from src.briefing import code_list
from src.config import CN_TZ
from src.merger import merge, run_adapter
from src.models import GameData, ManualOverride, RadarData, filter_legacy_compatible_data
from src.service import SubscriptionStore, build_codes_forward_bundle

NOW = datetime(2026, 12, 11, 22, tzinfo=CN_TZ)
END = datetime(2026, 12, 14, tzinfo=CN_TZ)
STAMP = END.isoformat()
ASCII = ("SAMPLEHSR101", "SAMPLEHSR102", "SAMPLEHSR103")
CHINESE = ("示例列车一", "示例列车二", "示例列车三")
EMPTY = {"retcode": 0, "data": {"list": []}}
CMS = "https://act-api-takumi-static.mihoyo.com/content_v2_user/app/1963de8dc19e461c/getContentList"


def _lists(tokens):
    march = [
        {"server": "cn", "code": code.lower(), "expires_at": STAMP} for code in tokens
    ] + [
        {"server": "cn", "code": "LONGTERM", "expires_at": "2099-12-31T23:59:59+08:00"},
        {"server": "global", "code": "OVERSEAS1001", "expires_at": STAMP},
    ]
    copilot = {"codes": {
        "CN": {code: {"expires_at": STAMP} for code in reversed(tokens)},
        "OVERSEA": {"OVERSEAS1001": {"expires_at": STAMP}},
    }}
    return march, copilot


def _routes(router, tokens):
    for url in (CMS, hoyo.MIYOUSHE_USER_POST_URL, hoyo.MIYOUSHE_NEWS_URL, hoyo.HOYOLAB_NEWS_URL):
        router.get(url).respond(200, json=EMPTY)
    sample = json.loads((Path(__file__).parent / "fixtures/hoyo_cn_program.json").read_text())
    recap = sample["hsr"]
    recap["post"].update(
        subject="4.8版本「示例」前瞻特别节目回顾长图",
        structured_content=json.dumps([{"insert": "兑换码将于2026年12月14日00:00失效。"}]),
    )
    router.get(live.SEARCH, params={"keyword": "版本前瞻节目速览"}).respond(
        200, json={"retcode": 0, "data": {"posts": [recap]}},
    )
    router.get(live.SEARCH, params={"keyword": "前瞻讨论"}).respond(
        200, json={"retcode": 0, "data": {"posts": []}},
    )
    menu = router.post(live.TOOLS).respond(200, json=EMPTY)
    first, second = _lists(tokens)
    march = router.get(preview.MARCH).respond(200, json=first)
    copilot = router.get(preview.COPILOT).respond(200, json=second)
    return menu, march, copilot


@pytest.mark.parametrize("tokens", [ASCII, CHINESE])
async def test_same_cn_batch_uses_the_official_cutoff_and_only_notifies_once(tokens, tmp_path):
    with respx.mock(assert_all_called=False) as router:
        menu, march, copilot = _routes(router, tokens)
        router.route().respond(403)
        async with httpx.AsyncClient() as client:
            _, result = await run_adapter(HSRAdapter(client, None, NOW))
    assert menu.call_count == 2 and march.call_count == copilot.call_count == 1
    assert not result.authoritative_code_scopes and not result.listed_codes
    assert not result.official_issues and result.official_preview_deadline == END
    assert all(r.source_url == preview.SOURCE and not r.rewards for r in result.codes)
    base = RadarData(generated_at=NOW, games={"hsr": GameData(name="星铁")})
    snap = merge(base, {"hsr": result}, ManualOverride(), [HSRAdapter], NOW)
    assert {(c.code, c.server, c.expire_at) for c in snap.games["hsr"].codes} == {
        (code, "cn", END) for code in tokens
    }
    legacy = filter_legacy_compatible_data(snap)
    assert {c.code for c in code_list(legacy, NOW)} == {k for k in tokens if k.isascii()}
    store = SubscriptionStore(tmp_path, clock=lambda: NOW)
    store.subscribe_targets("room", {"hsr": ["cn"]})
    store.subscribe_targets("other", {"hsr": ["global"]})
    assert not store.compute_push_notifications(base)
    sent = store.compute_push_notifications(RadarData.model_validate_json(snap.model_dump_json()))
    assert sent.keys() == {"room"} and all(code in sent["room"] for code in tokens)
    assert not store.compute_push_notifications(snap)
    assert not build_codes_forward_bundle(merge(snap, {}, ManualOverride(), [HSRAdapter], END))


async def test_same_cutoff_correction_replaces_only_the_old_community_batch():
    replacement = ("SAMPLEHSR201", *ASCII[1:])
    with respx.mock(assert_all_called=False) as router:
        _, march, copilot = _routes(router, ASCII)
        router.route().respond(403)
        async with httpx.AsyncClient() as client:
            _, first = await run_adapter(HSRAdapter(client, None, NOW))
            old = merge(None, {"hsr": first}, ManualOverride(), [HSRAdapter], NOW)
            other = first.codes[0].model_copy(update={
                "code": "OTHER001", "source_url": "https://example.org/other",
                "source_title": "独立活动", "channel": "",
            })
            old.games["hsr"].codes.append(other)
            left, right = _lists(replacement)
            march.respond(200, json=left)
            copilot.respond(200, json=right)
            now = NOW + timedelta(minutes=1)
            _, second = await run_adapter(HSRAdapter(client, None, now))
    current = merge(old, {"hsr": second}, ManualOverride(), [HSRAdapter], now)
    assert {row.code for row in code_list(current, now)} == {*replacement, "OTHER001"}


@pytest.mark.parametrize("case", [
    "missing", "mixed", "wrong", "duplicate", "reused", "placeholder", "private",
    "first_deadline", "other_deadline", "ambiguous", "wrong_region", "status", "unavailable",
])
async def test_community_mismatches_never_supply_a_partial_batch(case):
    first, second = _lists(ASCII)
    cn = second["codes"]["CN"]
    if case == "missing":
        del cn[ASCII[1]]
    elif case == "mixed":
        first[0]["server"] = "global"
    elif case == "wrong":
        cn["OTHERHSR1000"] = cn.pop(ASCII[0])
    elif case == "duplicate":
        first[0]["code"] = ASCII[2]
    elif case == "reused":
        first[-1]["code"] = ASCII[2]
    elif case in ("private", "placeholder", "unavailable"):
        token = {
            "private": "私信专属示例", "placeholder": "暂未公布", "unavailable": "NOTAVAILABLE",
        }[case]
        first[1]["code"] = token
        cn[token] = cn.pop(ASCII[1])
    elif case == "first_deadline":
        first[0]["expires_at"] = (END - timedelta(seconds=1)).isoformat()
    elif case == "other_deadline":
        cn[ASCII[1]]["expires_at"] = (END + timedelta(seconds=1)).isoformat()
    elif case == "ambiguous":
        cn[ASCII[0]]["expires_at"] = END.replace(tzinfo=None).isoformat()
    elif case == "wrong_region":
        del second["codes"]["CN"]
    else:
        cn[ASCII[1]]["status"] = "expired"
    with respx.mock(assert_all_called=False) as router:
        router.get(preview.MARCH).respond(200, json=first)
        router.get(preview.COPILOT).respond(200, json=second)
        async with httpx.AsyncClient() as client:
            with pytest.raises(ValueError):
                await preview.preview(client, NOW, END)


@pytest.mark.parametrize("status", [403, 429, 503, 200])
async def test_stop_on_a_failed_or_stale_first_list(status):
    with respx.mock() as router:
        first = router.get(preview.MARCH).respond(status, json=[])
        async with httpx.AsyncClient() as client:
            if status == 200:
                assert not await preview.preview(client, NOW, END)
            else:
                with pytest.raises(httpx.HTTPStatusError):
                    await preview.preview(client, NOW, END)
            assert not await preview.preview(client, END, END)
            assert not await preview.preview(client, NOW, NOW + timedelta(days=5))
    assert first.call_count == 1


@pytest.mark.parametrize("status", [403, 429, 503, 1034])
async def test_failed_official_menu_does_not_count_as_a_missing_button(status):
    with respx.mock(assert_all_called=False) as router:
        menu, march, copilot = _routes(router, ASCII)
        if status == 1034:
            menu.respond(200, json={"retcode": 1034})
        else:
            menu.respond(status)
        router.route().respond(403)
        async with httpx.AsyncClient() as client:
            _, result = await run_adapter(HSRAdapter(client, None, NOW))
    assert menu.call_count == 1 and not march.calls and not copilot.calls
    assert "cn/米游社直播入口" in result.code_issues and not result.codes


@pytest.mark.parametrize("state", ["partial", "empty", "retired", "different", "offline"])
async def test_publisher_or_list_disagreement_can_withhold_cached_community_codes(state):
    now = NOW
    with respx.mock(assert_all_called=False) as router:
        menu, march, copilot = _routes(router, ASCII)
        index = router.get(live.INDEX)
        refresh = router.get(live.REFRESH)
        router.route().respond(403)
        async with httpx.AsyncClient() as client:
            _, first = await run_adapter(HSRAdapter(client, None, now))
            original = merge(None, {"hsr": first}, ManualOverride(), [HSRAdapter], now)
            assert len(code_list(original, now)) == 3
            if state == "different":
                copilot.respond(200, json=_lists(CHINESE)[1])
            elif state == "offline":
                march.respond(503)
            else:
                key = "ea202601010000000005"
                menu.respond(200, json={"retcode": 0, "data": {"list": [{
                    "type": "WEB_GTOOL_PC", "navigators": [{
                        "is_online": True, "name": "4.8前瞻",
                        "online_ts": int(now.timestamp()), "offline_ts": int(END.timestamp()),
                        "web_path": live.WEB.format(act_id=key) + "&game_biz=hkrpg",
                    }],
                }]}})
                if state == "retired":
                    index.respond(200, json={"retcode": -500012})
                else:
                    index.respond(200, json={"retcode": 0, "data": {"game": "hkrpg", "live": {
                        "title": "星铁4.8前瞻", "start": "2026-12-11 19:30:00", "code_ver": "v48",
                    }}})
                    known = {"code": ASCII[0], "title": "星琼×100"}
                    revealed = [known] if state == "partial" else []
                    refresh.respond(200, json={"retcode": 0, "data": {"code_list": revealed}})
            now += timedelta(minutes=5)
            _, second = await run_adapter(HSRAdapter(client, None, now))
            updated = merge(original, {"hsr": second}, ManualOverride(), [HSRAdapter], now)
            rows = code_list(updated, now)
            if state in ("different", "offline"):
                assert "cn/星铁前瞻清单" in second.code_issues
                assert len(rows) == (3 if state == "offline" else 0)
                return
            assert index.call_count == march.call_count == copilot.call_count == 1
            if state != "partial":
                assert not rows
                return
            (item,) = rows
            assert (item.code, item.source_url, item.rewards) == (
                ASCII[0], live.WEB.format(act_id=key), "星琼×100",
            )
            assert item.first_seen_at == NOW and item.expire_at == END
            # The button can go away before the deadline. Preserve the official row.
            menu.respond(200, json=EMPTY)
            now += timedelta(minutes=5)
            _, third = await run_adapter(HSRAdapter(client, None, now))
            after = merge(updated, {"hsr": third}, ManualOverride(), [HSRAdapter], now)
            assert code_list(after, now) == [item]
