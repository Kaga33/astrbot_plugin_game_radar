"""Regression cases for publication, local refresh and server-specific retirement."""

from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest
import respx

from src.adapters.nte import NTE_NTEBUILD_CODES_URL, NTE_PRYDWEN_CODES_URL, NTEAdapter
from src.code_ranking import is_valid_active_code
from src.config import CN_TZ
from src.merger import ScrapeResult, merge
from src.models import GameData, ManualCode, ManualOverride, RadarData, RedeemCode
from src.service import (
    DEFAULT_DATA_URL,
    DEFAULT_FALLBACK_DATA_URL,
    RadarService,
    derive_v2_data_url,
)

NOW = datetime(2026, 12, 20, 12, tzinfo=CN_TZ)
SOURCE = NTE_PRYDWEN_CODES_URL
SCOPES = frozenset({(SOURCE, "global")})


def _code(server="global", game="nte", code="AUDIT001", **kwargs):
    return RedeemCode(
        code=code,
        game_id=game,
        server=server,
        source_url=SOURCE,
        first_seen_at=NOW,
        updated_at=NOW,
        **kwargs,
    )


def _snapshot(*codes):
    games = {}
    for item in codes:
        games.setdefault(item.game_id, GameData(name=item.game_id)).codes.append(item)
    return RadarData(games=games, generated_at=NOW)


def _merge(hist, scrape=None, *, now=NOW, manual=None):
    return merge(
        hist, {"nte": scrape} if scrape else {}, manual or ManualOverride(), [NTEAdapter], now
    )


def _one(data):
    (only,) = data.games["nte"].codes
    return only


def test_listing_renewal_requires_a_new_scoped_success(monkeypatch):
    monkeypatch.setenv("CODE_TTL_DAYS", "14")
    source = ScrapeResult(codes=[_code()], authoritative_code_scopes=SCOPES)
    saved = _merge(None, source)
    assert _one(saved).first_seen_at == NOW
    later = NOW + timedelta(days=15)
    assert _merge(saved, source, now=NOW + timedelta(hours=1)) == saved
    assert _merge(saved, now=NOW + timedelta(hours=1)) == saved
    for failed in (
        None,
        ScrapeResult(),
        ScrapeResult(codes=[], authoritative_code_scopes=frozenset()),
        ScrapeResult(codes=[_code()], authoritative_code_scopes=frozenset({(SOURCE, "cn")})),
    ):
        assert _one(_merge(saved, failed, now=later)).status == "expired"

    renewed = _merge(saved, source, now=later)
    assert _one(renewed).status == "active"
    assert _one(renewed).first_seen_at == NOW
    assert _one(renewed).updated_at == later
    assert _merge(renewed, now=later + timedelta(minutes=20)) == renewed
    assert not _merge(renewed, now=later + timedelta(days=365)).games["nte"].codes
    remove = ScrapeResult(codes=[], authoritative_code_scopes=SCOPES)
    retired = _merge(renewed, remove, now=later)
    assert _one(retired).status == "expired"
    assert _merge(retired, now=later + timedelta(hours=1)) == retired


def test_manual_permanent_and_listed_code_does_not_trigger_a_commit_on_every_poll():
    manual = ManualOverride(
        codes=[
            ManualCode(
                game_id="nte",
                server="global",
                code="AUDIT001",
                status="active",
            )
        ]
    )
    source = ScrapeResult(codes=[_code()], authoritative_code_scopes=SCOPES)
    saved = _merge(None, source, manual=manual)
    assert _one(saved).tags == ["人工常驻"]
    # An independently deployed client need not ship the publisher's new rule.
    assert _merge(saved, now=NOW + timedelta(days=31)) == saved
    for partial in ({"zzz": ScrapeResult(codes=[])}, {"nte": ScrapeResult(maintenance=[])}):
        assert merge(
            saved, partial, ManualOverride(), [NTEAdapter], NOW + timedelta(days=31)
        ) == saved
    for minutes in (1, 20, 60 * 24 * 31):
        assert _merge(saved, source, now=NOW + timedelta(minutes=minutes), manual=manual) == saved


def test_withdrawn_code_with_future_deadline_stays_withdrawn():
    future = NOW + timedelta(days=7)
    fresh = _code(expire_at=future)
    manual = ManualOverride(
        codes=[
            ManualCode(
                game_id="nte",
                server="global",
                code=fresh.code,
                status="expired",
            )
        ]
    )
    published = _merge(_snapshot(fresh), manual=manual)
    assert _one(published).status == "expired"
    assert _one(_merge(published, now=NOW + timedelta(hours=4))).status == "expired"
    assert _one(_merge(None, ScrapeResult(codes=[_one(published)]))).status == "expired"
    assert _one(_merge(published, ScrapeResult(codes=[fresh]))).status == "active"


def test_annotation_neither_adds_a_missing_code_nor_prevents_retirement():
    manual = ManualOverride(
        codes=[
            ManualCode(
                game_id="nte",
                server="global",
                code="AUDIT001",
                only_if_present=True,
                channel="仅限 PC",
            )
        ]
    )
    assert not _merge(None, manual=manual).games["nte"].codes
    listing = ScrapeResult(codes=[_code()], authoritative_code_scopes=SCOPES)
    saved = _merge(None, listing, manual=manual)
    assert _one(saved).channel == "仅限 PC"
    assert _merge(saved, listing, manual=manual, now=NOW + timedelta(minutes=20)) == saved
    listing.codes = []
    assert _one(_merge(saved, listing, manual=manual)).status == "expired"


def test_annotation_and_another_listing_never_extend_the_verification_clock():
    source = ScrapeResult(codes=[_code()], authoritative_code_scopes=SCOPES)
    original = _merge(None, source)
    annotated = _merge(
        original, now=NOW + timedelta(days=11),
        manual=ManualOverride(codes=[ManualCode(
            game_id="nte", server="global", code="AUDIT001",
            only_if_present=True, channel="仅限 PC", rewards="说明修订",
        )]),
    )
    assert annotated.generated_at != original.generated_at
    assert _one(annotated).channel == "仅限 PC"
    assert _one(annotated).updated_at == NOW
    later = NOW + timedelta(days=15)
    backup = ScrapeResult(
        codes=[_code().model_copy(update={"source_url": NTE_NTEBUILD_CODES_URL})],
        authoritative_code_scopes=frozenset({(NTE_NTEBUILD_CODES_URL, "global")}),
    )
    for scrape in (None, backup):
        assert _one(_merge(annotated, scrape, now=later)).status == "expired"
    # A failed primary is inconclusive, a successful primary can retire its own missing code.
    assert _one(_merge(annotated, backup, now=later - timedelta(days=3))).status == "active"
    backup.authoritative_code_scopes |= SCOPES
    assert _one(_merge(annotated, backup, now=later - timedelta(days=3))).status == "expired"
    assert _one(_merge(annotated, source, now=later)).updated_at == later


def test_only_the_original_successful_scope_can_reverse_a_list_withdrawal():
    listing = ScrapeResult(codes=[_code()], authoritative_code_scopes=SCOPES)
    first = _merge(None, listing)
    closed = _merge(
        first, ScrapeResult(codes=[], authoritative_code_scopes=SCOPES),
        now=NOW + timedelta(days=1),
    )
    assert _one(closed).status == "expired"
    other = NTE_NTEBUILD_CODES_URL
    backup = ScrapeResult(
        codes=[_code().model_copy(update={"source_url": other})],
        authoritative_code_scopes=frozenset({(other, "global")}),
        listed_codes=frozenset({("AUDIT001", "global", other)}),
    )
    later = NOW + timedelta(days=2)
    for batch in (backup, ScrapeResult(codes=[_code()]), None):
        closed = _merge(closed, batch, now=later)
        assert _one(closed).status == "expired"
    revived = _merge(closed, listing, now=later)
    assert _one(revived).status == "active"
    assert _one(revived).source_url == SOURCE
    assert _merge(revived, now=later) == revived


def test_archived_code_requires_a_dated_reissue_even_if_backup_lists_it():
    listing = ScrapeResult(codes=[_code()], authoritative_code_scopes=SCOPES)
    old = _merge(None, listing)
    closed = _merge(old, ScrapeResult(
        codes=[], authoritative_code_scopes=SCOPES,
        expired_code_keys=frozenset({("AUDIT001", "global")}),
    ), now=NOW + timedelta(days=1))
    closed = RadarData.model_validate_json(closed.model_dump_json())
    assert _one(closed).status == "expired"
    backup = ScrapeResult(
        codes=[_code().model_copy(update={"source_url": NTE_NTEBUILD_CODES_URL})],
        authoritative_code_scopes=frozenset({(NTE_NTEBUILD_CODES_URL, "global")}),
    )
    for source in (None, backup, listing):
        closed = _merge(closed, source, now=NOW + timedelta(days=2))
        assert _one(closed).status == "expired"
    held = ScrapeResult(codes=[], hold_undated_keys=frozenset({("AUDIT001", "global")}))
    old = _merge(closed, held, now=NOW + timedelta(days=3))
    for days in (4, 33, 65):
        later = NOW + timedelta(days=days)
        old = _merge(old, backup, now=later)
        assert _one(old).status == "expired"
        assert _merge(old, now=later) == old
    renewed = _code(expire_at=NOW + timedelta(days=4))
    expired = _code(expire_at=NOW - timedelta(days=3), status="expired")
    for rows in ([expired, renewed], [renewed, expired]):
        data = _merge(closed, ScrapeResult(codes=rows), now=NOW + timedelta(days=3))
        assert _one(data).expire_at == renewed.expire_at
        assert "已归档" not in _one(data).tags
        assert is_valid_active_code(_one(data))


def test_same_listing_cannot_clear_a_conflict_when_its_cross_check_goes_missing():
    key = ("AUDIT001", "global")
    source = ScrapeResult(
        codes=[_code()], authoritative_code_scopes=SCOPES,
        listed_codes=frozenset({(*key, SOURCE)}),
    )
    initial = _merge(None, source)
    source.hold_undated_keys = frozenset({key})
    held = _merge(initial, source, now=NOW + timedelta(days=1))
    assert _one(held).status == "expired" and "来源冲突暂缓" in _one(held).tags
    source.hold_undated_keys = frozenset()
    for days in (2, 15, 32, 65):
        now = NOW + timedelta(days=days)
        for evidence in (frozenset(), frozenset({("AUDIT001", "cn"), ("OTHER99", "global")})):
            source.corroborated_keys = evidence
            held = _merge(RadarData.model_validate_json(held.model_dump_json()), source, now=now)
            assert _one(held).status == "expired" and _one(held).first_seen_at == NOW
            assert "来源冲突暂缓" in _one(held).tags and "在架" not in _one(held).tags
            assert _merge(held, now=now) == held
    # Without a fresh observation or a rule, an old hold must not renew itself.
    assert not _merge(held, now=NOW + timedelta(days=100)).games["nte"].codes
    source.corroborated_keys = frozenset({key})
    restored = _one(_merge(held, source, now=now))
    assert restored.status == "active" and "来源冲突暂缓" not in restored.tags
    assert restored.first_seen_at == NOW and restored.updated_at == now
    manual = ManualOverride(hold_undated=["nte:global:audit001"])
    assert _one(_merge(held, source, now=now, manual=manual)).status == "expired"
    source.codes = [_code(expire_at=now + timedelta(hours=1))]
    assert _one(_merge(held, source, now=now, manual=manual)).status == "active"


@pytest.mark.parametrize("game,name", [
    ("genshin", "AZHGG7H2ZQZS"), ("genshin", "CDOF4X83H7X2"), ("hsr", "7B4VU9SSYEVT"),
])
def test_project_disputes_on_older_snapshots_do_not_leak_across_regions_or_forks(
    tmp_path, game, name,
):
    from src.adapters import discover_adapters

    now = NOW + timedelta(days=8)
    old = _snapshot(*[_code(srv, game, name) for srv in ("cn", "global")])
    service = RadarService(tmp_path)

    def refresh(data):
        return merge(data, {}, service._load_manual_safe(data, now=now), discover_adapters(), now)

    updated = refresh(old)
    assert {row.server: row.status for row in updated.games[game].codes} == {
        "cn": "active", "global": "expired",
    }
    assert "来源冲突暂缓" in updated.games[game].codes[-1].tags
    assert refresh(updated) == updated
    old.games[game].codes[-1].expire_at = now + timedelta(days=1)
    assert all(c.status == "active" for c in refresh(old).games[game].codes)
    old.games[game].codes[-1].expire_at = None
    service._use_shipped_rules = False
    assert all(c.status == "active" for c in refresh(old).games[game].codes)


@pytest.mark.parametrize("reason", ["absence", "conflict", "deadline"])
def test_persistent_undated_backup_cannot_reissue_withdrawn_or_held_history(reason):
    deadline = NOW + timedelta(days=1) if reason == "deadline" else None
    first = _merge(None, ScrapeResult(
        codes=[_code(expire_at=deadline)], authoritative_code_scopes=SCOPES,
    ))
    key = ("AUDIT001", "global")
    withdraw = ScrapeResult(
        codes=[], authoritative_code_scopes=SCOPES if reason == "absence" else frozenset(),
        hold_undated_keys=frozenset({key}) if reason == "conflict" else frozenset(),
    )
    saved = _merge(first, withdraw, now=NOW + timedelta(days=1))
    assert _one(saved).status == "expired"
    other = NTE_NTEBUILD_CODES_URL
    backup = ScrapeResult(
        codes=[_code().model_copy(update={"source_url": other})],
        authoritative_code_scopes=frozenset({(other, "global")}),
        listed_codes=frozenset({(*key, other)}),
    )
    for days in (2, 15, 31, 32, 33, 65):
        now = NOW + timedelta(days=days)
        saved = _merge(saved, backup, now=now)
        assert _one(saved).status == "expired"
        assert _one(saved).expire_at == deadline
        assert _one(saved).source_url == SOURCE
        assert _one(saved).first_seen_at == NOW
        assert ("来源冲突暂缓" in _one(saved).tags) == (reason == "conflict")
        assert _merge(saved, now=now) == saved
    assert not _merge(saved, now=NOW + timedelta(days=100)).games["nte"].codes
    reissue = _code(expire_at=NOW + timedelta(days=66))
    assert _one(_merge(saved, ScrapeResult(codes=[reissue]), now=now)).status == "active"


def test_repeated_explicit_archive_persists_past_retention_then_blocks_undated_backup():
    source = ScrapeResult(codes=[_code()], authoritative_code_scopes=SCOPES)
    listing = _merge(None, source)
    archive = ScrapeResult(
        codes=[], authoritative_code_scopes=SCOPES,
        expired_code_keys=frozenset({("AUDIT001", "global")}),
    )
    closed = _merge(listing, archive)
    later = NOW + timedelta(days=31)
    closed = _merge(closed, archive, now=later)
    assert "已归档" in _one(closed).tags
    assert _merge(closed, now=later) == closed
    backup = ScrapeResult(
        codes=[_code().model_copy(update={"source_url": NTE_NTEBUILD_CODES_URL})],
        authoritative_code_scopes=frozenset({(NTE_NTEBUILD_CODES_URL, "global")}),
    )
    assert _merge(closed, backup, now=later + timedelta(days=1)) == closed


def test_community_permanent_tag_is_not_an_exemption():
    data = _snapshot(_code(tags=["常驻"], source_title="社区汇总"))
    assert _one(_merge(data, now=NOW + timedelta(days=16))).status == "expired"


async def test_remote_permanent_evidence_for_forks_keeps_local_expiry_priority(tmp_path):
    foreign = DEFAULT_DATA_URL.replace("Kaga33", "other-owner")
    permanent = _code(tags=["人工常驻"])
    snapshot = _snapshot(permanent, _code("cn", tags=["常驻"]))
    reader = RadarService(tmp_path, data_url=foreign)
    with respx.mock() as router:
        router.get(derive_v2_data_url(foreign)).respond(200, json=snapshot.model_dump(mode="json"))
        result = await reader._fetch_remote(NOW + timedelta(days=15))
        assert [c.server for c in result.games["nte"].codes if is_valid_active_code(c)] == [
            "global"
        ]
        reader.manual_path.write_text(ManualOverride(codes=[ManualCode(
            game_id="nte", server="global", code=permanent.code, expire_at=NOW
        )]).model_dump_json(), encoding="utf-8")
        result = await reader._fetch_remote(NOW + timedelta(days=16))
        assert not any(is_valid_active_code(c) for c in result.games["nte"].codes)


def test_explicit_archive_can_retire_backup_for_that_server_only():
    old = _code().model_copy(update={"source_url": NTE_NTEBUILD_CODES_URL})
    hist = _snapshot(old, _code("cn"))
    empty = ScrapeResult(codes=[], authoritative_code_scopes=SCOPES)
    assert all(is_valid_active_code(c) for c in _merge(hist, empty).games["nte"].codes)
    empty.expired_code_keys = frozenset({(old.code, "global"), ("NOTKNOWN", "cn")})
    result = _merge(hist, empty)
    assert {(c.server, c.status) for c in result.games["nte"].codes} == {
        ("cn", "active"),
        ("global", "expired"),
    }
    assert _merge(result) == result
    dated_history = _snapshot(_code(expire_at=NOW + timedelta(days=5)))
    empty.codes = [_code()]
    withdrawn = _merge(dated_history, empty)
    assert _one(withdrawn).status == "expired"
    assert _one(_merge(withdrawn, ScrapeResult(codes=[_code()]))).status == "expired"
    empty.codes = [_code(expire_at=NOW + timedelta(days=1))]
    assert all(is_valid_active_code(c) for c in _merge(result, empty).games["nte"].codes)


def test_conflict_hold_and_suppression_are_scoped_and_dated_reissue_clears_history():
    manual = ManualOverride(
        hold_undated=["nte:global:audit001"], suppress_codes=["nte:cn:other99", "zzz:cn:audit001"]
    )
    initial = [_code(), _code("cn"), _code("cn", code="OTHER99")]
    held = _merge(None, ScrapeResult(codes=initial), manual=manual)
    assert _one(held).server == "cn"
    check = ScrapeResult(codes=initial[:2], hold_undated_keys=frozenset({("AUDIT001", "cn")}))
    assert _one(_merge(None, check)).server == "global"
    past = _code(channel="[往期] 直播", source_title="[往期]", tags=["往期", "限额"])
    check.codes = [_code(expire_at=NOW + timedelta(days=1))]
    restored = _one(_merge(_snapshot(past), check, manual=manual))
    assert is_valid_active_code(restored)
    assert restored.tags == ["限额"]
    assert _one(_merge(_snapshot(restored), now=restored.expire_at)).status == "expired"


@pytest.fixture
def shipped_rules(tmp_path, monkeypatch):
    rules = ManualOverride(
        codes=[
            ManualCode(game_id="wuthering_waves", code="MINGCHAO666", status="active"),
            ManualCode(
                game_id="wuthering_waves", server="global", code="WUTHERINGGIFT", status="active",
            ),
            ManualCode(
                game_id="blue_archive", server="global", code="BOLTCATCH831", status="expired",
            ),
        ],
        suppress_codes=["pgr:global:aitecteb"],
    )
    path = tmp_path / "shipped.json"
    path.write_text(rules.model_dump_json(), encoding="utf-8")
    monkeypatch.setattr("src.service.MANUAL_PATH", path)


@pytest.mark.usefixtures("shipped_rules")
@pytest.mark.parametrize(
    "url",
    [
        DEFAULT_DATA_URL,
        DEFAULT_FALLBACK_DATA_URL,
        derive_v2_data_url(DEFAULT_DATA_URL),
        derive_v2_data_url(DEFAULT_FALLBACK_DATA_URL),
        DEFAULT_DATA_URL.replace("/data/", "/refs/heads/data/"),
        derive_v2_data_url(DEFAULT_DATA_URL.replace("/data/", "/refs/heads/data/")) + "?r=1",
    ],
)
def test_only_active_existing_project_records_get_shipped_corrections(tmp_path: Path, url: str):
    radar = RadarService(tmp_path, data_url=url)
    data = _snapshot(
        _code("cn", "wuthering_waves", "MINGCHAO666"),
        _code("global", "wuthering_waves", "WUTHERINGGIFT", status="expired"),
        _code("global", "blue_archive", "BOLTCATCH831"),
    )
    defaults = radar._load_manual_safe(data)
    assert {c.code for c in defaults.codes} == {"MINGCHAO666", "BOLTCATCH831"}
    assert "PGR:GLOBAL:AITECTEB" in defaults.suppress_codes
    assert not radar._load_manual_safe(_snapshot()).codes


@pytest.mark.usefixtures("shipped_rules")
async def test_mixed_urls_use_actual_origin_and_direct_cache_ignores_custom_url(tmp_path: Path):
    foreign = DEFAULT_DATA_URL.replace("Kaga33", "other-owner")
    snapshot = _snapshot(_code("global", "pgr", "AITECTEB"))
    payload = snapshot.model_dump(mode="json")
    with respx.mock(assert_all_called=True) as router:
        router.get(derive_v2_data_url(foreign)).mock(
            side_effect=[
                httpx.Response(200, json=payload),
                httpx.Response(404),
            ]
        )
        router.get(derive_v2_data_url(DEFAULT_DATA_URL)).respond(200, json=payload)
        reader = RadarService(tmp_path, data_url=f"{foreign},{DEFAULT_DATA_URL}")
        assert (await reader._fetch_remote(NOW)).games["pgr"].codes
        assert not (await reader._fetch_remote(NOW)).games["pgr"].codes
    game = "wuthering_waves"
    direct = RadarService(tmp_path, fetch_mode="direct", data_url=foreign)
    remote = RadarService(tmp_path, fetch_mode="remote", data_url=foreign)
    cached = _snapshot(_code("cn", game, "MINGCHAO666"))
    assert {c.code for c in direct._load_manual_safe(cached).codes} == {"MINGCHAO666"}
    assert not remote._load_manual_safe(cached).codes
    direct.manual_path.write_text(
        '{"codes":[{"game_id":"wuthering_waves","code":"MINGCHAO666","status":"expired"}]}',
        encoding="utf-8",
    )
    assert [c.status for c in direct._load_manual_safe(cached).codes] == ["expired"]
