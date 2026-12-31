"""Plugin-only snapshot provenance. Never add these fields to either public JSON."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field

from .code_ranking import is_valid_active_code
from .config import atomic_write_text
from .merger import MaintenanceHistory, ScrapeResult
from .models import (
    ALL_SERVERS,
    CNDateTime,
    OptionalCNDateTime,
    RadarData,
    RedeemCode,
    ServerRegion,
    filter_legacy_compatible_data,
)
from .regions import item_region

SnapshotKind = Literal["full", "legacy", "custom", "direct", "unknown"]
DIRECT_GRACE = timedelta(hours=6)
KIND_LABELS = {
    "full": "完整快照", "legacy": "兼容快照", "custom": "自建快照",
    "direct": "直连", "unknown": "未知",
}


class SnapshotRejected(ValueError):
    """Only raised with a fixed, safe diagnostic. Never include the requested URL."""


class PreferCache(SnapshotRejected):
    """Keep an already checked local snapshot without advancing its sync clock."""


class BehindDirect(PreferCache):
    """The default feed is still publishing its pre-fallback version."""


def live_inventory(data: RadarData) -> set[tuple]:
    """Compare user-visible changes without treating a crawl timestamp as new evidence."""
    codes = {
        (gid, c.server, c.code, c.expire_at, c.reissue_published_at, c.rewards,
         c.channel, tuple(sorted(c.tags)))
        for gid, g in data.games.items() for c in g.codes if is_valid_active_code(c)
    }
    windows = {
        (gid, m.region_key, m.start_time, m.end_time, m.end_time_estimated,
         m.title, m.compensation)
        for gid, g in data.games.items() for m in g.maintenance if m.status != "completed"
    }
    return codes | windows


def source_key(identity: str) -> str:
    """Compare mirrors without writing private URLs, queries or credentials to disk."""
    return hashlib.sha256(identity.encode()).hexdigest()


def snapshot_kind(url: str) -> SnapshotKind:
    path = urlsplit(url).path
    if path.endswith("/latest_v2.json"):
        return "full"
    if path.endswith("/latest.json"):
        return "legacy"
    return "custom"


def direct_issues(
    results: Mapping[str, ScrapeResult], data: RadarData | None = None,
) -> list[str]:
    issues = []
    for gid, result in results.items():
        game = data.games.get(gid) if data else None
        for label, rows, partial in (
            ("兑换码", result.codes, result.code_diagnostics(game)),
            ("维护", result.maintenance, result.maintenance_issues),
        ):
            if rows is None:
                issues.append(f"{gid} {label}全源失败")
            elif partial:
                # Only expose adapter labels, never exception details, URLs or response text.
                names = [s for s in partial if re.fullmatch(r"[\w/ .-]{1,36}", s)]
                issues.append(f"{gid} {label}来源提示 {'、'.join(names) or len(partial)}")
    return issues


def direct_code_gaps(results: Mapping[str, ScrapeResult]) -> list[tuple[str, ServerRegion]]:
    """Warn on a missing inventory or total failure, not every optional comparison."""
    inventories = {"cn": "cn/Gachage", "global": "global/Prydwen"}
    return [
        (gid, server) for gid, result in results.items() for server in ALL_SERVERS
        if result.codes is None or inventories[server] in result.code_issues
    ]


def _issue_scope(row: RedeemCode) -> str:
    # Keep enough scope to recognize gaps without storing the token or user data.
    kind = "ascii" if row.code.isascii() else "cjk"
    reissue = row.reissue_published_at is not None
    token = source_key(f"{item_region(row)}:{row.code}:{reissue}")
    return f"{row.game_id}/{row.server}/{kind}/{token}"


def _issue_end(row: RedeemCode) -> datetime | None:
    if row.status == "expired" and (not row.expire_at or row.updated_at < row.expire_at):
        return row.updated_at
    return row.expire_at


def _legacy_digest(data: RadarData) -> str:
    """Compare the publisher's legacy projection independently of its publication time."""
    projected = filter_legacy_compatible_data(data)
    content = projected.model_dump(mode="json", exclude={"generated_at"})
    return source_key(json.dumps(content, ensure_ascii=False, sort_keys=True))


class SnapshotMeta(BaseModel):
    """The publication clock must survive local expiry transitions and restarts."""

    checked_at: OptionalCNDateTime = None
    published_at: OptionalCNDateTime = None
    full_at: OptionalCNDateTime = None
    direct_changed_at: OptionalCNDateTime = None
    kind: SnapshotKind = "unknown"
    # Direct collection can add individual codes without recovering the
    # Chinese entries omitted from its legacy history.
    legacy_origin: bool = False
    project: bool = False
    source: str = ""
    digest: str = ""
    full_source: str = ""
    full_digest: str = ""
    project_legacy_digest: str = ""
    versions: dict[str, CNDateTime] = Field(default_factory=dict)
    coverage: list[str] = Field(default_factory=list)
    project_games: list[str] = Field(default_factory=list)
    issues: list[str] = Field(default_factory=list)
    code_gaps: list[tuple[str, ServerRegion]] = Field(default_factory=list)
    issue_windows: dict[str, tuple[CNDateTime, OptionalCNDateTime]] = Field(default_factory=dict)
    maintenance_history: MaintenanceHistory = Field(default_factory=MaintenanceHistory)

    @property
    def has_legacy_gap(self) -> bool:
        return self.kind == "legacy" or (self.kind == "direct" and self.legacy_origin)

    def link_issues(
        self, previous: SnapshotMeta, history: RadarData | None, current: RadarData,
    ) -> None:
        """Keep the original local key only for overlapping observations of the same issue."""
        if not history or (previous.full_source and previous.full_source != self.full_source):
            return
        windows = {
            _issue_scope(row): (row.issue_started_at, _issue_end(row))
            for game in history.games.values() for row in game.codes
        }
        windows.update(previous.issue_windows)
        # A legacy feed or failed inventory cannot disprove a missing issue.
        gaps = tuple(f"{gid}/{server}/" for gid, server in self.code_gaps)
        self.issue_windows = {
            k: v for k, v in windows.items()
            if (self.has_legacy_gap and "/cjk/" in k) or k.startswith(gaps)
        }
        for game in current.games.values():
            for row in game.codes:
                key = _issue_scope(row)
                self.issue_windows.pop(key, None)
                if key not in windows:
                    continue
                start, end = windows[key]
                issued = row.issue_started_at
                if start == issued or (end and issued >= end):
                    continue
                current_end = _issue_end(row)
                if current_end and current_end <= start:
                    continue
                self.issue_windows[key] = (start, current_end)

    def with_issue_keys(self, data: RadarData) -> RadarData:
        """Annotate a read view without changing public records or their expiration clocks."""
        if not self.issue_windows:
            return data
        view = data.model_copy(deep=True)
        for game in view.games.values():
            for row in game.codes:
                if window := self.issue_windows.get(_issue_scope(row)):
                    row._local_issue_at = window[0]
        return view

    @classmethod
    def load(cls, path: Path, cache: Path) -> SnapshotMeta:
        try:
            meta = cls.model_validate_json(path.read_bytes())
            raw = cache.read_bytes()
            if meta.digest == hashlib.sha256(raw).hexdigest():
                if meta.project and meta.kind == "full" and not meta.project_legacy_digest:
                    # Upgrade an integrity-checked cache. Exclude placeholders created
                    # locally for games outside the original snapshot's coverage.
                    saved = RadarData.model_validate_json(raw)
                    if meta.coverage:
                        saved.games = {k: v for k, v in saved.games.items() if k in meta.coverage}
                    meta.project_legacy_digest = _legacy_digest(saved)
                return meta
        except (OSError, ValueError):
            pass
        return cls()

    def save(self, path: Path, cache: Path) -> None:
        self.digest = hashlib.sha256(cache.read_bytes()).hexdigest()
        if self.kind == "full":
            self.full_digest = self.digest
        atomic_write_text(path, self.model_dump_json(indent=2) + "\n")

    def previous_full(self, path: Path) -> RadarData | None:
        """Historical lookup only. Never merge missing records into an active snapshot."""
        if not self.has_legacy_gap or not self.full_at or not self.full_digest:
            return None
        try:
            raw = path.read_bytes()
            if hashlib.sha256(raw).hexdigest() == self.full_digest:
                return RadarData.model_validate_json(raw)
        except (OSError, ValueError):
            pass
        return None

    def matches_full_projection(self, legacy: RadarData) -> bool:
        return bool(
            self.kind == "full" and self.project and self.published_at
            and legacy.generated_at <= self.published_at
            and _legacy_digest(legacy) == self.project_legacy_digest
        )

    def accept(
        self, data: RadarData, *, source: str, kind: SnapshotKind, project: bool,
        known_games: set[str], now: datetime, issues: Sequence[str], full_source: str,
    ) -> SnapshotMeta:
        coverage = sorted(known_games.intersection(data.games))
        if data.schema_version != 1 or not coverage:
            raise SnapshotRejected("空快照或版本不受支持")
        # The project merger can emit a shell for every installed adapter.
        # A smaller scope may legitimately have no codes or windows at all.
        complete_catalog = len(coverage) == len(known_games) and len(coverage) > 1
        if project and complete_catalog and not any(
            data.games[gid].codes or data.games[gid].maintenance for gid in coverage
        ):
            raise SnapshotRejected("项目快照仅含空游戏清单")
        if any(
            row.game_id != gid for gid, game in data.games.items()
            for row in (*game.codes, *game.maintenance)
        ):
            raise SnapshotRejected("游戏字段不一致")
        if project and not (set(self.project_games) & known_games).issubset(coverage):
            raise SnapshotRejected("项目快照缺少已收录游戏")
        latest_allowed = now + timedelta(minutes=5)
        if data.generated_at > latest_allowed:
            raise SnapshotRejected("快照时间在未来")
        if (
            project and self.kind == "direct" and self.direct_changed_at
            and timedelta(0) <= now - self.direct_changed_at < DIRECT_GRACE
            and any(
                data.generated_at <= version <= latest_allowed
                for fmt in ("full", "legacy")
                if (version := self.versions.get(source_key(f"project/{fmt}")))
            )
        ):
            raise BehindDirect("仍为直连前的版本，暂用直连缓存")
        # Our legacy file is filtered from the full snapshot. It can keep an
        # older timestamp after Chinese-only changes, never a newer one.
        clocks = [source]
        if project and kind == "full":
            clocks.append(source_key("project/legacy"))
        for key in clocks:
            previous = self.versions.get(key)
            if previous and data.generated_at < previous <= latest_allowed:
                raise SnapshotRejected("旧版镜像")
        projection = self.project_legacy_digest
        if project and kind == "full":
            # Local expiry transitions and overrides must not alter this comparison.
            projection = _legacy_digest(data)
        elif project and kind == "legacy":
            # An older file is safe only with a matching projection. A pre-upgrade
            # direct cache may have the publication clock but no original content.
            full_time = self.versions.get(source_key("project/full"))
            if (
                full_time and data.generated_at < full_time <= latest_allowed
                and _legacy_digest(data) != projection
            ):
                raise SnapshotRejected("旧版镜像")
        same_feed = self.full_source == full_source
        return SnapshotMeta(
            checked_at=now, published_at=data.generated_at, kind=kind, source=source,
            full_source=full_source,
            full_at=data.generated_at if kind == "full" else (self.full_at if same_feed else None),
            full_digest=self.full_digest if same_feed else "",
            project_legacy_digest=projection,
            versions={**self.versions, source: data.generated_at}, project=project,
            coverage=coverage, project_games=coverage if project else self.project_games,
            maintenance_history=(
                self.maintenance_history.model_copy(deep=True)
                if same_feed or (project and self.kind == "direct") else MaintenanceHistory()
            ),
            issues=list(issues),
        )

    @property
    def notice(self) -> str:
        if not self.has_legacy_gap:
            return ""
        ref = self.full_at.strftime("%m-%d %H:%M") if self.full_at else ""
        label = (
            "兼容快照已直采补查，中文码可能不全"
            if self.kind == "direct" else "兼容数据，中文码暂无法确认"
        )
        return label + (f"（上次完整快照 {ref}）" if ref else "")
