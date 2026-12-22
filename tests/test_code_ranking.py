from __future__ import annotations

from datetime import timedelta

from src.code_ranking import (
    filter_and_sort_codes,
    is_historical_code,
    is_valid_active_code,
    score_reward_value,
    sort_codes_by_reward_value,
)
from src.config import now_cn
from src.models import RedeemCode


def test_filter_excludes_expired_and_historical_codes() -> None:
    now = now_cn()
    codes = [
        RedeemCode(
            code="ACTIVE01",
            game_id="nikke",
            server="global",
            rewards="Gems x300",
            status="active",
            first_seen_at=now,
            updated_at=now,
        ),
        RedeemCode(
            code="HISTTAG1",
            game_id="nikke",
            server="global",
            tags=["往期"],
            rewards="Gems x1000",
            status="active",
            first_seen_at=now,
            updated_at=now,
        ),
        RedeemCode(
            code="HISTTITLE1",
            game_id="nikke",
            server="global",
            source_title="[往期] 周年庆典兑换码",
            rewards="10-Recruitment Ticket x1",
            status="active",
            first_seen_at=now,
            updated_at=now,
        ),
        RedeemCode(
            code="EXPIRED1",
            game_id="nikke",
            server="global",
            rewards="Gems x500",
            expire_at=now - timedelta(days=1),
            status="expired",
            first_seen_at=now - timedelta(days=2),
            updated_at=now,
        ),
    ]

    assert is_historical_code(codes[1]) is True
    assert is_historical_code(codes[2]) is True
    assert is_historical_code(codes[0]) is False
    assert is_valid_active_code(codes[0]) is True
    assert is_valid_active_code(codes[1]) is False
    assert is_valid_active_code(codes[3]) is False

    filtered = filter_and_sort_codes(codes)
    assert [c.code for c in filtered] == ["ACTIVE01"]

    # include_expired=True retains all entries (still sorted by reward value)
    all_items = filter_and_sort_codes(codes, include_expired=True)
    assert len(all_items) == 4


def test_score_reward_value_across_tiers_and_edge_cases() -> None:
    ten_pull = score_reward_value("10-Recruitment Ticket x1")
    limited_pull = score_reward_value("纠缠之缘×1")
    standard_pull = score_reward_value("星轨通票×1")
    gems_300 = score_reward_value("菲林×300")
    gems_100 = score_reward_value("原石*100")
    pyroxene_480 = score_reward_value("Pyroxene x480")
    core_dust_box = score_reward_value("2H Core Dust x3")
    growth_set = score_reward_value("Growth Set 24H x1")
    huge_credits = score_reward_value("摩拉×500000")
    unknown_a = score_reward_value("详见公告")
    unknown_b = score_reward_value("")

    assert ten_pull > limited_pull > standard_pull
    assert gems_300 > gems_100
    assert pyroxene_480 > gems_300
    assert gems_100 > core_dust_box > growth_set
    assert core_dust_box > huge_credits
    assert gems_100 > huge_credits
    assert huge_credits > 0.0
    assert unknown_a == 0.0
    assert unknown_b == 0.0

    # Mixed Chinese/English + multi-item summation + no double counting on compound terms
    combo = score_reward_value("加密母带×2 + 菲林×300 + 丁尼×20000")
    assert combo > score_reward_value("加密母带×2")
    assert combo < score_reward_value("加密母带×5")


def test_grouped_numbers_plural_rewards_and_time_boxes():
    score = score_reward_value
    assert score("Primogem ×1,600") == score("1,600 Primogems") == 10000
    assert score("1,000 Pyroxene") == score("Pyroxenes x1000") == 8333.3333
    assert score("20,000 Fons, Beetle Coin ×12,000") == 32
    assert score("1,000,000 Mora, Stellar Jades x160") == 1050
    assert score("5x Core Dust 2H") == score("2H Core Dust ×5") == 300
    assert score("Advanced Recruit Vouchers ×2") == 2100
    assert score("2 Star Rail Special Passes, 5 Black Cards") == 2120
    assert score("Credit ×10,000, Traveler’s Guide ×2") == 14
    assert score("Primogemstone ×100") == 0


def test_sort_codes_by_reward_value_descending_with_stable_tiebreakers() -> None:
    now = now_cn()
    c_low = RedeemCode(
        code="LOWCRED1",
        game_id="zzz",
        server="cn",
        rewards="丁尼×50000",
        status="active",
        first_seen_at=now,
        updated_at=now,
    )
    c_mid = RedeemCode(
        code="MIDGEM1",
        game_id="zzz",
        server="cn",
        rewards="菲林×100",
        status="active",
        first_seen_at=now - timedelta(hours=2),
        updated_at=now,
    )
    c_high = RedeemCode(
        code="HIGHLIVE",
        game_id="zzz",
        server="cn",
        rewards="菲林×300",
        status="active",
        first_seen_at=now - timedelta(hours=5),
        updated_at=now,
    )
    c_top = RedeemCode(
        code="TOPTICKET",
        game_id="zzz",
        server="cn",
        rewards="加密母带×2",
        status="active",
        first_seen_at=now - timedelta(days=1),
        updated_at=now,
    )
    c_unknown_old = RedeemCode(
        code="UNKOLD",
        game_id="zzz",
        server="global",
        rewards="详见官方公告",
        status="active",
        first_seen_at=now - timedelta(days=3),
        updated_at=now,
    )
    c_unknown_new = RedeemCode(
        code="UNKNEW",
        game_id="zzz",
        server="cn",
        rewards="",
        status="active",
        first_seen_at=now,
        updated_at=now,
    )

    ordered = sort_codes_by_reward_value(
        [c_unknown_old, c_low, c_mid, c_unknown_new, c_high, c_top]
    )
    assert [c.code for c in ordered] == [
        "TOPTICKET",
        "HIGHLIVE",
        "MIDGEM1",
        "LOWCRED1",
        "UNKNEW",
        "UNKOLD",
    ]


def test_score_reward_value_nte_currencies() -> None:
    solid_dice = score_reward_value("Solid Dice x1")
    fabricated_dice = score_reward_value("Fabricated Dice ×1")
    annulith_50 = score_reward_value("Annulith ×50, Rising Hunter Guide ×5")
    annulith_30_fons = score_reward_value("30 Annulith, 20,000 Fons")
    cosmetic = score_reward_value("Witch's Blessing Avatar Frame ×1")

    assert solid_dice > fabricated_dice > annulith_50 > annulith_30_fons > cosmetic == 0.0
    assert score_reward_value("环石×300") == score_reward_value("原石×300")
