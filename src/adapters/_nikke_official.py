"""Public English NOTICE feed used by the NIKKE website."""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from ..config import CN_TZ
from ..http_client import format_http_error, is_http_status, request_json
from ..logger import logger
from ..models import MaintenanceInfo
from ._maintenance import build_english_maintenance
from ._web_utils import _MONTH_MAP, strip_style_script_html

_API = "https://na-community.playerinfinite.com/api/gpts.information_feeds_svr.InformationFeedsSvr/"
LIST = _API + "GetContentByLabel"
DETAIL = _API + "GetContentInfoById"
ARTICLE = "https://nikke-en.com/newsdetail.html?content_id="
_HEADERS = {"X-GameId": "16", "X-AreaId": "na", "X-Source": "pc_web", "X-Language": "en"}
_KST = timezone(timedelta(hours=9))
_TITLE = re.compile(
    r"^(?:Update on [A-Za-z]+ \d{1,2}(?:, 20\d{2})?|(?:Scheduled |Emergency |Server )?"
    r"Maintenance(?: Notice| on .+)?)$", re.I,
)
_FINISHED = re.compile(
    r"\b(?:maintenance (?:is over|has (?:been )?(?:ended|completed))|"
    r"(?:server|game) has reopened)\b", re.I,
)
_DATE = r"[A-Za-z]{3,9}\.?\s+\d{1,2},\s*20\d\d"
_CLOCK = r"\d{1,2}:\d\d(?::\d\d)?"
_TIMES = rf"{_CLOCK}\s*(?:[-–—~]|to)\s*{_CLOCK}"
_SCHEDULE = re.compile(
    r"\b(?:expected |scheduled |server )?maintenance (?:duration|period|time|schedule)\s*[:：]\s*"
    rf"(?:(?P<date>{_DATE})\s*,?\s+(?P<times>{_TIMES})"
    rf"|(?P<first>{_TIMES})\s*,\s*(?P<last>{_DATE}))"
    r"\s*\(\s*(?:UTC\s*\+\s*0?9(?::00)?|KST|JST)\s*\)", re.I,
)


def parse_notice(
    title: str, content_id: str, content: str, published: datetime, now: datetime,
) -> MaintenanceInfo | None:
    # Publishers replace the planned window with a reopening message. Event,
    # compensation and recruitment deadlines farther down are not downtime.
    text = " ".join(strip_style_script_html(content).split())
    header = re.split(r"\bMajor Updates?\s*:", text[:2500], maxsplit=1, flags=re.I)[0]
    if _FINISHED.search(header):
        return None
    matches = list(_SCHEDULE.finditer(header))
    if len(matches) != 1:
        return None
    match = matches[0]
    date = match["date"] or match["last"]
    times = match["times"] or match["first"]
    info = build_english_maintenance(
        game_id="nikke", title=title, text=header, source_url=ARTICLE + content_id,
        now=now, default_tz=_KST, default_hours=4, published=published,
        schedule=f"{date}, {times} (UTC+9)",
    )
    if not info or not -timedelta(days=1) <= info.start_time - published <= timedelta(days=14):
        return None
    if titled := re.fullmatch(r"Update on ([A-Za-z]+) (\d{1,2})(?:, (20\d\d))?", title, re.I):
        day = info.start_time.astimezone(_KST)
        if (_MONTH_MAP.get(titled[1].lower()), int(titled[2])) != (day.month, day.day):
            return None
        if titled[3] and int(titled[3]) != day.year:
            return None
    return info


async def _read(client: httpx.AsyncClient, url: str, body: dict) -> dict:
    raw = await request_json(
        client, "POST", url, json=body, headers=_HEADERS, max_retries=0, follow_redirects=False,
    )
    if not isinstance(raw, dict) or raw.get("code") != 0 or not isinstance(raw.get("data"), dict):
        raise ValueError("NIKKE 英文官网响应异常")
    if raw["data"].get("result") != 0:
        raise ValueError("NIKKE 英文官网未返回公告")
    return raw["data"]


def _notice(row: Any) -> bool:
    return (
        isinstance(row, dict) and row.get("content_type") == 2
        and isinstance(row.get("primary_label_ids"), list) and 309 in row["primary_label_ids"]
        and isinstance(row.get("secondary_label_ids"), list) and 892 in row["secondary_label_ids"]
        and isinstance(row.get("content_id"), str)
        and bool(re.fullmatch("[a-f0-9]{36}", row["content_id"]))
        and isinstance(row.get("title"), str) and 0 < len(row["title"]) <= 160
        and bool(re.fullmatch("[0-9]{10}", str(row.get("pub_timestamp"))))
    )


async def fetch_notices(
    client: httpx.AsyncClient, now: datetime, note_issue: Callable[[str], None],
) -> list[MaintenanceInfo]:
    data = await _read(client, LIST, {
        "language": ["en"], "gameid": "16", "offset": 0, "get_num": 10,
        "primary_label_id": 309, "secondary_label_id": 892,
    })
    rows = data.get("info_content")
    if not isinstance(rows, list):
        raise ValueError("NIKKE 英文官网缺少公告列表")
    cutoff = (now - timedelta(days=30)).timestamp()
    current = {
        row["content_id"]: row for row in rows[:10]
        if _notice(row) and cutoff <= int(row["pub_timestamp"]) <= now.timestamp()
    }
    if not current:
        raise ValueError("NIKKE 英文官网没有可核对的近期公告")
    candidates = [
        row for row in current.values() if _TITLE.fullmatch(row["title"])
        and int(row["pub_timestamp"]) >= (now - timedelta(days=15)).timestamp()
    ]
    windows = []
    read = False
    for row in sorted(candidates, key=lambda r: -int(r["pub_timestamp"]))[:2]:
        try:
            detail = await _read(client, DETAIL, {"content_id": row["content_id"]})
            if (
                not _notice(detail) or detail.get("language") != "en"
                or any(row[k] != detail[k] for k in ("content_id", "title", "pub_timestamp"))
                or not isinstance(detail.get("content"), str) or not detail["content"].strip()
            ):
                raise ValueError("NIKKE 英文官网详情与列表不符")
            published = datetime.fromtimestamp(int(row["pub_timestamp"]), tz=CN_TZ)
            info = parse_notice(row["title"], row["content_id"], detail["content"], published, now)
            if info:
                windows.append(info)
            read = True
        except Exception as exc:
            note_issue("global/NIKKE-EN-detail")
            if is_http_status(exc, 403) or is_http_status(exc, 429):
                if not read:
                    raise
                logger.info("NIKKE 英文官网详情受限：%s", format_http_error(exc))
                break
            logger.debug("NIKKE 英文官网详情失败：%s", format_http_error(exc))
    if candidates and not read:
        raise ValueError("NIKKE 英文官网详情均读取失败")
    return windows
