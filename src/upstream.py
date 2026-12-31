"""Opt-in read-only health check for the public Update Radar workflow."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import pairwise

import httpx

from .config import CN_TZ
from .http_client import build_client, request_json

RUNS_URL = (
    "https://api.github.com/repos/Kaga33/astrbot_plugin_game_radar"
    "/actions/workflows/update.yml/runs"
)
_EVENTS = {"schedule": "定时", "workflow_dispatch": "手动"}
DELAY_AFTER = timedelta(minutes=90)
_ACTIVE_GRACE = timedelta(minutes=10)
_STATES = {
    "queued": "排队中", "waiting": "等待中", "pending": "等待中",
    "requested": "已请求", "in_progress": "运行中",
}
_RESULTS = {
    "success": "成功", "failure": "失败", "cancelled": "已取消",
    "timed_out": "超时", "skipped": "已跳过", "action_required": "需要处理",
    "stale": "已失效", "neutral": "无结论", "startup_failure": "启动失败",
}


@dataclass(frozen=True)
class WorkflowCheck:
    checked_at: datetime
    lines: tuple[str, ...]
    available: bool = True
    ttl: timedelta = timedelta(minutes=10)
    delayed: bool = False
    limited: bool = False

    def report(self) -> str:
        return "\n".join((
            f"云端任务 · GitHub 公开记录 · 查询于 {self.checked_at:%m-%d %H:%M}",
            *self.lines,
        ))


def _stamp(value: object, now: datetime) -> datetime:
    if not isinstance(value, str):
        raise ValueError
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None or stamp > now + timedelta(minutes=5):
        raise ValueError
    return stamp.astimezone(CN_TZ)


def _summarize(payload: object, now: datetime) -> WorkflowCheck:
    runs = payload.get("workflow_runs") if isinstance(payload, dict) else None
    if not isinstance(runs, list) or not runs:
        raise ValueError
    recent = []
    successes = []
    scheduled = set()
    busy = False
    for row in runs[:8]:
        if (
            not isinstance(row, dict) or row.get("head_branch") != "main"
            or row.get("path") != ".github/workflows/update.yml"
            or row.get("event") not in _EVENTS
        ):
            raise ValueError
        start = _stamp(row.get("run_started_at") or row.get("created_at"), now)
        end = _stamp(row.get("updated_at"), now)
        if end < start:
            raise ValueError
        if row["event"] == "schedule":
            created = _stamp(row.get("created_at") or row.get("run_started_at"), now)
            if created > start:
                raise ValueError
            scheduled.add(created)
        if row.get("status") == "completed":
            state = _RESULTS[row["conclusion"]]
            if row["conclusion"] == "success":
                successes.append(end)
        else:
            state = _STATES[row["status"]]
            busy |= now - start <= _ACTIVE_GRACE
        recent.append((start, _EVENTS[row["event"]], state))
    stamp, event, state = max(recent, key=lambda r: r[0])
    success = (
        f"最近成功结束 {max(successes):%m-%d %H:%M}"
        if successes else f"最近 {len(recent)} 次中没有成功记录"
    )
    lines = [
        f"最近一轮 {stamp:%m-%d %H:%M} · {event} · {state}",
        success,
    ]
    times = sorted(scheduled)
    if len(times) > 1:
        intervals = [int((b - a).total_seconds() // 60) for a, b in pairwise(times)]
        lines.append(
            f"定时触发间隔 {min(intervals)}～{max(intervals)} 分钟"
            f"（最近 {len(intervals)} 段，不含手动任务）"
        )
    # A successful manual run also refreshes the data. When no successes
    # are visible, require at least the same span of observed history.
    reference = max(successes) if successes else min(r[0] for r in recent)
    delayed = not busy and now - reference >= DELAY_AFTER
    if delayed:
        lines.append("云端长时间未成功，最近 90 分钟未见成功记录。")
    lines.append("任务成功仍可能有部分来源失败。内容未变时快照时间保持不变。")
    return WorkflowCheck(now, tuple(lines), delayed=delayed)


class UpstreamProbe:
    """Share one public request between sessions, independently of data refreshes."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._last: WorkflowCheck | None = None

    async def check(self, now: datetime) -> WorkflowCheck:
        async with self._lock:
            last = self._last
            if last and timedelta(0) <= now - last.checked_at < last.ttl:
                return last
            try:
                async with asyncio.timeout(6), build_client() as client:
                    payload = await request_json(
                        client, "GET", RUNS_URL, params={"branch": "main", "per_page": 8},
                        max_retries=0, follow_redirects=False, timeout=5,
                    )
                result = _summarize(payload, now)
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
                limited = status in (403, 429)
                ttl = timedelta(minutes=60 if limited else 10)
                result = WorkflowCheck(
                    now, (f"查询受阻（HTTP {status}），{now + ttl:%m-%d %H:%M} 后可再查。",),
                    available=False, ttl=ttl, limited=limited,
                )
            except (httpx.HTTPError, TimeoutError, OSError, ValueError, KeyError,
                    TypeError, OverflowError):
                result = WorkflowCheck(
                    now, ("暂时无法核实云端运行状态，本地数据不受影响。",), available=False,
                )
            self._last = result
            return result
