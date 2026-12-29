"""Mainland tables for the HoYoverse source audit and timed program fallback."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from typing import NamedTuple
from urllib.parse import unquote

import httpx

from ..config import CN_TZ
from ..extractors import html_to_text
from ._miyolive import is_revealed
from ._web_utils import is_single_use_code_line, is_valid_promo_code, parse_iso_to_cn, request_text

URLS = {
    "hsr": "https://wiki.biligame.com/sr/兑换码",
    "zzz": "https://wiki.biligame.com/zzz/兑换码",
}
_METADATA = re.compile(r'<script\b[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', re.S)
_HEADINGS = re.compile(r"<h([23])\b[^>]*>(.*?)</h\1>", re.S)
_TABLE = re.compile(r'<table\b[^>]*class="wikitable"[^>]*>(.*?)</table>', re.S)
_ROW = re.compile(r"<tr\b[^>]*>(.*?)</tr>", re.S)


class Row(NamedTuple):
    code: str
    source: str
    rewards: str
    region: str
    expiry: datetime | None


class Listing(NamedTuple):
    updated: datetime
    rows: list[Row]


def _mainland_table(page: str) -> str:
    section = ""
    tables = []
    parts = _HEADINGS.split(page)
    for i in range(1, len(parts), 3):
        level, title, content = parts[i:i+3]
        if level == "2":
            section = html_to_text(title)
        elif section == "可使用" and html_to_text(title) == "国服":
            tables.extend(_TABLE.findall(content))
    if len(tables) != 1 or re.search(r"\b(?:row|col)span\b", tables[0], re.I):
        raise ValueError("BWIKI 国服表格不完整")
    return tables[0]


def parse_listing(page: str, game: str, now: datetime) -> Listing:
    metadata = _METADATA.search(page)
    info = json.loads(metadata[1]) if metadata else None
    if (
        not isinstance(info, dict) or info.get("@type") != "article"
        or info.get("mainEntityOfPage") != "兑换码"
        or unquote(str(info.get("url"))) != URLS[game]
    ):
        raise ValueError("BWIKI 游戏或页面不匹配")
    updated = parse_iso_to_cn(str(info.get("dateModified") or ""))
    if not updated or updated > now:
        raise ValueError("BWIKI 修订时间异常")
    table = _mainland_table(page)
    rows = _ROW.findall(table)
    if not rows or table.count("<tr") != len(rows):
        raise ValueError("BWIKI 表格行缺失")
    headers = [html_to_text(s) for s in re.findall(r"<th\b[^>]*>(.*?)</th>", rows[0], re.S)]
    expected = ["兑换码", "来源", "奖励", "区服", "有效期"]
    if headers not in (expected, [*expected, "备注"]):
        raise ValueError("BWIKI 兑换码表头不匹配")
    found: dict[str, Row] = {}
    for row in rows[1:]:
        fields = [html_to_text(s) for s in re.findall(r"<td\b[^>]*>(.*?)</td>", row, re.S)]
        if len(fields) != len(headers):
            raise ValueError("BWIKI 兑换码字段缺失")
        token, source, reward, region, date, *notes = fields
        code = token.upper()
        if (
            region not in ("国服", "通用") or not is_valid_promo_code(code)
            or not reward or any(notes) or is_single_use_code_line(" ".join(fields))
            or re.search(r"限量|待核实|专属|国际服|单次|回归|抽奖|先到先得", " ".join(fields))
        ):
            continue
        expiry = None
        if date not in ("暂无", "永久有效"):
            try:
                expiry = datetime.strptime(date, "%Y/%m/%d %H:%M:%S").replace(tzinfo=CN_TZ)
            except ValueError:
                continue
        item = Row(code, source, reward, region, expiry)
        if found.setdefault(code, item) != item:
            raise ValueError("BWIKI 同码信息冲突")
    return Listing(updated, list(found.values()))


async def load(client: httpx.AsyncClient, game: str, now: datetime) -> Listing:
    page = await request_text(client, "GET", URLS[game], max_retries=0)
    return parse_listing(page, game, now)


async def zzz_preview(
    client: httpx.AsyncClient, now: datetime, version: str, deadline: datetime,
) -> list[tuple[str, str, datetime]]:
    """A wiki edit can never establish a deadline or renew an undated code."""
    listing = await load(client, "zzz", now)
    if now - listing.updated >= timedelta(days=4) or deadline <= now:
        return []
    return [
        (row.code, row.rewards, deadline) for row in listing.rows
        if row.region == "国服" and row.source == f"{version}前瞻" and is_revealed(row.code)
        and row.expiry == deadline and re.search(r"菲林\s*[×*]\s*[1-9]\d*", row.rewards)
    ]
