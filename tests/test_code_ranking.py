from __future__ import annotations

from datetime import timedelta

import pytest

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


# Representative reward lines from the published data history, shipped corrections
# and adapter fixtures. Compare the score, independent of codes and expiry dates.
@pytest.mark.parametrize(
    ("cn", "en", "points"),
    [
        ("原石×40、摩拉×20000、大英雄的经验×3", "Primogem ×40, Mora ×20,000, Hero’s Wit ×3", 276),
        ("星琼×60、燃料×1", "Stellar Jade ×60, Fuel ×1", 495),
        ("菲林×20、丁尼×2222", "Polychrome ×20, Denny ×2,222", 127.222),
        ("星声×50、结晶溶剂×2", "50 Astrites, 2 Crystal Solvents", 552.5),
        ("黑卡×100、螺母×60000", "100 Black Cards and 60k Cogs", 450),
        ("珠宝×300、高级招募券×10", "300 Gems, ten Advanced Recruit Vouchers", 11500),
        ("青辉石×600", "Pyroxene x600", 5000),
        ("合成玉×600、龙门币×20000", "Orundum x600, 20,000 LMD", 1020),
        ("嵌晶玉×150、折金票×10000", "150 Oroberyls and 10k T-creds", 310),
        (
            "环石×100、新锐猎人攻略×5、浅色染剂×5、甲硬币×4000",
            "Annulith ×100, Rising Hunter Guide ×5, Light Dye ×5, Beetle Coin ×4,000",
            639,
        ),
        ("资深猎人攻略×5、甲硬币×6000", "5 Senior Hunter Guides, 6,000 Beetle Coins", 16),
        ("特级猎人攻略×2、甲硬币×12000", "2 Elite Hunter Guides, 12,000 Beetle Coins", 16),
        ("基准角色研发券*250", "250 Basic Construct R&D Tickets", 950),
        ("活动角色研发券×250", "250 Event Construct R&D Tickets", 1050),
        ("狙击武器研发券×250", "250 Target Weapon R&D Tickets", 1050),
        (
            "招募券×10,成长套组：1H×6,模组高级增强器×10,技能手册宝箱×5",
            "Growth Set x6 Recruit Voucher x10 Ultra Boost Module x10 Skill Manual Box x5",
            10240,
        ),
        (
            "高级招募券×10,成长套件：24H×1,指挥官自由使用卷×3,模组高级增强器×50",
            "Advanced Recruit Voucher x10 Growth Set: 24H x1 Darling for a Day x3 "
            "Ultra Boost Module x50",
            10840,
        ),
    ],
)
def test_bilingual_reward_values(cn, en, points):
    assert score_reward_value(cn) == score_reward_value(en) == points


@pytest.mark.parametrize(
    ("rewards", "points"),
    [
        ("500 Oroberyls", 1000),
        ("100 Annuliths", 625),
        ("30,000 Dennies", 30),
        ("2 Ether Batteries", 240),
        ("2 Fragile Resins", 240),
        ("2 High-Quality Molds", 500),
        ("2 Growth Sets, 3 Skill Manuals, 4 Burst Manuals", 360),
        ("2 Star Rail Passes, 3 Star Rail Special Passes", 5050),
        ("2 10-Recruitment Tickets", 20000),
        ("10连券×2", 20000),
        ("10连抽卡券×2", 20000),
        ("2张10连券 100星琼", 20625),
        ("100 basic construct R&D tickets and three memory enhancers", 380),
        ("研发券×250", 0),
        ("涂装研发券×250", 0),
        ("研发券×250、黑卡×100", 400),
        ("refuel primogemstone annulithium creditable", 0),
        ("Gems x300.", 1000),
        ("Gems 3.5th anniversary", 3.3333),
        ("Unknown x3 Fuel x2", 240),
        ("x300 Primogems", 1875),
        ("x300Primogems", 1875),
        ("300xPrimogems", 1875),
        ("x1,600Primogems", 10000),
        ("box300Primogems", 0),
        ("×300 原石", 1875),
        ("* 1,600 Primogems", 10000),
        ("X 2.5万 摩拉", 25),
        ("300x Primogems", 1875),
        ("100 Primogems 20,000 Mora", 645),
        ("100原石 2万摩拉", 645),
        ("2张星轨专票 100星琼", 2725),
        ("2 张 星轨专票 100 颗星琼", 2725),
        ("3瓶燃料 100星琼", 985),
        ("4本新锐猎人攻略 5,000枚甲硬币", 13),
        ("高级招募券×10, 600珠宝", 12500),
        ("摩拉×20,000", 20),
        ("Primogems ×1,600, 20,000 Mora", 10020),
        ("原石 ×100 摩拉 ×20000", 645),
        ("原石 ×100 摩拉", 625.001),
        ("Primogems ×100 20,000 Mora", 645),
        ("Primogems 100 Mora 20,000", 645),
        ("x100 Primogems ×20,000 Mora", 645),
        ("100 Primogems 2 Ether Batteries 20k Mora", 885),
        ("300 Gems 10-Recruitment Ticket x1", 11000),
        ("5x 2H Core Dust", 300),
        ("Core Dust (2H) ×5", 300),
        ("2H Core Dust Boxes ×5", 300),
        ("2H Battle Data Set Boxes ×5", 225),
        ("芯尘盒：2H×5", 300),
        ("2H Core Dust x3 20,000 Credits", 200),
        ("5x Core Dust 2H, 5x Battle Data Sets 2H", 525),
        ("Growth Set: 24H x1", 40),
        ("one 24-hour growth set", 40),
        ("1,000,000 Credits, 200 Growth Sets, 500 Hero’s Wit", 470),
    ],
)
def test_quantities_belong_to_one_reward_only(rewards, points):
    assert score_reward_value(rewards) == points
