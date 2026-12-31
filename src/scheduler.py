"""Plan per-session deliveries from the existing discovery baseline and a fresh snapshot."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import lru_cache

from .briefing import Briefing, active, code_page, expiring, scoped_data, today
from .delivery import DeliveryReceipt, DeliveryState, Preferences, Topic, event_key, next_daily
from .models import MaintenanceInfo, RadarData, RedeemCode
from .regions import Scope, item_region
from .service import PushPayload, SubscriptionStore, _build_push_payload


@dataclass
class Job:
    """keys, compact and intro_sent track the unsent portion across host awaits."""

    umo: str
    topic: Topic
    keys: tuple[str, ...]
    attempt: int = 0
    compact: bool = False
    payload: PushPayload | None = None
    text: str = ""
    intro_sent: bool = False
    schedule: Preferences | None = None
    # None while preparing, 0 during the separate intro, otherwise the end
    # of the batch handed to the host. Its outcome may be unknown on shutdown.
    submitted: int | None = None

    def wanted(self, prefs: Preferences) -> bool:
        """A changed schedule supersedes an old reservation, even on refusal or reload."""
        if not prefs.wants(self.topic):
            return False
        if self.schedule is not None:
            if self.topic == "daily":
                return self.schedule.daily == prefs.daily
            if self.topic == "expiry":
                return self.schedule.expiry_days == prefs.expiry_days
        return True


def payload_keys(payload: PushPayload, topic: Topic) -> tuple[str, ...]:
    groups = payload.codes_by_game if topic == "codes" else payload.maintenance_by_game
    return tuple(event_key(row, topic) for _, _, rows in groups for row in rows)


def _events(
    view: RadarData, now: datetime,
) -> dict[str, RedeemCode | MaintenanceInfo]:
    rows: dict[str, RedeemCode | MaintenanceInfo] = {}
    for game in view.games.values():
        for code in game.codes:
            if active(code, now):
                rows[event_key(code, "codes")] = code
        for item in game.maintenance:
            if item.status != "completed" and (not item.end_time or item.end_time > now):
                rows[event_key(item, "maintenance")] = item
    return rows


def _missing_inventory(view: RadarData, key: str) -> bool:
    """An incomplete feed can delay a retry, but an explicit withdrawal cancels it."""
    parts = key.split(":", 4)
    if len(parts) != 5:
        return False
    _, gid, region, code, _ = parts
    server = "cn" if region == "cn" else "global"
    legacy_gap = bool(view._snapshot_notice) and not code.isascii()
    if not legacy_gap and (gid, server) not in view._code_gaps:
        return False
    game = view.games.get(gid)
    if game is None:
        return legacy_gap
    # A supplement may explicitly close or replace a particular Chinese
    # issue, even though other missing codes are still unconfirmed.
    return not any(
        row.code == code and item_region(row) == region for row in game.codes
    )


def _retry_jobs(
    umo: str, state: DeliveryState, view: RadarData, targets: dict[str, list[Scope]], now: datetime,
) -> list[Job]:
    if not state.pending:
        return []
    events = _events(view, now)
    grouped = {}
    for key, pending in list(state.pending.items()):
        if pending.topic in {"daily", "expiry"} or pending.due > now:
            continue
        row = events.get(key)
        if (
            row is None and pending.topic == "codes" and _missing_inventory(view, key)
            and now - pending.due < timedelta(days=1)
        ):
            continue
        del state.pending[key]
        if row is None or now - pending.due >= timedelta(days=1):
            continue
        if not state.prefs.wants(pending.topic):
            continue
        group = (pending.topic, pending.attempt, pending.compact, pending.intro_sent)
        grouped.setdefault(group, {}).setdefault(row.game_id, []).append(row)
    result = []
    for (topic, attempt, compact, intro_sent), rows in grouped.items():
        payload = _build_push_payload(
            view, targets, rows if topic == "codes" else {}, rows if topic == "maintenance" else {},
        )
        if payload:
            result.append(Job(
                umo, topic, payload_keys(payload, topic), attempt, compact, payload,
                intro_sent=intro_sent,
            ))
    return result


@dataclass
class _ScheduleView:
    """Read-only public content shared only within a single synchronous plan."""

    data: RadarData
    now: datetime
    deadlines: dict[int, list[tuple[str, str, RedeemCode]]] = field(default_factory=dict)
    summaries: dict[str, tuple[Briefing, str]] = field(default_factory=dict)

    def expiring(self, days: int) -> list[tuple[str, str, RedeemCode]]:
        if days not in self.deadlines:
            self.deadlines[days] = [
                (event_key(row, "expiry"), event_key(row, "codes"), row)
                for row in expiring(self.data, self.now, days)
            ]
        return self.deadlines[days]

    def digest(self, mode: str) -> tuple[Briefing, str]:
        if mode not in self.summaries:
            report = today(
                self.data, self.now, "当前订阅", codes=mode != "maintenance",
                maintenance=mode != "codes",
            )
            signature = hashlib.sha256(repr((report.rows, report.more)).encode()).hexdigest()
            self.summaries[mode] = report, signature
        return self.summaries[mode]


def _scheduled_jobs(
    umo: str, state: DeliveryState, prepared: _ScheduleView, announcing: set[str],
) -> list[Job]:
    """Suppress unchanged or empty digests and remember each explicit deadline only once."""
    view, now = prepared.data, prepared.now
    prefs = state.prefs
    result = []
    retry = state.pending.get("daily")
    if prefs.wants("daily") and prefs.daily is not None:
        if state.next_digest is None:
            state.next_digest = next_daily(now, prefs.daily)
        if (retry and now >= retry.due) or now >= state.next_digest:
            state.pending.pop("daily", None)
            state.next_digest = next_daily(now, prefs.daily)
            # Neither a new sync timestamp nor a different wall clock is a new story.
            report, signature = prepared.digest(prefs.mode)
            if report.rows and (retry or signature != state.last_digest):
                result.append(Job(
                    umo, "daily", ("daily",), retry.attempt if retry else 0,
                    text=report.text(now), schedule=prefs,
                ))
            state.last_digest = signature
    state.reminders = {k: v for k, v in state.reminders.items() if v > now}
    if not prefs.wants("expiry"):
        return result
    grouped: dict[int, list[RedeemCode]] = {}
    keys = set()
    for key, code_key, row in prepared.expiring(prefs.expiry_days):
        keys.add(key)
        if code_key in announcing:
            # The new-code message already contains the same deadline. A refused
            # batch has its own retry ledger, so never send it again as a reminder.
            state.pending.pop(key, None)
            state.reminders[key] = row.expire_at
            continue
        pending = state.pending.get(key)
        if pending and now < pending.due:
            continue
        if not pending and key in state.reminders:
            continue
        state.pending.pop(key, None)
        grouped.setdefault(pending.attempt if pending else 0, []).append(row)
        state.reminders[key] = row.expire_at
    for key, entry in list(state.pending.items()):
        if entry.topic != "expiry" or key in keys:
            continue
        if not _missing_inventory(view, key) or now - entry.due >= timedelta(days=1):
            del state.pending[key]
    for attempt, rows in grouped.items():
        for start in range(0, len(rows), 10):
            batch = rows[start:start + 10]
            heading = f"临期提醒 · 未来 {prefs.expiry_days} 天内到期"
            text, _ = code_page(view, batch, heading)
            result.append(Job(
                umo, "expiry", tuple(event_key(c, "expiry") for c in batch), attempt,
                text=text, schedule=prefs,
            ))
    return result


def plan(store: SubscriptionStore, data: RadarData, now: datetime) -> list[Job]:
    """Reserve work before sending. Only explicit refusals will be rescheduled."""
    initialized = store.initialized
    with store.reserve_pushes(data, now=now) as (discovered, updates):
        if not initialized:
            return []
        return _plan_sessions(store, data, now, discovered, updates)


def _plan_sessions(
    store: SubscriptionStore, data: RadarData, now: datetime, discovered: dict[str, PushPayload],
    updates: dict[str, DeliveryState],
) -> list[Job]:
    @lru_cache(maxsize=64)
    def prepare(scope: tuple[tuple[str, tuple[Scope, ...]], ...]) -> _ScheduleView:
        return _ScheduleView(scoped_data(data, targets=dict(scope)), now)

    jobs = []
    for umo, targets in store.targets.items():
        original = store.delivery.get(umo)
        if not original and umo not in discovered:
            continue
        prefs = store.preferences(umo)
        quiet = prefs.is_quiet(now)
        payload = discovered.get(umo)
        # Skip expensive snapshots until the digest, retry or reminder can actually be due.
        scheduled = original and not quiet and prefs.mode != "off" and (
            any(p.due <= now for p in original.pending.values())
            or prefs.wants("expiry")
            or (prefs.wants("daily") and (not original.next_digest or original.next_digest <= now))
        )
        if not scheduled and not payload:
            continue
        state = original.model_copy(deep=True) if scheduled or quiet else None
        if scheduled:
            # Never share preferences, pending keys, receipts or a mutable Job.
            prepared = prepare(tuple(sorted((gid, tuple(v)) for gid, v in targets.items())))
            announcing = {k for k, v in state.pending.items() if v.topic == "codes"}
            if payload and prefs.wants("codes"):
                announcing.update(payload_keys(payload, "codes"))
            jobs.extend(_retry_jobs(umo, state, prepared.data, targets, now))
            jobs.extend(_scheduled_jobs(umo, state, prepared, announcing))
            if state != original:
                updates[umo] = state
        if not payload:
            continue
        for topic in ("maintenance", "codes"):
            if not prefs.wants(topic):
                continue
            keys = payload_keys(payload, topic)
            if not keys:
                continue
            if quiet and state:
                state.defer(list(keys), topic, now, attempt=0)
                updates[umo] = state
                continue
            # Keep topics independent during a render-time subscription change.
            piece = payload
            if payload.codes_by_game and payload.maintenance_by_game:
                groups = payload.codes_by_game if topic == "codes" else payload.maintenance_by_game
                selected = {gid: items for gid, _, items in groups}
                piece = _build_push_payload(
                    data, targets, selected if topic == "codes" else {},
                    selected if topic == "maintenance" else {},
                )
            if piece:
                jobs.append(Job(umo, topic, keys, payload=piece))
    return jobs


def current_text(job: Job, store: SubscriptionStore, data: RadarData, now: datetime) -> str:
    """Recheck time-sensitive text after other sessions' deliveries have yielded."""
    prefs = store.preferences(job.umo)
    if job.umo not in store.targets or not job.wanted(prefs) or prefs.is_quiet(now):
        return ""
    view = scoped_data(data, targets=store.targets[job.umo])
    if job.topic == "daily":
        report = today(
            view, now, "当前订阅", codes=prefs.mode != "maintenance",
            maintenance=prefs.mode != "codes",
        )
        return report.text(now) if report.rows else ""
    rows = [c for c in expiring(view, now, prefs.expiry_days) if event_key(c, "expiry") in job.keys]
    return code_page(view, rows, f"临期提醒 · 未来 {prefs.expiry_days} 天内到期")[0] if rows else ""


def hold_if_quiet(store: SubscriptionStore, job: Job, now: datetime) -> bool:
    """A render or earlier delivery may have crossed into the quiet period."""
    state = store.delivery.get(job.umo)
    if not state or not state.prefs.is_quiet(now):
        return False
    if job.umo in store.targets and job.wanted(state.prefs) and job.keys:
        state.defer(
            list(job.keys), job.topic, now, attempt=job.attempt, paused=True,
            compact=job.compact, intro_sent=job.intro_sent,
        )
        state.narrow(store.targets[job.umo])
        store.save_receipts()
    return True


def preserve_unsent(store: SubscriptionStore, jobs: list[Job], now: datetime) -> None:
    """Save interrupted deliveries. Never replay an in-flight batch."""
    if not store.initialized:
        return
    current = jobs[0]
    if current.submitted is not None:
        finish(store, current, now, uncertain=True, save=False)
    for job in jobs:
        targets = store.targets.get(job.umo)
        keys = job.keys[job.submitted or 0:]
        if not keys or not targets or not job.wanted(store.preferences(job.umo)):
            continue
        state = store.delivery.setdefault(job.umo, DeliveryState())
        state.defer(
            list(keys), job.topic, now, attempt=job.attempt, paused=True,
            compact=job.compact or bool(job.submitted),
            intro_sent=job.intro_sent or job.submitted == 0,
        )
        state.narrow(targets)
    # Include the receipts from sessions completed before cancellation.
    store.save_receipts()


def finish(
    store: SubscriptionStore, job: Job, now: datetime, *, refused: bool = False,
    uncertain: bool = False, remaining: PushPayload | None = None, compact: bool = False,
    save: bool = True,
) -> None:
    if job.umo not in store.targets:
        return
    state = store.delivery.setdefault(job.umo, DeliveryState())
    state.receipts[job.topic] = DeliveryReceipt(
        at=now, attempt=job.attempt,
        result="refused" if refused else ("unknown" if uncertain else "accepted"),
    )
    if refused and job.wanted(state.prefs):
        keys = payload_keys(remaining, job.topic) if remaining is not None else job.keys
        state.defer(
            list(keys), job.topic, now, attempt=job.attempt + 1,
            compact=compact or job.compact,
        )
        if job.topic != "daily":
            state.narrow(store.targets[job.umo])
    elif uncertain:
        state.uncertain += 1
    elif job.attempt and not refused:
        state.recovered += 1
    if save:
        store.save_receipts()
