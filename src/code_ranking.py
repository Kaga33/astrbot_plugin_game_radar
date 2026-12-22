from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, TypeVar

T = TypeVar("T")

_HISTORICAL_MARKERS: tuple[str, ...] = ("[往期]", "【往期】")

# ---------------------------------------------------------------------------
# 奖励价值评分规则（Normalized Pull-Equivalent Scoring，1 抽 = 1000.0 分）
#
# 设计目标：
# 1. 同游戏内与跨 10 款二游的常见奖励处于同一可比尺度，高价值抽卡资源永远排在
#    普通养成材料与海量基础货币之前；
# 2. 按「关键词长度降序 + 区间掩码」匹配文本，防止长词（如 "10-Recruitment Ticket"、
#    "高级招募券"、"Stellar Jade"）被短词（如 "Ticket"、"招募券"）重复计分；
# 3. 同一档位内按：奖励总分降序 -> 首次收录时间最新优先 -> 国服优先 -> 字典序兜底。
#
# 档位权重（每单位分值）：
# - T1 抽卡券类：
#   - 十连抽卡券（十连券 / 10连寻访凭证 / 10-Recruitment Ticket）：10000.0 / 张
#   - 限定/高级单抽券（纠缠之缘、星轨专票、加密母带、浮金波纹、铸潮波纹、
#     活动角色研发券、狙击武器研发券、高级招募券、特许寻访凭证、质实骰子等）：1050.0 / 张
#   - 常驻/通用单抽券（相遇之缘、星轨通票、原装母带、唤声涡纹、普通招募券、
#     基准角色研发券、寻访凭证、捏造骰子/Fabricated Dice、抽卡券等）：950.0 / 张
# - T2 核心抽卡货币（按各游戏单抽消耗折算 1 抽 ≈ 1000 分）：
#   - 原石 / Primogem、星琼 / Stellar Jade、菲林 / Polychrome、星声 / Astrite、
#     环石 / Annulith：1000 / 160 = 6.25 / 个
#   - 青辉石 / Pyroxene：1000 / 120 ≈ 8.3333 / 个
#   - 黑卡 / Black Card：1000 / 250 = 4.0 / 个
#   - 珠宝 / Jewel / Gem / Gems：1000 / 300 ≈ 3.3333 / 个
#   - 合成玉 / Orundum：1000 / 600 ≈ 1.6667 / 个
#   - 至纯源石 / 源石 / Originite Prime：300.0 / 个（高稀有硬通货，约合 0.3 抽）
#   - 嵌晶玉 / Oroberyl：1000 / 500 = 2.0 / 个
# - T3 稀有养成 / 体力道具 / 模具 / 时长盒：
#   - 智识之冕、自塑尘脂、命运的足迹、SSR模具、High-Quality Mold、模组数据块等：250.0 / 个
#   - 结晶溶剂、脆弱树脂、燃料、以太电池、理智顶液等体力道具：120.0 / 个
#   - Core Dust / 核心尘埃：支持 NIKKE 时长盒（如 "2H Core Dust" 按 数量×小时×30），
#     普通按 20.0 / 个（上限 400.0）
#   - 成长套装 / Growth Set / 技能手册 / 装备箱 / 素材箱等：40.0 / 个（上限 300.0）
#   - 战斗数据盒 / Battle Data Set：支持时长盒（数量×小时×15），普通按 15.0 / 个（上限 240.0）
# - T4 常规养成与基础货币（设置单项封顶上限，杜绝 100000 摩拉反超 1 抽）：
#   - 经验书 / 矿石 / 作战记录 / 武器经验 / 猎人指南等：2.0 / 个（单项上限 120.0）
#   - 摩拉 / 信用点 / 丁尼 / 贝币 / 龙门币 / Credit / 折金票 / 方斯等：0.001 / 个（上限 50.0）
# - T5 无法解析或无描述（如 ""、"详见公告"）：返回 0.0，走时间与区服兜底。
# ---------------------------------------------------------------------------

_REWARD_RULES: tuple[tuple[str, float, float | None, bool], ...] = (
    # --- T1: 抽卡券 ---
    ("10-recruitment ticket", 10000.0, None, False),
    ("10连寻访凭证", 10000.0, None, False),
    ("十连寻访凭证", 10000.0, None, False),
    ("十连抽卡券", 10000.0, None, False),
    ("十连券", 10000.0, None, False),
    ("star rail special pass", 1050.0, None, False),
    ("encrypted master tape", 1050.0, None, False),
    ("advanced recruit voucher", 1050.0, None, False),
    ("special recruit voucher", 1050.0, None, False),
    ("intertwined fate", 1050.0, None, False),
    ("headhunting permit", 1050.0, None, False),
    ("forging tide", 1050.0, None, False),
    ("radiant tide", 1050.0, None, False),
    ("活动角色研发券", 1050.0, None, False),
    ("狙击武器研发券", 1050.0, None, False),
    ("特许寻访凭证", 1050.0, None, False),
    ("高级招募券", 1050.0, None, False),
    ("纠缠之缘", 1050.0, None, False),
    ("星轨专票", 1050.0, None, False),
    ("加密母带", 1050.0, None, False),
    ("浮金波纹", 1050.0, None, False),
    ("铸潮波纹", 1050.0, None, False),
    ("寻访凭证", 1050.0, None, False),
    ("solid dice", 1050.0, None, False),
    ("质实骰子", 1050.0, None, False),
    ("三重钥匙", 1050.0, None, False),
    ("密钥钥匙", 1050.0, None, False),
    ("ordinary recruit voucher", 950.0, None, False),
    ("standard recruit voucher", 950.0, None, False),
    ("recruitment ticket", 950.0, None, False),
    ("recruit voucher", 950.0, None, False),
    ("star rail pass", 950.0, None, False),
    ("acquaint fate", 950.0, None, False),
    ("lustrous tide", 950.0, None, False),
    ("master tape", 950.0, None, False),
    ("基准角色研发券", 950.0, None, False),
    ("普通招募券", 950.0, None, False),
    ("相遇之缘", 950.0, None, False),
    ("星轨通票", 950.0, None, False),
    ("原装母带", 950.0, None, False),
    ("唤声涡纹", 950.0, None, False),
    ("fabricated dice", 950.0, None, False),
    ("捏造骰子", 950.0, None, False),
    ("虚构骰子", 950.0, None, False),
    ("编织骰子", 950.0, None, False),
    ("特製骰子", 950.0, None, False),
    ("特制骰子", 950.0, None, False),
    ("研发券", 950.0, None, False),
    ("招募券", 950.0, None, False),
    ("抽卡券", 950.0, None, False),
    ("抽奖券", 950.0, None, False),
    # --- T2: 核心抽卡货币 ---
    ("originite prime", 300.0, None, False),
    ("至纯源石", 300.0, None, False),
    ("stellar jade", 1000.0 / 160.0, None, False),
    ("polychrome", 1000.0 / 160.0, None, False),
    ("primogem", 1000.0 / 160.0, None, False),
    ("astrite", 1000.0 / 160.0, None, False),
    ("annulith", 1000.0 / 160.0, None, False),
    ("pyroxene", 1000.0 / 120.0, None, False),
    ("black card", 1000.0 / 250.0, None, False),
    ("orundum", 1000.0 / 600.0, None, False),
    ("oroberyl", 2.0, None, False),
    ("jewels", 1000.0 / 300.0, None, False),
    ("jewel", 1000.0 / 300.0, None, False),
    ("gems", 1000.0 / 300.0, None, False),
    ("gem", 1000.0 / 300.0, None, False),
    ("青辉石", 1000.0 / 120.0, None, False),
    ("合成玉", 1000.0 / 600.0, None, False),
    ("嵌晶玉", 2.0, None, False),
    ("原石", 1000.0 / 160.0, None, False),
    ("星琼", 1000.0 / 160.0, None, False),
    ("菲林", 1000.0 / 160.0, None, False),
    ("星声", 1000.0 / 160.0, None, False),
    ("环石", 1000.0 / 160.0, None, False),
    ("异晶", 1000.0 / 160.0, None, False),
    ("黑卡", 1000.0 / 250.0, None, False),
    ("珠宝", 1000.0 / 300.0, None, False),
    ("源石", 300.0, None, False),
    # --- T3: 稀有养成 / 体力 / 模具 / 时长盒 ---
    ("high-quality mold", 250.0, None, False),
    ("mid-quality mold", 120.0, None, False),
    ("crown of insight", 250.0, None, False),
    ("tracks of destiny", 250.0, None, False),
    ("self-modeling resin", 250.0, None, False),
    ("智识之冕", 250.0, None, False),
    ("命运的足迹", 250.0, None, False),
    ("自塑尘脂", 250.0, None, False),
    ("模组数据块", 250.0, None, False),
    ("ssr模具", 250.0, None, False),
    ("自选箱", 250.0, None, False),
    ("自选礼盒", 250.0, None, False),
    ("ether battery", 120.0, None, False),
    ("crystal solvent", 120.0, None, False),
    ("fragile resin", 120.0, None, False),
    ("crystallized solvent", 120.0, None, False),
    ("结晶溶剂", 120.0, None, False),
    ("脆弱树脂", 120.0, None, False),
    ("以太电池", 120.0, None, False),
    ("理智顶液", 120.0, None, False),
    ("理智药", 120.0, None, False),
    ("燃料", 120.0, None, False),
    ("core dust", 20.0, 400.0, True),
    ("核心尘埃", 20.0, 400.0, True),
    ("ultra boost module", 40.0, 300.0, False),
    ("growth set", 40.0, 300.0, False),
    ("skill manual", 40.0, 300.0, False),
    ("burst manual", 40.0, 300.0, False),
    ("成长套装", 40.0, 300.0, False),
    ("技能手册", 40.0, 300.0, False),
    ("装备箱", 40.0, 300.0, False),
    ("素材箱", 40.0, 300.0, False),
    ("battle data set", 15.0, 240.0, True),
    ("战斗数据盒", 15.0, 240.0, True),
    # --- T4: 常规养成与基础货币 ---
    ("hero's wit", 2.0, 120.0, False),
    ("traveler's guide", 2.0, 120.0, False),
    ("资深调查员记录", 2.0, 120.0, False),
    ("高级共鸣促剂", 2.0, 120.0, False),
    ("大英雄的经验", 2.0, 120.0, False),
    ("精锻用魔矿", 2.0, 120.0, False),
    ("音擎能源模块", 2.0, 120.0, False),
    ("漫游指南", 2.0, 120.0, False),
    ("作战记录", 2.0, 120.0, False),
    ("经验书", 2.0, 120.0, False),
    ("elite hunter guides", 2.0, 120.0, False),
    ("elite hunter guide", 2.0, 120.0, False),
    ("senior hunter guides", 2.0, 120.0, False),
    ("senior hunter guide", 2.0, 120.0, False),
    ("rising hunter guides", 2.0, 120.0, False),
    ("rising hunter guide", 2.0, 120.0, False),
    ("hunter guides", 2.0, 120.0, False),
    ("hunter guide", 2.0, 120.0, False),
    ("高级猎人指南", 2.0, 120.0, False),
    ("猎人进阶指南", 2.0, 120.0, False),
    ("猎人指南", 2.0, 120.0, False),
    ("shell credit", 0.001, 50.0, False),
    ("credits", 0.001, 50.0, False),
    ("credit", 0.001, 50.0, False),
    ("denny", 0.001, 50.0, False),
    ("mora", 0.001, 50.0, False),
    ("lmd", 0.001, 50.0, False),
    ("信用点", 0.001, 50.0, False),
    ("龙门币", 0.001, 50.0, False),
    ("折金票", 0.001, 50.0, False),
    ("摩拉", 0.001, 50.0, False),
    ("丁尼", 0.001, 50.0, False),
    ("贝币", 0.001, 50.0, False),
    ("螺母", 0.001, 50.0, False),
    ("beetle coins", 0.001, 50.0, False),
    ("beetle coin", 0.001, 50.0, False),
    ("fons", 0.001, 50.0, False),
    ("方斯", 0.001, 50.0, False),
    ("甲虫币", 0.001, 50.0, False),
)

_REGULAR_PLURALS = {
    "primogem", "polychrome", "stellar jade", "astrite", "pyroxene", "black card",
    "ordinary recruit voucher", "standard recruit voucher", "advanced recruit voucher",
    "special recruit voucher", "recruit voucher", "recruitment ticket", "10-recruitment ticket",
    "intertwined fate", "acquaint fate", "encrypted master tape", "master tape",
    "headhunting permit", "forging tide", "radiant tide", "lustrous tide", "shell credit",
}


def _reward_pattern(keyword: str) -> re.Pattern[str]:
    name = re.escape(keyword)
    if keyword.isascii():
        if keyword in _REGULAR_PLURALS:
            name += "s?"
        elif keyword.endswith(" pass"):
            name += "(?:es)?"
        name = rf"(?<![a-z0-9]){name}(?![a-z0-9])"
    return re.compile(name, re.IGNORECASE)


_SORTED_REWARD_RULES: tuple[tuple[str, float, float | None, bool, re.Pattern[str]], ...] = tuple(
    (
        kw,
        weight,
        cap,
        supports_hours,
        _reward_pattern(kw),
    )
    for kw, weight, cap, supports_hours in sorted(
        _REWARD_RULES, key=lambda item: len(item[0]), reverse=True
    )
)

_AFTER_QTY_RE = re.compile(
    r"^\s*(?:[×*xX]\s*)?(\d+(?:,\d{3})*(?:\.\d+)?)\s*(万|千|[kK])?(?!\s*[hH]\b)"
)
_BEFORE_QTY_RE = re.compile(
    r"(?:^|[,，、/|+\s\(（])(?:(\d+(?:,\d{3})*(?:\.\d+)?)\s*(万|千|[kK])?\s*(?:[×*xX]\s*)?)?$"
)
_HOURS_BEFORE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*[hH](?:our|rs?)?\s*$")
_HOURS_AFTER_RE = re.compile(r"^\s*(?:\(\s*)?(\d+(?:\.\d+)?)\s*[hH](?:our|rs?)?\s*\)?")
_BOX_COUNT_BEFORE_HOURS_RE = re.compile(
    r"(?:^|[,，、/|+\s\(（])(\d+(?:,\d{3})*(?:\.\d+)?)\s*(?:[×*xX])\s*\d+(?:\.\d+)?\s*[hH]\s*$"
)
_SEGMENT_SPLIT_RE = re.compile(r"[,，、/+;\n]+")
_GROUPED_NUMBER_RE = re.compile(r"(?<!\d)\d{1,3}(?:,\d{3})+(?!\d)")


def get_code_field(obj: Any, name: str, default: Any = None) -> Any:
    """Read an attribute or mapping field safely (duck-typed for RedeemCode and dicts)."""
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def is_historical_code(code_obj: Any) -> bool:
    """Return True if the redeem code is marked as historical ('[往期]' / '往期')."""
    tags = get_code_field(code_obj, "tags", ()) or ()
    for tag in tags:
        if "往期" in str(tag):
            return True
    for field in ("source_title", "channel"):
        val = str(get_code_field(code_obj, field, "") or "")
        if any(marker in val for marker in _HISTORICAL_MARKERS):
            return True
    return False


def is_valid_active_code(code_obj: Any) -> bool:
    """Return True iff code status is active and not marked as historical ('往期')."""
    status = str(get_code_field(code_obj, "status", "") or "").strip().lower()
    if status != "active":
        return False
    return not is_historical_code(code_obj)


def _parse_number(num_str: str, unit: str | None) -> float:
    val = float(num_str.replace(",", ""))
    if unit:
        u = unit.lower()
        if u == "万":
            val *= 10000.0
        elif u in {"千", "k"}:
            val *= 1000.0
    return val


def _extract_quantity(segment: str, start: int, end: int, *, supports_hours: bool) -> float:
    after = segment[end:]
    before = segment[:start]

    hours = 1.0
    box_count: float | None = None
    if supports_hours:
        m_box = _BOX_COUNT_BEFORE_HOURS_RE.search(before)
        if m_box:
            box_count = float(m_box.group(1).replace(",", ""))
        m_hb = _HOURS_BEFORE_RE.search(before)
        if m_hb:
            hours = float(m_hb.group(1))
        else:
            m_ha = _HOURS_AFTER_RE.match(after)
            if m_ha:
                hours = float(m_ha.group(1))
                after = after[m_ha.end() :]

    m_after = _AFTER_QTY_RE.match(after)
    if m_after:
        qty = _parse_number(m_after.group(1), m_after.group(2))
        return qty * (hours * 1.5 if supports_hours and hours > 1.0 else hours)

    if box_count is not None:
        return box_count * (hours * 1.5 if hours > 1.0 else hours)

    m_before = _BEFORE_QTY_RE.search(before)
    if m_before and m_before.group(1):
        qty = _parse_number(m_before.group(1), m_before.group(2))
        return qty * (hours * 1.5 if supports_hours and hours > 1.0 else hours)

    return hours * 1.5 if supports_hours and hours > 1.0 else hours


def score_reward_value(rewards: str) -> float:
    """Score a redeem code reward description in normalized pull-equivalent points."""
    raw = (rewards or "").strip()
    if not raw:
        return 0.0

    raw = _GROUPED_NUMBER_RE.sub(lambda match: match[0].replace(",", ""), raw)
    raw = raw.replace("’", "'")
    total = 0.0
    for segment in _SEGMENT_SPLIT_RE.split(raw):
        seg = segment.strip()
        if not seg:
            continue
        occupied: list[tuple[int, int]] = []
        for _, weight, cap, supports_hours, pattern in _SORTED_REWARD_RULES:
            for match in pattern.finditer(seg):
                start, end = match.span()
                if any(not (end <= o_start or start >= o_end) for o_start, o_end in occupied):
                    continue
                occupied.append((start, end))
                qty = _extract_quantity(seg, start, end, supports_hours=supports_hours)
                pts = qty * weight
                if cap is not None:
                    pts = min(pts, cap)
                total += pts
    return round(total, 4)


def _first_seen_timestamp(code_obj: Any) -> float:
    raw = get_code_field(code_obj, "first_seen_at", None)
    if isinstance(raw, datetime):
        return raw.timestamp()
    if isinstance(raw, str) and raw.strip():
        try:
            return datetime.fromisoformat(raw.strip()).timestamp()
        except ValueError:
            return 0.0
    return 0.0


def sort_codes_by_reward_value(codes: Sequence[T]) -> list[T]:
    """Sort codes descending by reward value, then newest/cn/code as fallback."""
    return sorted(
        codes,
        key=lambda c: (
            -score_reward_value(str(get_code_field(c, "rewards", "") or "")),
            -_first_seen_timestamp(c),
            0 if str(get_code_field(c, "server", "cn") or "cn") == "cn" else 1,
            str(get_code_field(c, "code", "") or ""),
        ),
    )


def filter_and_sort_codes(
    codes: Sequence[T],
    *,
    include_expired: bool = False,
    server: str | None = None,
) -> list[T]:
    """Filter out expired and '[往期]' codes (unless include_expired) and sort by reward value."""
    filtered: list[T] = []
    for item in codes:
        if server is not None and str(get_code_field(item, "server", "cn") or "cn") != server:
            continue
        if include_expired:
            filtered.append(item)
        elif is_valid_active_code(item):
            filtered.append(item)
    return sort_codes_by_reward_value(filtered)
