"""Read-only checks for maintainers. The guide does not modify or renew any entry."""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from urllib.parse import urlsplit

from .adapters._web_utils import (
    _PT_MODIFIED,
    parse_iso_to_cn,
    parse_pockettactics_codes,
    request_text,
)
from .code_ranking import is_valid_active_code
from .http_client import build_client
from .models import ManualCode, ManualOverride, RadarData, RedeemCode, is_legacy_ascii_code

GUIDE = "https://www.pockettactics.com/genshin-impact/codes"


def past_deadlines(manual: ManualOverride, now: datetime) -> list[ManualCode]:
    """Only sourced past issues can explain a missing code. Never infer current validity."""
    return [
        item for item in manual.codes
        if item.expire_at and item.expire_at <= now and item.source_url.startswith("https://")
    ]


def _visible(row: RedeemCode, now: datetime) -> bool:
    return (
        row.server == "global" and is_valid_active_code(row)
        and (row.expire_at is None or row.expire_at > now)
    )


def source_summary(data: RadarData, now: datetime) -> str:
    """Measure display links only. Never expose a configured host, query or URL."""
    count = total = 0
    for game in data.games.values():
        for row in game.codes:
            if not _visible(row, now):
                continue
            total += 1
            try:
                host = urlsplit(row.source_url).hostname
            except ValueError:
                continue
            if host in {"prydwen.gg", "www.prydwen.gg"}:
                count += 1
    return f"国际服可见码中 {count}/{total} 条展示链接指向 Prydwen" if total else ""


def compare_guide(data: RadarData, manual: ManualOverride, page: str, now: datetime) -> str:
    stamp = _PT_MODIFIED.search(page)
    updated = parse_iso_to_cn(stamp[1]) if stamp else None
    title = re.search(r"<title[^>]*>\s*Genshin Impact codes\b", page, re.I)
    if not title or updated is None or not now - timedelta(days=30) <= updated <= now:
        raise ValueError("核对页的标题或更新时间不可靠")
    listed = {
        item[0] for item in parse_pockettactics_codes(page, now=now)
        if is_legacy_ascii_code(item[0])
    }
    game = data.games["genshin"]
    visible = {c.code for c in game.codes if _visible(c, now)}
    remaining = listed - visible
    excluded = set(manual.suppress_codes) | set(manual.hold_undated)
    held = {
        c for c in remaining
        if {c, f"GLOBAL:{c}", f"GENSHIN:GLOBAL:{c}"} & excluded
    }
    past = {
        c.code: c.expire_at for c in past_deadlines(manual, now)
        if c.game_id == "genshin" and c.server == "global" and c.code in remaining - held
    }
    historical = (
        {c.code for c in game.codes if c.server == "global"} | past.keys()
    ) & (remaining - held)
    review = sorted(remaining - held - historical)
    lines = [
        f"原神国际服 · 快照 {data.content_time:%Y-%m-%d %H:%M} · 北京时间",
        f"Pocket Tactics 页面更新时间 {updated:%Y-%m-%d %H:%M}",
        f"快照可见 {len(visible)} 条，独立清单 {len(listed)} 条，重合 {len(listed & visible)} 条",
        f"仅快照可见 {len(visible - listed)} 条。独立清单新增候选中，"
        f"规则已拦截 {len(held)} 条，历史或未展示 {len(historical)} 条。",
        *(f"往期截止 {past[c]:%Y-%m-%d %H:%M} · {c}" for c in sorted(past)[:20]),
        f"待人工核对 {len(review)} 条" + (f" · {'、'.join(review[:20])}" if review else ""),
        "只核对公开清单。缺项不代表失效，候选未经试兑，未修改快照或推送。",
    ]
    return "\n".join(lines)


async def audit_genshin(data: RadarData, manual: ManualOverride, now: datetime) -> str:
    if "genshin" not in data.games:
        raise ValueError("快照缺少原神数据")
    async with build_client() as client:
        page = await request_text(client, "GET", GUIDE, max_retries=0)
    return compare_guide(data, manual, page, now)
