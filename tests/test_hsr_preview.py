"""A same-cutoff pair may fill a missing Star Rail preview, never confirm a full inventory."""

import json
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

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


def _lists(tokens, cutoff=END):
    stamp = cutoff.isoformat()
    march = [
        {"server": "cn", "code": code.lower(), "expires_at": stamp} for code in tokens
    ] + [
        {"server": "cn", "code": "LONGTERM", "expires_at": "2099-12-31T23:59:59+08:00"},
        {"server": "global", "code": "OVERSEAS1001", "expires_at": STAMP},
    ]
    copilot = {"codes": {
        "CN": {code: {"expires_at": stamp} for code in reversed(tokens)},
        "OVERSEA": {"OVERSEAS1001": {"expires_at": STAMP}},
    }}
    return march, copilot


def _publisher(router, cutoff=END):
    path = Path(__file__).parent / "fixtures/hoyo_cn_program.json"
    sample = json.loads(path.read_text(encoding="utf-8"))
    recap = sample["hsr"]
    recap["post"].update(
        subject="4.8版本「示例」前瞻特别节目回顾长图",
        structured_content=json.dumps([{
            "insert": f"兑换码将于{cutoff:%Y年%m月%d日 %H:%M:%S}失效。",
        }]),
    )
    router.get(live.SEARCH, params={"keyword": "版本前瞻节目速览"}).respond(
        200, json={"retcode": 0, "data": {"posts": [recap]}},
    )


def _routes(router, tokens):
    for url in (CMS, hoyo.MIYOUSHE_USER_POST_URL, hoyo.MIYOUSHE_NEWS_URL, hoyo.HOYOLAB_NEWS_URL):
        router.get(url).respond(200, json=EMPTY)
    _publisher(router)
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
    model = AsyncMock()
    model.parse.return_value = None
    with respx.mock(assert_all_called=False) as router:
        menu, march, copilot = _routes(router, tokens)
        router.route().respond(403)
        async with httpx.AsyncClient() as client:
            _, result = await run_adapter(HSRAdapter(client, model, NOW))
    model.parse.assert_not_awaited()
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


async def _snapshot(client, at=NOW):
    gid, result = await run_adapter(HSRAdapter(client, None, at))
    data = merge(None, {gid: result}, ManualOverride(), [HSRAdapter], at)
    return RadarData.model_validate_json(data.model_dump_json())


@pytest.mark.parametrize("cached", ["cold", "pair", "gachage"])
async def test_correction_wins_over_old_gachage_slot_and_is_stable(cached, tmp_path):
    new = (ASCII[0], "SAMPLEHSR222", ASCII[2])
    path = Path(__file__).parent / "fixtures/gachage_regions.html"
    page = path.read_text(encoding="utf-8").replace("2026-12-19", "2026-12-10")
    page = page.replace("CNUNTIL", ASCII[1]).replace("2026-12-20T05:00:00Z", STAMP)
    page = page.replace("星琼×50", "星琼×100")
    controls = [
        (ASCII[0], "星琼×100", STAMP),
        ("OTHERHSR1001", "星琼×1000", STAMP),
        ("OTHERHSR1002", "信用点×100", STAMP),
        ("OTHERHSR1003", "星琼×100", (END - timedelta(seconds=1)).isoformat()),
    ]
    extra = "".join(
        f'<div class="card code-row" data-code-row="{name}" data-expires="{cutoff}">'
        f'<div class="rewards">{reward}</div></div>' for name, reward, cutoff in controls
    )
    page = page.replace("</section>", extra + "</section>", 1)
    with respx.mock(assert_all_called=False) as router:
        _, march, copilot = _routes(router, ASCII)
        gacha = router.get(HSRAdapter.cn_codes_url).respond(403)
        router.route().respond(403)
        async with httpx.AsyncClient() as client:
            if cached == "gachage":
                march.respond(503)
                gacha.respond(200, text=page)
            old = None if cached == "cold" else await _snapshot(client)
            if old:
                assert ASCII[1] in {c.code for c in code_list(old, NOW)}
            first, second = _lists(new)
            march.respond(200, json=first)
            copilot.respond(200, json=second)
            gacha.respond(200, text=page)
            now = NOW + timedelta(minutes=1)
            gid, result = await run_adapter(HSRAdapter(client, None, now))
            march.respond(503)
            _, outage = await run_adapter(HSRAdapter(client, None, now))
            # An old, removed slot changing its date is not a conflict with the new three.
            march.respond(200, json=_lists([ASCII[1]], NOW)[0])
            _, stale = await run_adapter(HSRAdapter(client, None, now))

    expected = {*new, "CN2026", *(k for k, _, _ in controls)}
    assert (ASCII[1], "cn", HSRAdapter.cn_codes_url) in result.listed_codes
    current = merge(old, {gid: result}, ManualOverride(), [HSRAdapter], now)
    assert {row.code for row in code_list(current, now)} == expected
    assert merge(current, {gid: result}, ManualOverride(), [HSRAdapter], now) == current
    store = SubscriptionStore(tmp_path, clock=lambda: now)
    store.subscribe_targets("room", {"hsr": ["cn"]})
    store.compute_push_notifications(old or RadarData(generated_at=NOW, games={}))
    sent = store.compute_push_notifications(current)["room"]
    assert new[1] in sent and ASCII[1] not in sent
    assert not store.compute_push_notifications(current)
    for response in (outage, stale):
        current = RadarData.model_validate_json(current.model_dump_json())
        updated = merge(current, {gid: response}, ManualOverride(), [HSRAdapter], now)
        assert {c.code for c in code_list(updated, now)} == expected
        assert not store.compute_push_notifications(updated)
        assert merge(updated, {gid: response}, ManualOverride(), [HSRAdapter], now) == updated
        current = updated


@pytest.mark.parametrize("state", ["both", "offline", "at_cutoff", "after_cutoff"])
async def test_corrected_publisher_deadline_shortens_cached_preview(state):
    earlier = END - timedelta(days=1)
    now = NOW + timedelta(minutes=5)
    if state in {"at_cutoff", "after_cutoff"}:
        now = earlier + timedelta(seconds=int(state == "after_cutoff"))
    with respx.mock(assert_all_called=False) as router:
        _, march, copilot = _routes(router, ASCII)
        router.route().respond(403)
        async with httpx.AsyncClient() as client:
            old = await _snapshot(client)
            sample = old.games["hsr"].codes[0]
            old.games["hsr"].codes.extend([
                sample.model_copy(update={"server": "global"}),
                sample.model_copy(update={"code": "OTHERVERSION", "source_title": "星铁 4.7 前瞻"}),
            ])
            _publisher(router, earlier)
            first, second = _lists(ASCII, earlier)
            if state == "offline":
                march.respond(503)
            else:
                march.respond(200, json=first)
            copilot.respond(200, json=second)
            gid, result = await run_adapter(HSRAdapter(client, None, now))
    merged = merge(old, {gid: result}, ManualOverride(), [HSRAdapter], now)
    batch = [c for c in merged.games[gid].codes if c.server == "cn" and c.code in ASCII]
    assert len(batch) == 3
    assert all(c.first_seen_at == NOW and c.expire_at == earlier for c in batch)
    assert all(c.expire_at == END for c in merged.games[gid].codes if c not in batch)
    assert merge(merged, {gid: result}, ManualOverride(), [HSRAdapter], now) == merged
    for snapshot in (merged, filter_legacy_compatible_data(merged)):
        for offset in ((-1, 0, 1) if now < earlier else (1,)):
            at = earlier + timedelta(seconds=offset)
            reread = RadarData.model_validate_json(snapshot.model_dump_json())
            data = merge(reread, {}, ManualOverride(), [HSRAdapter], at)
            current = {c.code for c in code_list(data, at) if c.server == "cn"}
            assert current & set(ASCII) == (set(ASCII) if offset < 0 else set())


@pytest.mark.parametrize("source", [
    "march", "copilot", "unrelated", "empty", "offline", "publisher_only",
])
async def test_whole_batch_redated_by_one_feed_is_not_a_transport_failure(source, tmp_path):
    with respx.mock(assert_all_called=False) as router:
        _, march, copilot = _routes(router, ASCII)
        router.route().respond(403)
        async with httpx.AsyncClient() as client:
            old = await _snapshot(client)
            now = NOW + timedelta(minutes=1)
            first, second = _lists(ASCII, NOW)
            if source == "march":
                march.respond(200, json=first)
            elif source == "copilot":
                copilot.respond(200, json=second)
            elif source == "unrelated":
                march.respond(200, json=_lists(CHINESE, NOW)[0])
            elif source == "empty":
                march.respond(200, json=[])
            elif source == "publisher_only":
                _publisher(router, END - timedelta(days=1))
            else:
                march.respond(503)
            gid, result = await run_adapter(HSRAdapter(client, None, now))
            assert copilot.call_count == 1 + int(source == "copilot")
            cutoff = END - timedelta(days=1) if source == "publisher_only" else END
            first, second = _lists(ASCII, cutoff)
            march.respond(200, json=first)
            copilot.respond(200, json=second)
            _, restored = await run_adapter(HSRAdapter(client, None, now))
    merged = merge(old, {gid: result}, ManualOverride(), [HSRAdapter], now)
    expected = set() if source in {"march", "copilot", "publisher_only"} else set(ASCII)
    assert {c.code for c in code_list(merged, now)} == expected
    assert merge(merged, {gid: result}, ManualOverride(), [HSRAdapter], now) == merged
    store = SubscriptionStore(tmp_path, clock=lambda: now)
    store.subscribe_targets("room", {gid: ["cn"]})
    assert not store.compute_push_notifications(old)
    assert not store.compute_push_notifications(merged)
    reread = RadarData.model_validate_json(merged.model_dump_json())
    assert merge(reread, {}, ManualOverride(), [HSRAdapter], now) == merged
    again = merge(reread, {gid: restored}, ManualOverride(), [HSRAdapter], now)
    assert {c.code for c in code_list(again, now)} == set(ASCII)
    assert all(c.first_seen_at == NOW and c.expire_at == cutoff for c in again.games[gid].codes)
    assert not store.compute_push_notifications(again)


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
