from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest

from src.adapters.base import BaseGameAdapter
from src.config import CN_TZ
from src.merger import ScrapeResult, dump_json, merge
from src.models import (
    GameData,
    MaintenanceInfo,
    ManualCode,
    ManualMaintenance,
    ManualOverride,
    RadarData,
    RedeemCode,
)


class _DummyWW(BaseGameAdapter):
    game_id = "wuthering_waves"
    display_name = "鸣潮"

    async def fetch_codes(self) -> list[RedeemCode]:
        return []

    async def fetch_maintenance(self) -> list[MaintenanceInfo]:
        return []


class _DummyZZZ(BaseGameAdapter):
    game_id = "zzz"
    display_name = "绝区零"

    async def fetch_codes(self) -> list[RedeemCode]:
        return []

    async def fetch_maintenance(self) -> list[MaintenanceInfo]:
        return []


ADAPTERS = [_DummyWW, _DummyZZZ]


def test_merge_dedup_manual_override_and_suppress() -> None:
    now = datetime(2026, 11, 28, 22, 0, tzinfo=CN_TZ)
    scraped = {
        "zzz": ScrapeResult(
            codes=[
                RedeemCode(
                    code="zzzcode1",
                    game_id="zzz",
                    server="cn",
                    rewards="爬虫奖励",
                    source_title="直播",
                    source_url="https://example.com/live",
                    expire_at=datetime(2026, 12, 1, 23, 59, tzinfo=CN_TZ),
                    status="active",
                    first_seen_at=now,
                    updated_at=now,
                ),
                RedeemCode(
                    code="BADCODE99",
                    game_id="zzz",
                    server="cn",
                    rewards="误抓",
                    first_seen_at=now,
                    updated_at=now,
                ),
            ],
            maintenance=[],
        )
    }
    manual = ManualOverride(
        codes=[
            ManualCode(
                code="ZZZCODE1",
                game_id="zzz",
                rewards="人工修正奖励",
            )
        ],
        suppress_codes=["badcode99"],
    )
    out = merge(history=None, scraped=scraped, manual=manual, adapters=ADAPTERS, now=now)
    codes = out.games["zzz"].codes
    assert len(codes) == 1
    assert codes[0].code == "ZZZCODE1"
    assert codes[0].rewards == "人工修正奖励"
    # Scraped expire_at is preserved when manual omits expire_at
    assert codes[0].expire_at == datetime(2026, 12, 1, 23, 59, tzinfo=CN_TZ)


def test_merge_keeps_known_expiry_and_transitions_ttl_and_prune() -> None:
    t0 = datetime(2026, 10, 1, 10, 0, tzinfo=CN_TZ)
    t_now = datetime(2026, 11, 28, 22, 0, tzinfo=CN_TZ)
    history = RadarData(
        generated_at=t0,
        games={
            "zzz": GameData(
                name="绝区零",
                codes=[
                    # Known expiry -> must NOT be overwritten by None from new scrape
                    RedeemCode(
                        code="KEEPEXPIRY",
                        game_id="zzz",
                        server="cn",
                        expire_at=datetime(2026, 12, 5, 23, 59, tzinfo=CN_TZ),
                        status="active",
                        first_seen_at=t0,
                        updated_at=t0,
                    ),
                    # No expiry, seen > 14 days ago (< 14+30 days ago) -> expired, kept
                    RedeemCode(
                        code="TTLEXPIRED",
                        game_id="zzz",
                        server="cn",
                        expire_at=None,
                        status="active",
                        first_seen_at=t_now - timedelta(days=16),
                        updated_at=t_now - timedelta(days=16),
                    ),
                    # Expired > 30 days ago -> pruned
                    RedeemCode(
                        code="OLDPRUNED",
                        game_id="zzz",
                        server="cn",
                        expire_at=t_now - timedelta(days=35),
                        status="expired",
                        first_seen_at=t_now - timedelta(days=40),
                        updated_at=t_now - timedelta(days=35),
                    ),
                ],
                maintenance=[],
            )
        },
    )
    scraped = {
        "zzz": ScrapeResult(
            codes=[
                RedeemCode(
                    code="KEEPEXPIRY",
                    game_id="zzz",
                    server="cn",
                    expire_at=None,
                    first_seen_at=t_now,
                    updated_at=t_now,
                )
            ],
            maintenance=None,  # simulate failure -> history kept
        )
    }
    out = merge(
        history=history, scraped=scraped, manual=ManualOverride(), adapters=ADAPTERS, now=t_now
    )
    by_code = {c.code: c for c in out.games["zzz"].codes}
    assert "OLDPRUNED" not in by_code
    assert by_code["KEEPEXPIRY"].expire_at == datetime(2026, 12, 5, 23, 59, tzinfo=CN_TZ)
    assert by_code["KEEPEXPIRY"].status == "active"
    assert by_code["TTLEXPIRED"].status == "expired"


def test_maintenance_status_boundaries_and_stable_timestamps() -> None:
    t_base = datetime(2026, 11, 28, 6, 0, tzinfo=CN_TZ)
    manual = ManualOverride(
        maintenance=[
            ManualMaintenance(
                game_id="wuthering_waves",
                version="3.5",
                title="3.5维护",
                start_time=t_base,
                end_time=None,  # should estimate +5h -> 11:00
            )
        ]
    )

    # Upcoming
    out1 = merge(None, {}, manual, ADAPTERS, t_base - timedelta(minutes=1))
    m1 = out1.games["wuthering_waves"].maintenance[0]
    assert m1.status == "upcoming"
    assert m1.end_time_estimated is True
    assert m1.end_time == datetime(2026, 11, 28, 11, 0, tzinfo=CN_TZ)

    # Ongoing
    out2 = merge(out1, {}, manual, ADAPTERS, t_base)
    assert out2.games["wuthering_waves"].maintenance[0].status == "ongoing"

    # Completed
    out3 = merge(out2, {}, manual, ADAPTERS, datetime(2026, 11, 28, 11, 0, tzinfo=CN_TZ))
    assert out3.games["wuthering_waves"].maintenance[0].status == "completed"

    # Re-run with unchanged content -> generated_at and updated_at stay identical!
    out4 = merge(out3, {}, manual, ADAPTERS, datetime(2026, 11, 28, 12, 0, tzinfo=CN_TZ))
    assert out4.generated_at == out3.generated_at
    m3 = out3.games["wuthering_waves"].maintenance[0]
    m4 = out4.games["wuthering_waves"].maintenance[0]
    assert m4.updated_at == m3.updated_at


def test_maintenance_dedup_when_version_added_later(tmp_path: Path) -> None:
    t0 = datetime(2026, 12, 1, 6, 0, tzinfo=CN_TZ)
    t_now = datetime(2026, 11, 28, 20, 0, tzinfo=CN_TZ)

    history = RadarData(
        generated_at=t_now,
        games={
            "zzz": GameData(
                name="绝区零",
                codes=[],
                maintenance=[
                    MaintenanceInfo(
                        game_id="zzz",
                        version=None,
                        title="停服维护预告",
                        start_time=t0,
                        end_time=t0 + timedelta(hours=5),
                        status="upcoming",
                        source_url="https://zzz.mihoyo.com/",
                        updated_at=t_now,
                    )
                ],
            )
        },
    )
    scraped = {
        "zzz": ScrapeResult(
            codes=[],
            maintenance=[
                MaintenanceInfo(
                    game_id="zzz",
                    version="3.4",
                    title="3.4版本更新公告",
                    start_time=t0,
                    end_time=t0 + timedelta(hours=5),
                    compensation="菲林×300",
                    status="upcoming",
                    source_url="https://www.miyoushe.com/zzz/article/123",
                    updated_at=t_now + timedelta(hours=1),
                )
            ],
        )
    }
    out = merge(
        history=history,
        scraped=scraped,
        manual=ManualOverride(),
        adapters=ADAPTERS,
        now=t_now + timedelta(hours=1),
    )
    maint_list = out.games["zzz"].maintenance
    assert len(maint_list) == 1
    assert maint_list[0].version == "3.4"
    assert maint_list[0].compensation == "菲林×300"

    target = tmp_path / "latest.json"
    assert dump_json(out, target) is True
    assert list(tmp_path.glob("*.tmp")) == []


def test_merge_same_code_across_servers_channel_tags_and_maint_server() -> None:
    t0 = datetime(2026, 11, 28, 20, 0, tzinfo=CN_TZ)
    t1 = datetime(2026, 11, 28, 22, 0, tzinfo=CN_TZ)

    scraped1 = {
        "zzz": ScrapeResult(
            codes=[
                RedeemCode(
                    code="SHARED99",
                    game_id="zzz",
                    server="cn",
                    channel="前瞻直播",
                    tags=["限时"],
                    rewards="菲林×100",
                    first_seen_at=t0,
                    updated_at=t0,
                ),
                RedeemCode(
                    code="SHARED99",
                    game_id="zzz",
                    server="global",
                    channel="Discord",
                    tags=["海外"],
                    rewards="Polychrome×100",
                    first_seen_at=t0,
                    updated_at=t0,
                ),
            ],
            maintenance=[
                MaintenanceInfo(
                    game_id="zzz",
                    server="cn",
                    version="3.5",
                    title="国服 3.5 维护",
                    start_time=t0 + timedelta(days=1),
                    end_time=t0 + timedelta(days=1, hours=5),
                    status="upcoming",
                    updated_at=t0,
                ),
                MaintenanceInfo(
                    game_id="zzz",
                    server="global",
                    version="3.5",
                    title="国际服 3.5 维护",
                    start_time=t0 + timedelta(days=1, hours=2),
                    end_time=t0 + timedelta(days=1, hours=7),
                    status="upcoming",
                    updated_at=t0,
                ),
            ],
        )
    }
    out1 = merge(None, scraped1, ManualOverride(), ADAPTERS, t0)
    assert len(out1.games["zzz"].codes) == 2
    assert {(c.code, c.server) for c in out1.games["zzz"].codes} == {
        ("SHARED99", "cn"),
        ("SHARED99", "global"),
    }
    assert len(out1.games["zzz"].maintenance) == 2
    assert {m.server for m in out1.games["zzz"].maintenance} == {"cn", "global"}

    # Subsequent scrape omits channel and adds a tag; suppress global only
    scraped2 = {
        "zzz": ScrapeResult(
            codes=[
                RedeemCode(
                    code="SHARED99",
                    game_id="zzz",
                    server="cn",
                    channel="",
                    tags=["全平台"],
                    first_seen_at=t1,
                    updated_at=t1,
                )
            ],
            maintenance=[],
        )
    }
    manual = ManualOverride(suppress_codes=["global:shared99"])
    out2 = merge(out1, scraped2, manual, ADAPTERS, t1)
    assert len(out2.games["zzz"].codes) == 1
    cn_code = out2.games["zzz"].codes[0]
    assert cn_code.server == "cn"
    assert cn_code.channel == "前瞻直播"
    assert cn_code.tags == ["限时", "全平台"]


def test_merge_retires_missing_authoritative_codes_and_preserves_idempotency() -> None:
    class _DummyNikke(BaseGameAdapter):
        game_id = "nikke"
        display_name = "胜利女神：妮姬"
        authoritative_code_sources = (
            "https://nikke.gg/cd-keys-guide/",
            "https://www.pockettactics.com/nikke/codes",
        )

        async def fetch_codes(self) -> list[RedeemCode]:
            return []

        async def fetch_maintenance(self) -> list[MaintenanceInfo]:
            return []

    t0 = datetime(2026, 12, 1, 10, 0, tzinfo=CN_TZ)
    t1 = datetime(2026, 12, 2, 10, 0, tzinfo=CN_TZ)
    t2 = datetime(2026, 12, 3, 10, 0, tzinfo=CN_TZ)

    history = RadarData(
        generated_at=t0,
        games={
            "nikke": GameData(
                name="胜利女神：妮姬",
                codes=[
                    # Should retire immediately when absent from authoritative scrape
                    RedeemCode(
                        code="PTOLD01",
                        game_id="nikke",
                        server="global",
                        source_url="https://www.pockettactics.com/nikke/codes",
                        expire_at=None,
                        status="active",
                        first_seen_at=t0,
                        updated_at=t0,
                    ),
                    # Has explicit future expiry -> stays active even if absent
                    RedeemCode(
                        code="WITHEXPIRY",
                        game_id="nikke",
                        server="global",
                        source_url="https://nikke.gg/cd-keys-guide/",
                        expire_at=t0 + timedelta(days=10),
                        status="active",
                        first_seen_at=t0,
                        updated_at=t0,
                    ),
                    # Non-authoritative news source -> stays active until TTL
                    RedeemCode(
                        code="NEWSKEEP",
                        game_id="nikke",
                        server="global",
                        source_url="https://nikke.gg/news/special/",
                        expire_at=None,
                        status="active",
                        first_seen_at=t0,
                        updated_at=t0,
                    ),
                    # Manual override code -> stays active even if from auth URL
                    RedeemCode(
                        code="MANUALKEEP",
                        game_id="nikke",
                        server="global",
                        source_url="https://nikke.gg/cd-keys-guide/",
                        expire_at=None,
                        status="active",
                        first_seen_at=t0,
                        updated_at=t0,
                    ),
                ],
                maintenance=[],
            )
        },
    )

    # 1. Scrape failed (codes=None) -> nothing retired
    out_fail = merge(
        history=history,
        scraped={"nikke": ScrapeResult(codes=None, maintenance=[])},
        manual=ManualOverride(),
        adapters=[_DummyNikke],
        now=t1,
    )
    assert {c.code: c.status for c in out_fail.games["nikke"].codes}["PTOLD01"] == "active"

    unscoped = merge(
        history=history,
        scraped={"nikke": ScrapeResult(codes=[], maintenance=[])},
        manual=ManualOverride(),
        adapters=[_DummyNikke],
        now=t1,
    )
    assert {c.code: c.status for c in unscoped.games["nikke"].codes}["PTOLD01"] == "active"

    # 2. Authoritative scrape succeeded without PTOLD01 -> PTOLD01 retires immediately
    scraped_ok = {
        "nikke": ScrapeResult(
            authoritative_code_scopes=frozenset(
                (source, "global") for source in _DummyNikke.authoritative_code_sources
            ),
            codes=[
                RedeemCode(
                    code="GGACTIVE",
                    game_id="nikke",
                    server="global",
                    source_url="https://nikke.gg/cd-keys-guide/",
                    expire_at=None,
                    status="active",
                    first_seen_at=t1,
                    updated_at=t1,
                )
            ],
            maintenance=[],
        )
    }
    manual = ManualOverride(codes=[ManualCode(code="MANUALKEEP", game_id="nikke", server="global")])
    out1 = merge(
        history=history,
        scraped=scraped_ok,
        manual=manual,
        adapters=[_DummyNikke],
        now=t1,
    )
    by_code1 = {c.code: c for c in out1.games["nikke"].codes}
    assert by_code1["PTOLD01"].status == "expired"
    assert by_code1["PTOLD01"].updated_at == t1
    assert by_code1["WITHEXPIRY"].status == "active"
    assert by_code1["NEWSKEEP"].status == "active"
    assert by_code1["MANUALKEEP"].status == "active"
    assert by_code1["GGACTIVE"].status == "active"

    # 3. Subsequent unchanged run keeps retired updated_at and generated_at idempotent
    out2 = merge(
        history=out1,
        scraped=scraped_ok,
        manual=manual,
        adapters=[_DummyNikke],
        now=t2,
    )
    assert out2.generated_at == out1.generated_at
    by_code2 = {c.code: c for c in out2.games["nikke"].codes}
    assert by_code2["PTOLD01"].updated_at == t1

    # 4. After retention window -> retired code is pruned
    out3 = merge(
        history=out2,
        scraped=scraped_ok,
        manual=manual,
        adapters=[_DummyNikke],
        now=t1 + timedelta(days=35),
    )
    assert "PTOLD01" not in {c.code for c in out3.games["nikke"].codes}


def test_merge_manual_override_expires_scraped_nte_16_codes_and_dual_server_compat(
    tmp_path: Path,
) -> None:
    from src.code_ranking import filter_and_sort_codes
    from src.config import MANUAL_PATH
    from src.merger import load_manual
    from src.service import SubscriptionStore

    class _DummyNTE(BaseGameAdapter):
        game_id = "nte"
        display_name = "异环"
        authoritative_code_sources = ("https://www.prydwen.gg/neverness-to-everness/codes",)

        async def fetch_codes(self) -> list[RedeemCode]:
            return []

        async def fetch_maintenance(self) -> list[MaintenanceInfo]:
            return []

    now = datetime(2026, 12, 15, 9, 0, tzinfo=CN_TZ)
    manual = load_manual(MANUAL_PATH)

    scraped = {
        "nte": ScrapeResult(
            codes=[
                RedeemCode(
                    code="CRAZYPUKALAND",
                    game_id="nte",
                    server="global",
                    rewards=(
                        "Annulith ×100, Rising Hunter Guide ×5, "
                        "Light Dye ×5, Beetle Coin ×4,000"
                    ),
                    source_title="Prydwen NTE Codes",
                    source_url="https://www.prydwen.gg/neverness-to-everness/codes",
                    expire_at=None,
                    status="active",
                    first_seen_at=datetime(2026, 12, 10, 12, 0, tzinfo=CN_TZ),
                    updated_at=now,
                ),
                RedeemCode(
                    code="RVROMANCE",
                    game_id="nte",
                    server="global",
                    rewards=(
                        "Annulith ×100, Senior Hunter Guide ×5, "
                        "Colorless Dye ×5, Beetle Coin ×6,000"
                    ),
                    source_title="Prydwen NTE Codes",
                    source_url="https://www.prydwen.gg/neverness-to-everness/codes",
                    expire_at=None,
                    status="active",
                    first_seen_at=datetime(2026, 12, 10, 12, 0, tzinfo=CN_TZ),
                    updated_at=now,
                ),
                RedeemCode(
                    code="FINALE1223",
                    game_id="nte",
                    server="global",
                    rewards=(
                        "Annulith ×100, Elite Hunter Guide ×2, "
                        "Chaotic Dye ×2, Beetle Coin ×12,000"
                    ),
                    source_title="Prydwen NTE Codes",
                    source_url="https://www.prydwen.gg/neverness-to-everness/codes",
                    expire_at=None,
                    status="active",
                    first_seen_at=datetime(2026, 12, 10, 12, 0, tzinfo=CN_TZ),
                    updated_at=now,
                ),
                RedeemCode(
                    code="COMEBACK",
                    game_id="nte",
                    server="global",
                    rewards="Fabricated Dice ×1",
                    source_title="Prydwen NTE Codes",
                    source_url="https://www.prydwen.gg/neverness-to-everness/codes",
                    expire_at=None,
                    status="active",
                    first_seen_at=datetime(2026, 12, 10, 12, 0, tzinfo=CN_TZ),
                    updated_at=now,
                ),
            ],
            maintenance=[],
        )
    }

    out = merge(history=None, scraped=scraped, manual=manual, adapters=[_DummyNTE], now=now)
    by_key = {(c.code, c.server): c for c in out.games["nte"].codes}

    # Global 1.6 codes get exact manual expiry and immediately turn expired
    for gl_code in ("CRAZYPUKALAND", "RVROMANCE", "FINALE1223"):
        rec = by_key[(gl_code, "global")]
        assert rec.expire_at == datetime(2026, 12, 14, 15, 59, 0, tzinfo=CN_TZ)
        assert rec.status == "expired"

    # CN 1.6 codes preserve official Chinese rewards, URL, and expiry -> expired
    for cn_code in ("CRAZYPUKALAND", "RVROMANCE", "FINALE1217"):
        rec = by_key[(cn_code, "cn")]
        assert rec.expire_at == datetime(2026, 12, 13, 23, 59, 59, tzinfo=CN_TZ)
        assert rec.source_url == "https://yh.wanmei.com/news/gamebroad/20261209/265463.html"
        assert "环石×100" in rec.rewards
        assert rec.status == "expired"
    assert ("FINALE1223", "cn") not in by_key
    assert ("FINALE1217", "global") not in by_key

    # Active global codes remain unaffected
    assert by_key[("COMEBACK", "global")].status == "active"

    # Query ranking & subscription push filter out all expired 1.6 codes cleanly
    active_all = filter_and_sort_codes(out.games["nte"].codes)
    assert [(c.code, c.server) for c in active_all] == [("COMEBACK", "global")]

    store = SubscriptionStore(tmp_path)
    store.subscribe("qq:group:1", "nte")
    # First run establishes baseline; second run with unchanged expired codes pushes nothing
    assert store.compute_push_notifications(out) == {}
    assert store.compute_push_notifications(out) == {}


def test_merge_manual_override_omitting_source_title_preserves_scraped_title() -> None:
    now = datetime(2026, 12, 15, 9, 0, tzinfo=CN_TZ)
    scraped = {
        "zzz": ScrapeResult(
            codes=[
                RedeemCode(
                    code="KEEPME99",
                    game_id="zzz",
                    server="global",
                    source_title="Prydwen Codes",
                    source_url="https://example.com/codes",
                    expire_at=None,
                    status="active",
                    first_seen_at=now - timedelta(days=2),
                    updated_at=now,
                )
            ],
            maintenance=[],
        )
    }
    manual = ManualOverride(
        codes=[
            ManualCode(
                code="KEEPME99",
                game_id="zzz",
                server="global",
                expire_at=datetime(2026, 12, 14, 15, 59, tzinfo=CN_TZ),
            )
        ]
    )
    out = merge(history=None, scraped=scraped, manual=manual, adapters=[_DummyZZZ], now=now)
    rec = out.games["zzz"].codes[0]
    assert rec.source_title == "Prydwen Codes"
    assert rec.status == "expired"


def test_merge_permanent_manual_codes_exempt_from_14_day_ttl() -> None:
    t0 = datetime(2026, 11, 1, 10, 0, tzinfo=CN_TZ)
    t_later = datetime(2026, 12, 26, 10, 0, tzinfo=CN_TZ)  # 55 days later (> 14-day TTL)

    history = RadarData(
        generated_at=t0,
        games={
            "wuthering_waves": GameData(
                name="鸣潮",
                codes=[
                    RedeemCode(
                        code="MINGCHAO666",
                        game_id="wuthering_waves",
                        server="cn",
                        expire_at=None,
                        status="active",
                        first_seen_at=t0,
                        updated_at=t0,
                    ),
                    RedeemCode(
                        code="TAGPERMCODE",
                        game_id="wuthering_waves",
                        server="cn",
                        tags=["常驻"],
                        expire_at=None,
                        status="active",
                        first_seen_at=t0,
                        updated_at=t0,
                    ),
                    RedeemCode(
                        code="SCRAPEDTTL1",
                        game_id="wuthering_waves",
                        server="cn",
                        expire_at=None,
                        status="active",
                        first_seen_at=t0 + timedelta(days=30),  # 25d ago -> expired, kept (<30d)
                        updated_at=t0 + timedelta(days=30),
                    ),
                ],
                maintenance=[],
            )
        },
    )
    manual = ManualOverride(
        codes=[
            ManualCode(
                code="MINGCHAO666",
                game_id="wuthering_waves",
                server="cn",
                expire_at=None,
                status="active",
            ),
            ManualCode(
                code="TAGPERMCODE",
                game_id="wuthering_waves",
                server="cn",
                tags=["常驻"],
                expire_at=None,
            ),
            ManualCode(
                code="EXPIREDWITHDATE",
                game_id="wuthering_waves",
                server="cn",
                expire_at=datetime(2026, 12, 13, 23, 59, 59, tzinfo=CN_TZ),
                status="active",
            ),
        ]
    )

    out = merge(history=history, scraped={}, manual=manual, adapters=[_DummyWW], now=t_later)
    by_code = {c.code: c for c in out.games["wuthering_waves"].codes}
    assert by_code["MINGCHAO666"].status == "active"
    assert by_code["TAGPERMCODE"].status == "active"
    assert by_code["EXPIREDWITHDATE"].status == "expired"
    assert by_code["SCRAPEDTTL1"].status == "expired"


async def test_legacy_compatible_export_passes_537aaad_strict_model_and_preserves_v2(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import re
    from typing import Literal

    from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

    import src.main as cli_main
    from src.models import filter_legacy_compatible_data

    # Independent legacy model matching commit 537aaad (strict ASCII ^[A-Z0-9]{4,32}$)
    legacy_code_re = re.compile(r"^[A-Z0-9]{4,32}$")

    class _LegacyStrict(BaseModel):
        model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    class _LegacyRedeemCode(_LegacyStrict):
        code: str
        game_id: str
        server: Literal["cn", "global"] = "cn"
        channel: str = ""
        tags: list[str] = Field(default_factory=list)
        rewards: str = ""
        source_title: str = ""
        source_url: str = ""
        expire_at: datetime | None = None
        status: Literal["active", "expired"] = "active"
        first_seen_at: datetime
        updated_at: datetime

        @field_validator("code")
        @classmethod
        def _validate_legacy_code(cls, v: str) -> str:
            code = v.strip().upper()
            if not legacy_code_re.match(code):
                raise ValueError(f"Invalid legacy code: {v!r}")
            return code

    class _LegacyMaintenance(_LegacyStrict):
        game_id: str
        server: Literal["cn", "global"] = "cn"
        version: str | None = None
        title: str
        start_time: datetime
        end_time: datetime | None = None
        end_time_estimated: bool = False
        compensation: str = ""
        status: Literal["upcoming", "ongoing", "completed"]
        source_url: str = ""
        updated_at: datetime

    class _LegacyGameData(_LegacyStrict):
        name: str
        codes: list[_LegacyRedeemCode] = Field(default_factory=list)
        maintenance: list[_LegacyMaintenance] = Field(default_factory=list)

    class _LegacyRadarData(_LegacyStrict):
        schema_version: int = 1
        generated_at: datetime
        games: dict[str, _LegacyGameData] = Field(default_factory=dict)

    now = datetime(2026, 12, 15, 12, 0, tzinfo=CN_TZ)

    class _StubGenshinAdapter(BaseGameAdapter):
        game_id = "genshin"
        display_name = "原神"

        async def fetch_codes(self) -> list[RedeemCode]:
            return [
                RedeemCode(
                    code="她所眷爱的世界",
                    game_id="genshin",
                    server="cn",
                    channel="前瞻直播",
                    rewards="原石×100",
                    expire_at=now + timedelta(days=1),
                    status="active",
                    first_seen_at=now,
                    updated_at=now,
                ),
                RedeemCode(
                    code="冰之女皇安娜丝塔夏",
                    game_id="genshin",
                    server="cn",
                    channel="前瞻直播",
                    rewards="原石×100",
                    expire_at=now + timedelta(days=1),
                    status="active",
                    first_seen_at=now,
                    updated_at=now,
                ),
                RedeemCode(
                    code="冬宫侍影达妮卡",
                    game_id="genshin",
                    server="cn",
                    channel="前瞻直播",
                    rewards="原石×100",
                    expire_at=now + timedelta(days=1),
                    status="active",
                    first_seen_at=now,
                    updated_at=now,
                ),
                RedeemCode(
                    code="GENSHINGIFT",
                    game_id="genshin",
                    server="global",
                    rewards="原石×50",
                    status="active",
                    first_seen_at=now,
                    updated_at=now,
                ),
            ]

        async def fetch_maintenance(self) -> list[MaintenanceInfo]:
            return [
                MaintenanceInfo(
                    game_id="genshin",
                    server="cn",
                    version="7.3",
                    title="7.3版本更新维护",
                    start_time=now + timedelta(days=2),
                    end_time=now + timedelta(days=2, hours=5),
                    status="upcoming",
                    updated_at=now,
                )
            ]

    latest_path = tmp_path / "data" / "latest.json"
    v2_path = tmp_path / "data" / "latest_v2.json"
    manual_path = tmp_path / "data" / "manual_override.json"

    monkeypatch.setattr(cli_main, "LATEST_PATH", latest_path)
    monkeypatch.setattr(cli_main, "MANUAL_PATH", manual_path)
    monkeypatch.setattr(cli_main, "discover_adapters", lambda: [_StubGenshinAdapter])
    monkeypatch.setattr(cli_main, "now_cn", lambda: now)

    rc = await cli_main.run_radar(no_readme=True)
    assert rc == 0
    assert latest_path.exists()
    assert v2_path.exists()

    v1_text = latest_path.read_text(encoding="utf-8")
    v2_text = v2_path.read_text(encoding="utf-8")

    # 1. latest.json passes 537aaad strict legacy model 100%
    legacy_parsed = _LegacyRadarData.model_validate_json(v1_text)
    assert [c.code for c in legacy_parsed.games["genshin"].codes] == ["GENSHINGIFT"]
    assert len(legacy_parsed.games["genshin"].maintenance) == 1

    # 2. latest_v2.json contains all 3 Genshin Chinese codes (and legacy model rejects it)
    with pytest.raises(ValidationError):
        _LegacyRadarData.model_validate_json(v2_text)
    full_parsed = RadarData.model_validate_json(v2_text)
    assert {c.code for c in full_parsed.games["genshin"].codes} == {
        "她所眷爱的世界",
        "冰之女皇安娜丝塔夏",
        "冬宫侍影达妮卡",
        "GENSHINGIFT",
    }

    # 3. Direct filter_legacy_compatible_data matches legacy output
    direct_filtered = filter_legacy_compatible_data(full_parsed)
    assert [c.code for c in direct_filtered.games["genshin"].codes] == ["GENSHINGIFT"]


async def test_merge_scoped_authoritative_retirement_protects_failed_nikke_hayasa_cn() -> None:
    import httpx
    import respx

    from src.adapters.nikke import (
        NIKKE_GG_CODES_URL,
        NIKKE_HAYASA_CODES_URL,
        NIKKE_HAYASA_WEB_URL,
        NikkeAdapter,
    )

    t0 = datetime(2026, 12, 14, 12, 0, tzinfo=CN_TZ)
    t1 = datetime(2026, 12, 15, 12, 0, tzinfo=CN_TZ)

    history = RadarData(
        generated_at=t0,
        games={
            "nikke": GameData(
                name="胜利女神：妮姬",
                codes=[
                    RedeemCode(
                        code="NIKKECNKEEP1",
                        game_id="nikke",
                        server="cn",
                        rewards="珠宝×300",
                        source_title="NIKKE CDK Tools",
                        source_url=NIKKE_HAYASA_WEB_URL,
                        expire_at=None,
                        status="active",
                        first_seen_at=t0,
                        updated_at=t0,
                    ),
                    RedeemCode(
                        code="OLDGGRETIRE1",
                        game_id="nikke",
                        server="global",
                        rewards="100 Gems",
                        source_title="NIKKE CD Keys Guide",
                        source_url=NIKKE_GG_CODES_URL,
                        expire_at=None,
                        status="active",
                        first_seen_at=t0,
                        updated_at=t0,
                    ),
                ],
                maintenance=[],
            )
        },
    )

    gg_html = (
        "<table><tr><th>Code</th><th>Reward</th><th>Release Date</th><th>Status</th></tr>"
        "<tr><td>FRESHGG2026</td><td>300 Gems</td><td>12/15/2026</td><td>Active</td></tr>"
        "</table>"
    )
    with respx.mock(assert_all_called=False) as mock:
        mock.get(NIKKE_HAYASA_CODES_URL).mock(side_effect=httpx.ReadTimeout("hayasa timeout"))
        mock.get(NIKKE_GG_CODES_URL).mock(return_value=httpx.Response(200, text=gg_html))
        mock.get("https://nikke.gg/news/").mock(
            return_value=httpx.Response(200, text="<html></html>")
        )

        async with httpx.AsyncClient() as client:
            adapter = NikkeAdapter(client=client, llm=None, now=t1)
            scraped_codes = await adapter.fetch_codes()
            scopes = adapter.get_succeeded_authoritative_code_scopes()

    assert (NIKKE_HAYASA_WEB_URL, "cn") not in scopes
    assert (NIKKE_GG_CODES_URL, "global") in scopes

    out = merge(
        history=history,
        scraped={
            "nikke": ScrapeResult(
                codes=scraped_codes,
                maintenance=[],
                authoritative_code_scopes=scopes,
            )
        },
        manual=ManualOverride(),
        adapters=[NikkeAdapter],
        now=t1,
    )
    by_key = {(c.code, c.server): c for c in out.games["nikke"].codes}
    # Failed hayasa.link CN code must NOT be retired when only global nikke.gg succeeded
    assert by_key[("NIKKECNKEEP1", "cn")].status == "active"
    # Succeeded global nikke.gg scope DOES retire missing old nikke.gg code
    assert by_key[("OLDGGRETIRE1", "global")].status == "expired"
    assert by_key[("FRESHGG2026", "global")].status == "active"

    # Also verify HTTP 200 error payload missing 'cdks' (e.g. {"error": "maintenance"})
    # treats hayasa.link as failed and preserves yesterday's active CN code!
    with respx.mock(assert_all_called=False) as mock:
        mock.get(NIKKE_HAYASA_CODES_URL).mock(
            return_value=httpx.Response(200, json={"error": "maintenance"})
        )
        mock.get(NIKKE_GG_CODES_URL).mock(return_value=httpx.Response(200, text=gg_html))
        mock.get("https://nikke.gg/news/").mock(
            return_value=httpx.Response(200, text="<html></html>")
        )

        async with httpx.AsyncClient() as client:
            adapter2 = NikkeAdapter(client=client, llm=None, now=t1)
            scraped_codes2 = await adapter2.fetch_codes()
            scopes2 = adapter2.get_succeeded_authoritative_code_scopes()

    assert (NIKKE_HAYASA_WEB_URL, "cn") not in scopes2
    assert (NIKKE_HAYASA_CODES_URL, "cn") not in scopes2
    assert (NIKKE_GG_CODES_URL, "global") in scopes2
    out2 = merge(
        history=history,
        scraped={
            "nikke": ScrapeResult(
                codes=scraped_codes2,
                maintenance=[],
                authoritative_code_scopes=scopes2,
            )
        },
        manual=ManualOverride(),
        adapters=[NikkeAdapter],
        now=t1,
    )
    by_key2 = {(c.code, c.server): c for c in out2.games["nikke"].codes}
    assert by_key2[("NIKKECNKEEP1", "cn")].status == "active"


def test_merge_never_resurrects_expired_undated_code_without_new_active_evidence() -> None:
    t0 = datetime(2026, 12, 14, 12, 0, tzinfo=CN_TZ)
    t1 = datetime(2026, 12, 15, 12, 0, tzinfo=CN_TZ)

    history = RadarData(
        generated_at=t0,
        games={
            "zzz": GameData(
                name="绝区零",
                codes=[
                    RedeemCode(
                        code="ALREADYDEAD1",
                        game_id="zzz",
                        server="global",
                        rewards="100 Polychrome",
                        expire_at=None,
                        status="expired",
                        first_seen_at=t0,
                        updated_at=t0,
                    )
                ],
                maintenance=[],
            )
        },
    )

    # Secondary merge with scraped={} (exact path of service.py remote/cache refresh)
    out_empty = merge(
        history=history,
        scraped={},
        manual=ManualOverride(),
        adapters=[_DummyZZZ],
        now=t1,
    )
    assert out_empty.games["zzz"].codes[0].status == "expired"
    assert out_empty.games["zzz"].codes[0].updated_at == t0

    # New scrape returning status="expired" directly also stays expired
    out_scraped_exp = merge(
        history=None,
        scraped={
            "zzz": ScrapeResult(
                codes=[
                    RedeemCode(
                        code="EXPLICITDEAD",
                        game_id="zzz",
                        server="global",
                        expire_at=None,
                        status="expired",
                        first_seen_at=t1,
                        updated_at=t1,
                    )
                ],
                maintenance=[],
            )
        },
        manual=ManualOverride(),
        adapters=[_DummyZZZ],
        now=t1,
    )
    assert out_scraped_exp.games["zzz"].codes[0].status == "expired"

    # Explicit new active scrape evidence can reactivate if within TTL
    out_reactivated = merge(
        history=history,
        scraped={
            "zzz": ScrapeResult(
                codes=[
                    RedeemCode(
                        code="ALREADYDEAD1",
                        game_id="zzz",
                        server="global",
                        expire_at=None,
                        status="active",
                        first_seen_at=t1,
                        updated_at=t1,
                    )
                ],
                maintenance=[],
            )
        },
        manual=ManualOverride(),
        adapters=[_DummyZZZ],
        now=t1,
    )
    assert out_reactivated.games["zzz"].codes[0].status == "active"
