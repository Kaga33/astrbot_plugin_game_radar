"""Cross-check time-limited mainland previews against two public Star Rail lists."""

from __future__ import annotations

import re
from datetime import datetime, timedelta

import httpx

from ..config import CN_TZ
from ..http_client import request_json
from ._miyolive import is_revealed
from ._web_utils import is_single_use_code_line

MARCH = "https://raw.githubusercontent.com/moesnow/March7thAssistant/main/assets/config/redemption_codes.json"
COPILOT = "https://raw.githubusercontent.com/LmeSzinc/StarRailCopilot/master/dev_tools/exchange_code/codes.json"
SOURCE = "https://github.com/moesnow/March7thAssistant/blob/main/assets/config/redemption_codes.json"


class Disagreement(ValueError):
    """A conflicting batch must not reappear from a cached community result."""


def is_preview_code(raw: str) -> bool:
    """Known mainland batches use 12 alphanumerics or a Chinese phrase."""
    code = raw.upper()
    return (
        bool(re.fullmatch(r"[A-Za-z0-9]{12}|[\u4e00-\u9fff]{4,12}", raw))
        and (not raw.isascii() or any(ch.isdigit() for ch in raw))
        and is_revealed(code) and not is_single_use_code_line(code)
        and not re.search(r"兑换码|领取|限量|抽奖|专属|私信|邀请码", code)
    )


def _group(rows: list[tuple[str, str, str]], stamp: str) -> list[str]:
    """Only the complete CN batch for the publisher's exact cutoff can qualify."""
    result = []
    excluded = set()
    for region, raw, expiry in rows:
        if not isinstance(raw, str) or not isinstance(expiry, str):
            raise ValueError("星铁社区码字段缺失")
        code = raw.upper()
        if region != "cn" or expiry != stamp:
            excluded.add(code)
            continue
        if not is_preview_code(raw):
            raise Disagreement("星铁前瞻码格式或适用范围待核对")
        result.append(code)
    if result and (len(result) != 3 or len(set(result)) != 3 or excluded.intersection(result)):
        raise Disagreement("星铁前瞻码不完整、重复或混服")
    return result


def _march(data: object, stamp: str) -> list[str]:
    if not isinstance(data, list) or not all(
        isinstance(r, dict) and r.keys() == {"server", "code", "expires_at"}
        and r["server"] in ("cn", "global") for r in data
    ):
        raise ValueError("三月七助手分服清单格式异常")
    return _group([(r["server"], r["code"], r["expires_at"]) for r in data], stamp)


def _copilot(data: object, stamp: str) -> list[str]:
    codes = data.get("codes") if isinstance(data, dict) else None
    if not isinstance(codes, dict) or codes.keys() != {"CN", "OVERSEA"}:
        raise ValueError("StarRailCopilot 分服清单缺失")
    rows = []
    for region, group in codes.items():
        if not isinstance(group, dict):
            raise ValueError("StarRailCopilot 分服清单格式异常")
        for code, info in group.items():
            if not isinstance(info, dict) or info.keys() != {"expires_at"}:
                raise ValueError("StarRailCopilot 兑换期限缺失")
            rows.append((region.lower(), code, info["expires_at"]))
    return _group(rows, stamp)


async def preview(
    client: httpx.AsyncClient, now: datetime, deadline: datetime, *,
    other_deadlines: set[str] | None = None,
) -> list[str]:
    if not now < deadline <= now + timedelta(days=4):
        return []
    stamp = deadline.astimezone(CN_TZ).isoformat()
    # Do not query the same host again after a failure, block or stale first list.
    rows = await request_json(client, "GET", MARCH, max_retries=0)
    first = _march(rows, stamp)
    if not first:
        # A stale feed may list unrelated batches. Only the merger knows if any
        # of these mainland codes actually belong to the cached program.
        if other_deadlines is not None:
            other_deadlines.update(
                row["code"].upper() for row in rows
                if row["server"] == "cn" and row["expires_at"] and is_preview_code(row["code"])
            )
        return []
    second = _copilot(await request_json(client, "GET", COPILOT, max_retries=0), stamp)
    if set(first) != set(second):
        raise Disagreement("星铁两份社区前瞻码或截止时间不一致")
    return first
