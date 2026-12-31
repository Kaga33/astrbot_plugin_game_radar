from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .adapters.base import (
    BaseGameAdapter,
    MaintenanceWithdrawal,
    PreviewCutoff,
    compute_maintenance_status,
)
from .code_ranking import is_historical_code, is_valid_active_code
from .config import (
    atomic_write_text,
    get_code_ttl_days,
    get_default_maintenance_hours,
    get_expired_retention_days,
)
from .http_client import format_http_error
from .logger import logger
from .models import (
    EXPIRY_CONFLICT,
    CNDateTime,
    GameData,
    MaintenanceInfo,
    ManualCode,
    ManualOverride,
    RadarData,
    RedeemCode,
    ServerRegion,
    maintenance_region_key,
)


class MaintenanceHistory(BaseModel):
    """Local observation clocks for editable mirrored announcements, outside both feeds."""

    model_config = ConfigDict(extra="forbid")
    seen: dict[str, CNDateTime] = Field(default_factory=dict)
    withdrawn: dict[str, MaintenanceWithdrawal] = Field(default_factory=dict)

    def prune(self, now: datetime) -> None:
        # The social feed only accepts original posts from the past 30 days.
        self.seen = {
            url: at for url, at in self.seen.items() if now - timedelta(days=30) <= at <= now
        }
        self.withdrawn = {k: v for k, v in self.withdrawn.items() if k in self.seen}

    def cancel(self, evidence: MaintenanceWithdrawal) -> None:
        url = evidence.source_url
        if url not in self.seen or self.seen[url] <= evidence.observed_at:
            self.seen[url] = evidence.observed_at
            self.withdrawn[url] = evidence

    def observe(self, item: MaintenanceInfo) -> bool:
        url = item.source_url
        if url in self.seen and item.updated_at < self.seen[url]:
            return False
        cancellation = self.withdrawn.get(url)
        if cancellation and cancellation.matches_start(item.start_time):
            if item.updated_at <= cancellation.observed_at:
                return False
            del self.withdrawn[url]
        self.seen[url] = item.updated_at
        return True


@dataclass
class ScrapeResult:
    codes: list[RedeemCode] | None = None
    maintenance: list[MaintenanceInfo] | None = None
    authoritative_code_scopes: frozenset[tuple[str, ServerRegion]] | None = None
    code_issues: tuple[str, ...] = ()
    maintenance_issues: tuple[str, ...] = ()
    expired_code_keys: frozenset[tuple[str, ServerRegion]] = frozenset()
    hold_undated_keys: frozenset[tuple[str, ServerRegion]] = frozenset()
    listed_codes: frozenset[tuple[str, ServerRegion, str]] = frozenset()
    official_issues: tuple[tuple[RedeemCode, datetime], ...] = ()
    agreed_deadlines: frozenset[tuple[str, ServerRegion, datetime]] = frozenset()
    corroborated_keys: frozenset[tuple[str, ServerRegion]] = frozenset()
    cancelled_maintenance: tuple[MaintenanceWithdrawal, ...] = ()
    official_preview_deadline: datetime | None = None
    preview_cutoff: PreviewCutoff | None = None
    withdrawn_reposts: tuple[RedeemCode, ...] = ()

    def code_diagnostics(self, game: GameData | None) -> tuple[str, ...]:
        """Report unresolved disputes separately from source dates corrected at merge."""
        dispute = f"global/{EXPIRY_CONFLICT}"
        if dispute not in self.code_issues or not game:
            return self.code_issues
        conflicts = {
            c.code for c in self.codes or () if c.server == "global" and EXPIRY_CONFLICT in c.tags
        }
        resolved = {
            c.code for c in game.codes
            if c.server == "global" and c.expire_at and EXPIRY_CONFLICT not in c.tags
        }
        if not conflicts or not conflicts <= resolved:
            return self.code_issues
        return tuple(
            "global/来源期限不一已校正" if name == dispute else name for name in self.code_issues
        )


async def run_adapter(adapter: BaseGameAdapter) -> tuple[str, ScrapeResult]:
    """Use identical per-source diagnostics and retirement evidence in CLI and direct mode."""
    result = ScrapeResult()
    adapter.source_issues.clear()
    adapter.reset_authoritative_code_scopes()
    try:
        result.codes = await adapter.fetch_codes()
        result.authoritative_code_scopes = adapter.get_succeeded_authoritative_code_scopes()
        result.expired_code_keys = frozenset(adapter.expired_code_keys)
        result.hold_undated_keys = frozenset(adapter.hold_undated_keys)
        result.listed_codes = frozenset(adapter.listed_codes)
        result.agreed_deadlines = frozenset(adapter.agreed_deadlines)
        result.corroborated_keys = frozenset(adapter.corroborated_keys)
        result.official_preview_deadline = adapter.official_preview_deadline
        result.preview_cutoff = adapter.preview_cutoff
        result.withdrawn_reposts = tuple(getattr(adapter, "withdrawn_reposts", ()))
        returned = {(c.code, c.server) for c in result.codes}
        result.official_issues = tuple(
            (item, posted) for item, posted in adapter.official_issues
            if (item.code, item.server) in returned
        )
    except Exception as exc:
        logger.warning("[%s] 兑换码沿用历史：%s", adapter.game_id, format_http_error(exc))
    result.code_issues = tuple(sorted(adapter.source_issues))
    adapter.source_issues.clear()
    adapter.cancelled_posts.clear()
    try:
        result.maintenance = await adapter.fetch_maintenance()
        result.cancelled_maintenance = tuple(adapter.cancelled_posts.values())
    except Exception as exc:
        logger.warning("[%s] 维护沿用历史：%s", adapter.game_id, format_http_error(exc))
    result.maintenance_issues = tuple(sorted(adapter.source_issues))
    return adapter.game_id, result


def load_history(path: Path) -> RadarData | None:
    """Load existing latest.json if present and valid; return None on error."""
    if not path.exists():
        return None
    try:
        raw = path.read_text(encoding="utf-8")
        return RadarData.model_validate_json(raw)
    except (OSError, ValidationError, ValueError) as exc:
        logger.warning("读取历史数据 %s 失败，将按空白历史重建：%s", path, exc)
        return None


def load_manual(path: Path) -> ManualOverride:
    """Load manual_override.json. Missing -> empty; invalid -> raise ValueError."""
    if not path.exists():
        return ManualOverride()
    try:
        raw = path.read_text(encoding="utf-8")
        return ManualOverride.model_validate_json(raw)
    except (OSError, ValidationError, ValueError) as exc:
        raise ValueError(f"人工兜底文件 {path} 格式或字段校验失败：{exc}") from exc


def dump_json(data: RadarData, path: Path) -> bool:
    """Write RadarData to JSON with UTF-8/LF only when content actually changed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    rendered = json.dumps(data.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n"
    if path.exists():
        try:
            existing = path.read_text(encoding="utf-8")
            if existing == rendered:
                return False
        except OSError:
            pass
    atomic_write_text(path, rendered)
    return True


def _merge_tags(existing: Sequence[str], incoming: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    merged: list[str] = []
    for item in (*existing, *incoming):
        cleaned = item.strip()
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        merged.append(cleaned)
    return merged


def _maint_key(item: MaintenanceInfo) -> tuple[str, datetime]:
    # A version can have multiple independent downtime windows.
    return item.region_key, item.start_time


def _compensation(previous: str, incoming: str) -> str:
    if not incoming:
        return previous
    if previous and incoming.startswith("每延迟"):
        base = [s for s in previous.split("，") if not s.startswith("每延迟")]
        return "，".join([*base, incoming])
    if "每延迟" not in incoming and "，每延迟" in previous:
        return incoming + previous[previous.index("，每延迟"):]
    return incoming


def _merge_code(existing: RedeemCode | None, incoming: RedeemCode) -> RedeemCode:
    if existing is None:
        return incoming
    tags = _merge_tags(existing.tags, incoming.tags)
    # Missing data alone cannot erase a date. A pair of contradictory
    # positive listings explicitly withdraws its reliability.
    deadline = incoming.expire_at or existing.expire_at
    if EXPIRY_CONFLICT in incoming.tags:
        deadline = None
    elif incoming.expire_at is not None and EXPIRY_CONFLICT in tags:
        tags.remove(EXPIRY_CONFLICT)
    return RedeemCode(
        code=incoming.code,
        game_id=incoming.game_id,
        server=incoming.server or existing.server,
        channel=incoming.channel or existing.channel,
        tags=tags,
        rewards=incoming.rewards or existing.rewards,
        source_title=incoming.source_title or existing.source_title,
        source_url=incoming.source_url or existing.source_url,
        expire_at=deadline,
        status=incoming.status,
        first_seen_at=min(existing.first_seen_at, incoming.first_seen_at),
        updated_at=incoming.updated_at,
    )


def _respect_expiry_conflict(
    item: RedeemCode, previous: RedeemCode | None, result: ScrapeResult,
) -> RedeemCode:
    if (
        previous is None or EXPIRY_CONFLICT not in previous.tags
        or not item.expire_at or (item.code, item.server, item.expire_at) in result.agreed_deadlines
    ):
        return item
    # An unavailable second source is not evidence that both dates now agree.
    return item.model_copy(update={"expire_at": None})


def _is_dated_issue(item: RedeemCode, now: datetime) -> bool:
    return (
        is_valid_active_code(item) and item.expire_at is not None
        and item.expire_at > now
    )


def _reconcile_preview(
    adapter: type[BaseGameAdapter], result: ScrapeResult,
    cached: dict[tuple[str, ServerRegion], RedeemCode],
) -> datetime | None:
    """Apply a shorter official deadline before checking for a matching batch."""
    cutoff = result.preview_cutoff
    reserved = result.official_preview_deadline
    if not cutoff:
        return reserved
    for key, row in cached.items():
        if adapter.preview_version(row) != cutoff.version:
            continue
        if row.expire_at and row.expire_at > cutoff.deadline:
            # Keep the source, first-seen time and any previous withdrawal.
            row = row.model_copy(update={"expire_at": cutoff.deadline})
            cached[key] = row
        if (
            row.code in cutoff.other_deadlines and row.source_url in adapter.dated_fallback_sources
            and row.expire_at == cutoff.deadline and is_valid_active_code(row)
        ):
            # Only a direct contradiction of the cached batch is a conflict.
            # Stale unrelated rows and transport failures carry no such evidence.
            reserved = cutoff.deadline
    return reserved


def _official_reissue(
    rule: ManualCode, history: RedeemCode | None, batch: ScrapeResult | None, now: datetime,
) -> RedeemCode | None:
    """Supersede a past correction only with a newer, independently dated announcement."""
    cutoff = rule.expire_at
    if (
        rule.status is not None or rule.only_if_present or not rule.source_url
        or cutoff is None or cutoff >= now
    ):
        return None

    # Compare publication dates, not the order in which different feeds were read.
    # Preserve the original evidence through outages, archival and snapshot re-reads.
    saved_date = history.reissue_published_at if history is not None else None
    saved = history if (
        history is not None and saved_date is not None and cutoff < saved_date
        and history.game_id == rule.game_id and history.source_url != rule.source_url
        and not is_historical_code(history)
    ) else None
    if not batch or not batch.codes:
        return saved

    candidates = [
        (posted, item) for item, posted in batch.official_issues
        if (item.game_id, item.server, item.code) == (rule.game_id, rule.server, rule.code)
        and item.source_url != rule.source_url and item.source_url.startswith("https://")
        and cutoff < posted <= now and _is_dated_issue(item, now)
    ]
    if not candidates:
        return saved
    posted, item = max(candidates, key=lambda pair: (pair[0], pair[1].source_url))
    first_seen = now
    if saved is not None:
        if (posted, item.source_url) < (saved_date, saved.source_url):
            return saved
        if saved.status == "expired" and (
            item.source_url == saved.source_url or posted <= min(saved.updated_at, saved.expire_at)
        ):
            return saved
        if posted <= saved.first_seen_at:
            first_seen = saved.first_seen_at
    # Only the complete new record is eligible. No borrowed source, rewards or tags.
    return item.model_copy(update={
        "first_seen_at": first_seen,
        "tags": _merge_tags(item.tags, [f"官方重发 {posted:%Y-%m-%d %H:%M:%S}"]),
    })


def _published_permanent(item: RedeemCode) -> bool:
    """Only explicit publisher evidence, never a community '常驻' label alone."""
    return item.status == "active" and (
        "人工常驻" in item.tags or (
            "常驻" in item.tags and (
                item.source_title == "人工录入" or "（人工补充）" in item.source_title
            )
        )
    )


def _merge_maintenance(
    existing: MaintenanceInfo | None,
    incoming: MaintenanceInfo,
) -> MaintenanceInfo:
    if existing is None:
        return incoming
    if incoming.start_time == existing.start_time and not incoming.confirmed_revision:
        # An older scheduled notice can outlive a correction in the source feed.
        if existing.confirmed_revision or (
            existing.unresolved_delay and not incoming.unresolved_delay
        ):
            if incoming.compensation and (
                not existing.compensation or existing.compensation.startswith("每延迟")
            ):
                return existing.model_copy(update={
                    "compensation": _compensation(incoming.compensation, existing.compensation)
                })
            return existing
    compensation = _compensation(existing.compensation, incoming.compensation)
    if incoming.unresolved_delay:
        return incoming.model_copy(
            update={
                "version": incoming.version or existing.version,
                "compensation": compensation,
            }
        )
    end_time = incoming.end_time if incoming.end_time is not None else existing.end_time
    end_estimated = incoming.end_time_estimated
    if incoming.end_time is None and existing.end_time is not None:
        end_estimated = existing.end_time_estimated
    return MaintenanceInfo(
        game_id=incoming.game_id,
        server=incoming.server,
        version=incoming.version or existing.version,
        title=incoming.title or existing.title,
        start_time=incoming.start_time,
        end_time=end_time,
        end_time_estimated=end_estimated,
        compensation=compensation,
        status=incoming.status,
        source_url=incoming.source_url or existing.source_url,
        updated_at=incoming.updated_at,
    )


def merge(
    history: RadarData | None,
    scraped: dict[str, ScrapeResult],
    manual: ManualOverride,
    adapters: Sequence[type[BaseGameAdapter]],
    now: datetime,
    *,
    maintenance_history: MaintenanceHistory | None = None,
) -> RadarData:
    """Merge historical, scraped, and manual override data with status transitions."""
    if maintenance_history is not None:
        maintenance_history.prune(now)
    ttl_delta = timedelta(days=get_code_ttl_days())
    retention_delta = timedelta(days=get_expired_retention_days())
    default_hours = get_default_maintenance_hours()
    suppress_set = set(manual.suppress_codes)
    hold_undated = set(manual.hold_undated)

    manual_codes_by_game: dict[str, list] = {}
    for mc in manual.codes:
        manual_codes_by_game.setdefault(mc.game_id, []).append(mc)

    manual_maint_by_game: dict[str, list] = {}
    for mm in manual.maintenance:
        manual_maint_by_game.setdefault(mm.game_id, []).append(mm)

    games_out: dict[str, GameData] = {}

    for adapter_cls in adapters:
        gid = adapter_cls.game_id
        hist_game = history.games.get(gid) if history else None
        hist_codes_map: dict[tuple[str, ServerRegion], RedeemCode] = (
            {(c.code, c.server): c for c in hist_game.codes} if hist_game else {}
        )
        hist_maint_map: dict[tuple[str, datetime], MaintenanceInfo] = (
            {_maint_key(m): m for m in hist_game.maintenance} if hist_game else {}
        )

        # --- Codes ---
        auth_sources = tuple(getattr(adapter_cls, "authoritative_code_sources", ()))
        dated_fallbacks = getattr(adapter_cls, "dated_fallback_sources", ())
        code_map: dict[tuple[str, ServerRegion], RedeemCode] = dict(hist_codes_map)
        scrape_res = scraped.get(gid)
        scraped_keys: set[tuple[str, ServerRegion]] | None = None
        dated_active_keys: set[tuple[str, ServerRegion]] = set()
        confirmed_fallbacks: set[tuple[str, ServerRegion]] = set()
        disputed_listings: set[tuple[str, ServerRegion]] = set()
        scraped_expired_keys: set[tuple[str, ServerRegion]] = set()
        listed_urls: dict[tuple[str, ServerRegion], set[str]] = {}
        scraped_auth_scopes: frozenset[tuple[str, ServerRegion]] | None = None
        reserved_deadline = None
        if scrape_res is not None and scrape_res.codes is not None:
            reserved_deadline = _reconcile_preview(adapter_cls, scrape_res, code_map)
            scraped_keys = {(item.code, item.server) for item in scrape_res.codes}
            scraped_auth_scopes = scrape_res.authoritative_code_scopes
            for listed_code, listed_server, url in scrape_res.listed_codes:
                key = (listed_code, listed_server)
                listed_urls.setdefault(key, set()).add(url)
            # If the button disappears after a partial reveal, a community list
            # cannot supply the other slots for that same game, region and cutoff.
            primary_windows = {
                (row.server, row.expire_at) for row in code_map.values()
                if _is_dated_issue(row, now) and adapter_cls.is_primary_preview(row)
            } if dated_fallbacks else set()
            # A single mirror cannot fill a fourth slot if the pair is offline.
            # Withdrawn slots retain this protection until the official cutoff.
            batch_windows = {
                (row.server, row.expire_at) for row in code_map.values()
                if row.expire_at and row.expire_at > now and adapter_cls.preview_version(row)
            } if dated_fallbacks else set()
            candidates = []
            repost_prefix = getattr(adapter_cls, "repost_title_prefix", "")
            for c in scrape_res.codes:
                if c.source_url in dated_fallbacks:
                    if (c.server, c.expire_at) in primary_windows:
                        continue
                elif (
                    c.expire_at and (c.server, c.expire_at) in batch_windows
                    and adapter_cls.is_community_preview(c, c.expire_at)
                ):
                    continue
                saved = code_map.get((c.code, c.server))
                if (
                    saved and repost_prefix and c.source_title.startswith(repost_prefix)
                    and (saved.expire_at is not None or saved.status == "expired")
                ):
                    # An indirect report cannot revise a deadline or reopen an archive.
                    continue
                if (
                    saved and saved.expire_at and is_valid_active_code(c)
                    and adapter_cls.keep_primary_deadline(saved, c)
                ):
                    continue
                candidates.append(_respect_expiry_conflict(c, saved, scrape_res))
            dated_active_keys = {
                (c.code, c.server) for c in candidates if _is_dated_issue(c, now)
            }
            for item in candidates:
                code_key = (item.code, item.server)
                # Do this before merging fields so a later stale row cannot replace
                # the deadline or source of a dated reissue from this batch.
                if code_key in dated_active_keys and not _is_dated_issue(item, now):
                    continue
                prev = code_map.get(code_key)
                if is_valid_active_code(item):
                    if (
                        item.source_url in dated_fallbacks and prev and prev.source_url
                        and prev.source_url not in dated_fallbacks
                        and prev.expire_at == item.expire_at and _is_dated_issue(prev, now)
                        and not (
                            adapter_cls.preview_version(item)
                            and adapter_cls.is_community_preview(prev, item.expire_at)
                        )
                    ):
                        # An event button can disappear before the exchange closes.
                        # Keep the primary link and rewards for this exact issue.
                        continue
                    if (
                        EXPIRY_CONFLICT in item.tags and prev and prev.expire_at
                        and (
                            prev.reissue_published_at or (
                                (prev.status == "expired" or prev.expire_at <= now)
                                and code_key not in scrape_res.hold_undated_keys
                            )
                        )
                    ):
                        # Disagreeing communities cannot start a new issue or
                        # replace a confirmed reissue. A verified hold can
                        # record the disagreement without reactivating it.
                        continue
                    if (
                        item.source_url in dated_fallbacks and item.expire_at
                        and item.expire_at == reserved_deadline
                    ):
                        confirmed_fallbacks.add(code_key)
                    listed_urls.setdefault(code_key, set()).add(item.source_url)
                    if EXPIRY_CONFLICT in item.tags:
                        disputed_listings.add(code_key)
                    if (
                        prev and prev.source_url and prev.source_url != item.source_url
                        and item.expire_at is None
                        and (prev.status == "expired" or prev.source_url.startswith(auth_sources))
                        and not (prev.expire_at and code_key in disputed_listings)
                    ):
                        # A different undated list cannot replace the original
                        # verification clock or undo a withdrawal.
                        continue
                    if prev and is_historical_code(prev) and code_key in dated_active_keys:
                        prev = prev.model_copy(
                            update={
                                "tags": [t for t in prev.tags if "往期" not in t],
                                "source_title": item.source_title,
                                "channel": item.channel,
                            }
                        )
                elif item.status == "expired":
                    # A delayed copy of the previous issue did not close the new one.
                    # Explicit archive evidence is handled separately below.
                    saved = hist_codes_map.get(code_key)
                    published = saved.reissue_published_at if saved is not None else None
                    if (
                        published is not None and item.expire_at is not None
                        and item.expire_at <= published and item.source_url != saved.source_url
                    ):
                        continue
                    scraped_expired_keys.add(code_key)
                code_map[code_key] = _merge_code(prev, item)
            # Archives may name a code originally supplied by a different source.
            # Never manufacture records from archives or override a new dated issue.
            scraped_expired_keys.update(scrape_res.expired_code_keys - dated_active_keys)
            # Reposts can withdraw only their exact prior issue, never an original
            # publication or a different region that happens to use the same code.
            for withdrawn in scrape_res.withdrawn_reposts:
                key = withdrawn.code, withdrawn.server
                old = hist_codes_map.get(key)
                if (
                    old and repost_prefix and old.source_title.startswith(repost_prefix)
                    and old.source_title == withdrawn.source_title
                    and old.source_url == withdrawn.source_url
                    and old.expire_at == withdrawn.expire_at and key not in dated_active_keys
                ):
                    scraped_expired_keys.add(key)

        manual_forced_status: dict[tuple[str, ServerRegion], str] = {}
        corrected_holds: set[tuple[str, ServerRegion]] = set()
        reissued_keys: set[tuple[str, ServerRegion]] = set()
        manual_keys: set[tuple[str, ServerRegion]] = set()
        permanent_keys: set[tuple[str, ServerRegion]] = set()
        for mc in manual_codes_by_game.get(gid, []):
            code_key = (mc.code, mc.server)
            reissue = _official_reissue(mc, hist_codes_map.get(code_key), scrape_res, now)
            if reissue is not None:
                code_map[code_key] = reissue
                reissued_keys.add(code_key)
                if reissue is hist_codes_map.get(code_key):
                    # A community date cannot undo a withdrawal or hide a fresh archive.
                    dated_active_keys.discard(code_key)
                    if scrape_res and code_key in scrape_res.expired_code_keys:
                        scraped_expired_keys.add(code_key)
                else:
                    dated_active_keys.add(code_key)
                continue
            prev = code_map.get(code_key)
            if mc.only_if_present:
                if prev is None:
                    continue
                saved = hist_codes_map.get(code_key)
                if (
                    code_key in dated_active_keys and mc.status is None and mc.expire_at
                    and saved and saved.status == "expired"
                    and saved.expire_at == mc.expire_at
                    and mc.source_url and saved.source_url == mc.source_url
                    and scrape_res
                    and (*code_key, prev.expire_at) not in scrape_res.agreed_deadlines
                ):
                    # A stale card may still disagree with the corrected time.
                    # Only compare independent confirmations with the raw card.
                    dated_active_keys.discard(code_key)
                    prev = saved
            else:
                manual_keys.add(code_key)
                if mc.expire_at is None and (mc.status == "active" or "常驻" in mc.tags):
                    permanent_keys.add(code_key)
            if mc.status is not None:
                manual_forced_status[code_key] = mc.status
            has_custom_source_title = bool(mc.source_title) and (
                "source_title" in mc.model_fields_set or mc.source_title != "人工录入"
            )
            merged = RedeemCode(
                code=mc.code,
                game_id=gid,
                server=mc.server,
                channel=mc.channel or (prev.channel if prev else ""),
                tags=list(mc.tags) if mc.tags else (list(prev.tags) if prev else []),
                rewards=mc.rewards or (prev.rewards if prev else ""),
                source_title=(
                    mc.source_title
                    if has_custom_source_title
                    else (
                        prev.source_title
                        if prev and prev.source_title
                        else (mc.source_title or "人工录入")
                    )
                ),
                source_url=mc.source_url or (prev.source_url if prev else ""),
                expire_at=(
                    mc.expire_at
                    if mc.expire_at is not None
                    else (prev.expire_at if prev else None)
                ),
                status=mc.status or (prev.status if prev else "active"),
                first_seen_at=(
                    mc.first_seen_at
                    if mc.first_seen_at is not None
                    else (prev.first_seen_at if prev else now)
                ),
                updated_at=now,
            )
            if mc.expire_at is not None and EXPIRY_CONFLICT in merged.tags:
                merged.tags.remove(EXPIRY_CONFLICT)
            elif (
                mc.expire_at is None and prev and EXPIRY_CONFLICT in prev.tags
                and EXPIRY_CONFLICT not in merged.tags
            ):
                # A reward or channel annotation alone cannot settle a deadline.
                merged.tags.append(EXPIRY_CONFLICT)
            if (
                mc.expire_at and mc.expire_at > now and prev and prev.expire_at is None
                and EXPIRY_CONFLICT in prev.tags and "来源冲突暂缓" in prev.tags
                and not is_historical_code(prev)
            ):
                # A corrected date resolves a hold, but cannot refute an archive.
                corrected_holds.add(code_key)
            code_map[code_key] = merged

        # Filter suppressed & compute status & prune expired
        final_codes: list[RedeemCode] = []
        for code_key, item in code_map.items():
            code_str, server_val = code_key
            # A replaced slot can outlive the correction on another mirror.
            # Preserve the original identity and cutoff through snapshot reads
            # so that a later copy alone cannot reintroduce the withdrawn code.
            withdrawn_preview = (
                reserved_deadline is not None and is_valid_active_code(item)
                and code_key not in manual_keys and code_key not in confirmed_fallbacks
                and adapter_cls.is_community_preview(item, reserved_deadline)
            )
            if withdrawn_preview and not (
                item.source_url in dated_fallbacks and adapter_cls.preview_version(item)
            ):
                continue
            scoped_key = f"{gid}:{server_val}:{code_str}".upper()
            prev_hist = hist_codes_map.get(code_key)
            was_hist_expired = prev_hist is not None and prev_hist.status == "expired"
            archived = code_key not in dated_active_keys and (
                code_key in scraped_expired_keys
                or (was_hist_expired and "已归档" in prev_hist.tags)
            )
            current_hold = scoped_key in hold_undated or (
                scrape_res is not None and code_key in scrape_res.hold_undated_keys
            )
            # Losing a cross-check cannot clear a previous conflict. Two positive
            # listings can settle availability even if their dates still differ.
            carried_hold = (
                was_hist_expired and "来源冲突暂缓" in prev_hist.tags
                and code_key not in disputed_listings
                and not (scrape_res is not None and code_key in scrape_res.corroborated_keys)
            )
            pause = (
                (current_hold or carried_hold) and not archived and item.expire_at is None
                and manual_forced_status.get(code_key) != "active"
            )
            if (
                code_str in suppress_set
                or f"{server_val.upper()}:{code_str}" in suppress_set
                or scoped_key in suppress_set
                or (pause and prev_hist is None and EXPIRY_CONFLICT not in item.tags)
            ):
                continue
            if pause and EXPIRY_CONFLICT not in item.tags:
                # Keep the prior source and first-seen date through a conflict. Otherwise
                # the next backup listing could present the same code as newly issued.
                # A verified same-issue disagreement must keep its new warning instead
                # of restoring a previously published but now disputed deadline.
                item = prev_hist

            # Declaring a source is not evidence that this run actually parsed it.
            auth_scope_covered = any(
                srv == server_val and prefix in auth_sources and item.source_url.startswith(prefix)
                for prefix, srv in scraped_auth_scopes or ()
            )
            seen_at_source = item.source_url in listed_urls.get(code_key, ())

            retired_from_auth = (
                scraped_keys is not None
                and (
                    code_key not in scraped_keys
                    or (code_key in listed_urls and not seen_at_source)
                )
                and code_key not in manual_keys
                and item.expire_at is None
                and bool(item.source_url)
                and auth_scope_covered
            )
            # A temporary absence from a list can be reversed by that list.
            # A different source or an unverified scope cannot reverse it.
            relisted = (
                seen_at_source and item.expire_at is None
                and prev_hist is not None and prev_hist.source_url == item.source_url
                and (not item.source_url.startswith(auth_sources) or auth_scope_covered)
            )
            keep_expired_without_active_evidence = withdrawn_preview or archived or pause or (
                was_hist_expired and not relisted
                and code_key not in dated_active_keys and code_key not in corrected_holds
            )

            forced = manual_forced_status.get(code_key)
            is_permanent_manual = item.expire_at is None and (
                code_key in permanent_keys or (
                    scraped_keys is None and prev_hist is not None
                    and _published_permanent(prev_hist)
                )
            )
            # A scoped, successful listing can renew the original TTL without
            # resetting first_seen_at. Merely re-reading v1/v2 must never renew it.
            confirmed_now = (
                item.expire_at is None
                and not is_permanent_manual
                and auth_scope_covered
                and seen_at_source
                and (
                    prev_hist is None or prev_hist.source_url == item.source_url
                    # A once-dated listing now has two current, conflicting
                    # dates. Require positive evidence from both display URLs.
                    or (
                        EXPIRY_CONFLICT in item.tags and prev_hist.expire_at is not None
                        and prev_hist.source_url in listed_urls.get(code_key, ())
                    )
                )
            )
            last_check = (
                prev_hist.updated_at
                if prev_hist is not None
                and "在架" in prev_hist.tags
                and prev_hist.source_url == item.source_url
                and item.source_url.startswith(auth_sources)
                else None
            )
            renew = confirmed_now and (last_check is None or now - last_check >= ttl_delta)
            ttl_origin = now if renew else last_check or item.first_seen_at
            if forced == "expired" or (not forced and keep_expired_without_active_evidence):
                status = "expired"
            elif item.expire_at is not None:
                status = "expired" if now >= item.expire_at else "active"
            elif is_permanent_manual:
                status = "active"
            elif retired_from_auth:
                status = "expired"
            else:
                status = "expired" if (now - ttl_origin) > ttl_delta else "active"

            if item.expire_at is not None:
                expiry_point = item.expire_at
                if was_hist_expired:
                    expiry_point = max(expiry_point, prev_hist.updated_at)
            elif retired_from_auth or keep_expired_without_active_evidence:
                expiry_point = (
                    prev_hist.updated_at
                    if prev_hist is not None and prev_hist.status == "expired"
                    else now
                )
            else:
                expiry_point = ttl_origin + ttl_delta
            refresh_withdrawal = False
            if status == "expired" and expiry_point < now - retention_delta:
                # If an obsolete backup keeps resurfacing, keep the withdrawal
                # through the next retention period, including cache round-trips.
                refresh_withdrawal = (
                    (was_hist_expired and code_key in listed_urls)
                    or (
                        item.expire_at is None
                        and (current_hold or code_key in scraped_expired_keys)
                    )
                )
                if not refresh_withdrawal:
                    continue

            tags = [t for t in item.tags if t not in {"在架", "已归档", "人工常驻", "来源冲突暂缓"}]
            if code_key not in reissued_keys:
                # A raw row cannot mint or move an issue marker. Retain it only on
                # the original unchanged announcement, e.g. an unmodified v2 snapshot.
                prior = prev_hist if (
                    prev_hist and item.source_url == prev_hist.source_url
                    and item.expire_at == prev_hist.expire_at
                ) else None
                tags = [
                    t for t in tags if not t.startswith("官方重发 ")
                    or (prior is not None and t in prior.tags)
                ]
            if archived and status == "expired" and item.expire_at is None:
                tags.append("已归档")
            elif status == "expired" and item.expire_at is None and (
                pause or (prev_hist is not None and "来源冲突暂缓" in prev_hist.tags)
            ):
                tags.append("来源冲突暂缓")
            if is_permanent_manual and status == "active":
                tags = [t for t in tags if t != "常驻"]
                tags.append("人工常驻")
            if (
                (confirmed_now or last_check)
                and status == "active"
                and not is_permanent_manual
                and item.expire_at is None
            ):
                tags.append("在架")
            candidate = item.model_copy(update={"status": status, "tags": tags})
            if last_check and not renew and "在架" in tags:
                # In schema v1, updated_at on a listed, undated code records its
                # last renewal. An annotation can change generated_at, never this clock.
                candidate = candidate.model_copy(update={"updated_at": last_check})
            elif (
                prev_hist is not None
                and not refresh_withdrawal
                and not (renew and status == "active")
                and candidate.model_dump(exclude={"updated_at"})
                == prev_hist.model_dump(exclude={"updated_at"})
            ):
                candidate = candidate.model_copy(update={"updated_at": prev_hist.updated_at})
            else:
                candidate = candidate.model_copy(update={"updated_at": now})
            final_codes.append(candidate)

        final_codes.sort(
            key=lambda c: (
                0 if c.status == "active" else 1,
                -c.first_seen_at.timestamp(),
                c.server,
                c.code,
            )
        )

        # --- Maintenance ---
        maint_map = dict(hist_maint_map)
        mirrored = adapter_cls.mirrored_maintenance_sources
        withdrawals = ()
        if scrape_res is not None and scrape_res.maintenance is not None:
            withdrawals = scrape_res.cancelled_maintenance
        if mirrored and maintenance_history is not None:
            for withdrawal in withdrawals:
                maintenance_history.cancel(withdrawal)
            withdrawals = tuple(
                v for url, v in maintenance_history.withdrawn.items() if url.startswith(mirrored)
            )
        # Withdraw only the affected record. Independent evidence and local
        # overrides below keep their own authority.
        for withdrawal in withdrawals:
            if row := withdrawal.target(maint_map.values()):
                del maint_map[_maint_key(row)]
        if scrape_res is not None and scrape_res.maintenance is not None:
            for m_item in scrape_res.maintenance:
                window = _maint_key(m_item)
                saved_m = maint_map.get(window)
                if m_item.source_url.startswith(mirrored):
                    same_post = saved_m and saved_m.source_url == m_item.source_url
                    if same_post and m_item.updated_at < saved_m.updated_at:
                        continue
                    if maintenance_history is not None:
                        if not maintenance_history.observe(m_item):
                            continue
                    elif hist_game and not same_post and m_item.updated_at < history.generated_at:
                        # Standalone callers with just a v1 file have no deletion log.
                        continue
                maint_map[window] = _merge_maintenance(saved_m, m_item)

        manual_maint_forced_status: dict[tuple[str, datetime], str] = {}
        for mm in manual_maint_by_game.get(gid, []):
            region = maintenance_region_key(mm.server, mm.title)
            tmp_key = (region, mm.start_time)
            prev_m = maint_map.get(tmp_key)
            final_version = mm.version or (prev_m.version if prev_m else None)
            if mm.status is not None:
                manual_maint_forced_status[tmp_key] = mm.status
            end_time = (
                mm.end_time
                if mm.end_time is not None
                else (prev_m.end_time if prev_m else None)
            )
            end_est = (
                mm.end_time_estimated
                if mm.end_time_estimated is not None
                else (prev_m.end_time_estimated if prev_m else False)
            )
            if mm.end_time is None and any(word in mm.title for word in ("延迟", "延期", "延长")):
                end_time = None
                end_est = True
            elif mm.end_time is not None and mm.end_time_estimated is None:
                end_est = False
            maint_map[tmp_key] = MaintenanceInfo(
                game_id=gid,
                server=mm.server,
                version=final_version,
                title=mm.title,
                start_time=mm.start_time,
                end_time=end_time,
                end_time_estimated=end_est,
                compensation=_compensation(prev_m.compensation if prev_m else "", mm.compensation),
                # Status is recomputed below after applying the estimate/delay rules.
                status=mm.status or "upcoming",
                source_url=mm.source_url or (prev_m.source_url if prev_m else ""),
                updated_at=now,
            )

        transitioned_maint: list[MaintenanceInfo] = []
        for k, m_item in maint_map.items():
            end_time = m_item.end_time
            end_est = m_item.end_time_estimated
            if end_time is None and not m_item.unresolved_delay:
                end_time = m_item.start_time + timedelta(hours=default_hours)
                end_est = True

            forced_m = manual_maint_forced_status.get(k)
            m_status = (
                forced_m
                if forced_m is not None
                else compute_maintenance_status(
                    now, m_item.start_time, end_time or m_item.start_time + timedelta(days=1)
                )
            )
            candidate_m = m_item.model_copy(
                update={
                    "end_time": end_time,
                    "end_time_estimated": end_est,
                    "status": m_status,
                }
            )
            prev_hist_m = hist_maint_map.get(k)
            # Local clock transitions update the snapshot's status and generated_at,
            # but cannot serve as fresh evidence against a withdrawn announcement.
            if prev_hist_m is not None and candidate_m.model_dump(
                exclude={"updated_at", "status"}
            ) == prev_hist_m.model_dump(exclude={"updated_at", "status"}):
                candidate_m = candidate_m.model_copy(update={"updated_at": prev_hist_m.updated_at})
            elif m_item.updated_at > now:
                # Keep the adapter's observation clock up to the current time.
                candidate_m = candidate_m.model_copy(update={"updated_at": now})
            transitioned_maint.append(candidate_m)

        transitioned_maint.sort(
            key=lambda m: (-m.start_time.timestamp(), m.server, m.version or "", m.title)
        )

        # Each server needs its own latest record, even with a longer patch cycle.
        final_maint: list[MaintenanceInfo] = []
        retained_servers: set[str] = set()
        for m_item in transitioned_maint:
            ref_end = m_item.end_time or m_item.start_time
            if (
                m_item.region_key in retained_servers
                and m_item.status == "completed"
                and ref_end < (now - retention_delta)
            ):
                continue
            final_maint.append(m_item)
            retained_servers.add(m_item.region_key)

        games_out[gid] = GameData(
            name=adapter_cls.display_name,
            codes=final_codes,
            maintenance=final_maint,
        )

    result = RadarData(schema_version=1, generated_at=now, games=games_out)
    if history is not None and result.model_dump(exclude={"generated_at"}) == history.model_dump(
        exclude={"generated_at"}
    ):
        result = result.model_copy(update={"generated_at": history.generated_at})
    return result
