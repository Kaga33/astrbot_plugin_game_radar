"""Read only the international clients' version maintenance notices."""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from html import unescape

import httpx

from ..extractors import extract_duration_hours, extract_version, html_to_text, parse_cn_datetime
from ..http_client import request_json
from ..models import MaintenanceInfo
from .base import compute_maintenance_status

# Fixed international feeds. The corresponding getAnnList timezone is 8 for
# these regions. Only the client's t_gl tags or an explicit UTC+8 are accepted.
_FEEDS = {
    "genshin": ("sg-hk4e-api", "hk4e", "os_asia", "原石", "genshin.hoyoverse.com/en/news"),
    "hsr": ("sg-hkrpg-api", "hkrpg", "prod_official_asia", "星琼", "hsr.hoyoverse.com/en-us/news"),
    "zzz": ("sg-announcement-api", "nap", "prod_gf_jp", "菲林", "zenless.hoyoverse.com/en-us/news"),
}
_DATE = r"\d{4}/\d{1,2}/\d{1,2} \d{1,2}:\d{2}(?::\d{2})?"
_SCHEDULE = re.compile(
    r"(?:^|\n)[〓■【▌]?\s*(?:版本)?(?:更新开始|更新维护|更新|维护)时间[〓】:]*\s*"
    rf'(?:<t class="t_gl"(?: contenteditable="false")?>({_DATE})</t>|'
    rf"({_DATE})\s*\(UTC\+8\))"
    r"\s*(?:开始)?[,\s]*预计(?:需要)?\s*\d+(?:\.\d+)?\s*个?小时"
    r"(?:完成|结束)?[。.!]?(?=\n|$)(?!\s*(?:\d+|半)\s*(?:分钟|小时))",
)
_EXCLUDED = re.compile(
    r"国服|中国大陆|[美欧亚台日韩]服|云游戏|云原神|《云|云[·•・]|"
    r"(?:不|无|无须|无需|不需要)\s*(?:停(?:服|机)|关闭服务器)|不停止服务|"
    r"不影响(?:正常)?(?:登录|游玩)|热更|热修复|延期|延长|延迟|取消|撤回|撤销|作废"
)
_STRUCK = re.compile(
    r"""<\s*(?:s|strike|del)\b|text-decoration(?:-line)?\s*:[^;"'<>]*\bline-through\b""",
    re.I,
)


def _window(game_id: str, title: str, body: str, now: datetime) -> MaintenanceInfo | None:
    # Patch notes can mention unrelated extensions or other client platforms.
    header = re.split(r"更新方式|本次更新内容|版本全新内容", body, maxsplit=1)[0]
    # html_to_text strips the markup that distinguishes a withdrawn schedule.
    if _STRUCK.search(unescape(header)):
        return None
    text = html_to_text(header)[:1800]
    version = extract_version(title)
    if not version or _EXCLUDED.search(title) or _EXCLUDED.search(text):
        return None
    if not re.search(r"更新(?:公告|说明|维护预告|通知)", title):
        return None
    # A patch note also contains pre-install, claim and version-end dates.
    # Keep only a complete schedule and the matching downtime compensation.
    schedules = list(_SCHEDULE.finditer(text))
    *_, currency, site = _FEEDS[game_id]
    reward = re.search(
        rf"(?:^|\n)[•·\-]?\s*停服更新补偿\s*(?:补偿内容)?\s*:\s*"
        rf"({currency}\s*[*×]\s*\d+)(?![\d.])", text,
    )
    if len(schedules) != 1 or not reward:
        return None
    schedule = schedules[0]
    start = parse_cn_datetime(schedule[1] or schedule[2], now)
    hours = extract_duration_hours(schedule[0])
    if not start or not hours or hours > 24:
        return None
    if not now - timedelta(days=60) <= start <= now + timedelta(days=14):
        return None
    end = start + timedelta(hours=hours)
    return MaintenanceInfo(
        game_id=game_id, server="global", version=version, title=title,
        start_time=start, end_time=end, compensation=reward[1],
        status=compute_maintenance_status(now, start, end),
        source_url=f"https://{site}", updated_at=now,
    )


async def maintenance(
    client: httpx.AsyncClient, game_id: str, now: datetime,
) -> list[MaintenanceInfo]:
    host, game, region, _, _ = _FEEDS[game_id]
    biz = f"{game}_global"
    response = await request_json(
        client, "GET", f"https://{host}.hoyoverse.com/common/{biz}/announcement/api/getAnnContent",
        params={
            "game": game, "game_biz": biz, "lang": "zh-cn", "bundle_id": biz, "platform": "pc",
            "region": region, "level": "60", "uid": "0",
        },
        max_retries=0, follow_redirects=False,
    )
    data = response.get("data") if isinstance(response, dict) else None
    rows = data.get("list") if isinstance(data, dict) else None
    if not isinstance(rows, list) or not rows or response.get("retcode") != 0:
        raise ValueError("国际服公告没有返回可核实的列表")
    valid = False
    windows = []
    for row in rows:
        if (
            not isinstance(row, dict) or row.get("lang") != "zh-cn"
            or not str(row.get("ann_id", "")).isdigit()
            or not isinstance(row.get("content"), str) or not isinstance(row.get("title"), str)
        ):
            continue
        title = html_to_text(row["title"])
        if not title or not row["content"].strip():
            continue
        valid = True
        if "更新" in title and "版本" in title and not _STRUCK.search(unescape(row["title"])):
            if info := _window(game_id, title, row["content"], now):
                windows.append(info)
    if not valid:
        raise ValueError("国际服公告条目结构异常")
    return windows
