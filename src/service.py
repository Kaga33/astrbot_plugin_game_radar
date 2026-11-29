from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal

import httpx

from .adapters import discover_adapters
from .adapters.base import BaseGameAdapter
from .config import CN_TZ, atomic_write_text, now_cn
from .http_client import build_client, request_json
from .llm_parser import LLMParser
from .merger import ScrapeResult, dump_json, load_history, load_manual, merge
from .models import GameData, MaintenanceInfo, ManualOverride, RadarData, RedeemCode

logger = logging.getLogger(__name__)

DEFAULT_DATA_URL = (
    "https://raw.githubusercontent.com/Kaga33/astrbot_plugin_game_radar/main/data/latest.json"
)
DEFAULT_FALLBACK_DATA_URL = (
    "https://cdn.jsdelivr.net/gh/Kaga33/astrbot_plugin_game_radar@main/data/latest.json"
)
REMOTE_TIMEOUT = httpx.Timeout(5.0, connect=3.0)
REMOTE_FAIL_COOLDOWN = timedelta(minutes=10)
FALLBACK_FAIL_COOLDOWN = timedelta(minutes=2)
PUSH_KEY_RETENTION = timedelta(days=60)


def _parse_data_urls(raw: str) -> list[str]:
    urls = [part.strip() for part in re.split(r"[\s,]+", raw or "") if part.strip()]
    if not urls:
        urls = [DEFAULT_DATA_URL]
    if urls == [DEFAULT_DATA_URL]:
        urls.append(DEFAULT_FALLBACK_DATA_URL)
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
}

_ALL_TOKENS = {"", "all", "全部", "所有"}

_STATUS_TEXT = {
    "upcoming": "🟡 即将开始",
    "ongoing": "🔴 维护中",
    "completed": "🟢 已完成",
}


def resolve_game_id(
    query: str | None,
    adapters: Sequence[type[BaseGameAdapter]] | None = None,
) -> str | None:
    """Resolve user-provided game name or alias to canonical game_id, or None for all."""
    raw = (query or "").strip()
    lowered = raw.lower()
    if lowered in _ALL_TOKENS:
        return None
    if lowered in GAME_ALIASES:
        return GAME_ALIASES[lowered]

    adapter_list = list(adapters) if adapters is not None else discover_adapters()
    for adapter in adapter_list:
        if adapter.game_id.lower() == lowered or adapter.display_name.lower() == lowered:
            return adapter.game_id

    supported = "、".join(f"{a.display_name}({a.game_id})" for a in adapter_list)
    raise ValueError(f"未识别的游戏：{raw}。当前支持：{supported}")


class RadarService:
    """Pure Python service managing radar fetching, caching, and fallback."""

    def __init__(
        self,
        data_dir: Path,
        *,
        fetch_mode: Literal["auto", "direct", "remote"] = "auto",
        data_url: str = DEFAULT_DATA_URL,
        cache_ttl_minutes: int = 15,
        llm_parser: LLMParser | None = None,
        bundled_latest_path: Path | None = None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.cache_path = self.data_dir / "cache.json"
        self.manual_path = self.data_dir / "manual_override.json"
        self.fetch_mode = fetch_mode
        self.data_url = data_url.strip() or DEFAULT_DATA_URL
        self.data_urls = _parse_data_urls(self.data_url)
        self.cache_ttl = timedelta(minutes=max(0, cache_ttl_minutes))
        self.llm_parser = llm_parser
        self.bundled_latest_path = bundled_latest_path

        self._lock = asyncio.Lock()
        self._memory_data: RadarData | None = None
        self._memory_fetched_at: datetime | None = None
        self._remote_failed_at: datetime | None = None
        self._fallback_served_at: datetime | None = None
        self._fallback_source: str | None = None

    def _load_manual_safe(self) -> ManualOverride:
        if not self.manual_path.exists():
            return ManualOverride()
        try:
            return load_manual(self.manual_path)
        except ValueError as exc:
            logger.warning("读取本地人工兜底文件失败，已忽略：%s", exc)
            return ManualOverride()

    def _is_cache_fresh(self, now: datetime) -> bool:
        if self.cache_ttl <= timedelta(0):
            return False
        fetched_at = self._memory_fetched_at
        if fetched_at is None and self.cache_path.exists():
            try:
                mtime = self.cache_path.stat().st_mtime
                fetched_at = datetime.fromtimestamp(mtime, tz=CN_TZ)
            except OSError:
                return False
        if fetched_at is None:
            return False
        return (now - fetched_at) < self.cache_ttl

    def _save_cache(self, data: RadarData, now: datetime) -> None:
        self._memory_data = data
        self._memory_fetched_at = now
        try:
            dump_json(data, self.cache_path)
        except OSError as exc:
            logger.warning("写入缓存 %s 失败：%s", self.cache_path, exc)

    async def _fetch_remote(self, now: datetime) -> RadarData:
        last_exc: Exception | None = None
        remote_data: RadarData | None = None
        async with build_client() as client:
            for url in self.data_urls:
                try:
                    raw = await request_json(
                        client,
                        "GET",
                        url,
                        max_retries=0,
                        timeout=REMOTE_TIMEOUT,
                    )
                    remote_data = RadarData.model_validate(raw)
                    break
                except Exception as exc:
                    last_exc = exc
                    logger.debug("远程地址 %s 拉取失败：%s", url, exc)

        if remote_data is None:
            assert last_exc is not None
            raise last_exc

        self._remote_failed_at = None
        return merge(
            history=remote_data,
            scraped={},
            manual=self._load_manual_safe(),
            adapters=discover_adapters(),
            now=now,
        )

    async def _fetch_direct(self, history: RadarData | None, now: datetime) -> RadarData:
        adapters = discover_adapters()
        scraped: dict[str, ScrapeResult] = {}

        async def _run_one(adapter: BaseGameAdapter) -> tuple[str, ScrapeResult]:
            codes = None
            maintenance = None
            try:
                codes = await adapter.fetch_codes()
            except Exception as exc:
                logger.warning("[%s] 直连抓取兑换码失败：%s", adapter.game_id, exc)
            try:
                maintenance = await adapter.fetch_maintenance()
            except Exception as exc:
                logger.warning("[%s] 直连抓取维护公告失败：%s", adapter.game_id, exc)
            return adapter.game_id, ScrapeResult(codes=codes, maintenance=maintenance)

        async with build_client() as client:
            instances = [cls(client=client, llm=self.llm_parser, now=now) for cls in adapters]
            results = await asyncio.gather(*(_run_one(inst) for inst in instances))
            for gid, res in results:
                scraped[gid] = res

        if all(r.codes is None and r.maintenance is None for r in scraped.values()):
            raise RuntimeError("所有游戏数据源直连抓取均失败")

        return merge(
            history=history,
            scraped=scraped,
            manual=self._load_manual_safe(),
            adapters=adapters,
            now=now,
        )

    async def get_data(self, *, force_refresh: bool = False) -> tuple[RadarData, str]:
        """Fetch RadarData with caching, mode fallback, and status refresh."""
        async with self._lock:
            now = now_cn()
            adapters = discover_adapters()
            existing = self._memory_data or load_history(self.cache_path)

            if not force_refresh and existing is not None and self._is_cache_fresh(now):
                refreshed = merge(
                    history=existing,
                    scraped={},
                    manual=self._load_manual_safe(),
                    adapters=adapters,
                    now=now,
                )
                self._memory_data = refreshed
                return refreshed, "cache"

            if (
                not force_refresh
                and self._fallback_served_at is not None
                and (now - self._fallback_served_at) < FALLBACK_FAIL_COOLDOWN
            ):
                if existing is not None:
                    fallback = merge(
                        history=existing,
                        scraped={},
                        manual=self._load_manual_safe(),
                        adapters=adapters,
                        now=now,
                    )
                    return fallback, "stale"
                if self.bundled_latest_path and self.bundled_latest_path.exists():
                    bundled = load_history(self.bundled_latest_path)
                    if bundled is not None:
                        fallback = merge(
                            history=bundled,
                            scraped={},
                            manual=self._load_manual_safe(),
                            adapters=adapters,
                            now=now,
                        )
                        return fallback, "bundled"

            last_exc: Exception | None = None
            skip_remote = (
                not force_refresh
                and self.fetch_mode == "auto"
                and self._remote_failed_at is not None
                and (now - self._remote_failed_at) < REMOTE_FAIL_COOLDOWN
            )
            if self.fetch_mode in {"remote", "auto"} and not skip_remote:
                try:
                    data = await self._fetch_remote(now)
                    self._fallback_served_at = None
                    self._fallback_source = None
                    self._save_cache(data, now)
                    return data, "remote"
                except Exception as exc:
                    last_exc = exc
                    self._remote_failed_at = now
                    logger.warning("远程拉取 latest.json 失败：%s", exc)

            if self.fetch_mode in {"direct", "auto"}:
                try:
                    data = await self._fetch_direct(existing, now)
                    self._fallback_served_at = None
                    self._fallback_source = None
                    self._save_cache(data, now)
                    return data, "direct"
                except Exception as exc:
                    last_exc = exc
                    logger.warning("直连抓取失败：%s", exc)

            if existing is not None:
                self._fallback_served_at = now
                self._fallback_source = "stale"
                fallback = merge(
                    history=existing,
                    scraped={},
                    manual=self._load_manual_safe(),
                    adapters=adapters,
                    now=now,
                )
                return fallback, "stale"

            if self.bundled_latest_path and self.bundled_latest_path.exists():
                bundled = load_history(self.bundled_latest_path)
                if bundled is not None:
                    self._fallback_served_at = now
                    self._fallback_source = "bundled"
                    fallback = merge(
                        history=bundled,
                        scraped={},
                        manual=self._load_manual_safe(),
                        adapters=adapters,
                        now=now,
                    )
                    return fallback, "bundled"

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


def _format_code_lines(codes: list[RedeemCode], *, include_expired: bool = False) -> list[str]:
    selected = codes if include_expired else [c for c in codes if c.status == "active"]
    if not selected:
        return ["  暂无有效兑换码。"]
    lines: list[str] = []
    for c in selected:
        srv = "国服" if c.server == "cn" else "国际服"
        exp = _fmt_dt(c.expire_at)
        reward = c.rewards or "详见公告"
        tag = "[已过期] " if c.status == "expired" else ""
        lines.append(f"  - {tag}{c.code}（{srv}）| 奖励：{reward} | 过期：{exp}")
    return lines


def _format_maint_lines(items: list[MaintenanceInfo]) -> list[str]:
    if not items:
        return ["  暂无近期维护公告。"]
    lines: list[str] = []
    for m in items[:2]:
        ver = f"v{m.version} " if m.version else ""
        status = _STATUS_TEXT.get(m.status, m.status)
        end_str = _fmt_dt(m.end_time)
        if m.end_time is not None and m.end_time_estimated:
            end_str = f"约 {end_str}"
        comp = f" | 补偿：{m.compensation}" if m.compensation else ""
        lines.append(
            f"  - {ver}{status} | {_fmt_dt(m.start_time)} ~ {end_str}{comp}"
        )
    return lines


def format_codes_message(
    data: RadarData,
    game_id: str | None = None,
    *,
    include_expired: bool = False,
) -> str:
    targets = _iter_target_games(data, game_id)
    if not targets:
        return "未找到该游戏的数据。"
    parts: list[str] = ["🎁 游戏前瞻/活动兑换码"]
    for gid, gdata in targets:
        parts.append(f"\n【{gdata.name} ({gid})】")
        parts.extend(_format_code_lines(gdata.codes, include_expired=include_expired))
    parts.append(f"\n更新时间：{data.generated_at.strftime('%Y-%m-%d %H:%M')} (+08:00)")
    return "\n".join(parts)


def format_maintenance_message(data: RadarData, game_id: str | None = None) -> str:
    targets = _iter_target_games(data, game_id)
    if not targets:
        return "未找到该游戏的数据。"
    parts: list[str] = ["🛠️ 游戏版本停服维护情报"]
    for gid, gdata in targets:
        parts.append(f"\n【{gdata.name} ({gid})】")
        parts.extend(_format_maint_lines(gdata.maintenance))
    parts.append(f"\n更新时间：{data.generated_at.strftime('%Y-%m-%d %H:%M')} (+08:00)")
    return "\n".join(parts)


def format_overview_message(
    data: RadarData,
    game_id: str | None = None,
    source_tag: str = "",
) -> str:
    targets = _iter_target_games(data, game_id)
    if not targets:
        return "未找到该游戏的数据。"
    header = "📡 游戏前瞻与维护雷达"
    if source_tag:
        header += f"（数据源：{source_tag}）"
    parts: list[str] = [header]
    for gid, gdata in targets:
        parts.append(f"\n【{gdata.name} ({gid})】")
        parts.append("• 版本维护：")
        parts.extend(_format_maint_lines(gdata.maintenance))
        parts.append("• 有效兑换码：")
        parts.extend(_format_code_lines(gdata.codes, include_expired=False))
    parts.append(f"\n数据生成时间：{data.generated_at.strftime('%Y-%m-%d %H:%M')} (+08:00)")
    return "\n".join(parts)


class SubscriptionStore:
    """Persistent subscription & push deduplication store."""

    def __init__(self, data_dir: Path) -> None:
        self.path = Path(data_dir) / "subscriptions.json"
        self.initialized: bool = False
        self.targets: dict[str, list[str]] = {}
        self.pushed_codes: set[str] = set()
        self.pushed_maintenance: set[str] = set()
        self.pushed_last_seen: dict[str, str] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self.initialized = bool(raw.get("initialized", False))
                targets = raw.get("targets") or {}
                if isinstance(targets, dict):
                    self.targets = {
                        str(k): [str(g) for g in v]
                        for k, v in targets.items()
                        if isinstance(v, list)
                    }
                self.pushed_codes = {str(x) for x in (raw.get("pushed_codes") or [])}
                self.pushed_maintenance = {
                    str(x) for x in (raw.get("pushed_maintenance") or [])
                }
                last_seen = raw.get("pushed_last_seen") or {}
                if isinstance(last_seen, dict):
                    self.pushed_last_seen = {
                        str(k): str(v) for k, v in last_seen.items()
                    }
        except (OSError, ValueError) as exc:
            logger.warning("读取订阅文件 %s 失败，将使用空状态：%s", self.path, exc)

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "initialized": self.initialized,
            "targets": self.targets,
            "pushed_codes": sorted(self.pushed_codes),
            "pushed_maintenance": sorted(self.pushed_maintenance),
            "pushed_last_seen": dict(sorted(self.pushed_last_seen.items())),
        }
        rendered = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        atomic_write_text(self.path, rendered)

    def subscribe(self, umo: str, game_ids: Sequence[str]) -> list[str]:
        existing = list(self.targets.get(umo, []))
        for gid in game_ids:
            if gid not in existing:
                existing.append(gid)
        self.targets[umo] = existing
        self._save()
        return list(existing)

    def unsubscribe(self, umo: str, game_ids: Sequence[str] | None = None) -> list[str]:
        if game_ids is None:
            self.targets.pop(umo, None)
            self._save()
            return []
        existing = [g for g in self.targets.get(umo, []) if g not in set(game_ids)]
        if existing:
            self.targets[umo] = existing
        else:
            self.targets.pop(umo, None)
        self._save()
        return list(existing)

    def get_subscriptions(self, umo: str) -> list[str]:
        return list(self.targets.get(umo, []))

    def list_targets(self) -> dict[str, list[str]]:
        return {k: list(v) for k, v in self.targets.items()}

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

    def compute_push_notifications(self, data: RadarData) -> dict[str, str]:
        """Determine unseen active codes & upcoming/ongoing maintenance to push."""
        active_code_keys: dict[str, tuple[str, RedeemCode]] = {}
        active_maint_keys: dict[str, tuple[str, MaintenanceInfo]] = {}
        known_keys: set[str] = set()

        for gid, gdata in data.games.items():
            for c in gdata.codes:
                c_key = f"{gid}:{c.code}"
                known_keys.add(c_key)
                if c.status == "active":
                    active_code_keys[c_key] = (gid, c)
            for m in gdata.maintenance:
                m_key = f"{gid}:{m.start_time.isoformat()}:{m.status}"
                known_keys.add(m_key)
                if m.version:
                    known_keys.add(f"{gid}:{m.version}:{m.status}")
                if m.status in {"upcoming", "ongoing"}:
                    active_maint_keys[m_key] = (gid, m)

        if not self.initialized:
            self.pushed_codes.update(active_code_keys.keys())
            self.pushed_maintenance.update(active_maint_keys.keys())
            self._prune_pushed_keys(known_keys, data.generated_at)
            self.initialized = True
            self._save()
            return {}

        new_codes_by_game: dict[str, list[RedeemCode]] = {}
        for key, (gid, code_obj) in active_code_keys.items():
            if key not in self.pushed_codes:
                new_codes_by_game.setdefault(gid, []).append(code_obj)

        new_maint_by_game: dict[str, list[MaintenanceInfo]] = {}
        for key, (gid, maint_obj) in active_maint_keys.items():
            legacy_key = (
                f"{gid}:{maint_obj.version}:{maint_obj.status}" if maint_obj.version else None
            )
            already_pushed = (key in self.pushed_maintenance) or (
                legacy_key is not None and legacy_key in self.pushed_maintenance
            )
            if not already_pushed:
                new_maint_by_game.setdefault(gid, []).append(maint_obj)

        if not new_codes_by_game and not new_maint_by_game:
            if self._prune_pushed_keys(known_keys, data.generated_at):
                self._save()
            return {}

        notifications: dict[str, str] = {}
        for umo, sub_games in self.targets.items():
            chunks: list[str] = []
            for gid in sub_games:
                gdata = data.games.get(gid)
                gname = gdata.name if gdata else gid
                c_list = new_codes_by_game.get(gid, [])
                m_list = new_maint_by_game.get(gid, [])
                if not c_list and not m_list:
                    continue
                sec: list[str] = [f"【{gname}】"]
                if c_list:
                    sec.append("🎁 新增有效兑换码：")
                    sec.extend(_format_code_lines(c_list, include_expired=False))
                if m_list:
                    sec.append("🛠️ 维护状态更新：")
                    sec.extend(_format_maint_lines(m_list))
                chunks.append("\n".join(sec))
            if chunks:
                notifications[umo] = "📡 游戏雷达自动播报\n\n" + "\n\n".join(chunks)

        self.pushed_codes.update(active_code_keys.keys())
        self.pushed_maintenance.update(active_maint_keys.keys())
        self._prune_pushed_keys(known_keys, data.generated_at)
        self._save()
        return notifications
