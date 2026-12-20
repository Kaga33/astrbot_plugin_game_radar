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
    assert _one(saved).tags == ["常驻"]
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
