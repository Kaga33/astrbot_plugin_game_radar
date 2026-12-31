from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit, urlunsplit

import httpx

from .adapters import discover_adapters, prepare_collection
from .adapters.arknights import ArknightsAdapter
from .adapters.base import BaseGameAdapter
from .code_ranking import (
    filter_and_sort_codes,
    is_historical_code,
    is_valid_active_code,
    score_reward_value,
    sort_codes_by_reward_value,
)
from .config import CN_TZ, MANUAL_PATH, atomic_write_text, now_cn
from .delivery import DeliveryState, Preferences
from .flash_watch import FlashWatch
from .http_client import build_client, format_http_error, request_json
from .llm_parser import LLMParser
from .logger import logger
from .merger import ScrapeResult, dump_json, load_history, load_manual, merge, run_adapter
from .models import (
    ALL_SERVERS,
    EXPIRY_CONFLICT,
    GameData,
    MaintenanceInfo,
    ManualOverride,
    RadarData,
    RedeemCode,
    is_legacy_ascii_code,
)
from .project_mirrors import Backup
from .regions import (
    PRECISE_FEEDS,
    REGION_NAMES,
    SUBREGIONS,
    Scope,
    code_gap_notice,
    display_code_tags,
    excludes_region,
    in_regions,
    item_region,
    matches_region,
)
from .snapshots import (
    KIND_LABELS,
    BehindDirect,
    PreferCache,
    SnapshotMeta,
    SnapshotRejected,
    direct_code_gaps,
    direct_issues,
    live_inventory,
    snapshot_kind,
    source_key,
)
from .source_audit import source_summary
from .source_health import SourceHealth
from .upstream import DELAY_AFTER, UpstreamProbe, WorkflowCheck

DEFAULT_DATA_URL = (
    "https://raw.githubusercontent.com/Kaga33/astrbot_plugin_game_radar/data/latest.json"
)
DEFAULT_FALLBACK_DATA_URL = (
    "https://cdn.jsdelivr.net/gh/Kaga33/astrbot_plugin_game_radar@data/latest.json"
)
LEGACY_DATA_URL_MAP: dict[str, str] = {
    "https://raw.githubusercontent.com/Kaga33/astrbot_plugin_game_radar/main/data/latest.json": (
        DEFAULT_DATA_URL
    ),
    (
        "https://raw.githubusercontent.com/Kaga33/astrbot_plugin_game_radar/"
        "refs/heads/main/data/latest.json"
    ): DEFAULT_DATA_URL,
    "https://cdn.jsdelivr.net/gh/Kaga33/astrbot_plugin_game_radar@main/data/latest.json": (
        DEFAULT_FALLBACK_DATA_URL
    ),
}
REMOTE_TIMEOUT = httpx.Timeout(5.0, connect=3.0)
MIRROR_COMPARE_AGE = timedelta(minutes=90)
MIRROR_BUDGET = 1.5
BACKUP_BUDGET = 6.0
SUPPLEMENT_COOLDOWN = timedelta(hours=1)
REMOTE_FAIL_COOLDOWN = timedelta(minutes=10)
FALLBACK_FAIL_COOLDOWN = timedelta(minutes=2)
PUSH_KEY_RETENTION = timedelta(days=60)

_GITHUB_RAW_RE = re.compile(
    r"^https://raw\.githubusercontent\.com/"
    r"(?P<owner>[^/]+)/(?P<repo>[^/]+)/"
    r"(?:refs/heads/)?(?P<ref>[^/]+)/(?P<path>.+)$"
)


def derive_jsdelivr_mirror(url: str) -> str | None:
    """Derive a jsDelivr CDN mirror URL from a raw.githubusercontent.com URL."""
    # A configured query can contain credentials intended only for the original host.
    if "?" in url or "#" in url:
        return None
    match = _GITHUB_RAW_RE.match(url.strip())
    if not match:
        return None
    return (
        f"https://cdn.jsdelivr.net/gh/{match.group('owner')}/{match.group('repo')}"
        f"@{match.group('ref')}/{match.group('path')}"
    )


def derive_v2_data_url(url: str) -> str | None:
    """Derive the sibling full-snapshot latest_v2.json URL from a .../latest.json URL."""
    cleaned = url.strip()
    if not cleaned:
        return None
    try:
        parts = urlsplit(cleaned)
    except ValueError:
        return None
    if not parts.path.endswith("/latest.json"):
        return None
    v2_path = f"{parts.path[:-len('/latest.json')]}/latest_v2.json"
    return urlunsplit((parts.scheme, parts.netloc, v2_path, parts.query, parts.fragment))


def _expand_remote_fetch_urls(urls: Sequence[str]) -> list[str]:
    """Try derived latest_v2.json URLs first across configured mirrors, then original URLs."""
    expanded: list[str] = []
    seen: set[str] = set()
    for url in urls:
        v2_url = derive_v2_data_url(url)
        if v2_url and v2_url not in seen:
            seen.add(v2_url)
            expanded.append(v2_url)
    for url in urls:
        if url not in seen:
            seen.add(url)
            expanded.append(url)
    return expanded


def _is_project_snapshot(url: str) -> bool:
    """Only our own data branch, with either snapshot filename and optional raw ref."""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    clean = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
    return clean in _expand_remote_fetch_urls((
        DEFAULT_DATA_URL,
        DEFAULT_DATA_URL.replace("/data/", "/refs/heads/data/"),
        DEFAULT_FALLBACK_DATA_URL,
    ))


def _snapshot_key(url: str) -> str:
    if _is_project_snapshot(url):
        return source_key(f"project/{snapshot_kind(url)}")
    return source_key(derive_jsdelivr_mirror(url) or url)


def _public_project(urls: Sequence[str]) -> bool:
    """Only unsigned project URLs have interchangeable publishers and clocks."""
    return bool(urls) and all(
        "?" not in url and "#" not in url and _is_project_snapshot(url) for url in urls
    )


def _mirror_name(index: int, url: str) -> str:
    if _is_project_snapshot(url):
        host = "jsDelivr" if url.startswith("https://cdn.jsdelivr.net/") else "Raw"
    else:
        host = f"候选 {index + 1}"
    try:
        return f"{host} {KIND_LABELS[snapshot_kind(url)]}"
    except ValueError:
        return host


def _project_backups(urls: Sequence[str]) -> dict[int, Backup]:
    if not _public_project(urls):
        return {}
    # One slot per distinct format and transport, even with multiple raw refs.
    originals = {}
    for url in urls:
        originals.setdefault(snapshot_kind(url), url)
    paths = (Backup(url, pinned) for url in originals.values() for pinned in (False, True))
    return dict(enumerate(paths, start=len(urls)))


def _remote_labels(urls: Sequence[str]) -> dict[int, str]:
    expanded = _expand_remote_fetch_urls(urls)
    labels = {i: _mirror_name(i, url) for i, url in enumerate(expanded)}
    labels.update({i: item.label for i, item in _project_backups(expanded).items()})
    return labels


def _parse_data_urls(raw: str) -> list[str]:
    rewritten: list[str] = []
    seen: set[str] = set()
    for part in re.split(r"[\s,]+", raw or ""):
        token = part.strip()
        if not token:
            continue
        mapped = LEGACY_DATA_URL_MAP.get(token, token)
        if mapped not in seen:
            seen.add(mapped)
            rewritten.append(mapped)
    urls = rewritten or [DEFAULT_DATA_URL]
    if len(urls) == 1:
        mirror = derive_jsdelivr_mirror(urls[0])
        if mirror and mirror not in urls:
            urls.append(mirror)
    return urls

GAME_ALIASES: dict[str, str] = {
    "鸣潮": "wuthering_waves",
    "mc": "wuthering_waves",
    "ww": "wuthering_waves",
    "wuthering": "wuthering_waves",
    "wuthering_waves": "wuthering_waves",
    "绝区零": "zzz",
    "zzz": "zzz",
    "绝": "zzz",
    "原神": "genshin",
    "ys": "genshin",
    "gi": "genshin",
    "genshin": "genshin",
    "崩坏：星穹铁道": "hsr",
    "崩坏星穹铁道": "hsr",
    "星穹铁道": "hsr",
    "星铁": "hsr",
    "崩铁": "hsr",
    "铁道": "hsr",
    "hsr": "hsr",
    "战双帕弥什": "pgr",
    "战双": "pgr",
    "帕弥什": "pgr",
    "pgr": "pgr",
    "胜利女神：妮姬": "nikke",
    "胜利女神": "nikke",
    "妮姬": "nikke",
    "nikke": "nikke",
    "蔚蓝档案": "blue_archive",
    "碧蓝档案": "blue_archive",
    "ba": "blue_archive",
    "blue_archive": "blue_archive",
    "明日方舟": "arknights",
    "方舟": "arknights",
    "粥": "arknights",
    "ak": "arknights",
    "arknights": "arknights",
    "明日方舟：终末地": "endfield",
    "终末地": "endfield",
    "zmd": "endfield",
    "endfield": "endfield",
    "异环": "nte",
    "yh": "nte",
    "nte": "nte",
    "neverness": "nte",
    "neverness_to_everness": "nte",
}

SERVER_ALIASES: dict[str, Scope | None] = {
    "": None,
    "all": None,
    "全部": None,
    "全服": None,
    "所有": None,
    "双服": None,
    "全区服": None,
    "cn": "cn",
    "国服": "cn",
    "国": "cn",
    "简中": "cn",
    "官服": "cn",
    "中服": "cn",
    "global": "global",
    "国际服": "global",
    "国际": "global",
    "外服": "global",
    "海外服": "global",
    "os": "global",
    "日服": "jp",
    "jp": "jp",
    "台服": "tw",
    "tw": "tw",
    "韩服": "kr",
    "kr": "kr",
    "美服": "us",
    "us": "us",
    "亚服": "asia",
    "asia": "asia",
}

ALL_TARGET_TOKENS = frozenset(key for key, value in SERVER_ALIASES.items() if value is None)

_SERVER_SUFFIXES: tuple[str, ...] = tuple(
    sorted((k for k in SERVER_ALIASES if k), key=len, reverse=True)
)

_STATUS_TEXT = {
    "upcoming": "🟡 即将开始",
    "ongoing": "🔴 维护中",
    "completed": "🟢 已完成",
}


def _build_alias_map(adapters: Sequence[type[BaseGameAdapter]]) -> dict[str, str]:
    alias_map = dict(GAME_ALIASES)
    for adapter in adapters:
        alias_map[adapter.game_id.lower()] = adapter.game_id
        alias_map[adapter.display_name.lower()] = adapter.game_id
        for alias in getattr(adapter, "aliases", ()):
            cleaned = str(alias).strip().lower()
            if cleaned:
                alias_map[cleaned] = adapter.game_id
    return alias_map


def _supported_servers_for(
    game_id: str,
    adapters: Sequence[type[BaseGameAdapter]],
) -> list[Scope]:
    for adapter in adapters:
        if adapter.game_id == game_id:
            srvs = tuple(getattr(adapter, "supported_servers", ALL_SERVERS))
            if srvs:
                return list(srvs)
    return list(ALL_SERVERS)


def _canonical_servers(
    servers: Sequence[Scope],
    allowed: Sequence[Scope] = ALL_SERVERS,
) -> list[Scope]:
    allowed_set = set(allowed)
    selected = {s for s in servers if s in allowed_set}
    if "global" in allowed_set and "global" not in selected:
        selected.update(s for s in servers if s in SUBREGIONS)
    return [s for s in REGION_NAMES if s in selected]


def resolve_game_id(
    query: str | None,
    adapters: Sequence[type[BaseGameAdapter]] | None = None,
) -> str | None:
    """Resolve user-provided game name or alias to canonical game_id, or None for all."""
    raw = (query or "").strip()
    lowered = raw.lower()
    if lowered in ALL_TARGET_TOKENS:
        return None

    adapter_list = list(adapters) if adapters is not None else discover_adapters()
    alias_map = _build_alias_map(adapter_list)
    if lowered in alias_map:
        return alias_map[lowered]

    supported = "、".join(f"{a.display_name}({a.game_id})" for a in adapter_list)
    raise ValueError(f"未识别的游戏：{raw}。当前支持：{supported}")


def resolve_server(query: str | None) -> Scope | None:
    """Preserve explicitly requested regions without changing the public server field."""
    raw = (query or "").strip()
    lowered = raw.lower()
    if lowered in SERVER_ALIASES:
        return SERVER_ALIASES[lowered]
    raise ValueError(f"未识别的区服：{raw}。支持：国服 (cn)、国际服 (global)、全服 (all)")


def _parse_single_token(
    token: str,
    adapter_list: Sequence[type[BaseGameAdapter]],
) -> tuple[str | None, Scope | None, bool]:
    """Parse one token into (game_id, server, has_explicit_server)."""
    raw = token.strip()
    lowered = raw.lower()
    alias_map = _build_alias_map(adapter_list)

    if lowered in SERVER_ALIASES:
        return None, SERVER_ALIASES[lowered], True

    if lowered in alias_map:
        return alias_map[lowered], None, False

    for suffix in _SERVER_SUFFIXES:
        if lowered.endswith(suffix) and len(lowered) > len(suffix):
            prefix = lowered[: len(lowered) - len(suffix)].strip()
            if prefix in alias_map:
                return alias_map[prefix], SERVER_ALIASES[suffix], True

    # Only the last separator can delimit the region in e.g. 崩坏：星穹铁道/global.
    last_sep = max(raw.rfind(sep) for sep in (":", "：", "/"))
    if last_sep >= 0:
        left, right = raw.rsplit(raw[last_sep], 1)
        if not left.strip() or not right.strip():
            raise ValueError(f"无法解析的订阅/查询条目：{raw}")
        gid = resolve_game_id(left, adapters=adapter_list)
        if gid is None:
            raise ValueError(f"无法解析的游戏名称：{left}")
        return gid, resolve_server(right), True

    supported = "、".join(f"{a.display_name}({a.game_id})" for a in adapter_list)
    raise ValueError(f"未识别的游戏或区服：{raw}。当前支持：{supported}")


def parse_game_and_server(
    query: str | None = None,
    server: str | None = None,
    adapters: Sequence[type[BaseGameAdapter]] | None = None,
) -> tuple[str | None, Scope | None]:
    """Parse flexible '[game] [server]' inputs into (game_id, server)."""
    adapter_list = list(adapters) if adapters is not None else discover_adapters()
    raw_query = (query or "").strip()
    raw_server = (server or "").strip()

    if raw_server:
        srv = resolve_server(raw_server)
        if raw_query.lower() in ALL_TARGET_TOKENS:
            return None, srv
        gid, embedded, explicit = _parse_single_token(raw_query, adapter_list)
        if explicit and embedded != srv:
            raise ValueError(f"区服参数冲突：{raw_query} 与 {raw_server}。")
        return gid, srv

    if raw_query.lower() in ALL_TARGET_TOKENS:
        return None, None

    tokens = [tok for tok in re.split(r"[\s,，、]+", raw_query) if tok]
    if len(tokens) == 1:
        gid, srv, _ = _parse_single_token(tokens[0], adapter_list)
        return gid, srv

    if len(tokens) == 2:
        g0, s0, exp0 = _parse_single_token(tokens[0], adapter_list)
        g1, s1, exp1 = _parse_single_token(tokens[1], adapter_list)
        if g0 is not None and g1 is None and (not exp0 or s0 == s1):
            return g0, s1
        if g1 is not None and g0 is None and (not exp1 or s1 == s0):
            return g1, s0
        raise ValueError(
            f"无法同时解析两个游戏或冲突参数：{raw_query}。"
            "单次查询请传入 `[游戏] [区服]`，例如：鸣潮 国服。"
        )

    raise ValueError("参数过多，单次查询最多支持 `[游戏] [区服]`。")


def parse_subscription_targets(
    raw: str | None,
    *,
    default_games: Sequence[str] = (),
    adapters: Sequence[type[BaseGameAdapter]] | None = None,
) -> dict[str, list[Scope]]:
    """Parse batch subscription expressions such as '鸣潮 原神全服 明日方舟国际服'."""
    adapter_list = list(adapters) if adapters is not None else discover_adapters()
    cleaned = (raw or "").strip()

    if cleaned.lower() in ALL_TARGET_TOKENS:
        defaults: dict[str, list[Scope]] = {}
        for item in default_games:
            gid = resolve_game_id(item, adapters=adapter_list)
            if gid is not None:
                defaults[gid] = _supported_servers_for(gid, adapter_list)
        return defaults

    tokens = [tok for tok in re.split(r"[\s,，、]+", cleaned) if tok]
    entries: list[list[object]] = []  # [gid, server, explicit_server]

    for tok in tokens:
        gid, srv, explicit = _parse_single_token(tok, adapter_list)
        if gid is not None:
            entries.append([gid, srv, explicit])
            continue

        # Pure server token modifies the immediately preceding game
        if not entries:
            raise ValueError(
                f"请先指定要订阅的游戏名称，再附带区服：{tok}（例如：/radar sub 鸣潮 {tok}）"
            )
        prev = entries[-1]
        if not bool(prev[2]):
            prev[1] = srv
            prev[2] = True
        else:
            entries.append([prev[0], srv, True])

    merged: dict[str, set[Scope]] = {}
    for entry_gid, entry_srv, _ in entries:
        gid_str = str(entry_gid)
        allowed = _supported_servers_for(gid_str, adapter_list)
        bucket = merged.setdefault(gid_str, set())
        if entry_srv is None:
            bucket.update(allowed)
        elif entry_srv in allowed or entry_srv in PRECISE_FEEDS.get(gid_str, ()):
            bucket.add(entry_srv)
        elif entry_srv in SUBREGIONS:
            raise ValueError(
                f"该游戏暂不支持精确订阅{REGION_NAMES[entry_srv]}，未修改订阅。"
                "如需国际服全范围，请明确指定“国际服”。"
            )
        else:
            raise ValueError(f"{gid_str} 暂不支持区服：{REGION_NAMES[entry_srv]}")

    return {
        gid: _canonical_servers(list(srvs), _supported_servers_for(gid, adapter_list))
        for gid, srvs in merged.items()
    }


class RadarService:
    """Pure Python service managing radar fetching, caching, and fallback."""

    def __init__(
        self,
        data_dir: Path,
        *,
        fetch_mode: Literal["auto", "direct", "remote"] = "auto",
        data_url: str = DEFAULT_DATA_URL,
        cache_ttl_minutes: int = 15,
        enable_delay_fallback: bool = False,
        llm_parser: LLMParser | None = None,
        bundled_latest_path: Path | None = None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.cache_path = self.data_dir / "cache.json"
        self.meta_path = self.data_dir / "cache_meta.json"
        self.full_path = self.data_dir / "cache_full.json"
        self.snapshot = SnapshotMeta.load(self.meta_path, self.cache_path)
        self.last_attempt: datetime | None = None
        self.watch: FlashWatch | None = None
        self.global_watch: FlashWatch | None = None
        self._upstream = UpstreamProbe()
        self.sync_errors: list[str] = []
        self.manual_path = self.data_dir / "manual_override.json"
        self.fetch_mode = fetch_mode
        self.data_url = data_url.strip() or DEFAULT_DATA_URL
        self.data_urls = _parse_data_urls(self.data_url)
        self.enable_delay_fallback = (
            enable_delay_fallback and fetch_mode == "auto" and _public_project(self.data_urls)
        )
        self.health_path = self.data_dir / "source_health.json"
        self.health = SourceHealth.load(self.health_path, source_key("\n".join(self.data_urls)))
        # A newly configured feed must never serve the previous publisher's fresh
        # cache. Older installs without any metadata still get a read-only fallback.
        sources = {_snapshot_key(url) for url in _expand_remote_fetch_urls(self.data_urls)}
        # Direct fallback can retain records from the previous publisher. Bind that
        # combination to its configured sources even if the last check was direct.
        self._direct_source = source_key("direct/" + "/".join(sorted(sources)))
        if self.snapshot.kind == "direct":
            matches = fetch_mode != "remote" and self.snapshot.source == self._direct_source
        else:
            matches = (
                not self.snapshot.source or self.snapshot.source in sources
                or (self.snapshot.project and self.snapshot.full_source in sources)
            )
        self._use_disk = matches and (bool(self.snapshot.digest) or not self.meta_path.exists())
        if not self._use_disk:
            self.snapshot = SnapshotMeta()
        raw_tokens = [part.strip() for part in re.split(r"[\s,]+", self.data_url) if part.strip()]
        if any(tok in LEGACY_DATA_URL_MAP for tok in raw_tokens):
            logger.info(
                "检测到旧版 data_url（main/data/latest.json），已自动迁移至 data 分支地址：%s",
                DEFAULT_DATA_URL,
            )
        self.cache_ttl = timedelta(minutes=max(0, cache_ttl_minutes))
        self.llm_parser = llm_parser
        self.bundled_latest_path = bundled_latest_path

        self._lock = asyncio.Lock()
        self._memory_data: RadarData | None = None
        self._memory_fetched_at: datetime | None = None
        self._remote_failed_at: datetime | None = None
        self._fallback_served_at: datetime | None = None
        self._use_shipped_rules = self.fetch_mode == "direct" or all(
            _is_project_snapshot(url) for url in self.data_urls
        )
        if self.snapshot.kind != "unknown":
            self._use_shipped_rules = self.snapshot.project or self.snapshot.kind == "direct"

    def _load_manual_safe(
        self, snapshot: RadarData | None = None, *, now: datetime | None = None
    ) -> ManualOverride:
        """Layer user corrections over the shipped, read-only rules.

        Direct runs also need standalone manual entries. For published snapshots
        only correct entries actually present, never re-insert one a publisher
        has removed or apply our defaults to an independently maintained fork.
        """
        def read(path: Path) -> ManualOverride:
            try:
                return load_manual(path)
            except ValueError as exc:
                logger.warning("读取人工兜底文件失败，已忽略：%s", exc)
                return ManualOverride()

        local = read(self.manual_path)
        # User deadlines are binding, even when a publisher later reuses that code.
        # Only mark the in-memory copy. The data directory belongs to the user.
        now = now or now_cn()
        for item in local.codes:
            if item.status is None and item.expire_at is not None and item.expire_at <= now:
                item.status = "expired"
        if snapshot is not None and not self._use_shipped_rules:
            return local

        shipped = read(MANUAL_PATH)
        present = set()
        disputed = set()
        if snapshot is not None:
            for gid, game in snapshot.games.items():
                for row in game.codes:
                    key = (gid, row.server, row.code)
                    if row.status == "active":
                        present.add(key)
                    elif (
                        row.expire_at is None and EXPIRY_CONFLICT in row.tags
                        and "来源冲突暂缓" in row.tags and "已归档" not in row.tags
                        and not is_historical_code(row)
                    ):
                        disputed.add(key)
        custom = {(c.game_id, c.server, c.code) for c in local.codes}
        defaults = [
            c for c in shipped.codes
            if (c.game_id, c.server, c.code) not in custom
            and (
                snapshot is None or (c.game_id, c.server, c.code) in present
                or (
                    (c.game_id, c.server, c.code) in disputed and c.only_if_present
                    and c.source_url and c.expire_at and c.expire_at > now
                )
            )
        ]
        return ManualOverride(
            codes=[*defaults, *local.codes],
            maintenance=[*(shipped.maintenance if snapshot is None else []), *local.maintenance],
            suppress_codes=[*shipped.suppress_codes, *local.suppress_codes],
            hold_undated=[*shipped.hold_undated, *local.hold_undated],
        )

    def lookup_rules(self, code: str) -> ManualOverride | None:
        """Explain omissions from project feeds without publishing local overrides."""
        if not self._use_shipped_rules:
            return None
        try:
            local = load_manual(self.manual_path)
            shipped = load_manual(MANUAL_PATH)
        except ValueError:
            return None
        if any(c.code == code for c in local.codes) or any(
            key.rsplit(":", 1)[-1] == code for key in (*local.suppress_codes, *local.hold_undated)
        ):
            return None
        return shipped

    def get_last_checked_at(self) -> datetime | None:
        """Return timestamp of the latest successful sync (memory or local cache mtime)."""
        if self._memory_fetched_at is not None:
            return self._memory_fetched_at
        if self.snapshot.checked_at is not None:
            return self.snapshot.checked_at
        if self._use_disk and self.cache_path.exists():
            try:
                mtime = self.cache_path.stat().st_mtime
                return datetime.fromtimestamp(mtime, tz=CN_TZ).replace(microsecond=0)
            except OSError:
                return None
        return None

    def _is_cache_fresh(self, now: datetime) -> bool:
        if self.cache_ttl <= timedelta(0):
            return False
        fetched_at = self.get_last_checked_at()
        if fetched_at is None:
            return False
        return timedelta(0) <= now - fetched_at < self.cache_ttl

    def _save_cache(self, data: RadarData, now: datetime) -> None:
        self._memory_data = data
        self._memory_fetched_at = now
        try:
            if self.snapshot.kind == "full":
                dump_json(data, self.full_path)
            dump_json(data, self.cache_path)
            self.snapshot.save(self.meta_path, self.cache_path)
            self._use_disk = True
        except OSError as exc:
            logger.warning("写入缓存 %s 失败：%s", self.cache_path, exc)

    async def _fetch_remote(self, now: datetime) -> RadarData:
        candidate_urls = _expand_remote_fetch_urls(self.data_urls)
        project_only = _public_project(candidate_urls)
        adapters = discover_adapters()
        known_games = {adapter.game_id for adapter in adapters}
        errors: dict[int, str] = {}
        rate_limited: set[str] = set()
        skip_comparison: set[str] = set()
        behind = False
        candidates: dict[int, tuple[RadarData, SnapshotMeta]] = {}
        coverage: set[str] = set()
        backups = _project_backups(candidate_urls)
        mirrors = self.health.mirrors
        sha: str | None = None
        cooling = not mirrors.due(now)

        def rank(i: int) -> tuple[datetime, bool, int]:
            data, meta = candidates[i]
            return data.generated_at, meta.kind == "full", -i

        def fresh_full() -> bool:
            if not candidates:
                return False
            stamp, full, _ = rank(max(candidates, key=rank))
            return full and now - stamp <= MIRROR_COMPARE_AGE

        async def read(
            index: int, *, compare: bool = False, deadline: float | None = None,
        ) -> None:
            nonlocal behind
            backup = backups.get(index)
            url = backup.original if backup else candidate_urls[index]
            target = backup.url(sha or "") if backup else url
            if project_only:
                host = urlsplit(target).netloc
                # A 403 can be path-specific. Keep normal fallback to other
                # candidates, but skip optional comparisons on that host.
                if host in rate_limited or (compare and host in skip_comparison):
                    return
            try:
                if backup:
                    async with asyncio.timeout_at(deadline):
                        raw = await mirrors.read(client, target, now)
                else:
                    async with asyncio.timeout(MIRROR_BUDGET if compare else None):
                        raw = await request_json(
                            client, "GET", url, max_retries=0, timeout=REMOTE_TIMEOUT,
                        )
                candidate = RadarData.model_validate(raw)
                if backup and snapshot_kind(url) == "legacy" and any(
                    not is_legacy_ascii_code(row.code)
                    for game in candidate.games.values() for row in game.codes
                ):
                    raise SnapshotRejected("兼容快照含非兼容码")
                meta = self.snapshot.accept(
                    candidate, source=_snapshot_key(url), kind=snapshot_kind(url),
                    project=_is_project_snapshot(url),
                    full_source=_snapshot_key(derive_v2_data_url(url) or url),
                    known_games=known_games, now=now, issues=(),
                )
                if not coverage.issubset(meta.coverage):
                    raise SnapshotRejected("项目快照缺少已收录游戏")
                candidates[index] = (candidate, meta)
            except Exception as exc:
                # Never expose configured URLs, validation input or response bodies.
                reason = type(exc).__name__
                if isinstance(exc, httpx.HTTPStatusError):
                    status = exc.response.status_code
                    reason = f"HTTP {status}"
                    if project_only and status == 429:
                        rate_limited.add(host)
                    elif project_only and status == 403:
                        skip_comparison.add(host)
                elif isinstance(exc, SnapshotRejected):
                    reason = str(exc)
                    behind |= isinstance(exc, BehindDirect)
                errors[index] = reason
                logger.debug("远程快照候选 %d 读取失败：%s", index + 1, reason)

        async def compare_backups() -> None:
            nonlocal sha
            mirrors.checked = now
            loop = asyncio.get_running_loop()
            deadline = loop.time() + BACKUP_BUDGET
            for i, backup in backups.items():
                if fresh_full() or not mirrors.available(now) or loop.time() >= deadline:
                    break
                if snapshot_kind(backup.original) == "legacy" and any(
                    meta.kind == "full" and backups[j].pinned == backup.pinned
                    for j, (_, meta) in candidates.items() if j in backups
                ):
                    # The publisher derives the legacy file from the full file.
                    continue
                if backup.pinned:
                    if "cdn.jsdelivr.net" in rate_limited | skip_comparison:
                        continue
                    if sha is None:
                        try:
                            async with asyncio.timeout_at(deadline):
                                sha = await mirrors.commit(client, now)
                        except Exception as exc:
                            logger.debug("无法核对数据分支提交：%s", type(exc).__name__)
                            sha = ""
                    if not sha or loop.time() >= deadline:
                        continue
                await read(i, compare=True, deadline=deadline)
                if candidates:
                    coverage.update(candidates[max(candidates, key=rank)][1].coverage)

        async with build_client() as client:
            for index in range(len(candidate_urls)):
                await read(index)
                if index not in candidates:
                    continue
                # An unchanged snapshot can be healthy. Keep it if no newer
                # validated publication arrives within the extra time budget.
                first, base = candidates[index]
                coverage.update(base.coverage)
                if project_only and now - first.generated_at > MIRROR_COMPARE_AGE:
                    await asyncio.gather(*(
                        read(i, compare=True) for i in range(index + 1, len(candidate_urls))
                    ))
                break
            if backups and not fresh_full() and not cooling:
                if candidates:
                    coverage.update(candidates[max(candidates, key=rank)][1].coverage)
                await compare_backups()

        issues = [f"候选 {i + 1} ({reason})" for i, reason in sorted(errors.items())]
        for i in errors:
            self.health.record(f"remote/{i}", now, success=False)
        for i, (candidate, _) in candidates.items():
            self.health.record(
                f"remote/{i}", now, success=True, published=candidate.generated_at,
            )
        if not candidates:
            self.sync_errors = issues
            if behind:
                raise BehindDirect("远程尚未更新")
            raise RuntimeError("远程快照不可用：" + "、".join(issues))

        # Never mix rows from independently cached files. On a tie prefer
        # Chinese-code coverage, then configured order, not response speed.
        winner = max(candidates, key=rank)
        remote_data, meta = candidates[winner]
        if (
            cooling and self.health.selected in backups and meta.kind == "legacy"
            and self.snapshot.matches_full_projection(remote_data)
            and self._cached_data() is not None
        ):
            self.sync_errors = [*issues, "备用读取暂缓，兼容版内容未变，沿用完整缓存"]
            raise PreferCache("继续使用完整缓存")
        self.health.selected = winner
        meta.issues = issues
        self._remote_failed_at = None
        self._use_shipped_rules = meta.project
        data = merge(
            history=remote_data,
            scraped={},
            manual=self._load_manual_safe(remote_data, now=now),
            adapters=adapters,
            now=now,
            maintenance_history=meta.maintenance_history,
        )
        self.snapshot = meta
        return data

    async def _fetch_direct(
        self, history: RadarData | None, now: datetime, *, supplemental: bool = False,
    ) -> RadarData:
        adapters = discover_adapters()
        scraped: dict[str, ScrapeResult] = {}

        async with build_client() as client:
            client = self.health.backoff.wrap(client, now)
            llm = None if supplemental else self.llm_parser
            instances = [cls(client=client, llm=llm, now=now) for cls in adapters]
            prepare_collection(instances)
            results = await asyncio.gather(*(run_adapter(inst) for inst in instances))
            for gid, res in results:
                scraped[gid] = res
                self.health.direct(gid, res, now)
            if self.global_watch:
                for instance in instances:
                    if isinstance(instance, ArknightsAdapter):
                        await self.global_watch.check(now_cn(), direct=instance)
                        break

        if all(r.codes is None and r.maintenance is None for r in scraped.values()):
            self.sync_errors.extend(direct_issues(scraped))
            raise RuntimeError("所有游戏数据源直连抓取均失败")

        self._use_shipped_rules = True
        manual = self._load_manual_safe(now=now)
        observations = self.snapshot.maintenance_history.model_copy(deep=True)
        data = merge(
            history=history,
            scraped=scraped,
            manual=manual,
            adapters=adapters,
            now=now,
            maintenance_history=observations,
        )
        changed_at = self.snapshot.direct_changed_at
        if (
            self.fetch_mode == "auto" and history and self.snapshot.versions
            and all(_is_project_snapshot(url) for url in self.data_urls)
        ):
            # Recompute expiry and local overrides on both sides. A clock tick
            # alone is no reason to defer switching back to the project feed.
            local = merge(history, {}, manual, adapters, now)
            if live_inventory(data) != live_inventory(local):
                changed_at = now
        self.snapshot = SnapshotMeta(
            checked_at=now, published_at=data.generated_at, kind="direct",
            legacy_origin=(
                history is not None and self.fetch_mode == "auto" and self.snapshot.has_legacy_gap
            ),
            issues=direct_issues(scraped, data),
            code_gaps=direct_code_gaps(scraped),
            maintenance_history=observations,
            direct_changed_at=changed_at,
            source=self._direct_source,
            project_legacy_digest=self.snapshot.project_legacy_digest,
            versions=self.snapshot.versions, full_at=self.snapshot.full_at,
            full_source=self.snapshot.full_source, full_digest=self.snapshot.full_digest,
            project_games=self.snapshot.project_games,
        )
        return data

    async def get_data(self, *, force_refresh: bool = False) -> tuple[RadarData, str]:
        """Fetch RadarData with caching, mode fallback, and status refresh."""
        async with self._lock:
            try:
                data, source = await self._read_data(force_refresh=force_refresh)
                return self._present(data, source), source
            finally:
                # A failed collection must not advance the cache's successful
                # sync time, but it still counts towards consecutive failures.
                self.health.save(self.health_path)

    def _cached_data(self) -> RadarData | None:
        if self._memory_data is not None:
            return self._memory_data
        cached = load_history(self.cache_path) if self._use_disk else None
        return cached if cached and cached.games and cached.schema_version == 1 else None

    def previous_full(self) -> RadarData | None:
        return self.snapshot.previous_full(self.full_path)

    def cached_view(self) -> RadarData | None:
        """Re-evaluate the last complete write while a network refresh holds the lock.

        This path must remain synchronous. On the event loop, cache and metadata
        are replaced together between awaits. Never advance a sync clock here.
        """
        data = self._cached_data()
        if data is None:
            return None
        now = now_cn()
        data = merge(
            data, {}, self._load_manual_safe(data, now=now), discover_adapters(), now,
        )
        return self._present(data, "cache")

    async def local_data(self) -> tuple[RadarData, str] | None:
        """Advance known windows and deadlines without starting a network request."""
        async with self._lock:
            data = self.cached_view()
            if data is None:
                return None
            return data, "stale" if self._fallback_served_at else "cache"

    def _present(self, data: RadarData, source: str) -> RadarData:
        meta = self.snapshot
        if source != "bundled":
            data = meta.with_issue_keys(data)
        if source != "bundled" and meta.kind == "direct" and (meta.code_gaps or meta.legacy_origin):
            data = data.model_copy()
            data._snapshot_notice = meta.notice
            data._code_gaps = {
                (gid, server): data.games[gid].name
                for gid, server in meta.code_gaps if gid in data.games
            }
        if source != "bundled" and meta.coverage:
            # The shared merger creates placeholders for every installed adapter.
            # Do not advertise absent games as healthy for partial custom feeds.
            games = {
                gid: game for gid, game in data.games.items()
                if gid in meta.coverage or game.codes or game.maintenance
            }
            data = data.model_copy(update={"games": games})
            data._snapshot_notice = meta.notice
            if meta.published_at != data.generated_at:
                data._published_at = meta.published_at
        if self.fetch_mode != "remote":
            for watch in (self.watch, self.global_watch):
                if watch:
                    data = watch.overlay(
                        data, now_cn(), withdrawals=meta.maintenance_history.withdrawn,
                    )
        return data

    async def _check_upstream(self, now: datetime) -> WorkflowCheck:
        if not self.health.mirrors.available(now):
            return WorkflowCheck(
                now, ("GitHub API 访问受限，暂缓查询云端任务。",), available=False,
            )
        result = await self._upstream.check(now)
        if result.limited:
            self.health.limit_api(result.checked_at)
            self.health.save(self.health_path)
        return result

    async def upstream_report(self) -> str:
        if self.fetch_mode == "direct" or not _public_project(self.data_urls):
            return "当前为直连或自建数据源，未查询项目的 GitHub 更新任务。"
        return (await self._check_upstream(now_cn())).report()

    def source_report(self, query: str = "") -> str:
        adapters = discover_adapters()
        game_id = resolve_game_id(query, adapters)
        labels = {}
        if not game_id:
            for i, label in _remote_labels(self.data_urls).items():
                labels[f"remote/{i}"] = label
        for cls in adapters:
            if game_id and game_id != cls.game_id:
                continue
            labels[f"{cls.game_id}/codes"] = f"{cls.display_name} 兑换码"
            labels[f"{cls.game_id}/maintenance"] = f"{cls.display_name} 维护"
        report = self.health.report(labels, game=game_id)
        if not game_id:
            return "\n".join([report, *self.health.backoff.report(now_cn())])
        return report

    def diagnostics(self, *, upstream: str = "") -> list[str]:
        """Safe to show in a group. No configured URLs, exception bodies or session IDs."""
        meta = self.snapshot
        changed = meta.published_at or getattr(self._memory_data, "generated_at", None)
        lines = [
            f"模式 {self.fetch_mode} · 数据 {KIND_LABELS[meta.kind]}",
            f"最近尝试 {_fmt_dt(self.last_attempt or meta.checked_at)}",
            f"最近成功同步 {_fmt_dt(self.get_last_checked_at())}",
            f"内容变更 {_fmt_dt(changed)}",
        ]
        selected = self.health.selected
        labels = _remote_labels(self.data_urls)
        if selected in labels:
            lines.append(f"上次采用的远程来源 {labels[selected]}")
        lines.extend(self.health.backoff.report(now_cn()))
        if self.enable_delay_fallback:
            last = self.health.last_supplement
            lines.append(
                f"云端延迟补查 {last:%m-%d %H:%M} · {self.health.supplement_result}"
                if last else "云端延迟补查已开启，尚未触发"
            )
        if meta.has_legacy_gap:
            lines.append(meta.notice)
        if (data := self._cached_data()) and (summary := source_summary(data, now_cn())):
            lines.append(summary)
        if meta.kind == "direct":
            lines.append(f"直连检查 {_fmt_dt(meta.checked_at)}")
        if upstream:
            lines.append(upstream)
        elif meta.kind != "direct":
            lines.append("上游最近检查时间未知，内容未变时不会更新快照时间。")
        for label, watch in (("国服闪断", self.watch), ("国际服短维护", self.global_watch)):
            if not watch:
                continue
            state = watch.state
            lines.append(
                f"方舟{label} · 最近检查 {_fmt_dt(state.checked_at)}"
                f" · 下次最早 {_fmt_dt(state.next_at)}"
            )
            if state.issue:
                lines.append(f"公告异常 {state.issue}")
            if timing := watch.timing(now_cn()):
                lines.append(timing)
        issues = list(dict.fromkeys([*self.sync_errors, *meta.issues]))
        if issues:
            lines.append(f"候选或来源异常 {len(issues)} 项")
            lines.extend(issues[:6])
        return lines

    async def _supplement_if_delayed(
        self, history: RadarData, now: datetime,
    ) -> RadarData | None:
        """A slow publisher clock alone is not evidence that collection stopped."""
        if not self.enable_delay_fallback or not _public_project(self.data_urls):
            return None
        previous = self.snapshot
        published = max(previous.versions.values(), default=now)
        if now - published < DELAY_AFTER:
            return None
        last = self.health.last_supplement
        if last and timedelta(0) <= now - last < SUPPLEMENT_COOLDOWN:
            return None
        try:
            check = await self._check_upstream(now)
        except Exception as exc:
            logger.warning("暂时无法核对云端延迟，跳过补查：%s", type(exc).__name__)
            return None
        if not check.available or not check.delayed:
            return None
        # Reserve before the first network request. Reloading the plugin or
        # forcing a refresh must not cause another crawl in the same hour.
        self.health.supplement(now, "未完成")
        self.health.save(self.health_path)
        try:
            data = await self._fetch_direct(history, now, supplemental=True)
        except Exception as exc:
            self.health.supplement(now, "失败")
            logger.warning("云端延迟补查失败，保留原数据：%s", type(exc).__name__)
            return None
        self.health.supplement(now, "已完成")
        self.snapshot.link_issues(previous, history, data)
        self._fallback_served_at = None
        self._save_cache(data, now)
        return data

    async def _read_data(self, *, force_refresh: bool) -> tuple[RadarData, str]:
        now = now_cn()
        adapters = discover_adapters()
        existing = self._cached_data()
        previous = self.snapshot

        def refresh(snapshot: RadarData) -> RadarData:
            return merge(
                history=snapshot, scraped={}, manual=self._load_manual_safe(snapshot, now=now),
                adapters=adapters, now=now,
            )

        def fallback() -> tuple[RadarData, str] | None:
            if existing is not None:
                return refresh(existing), "stale"
            if self.bundled_latest_path:
                bundled = load_history(self.bundled_latest_path)
                if bundled is not None:
                    return refresh(bundled), "bundled"
            return None

        if not force_refresh:
            if existing is not None and self._is_cache_fresh(now):
                self._memory_data = refresh(existing)
                return self._memory_data, "cache"
            if (
                self._fallback_served_at is not None
                and timedelta(0) <= now - self._fallback_served_at < FALLBACK_FAIL_COOLDOWN
                and (cached := fallback())
            ):
                return cached

        last_exc: Exception | None = None
        self.last_attempt = now
        self.sync_errors = []
        skip_remote = (
            not force_refresh
            and self.fetch_mode == "auto"
            and self._remote_failed_at is not None
            and timedelta(0) <= now - self._remote_failed_at < REMOTE_FAIL_COOLDOWN
        )
        if self.fetch_mode in {"remote", "auto"} and not skip_remote:
            try:
                data = await self._fetch_remote(now)
                self.snapshot.link_issues(previous, existing, data)
                self._fallback_served_at = None
                self._save_cache(data, now)
            except PreferCache:
                # A local result is still more complete than this publication.
                self._remote_failed_at = None
                if existing is not None:
                    if supplement := await self._supplement_if_delayed(existing, now):
                        return supplement, "direct"
                    self._fallback_served_at = now
                    return refresh(existing), "stale"
            except Exception as exc:
                last_exc = exc
                self._remote_failed_at = now
                logger.warning("远程拉取最新快照失败：%s", format_http_error(exc))
            else:
                if supplement := await self._supplement_if_delayed(data, now):
                    return supplement, "direct"
                return data, "remote"

        if self.fetch_mode in {"direct", "auto"}:
            try:
                data = await self._fetch_direct(existing, now)
                self.snapshot.link_issues(previous, existing, data)
                self._fallback_served_at = None
                self._save_cache(data, now)
                return data, "direct"
            except Exception as exc:
                last_exc = exc
                logger.warning("直连抓取失败：%s", format_http_error(exc))

        if cached := fallback():
            self._fallback_served_at = now
            return cached

        assert last_exc is not None
        raise last_exc


def _iter_target_games(data: RadarData, game_id: str | None) -> list[tuple[str, GameData]]:
    if game_id is not None:
        gdata = data.games.get(game_id)
        if gdata is None:
            return []
        return [(game_id, gdata)]
    return list(data.games.items())


def _fmt_dt(dt: datetime | None) -> str:
    if dt is None:
        return "未公布"
    return dt.strftime("%Y-%m-%d %H:%M")


def _filter_codes(
    codes: list[RedeemCode],
    *,
    include_expired: bool = False,
    server: Scope | None = None,
) -> list[RedeemCode]:
    return filter_and_sort_codes(codes, include_expired=include_expired, server=server)


def _code_server_meta(code: RedeemCode) -> str:
    srv = REGION_NAMES[item_region(code)]
    return f"{srv} · {code.channel}" if code.channel and code.channel != srv else srv


def _format_code_expiry_part(code: RedeemCode) -> str:
    if code.expire_at is not None:
        return f" | 过期：{_fmt_dt(code.expire_at)}"
    if any("常驻" in t for t in code.tags):
        return " | 常驻有效"
    return ""


def _code_heading(data: RadarData | None, gid: str | None, server: Scope | None) -> str:
    # Legacy snapshots omit Chinese codes but still cover the ASCII codes they carry.
    return "已收录兑换码" if code_gap_notice(data, gid, server) else "有效兑换码"


def _format_code_lines(
    codes: list[RedeemCode],
    *,
    include_expired: bool = False,
    server: Scope | None = None,
    limit: int | None = None,
    incomplete: bool = False,
    data: RadarData | None = None,
) -> list[str]:
    selected = _filter_codes(codes, include_expired=include_expired, server=server)
    if not selected:
        if server in SUBREGIONS:
            return [f"  暂未收录可确认适用于{REGION_NAMES[server]}的兑换码。"]
        if incomplete:
            return ["  当前数据不全，暂无法确认是否有可用兑换码。"]
        if server is not None:
            return [f"  暂无{REGION_NAMES[server]}有效兑换码。"]
        return ["  暂无有效兑换码。"]
    displayed = selected[:limit] if limit is not None and limit > 0 else selected
    lines: list[str] = []
    for c in displayed:
        srv_meta = _code_server_meta(c)
        tags_str = f" [{'、'.join(display_code_tags(data, c))}]" if c.tags else ""
        exp_part = _format_code_expiry_part(c)
        reward = c.rewards or "详见公告"
        tag = "[已过期] " if c.status == "expired" else ""
        lines.append(
            f"  - {tag}{c.code}（{srv_meta}）{tags_str} | 奖励：{reward}{exp_part}"
        )
    omitted = len(selected) - len(displayed)
    if omitted > 0:
        label = _code_heading(data, selected[0].game_id, server)
        lines.append(
            f"  ... 其余 {omitted} 个{label}已省略，请发送 /兑换码 查看完整合并转发列表。"
        )
    return lines


def _recent_maintenance(
    items: Sequence[MaintenanceInfo], server: Scope | None, limit: int
) -> list[MaintenanceInfo]:
    """Keep active notices and give each region space before repeating old entries."""
    selected = [m for m in items if matches_region(m, server)]
    live = [m for m in selected if m.status != "completed"]
    live.sort(key=lambda m: (m.status != "ongoing", m.start_time))
    regions = {m.region_key for m in live}
    recent, older = [], []
    for item in selected:
        if item.status != "completed":
            continue
        (older if item.region_key in regions else recent).append(item)
        regions.add(item.region_key)
    return (live + recent + older)[:limit]


def _format_maint_lines(
    items: list[MaintenanceInfo],
    *,
    server: Scope | None = None,
    limit: int = 2,
) -> list[str]:
    selected = _recent_maintenance(items, server, limit)
    if not selected:
        if server is not None:
            return [f"  暂无近期{REGION_NAMES[server]}维护公告。"]
        return ["  暂无近期维护公告。"]
    show_server = server is not None or any(m.server != "cn" for m in selected)
    lines: list[str] = []
    for m in selected:
        srv_prefix = f"[{REGION_NAMES[item_region(m)]}] " if show_server else ""
        if "转载" in m.title:
            srv_prefix += "[转载] "
        if m.title.startswith("[公告预告]"):
            srv_prefix += "[公告预告] "
        ver = f"v{m.version} " if m.version else ""
        status = _STATUS_TEXT.get(m.status, m.status)
        end_str = _fmt_dt(m.end_time)
        if m.unresolved_delay:
            status = "🟠 延期，开服时间未确认"
            end_str = "待公布"
        if m.end_time is not None and m.end_time_estimated:
            end_str = f"约 {end_str}"
        comp = f" | 补偿：{m.compensation}" if m.compensation else ""
        lines.append(
            f"  - {srv_prefix}{ver}{status} | {_fmt_dt(m.start_time)} ~ {end_str}{comp}"
        )
    return lines


def format_codes_message(
    data: RadarData,
    game_id: str | None = None,
    *,
    server: Scope | None = None,
    include_expired: bool = False,
) -> str:
    targets = _iter_target_games(data, game_id)
    if not targets:
        return "未找到该游戏的数据。"
    per_game = [
        (gid, gdata, _filter_codes(gdata.codes, include_expired=include_expired, server=server))
        for gid, gdata in targets
    ]
    non_empty = [(gid, gdata, sel) for gid, gdata, sel in per_game if sel]
    notice = data.code_notice(game_id, server)
    if not non_empty and not include_expired:
        if server in SUBREGIONS:
            scope = targets[0][1].name if game_id else "全部游戏"
            return f"【{scope}】暂未收录可确认适用于{REGION_NAMES[server]}的兑换码。"
        if data._snapshot_notice:
            scope = targets[0][1].name if game_id else "全部游戏"
            return f"【{scope}】{notice.rstrip('。')}。"
        if notice:
            return f"{notice}暂无法确认是否有可用兑换码。"
        srv_suffix = f"（{REGION_NAMES[server]}）" if server is not None else ""
        if game_id is not None:
            return f"【{targets[0][1].name}{srv_suffix}】当前暂无有效兑换码。"
        return f"当前暂无{ REGION_NAMES[server] if server else '' }有效兑换码。"

    title = "🎁 游戏前瞻/活动兑换码"
    if server is not None:
        title += f"（{REGION_NAMES[server]}）"
    parts: list[str] = [title]
    if notice:
        parts.append(notice)
    for gid, gdata, _ in non_empty if not include_expired else per_game:
        parts.append(f"\n【{gdata.name} ({gid})】")
        parts.extend(
            _format_code_lines(
                gdata.codes, include_expired=include_expired, server=server,
                incomplete=bool(data.code_notice(gid, server)), data=data,
            )
        )
    parts.append(f"\n更新时间：{data.content_time.strftime('%Y-%m-%d %H:%M')} (+08:00)")
    return "\n".join(parts)


@dataclass(frozen=True)
class CodesForwardBundle:
    """Outside intro sentence plus overview & pure-code forward nodes."""

    intro: str
    codes_by_game: list[tuple[str, str, list[RedeemCode]]]
    pure_code_nodes: list[tuple[str, str]]
    text_overview_node: tuple[str, str]
    pure_codes_text: str
    nodes: list[tuple[str, str]]


@dataclass(frozen=True)
class PushPayload:
    """Structured push payload supporting card/forward/plain-text delivery."""

    plain_text: str
    maintenance_text: str | None
    codes_intro: str | None
    codes_nodes: list[tuple[str, str]]
    codes_plain_fallback: str | None
    maintenance_by_game: list[tuple[str, str, list[MaintenanceInfo]]] = ()  # type: ignore[assignment]
    codes_by_game: list[tuple[str, str, list[RedeemCode]]] = ()  # type: ignore[assignment]
    codes_overview_node: tuple[str, str] | None = None
    codes_pure_text: str | None = None


def distinct_pure_codes(rows: Iterable[RedeemCode]) -> str:
    """Collapse only identical tokens within a game. Forward nodes keep server labels."""
    distinct = dict.fromkeys((row.game_id, row.code) for row in rows)
    return "\n".join(code for _, code in distinct)


def format_pure_codes_text(
    codes_by_game: Sequence[tuple[str, str, Sequence[RedeemCode]]],
) -> str:
    """Format valid codes strictly one pure code per line for fallback/private chat."""
    return distinct_pure_codes(c for _, _, items in codes_by_game for c in items)


def _build_pure_code_nodes(
    codes_by_game: Sequence[tuple[str, str, Sequence[RedeemCode]]],
    *,
    max_nodes: int | None = None,
    rank_offset: int = 0,
) -> list[tuple[str, str]]:
    nodes: list[tuple[str, str]] = []
    rank = 0
    for _, gname, items in codes_by_game:
        mixed_servers = len({item_region(c) for c in items}) > 1
        for c in items:
            rank += 1
            if max_nodes is not None and rank > max_nodes:
                break
            reward_hint = (c.rewards or "").strip()
            if len(reward_hint) > 22:
                reward_hint = reward_hint[:21] + "…"
            sender = f"#{rank + rank_offset} {gname}"
            if mixed_servers or item_region(c) in SUBREGIONS:
                sender += f" · {REGION_NAMES[item_region(c)]}"
            if c.channel.startswith("仅限"):
                sender += f" · {c.channel}"
            if reward_hint:
                sender += f" · {reward_hint}"
            nodes.append((sender, c.code))
        if max_nodes is not None and rank >= max_nodes:
            break
    return nodes


def _build_text_overview_node(
    codes_by_game: Sequence[tuple[str, str, Sequence[RedeemCode]]],
    updated_str: str,
    *,
    include_expired: bool = False,
    data: RadarData | None = None,
    notice: str = "",
) -> tuple[str, str]:
    sections = [notice] if notice else []
    for gid, gname, items in codes_by_game:
        lines = "\n".join(
            line.lstrip()
            for line in _format_code_lines(list(items), include_expired=include_expired, data=data)
        )
        sections.append(f"【{gname} ({gid})】共 {len(items)} 个\n{lines}")
    sections.append(f"数据更新时间：{updated_str} (+08:00)")
    return ("已收录兑换码总览" if notice else "有效兑换码总览", "\n\n".join(sections))


def _sort_games_by_top_reward(
    games_with_codes: list[tuple[str, str, list[RedeemCode]]],
) -> list[tuple[str, str, list[RedeemCode]]]:
    return sorted(
        games_with_codes,
        key=lambda item: (
            -(score_reward_value(item[2][0].rewards) if item[2] else 0.0),
            item[0],
        ),
    )


def _summarize_code_sources(codes: Sequence[RedeemCode], *, limit: int = 3) -> str:
    unique: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for c in codes:
        srv = REGION_NAMES[item_region(c)]
        ch = c.channel.strip()
        pair = (srv, "" if ch == srv else ch)
        if pair not in seen:
            seen.add(pair)
            unique.append(pair)
    if not unique:
        return "官方/社区公告"

    servers = {srv for srv, _ in unique}
    if len(servers) == 1 and len(unique) > 1 and all(ch for _, ch in unique):
        srv = next(iter(servers))
        joined = " / ".join(ch for _, ch in unique[:limit])
        suffix = " 等" if len(unique) > limit else ""
        return f"{srv}·{joined}{suffix}"

    labels = [f"{srv}·{ch}" if ch else srv for srv, ch in unique[:limit]]
    suffix = " 等" if len(unique) > limit else ""
    return f"{' / '.join(labels)}{suffix}"


def build_codes_forward_bundle(
    data: RadarData,
    game_id: str | None = None,
    *,
    server: Scope | None = None,
    include_expired: bool = False,
    max_pure_nodes: int | None = None,
) -> CodesForwardBundle | None:
    """Build outside intro + sorted codes_by_game + pure-code forward nodes, or None if empty."""
    targets = _iter_target_games(data, game_id)
    if not targets:
        return None

    games_with_codes: list[tuple[str, str, list[RedeemCode]]] = []
    for gid, gdata in targets:
        selected = _filter_codes(gdata.codes, include_expired=include_expired, server=server)
        if selected:
            games_with_codes.append((gid, gdata.name, selected))
    if not games_with_codes:
        return None

    if game_id is None and len(games_with_codes) > 1:
        games_with_codes = _sort_games_by_top_reward(games_with_codes)

    total_codes = sum(len(items) for _, _, items in games_with_codes)
    server_suffix = f"（{REGION_NAMES[server]}）" if server is not None else ""
    updated_str = data.content_time.strftime("%Y-%m-%d %H:%M")
    gap = code_gap_notice(data, game_id, server)
    code_label = "兑换码" if include_expired or gap else "有效兑换码"

    if game_id is not None:
        _, gname, selected = games_with_codes[0]
        source_summary = _summarize_code_sources(selected)
        intro = (
            f"🎁【{gname}{server_suffix}】来自 {source_summary} 的 {len(selected)} 个{code_label}"
            "（已按奖励价值排序，点击下方合并消息一键复制 👇）"
        )
    else:
        game_names = [gname for _, gname, _ in games_with_codes]
        games_preview = (
            "、".join(game_names)
            if len(game_names) <= 3
            else f"{'、'.join(game_names[:3])} 等 {len(game_names)} 款游戏"
        )
        all_selected = [c for _, _, sel in games_with_codes for c in sel]
        source_summary = _summarize_code_sources(all_selected)
        intro = (
            f"🎁【全游戏兑换码{server_suffix}】涵盖 {games_preview}（来自 {source_summary}），"
            f"共 {total_codes} 个{code_label}（按游戏分组，组内按奖励价值排序，点击复制 👇）"
        )

    if notice := data.code_notice(game_id, server):
        intro += f"\n{notice}"
    pure_nodes = _build_pure_code_nodes(games_with_codes, max_nodes=max_pure_nodes)
    overview_node = _build_text_overview_node(
        games_with_codes, updated_str, include_expired=include_expired, data=data, notice=gap,
    )
    pure_text = format_pure_codes_text(games_with_codes)
    compat_nodes = [overview_node, *pure_nodes]
    return CodesForwardBundle(
        intro=intro,
        codes_by_game=games_with_codes,
        pure_code_nodes=pure_nodes,
        text_overview_node=overview_node,
        pure_codes_text=pure_text,
        nodes=compat_nodes,
    )


def collect_maintenance_by_game(
    data: RadarData,
    game_id: str | None = None,
    *,
    server: Scope | None = None,
    limit_per_game: int = 4,
) -> list[tuple[str, str, list[MaintenanceInfo]]]:
    """Collect matching maintenance items grouped by game, omitting games with no records."""
    targets = _iter_target_games(data, game_id)
    out: list[tuple[str, str, list[MaintenanceInfo]]] = []
    for gid, gdata in targets:
        selected = _recent_maintenance(gdata.maintenance, server, limit_per_game)
        if selected:
            out.append((gid, gdata.name, selected))
    return out


def format_maintenance_message(
    data: RadarData,
    game_id: str | None = None,
    *,
    server: Scope | None = None,
) -> str:
    targets = _iter_target_games(data, game_id)
    if not targets:
        return "未找到该游戏的数据。"
    grouped = collect_maintenance_by_game(data, game_id, server=server)
    if not grouped:
        srv_suffix = f"（{REGION_NAMES[server]}）" if server is not None else ""
        if game_id is not None:
            return f"【{targets[0][1].name}{srv_suffix}】当前暂无近期维护公告。"
        return f"当前暂无{REGION_NAMES[server] if server else ''}近期维护公告。"

    title = "🛠️ 游戏版本停服维护情报"
    if server is not None:
        title += f"（{REGION_NAMES[server]}）"
    parts: list[str] = [title]
    for gid, gname, items in grouped:
        parts.append(f"\n【{gname} ({gid})】")
        parts.extend(_format_maint_lines(items, server=server, limit=len(items)))
    parts.append(f"\n更新时间：{data.content_time.strftime('%Y-%m-%d %H:%M')} (+08:00)")
    return "\n".join(parts)


def format_overview_message(
    data: RadarData,
    game_id: str | None = None,
    source_tag: str = "",
    *,
    server: Scope | None = None,
) -> str:
    targets = _iter_target_games(data, game_id)
    if not targets:
        return "未找到该游戏的数据。"
    header = "📡 游戏前瞻与维护雷达"
    tags: list[str] = []
    if server is not None:
        tags.append(REGION_NAMES[server])
    if source_tag:
        tags.append(f"数据源：{source_tag}")
    if tags:
        header += f"（{'，'.join(tags)}）"
    parts: list[str] = [header]
    if notice := data.code_notice(game_id, server):
        parts.append(notice)
    for gid, gdata in targets:
        parts.append(f"\n【{gdata.name} ({gid})】")
        parts.append("• 版本维护：")
        parts.extend(_format_maint_lines(gdata.maintenance, server=server))
        incomplete = bool(data.code_notice(gid, server))
        parts.append(f"• {_code_heading(data, gid, server)}：")
        parts.extend(_format_code_lines(
            gdata.codes, server=server, incomplete=incomplete, data=data,
        ))
    parts.append(f"\n数据生成时间：{data.content_time.strftime('%Y-%m-%d %H:%M')} (+08:00)")
    return "\n".join(parts)


def count_active_codes(
    data: RadarData,
    game_id: str | None = None,
    *,
    server: Scope | None = None,
) -> int:
    """Count active redeem codes across matching target games and optional server."""
    return sum(
        len(_filter_codes(gdata.codes, include_expired=False, server=server))
        for _, gdata in _iter_target_games(data, game_id)
    )


def _format_overview_header(
    source_tag: str = "",
    *,
    server: Scope | None = None,
) -> str:
    header = "📡 游戏前瞻与维护雷达"
    tags: list[str] = []
    if server is not None:
        tags.append(REGION_NAMES[server])
    if source_tag:
        tags.append(f"数据源：{source_tag}")
    if tags:
        header += f"（{'，'.join(tags)}）"
    return header


def format_overview_without_codes(
    data: RadarData,
    game_id: str | None = None,
    source_tag: str = "",
    *,
    server: Scope | None = None,
    codes_intro: str | None = None,
) -> str:
    """Format maintenance overview outside message when codes are sent via forward nodes."""
    targets = _iter_target_games(data, game_id)
    if not targets:
        return "未找到该游戏的数据。"
    parts: list[str] = [_format_overview_header(source_tag, server=server)]
    for gid, gdata in targets:
        parts.append(f"\n【{gdata.name} ({gid})】")
        parts.append("• 版本维护：")
        parts.extend(_format_maint_lines(gdata.maintenance, server=server))
    if codes_intro:
        parts.append(f"\n{codes_intro}")
    parts.append(f"\n数据生成时间：{data.content_time.strftime('%Y-%m-%d %H:%M')} (+08:00)")
    return "\n".join(parts)


def format_llm_radar_result(
    data: RadarData,
    game_id: str | None = None,
    *,
    topic: str = "all",
    source_tag: str = "",
    server: Scope | None = None,
    forwarded_codes: bool = False,
    mixed_delivery: bool = False,
    preview_limit: int = 5,
    plain_max_codes: int = 10,
) -> str:
    """Format concise tool output for LLM agents with anti-spam truncation or forward notice."""
    normalized_topic = (topic or "all").strip().lower()
    if normalized_topic in {"maintenance", "maint", "维护"}:
        return format_maintenance_message(data, game_id, server=server)

    targets = _iter_target_games(data, game_id)
    if not targets:
        return "未找到该游戏的数据。"

    is_codes_only = normalized_topic in {"codes", "code", "兑换码"}
    if not forwarded_codes:
        max_count = max(
            len(_filter_codes(gdata.codes, include_expired=False, server=server))
            for _, gdata in targets
        )
        if max_count <= plain_max_codes:
            if is_codes_only:
                return format_codes_message(data, game_id, server=server)
            return format_overview_message(data, game_id, source_tag=source_tag, server=server)

        header = "🎁 游戏前瞻/活动兑换码" if is_codes_only else _format_overview_header(
            source_tag, server=server
        )
        if is_codes_only and server is not None:
            header += f"（{REGION_NAMES[server]}）"
        parts: list[str] = [header]
        if notice := data.code_notice(game_id, server):
            parts.append(notice)
        for gid, gdata in targets:
            parts.append(f"\n【{gdata.name} ({gid})】")
            incomplete = bool(data.code_notice(gid, server))
            if not is_codes_only:
                parts.append("• 版本维护：")
                parts.extend(_format_maint_lines(gdata.maintenance, server=server))
                parts.append(f"• {_code_heading(data, gid, server)}：")
            parts.extend(
                _format_code_lines(
                    gdata.codes,
                    include_expired=False,
                    server=server,
                    limit=plain_max_codes,
                    incomplete=incomplete, data=data,
                )
            )
        time_label = "更新时间" if is_codes_only else "数据生成时间"
        parts.append(f"\n{time_label}：{data.content_time.strftime('%Y-%m-%d %H:%M')} (+08:00)")
        return "\n".join(parts)

    total_active = count_active_codes(data, game_id, server=server)
    parts = [
        "🎁 游戏前瞻/活动兑换码"
        if is_codes_only
        else _format_overview_header(source_tag, server=server)
    ]
    if is_codes_only and server is not None:
        parts[0] += f"（{REGION_NAMES[server]}）"
    if notice := data.code_notice(game_id, server):
        parts.append(notice)

    for gid, gdata in targets:
        active = _filter_codes(gdata.codes, include_expired=False, server=server)
        parts.append(f"\n【{gdata.name} ({gid})】")
        if not is_codes_only:
            parts.append("• 版本维护：")
            parts.extend(_format_maint_lines(gdata.maintenance, server=server))
        preview_cnt = min(preview_limit, len(active))
        incomplete = bool(data.code_notice(gid, server))
        if active or not incomplete:
            label = _code_heading(data, gid, server)
            parts.append(f"• {label}：共 {len(active)} 个（前 {preview_cnt} 条预览）")
        if active:
            for c in active[:preview_limit]:
                srv_meta = _code_server_meta(c)
                reward = c.rewards or "详见公告"
                exp_part = _format_code_expiry_part(c)
                parts.append(f"  - {c.code}（{srv_meta}） | 奖励：{reward}{exp_part}")
            if len(active) > preview_limit:
                delivered = "已直接发送至当前会话" if mixed_delivery else "已收进合并转发卡片"
                parts.append(f"  ... 其余 {len(active) - preview_limit} 个{delivered}。")
        else:
            parts.extend(_format_code_lines(
                gdata.codes, server=server, incomplete=incomplete, data=data,
            ))

    via = "" if mixed_delivery else "通过合并转发卡片"
    label = _code_heading(data, game_id, server)
    parts.append(
        f"\n【系统提示】全部 {total_active} 个{label}已{via}直接发送至当前会话。"
        "请仅结合以上维护状态与要点简短回复用户，切勿逐条复述兑换码或询问是否需要完整列表。"
    )
    parts.append(f"数据生成时间：{data.content_time.strftime('%Y-%m-%d %H:%M')} (+08:00)")
    return "\n".join(parts)


def format_games_message(
    adapters: Sequence[type[BaseGameAdapter]] | None = None,
) -> str:
    adapter_list = list(adapters) if adapters is not None else discover_adapters()
    if not adapter_list:
        return "当前未发现任何已注册的游戏适配器。"
    lines: list[str] = [f"🎮 当前支持的游戏（共 {len(adapter_list)} 款）："]
    for adapter in adapter_list:
        aliases = [
            a
            for a in getattr(adapter, "aliases", ())
            if a and a.lower() != adapter.display_name.lower()
        ]
        if not aliases:
            aliases = [
                k
                for k, v in GAME_ALIASES.items()
                if v == adapter.game_id and k.lower() != adapter.display_name.lower()
            ]
        srvs = tuple(getattr(adapter, "supported_servers", ALL_SERVERS))
        srv_text = " / ".join(REGION_NAMES.get(s, s) for s in srvs)
        alias_text = f" | 简称：{' / '.join(aliases)}" if aliases else ""
        lines.append(f"• {adapter.display_name} (`{adapter.game_id}`) — {srv_text}{alias_text}")
    lines.append("\n查询示例：/兑换码 鸣潮 或 /兑换码 绝区零 国际服")
    lines.append("订阅示例：/radar sub 鸣潮 绝区零国服")
    return "\n".join(lines)


def format_servers_label(servers: Sequence[Scope]) -> str:
    ordered = _canonical_servers(servers)
    if not ordered:
        return "无"
    if len(ordered) == 1:
        return f"仅{REGION_NAMES[ordered[0]]}"
    return " / ".join(REGION_NAMES[s] for s in ordered)


def subscription_summary(subs: Mapping[str, Sequence[Scope]]) -> str:
    names = {a.game_id: a.display_name for a in discover_adapters()}
    return "、".join(
        f"{names.get(gid, gid)} · {format_servers_label(srvs).removeprefix('仅')}"
        for gid, srvs in subs.items()
    )


def format_subscriptions_message(
    subs: Mapping[str, Sequence[Scope]],
    *,
    enable_push: bool = True,
    adapters: Sequence[type[BaseGameAdapter]] | None = None,
) -> str:
    if not subs:
        return (
            "📭 当前会话暂未订阅任何游戏。\n"
            "使用 `/radar sub 鸣潮 绝区零国服` 可批量订阅。"
        )
    adapter_list = list(adapters) if adapters is not None else discover_adapters()
    name_map = {a.game_id: a.display_name for a in adapter_list}
    lines: list[str] = ["🔔 当前会话已订阅的雷达推送："]
    for gid, srvs in subs.items():
        gname = name_map.get(gid, gid)
        lines.append(f"• {gname} (`{gid}`)：{format_servers_label(srvs)}")
    if not enable_push:
        lines.append(
            "\n提示：当前插件配置 enable_push=false，"
            "请在 AstrBot 插件设置中开启以启用后台定时推送。"
        )
    else:
        lines.append("\n提示：后台定时推送已开启；发送 `/radar unsub [游戏[区服]]` 可调整订阅。")
    return "\n".join(lines)


def _normalize_loaded_servers(raw_servers: object) -> list[Scope]:
    if not isinstance(raw_servers, list):
        return []
    collected: list[Scope] = []
    for item in raw_servers:
        token = str(item).strip().lower()
        if token and token in ALL_TARGET_TOKENS:
            return list(ALL_SERVERS)
        if token in REGION_NAMES:
            collected.append(token)  # type: ignore[arg-type]
    return _canonical_servers(collected)


def _build_push_payload(
    data: RadarData,
    sub_games: Mapping[str, Sequence[Scope]],
    new_codes_by_game: Mapping[str, list[RedeemCode]],
    new_maint_by_game: Mapping[str, list[MaintenanceInfo]],
    *,
    rank_offset: int = 0,
) -> PushPayload | None:
    """Render just the selected deltas, without touching the persistent deduplication keys."""
    chunks: list[str] = []
    maint_chunks: list[str] = []
    code_plain_chunks: list[str] = []
    code_games: list[tuple[str, str, list[RedeemCode]]] = []
    maint_games: list[tuple[str, str, list[MaintenanceInfo]]] = []

    for gid, subscribed_servers in sub_games.items():
        srv_set = set(subscribed_servers)
        gdata = data.games.get(gid)
        gname = gdata.name if gdata else gid
        raw_c_list = [c for c in new_codes_by_game.get(gid, []) if in_regions(c, srv_set)]
        c_list = sort_codes_by_reward_value(raw_c_list)
        m_list = [m for m in new_maint_by_game.get(gid, []) if in_regions(m, srv_set)]
        if not c_list and not m_list:
            continue
        sec: list[str] = [f"【{gname}】"]
        if c_list:
            code_games.append((gid, gname, c_list))
            code_lines = _format_code_lines(c_list, include_expired=False, data=data)
            sec.append("🎁 新增有效兑换码：")
            sec.extend(code_lines)
            code_plain_chunks.append("\n".join([f"【{gname}】", *code_lines]))
        if m_list:
            maint_games.append((gid, gname, m_list))
            maint_lines = _format_maint_lines(m_list, limit=len(m_list))
            sec.append("🛠️ 维护状态更新：")
            sec.extend(maint_lines)
            maint_chunks.append("\n".join([f"【{gname}】", *maint_lines]))
        chunks.append("\n".join(sec))

    if not chunks:
        return None

    if len(code_games) > 1:
        code_games = _sort_games_by_top_reward(code_games)

    plain_text = "📡 游戏雷达自动播报\n\n" + "\n\n".join(chunks)
    maintenance_text = (
        "📡 游戏雷达维护更新播报\n\n" + "\n\n".join(maint_chunks)
        if maint_chunks
        else None
    )

    codes_intro: str | None = None
    codes_nodes: list[tuple[str, str]] = []
    codes_overview_node: tuple[str, str] | None = None
    codes_pure_text: str | None = None
    codes_plain_fallback: str | None = None
    if code_games:
        if len(code_games) == 1:
            _, gname, c_list = code_games[0]
            src_summary = _summarize_code_sources(c_list)
            codes_intro = (
                f"📡【新兑换码推送】{gname}（来自 {src_summary}）"
                f"新增 {len(c_list)} 个有效兑换码（点击下方合并消息一键复制 👇）"
            )
        else:
            game_names = [gname for _, gname, _ in code_games]
            games_preview = (
                "、".join(game_names)
                if len(game_names) <= 3
                else f"{'、'.join(game_names[:3])} 等 {len(game_names)} 款游戏"
            )
            all_new = [c for _, _, c_list in code_games for c in c_list]
            src_summary = _summarize_code_sources(all_new)
            codes_intro = (
                f"📡【新兑换码推送】{games_preview}（来自 {src_summary}）"
                f"共新增 {len(all_new)} 个有效兑换码（点击下方合并消息一键复制 👇）"
            )
        codes_nodes = _build_pure_code_nodes(code_games, rank_offset=rank_offset)
        updated_str = data.content_time.strftime("%Y-%m-%d %H:%M")
        codes_overview_node = _build_text_overview_node(code_games, updated_str, data=data)
        codes_pure_text = format_pure_codes_text(code_games)
        codes_plain_fallback = "🎁 新增有效兑换码：\n\n" + "\n\n".join(code_plain_chunks)

    return PushPayload(
        plain_text=plain_text,
        maintenance_text=maintenance_text,
        codes_intro=codes_intro,
        codes_nodes=codes_nodes,
        codes_plain_fallback=codes_plain_fallback,
        maintenance_by_game=maint_games,
        codes_by_game=code_games,
        codes_overview_node=codes_overview_node,
        codes_pure_text=codes_pure_text,
    )


def _not_ended(row: RedeemCode | MaintenanceInfo, now: datetime) -> bool:
    # A previous delivery or render may have crossed a deadline. Use the same
    # logic for models loaded under AstrBot's plugin-specific package alias.
    deadline = getattr(row, "expire_at", None) or getattr(row, "end_time", None)
    return row.status not in {"expired", "completed"} and (not deadline or now < deadline)


class SubscriptionStore:
    """Persistent subscription & push deduplication store."""

    def __init__(self, data_dir: Path, *, clock: Callable[[], datetime] = now_cn) -> None:
        self.path = Path(data_dir) / "subscriptions.json"
        self._clock = clock
        self.initialized: bool = False
        self.read_error = ""
        self.legacy_baseline_at: datetime | None = None
        self.targets: dict[str, dict[str, list[Scope]]] = {}
        self.session_meta: dict[str, dict[str, str]] = {}
        self.delivery: dict[str, DeliveryState] = {}
        self.pushed_codes: set[str] = set()
        self.pushed_maintenance: set[str] = set()
        self.pushed_last_seen: dict[str, str] = {}
        self._load()

    def _load_pushed_keys(self, raw: object, field: str) -> set[str]:
        if isinstance(raw, list) and all(isinstance(key, str) and key for key in raw):
            return set(raw)
        # A broken dedup list must never replay the entire snapshot to valid targets.
        logger.warning("订阅文件中的 %s 格式异常，将在下次检查时重新建立基线", field)
        self.initialized = False
        return set()

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if (
                not isinstance(raw, dict)
                or raw.get("schema_version", 1) not in (1, 2)
                or not isinstance(raw.get("targets"), dict)
                or not isinstance(raw.get("delivery", {}), dict)
                or any(not isinstance(v, (dict, list)) for v in raw["targets"].values())
            ):
                raise ValueError("无法识别订阅文件格式")
            self.initialized = raw.get("initialized") is True
            targets = raw["targets"]
            parsed_targets: dict[str, dict[str, list[Scope]]] = {}
            for umo, val in targets.items():
                umo_key = str(umo)
                if isinstance(val, list):
                    # Legacy format: list[game_id] -> subscribe all servers
                    game_map: dict[str, list[Scope]] = {}
                    for g in val:
                        gid = g.strip() if isinstance(g, str) else ""
                        if gid and gid not in game_map:
                            game_map[gid] = list(ALL_SERVERS)
                    if game_map:
                        parsed_targets[umo_key] = game_map
                elif isinstance(val, dict):
                    game_map = {}
                    for g, srvs in val.items():
                        gid = str(g).strip()
                        norm_srvs = _normalize_loaded_servers(srvs)
                        if gid and norm_srvs:
                            game_map[gid] = norm_srvs
                    if game_map:
                        parsed_targets[umo_key] = game_map
            if any(value and umo not in parsed_targets for umo, value in targets.items()):
                raise ValueError("无法识别会话订阅范围")
            self.targets = parsed_targets
            if not self.targets:
                self.initialized = False
            raw_meta = raw.get("session_meta") or {}
            parsed_meta: dict[str, dict[str, str]] = {}
            if isinstance(raw_meta, dict):
                for umo, val in raw_meta.items():
                    if not isinstance(val, dict):
                        continue
                    entry: dict[str, str] = {}
                    plat = str(val.get("platform") or "").strip().lower()
                    sid = str(val.get("self_id") or "").strip()
                    if plat:
                        entry["platform"] = plat
                    if sid:
                        entry["self_id"] = sid
                    if entry:
                        parsed_meta[str(umo)] = entry
            self.session_meta = parsed_meta
            saved = raw.get("delivery")
            if isinstance(saved, dict):
                for umo, entry in saved.items():
                    if umo in self.targets:
                        try:
                            self.delivery[umo] = DeliveryState.model_validate(entry)
                        except ValueError:
                            # Corrupt settings must not implicitly disable quiet hours.
                            logger.warning("推送设置异常，暂停该会话直至重新配置")
                            self.delivery[umo] = DeliveryState(prefs=Preferences(mode="off"))
            self.pushed_codes = self._load_pushed_keys(
                raw.get("pushed_codes"), "pushed_codes"
            )
            self.pushed_maintenance = self._load_pushed_keys(
                raw.get("pushed_maintenance"), "pushed_maintenance"
            )
            cutoff = raw.get("legacy_baseline_at")
            if self.initialized and isinstance(cutoff, str):
                try:
                    baseline = datetime.fromisoformat(cutoff)
                    if baseline.tzinfo is not None:
                        self.legacy_baseline_at = baseline.astimezone(CN_TZ)
                except (ValueError, OverflowError):
                    pass
            last_seen = raw.get("pushed_last_seen") or {}
            if isinstance(last_seen, dict):
                self.pushed_last_seen = {
                    str(k): str(v) for k, v in last_seen.items()
                }
        except FileNotFoundError:
            return
        except (OSError, ValueError, RecursionError) as exc:
            self.initialized = False
            self.targets.clear()
            self.read_error = (
                "订阅文件无法读取，已暂停推送和订阅更改并保留原文件。"
                "请管理员检查 subscriptions.json 后重载插件。"
            )
            logger.warning("%s（%s）", self.read_error, type(exc).__name__)

    def _save(self) -> None:
        if self.read_error:
            raise OSError(self.read_error)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload: dict[str, object] = {
            "schema_version": 2,
            "initialized": self.initialized,
            "targets": self.targets,
            "pushed_codes": sorted(self.pushed_codes),
            "pushed_maintenance": sorted(self.pushed_maintenance),
            "pushed_last_seen": dict(sorted(self.pushed_last_seen.items())),
        }
        if self.initialized and self.legacy_baseline_at is not None:
            payload["legacy_baseline_at"] = self.legacy_baseline_at.isoformat()
        if self.delivery:
            payload["delivery"] = {
                umo: state.model_dump(mode="json", exclude_defaults=True)
                for umo, state in self.delivery.items()
            }
        if self.session_meta:
            payload["session_meta"] = self.session_meta
        rendered = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        atomic_write_text(self.path, rendered)

    def preferences(self, umo: str) -> Preferences:
        state = self.delivery.get(umo)
        return state.prefs if state else Preferences()

    def save_receipts(self) -> None:
        """Only for outcomes after a send, never for a new reservation."""
        try:
            self._save()
        except OSError as exc:
            # The host has already responded. Never re-send or abandon the next
            # session just because a receipt could not be written to disk.
            logger.warning("投递结果仅保留在内存中，重启可能丢失：%s", type(exc).__name__)

    @contextmanager
    def _edit_session(self, umo: str) -> Iterator[None]:
        """Replace session entries as a unit. Keep the old entries on a failed write."""
        previous = [(d, d.get(umo)) for d in (self.targets, self.session_meta, self.delivery)]
        initialized = self.initialized
        try:
            yield
            self._save()
        except BaseException:
            self.initialized = initialized
            for mapping, value in previous:
                if value is None:
                    mapping.pop(umo, None)
                else:
                    mapping[umo] = value
            raise

    def configure(self, umo: str, raw: str, now: datetime) -> Preferences:
        if umo not in self.targets:
            raise ValueError("请先使用 /radar sub 订阅游戏，再设置推送。")
        previous = self.delivery.get(umo)
        state = previous.model_copy(deep=True) if previous else DeliveryState()
        state.configure(raw, now)
        with self._edit_session(umo):
            self.delivery[umo] = state
        return state.prefs

    def delivery_summary(self, umo: str) -> str:
        if self.read_error:
            return self.read_error
        state = self.delivery.get(umo, DeliveryState())
        waiting = sum(not entry.attempt for entry in state.pending.values())
        summary = (
            f"本会话 · 待补发 {len(state.pending) - waiting} 项 · 暂存待发 {waiting} 项"
            f"\n成功补发 {state.recovered} 批 · 结果未知 {state.uncertain} 批"
            f" · 已停止重试 {state.exhausted} 批"
        )
        due = min((p.due for p in state.pending.values() if p.attempt), default=None)
        if due:
            summary += f"\n下次补发最早 {due:%m-%d %H:%M:%S}，仍受免打扰限制"
        receipts = sorted(state.receipts.items(), key=lambda pair: pair[1].at, reverse=True)
        return "\n".join([summary, *(receipt.label(topic) for topic, receipt in receipts)])

    def subscribe_targets(
        self,
        umo: str,
        game_servers: Mapping[str, Sequence[Scope]],
        *,
        platform_name: str = "",
        self_id: str = "",
    ) -> dict[str, list[Scope]]:
        current = dict(self.targets.get(umo, {}))
        for gid, srvs in game_servers.items():
            existing = current.get(gid, [])
            merged = _canonical_servers([*existing, *srvs])
            if merged:
                current[gid] = merged
        if not current:
            return {}
        with self._edit_session(umo):
            self.targets[umo] = current
            plat = platform_name.strip().lower()
            sid = self_id.strip()
            if plat or sid:
                meta = dict(self.session_meta.get(umo, {}))
                if plat:
                    meta["platform"] = plat
                if sid:
                    meta["self_id"] = sid
                self.session_meta[umo] = meta
        return {k: list(v) for k, v in self.targets.get(umo, {}).items()}

    def unsubscribe_targets(
        self,
        umo: str,
        game_servers: Mapping[str, Sequence[Scope]] | None = None,
    ) -> dict[str, list[Scope]]:
        current = self.get_subscription_details(umo) if game_servers is not None else {}
        for gid, srvs in (game_servers or {}).items():
            if gid not in current:
                continue
            remove_set = set(srvs)
            remaining = [s for s in current[gid] if not excludes_region(s, remove_set)]
            if remaining:
                current[gid] = remaining
            else:
                current.pop(gid, None)
        with self._edit_session(umo):
            if current:
                self.targets[umo] = current
                if umo in self.delivery:
                    state = self.delivery[umo].model_copy(deep=True)
                    state.narrow(current)
                    self.delivery[umo] = state
            else:
                self.delivery.pop(umo, None)
                self.targets.pop(umo, None)
                self.session_meta.pop(umo, None)
                if not self.targets:
                    # Polling stops without targets. Start from the next successful snapshot.
                    self.initialized = False
        return {k: list(v) for k, v in self.targets.get(umo, {}).items()}

    def get_session_meta(self, umo: str) -> dict[str, str]:
        return dict(self.session_meta.get(umo, {}))

    def get_subscription_details(self, umo: str) -> dict[str, list[Scope]]:
        return {k: list(v) for k, v in self.targets.get(umo, {}).items()}

    def list_target_details(self) -> dict[str, dict[str, list[Scope]]]:
        return {
            umo: {gid: list(srvs) for gid, srvs in game_map.items()}
            for umo, game_map in self.targets.items()
        }

    def subscribe(self, umo: str, game_ids: Sequence[str]) -> list[str]:
        updated = self.subscribe_targets(umo, {gid: list(ALL_SERVERS) for gid in game_ids})
        return list(updated.keys())

    def unsubscribe(self, umo: str, game_ids: Sequence[str] | None = None) -> list[str]:
        if game_ids is None:
            self.unsubscribe_targets(umo, None)
            return []
        updated = self.unsubscribe_targets(umo, {gid: list(ALL_SERVERS) for gid in game_ids})
        return list(updated.keys())

    def get_subscriptions(self, umo: str) -> list[str]:
        return list(self.targets.get(umo, {}).keys())

    def list_targets(self) -> dict[str, list[str]]:
        return {k: list(v.keys()) for k, v in self.targets.items()}

    def _prune_pushed_keys(self, known_keys: set[str], ref_now: datetime) -> bool:
        changed = False
        all_tracked = self.pushed_codes | self.pushed_maintenance
        now_iso = ref_now.isoformat()

        for key in all_tracked:
            if key in known_keys:
                if self.pushed_last_seen.get(key) != now_iso:
                    self.pushed_last_seen[key] = now_iso
                    changed = True
            elif key not in self.pushed_last_seen:
                self.pushed_last_seen[key] = now_iso
                changed = True

        for store_set in (self.pushed_codes, self.pushed_maintenance):
            for key in list(store_set):
                if key in known_keys:
                    continue
                ts_raw = self.pushed_last_seen.get(key)
                if not ts_raw:
                    continue
                try:
                    seen_dt = datetime.fromisoformat(ts_raw)
                    if seen_dt.tzinfo is None:
                        seen_dt = seen_dt.replace(tzinfo=CN_TZ)
                except ValueError:
                    seen_dt = ref_now
                    self.pushed_last_seen[key] = now_iso
                if (ref_now - seen_dt) > PUSH_KEY_RETENTION:
                    store_set.discard(key)
                    self.pushed_last_seen.pop(key, None)
                    changed = True

        remaining = self.pushed_codes | self.pushed_maintenance
        for key in list(self.pushed_last_seen):
            if key not in remaining:
                self.pushed_last_seen.pop(key, None)
                changed = True
        return changed

    def push_still_wanted(self, umo: str, payload: PushPayload) -> bool:
        current = self.targets.get(umo)
        prefs = self.preferences(umo)
        now = self._clock()
        if (
            prefs.is_quiet(now)
            or (payload.codes_by_game and not prefs.wants("codes"))
            or (payload.maintenance_by_game and not prefs.wants("maintenance"))
        ):
            return False
        return self.initialized and bool(current) and all(
            in_regions(item, current.get(gid, ())) and _not_ended(item, now)
            for groups in (payload.codes_by_game, payload.maintenance_by_game)
            for gid, _, items in groups
            for item in items
        )

    def remaining_push(
        self, umo: str, data: RadarData, payload: PushPayload, *,
        sent_codes: int = 0, rank_offset: int = 0,
    ) -> PushPayload | None:
        """Keep only queued items that are still subscribed, without changing the baseline."""
        current = self.targets.get(umo)
        # Even an immediate resubscription after the last removal needs a fresh baseline.
        if not self.initialized or not current:
            return None
        if not sent_codes and self.push_still_wanted(umo, payload):
            return payload
        # Skip the accepted prefix in its original ranked order *before* filtering.
        # The same literal code may occur in several games or regions.
        pending: dict[str, list[RedeemCode]] = {}
        now = self._clock()
        for gid, _, items in payload.codes_by_game:
            pending[gid] = [row for row in items[sent_codes:] if _not_ended(row, now)]
            sent_codes = max(0, sent_codes - len(items))
        maintenance = {
            gid: [row for row in rows if _not_ended(row, now)]
            for gid, _, rows in payload.maintenance_by_game
        }
        prefs = self.preferences(umo)
        if prefs.is_quiet(now):
            return None
        return _build_push_payload(
            data, current, pending if prefs.wants("codes") else {},
            maintenance if prefs.wants("maintenance") else {}, rank_offset=rank_offset,
        )

    def _already_pushed_issue(self, code_key: str, published: datetime) -> bool:
        """A repost or deadline edit during a notified window is not another issue."""
        start = published.timestamp()
        for key in self.pushed_codes:
            base, _, end = key.rpartition(":reissue:")
            if base == code_key and re.fullmatch(r"[0-9]{1,12}", end) and int(end) > start:
                return True
        return False

    @contextmanager
    def reserve_pushes(
        self, data: RadarData, *, now: datetime | None = None,
    ) -> Iterator[tuple[dict[str, PushPayload], dict[str, DeliveryState]]]:
        """Commit discovery and per-session reservations together before sending.

        Callers stage changed sessions in the second mapping, never in the live
        delivery states. No awaits or outbound messages inside this transaction.
        """
        previous = (
            self.initialized, self.pushed_codes.copy(), self.pushed_maintenance.copy(),
            self.pushed_last_seen.copy(), self.delivery, self.legacy_baseline_at,
        )
        updates: dict[str, DeliveryState] = {}
        try:
            payloads, changed = self._discover(data, now or self._clock())
            yield payloads, updates
            if updates:
                self.delivery = {**self.delivery, **updates}
            if changed or updates:
                self._save()
        except BaseException:
            (
                self.initialized, self.pushed_codes, self.pushed_maintenance,
                self.pushed_last_seen, self.delivery, self.legacy_baseline_at,
            ) = previous
            raise

    def compute_push_payloads(self, data: RadarData) -> dict[str, PushPayload]:
        with self.reserve_pushes(data) as (payloads, _):
            return payloads

    def _discover(self, data: RadarData, now: datetime) -> tuple[dict[str, PushPayload], bool]:
        """Determine unseen active codes & upcoming/ongoing maintenance to push."""
        active_code_keys: dict[str, tuple[str, RedeemCode]] = {}
        processed_codes: set[str] = set()
        active_maint_keys: dict[str, tuple[str, MaintenanceInfo]] = {}
        known_keys: set[str] = set()
        baseline = self.legacy_baseline_at

        for gid, gdata in data.games.items():
            for c in gdata.codes:
                c_key = f"{gid}:{c.server}:{c.code}"
                legacy_c_key = f"{gid}:{c.code}"
                known_keys.add(c_key)
                if legacy_c_key in self.pushed_codes:
                    known_keys.add(legacy_c_key)
                issue_key = c_key
                published = c.reissue_published_at
                if published is not None and c.expire_at is not None:
                    issue_key = f"{c_key}:reissue:{int(c.expire_at.timestamp())}"
                    known_keys.add(issue_key)
                if is_valid_active_code(c):
                    processed_codes.update((c_key, issue_key))
                    # A v1 baseline could not see these codes. Keep this boundary
                    # through partial recoveries, even if another game returns first.
                    if (
                        baseline is not None and (published or c.first_seen_at) <= baseline <= now
                        and not is_legacy_ascii_code(c.code)
                    ):
                        continue
                    if published is None or not self._already_pushed_issue(c_key, published):
                        active_code_keys[issue_key] = (gid, c)
            for m in gdata.maintenance:
                m_key = f"{gid}:{m.region_key}:{m.start_time.isoformat()}:{m.status}"
                if m.unresolved_delay:
                    m_key += ":delay"
                elif m.confirmed_revision and m.end_time is not None:
                    m_key += f":revised:{int(m.end_time.timestamp())}"
                legacy_m_key = f"{gid}:{m.start_time.isoformat()}:{m.status}"
                known_keys.add(m_key)
                if legacy_m_key in self.pushed_maintenance:
                    known_keys.add(legacy_m_key)
                if m.version:
                    known_keys.add(f"{gid}:{m.server}:{m.version}:{m.status}")
                    known_keys.add(f"{gid}:{m.version}:{m.status}")
                if m.status in {"upcoming", "ongoing"}:
                    active_maint_keys[m_key] = (gid, m)

        if not self.initialized:
            # Use the first successful observation, not the possibly old publication date.
            self.legacy_baseline_at = now if data._snapshot_notice else None
            self.pushed_codes.update(processed_codes)
            self.pushed_maintenance.update(active_maint_keys.keys())
            self._prune_pushed_keys(known_keys, data.generated_at)
            self.initialized = True
            return {}, True

        new_codes_by_game: dict[str, list[RedeemCode]] = {}
        for key, (gid, code_obj) in active_code_keys.items():
            legacy_c_key = f"{gid}:{code_obj.code}"
            if key not in self.pushed_codes and (
                legacy_c_key not in self.pushed_codes or code_obj.reissue_published_at is not None
            ):
                new_codes_by_game.setdefault(gid, []).append(code_obj)

        new_maint_by_game: dict[str, list[MaintenanceInfo]] = {}
        for key, (gid, maint_obj) in active_maint_keys.items():
            candidate_keys = [
                key,
                f"{gid}:{maint_obj.start_time.isoformat()}:{maint_obj.status}",
            ]
            if maint_obj.version:
                candidate_keys.append(
                    f"{gid}:{maint_obj.server}:{maint_obj.version}:{maint_obj.status}"
                )
                candidate_keys.append(f"{gid}:{maint_obj.version}:{maint_obj.status}")
            if maint_obj.unresolved_delay or maint_obj.confirmed_revision:
                candidate_keys = [key]
            if not any(k in self.pushed_maintenance for k in candidate_keys):
                new_maint_by_game.setdefault(gid, []).append(maint_obj)

        if not new_codes_by_game and not new_maint_by_game:
            # Remember extensions even when there is nothing new to send.
            extended = processed_codes - self.pushed_codes
            self.pushed_codes.update(extended)
            return {}, self._prune_pushed_keys(known_keys, data.generated_at) or bool(extended)

        @lru_cache(maxsize=64)
        def compose(scope: tuple[tuple[str, tuple[Scope, ...]], ...]) -> PushPayload | None:
            return _build_push_payload(data, dict(scope), new_codes_by_game, new_maint_by_game)

        payloads: dict[str, PushPayload] = {}
        for umo, sub_games in self.targets.items():
            # Preserve the configured game order. Only share immutable text and
            # source snapshot rows, not the mutable lists used by delivery code.
            payload = compose(tuple((gid, tuple(v)) for gid, v in sub_games.items()))
            if payload is not None:
                payloads[umo] = replace(
                    payload,
                    codes_nodes=payload.codes_nodes.copy(),
                    codes_by_game=[
                        (gid, name, rows.copy()) for gid, name, rows in payload.codes_by_game
                    ],
                    maintenance_by_game=[
                        (gid, name, rows.copy()) for gid, name, rows in payload.maintenance_by_game
                    ],
                )

        self.pushed_codes.update(processed_codes)
        self.pushed_maintenance.update(active_maint_keys.keys())
        self._prune_pushed_keys(known_keys, data.generated_at)
        return payloads, True

    def compute_push_notifications(self, data: RadarData) -> dict[str, str]:
        """Determine unseen active codes & upcoming/ongoing maintenance to push."""
        return {
            umo: payload.plain_text
            for umo, payload in self.compute_push_payloads(data).items()
        }
