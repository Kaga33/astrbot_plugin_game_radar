"""Small opt-in Arknights checks between regular snapshot refreshes."""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal

import httpx
from pydantic import BaseModel, Field

from .adapters._web_utils import (
    extract_nextjs_article_html,
    request_text,
    strip_style_script_html,
)
from .adapters.arknights import (
    AK_CN_DETAIL_URL,
    AK_CN_NEWS_URL,
    AK_GLOBAL_POST,
    AK_GLOBAL_WINDOW_AHEAD,
    ArknightsAdapter,
    _is_ak_cn_maint_title,
    _published_at,
)
from .adapters.base import MaintenanceWithdrawal, compute_maintenance_status
from .config import atomic_write_text
from .http_client import build_client, format_http_error, request_json
from .logger import logger
from .models import (
    CNDateTime,
    GameData,
    MaintenanceInfo,
    OptionalCNDateTime,
    RadarData,
    ServerRegion,
)

_GAME = "arknights"
_INTERVAL = timedelta(minutes=15)
_DETAIL_DELAYS = (timedelta(minutes=30), timedelta(hours=1))
_TIMEOUT = httpx.Timeout(5.0, connect=3.0)
_DetailStatus = Literal["ok", "retry", "blocked", "limited"]


class FlashEntry(BaseModel):
    signature: str
    published: CNDateTime
    detected_at: OptionalCNDateTime = None
    last_feed_at: OptionalCNDateTime = None
    window: MaintenanceInfo | None = None
    withdrawn: bool = False
    withdrawn_at: OptionalCNDateTime = None
    withdrawn_start: OptionalCNDateTime = None
    withdrawn_day: OptionalCNDateTime = None
    missing_detail: bool = False
    detail_attempts: int = Field(default=0, ge=0)
    retry_at: OptionalCNDateTime = None

    def retry_due(self, now: datetime) -> bool:
        if not self.missing_detail or self.withdrawn:
            return False
        if self.window and self.window.end_time and self.window.end_time <= now:
            return False
        # Older caches had only missing_detail, with no retry clock.
        return not self.detail_attempts or bool(self.retry_at and now >= self.retry_at)

    def retained(self, now: datetime, server: ServerRegion) -> bool:
        if self.published > now:
            return False
        if server == "global" and self.withdrawn and self.withdrawn_at:
            # The two-day limit is for accepting a post. A cached snapshot
            # can still contain its window after that limit and across reloads.
            latest_start = self.withdrawn_start or self.published + AK_GLOBAL_WINDOW_AHEAD
            return self.withdrawn_at <= now < latest_start + timedelta(days=1)
        return self.published >= now - timedelta(days=2)


class WatchState(BaseModel):
    entries: dict[str, FlashEntry] = Field(default_factory=dict)
    attempt_at: OptionalCNDateTime = None
    checked_at: OptionalCNDateTime = None
    next_at: OptionalCNDateTime = None
    failures: int = 0
    issue: Literal["", "列表不可用", "限流退避", "部分详情不可用"] = ""


async def _parse_window(
    adapter: ArknightsAdapter, cid: str, title: str, brief: str,
) -> tuple[MaintenanceInfo | None, _DetailStatus]:
    """Accept an exact short server window only. An excerpt cannot promise compensation."""
    url = AK_CN_DETAIL_URL.format(cid=cid)

    async def parse(text: str) -> MaintenanceInfo | None:
        if not re.search(r"闪断更新|服务器闪断", text):
            return None
        row = await adapter.build_maintenance_from_text(
            title=title, text=text, source_url=url, server="cn",
        )
        if (
            row and row.end_time and not row.end_time_estimated
            and timedelta(0) < row.end_time - row.start_time <= timedelta(hours=1)
            and adapter.now - timedelta(days=2) <= row.start_time <= adapter.now + timedelta(days=2)
        ):
            return row
        return None

    preview = await parse(brief)
    if preview and preview.status == "completed":
        return None, "ok"
    result: _DetailStatus = "retry"
    try:
        page = await request_text(
            adapter.client, "GET", url, timeout=_TIMEOUT, max_retries=0,
        )
        text = strip_style_script_html(extract_nextjs_article_html(page) or page)
        if re.search(r"取消(?:本次|原定)?(?:服务器)?闪断|不停服更新", text[:400]):
            return None, "ok"
        full = await parse(text)
        if full:
            return full, "ok"
    except Exception as exc:
        if isinstance(exc, httpx.HTTPStatusError):
            status = exc.response.status_code
            if status == 429:
                result = "limited"
            elif status in (401, 403):
                result = "blocked"
        logger.debug("方舟闪断公告详情读取失败：%s", format_http_error(exc))
    if preview:
        preview = preview.model_copy(update={"compensation": "", "title": f"[公告预告] {title}"})
    return preview, result


class FlashWatch:
    """One bounded list request shared by all sessions. No API keys or LLM usage."""

    def __init__(
        self, path: Path, *, server: ServerRegion = "cn",
        subscribed: Callable[[], bool] | None = None,
    ):
        self.path = path
        self._subscribed = subscribed
        self.server = server
        try:
            self.state = WatchState.model_validate_json(path.read_bytes())
        except (OSError, ValueError):
            self.state = WatchState()

    def due(self, now: datetime) -> bool:
        if self._subscribed and not self._subscribed():
            return False
        state = self.state
        return not state.next_at or now >= state.next_at or bool(
            state.attempt_at and state.attempt_at > now
        )

    async def _read_cn(self, client: httpx.AsyncClient, now: datetime) -> tuple[bool, bool]:
        state = self.state
        raw = await request_json(
            client, "GET", AK_CN_NEWS_URL, params={"category": "ANNOUNCEMENT", "page": 1},
            timeout=_TIMEOUT, max_retries=0,
        )
        items = raw.get("data", {}).get("list")
        if raw.get("code", 0) != 0 or not isinstance(items, list):
            raise ValueError("国服公告清单结构缺失")
        adapter = ArknightsAdapter(client, None, now)
        parsed = 0
        partial = False
        limited = False
        changes = 0
        for item in items[:20]:
            if not isinstance(item, dict):
                continue
            cid = str(item.get("cid") or "").strip()
            title = str(item.get("title") or "").strip()
            posted = _published_at(item)
            if not re.fullmatch(r"[0-9]{1,14}", cid) or not title or not posted:
                continue
            parsed += 1
            if not now - timedelta(days=2) <= posted <= now:
                continue
            brief = str(item.get("brief") or "")
            signature = hashlib.sha256(f"{title}\n{brief}".encode()).hexdigest()
            previous = state.entries.get(cid)
            unchanged = previous is not None and signature == previous.signature
            if unchanged and not previous.retry_due(now):
                partial |= previous.missing_detail and (
                    not previous.window or not previous.window.end_time
                    or previous.window.end_time > now
                )
                continue
            if "闪断" not in title or not _is_ak_cn_maint_title(title) or "取消" in title:
                if previous:
                    state.entries[cid] = FlashEntry(
                        signature=signature, published=posted, withdrawn=True, withdrawn_at=now,
                    )
                continue
            if changes >= 3 or limited:
                # Still process any explicit cancellations later in the list.
                partial = True
                continue
            changes += 1
            window, detail = await _parse_window(adapter, cid, title, brief)
            missing = detail != "ok"
            limited = detail == "limited"
            partial |= missing
            attempts = previous.detail_attempts + 1 if unchanged else 1
            retry_at = None
            if detail in ("retry", "limited") and attempts <= len(_DETAIL_DELAYS):
                retry_at = now + _DETAIL_DELAYS[attempts - 1]
            if window is None and missing and previous:
                window = previous.window
            same_start = bool(
                previous and previous.window and window
                and previous.window.start_time == window.start_time
            )
            detected = previous.detected_at if same_start else (now if window else None)
            if same_start and missing and previous.window.compensation:
                window = window.model_copy(update={
                    "compensation": previous.window.compensation,
                })
            if same_start and previous.window.end_time != window.end_time:
                window = window.model_copy(update={
                    "title": f"[开服时间更新] {window.title}",
                })
            withdrawn = bool(previous and previous.window and not window and not missing)
            state.entries[cid] = FlashEntry(
                signature=signature, published=posted, window=window,
                detected_at=detected, missing_detail=missing,
                detail_attempts=attempts, retry_at=retry_at,
                withdrawn=withdrawn, withdrawn_at=now if withdrawn else None,
            )
        if not parsed:
            raise ValueError("国服公告清单没有可核验的条目")
        return partial, limited

    def _record_withdrawals(self, adapter: ArknightsAdapter, now: datetime) -> bool:
        changed = False
        entries = self.state.entries
        for url, cancellation in adapter.cancelled_posts.items():
            if not now - timedelta(days=2) <= cancellation.published_at <= now:
                continue
            if cancellation.observed_at < now - timedelta(minutes=30):
                continue
            cid = url.removeprefix(AK_GLOBAL_POST)
            old = entries.get(cid)
            start, day = cancellation.start_time, cancellation.day_start
            if old:
                if old.withdrawn_at and cancellation.observed_at <= old.withdrawn_at:
                    continue
                if old.last_feed_at and cancellation.observed_at < old.last_feed_at:
                    continue
                if old.window and not cancellation.target([old.window]):
                    continue
                known = old.window.start_time if old.window else old.withdrawn_start
                if known and not cancellation.matches_start(known):
                    continue
                if day and old.withdrawn_day and day != old.withdrawn_day:
                    continue
                start, day = known or start, day or old.withdrawn_day
            # A public snapshot can contain the post even before this watch
            # first runs. Keep the cancellation across reloads in either case.
            entries[cid] = FlashEntry(
                signature=old.signature if old else "", published=cancellation.published_at,
                withdrawn=True, withdrawn_at=cancellation.observed_at,
                withdrawn_start=start, withdrawn_day=day,
            )
            changed = True
        return changed

    async def _read_global(self, adapter: ArknightsAdapter, now: datetime) -> None:
        windows = await adapter.global_announcements(max_age=timedelta(minutes=30))
        self._record_withdrawals(adapter, now)
        entries = self.state.entries
        for row, published in windows:
            if (
                not row.end_time or row.end_time <= now or row.end_time_estimated
                or not timedelta(0) < row.end_time - row.start_time <= timedelta(hours=1)
                or not now - timedelta(days=2) <= published <= now
                or row.start_time > now + timedelta(days=2)
            ):
                continue
            cid = row.source_url.removeprefix(AK_GLOBAL_POST)
            old = entries.get(cid)
            end = row.end_time
            signature = f"{row.start_time.isoformat()}/{end.isoformat()}"
            if old and old.withdrawn:
                if (
                    (old.withdrawn_at and row.updated_at <= old.withdrawn_at)
                    or (old.signature == signature and published <= old.published)
                ):
                    continue
            elif old and old.window:
                if (old.last_feed_at or old.window.updated_at) >= row.updated_at:
                    continue
                if old.signature == signature:
                    # Advance the replay guard without changing the first
                    # detection or the window's content timestamp.
                    old.last_feed_at = row.updated_at
                    continue
            same = old and old.window and old.window.start_time == row.start_time
            if (old and old.withdrawn) or (same and old.window.end_time != end):
                row = row.model_copy(update={"title": f"[开服时间更新] {row.title}"})
            entries[cid] = FlashEntry(
                signature=signature, published=published, window=row,
                detected_at=old.detected_at if same else now,
            )

    async def check(self, now: datetime, *, direct: ArknightsAdapter | None = None) -> None:
        # The full collection already paid for this response. A passive refresh must
        # never cause an extra request, even if the combined request failed.
        if direct is not None and self.server != "global":
            return
        if not self.due(now) or (
            direct is not None and (not direct.feed_batch or not direct.feed_batch.ready)
        ):
            # A forced refresh between polls can invalidate the current preview.
            # Record that fact before an older mirror gets a chance to replace it.
            if (
                direct is not None and (not self._subscribed or self._subscribed())
                and self._record_withdrawals(direct, now)
            ):
                self._save()
            return
        state = self.state
        state.attempt_at = now
        state.next_at = now + _INTERVAL
        state.entries = {
            k: v for k, v in state.entries.items()
            if v.retained(now, self.server)
        }
        try:
            if direct is not None:
                await self._read_global(direct, now)
                partial = limited = False
            else:
                async with build_client() as client:
                    if self.server == "cn":
                        partial, limited = await self._read_cn(client, now)
                    else:
                        await asyncio.wait_for(
                            self._read_global(ArknightsAdapter(client, None, now), now), timeout=6,
                        )
                        partial = limited = False
            state.checked_at = now
            if limited:
                state.failures = min(4, state.failures + 1)
                state.next_at = now + _INTERVAL * 2 ** state.failures
                state.issue = "限流退避"
            else:
                state.failures = 0
                state.issue = "部分详情不可用" if partial else ""
        except Exception as exc:
            state.failures = min(4, state.failures + 1)
            limited = isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429
            state.issue = "限流退避" if limited else "列表不可用"
            state.next_at = now + _INTERVAL * 2 ** state.failures
            if direct is None:
                log = logger.info if isinstance(exc, httpx.HTTPStatusError) else logger.warning
                log("方舟 %s 短维护检查失败：%s", self.server, format_http_error(exc))
        self._save()

    def _save(self) -> None:
        try:
            atomic_write_text(self.path, self.state.model_dump_json(indent=2) + "\n")
        except OSError as exc:
            logger.warning("方舟闪断缓存未写入：%s", type(exc).__name__)

    def timing(self, now: datetime) -> str:
        """Keep publication, observation and the event distinct. Never guess an old timestamp."""
        latest = max((
            entry for entry in self.state.entries.values()
            if entry.window and not entry.withdrawn and entry.detected_at
            and now - timedelta(days=2) <= entry.published <= entry.detected_at <= now
        ), key=lambda entry: entry.detected_at, default=None)
        if not latest:
            return ""
        start = latest.window.start_time
        seconds = (start - latest.detected_at).total_seconds()
        minutes = int(abs(seconds) // 60)
        duration = f"{minutes} 分钟" if minutes else "不足 1 分钟"
        lead = "开始时" if not seconds else ("提前 " if seconds > 0 else "开始后 ") + duration
        label = "最近闪断 · 公告标注" if self.server == "cn" else "最近短维护 · 原帖标注"
        return (
            f"{label} {latest.published:%m-%d %H:%M}"
            f" · 本机首见 {latest.detected_at:%m-%d %H:%M}"
            f" · 开始 {start:%m-%d %H:%M}（{lead}识别）"
        )

    def overlay(
        self, data: RadarData, now: datetime, *,
        withdrawals: Mapping[str, MaintenanceWithdrawal] | None = None,
    ) -> RadarData:
        """Local previews never modify the shared feed. Prefer published corrections."""
        if not self.state.entries or (self._subscribed and not self._subscribed()):
            return data
        game = data.games.get(_GAME, GameData(name="明日方舟"))
        rows = list(game.maintenance)
        for cid, entry in self.state.entries.items():
            if not entry.retained(now, self.server):
                continue
            if self.server == "cn":
                if not re.fullmatch(r"[0-9]{1,14}", cid):
                    continue
                url = AK_CN_DETAIL_URL.format(cid=cid)
            else:
                if not re.fullmatch(r"[0-9]{16,20}", cid):
                    continue
                url = AK_GLOBAL_POST + cid
            if entry.withdrawn:
                cancellation = MaintenanceWithdrawal(
                    self.server, url, entry.published, entry.withdrawn_at or now,
                    entry.withdrawn_start or (entry.window.start_time if entry.window else None),
                    entry.withdrawn_day,
                )
                if target := cancellation.target(rows):
                    rows.remove(target)
                continue
            row = entry.window
            if (
                row is None or row.game_id != _GAME or row.server != self.server or not row.end_time
                or row.source_url != url or row.end_time_estimated
                or not timedelta(0) < row.end_time - row.start_time <= timedelta(hours=1)
            ):
                continue
            # A forced direct refresh can see a cancellation between watch polls.
            # The preview must respect it even if this watch has not run again yet.
            if withdrawals and (cancellation := withdrawals.get(url)):
                if cancellation.target([row]):
                    continue
            status = compute_maintenance_status(now, row.start_time, row.end_time)
            if status == "completed":
                continue
            # A local update to the same article can move its start. Never announce both.
            rows = [
                m for m in rows if not (
                    m.server == self.server and m.source_url == url
                    and m.start_time != row.start_time
                    and m.status != "completed" and m.updated_at < row.updated_at
                    and not (m.confirmed_revision or m.unresolved_delay)
                )
            ]
            if row.confirmed_revision:
                rows = [
                    m for m in rows if not (
                        m.server == self.server and m.source_url == url
                        and m.start_time == row.start_time
                        and not m.confirmed_revision and not m.unresolved_delay
                        and m.updated_at < row.updated_at
                    )
                ]
            if any(
                m.server == self.server and (m.start_time == row.start_time or m.source_url == url)
                for m in rows
            ):
                continue
            rows.append(row.model_copy(update={"status": status}))
        if rows == game.maintenance:
            return data
        rows.sort(key=lambda m: m.start_time, reverse=True)
        games = {**data.games, _GAME: game.model_copy(update={"maintenance": rows})}
        return data.model_copy(update={"games": games})
