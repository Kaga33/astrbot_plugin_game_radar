"""Separate panel freshness from individual rows for collection and read-only audits."""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import NamedTuple

from ..extractors import html_to_text
from ..models import is_valid_redeem_code
from ._web_utils import parse_iso_to_cn


class Panel(NamedTuple):
    verified: datetime
    listed: list[tuple[str, str, datetime | None]]
    expired: set[str]
    held: set[str]

    def fresh(self, now: datetime) -> bool:
        return timedelta(0) <= now - self.verified < timedelta(days=30)


def iter_cards(panel: str) -> Iterator[str]:
    """Bound each card to its own closing div, including nested reward blocks."""
    start = depth = 0
    for token in re.finditer(r"</?div\b[^>]*>", panel, re.I):
        if depth:
            depth += -1 if token[0].startswith("</") else 1
            if not depth:
                yield panel[start:token.start()]
        elif opening := re.match(r'<div\b[^>]*class="card code-row\b', token[0]):
            start = token.start() + opening.end()
            depth = 1
    if depth:
        raise ValueError("Gachage 码卡片内容不完整")


def inspect_panel(page: str, region: str, now: datetime) -> Panel:
    sections = re.findall(
        rf'<section\b[^>]*data-panel="{re.escape(region)}"[^>]*>(.*?)</section>', page, re.S
    )
    if len(sections) != 1:
        raise ValueError(f"Gachage {region}分区缺失或重复")
    checked = re.findall(r"最近核实[：:]\s*(\d{4}-\d{2}-\d{2})", html_to_text(sections[0]))
    verified = parse_iso_to_cn(checked[0]) if len(checked) == 1 else None
    if not verified or verified > now:
        raise ValueError(f"Gachage {region}清单检查日期缺失或异常")

    cards = list(iter_cards(sections[0]))
    if not cards:
        raise ValueError(f"Gachage {region}码清单缺失")
    results: list[tuple[str, str, datetime | None]] = []
    expired: set[str] = set()
    held: set[str] = set()
    seen: set[str] = set()
    for card in cards:
        row = re.match(
            r'([^"]*)"\s+data-code-row="([^"]+)"\s+data-expires(?:="([^"]*)")?>', card
        )
        rewards = re.search(r'<div class="rewards">(.*?)</div>', card, re.S)
        if not row or not rewards or not is_valid_redeem_code(row[2]):
            raise ValueError(f"Gachage {region}码字段缺失")
        code = row[2].strip().upper()
        if code in seen:
            raise ValueError(f"Gachage {region}存在重复码行")
        seen.add(code)
        expiry = parse_iso_to_cn(row[3])
        if row[3] and not expiry:
            raise ValueError(f"Gachage {region}码日期异常")
        if (
            "is-expired" in row[1].split()
            or re.search(r'class="[^"]*expired-tag"(?![^>]*\bhidden\b)', card)
            or (expiry and expiry <= now)
        ):
            expired.add(code)
            continue
        if re.search(r"unverified|待核实|仅限|限量|国际服专属", card):
            held.add(code)
            continue
        if expiry or re.search("长期码|全服通用", card):
            results.append((code, html_to_text(rewards[1]), expiry))
        else:
            held.add(code)
    return Panel(verified, results, expired, held)
