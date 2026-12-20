from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from pydantic import ValidationError

from .adapters.base import BaseGameAdapter, compute_maintenance_status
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
    GameData,
    MaintenanceInfo,
    ManualOverride,
    RadarData,
    RedeemCode,
    ServerRegion,
    maintenance_region_key,
)


@dataclass
class ScrapeResult:
    codes: list[RedeemCode] | None = None
    maintenance: list[MaintenanceInfo] | None = None
    authoritative_code_scopes: frozenset[tuple[str, ServerRegion]] | None = None
    code_issues: tuple[str, ...] = ()
    maintenance_issues: tuple[str, ...] = ()
    expired_code_keys: frozenset[tuple[str, ServerRegion]] = frozenset()
    hold_undated_keys: frozenset[tuple[str, ServerRegion]] = frozenset()


async def run_adapter(adapter: BaseGameAdapter) -> tuple[str, ScrapeResult]:
    """Use identical per-source diagnostics and retirement evidence in CLI and direct mode."""
    result = ScrapeResult()
    adapter.source_issues.clear()
    try:
        result.codes = await adapter.fetch_codes()
        result.authoritative_code_scopes = adapter.get_succeeded_authoritative_code_scopes()
        result.expired_code_keys = frozenset(adapter.expired_code_keys)
        result.hold_undated_keys = frozenset(adapter.hold_undated_keys)
    except Exception as exc:
        logger.warning("[%s] 兑换码沿用历史：%s", adapter.game_id, format_http_error(exc))
    result.code_issues = tuple(sorted(adapter.source_issues))
    adapter.source_issues.clear()
    try:
        result.maintenance = await adapter.fetch_maintenance()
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


def _maint_key(item: MaintenanceInfo) -> str:
    if item.version:
        return f"{item.region_key}:ver:{item.version}"
    return f"{item.region_key}:start:{item.start_time.isoformat()}"


def _find_matching_maint_key(
    maint_map: dict[str, MaintenanceInfo],
    server: str,
    version: str | None,
    start_time: datetime,
) -> str | None:
    if version:
        ver_key = f"{server}:ver:{version}"
        if ver_key in maint_map:
            return ver_key
    start_key = f"{server}:start:{start_time.isoformat()}"
    if start_key in maint_map:
        existing = maint_map[start_key]
        if existing.region_key == server and not (
            version and existing.version and version != existing.version
        ):
            return start_key
    for k, existing in maint_map.items():
        if (
            existing.region_key == server
            and existing.start_time == start_time
            and not (version and existing.version and version != existing.version)
        ):
            return k
    return None


def _merge_code(existing: RedeemCode | None, incoming: RedeemCode) -> RedeemCode:
    if existing is None:
        return incoming
    return RedeemCode(
        code=incoming.code,
        game_id=incoming.game_id,
        server=incoming.server or existing.server,
        channel=incoming.channel or existing.channel,
        tags=_merge_tags(existing.tags, incoming.tags),
        rewards=incoming.rewards or existing.rewards,
        source_title=incoming.source_title or existing.source_title,
        source_url=incoming.source_url or existing.source_url,
        # Known expire_at is never overwritten by None
        expire_at=incoming.expire_at if incoming.expire_at is not None else existing.expire_at,
        status=incoming.status,
        first_seen_at=min(existing.first_seen_at, incoming.first_seen_at),
        updated_at=incoming.updated_at,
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
            return existing
    if incoming.unresolved_delay:
        compensation = incoming.compensation or existing.compensation
        if compensation.startswith("每延迟") and existing.compensation:
            compensation = "，".join(
                dict.fromkeys([*existing.compensation.split("，"), compensation])
            )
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
        compensation=incoming.compensation or existing.compensation,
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
) -> RadarData:
    """Merge historical, scraped, and manual override data with status transitions."""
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
        hist_maint_map: dict[str, MaintenanceInfo] = (
            {_maint_key(m): m for m in hist_game.maintenance} if hist_game else {}
        )

        # --- Codes ---
        auth_sources = tuple(getattr(adapter_cls, "authoritative_code_sources", ()))
        code_map: dict[tuple[str, ServerRegion], RedeemCode] = dict(hist_codes_map)
        scrape_res = scraped.get(gid)
        scraped_keys: set[tuple[str, ServerRegion]] | None = None
        scraped_active_keys: set[tuple[str, ServerRegion]] = set()
        dated_active_keys: set[tuple[str, ServerRegion]] = set()
        scraped_expired_keys: set[tuple[str, ServerRegion]] = set()
        scraped_auth_scopes: frozenset[tuple[str, ServerRegion]] | None = None
        if scrape_res is not None and scrape_res.codes is not None:
            scraped_keys = {(item.code, item.server) for item in scrape_res.codes}
            scraped_auth_scopes = scrape_res.authoritative_code_scopes
            for item in scrape_res.codes:
                code_key = (item.code, item.server)
                prev = code_map.get(code_key)
                if is_valid_active_code(item):
                    scraped_active_keys.add(code_key)
                    if item.expire_at is not None and item.expire_at > now:
                        dated_active_keys.add(code_key)
                    if prev and is_historical_code(prev) and code_key in dated_active_keys:
                        prev = prev.model_copy(
                            update={
                                "tags": [t for t in prev.tags if "往期" not in t],
                                "source_title": item.source_title,
                                "channel": item.channel,
                            }
                        )
                elif item.status == "expired":
                    scraped_expired_keys.add(code_key)
                code_map[code_key] = _merge_code(prev, item)
            # Archives may name a code originally supplied by a different source.
            # Never manufacture records from archives or override a new dated issue.
            scraped_expired_keys.update(scrape_res.expired_code_keys - dated_active_keys)

        manual_forced_status: dict[tuple[str, ServerRegion], str] = {}
        manual_keys: set[tuple[str, ServerRegion]] = set()
        for mc in manual_codes_by_game.get(gid, []):
            code_key = (mc.code, mc.server)
            prev = code_map.get(code_key)
            if mc.only_if_present:
                if prev is None:
                    continue
            else:
                manual_keys.add(code_key)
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
                tags=(
                    _merge_tags(mc.tags, ["常驻"])
                    if mc.status == "active" and mc.expire_at is None
                    and (prev is None or prev.expire_at is None)
                    else list(mc.tags) if mc.tags else (list(prev.tags) if prev else [])
                ),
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
                updated_at=(
                    mc.updated_at
                    if mc.updated_at is not None
                    else (prev.updated_at if prev else now)
                ),
            )
            code_map[code_key] = merged

        # Filter suppressed & compute status & prune expired
        final_codes: list[RedeemCode] = []
        for code_key, item in code_map.items():
            code_str, server_val = code_key
            scoped_key = f"{gid}:{server_val}:{code_str}".upper()
            if (
                code_str in suppress_set
                or f"{server_val.upper()}:{code_str}" in suppress_set
                or scoped_key in suppress_set
                or (
                    (
                        scoped_key in hold_undated
                        or (scrape_res and code_key in scrape_res.hold_undated_keys)
                    )
                    and item.expire_at is None
                    and manual_forced_status.get(code_key) != "active"
                )
            ):
                continue

            if scraped_auth_scopes is not None:
                auth_scope_covered = any(
                    srv == server_val and item.source_url.startswith(prefix)
                    for prefix, srv in scraped_auth_scopes
                )
            else:
                auth_scope_covered = bool(auth_sources) and any(
                    item.source_url.startswith(prefix) for prefix in auth_sources
                )

            retired_from_auth = (
                scraped_keys is not None
                and code_key not in scraped_keys
                and code_key not in manual_keys
                and item.expire_at is None
                and bool(item.source_url)
                and auth_scope_covered
            )
            prev_hist = hist_codes_map.get(code_key)
            was_hist_expired = prev_hist is not None and prev_hist.status == "expired"
            keep_expired_without_active_evidence = (code_key in scraped_expired_keys) or (
                was_hist_expired and (
                    code_key not in scraped_active_keys
                    or (prev_hist.expire_at is not None and code_key not in dated_active_keys)
                )
            )

            forced = manual_forced_status.get(code_key)
            is_permanent_manual = (
                code_key in manual_keys and item.expire_at is None
                and (forced == "active" or "常驻" in item.tags)
            )
            # A scoped, successful listing can renew the original TTL without
            # resetting first_seen_at. Merely re-reading v1/v2 must never renew it.
            confirmed_now = (
                item.expire_at is None
                and not is_permanent_manual
                and item.source_url.startswith(auth_sources)
                and scraped_auth_scopes is not None
                and auth_scope_covered
                and code_key in scraped_active_keys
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
            elif retired_from_auth or keep_expired_without_active_evidence:
                expiry_point = (
                    prev_hist.updated_at
                    if prev_hist is not None and prev_hist.status == "expired"
                    else now
                )
            else:
                expiry_point = ttl_origin + ttl_delta
            if status == "expired" and expiry_point < (now - retention_delta):
                continue

            tags = [t for t in item.tags if t != "在架"]
            if (
                (confirmed_now or last_check)
                and status == "active"
                and not is_permanent_manual
                and item.expire_at is None
            ):
                tags.append("在架")
            candidate = item.model_copy(update={"status": status, "tags": tags})
            if (
                prev_hist is not None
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
        maint_map: dict[str, MaintenanceInfo] = dict(hist_maint_map)
        if scrape_res is not None and scrape_res.maintenance is not None:
            for m_item in scrape_res.maintenance:
                matched_k = _find_matching_maint_key(
                    maint_map, m_item.region_key, m_item.version, m_item.start_time
                )
                existing_m = maint_map.pop(matched_k) if matched_k is not None else None
                merged_m = _merge_maintenance(existing_m, m_item)
                maint_map[_maint_key(merged_m)] = merged_m

        manual_maint_forced_status: dict[str, str] = {}
        for mm in manual_maint_by_game.get(gid, []):
            region = maintenance_region_key(mm.server, mm.title)
            matched_k = _find_matching_maint_key(maint_map, region, mm.version, mm.start_time)
            prev_m = maint_map.pop(matched_k) if matched_k is not None else None
            final_version = mm.version or (prev_m.version if prev_m else None)
            tmp_key = (
                f"{region}:ver:{final_version}"
                if final_version
                else f"{region}:start:{mm.start_time.isoformat()}"
            )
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
            if end_time is None:
                end_time = mm.start_time + timedelta(hours=default_hours)
                end_est = True
            maint_map[tmp_key] = MaintenanceInfo(
                game_id=gid,
                server=mm.server,
                version=final_version,
                title=mm.title,
                start_time=mm.start_time,
                end_time=end_time,
                end_time_estimated=end_est,
                compensation=mm.compensation or (prev_m.compensation if prev_m else ""),
                status=mm.status or compute_maintenance_status(now, mm.start_time, end_time),
                source_url=mm.source_url or (prev_m.source_url if prev_m else ""),
                updated_at=(
                    mm.updated_at
                    if mm.updated_at is not None
                    else (prev_m.updated_at if prev_m else now)
                ),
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
            if prev_hist_m is not None and candidate_m.model_dump(
                exclude={"updated_at"}
            ) == prev_hist_m.model_dump(exclude={"updated_at"}):
                candidate_m = candidate_m.model_copy(update={"updated_at": prev_hist_m.updated_at})
            else:
                candidate_m = candidate_m.model_copy(update={"updated_at": now})
            transitioned_maint.append(candidate_m)

        transitioned_maint.sort(
            key=lambda m: (-m.start_time.timestamp(), m.server, m.version or "", m.title)
        )

        # Each server needs its own latest record, even with a longer patch cycle.
        final_maint: list[MaintenanceInfo] = []
        retained_servers: set[ServerRegion] = set()
        for m_item in transitioned_maint:
            ref_end = m_item.end_time or m_item.start_time
            if (
                m_item.server in retained_servers
                and m_item.status == "completed"
                and ref_end < (now - retention_delta)
            ):
                continue
            final_maint.append(m_item)
            retained_servers.add(m_item.server)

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
