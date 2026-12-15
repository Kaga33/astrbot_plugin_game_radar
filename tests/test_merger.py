from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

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

    # 2. Authoritative scrape succeeded without PTOLD01 -> PTOLD01 retires immediately
    scraped_ok = {
        "nikke": ScrapeResult(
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
