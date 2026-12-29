from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
import respx

from src.adapters import nikke, pgr
from src.briefing import code_page, expiring, lookup, today
from src.config import CN_TZ
from src.merger import ScrapeResult, merge, run_adapter
from src.models import EXPIRY_CONFLICT, ManualCode, ManualOverride, RadarData
from src.render_card import build_codes_card_html
from src.render_readme import render_dashboard
from src.scheduler import finish, plan
from src.service import SubscriptionStore, format_codes_message

NOW = datetime(2026, 12, 20, 12, tzinfo=CN_TZ)


def _cell(items):
    return {
        "type": "tableCell",
        "content": [
            {"type": "paragraph", "content": [{"type": "text", "text": value}]}
            for value in items.split("\n")
        ],
    }


def _guide(*rows):
    header = ("服务器", "CDK", "奖励内容", "发布时间")
    contents = [
        {"type": "tableRow", "content": [_cell(column) for column in row]}
        for row in (header, *rows)
    ]
    return {
        "id": "170958",
        "status": "published",
        "title": "CDKEY兑换码汇总",
        "contentJson": {"type": "doc", "content": [{"type": "table", "content": contents}]},
    }


def _page(cards="", *, updated="2026-12-19"):
    return (
        "<h2>Active NIKKE Codes</h2>"
        f'<p class="codes-edited">Updated <time dateTime="{updated}">19 Dec</time></p>'
        f'{cards}<tr data-archive-code="ARCHIVE123"></tr>'
    )


def _card(code, attrs="", text=""):
    return (
        f'<article class="code-card" data-state="active" data-code="{code}" {attrs}>'
        f'<p class="code-rewards"><span class="code-reward">Gems x10</span></p>{text}</article>'
    )


def test_gamekee_dated_rows_preserve_paragraphs_and_do_not_inherit_a_server_or_a_deadline():
    until = "到期时间：2026/12/31"
    article = _guide(
        ("国服", "\ufeff测试福利甲\n测试福利乙", "两条合计十抽", until),
        ("外服通用", "Summer2026", "Gems ×100", "到期时间：2026/12/20/22:59"),
        ("国际服", "EVENT2026", "Gift", "截止时间: 2026/12/20 14:30"),
        ("", "UNSCOPED", "", until),
        ("日服", "ONLYJAPAN", "", until),
        ("港澳台服", "TAIWAN123", "", until),
        ("国际服", "RELEASE1", "", "发布时间：2026/12/31"),
        ("国际服", "UNKNOWN1", "", "即将到期"),
        ("国际服", "LIMITED1", "一人一码", until),
        ("外服通用", "NONGLOBAL", "JP only", until),
        ("国际服", "PASTCDK1", "", "到期时间：2026/12/20/12:00"),
        ("国际服", "NOTREAL1", "", "到期时间：2026/02/30/15:00"),
        ("国际服", "国服限定码", "", until),
    )
    items, expired = nikke._guide_codes(article, NOW)
    assert expired == {("PASTCDK1", "global")}
    assert [(c.code, c.server) for c in items] == [
        ("测试福利甲", "cn"),
        ("测试福利乙", "cn"),
        ("SUMMER2026", "global"),
        ("EVENT2026", "global"),
    ]
    assert items[0].expire_at == NOW.replace(day=31, hour=0)
    assert "来源仅标日期" in items[0].tags
    assert not items[0].rewards and not items[1].rewards
    assert items[2].expire_at == NOW.replace(hour=22, minute=59)
    assert items[2].rewards == "Gems ×100" and items[2].source_url == nikke.GAMEKEE_POST_WEB


@pytest.mark.parametrize("change", [{"status": "draft"}, {"id": "1234"}, {"title": "其它表格"}])
def test_gamekee_rejects_wrong_or_unpublished_guides(change):
    article = _guide(("国服", "测试福利", "", "到期时间：2026/12/31"))
    with pytest.raises(ValueError):
        nikke._guide_codes(article | change, NOW)


async def test_guide_fallback_respects_gamekee_benefit_expiry_and_waf():
    article = _guide(
        ("国服", "福利甲乙", "", "到期时间：2026/12/31"),
        ("国际服", "OLDGLOBAL", "", "到期时间：2026/12/31"),
    )
    prior = {
        "config": {
            "benefits": [
                {"code": "OLDGLOBAL", "serverName": "国际服", "expiresAt": "2026-12-10T00:00:00Z"}
            ]
        }
    }
    with respx.mock() as mock:
        mock.get(nikke.GAMEKEE_URL).mock(
            side_effect=[
                httpx.Response(200, json=prior),
                httpx.Response(200, json={}),
                httpx.Response(403),
            ]
        )
        guide = mock.get(nikke.GAMEKEE_POST).respond(200, json=article)
        mock.route().respond(403)
        async with httpx.AsyncClient() as client:
            inst = nikke.NikkeAdapter(client, None, NOW)
            assert [c.code for c in await inst.fetch_codes()] == ["福利甲乙"]
            assert ("OLDGLOBAL", "global") in inst.expired_code_keys
            assert not inst.get_succeeded_authoritative_code_scopes()
            separate = nikke.NikkeAdapter(client, None, NOW)
            assert {c.code for c in await separate.fetch_codes()} == {"福利甲乙", "OLDGLOBAL"}
            assert "cn+global/GameKee" in separate.source_issues
            with pytest.raises(RuntimeError):
                await nikke.NikkeAdapter(client, None, NOW).fetch_codes()
            assert guide.call_count == 2


async def test_nikke_reissue_needs_a_new_dated_source_and_expiry_is_per_server():
    article = _guide(
        ("国服", "ARCHIVE123", "", "到期时间：2026/12/15"),
        ("国际服", "RETURNED1", "", "到期时间：2026/12/18"),
        ("国际服", "EXPIRED1", "", "到期时间：2026/12/18"),
        ("国际服", "MISSING1", "", "到期时间：2026/12/31"),
    )
    benefits = [
        {"serverName": server, "code": code, "expiresAt": "2026-12-23T16:00:00Z"}
        for server, code in [("国际服", "ARCHIVE123"), ("国服", "CNGIFT01")]
    ]
    with respx.mock() as mock:
        mock.get(nikke.GAMEKEE_URL).respond(200, json={"config": {"benefits": benefits}})
        mock.get(nikke.GAMEKEE_POST).respond(200, json=article)
        mock.get(nikke.NIKKE_PRYDWEN).respond(
            200,
            text=_page(
                _card("RETURNED1", 'data-expires-at="2026-12-25T16:00:00Z"') + _card("EXPIRED1")
            ),
        )
        mock.route().respond(403)
        async with httpx.AsyncClient() as client:
            instance = nikke.NikkeAdapter(client, None, NOW)
            codes = await instance.fetch_codes()
            assert {(c.server, c.code) for c in codes} == {
                ("cn", "CNGIFT01"),
                ("global", "ARCHIVE123"),
                ("global", "RETURNED1"),
                ("global", "MISSING1"),
            }
            assert instance.expired_code_keys == {("ARCHIVE123", "cn"), ("EXPIRED1", "global")}


async def _dual_listing(
    gamekee, prydwen, *, code="TIMEDGIFT", benefit_day="", card_day="", metadata_end="",
):
    benefits = [
        {"serverName": "国际服", "code": code, "expiresAt": gamekee, "date": benefit_day},
        {"serverName": "国服", "code": code, "expiresAt": "2026-12-31T16:00:00Z"},
    ]
    with respx.mock() as mock:
        if gamekee:
            mock.get(nikke.GAMEKEE_URL).respond(json={"config": {"benefits": benefits}})
        if prydwen:
            card = _card(code, f'data-expires-at="{prydwen}"')
            if card_day:
                meta = (
                    f'"code":"{code}","addedAt":"{card_day}",'
                    f'"validUntil":"{metadata_end or prydwen}",'
                    '"expiryTimezone":"Asia/Tokyo","isManuallyExpired":false,"isHidden":false'
                )
                card += "<script>" + meta.replace('"', r'\"') + "</script>"
            mock.get(nikke.NIKKE_PRYDWEN).respond(text=_page(card))
        mock.route().respond(403)
        async with httpx.AsyncClient() as client:
            adapter = nikke.NikkeAdapter(client, None, NOW)
            adapter.fetch_maintenance = AsyncMock(return_value=[])
            gid, result = await run_adapter(adapter)
    assert result.codes is not None
    return {gid: result}


def _merge_nikke(history, batch, *, now=NOW, manual=None):
    return merge(history, batch, manual or ManualOverride(), [nikke.NikkeAdapter], now)


@pytest.mark.parametrize("reverse", [False, True])
async def test_same_release_after_earliest_deadline_has_no_countdown_or_alert(tmp_path, reverse):
    early, late = "2026-12-19T15:59:00Z", "2026-12-20T15:59:00Z"
    active_only = await _dual_listing(late, None) if reverse else await _dual_listing(None, late)
    dated = _merge_nikke(None, active_only)
    batch = await _dual_listing(
        late if reverse else early, early if reverse else late,
        benefit_day="2026-12-19", card_day="2026-12-19",
    )
    assert ("TIMEDGIFT", "global") in batch["nikke"].hold_undated_keys
    earlier = dated.model_copy(deep=True)
    prior = next(c for c in earlier.games["nikke"].codes if c.server == "global")
    prior.expire_at = NOW - timedelta(minutes=5)
    prior.first_seen_at = NOW - timedelta(hours=1)
    for history in (None, dated, earlier):
        held = _merge_nikke(history, batch)
        row = next(c for c in held.games["nikke"].codes if c.server == "global")
        assert row.status == "expired" and row.expire_at is None
        assert EXPIRY_CONFLICT in row.tags and "来源冲突暂缓" in row.tags
        assert not expiring(held, NOW, 1)
        assert _merge_nikke(held, {}, now=NOW + timedelta(minutes=2)) == held
        assert _merge_nikke(held, batch, now=NOW + timedelta(minutes=2)) == held
        partial = _merge_nikke(held, active_only, now=NOW + timedelta(minutes=2))
        assert not expiring(partial, NOW, 1)
        saved = next(c for c in partial.games["nikke"].codes if c.server == "global")
        assert saved.status == "expired" and saved.expire_at is None
        assert "截止时间待核实" in lookup(partial, saved.code, NOW)
        confirmed = _merge_nikke(held, await _dual_listing(late, late))
        assert len(expiring(confirmed, NOW, 1)) == 1
    store = SubscriptionStore(tmp_path)
    store.subscribe_targets("user", {"nikke": ["global"]})
    store.configure("user", "临期 1天", NOW)
    assert not plan(store, dated, NOW)
    assert not plan(store, held, NOW + timedelta(minutes=1))


@pytest.mark.parametrize("benefit_day,card_day,metadata_end", [
    ("2026-12-19", "2026-12-20", ""),
    ("2026-12-19", "2026-12-19", "2026-12-31T15:59:00Z"),
    ("2026-12-19", "", ""),
    ("2026-12-00", "2026-12-00", ""),
])
async def test_old_issue_without_matching_card_evidence_does_not_block_new_deadline(
    benefit_day, card_day, metadata_end,
):
    batch = await _dual_listing(
        "2026-12-19T15:59:00Z", "2026-12-20T15:59:00Z",
        benefit_day=benefit_day, card_day=card_day, metadata_end=metadata_end,
    )
    data = _merge_nikke(None, batch)
    (row,) = expiring(data, NOW, 1)
    assert row.server == "global" and row.expire_at == NOW.replace(hour=23, minute=59)
    assert EXPIRY_CONFLICT not in row.tags


@pytest.mark.parametrize("later", ["2026-12-20T16:59:00Z", "2027-01-20T14:59:00Z"])
async def test_different_live_deadlines_do_not_create_expiry_alerts(tmp_path, later):
    batch = await _dual_listing("2026-12-20T15:59:00Z", later)
    data = _merge_nikke(None, batch)
    rows = {c.server: c for c in data.games["nikke"].codes}
    assert rows["cn"].expire_at == datetime(2027, 1, 1, tzinfo=CN_TZ)
    row = rows["global"]
    assert row.expire_at is None and row.status == "active" and EXPIRY_CONFLICT in row.tags
    assert row.source_url == nikke.NIKKE_PRYDWEN and row.rewards
    assert "global/期限待核实" in batch["nikke"].code_issues
    assert "截止时间待核实" in lookup(data, row.code, NOW)
    assert "来源期限不一致" in code_page(data, [row], "未领")[0]
    assert "来源期限不一致" in today(data, NOW, "全部游戏").text(NOW)
    assert not expiring(data, NOW, 1)
    assert "| 来源不一致 |" in render_dashboard(data)
    for output in (
        render_dashboard(data), format_codes_message(data, "nikke", server="global"),
        build_codes_card_html(radar_data=data, server="global", now=NOW),
    ):
        assert EXPIRY_CONFLICT in output and "12-20 23:59" not in output
    reread = RadarData.model_validate_json(data.model_dump_json())
    assert _merge_nikke(reread, {}, now=NOW + timedelta(minutes=5)) == data
    store = SubscriptionStore(tmp_path)
    store.subscribe_targets("user", {"nikke": ["global"]})
    store.configure("user", "临期 1天", NOW)
    assert not plan(store, data, NOW)
    assert not plan(store, data, NOW + timedelta(minutes=1))


async def test_deadline_dispute_survives_partial_checks_until_agreement_or_manual_source():
    early = "2026-12-20T15:59:00Z"
    late = "2027-01-20T14:59:00Z"
    original = _merge_nikke(None, await _dual_listing(early, None))
    batch = await _dual_listing(early, late)
    disputed = _merge_nikke(original, batch)
    assert _merge_nikke(disputed, batch) == disputed
    notes = ManualOverride(codes=[ManualCode(
        game_id="nikke", code="TIMEDGIFT", server="global", tags=["限额"], only_if_present=True,
    )])
    annotated = _merge_nikke(disputed, {}, manual=notes)
    global_code = next(c for c in annotated.games["nikke"].codes if c.server == "global")
    assert EXPIRY_CONFLICT in global_code.tags and "限额" in global_code.tags
    for partial in (await _dual_listing(early, None), await _dual_listing(None, late)):
        pending = _merge_nikke(disputed, partial)
        row = next(c for c in pending.games["nikke"].codes if c.server == "global")
        assert row.expire_at is None and EXPIRY_CONFLICT in row.tags
    same_time = await _dual_listing(early, "2026-12-21T00:59:00+09:00")
    manual = ManualOverride(codes=[ManualCode(
        game_id="nikke", code="TIMEDGIFT", server="global", expire_at=early,
        source_url="https://example.invalid/announcement", source_title="官方确认",
    )])
    for corrected in (
        _merge_nikke(disputed, same_time),
        _merge_nikke(disputed, batch, manual=manual),
    ):
        confirmed, = expiring(corrected, NOW, 1)
        assert confirmed.expire_at == NOW.replace(hour=23, minute=59)
        assert EXPIRY_CONFLICT not in confirmed.tags
        assert not expiring(corrected, confirmed.expire_at, 1)


async def test_conflict_cancels_a_pending_reminder_but_does_not_repeat_a_new_code(tmp_path):
    early = "2026-12-20T15:59:00Z"
    first = _merge_nikke(None, await _dual_listing(early, None))
    store = SubscriptionStore(tmp_path)
    store.subscribe_targets("user", {"nikke": ["global"]})
    store.configure("user", "临期 1天", NOW)
    assert not plan(store, first, NOW)
    job, = plan(store, first, NOW + timedelta(minutes=1))
    assert job.topic == "expiry"
    finish(store, job, NOW + timedelta(minutes=1), refused=True)
    assert store.delivery["user"].pending
    newer = _merge_nikke(first, await _dual_listing(early, "2027-01-20T14:59:00Z"))
    restarted = SubscriptionStore(tmp_path)
    assert not plan(restarted, newer, NOW + timedelta(minutes=2))
    assert not SubscriptionStore(tmp_path).delivery["user"].pending


@pytest.mark.parametrize("minutes", [-1, 60])
async def test_contradictory_community_dates_cannot_revive_explicitly_expired_history(minutes):
    early = "2026-12-20T15:59:00Z"
    history = _merge_nikke(None, await _dual_listing(early, None))
    previous = next(c for c in history.games["nikke"].codes if c.server == "global")
    previous.expire_at = NOW + timedelta(minutes=minutes)
    previous.status = "expired"
    result = _merge_nikke(history, await _dual_listing(early, "2027-01-20T14:59:00Z"))
    row = next(c for c in result.games["nikke"].codes if c.server == "global")
    assert row.status == "expired" and row.expire_at == previous.expire_at
    assert not expiring(result, NOW, 1)


async def test_old_archive_and_new_disagreement_cannot_resurrect_a_previous_issue():
    batch = await _dual_listing("2026-12-20T15:59:00Z", "2027-01-20T14:59:00Z")
    history = _merge_nikke(None, batch)
    old = await _dual_listing("2026-12-01T15:59:00Z", "2027-01-20T14:59:00Z")
    held = _merge_nikke(history, old)
    row = next(c for c in held.games["nikke"].codes if c.server == "global")
    assert row.status == "expired" and "来源冲突暂缓" in row.tags
    assert _merge_nikke(held, {}) == held


async def test_partial_recovery_cannot_reverse_an_unresolved_expiry_withdrawal():
    early = "2026-12-20T15:59:00Z"
    late = "2027-01-20T14:59:00Z"
    active = await _dual_listing(early, late)
    history = _merge_nikke(None, active)
    old = await _dual_listing("2026-12-01T15:59:00Z", late)
    held = _merge_nikke(history, old)
    for batch in (await _dual_listing(None, late), await _dual_listing(early, None), {}):
        held = _merge_nikke(RadarData.model_validate_json(held.model_dump_json()), batch)
        row = next(c for c in held.games["nikke"].codes if c.server == "global")
        assert row.status == "expired" and "来源冲突暂缓" in row.tags
        assert row.expire_at is None and EXPIRY_CONFLICT in row.tags
        assert not expiring(held, NOW, 1)
    # Both sources list it again. They agree on availability, not yet the deadline.
    visible = _merge_nikke(held, active)
    row = next(c for c in visible.games["nikke"].codes if c.server == "global")
    assert row.status == "active" and row.expire_at is None and EXPIRY_CONFLICT in row.tags
    manual = ManualOverride(codes=[ManualCode(
        game_id="nikke", server="global", code=row.code, expire_at=early,
        source_title="官方确认", source_url="https://example.invalid/announcement",
    )])
    for confirmed in (
        _merge_nikke(held, await _dual_listing(early, early)),
        _merge_nikke(held, {}, manual=manual),
    ):
        restored, = expiring(confirmed, NOW, 1)
        assert restored.code == row.code and EXPIRY_CONFLICT not in restored.tags
        assert _merge_nikke(confirmed, {}) == confirmed


async def test_disagreement_also_withdraws_a_different_community_lists_countdown():
    early = "2026-12-20T15:59:00Z"
    previous = _merge_nikke(None, await _dual_listing(None, early))
    original, = expiring(previous, NOW, 1)
    original.source_url = nikke.NIKKE_GG_CODES_URL
    disputed = _merge_nikke(previous, await _dual_listing(early, "2027-01-20T14:59:00Z"))
    assert not expiring(disputed, NOW, 1)
    row = next(c for c in disputed.games["nikke"].codes if c.server == "global")
    assert row.expire_at is None and EXPIRY_CONFLICT in row.tags
    assert row.first_seen_at == original.first_seen_at


async def test_nikke_prydwen_scopes_require_current_explicit_global_list():
    cards = (
        _card("ACTIVE123")
        + _card("ONLYJAPAN", 'data-region="jp"')
        + _card("ONLYTAIWAN", text="Taiwan only")
        + _card("EXPIRED123", 'data-expires-at="2026-12-20T04:00:00Z"')
        + _card("SINGLE123", text="Single-use code")
    )
    with respx.mock() as mock:
        mock.get(nikke.NIKKE_PRYDWEN).mock(
            side_effect=[
                httpx.Response(200, text=p)
                for p in (
                    _page(cards),
                    _page(_card("OTHERCODE"), updated="2026-08-11"),
                    _page(),
                    _page("No active codes are listed."),
                )
            ]
        )
        mock.route().respond(403)
        async with httpx.AsyncClient() as client:
            inst = nikke.NikkeAdapter(client, None, NOW)
            (item,) = await inst.fetch_codes()
            assert (
                item.code == "ACTIVE123" and item.server == "global" and item.rewards == "Gems x10"
            )
            assert inst.get_succeeded_authoritative_code_scopes() == {
                (nikke.NIKKE_PRYDWEN, "global")
            }
            assert inst.expired_code_keys == {("EXPIRED123", "global"), ("ARCHIVE123", "global")}
            for _ in range(2):
                with pytest.raises(RuntimeError):
                    await inst.fetch_codes()
                assert not inst.get_succeeded_authoritative_code_scopes()
            assert await inst.fetch_codes() == []
            assert inst.get_succeeded_authoritative_code_scopes() == {
                (nikke.NIKKE_PRYDWEN, "global")
            }


def _pgr_payload(*, post=None, row=None):
    item = {
        "game": "pgr",
        "code": "GLOBALGIFT",
        "reports": 0,
        "status": "active",
        "sources": ["x-codes"],
        "firstSeenAt": "2026-12-19T11:10:00Z",
        "expiresAt": "2026-12-20T14:59:00Z",
        "rewards": "Black Card ×100",
    }
    message = {
        "game": "pgr",
        "id": "123",
        "url": "https://x.com/PGR_GLOBAL/status/123",
        "publishedAt": "2026-12-19T11:00:00Z",
        "title": "Gift Code: GLOBALGIFT",
    }
    return {
        "generatedAt": NOW.isoformat(),
        "games": {"pgr": {"codes": [item | (row or {})], "x": [message | (post or {})]}},
    }


def test_gachafeed_pgr_dated_repost_only_matches_exact_global_account_and_label():
    (code,) = pgr._verified_global_codes(_pgr_payload(), NOW)
    assert code.server == "global" and code.code == "GLOBALGIFT"
    assert code.source_url == "https://x.com/PGR_GLOBAL/status/123"
    assert code.expire_at == NOW.replace(hour=22, minute=59)
    data = merge(None, {"pgr": ScrapeResult(codes=[code])}, ManualOverride(), [pgr.PGRAdapter], NOW)
    assert data.games["pgr"].codes[0].status == "active"
    expired = merge(data, {}, ManualOverride(), [pgr.PGRAdapter], code.expire_at)
    assert expired.games["pgr"].codes[0].status == "expired"
    wrong_region = _pgr_payload(post={"url": "https://x.com/punigray_staff/status/123"})
    with pytest.raises(ValueError):
        pgr._verified_global_codes(wrong_region, NOW)
    with pytest.raises(ValueError):
        pgr._verified_global_codes(_pgr_payload(), NOW + timedelta(days=2))


@pytest.mark.parametrize(
    ("post", "row"),
    [
        ({"title": "A new version is live!"}, {}),
        ({"title": "Gift Code: GLOBALGIFT JP only"}, {}),
        ({"title": "Referral code: GLOBALGIFT"}, {}),
        ({"title": "Gift code: GLOBALGIFTEXTRA"}, {}),
        ({"title": "Gift code: GLOBALGIFT expired"}, {}),
        ({"title": "Gift code: GLOBALGIFT is no longer valid."}, {}),
        ({"title": "Gift code: GLOBALGIFT (jp)"}, {}),
        ({"title": "Gift code: GLOBALGIFT, one per account"}, {}),
        ({"title": "Gift code: GLOBALGIFT. Valid until Dec 20, 2026 13:00 (UTC)"}, {}),
        ({}, {"sources": ["manual"]}),
        ({}, {"reports": 1}),
        ({}, {"status": "expired"}),
        ({}, {"expiresAt": None}),
        ({}, {"expiresAt": "2026-12-31"}),
        ({}, {"expiresAt": "2026-12-20T04:00:00Z"}),
        ({}, {"code": "GlobalGift"}),
    ],
)
def test_gachafeed_skips_unconfirmed_or_unsafe_rows(post, row):
    assert pgr._verified_global_codes(_pgr_payload(post=post, row=row), NOW) == []


async def test_gachafeed_is_a_supplement_not_a_retirement_list():
    with respx.mock() as mock:
        feed = mock.get(pgr.PGR_GACHAFEED).mock(
            side_effect=[
                httpx.Response(200, json=_pgr_payload()),
                httpx.Response(200, json={"games": {}}),
            ]
        )
        mock.route().respond(403)
        async with httpx.AsyncClient() as client:
            instance = pgr.PGRAdapter(client, None, NOW)
            (code,) = await instance.fetch_codes()
            assert (code.server, code.code) == ("global", "GLOBALGIFT")
            assert not instance.get_succeeded_authoritative_code_scopes()
            assert "global/GachaFeed" not in instance.source_issues
            with pytest.raises(RuntimeError):
                await instance.fetch_codes()
            assert "global/GachaFeed" in instance.source_issues
            assert not instance.get_succeeded_authoritative_code_scopes()
            assert feed.call_count == 2


@pytest.mark.parametrize("archive", ["key", "row", "other_server", "none"])
def test_date_correction_cannot_undo_current_archive(tmp_path, archive):
    from src.models import RedeemCode

    code = "TESTCORRECTION"
    key = (code, "global")
    row = RedeemCode(
        game_id="nikke", server="global", code=code, tags=[EXPIRY_CONFLICT],
        first_seen_at=NOW, updated_at=NOW,
    )
    held = ScrapeResult(codes=[row], hold_undated_keys=frozenset({key}))
    history = _merge_nikke(None, {"nikke": held})
    assert "来源冲突暂缓" in history.games["nikke"].codes[0].tags
    store = SubscriptionStore(tmp_path)
    store.subscribe_targets("group", {"nikke": ["global"]})
    assert not plan(store, history, NOW)

    deadline = NOW + timedelta(days=1)
    rules = ManualOverride(codes=[ManualCode(
        game_id="nikke", server="global", code=code, only_if_present=True,
        source_url="https://example.org/notice", expire_at=deadline,
    )])
    evidence = ScrapeResult(codes=[])
    if archive == "row":
        evidence.codes = [row.model_copy(update={"status": "expired", "tags": []})]
    elif archive != "none":
        evidence.expired_code_keys = frozenset({key if archive == "key" else (code, "cn")})
    batch = {"nikke": evidence}
    now = NOW + timedelta(minutes=1)
    corrected = _merge_nikke(history, batch, now=now, manual=rules)
    (result,) = corrected.games["nikke"].codes
    active = archive in {"other_server", "none"}
    assert result.expire_at == deadline and EXPIRY_CONFLICT not in result.tags
    assert result.status == ("active" if active else "expired")
    assert bool(expiring(corrected, now, 1)) == active
    assert bool(plan(store, corrected, now)) == active
    for replay in ({}, batch):
        saved = RadarData.model_validate_json(corrected.model_dump_json())
        later = now + timedelta(minutes=5)
        again = _merge_nikke(saved, replay, now=later, manual=rules)
        assert again == corrected
        assert not plan(SubscriptionStore(tmp_path), again, later)


@pytest.mark.parametrize("late", [
    "2026-12-20T14:59:00Z", "2026-12-20T15:59:00Z", "2026-12-20T16:59:00Z",
])
async def test_same_dated_card_cannot_revive_an_archived_correction_after_reload(tmp_path, late):
    early = "2026-12-19T15:59:00Z"
    day = "2026-12-19"
    held = _merge_nikke(None, await _dual_listing(
        early, late, benefit_day=day, card_day=day,
    ))
    prior = next(c for c in held.games["nikke"].codes if c.server == "global")
    assert "来源冲突暂缓" in prior.tags
    store = SubscriptionStore(tmp_path, clock=lambda: NOW)
    store.subscribe_targets("room", {"nikke": ["global"]})
    assert not plan(store, held, NOW)

    rule = ManualCode(
        game_id="nikke", server="global", code=prior.code, only_if_present=True,
        source_url="https://example.org/notice", expire_at="2026-12-20T15:59:00Z",
    )
    manual = ManualOverride(codes=[rule])
    archived = _merge_nikke(
        held, await _dual_listing(early, None, benefit_day=day), manual=manual,
    )
    current = next(c for c in archived.games["nikke"].codes if c.server == "global")
    assert current.status == "expired" and current.expire_at == rule.expire_at
    assert not plan(store, archived, NOW)

    # The other publisher is unavailable. This is the same Prydwen card as
    # before the correction, including its original publication day and end.
    stale = await _dual_listing(None, late, card_day=day)
    now = NOW + timedelta(minutes=1)
    for _ in range(2):
        saved = RadarData.model_validate_json(archived.model_dump_json())
        replayed = _merge_nikke(saved, stale, manual=manual, now=now)
        assert replayed == archived
        assert not plan(SubscriptionStore(tmp_path), replayed, now)
        now += timedelta(minutes=1)

    # Two independent publishers can confirm availability. A different
    # dated issue also remains eligible once that old correction is absent.
    confirmed = _merge_nikke(archived, await _dual_listing(late, late), manual=manual, now=now)
    assert next(
        c for c in confirmed.games["nikke"].codes if c.server == "global"
    ).expire_at == rule.expire_at
    other = _merge_nikke(archived, await _dual_listing(None, "2026-12-21T15:59:00Z"), now=now)
    for data in (confirmed, other):
        rows = {c.server: c for c in data.games["nikke"].codes if c.code == prior.code}
        assert rows["global"].status == "active" and rows["global"].expire_at > now
        assert rows["cn"].status == "active"


def test_new_year_deadlines_only_repair_listed_global_issues(tmp_path):
    from src.models import GameData, RedeemCode
    from src.service import RadarService

    now = datetime(2026, 12, 28, 12, tzinfo=CN_TZ)
    deadline = datetime(2027, 1, 27, 22, 59, tzinfo=CN_TZ)
    expected = {f"{name}2027GIFT" for name in ("DOROTHY", "EDEN", "GODDESS", "MATIS", "COUNTERS")}
    rows = [
        RedeemCode(
            game_id="nikke", server="global", code=code, first_seen_at=now - timedelta(days=1),
            updated_at=now, expire_at=deadline + timedelta(hours=1),
        )
        for code in sorted(expected)
    ]
    cn = rows[0].model_copy(update={"server": "cn"})
    raw = RadarData(generated_at=now, games={"nikke": GameData(name="妮姬", codes=[*rows, cn])})
    svc = RadarService(tmp_path)

    def read(data, at=now):
        return _merge_nikke(data, {}, manual=svc._load_manual_safe(data, now=at), now=at)

    store = SubscriptionStore(tmp_path)
    store.subscribe_targets("user", {"nikke": ["global"]})
    assert not plan(store, raw, now)
    corrected = read(raw)
    for row in corrected.games["nikke"].codes:
        if row.server == "global":
            assert row.expire_at == deadline and row.first_seen_at == rows[0].first_seen_at
            assert row.source_url == "https://game.naver.com/lounge/nikke/board/detail/8632673"
        else:
            assert row == cn
    assert read(corrected, now + timedelta(minutes=5)) == corrected
    assert not plan(SubscriptionStore(tmp_path), corrected, now + timedelta(minutes=5))
    assert {c.code for c in expiring(corrected, deadline - timedelta(seconds=1), 1)} == expected
    assert all(c.status == "expired" for c in read(corrected, deadline).games["nikke"].codes
               if c.server == "global")

    disputed = rows[0].model_copy(update={
        "status": "expired", "expire_at": None, "tags": [EXPIRY_CONFLICT, "来源冲突暂缓"],
    })
    raw.games["nikke"].codes = [disputed]
    restored, = read(raw).games["nikke"].codes
    assert restored.status == "active" and not restored.tags and restored.expire_at == deadline
    assert not plan(SubscriptionStore(tmp_path), read(raw), now + timedelta(minutes=6))
    fresh = SubscriptionStore(tmp_path / "first")
    fresh.subscribe_targets("another", {"nikke": ["global"]})
    assert not plan(fresh, raw, now)
    new_job, = plan(fresh, read(raw), now + timedelta(minutes=1))
    assert len(new_job.keys) == 1 and disputed.code in new_job.keys[0]
    assert not plan(fresh, read(raw), now + timedelta(minutes=2))
    for changes in (
        {"tags": ["已归档"]}, {"tags": [*disputed.tags, "往期"]},
        {"expire_at": now - timedelta(minutes=1)},
    ):
        raw.games["nikke"].codes = [disputed.model_copy(update=changes)]
        assert read(raw).games["nikke"].codes[0].status == "expired"
    raw.games["nikke"].codes.clear()
    assert not read(raw).games["nikke"].codes
    empty = _merge_nikke(None, {}, now=now, manual=svc._load_manual_safe(now=now))
    assert expected.isdisjoint(c.code for c in empty.games["nikke"].codes)

    raw.games["nikke"].codes = rows
    svc._use_shipped_rules = False
    assert read(raw).games["nikke"].codes[0].expire_at == deadline + timedelta(hours=1)


async def test_dispute_diagnostics_follow_corrections_without_hiding_other_errors():
    batch = await _dual_listing("2026-12-20T15:59:00Z", "2027-01-20T14:59:00Z")
    result = batch["nikke"]
    result.code_issues = ("global/期限待核实", "cn/Test")
    game = _merge_nikke(None, batch).games["nikke"]
    assert result.code_diagnostics(game) == result.code_issues
    manual = ManualOverride(codes=[ManualCode(
        game_id="nikke", code="TIMEDGIFT", server="global", expire_at="2026-12-20T15:59:00Z",
        source_url="https://example.org/notice", only_if_present=True,
    )])
    fixed = _merge_nikke(None, batch, manual=manual).games["nikke"]
    assert result.code_diagnostics(fixed) == ("global/来源期限不一已校正", "cn/Test")
    assert result.code_issues == ("global/期限待核实", "cn/Test")
