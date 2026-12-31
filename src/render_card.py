from __future__ import annotations

import base64
import hashlib
import html
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Protocol

from .code_ranking import (
    filter_and_sort_codes,
    get_code_field,
    is_valid_active_code,
)
from .config import CN_TZ, ROOT_DIR, now_cn
from .regions import (
    REGION_NAMES,
    SUBREGIONS,
    code_gap_notice,
    display_code_tags,
    item_region,
    matches_region,
)

ASSETS_DIR = ROOT_DIR / "assets"

_BUNNY_POSES = frozenset({"guide", "play", "listen", "nap", "soon", "maint", "check"})

_YAML_VERSION_RE = re.compile(r"(?m)^version:\s*['\"]?([^'\"\r\n#]+)['\"]?")
_TOML_VERSION_RE = re.compile(r'(?m)^version\s*=\s*["\']([^"\']+)["\']')

_STATUS_LABELS: dict[str, str] = {
    "ongoing": "维护中",
    "upcoming": "即将维护",
    "completed": "已完成",
    "normal": "正常",
    "unknown": "未知",
}

_SOURCE_LABELS: dict[str, str] = {
    "remote": "远程最新",
    "cache": "本地缓存(实时状态)",
    "direct": "直连采集",
    "stale": "离线缓存(较旧)",
    "bundled": "内置快照",
}

_THEME_ALIASES: dict[str, str] = {
    "dark": "dark",
    "night": "dark",
    "深色": "dark",
    "暗色": "dark",
    "夜间": "dark",
    "light": "light",
    "day": "light",
    "浅色": "light",
    "亮色": "light",
    "日间": "light",
    "auto": "auto",
    "自动": "auto",
}

_PASTEL_PALETTES: tuple[tuple[str, str, str], ...] = (
    ("#E0F2FE", "#BAE6FD", "#0284C7"),
    ("#EDE9FE", "#DDD6FE", "#7C3AED"),
    ("#FCE7F3", "#FBCFE8", "#DB2777"),
    ("#DCFCE7", "#BBF7D0", "#059669"),
    ("#FEF3C7", "#FDE68A", "#D97706"),
    ("#E0E7FF", "#C7D2FE", "#4F46E5"),
    ("#CCFBF1", "#99F6E4", "#0D9488"),
    ("#FFEDD5", "#FED7AA", "#EA580C"),
)

_CHECK_ICON_SVG = (
    '<svg class="sub-check-icon" viewBox="0 0 12 12" width="10" height="10" '
    'fill="none" aria-hidden="true">'
    '<path d="M2.0 5.6L4.6 8.2L10.0 2.8" stroke="currentColor" stroke-width="1.8" '
    'stroke-linecap="round" stroke-linejoin="round"/>'
    "</svg>"
)


class _GameMetadata(Protocol):
    """Only these two attributes are required from a game adapter or offline catalog."""

    @property
    def game_id(self) -> str: ...

    @property
    def display_name(self) -> str: ...


@dataclass(frozen=True)
class _SnapshotGame:
    game_id: str
    display_name: str
    supported_servers: tuple[str, ...]


@dataclass(frozen=True)
class _MaintenanceBrief:
    status: str
    version: str | None
    title: str
    start_time: datetime | None
    end_time: datetime | None
    end_time_estimated: bool
    compensation: str
    unresolved_delay: bool = False


@dataclass(frozen=True)
class _ServerStatusInfo:
    server: str
    status: str  # ongoing | upcoming | normal | unknown
    active_codes: int
    maint: _MaintenanceBrief | None


@dataclass(frozen=True)
class _GameStatusSnapshot:
    overall: str  # ongoing | upcoming | normal | unknown
    total_active_codes: int
    servers: dict[str, _ServerStatusInfo]


def resolve_card_theme(
    theme: str | None = None,
    *,
    now: datetime | None = None,
) -> Literal["dark", "light"]:
    """Resolve card theme into 'dark' or 'light' (defaults to dark; auto switches by CN hour)."""
    normalized = _THEME_ALIASES.get((theme or "").strip().lower(), "dark")
    if normalized == "light":
        return "light"
    if normalized == "auto":
        ref_now = now or now_cn()
        if ref_now.tzinfo is not None:
            ref_now = ref_now.astimezone(CN_TZ)
        return "light" if 7 <= ref_now.hour < 19 else "dark"
    return "dark"


def get_project_version() -> str:
    """Read project version from metadata.yaml, falling back to pyproject.toml or 0.2.0."""
    metadata_path = ROOT_DIR / "metadata.yaml"
    if metadata_path.is_file():
        try:
            content = metadata_path.read_text(encoding="utf-8")
            match = _YAML_VERSION_RE.search(content)
            if match:
                ver = match.group(1).strip()
                if ver:
                    return ver
        except OSError:
            pass

    pyproject_path = ROOT_DIR / "pyproject.toml"
    if pyproject_path.is_file():
        try:
            content = pyproject_path.read_text(encoding="utf-8")
            match = _TOML_VERSION_RE.search(content)
            if match:
                ver = match.group(1).strip()
                if ver:
                    return ver
        except OSError:
            pass

    return "0.2.0"


def _encode_data_uri(raw: bytes, mime: str) -> str:
    encoded = base64.b64encode(raw).decode("ascii")
    return f"data:{mime};base64,{encoded}"


def _guess_image_mime(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix == ".svg":
        return "image/svg+xml"
    if suffix == ".webp":
        return "image/webp"
    if suffix in {".jpg", ".jpeg"}:
        return "image/jpeg"
    return "image/png"


def load_logo_data_uri(assets_dir: Path | None = None, *, pose: str = "star") -> str:
    """Embed a single pose, falling back to the star logo and then an initial badge."""
    base_dir = assets_dir or ASSETS_DIR
    candidates = [base_dir / "logo.svg", base_dir / "logo.png"]
    if pose in _BUNNY_POSES:
        candidates.insert(0, base_dir / "bunny" / f"{pose}.png")
    for candidate in candidates:
        try:
            path = candidate.resolve()
            if not path.is_relative_to(base_dir.resolve()) or not path.is_file():
                continue
            raw = path.read_bytes()
        except (OSError, RuntimeError):
            continue
        if not raw or (candidate.suffix == ".png" and not raw.startswith(b"\x89PNG\r\n\x1a\n")):
            continue
        return _encode_data_uri(raw, _guess_image_mime(candidate))
    badge = _build_initial_badge_svg("game-pulse-radar", "Game Pulse Radar")
    return _encode_data_uri(badge.encode("utf-8"), "image/svg+xml")


def _render_logo_html(assets_dir: Path | None, *, pose: str) -> str:
    uri = load_logo_data_uri(assets_dir, pose=pose)
    return (
        f'<img class="sw-logo" src="{uri}" alt="游戏动态雷达 · 值班兔" '
        'width="54" height="54">'
    )


def _build_initial_badge_svg(game_id: str, display_name: str) -> str:
    digest = hashlib.sha256(game_id.encode("utf-8")).digest()
    bg_start, bg_end, accent = _PASTEL_PALETTES[digest[0] % len(_PASTEL_PALETTES)]
    raw_label = (display_name or game_id or "?").strip()
    initial = raw_label[0].upper() if raw_label else "?"
    safe_initial = html.escape(initial, quote=True)
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" width="64" height="64">'
        '<defs><linearGradient id="bg" x1="0" y1="0" x2="1" y2="1">'
        f'<stop offset="0%" stop-color="{bg_start}"/>'
        f'<stop offset="100%" stop-color="{bg_end}"/>'
        "</linearGradient></defs>"
        f'<rect x="2" y="2" width="60" height="60" rx="16" fill="url(#bg)" '
        f'stroke="{accent}" stroke-opacity="0.35" stroke-width="2"/>'
        f'<text x="32" y="40" text-anchor="middle" '
        'font-family="PingFang SC, Microsoft YaHei, sans-serif" '
        f'font-size="28" font-weight="700" fill="{accent}">{safe_initial}</text>'
        "</svg>"
    )


def load_game_icon_data_uri(
    game_id: str,
    display_name: str,
    icon_filename: str = "",
    assets_dir: Path | None = None,
) -> str:
    """Load a game icon as base64 data URI, falling back to a pastel SVG initial badge."""
    base_dir = assets_dir or ASSETS_DIR
    filename = icon_filename.strip() or f"{game_id}.png"
    # Unknown subscriptions and offline snapshots may supply their own game IDs.
    # Reject paths on both Windows and POSIX, including links outside the icon folder.
    if re.fullmatch(r"[\w.-]+\.(?:png|webp|jpe?g|svg)", filename, re.IGNORECASE):
        icon_dir = base_dir / "icons"
        try:
            icon_path = (icon_dir / filename).resolve()
            if icon_path.parent == icon_dir.resolve() and icon_path.is_file():
                return _encode_data_uri(icon_path.read_bytes(), _guess_image_mime(icon_path))
        except (OSError, RuntimeError):
            pass
    fallback_svg = _build_initial_badge_svg(game_id, display_name)
    return _encode_data_uri(fallback_svg.encode("utf-8"), "image/svg+xml")


def _extract_display_aliases(adapter: _GameMetadata) -> list[str]:
    aliases: list[str] = []
    seen = {adapter.display_name.strip().lower()}
    for raw in getattr(adapter, "aliases", ()):
        cleaned = str(raw).strip()
        lowered = cleaned.lower()
        if cleaned and lowered not in seen:
            seen.add(lowered)
            aliases.append(cleaned)
    if not aliases:
        aliases.append(adapter.game_id)
    return aliases[:3]


def _get_field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _game_metadata(
    adapters: Sequence[_GameMetadata] | None, radar_data: Any | None = None
) -> Sequence[_GameMetadata]:
    """Use injected metadata, live adapter discovery, or the available offline snapshot."""
    if adapters is not None:
        return list(adapters)
    try:
        from .adapters import discover_adapters
    except ModuleNotFoundError as exc:
        if exc.name not in {"httpx", "pydantic"}:
            raise
    else:
        return discover_adapters()

    games = _get_field(radar_data, "games", {})
    if not isinstance(games, Mapping):
        return []
    catalog = []
    for gid, game in games.items():
        servers = dict.fromkeys(
            str(_get_field(record, "server", "cn") or "cn")
            for field in ("codes", "maintenance")
            for record in _get_field(game, field, ()) or ()
        )
        name = str(_get_field(game, "name", "") or gid)
        catalog.append(_SnapshotGame(str(gid), name, tuple(servers)))
    return catalog


def _parse_optional_dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.astimezone(CN_TZ) if value.tzinfo else value.replace(tzinfo=CN_TZ)
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip())
            return parsed.astimezone(CN_TZ) if parsed.tzinfo else parsed.replace(tzinfo=CN_TZ)
        except ValueError:
            return None
    return None


def _to_maint_brief(raw_maint: Any) -> _MaintenanceBrief:
    end_time = _parse_optional_dt(_get_field(raw_maint, "end_time", None))
    estimated = bool(_get_field(raw_maint, "end_time_estimated", False))
    status = str(_get_field(raw_maint, "status", "") or "")
    title = str(_get_field(raw_maint, "title", "") or "")
    delayed = estimated and end_time is None and any(k in title for k in ("延期", "延迟", "延长"))
    if delayed and status == "completed":
        status = "unknown"
    return _MaintenanceBrief(
        status=status,
        version=_get_field(raw_maint, "version", None),
        title=title,
        unresolved_delay=delayed,
        start_time=_parse_optional_dt(_get_field(raw_maint, "start_time", None)),
        end_time=end_time,
        end_time_estimated=estimated,
        compensation=str(_get_field(raw_maint, "compensation", "") or ""),
    )


def _derive_game_status(
    game_id: str,
    servers: Sequence[str],
    radar_data: Any | None,
) -> _GameStatusSnapshot:
    games_map = _get_field(radar_data, "games", None) if radar_data is not None else None
    gdata = games_map.get(game_id) if isinstance(games_map, Mapping) else None

    if gdata is None:
        return _GameStatusSnapshot(
            overall="unknown",
            total_active_codes=0,
            servers={
                srv: _ServerStatusInfo(server=srv, status="unknown", active_codes=0, maint=None)
                for srv in servers
            },
        )

    raw_codes = _get_field(gdata, "codes", ()) or ()
    raw_maint = _get_field(gdata, "maintenance", ()) or ()

    code_counts: dict[str, int] = {srv: 0 for srv in servers}
    for item in raw_codes:
        if not is_valid_active_code(item):
            continue
        for srv in servers:
            if matches_region(item, srv):
                code_counts[srv] += 1

    maint_by_srv: dict[str, list[_MaintenanceBrief]] = {srv: [] for srv in servers}
    for item in raw_maint:
        brief = _to_maint_brief(item)
        for srv in servers:
            if matches_region(item, srv):
                maint_by_srv[srv].append(brief)

    server_infos: dict[str, _ServerStatusInfo] = {}
    for srv in servers:
        items = maint_by_srv.get(srv, [])
        ongoing = [m for m in items if m.status == "ongoing"]
        upcoming = [m for m in items if m.status == "upcoming"]
        if ongoing:
            ongoing.sort(key=lambda m: m.start_time.timestamp() if m.start_time else 0.0)
            chosen: _MaintenanceBrief | None = ongoing[0]
            srv_status = "ongoing"
        elif upcoming:
            upcoming.sort(
                key=lambda m: m.start_time.timestamp() if m.start_time else float("inf")
            )
            chosen = upcoming[0]
            srv_status = "upcoming"
        elif not items or items[0].status == "unknown":
            chosen = items[0] if items else None
            srv_status = "unknown"
        else:
            chosen = None
            srv_status = "normal"

        server_infos[srv] = _ServerStatusInfo(
            server=srv,
            status=srv_status,
            active_codes=code_counts.get(srv, 0),
            maint=chosen,
        )

    statuses = {info.status for info in server_infos.values()}
    if "ongoing" in statuses:
        overall = "ongoing"
    elif "upcoming" in statuses:
        overall = "upcoming"
    elif "normal" in statuses:
        overall = "normal"
    else:
        overall = "unknown"

    return _GameStatusSnapshot(
        overall=overall,
        total_active_codes=sum(
            1 for row in raw_codes if is_valid_active_code(row)
            and any(matches_region(row, srv) for srv in servers)
        ),
        servers=server_infos,
    )


def _format_data_meta(
    radar_data: Any | None,
    data_source: str,
    checked_at: datetime | None = None,
) -> str:
    if radar_data is None:
        return "实时状态暂未同步（拉取失败），游戏状态标记为未知"
    gen_dt = _parse_optional_dt(
        _get_field(radar_data, "content_time", None) or _get_field(radar_data, "generated_at", None)
    )
    src_label = _SOURCE_LABELS.get(data_source.strip().lower(), data_source.strip() or "缓存")
    notice = _get_field(radar_data, "_snapshot_notice", "")
    if notice:
        src_label += f" · {notice}"
    if checked_at is not None and gen_dt is not None:
        checked_dt = checked_at.astimezone(CN_TZ) if checked_at.tzinfo else checked_at.replace(
            tzinfo=CN_TZ
        )
        checked_str = checked_dt.strftime("%Y-%m-%d %H:%M")
        if checked_str != gen_dt.strftime("%Y-%m-%d %H:%M"):
            gen_short = (
                gen_dt.strftime("%H:%M")
                if checked_dt.date() == gen_dt.date()
                else gen_dt.strftime("%m-%d %H:%M")
            )
            return f"最近同步：{checked_str} · 内容变更：{gen_short} (+08:00) · 来源：{src_label}"
    time_text = gen_dt.strftime("%Y-%m-%d %H:%M (+08:00)") if gen_dt else "时间未知"
    return f"数据更新时间：{time_text} · 来源：{src_label}"


def _format_maint_detail(info: _ServerStatusInfo) -> str:
    if info.maint and info.maint.unresolved_delay:
        return "维护延期，开服时间未确认"
    if info.status == "unknown":
        return "状态未知（数据暂未同步）"
    if info.status == "normal" or info.maint is None:
        return "当前运行正常，暂无待开始停服维护"

    m = info.maint
    parts: list[str] = []
    if m.title.startswith("[日服]"):
        parts.append("日服")
    if m.version:
        ver = m.version.strip()
        parts.append(ver if ver.lower().startswith("v") else f"v{ver}")
    if m.start_time is not None:
        start_s = m.start_time.strftime("%m-%d %H:%M")
        if m.end_time is not None:
            end_s = m.end_time.strftime("%H:%M")
            if m.end_time.date() != m.start_time.date():
                end_s = m.end_time.strftime("%m-%d %H:%M")
            est = " (预计)" if m.end_time_estimated else ""
            parts.append(f"{start_s} ~ {end_s}{est}")
        else:
            parts.append(f"{start_s} 开始")
    elif m.title:
        parts.append(m.title)
    if m.compensation:
        parts.append(f"补偿：{m.compensation}")
    return " · ".join(parts) if parts else _STATUS_LABELS.get(info.status, info.status)


def _render_status_badge(status: str) -> str:
    label = _STATUS_LABELS.get(status, "未知")
    safe_status = status if status in _STATUS_LABELS else "unknown"
    return (
        f'<span class="sw-badge status-{safe_status}">'
        f'<span class="sw-dot status-{safe_status}"></span>'
        f'<span class="badge-label">{html.escape(label, quote=True)}</span>'
        "</span>"
    )


def _inventory_badge(radar_data: Any, gid: str, count: int) -> str:
    incomplete = bool(code_gap_notice(radar_data, gid))
    label = "待核实" if incomplete or _get_field(radar_data, "_snapshot_notice", "") else "暂无"
    if count:
        label = f"已收录 {count}" if incomplete else f"{count} 码"
    return (
        f'<span class="code-badge {"has" if count else "none"}">'
        f'<span class="badge-label">{label}</span></span>'
    )


def _render_game_card_html(
    adapter: _GameMetadata,
    *,
    radar_data: Any | None = None,
    subscribed_servers: Sequence[str] | None = None,
    assets_dir: Path | None = None,
) -> str:
    icon_uri = load_game_icon_data_uri(
        adapter.game_id,
        adapter.display_name,
        getattr(adapter, "icon_filename", ""),
        assets_dir=assets_dir,
    )
    safe_name = html.escape(adapter.display_name, quote=True)
    aliases = _extract_display_aliases(adapter)
    safe_aliases = html.escape(" / ".join(aliases), quote=True)

    servers = tuple(getattr(adapter, "supported_servers", ("cn", "global")))
    sub_set = {str(s).strip().lower() for s in (subscribed_servers or ())}
    servers += tuple(s for s in SUBREGIONS if s in sub_set)
    snapshot = _derive_game_status(adapter.game_id, servers, radar_data)
    is_game_subbed = bool(sub_set)

    server_chips: list[str] = []
    for srv in servers:
        label = REGION_NAMES.get(srv, srv)
        srv_info = snapshot.servers.get(srv)
        srv_status = srv_info.status if srv_info else "unknown"
        safe_srv_status = srv_status if srv_status in _STATUS_LABELS else "unknown"
        srv_status_label = _STATUS_LABELS.get(safe_srv_status, "未知")
        is_srv_subbed = srv in sub_set
        chip_cls = f"srv-chip srv-{srv if srv in {'cn', 'global'} else 'other'}"
        name_cls = "srv-chip-name is-subbed" if is_srv_subbed else "srv-chip-name"
        check_html = _CHECK_ICON_SVG if is_srv_subbed else ""
        server_chips.append(
            f'<span class="{chip_cls}">'
            f'<span class="{name_cls}">'
            f'<span class="badge-label">{html.escape(label, quote=True)}</span>'
            f"{check_html}"
            "</span>"
            f'<span class="srv-chip-state status-{safe_srv_status}">'
            f'<span class="badge-label">{html.escape(srv_status_label, quote=True)}</span>'
            "</span>"
            "</span>"
        )

    code_badge_html = _inventory_badge(radar_data, adapter.game_id, snapshot.total_active_codes)

    sub_tag_html = (
        '<span class="sw-sub-pill"><span class="badge-label">已订阅</span></span>'
        if is_game_subbed
        else ""
    )
    safe_overall = snapshot.overall if snapshot.overall in _STATUS_LABELS else "unknown"
    row_cls = f"sw-row status-{safe_overall}" + (" is-subscribed" if is_game_subbed else "")

    return (
        f'<div class="{row_cls}">'
        '<div class="sw-col-game">'
        '<div class="sw-icon-box">'
        f'<img class="sw-icon" src="{icon_uri}" alt="{safe_name}" width="42" height="42">'
        "</div>"
        '<div class="sw-game-text">'
        '<div class="sw-name-line">'
        f'<span class="sw-name">{safe_name}</span>'
        f"{sub_tag_html}"
        "</div>"
        f'<div class="sw-alias">简称：{safe_aliases}</div>'
        "</div>"
        "</div>"
        f'<div class="sw-col-srvs">{"".join(server_chips)}</div>'
        f'<div class="sw-col-codes">{code_badge_html}</div>'
        "</div>"
    )


def _format_version_badge(version: str | None) -> str:
    ver = (version or get_project_version()).strip() or "0.2.0"
    return ver if ver.lower().startswith("v") else f"v{ver}"


def _build_shared_card_css() -> str:
    return """
  * {
    box-sizing: border-box;
    margin: 0;
    padding: 0;
  }
  :root {
    --font-sans: "PingFang SC", "Microsoft YaHei UI", "Hiragino Sans GB", "Noto Sans CJK SC",
      "Segoe UI", sans-serif;
    --font-mono: "JetBrains Mono", "Cascadia Code", "Consolas", "Microsoft YaHei UI",
      "PingFang SC", monospace;
  }
  html.theme-light {
    --bg: #FFFFFF;
    --band: #F4F5F7;
    --line: #E2E5EA;
    --line-strong: #111827;
    --ink: #0B0D11;
    --ink-2: #374151;
    --muted: #59616E;
    --icon-border: #D1D5DB;
    --icon-bg: #FFFFFF;
    --row-sub-bg: #FAFCFF;
    --row-ongoing-bg: #FFF8F8;
    --row-upcoming-bg: #FFFDF5;
    --pill-ver-bg: #0B0D11;
    --pill-ver-text: #FFFFFF;
    --pill-count-bg: #F4F5F7;
    --pill-count-text: #0B0D11;
    --pill-sub-bg: #EFF6FF;
    --pill-sub-text: #1D4ED8;
    --pill-off-bg: #F3F4F6;
    --pill-off-text: #4B5563;
    --sub-accent: #1D4ED8;
    --code-accent: #B45309;
    --cmd-code-bg: #FFFFFF;
    --cmd-code-text: #0B0D11;
    --status-normal-bg: #ECFDF5;
    --status-normal-text: #047857;
    --status-normal-dot: #047857;
    --status-completed-bg: #ECFDF5;
    --status-completed-text: #047857;
    --status-completed-dot: #047857;
    --status-upcoming-bg: #FFFBEB;
    --status-upcoming-text: #B45309;
    --status-upcoming-dot: #B45309;
    --status-ongoing-bg: #DC2626;
    --status-ongoing-text: #FFFFFF;
    --status-ongoing-dot: #DC2626;
    --status-unknown-bg: #F3F4F6;
    --status-unknown-text: #4B5563;
    --status-unknown-dot: #6B7280;
    --code-pill-bg: #0B0D11;
    --code-pill-text: #FFFFFF;
    --exp-urgent-bg: #FEF2F2;
    --exp-urgent-text: #B91C1C;
    --exp-normal-bg: #F3F4F6;
    --exp-normal-text: #374151;
    --exp-perm-bg: #ECFDF5;
    --exp-perm-text: #047857;
    --tag-bg: #FEF3C7;
    --tag-text: #9A4806;
    --srv-name-bg: #E5E7EB;
    --srv-name-text: #1F2937;
    --srv-sub-bg: #DBEAFE;
    --srv-sub-text: #1D4ED8;
    --srv-normal-bg: #DCFCE7;
    --srv-normal-text: #046C4E;
    --srv-upcoming-bg: #FEF3C7;
    --srv-upcoming-text: #9A4806;
    --srv-ongoing-bg: #DC2626;
    --srv-ongoing-text: #FFFFFF;
    --srv-unknown-bg: #F3F4F6;
    --srv-unknown-text: #4B5563;
    --cmd-divider: #D5DAE2;
  }
  html.theme-dark {
    --bg: #0D1014;
    --band: #161B22;
    --line: #262C36;
    --line-strong: #E6EDF3;
    --ink: #F3F4F6;
    --ink-2: #D1D5DB;
    --muted: #9CA3AF;
    --icon-border: #434D5D;
    --icon-bg: #1C232D;
    --row-sub-bg: #111A28;
    --row-ongoing-bg: #221318;
    --row-upcoming-bg: #1E1A11;
    --pill-ver-bg: #F3F4F6;
    --pill-ver-text: #0D1014;
    --pill-count-bg: #1E242E;
    --pill-count-text: #E5E7EB;
    --pill-sub-bg: rgba(59, 130, 246, 0.22);
    --pill-sub-text: #93C5FD;
    --pill-off-bg: #1E242E;
    --pill-off-text: #9CA3AF;
    --sub-accent: #60A5FA;
    --code-accent: #FBBF24;
    --cmd-code-bg: #0D1014;
    --cmd-code-text: #F3F4F6;
    --status-normal-bg: rgba(16, 185, 129, 0.16);
    --status-normal-text: #34D399;
    --status-normal-dot: #34D399;
    --status-completed-bg: rgba(16, 185, 129, 0.16);
    --status-completed-text: #34D399;
    --status-completed-dot: #34D399;
    --status-upcoming-bg: rgba(245, 158, 11, 0.18);
    --status-upcoming-text: #FBBF24;
    --status-upcoming-dot: #FBBF24;
    --status-ongoing-bg: #E11D48;
    --status-ongoing-text: #FFFFFF;
    --status-ongoing-dot: #FB7185;
    --status-unknown-bg: #1E242E;
    --status-unknown-text: #9CA3AF;
    --status-unknown-dot: #9CA3AF;
    --code-pill-bg: #F3F4F6;
    --code-pill-text: #0D1014;
    --exp-urgent-bg: rgba(225, 29, 72, 0.22);
    --exp-urgent-text: #FDA4AF;
    --exp-normal-bg: #1E242E;
    --exp-normal-text: #D1D5DB;
    --exp-perm-bg: rgba(16, 185, 129, 0.16);
    --exp-perm-text: #34D399;
    --tag-bg: rgba(245, 158, 11, 0.18);
    --tag-text: #FCD34D;
    --srv-name-bg: #252C37;
    --srv-name-text: #E5E7EB;
    --srv-sub-bg: #172E54;
    --srv-sub-text: #93C5FD;
    --srv-normal-bg: #103229;
    --srv-normal-text: #6EE7B7;
    --srv-upcoming-bg: #3B2A0F;
    --srv-upcoming-text: #FCD34D;
    --srv-ongoing-bg: #C81E3E;
    --srv-ongoing-text: #FFFFFF;
    --srv-unknown-bg: #1D222B;
    --srv-unknown-text: #9CA3AF;
    --cmd-divider: #2D3542;
  }
  html {
    background: var(--bg);
    min-height: 100%;
  }
  body {
    width: 100%;
    max-width: 860px;
    margin: 0 auto;
    padding: 24px 26px;
    font-family: var(--font-sans);
    background: transparent;
    color: var(--ink);
    line-height: 1.45;
  }
  .sw-header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 16px;
    padding-bottom: 16px;
    border-bottom: 2px solid var(--line-strong);
  }
  .sw-brand {
    display: flex;
    align-items: center;
    gap: 14px;
    min-width: 0;
  }
  .sw-logo {
    width: 54px;
    height: 54px;
    border-radius: 12px;
    border: 1px solid var(--icon-border);
    background: var(--icon-bg);
    flex-shrink: 0;
    display: block;
  }
  .sw-title {
    font-size: 23px;
    font-weight: 800;
    color: var(--ink);
    letter-spacing: -0.02em;
    line-height: 1.2;
  }
  .sw-sub {
    margin-top: 3px;
    font-size: 13px;
    color: var(--ink-2);
    line-height: 1.35;
  }
  .sw-header-right {
    display: flex;
    flex-direction: column;
    align-items: flex-end;
    gap: 6px;
    flex-shrink: 0;
  }
  .sw-top-badges {
    display: flex;
    align-items: center;
    gap: 6px;
  }
  .pill {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 5px;
    height: 24px;
    padding: 0 10px;
    border-radius: 4px;
    font-size: 12px;
    font-weight: 700;
    line-height: 1;
    white-space: nowrap;
  }
  .pill-version {
    background: var(--pill-ver-bg);
    color: var(--pill-ver-text);
    font-family: var(--font-mono);
  }
  .pill-count {
    background: var(--pill-count-bg);
    color: var(--pill-count-text);
  }
  .pill-sub {
    background: var(--pill-sub-bg);
    color: var(--pill-sub-text);
  }
  .pill-off {
    background: var(--pill-off-bg);
    color: var(--pill-off-text);
  }
  .badge-label {
    display: inline-block;
    line-height: 1;
  }
  .sw-sec-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    margin: 18px 0 8px;
  }
  .sw-sec-title {
    font-size: 15px;
    font-weight: 800;
    color: var(--ink);
    line-height: 1.2;
  }
  .sw-legend {
    display: inline-flex;
    align-items: center;
    gap: 12px;
    font-size: 12px;
    color: var(--ink-2);
    line-height: 1.2;
  }
  .sw-lg-item {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    line-height: 1;
  }
  .sw-lg-sub {
    color: var(--sub-accent);
    font-weight: 700;
  }
  .sw-feed-head {
    display: grid;
    grid-template-columns: minmax(0, 1fr) 312px 84px;
    gap: 12px;
    padding: 7px 12px;
    background: var(--band);
    font-size: 12px;
    font-weight: 700;
    color: var(--muted);
    border-top: 1px solid var(--line);
    border-bottom: 1px solid var(--line);
  }
  .sw-feed-head .right {
    text-align: right;
  }
  .sw-feed {
    border-bottom: 1.5px solid var(--line-strong);
  }
  .sw-row {
    display: grid;
    grid-template-columns: minmax(0, 1fr) 312px 84px;
    align-items: center;
    gap: 12px;
    padding: 9px 12px;
    border-bottom: 1px solid var(--line);
    border-left: 4px solid transparent;
  }
  .sw-row:last-child {
    border-bottom: none;
  }
  .sw-row.is-subscribed {
    border-left-color: var(--sub-accent);
    background: var(--row-sub-bg);
  }
  .sw-row.status-upcoming {
    border-left-color: var(--status-upcoming-dot);
    background: var(--row-upcoming-bg);
  }
  .sw-row.status-ongoing {
    border-left-color: var(--status-ongoing-dot);
    background: var(--row-ongoing-bg);
  }
  .sw-col-game {
    display: flex;
    align-items: center;
    gap: 12px;
    min-width: 0;
  }
  .sw-icon-box {
    width: 44px;
    height: 44px;
    border-radius: 9px;
    border: 1px solid var(--icon-border);
    overflow: hidden;
    background: var(--icon-bg);
    flex-shrink: 0;
  }
  .sw-icon {
    width: 42px;
    height: 42px;
    display: block;
    object-fit: cover;
  }
  .sw-game-text {
    min-width: 0;
  }
  .sw-name-line {
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
  }
  .sw-name {
    font-size: 15.5px;
    font-weight: 800;
    color: var(--ink);
    line-height: 1.25;
  }
  .sw-sub-pill {
    display: inline-flex;
    align-items: center;
    height: 20px;
    padding: 0 7px;
    border-radius: 4px;
    background: var(--pill-sub-bg);
    color: var(--pill-sub-text);
    font-size: 11.5px;
    font-weight: 700;
    line-height: 1;
    flex-shrink: 0;
  }
  .sw-alias {
    margin-top: 2px;
    font-size: 12px;
    color: var(--muted);
    line-height: 1.3;
  }
  .sw-col-srvs {
    display: grid;
    grid-template-columns: repeat(2, 152px);
    gap: 6px 8px;
    align-items: center;
    min-width: 0;
  }
  .srv-chip {
    display: grid;
    grid-template-columns: 74px 78px;
    align-items: stretch;
    height: 28px;
    border-radius: 5px;
    overflow: hidden;
  }
  .srv-chip-name {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 4px;
    padding: 0 5px;
    background: var(--srv-name-bg);
    color: var(--srv-name-text);
    font-size: 12px;
    font-weight: 700;
    line-height: 1;
    white-space: nowrap;
  }
  .srv-chip-name.is-subbed {
    background: var(--srv-sub-bg);
    color: var(--srv-sub-text);
  }
  .srv-chip-state {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    padding: 0 5px;
    font-size: 12px;
    font-weight: 800;
    line-height: 1;
    white-space: nowrap;
  }
  .srv-chip-state.status-normal {
    background: var(--srv-normal-bg);
    color: var(--srv-normal-text);
  }
  .srv-chip-state.status-upcoming {
    background: var(--srv-upcoming-bg);
    color: var(--srv-upcoming-text);
  }
  .srv-chip-state.status-ongoing {
    background: var(--srv-ongoing-bg);
    color: var(--srv-ongoing-text);
  }
  .srv-chip-state.status-unknown {
    background: var(--srv-unknown-bg);
    color: var(--srv-unknown-text);
  }
  .sw-srv-pill {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 5px;
    height: 26px;
    padding: 0 9px;
    border-radius: 4px;
    background: var(--srv-sub-bg);
    color: var(--srv-sub-text);
    font-size: 12px;
    font-weight: 700;
    line-height: 1;
    white-space: nowrap;
  }
  .sub-check-icon {
    display: block;
    width: 11px;
    height: 11px;
    color: currentColor;
    flex-shrink: 0;
  }
  .sw-col-codes {
    display: flex;
    justify-content: flex-end;
    align-items: center;
  }
  .code-badge {
    display: inline-flex;
    align-items: center;
    font-family: var(--font-mono);
    font-size: 13px;
    line-height: 1;
    white-space: nowrap;
  }
  .code-badge.has {
    font-weight: 700;
    color: var(--code-accent);
  }
  .code-badge.none {
    font-weight: 500;
    color: var(--muted);
  }
  .sw-col-state {
    display: flex;
    justify-content: flex-end;
    align-items: center;
  }
  .sw-badge {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 5px;
    min-width: 84px;
    height: 26px;
    padding: 0 10px;
    border-radius: 4px;
    font-size: 12.5px;
    font-weight: 700;
    line-height: 1;
    white-space: nowrap;
    flex-shrink: 0;
  }
  .sw-badge.status-normal,
  .sw-badge.status-completed {
    background: var(--status-normal-bg);
    color: var(--status-normal-text);
  }
  .sw-badge.status-upcoming {
    background: var(--status-upcoming-bg);
    color: var(--status-upcoming-text);
  }
  .sw-badge.status-ongoing {
    background: var(--status-ongoing-bg);
    color: var(--status-ongoing-text);
  }
  .sw-badge.status-unknown {
    background: var(--status-unknown-bg);
    color: var(--status-unknown-text);
  }
  .sw-dot {
    width: 7px;
    height: 7px;
    border-radius: 999px;
    display: inline-block;
    flex-shrink: 0;
  }
  .sw-dot.status-normal,
  .sw-dot.status-completed {
    background: var(--status-normal-dot);
  }
  .sw-dot.status-upcoming {
    background: var(--status-upcoming-dot);
  }
  .sw-dot.status-ongoing {
    background: var(--status-ongoing-dot);
  }
  .sw-badge.status-ongoing .sw-dot {
    background: #FFFFFF;
  }
  .sw-dot.status-unknown {
    background: var(--status-unknown-dot);
  }
  .sw-cmd-grid {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 14px;
    margin-top: 8px;
  }
  .sw-cmd-group {
    background: var(--band);
    padding: 13px 15px;
    border-radius: 6px;
  }
  .sw-cmd-wide {
    grid-column: 1 / -1;
  }
  .sw-cmd-title {
    font-size: 13.5px;
    font-weight: 800;
    color: var(--ink);
    margin-bottom: 9px;
    padding-bottom: 5px;
    border-bottom: 1px solid var(--cmd-divider);
    line-height: 1.2;
  }
  .sw-cmd-items {
    display: flex;
    flex-direction: column;
    gap: 8px;
  }
  .sw-cmd-wide .sw-cmd-items {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 12px;
  }
  .sw-cmd-item {
    display: flex;
    flex-direction: column;
    align-items: flex-start;
    gap: 3px;
  }
  .cmd-code {
    display: inline-block;
    font-family: var(--font-mono);
    font-size: 12.5px;
    font-weight: 700;
    color: var(--cmd-code-text);
    background: var(--cmd-code-bg);
    padding: 3px 8px;
    border-radius: 4px;
    line-height: 1.25;
  }
  .sw-cmd-desc {
    font-size: 12px;
    color: var(--ink-2);
    line-height: 1.4;
  }
  .subs-feed {
    border-top: 1px solid var(--line);
    border-bottom: 1.5px solid var(--line-strong);
  }
  .sub-game-block {
    padding: 12px 14px;
    border-bottom: 1px solid var(--line);
    border-left: 4px solid var(--sub-accent);
    background: var(--bg);
  }
  .sub-game-block:last-child {
    border-bottom: none;
  }
  .sub-game-block.status-upcoming {
    border-left-color: var(--status-upcoming-dot);
    background: var(--row-upcoming-bg);
  }
  .sub-game-block.status-ongoing {
    border-left-color: var(--status-ongoing-dot);
    background: var(--row-ongoing-bg);
  }
  .sub-game-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    margin-bottom: 10px;
  }
  .sub-game-ident {
    display: flex;
    align-items: center;
    gap: 12px;
    min-width: 0;
  }
  .sub-game-title-wrap {
    min-width: 0;
  }
  .sub-game-name {
    font-size: 16px;
    font-weight: 800;
    color: var(--ink);
    line-height: 1.25;
  }
  .sub-game-id {
    font-family: var(--font-mono);
    font-size: 12px;
    color: var(--muted);
    margin-top: 2px;
    line-height: 1.2;
  }
  .sub-game-badges {
    display: flex;
    align-items: center;
    gap: 10px;
    flex-shrink: 0;
  }
  .sub-srv-list {
    display: flex;
    flex-direction: column;
    gap: 6px;
  }
  .sub-srv-row {
    display: grid;
    grid-template-columns: 84px 96px minmax(0, 1fr) auto;
    align-items: center;
    gap: 10px;
    padding: 8px 11px;
    background: var(--band);
    border-radius: 4px;
  }
  .sub-srv-detail {
    font-size: 12.5px;
    color: var(--ink-2);
    line-height: 1.4;
    min-width: 0;
    word-break: break-word;
  }
  .sub-srv-codes {
    font-family: var(--font-mono);
    font-size: 12px;
    font-weight: 600;
    color: var(--muted);
    white-space: nowrap;
    text-align: right;
    line-height: 1;
  }
  .sub-srv-codes.has-codes {
    font-weight: 700;
    color: var(--code-accent);
  }
  .empty-state {
    text-align: center;
    padding: 26px 20px;
    color: var(--ink-2);
    background: var(--band);
    border-top: 1px solid var(--line);
    border-bottom: 1.5px solid var(--line-strong);
  }
  .empty-state-title {
    font-size: 16px;
    font-weight: 800;
    color: var(--ink);
    margin-bottom: 6px;
  }
  .empty-state-desc {
    font-size: 13px;
    color: var(--muted);
    margin-bottom: 14px;
  }
  .empty-state-cmds {
    display: flex;
    justify-content: center;
    gap: 10px;
    flex-wrap: wrap;
  }
  .sw-footer {
    margin-top: 16px;
    padding-top: 12px;
    border-top: 1px solid var(--line);
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 14px;
    font-size: 12px;
    line-height: 1.45;
  }
  .sw-footer-meta {
    font-weight: 700;
    color: var(--ink);
  }
  .sw-footer-llm {
    margin-top: 2px;
    color: var(--muted);
  }
  .sw-footer-repo {
    font-family: var(--font-mono);
    font-size: 12px;
    font-weight: 700;
    color: var(--ink);
    flex-shrink: 0;
  }
  .codes-feed,
  .maint-feed {
    border-top: 1px solid var(--line);
    border-bottom: 1.5px solid var(--line-strong);
  }
  .code-game-block,
  .maint-game-block {
    padding: 13px 14px;
    border-bottom: 1px solid var(--line);
    border-left: 4px solid var(--code-accent);
    background: var(--bg);
  }
  .code-game-block:last-child,
  .maint-game-block:last-child {
    border-bottom: none;
  }
  .maint-game-block.status-ongoing {
    border-left-color: var(--status-ongoing-dot);
    background: var(--row-ongoing-bg);
  }
  .maint-game-block.status-upcoming {
    border-left-color: var(--status-upcoming-dot);
    background: var(--row-upcoming-bg);
  }
  .maint-game-block.status-completed,
  .maint-game-block.status-normal {
    border-left-color: var(--status-normal-dot);
  }
  .maint-game-block.status-unknown {
    border-left-color: var(--status-unknown-dot);
  }
  .code-list,
  .maint-list {
    display: flex;
    flex-direction: column;
    gap: 7px;
  }
  .code-item-row {
    display: grid;
    grid-template-columns: 32px minmax(150px, 210px) minmax(0, 1fr) auto;
    align-items: center;
    gap: 10px;
    padding: 9px 11px;
    background: var(--band);
    border-radius: 5px;
  }
  .code-rank {
    font-family: var(--font-mono);
    font-size: 12px;
    font-weight: 800;
    color: var(--muted);
    text-align: center;
    line-height: 1;
  }
  .code-rank.is-top {
    color: var(--code-accent);
  }
  .code-token-wrap {
    display: flex;
    align-items: center;
    min-width: 0;
  }
  .code-token {
    display: inline-block;
    font-family: var(--font-mono);
    font-size: 13.5px;
    font-weight: 800;
    letter-spacing: 0.03em;
    color: var(--code-pill-text);
    background: var(--code-pill-bg);
    padding: 5px 10px;
    border-radius: 4px;
    line-height: 1.2;
    word-break: break-all;
  }
  .code-info-col {
    min-width: 0;
  }
  .code-reward {
    font-size: 13.5px;
    font-weight: 700;
    color: var(--ink);
    line-height: 1.35;
    word-break: break-word;
  }
  .code-source-line {
    margin-top: 3px;
    display: flex;
    align-items: center;
    gap: 6px;
    flex-wrap: wrap;
    font-size: 11.5px;
    color: var(--muted);
    line-height: 1.25;
  }
  .code-srv-tag {
    display: inline-flex;
    align-items: center;
    height: 19px;
    padding: 0 7px;
    border-radius: 3px;
    background: var(--srv-name-bg);
    color: var(--srv-name-text);
    font-size: 11.5px;
    font-weight: 700;
    line-height: 1;
    white-space: nowrap;
  }
  .code-extra-tag {
    display: inline-flex;
    align-items: center;
    height: 19px;
    padding: 0 6px;
    border-radius: 3px;
    background: var(--tag-bg);
    color: var(--tag-text);
    font-size: 11.5px;
    font-weight: 700;
    line-height: 1;
    white-space: nowrap;
  }
  .code-exp-col {
    display: flex;
    justify-content: flex-end;
    align-items: center;
  }
  .exp-pill {
    display: inline-flex;
    align-items: center;
    height: 22px;
    padding: 0 8px;
    border-radius: 4px;
    font-family: var(--font-mono);
    font-size: 11.5px;
    font-weight: 700;
    line-height: 1;
    white-space: nowrap;
  }
  .exp-pill.urgent {
    background: var(--exp-urgent-bg);
    color: var(--exp-urgent-text);
  }
  .exp-pill.normal {
    background: var(--exp-normal-bg);
    color: var(--exp-normal-text);
  }
  .exp-pill.perm {
    background: var(--exp-perm-bg);
    color: var(--exp-perm-text);
  }
  .maint-item-row {
    display: flex;
    flex-direction: column;
    gap: 7px;
    padding: 10px 12px;
    background: var(--band);
    border-radius: 5px;
  }
  .maint-item-row.status-ongoing {
    border-left: 3px solid var(--status-ongoing-dot);
  }
  .maint-item-row.status-upcoming {
    border-left: 3px solid var(--status-upcoming-dot);
  }
  .maint-item-row.status-unknown {
    border-left: 3px solid var(--status-unknown-dot);
  }
  .maint-top-line {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    flex-wrap: wrap;
  }
  .maint-top-left {
    display: flex;
    align-items: center;
    gap: 7px;
    flex-wrap: wrap;
  }
  .maint-ver-pill {
    display: inline-flex;
    align-items: center;
    height: 24px;
    padding: 0 8px;
    border-radius: 4px;
    background: var(--pill-ver-bg);
    color: var(--pill-ver-text);
    font-family: var(--font-mono);
    font-size: 12px;
    font-weight: 800;
    line-height: 1;
  }
  .maint-countdown {
    display: inline-flex;
    align-items: center;
    height: 24px;
    padding: 0 9px;
    border-radius: 4px;
    font-size: 12px;
    font-weight: 800;
    line-height: 1;
    white-space: nowrap;
  }
  .maint-countdown.status-ongoing {
    background: var(--status-ongoing-bg);
    color: var(--status-ongoing-text);
  }
  .maint-countdown.status-upcoming {
    background: var(--status-upcoming-bg);
    color: var(--status-upcoming-text);
  }
  .maint-countdown.status-completed {
    background: var(--status-normal-bg);
    color: var(--status-normal-text);
  }
  .maint-countdown.status-unknown {
    background: var(--status-unknown-bg);
    color: var(--status-unknown-text);
  }
  .maint-title {
    font-size: 13.5px;
    font-weight: 700;
    color: var(--ink);
    line-height: 1.35;
  }
  .maint-meta-line {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    flex-wrap: wrap;
    font-size: 12.5px;
    color: var(--ink-2);
    line-height: 1.4;
  }
  .maint-time {
    font-family: var(--font-mono);
    font-weight: 700;
    color: var(--ink);
  }
  .maint-comp {
    font-weight: 700;
    color: var(--code-accent);
  }
  .games-alias-full {
    margin-top: 2px;
    font-size: 12px;
    color: var(--muted);
    line-height: 1.35;
    word-break: break-word;
  }
  .games-id-tag {
    font-family: var(--font-mono);
    font-size: 11.5px;
    color: var(--ink-2);
    background: var(--band);
    padding: 1px 6px;
    border-radius: 3px;
  }
"""


def build_help_card_html(
    adapters: Sequence[_GameMetadata] | None = None,
    version: str | None = None,
    *,
    radar_data: Any | None = None,
    data_source: str = "",
    checked_at: datetime | None = None,
    subscriptions: Mapping[str, Sequence[str]] | None = None,
    enable_push: bool | None = None,
    theme: str | None = None,
    now: datetime | None = None,
    assets_dir: Path | None = None,
) -> str:
    """Build a self-contained HTML help card with live game status, theme, and sub highlights."""
    adapter_list = _game_metadata(adapters, radar_data)
    resolved_theme = resolve_card_theme(theme, now=now)
    version_badge = html.escape(_format_version_badge(version), quote=True)
    game_count_label = html.escape(f"{len(adapter_list)} 款游戏支持", quote=True)

    sub_map = subscriptions or {}
    sub_pill_html = ""
    if subscriptions is not None:
        sub_count = sum(1 for a in adapter_list if sub_map.get(a.game_id))
        if sub_count > 0:
            push_suffix = (
                " · 推送已开"
                if enable_push is True
                else (" · 推送未开" if enable_push is False else "")
            )
            sub_label = f"已订阅 {sub_count} 款{push_suffix}"
            escaped_sub_label = html.escape(sub_label, quote=True)
            sub_pill_html = (
                '<span class="pill pill-sub">'
                f'<span class="badge-label">{escaped_sub_label}</span>'
                "</span>"
            )
        else:
            sub_pill_html = (
                '<span class="pill pill-off">'
                '<span class="badge-label">本会话暂未订阅</span>'
                "</span>"
            )

    if adapter_list:
        games_rows_html = "".join(
            _render_game_card_html(
                adapter,
                radar_data=radar_data,
                subscribed_servers=sub_map.get(adapter.game_id),
                assets_dir=assets_dir,
            )
            for adapter in adapter_list
        )
        games_section_body = (
            '<div class="sw-feed-head">'
            "<div>游戏与简称</div>"
            "<div>分服实时状态</div>"
            '<div class="right">有效兑换码</div>'
            "</div>"
            f'<div class="sw-feed">{games_rows_html}</div>'
        )
    else:
        games_section_body = '<div class="empty-state">暂未注册游戏适配器</div>'

    sub_hint_html = (
        '<span class="sw-lg-item sw-lg-sub">蓝底勾选=已订阅</span>'
        if subscriptions is not None and any(sub_map.get(a.game_id) for a in adapter_list)
        else ""
    )
    data_meta_line = html.escape(
        _format_data_meta(radar_data, data_source, checked_at=checked_at),
        quote=True,
    )
    shared_css = _build_shared_card_css()

    return f"""<!DOCTYPE html>
<html lang="zh-CN" class="theme-{resolved_theme}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=860, initial-scale=1">
<title>游戏前瞻雷达 · Game Pulse Radar</title>
<style>{shared_css}</style>
</head>
<body>
  <header class="sw-header">
    <div class="sw-brand">
      {_render_logo_html(assets_dir, pose="guide")}
      <div>
        <div class="sw-title">游戏前瞻雷达 · Game Pulse Radar</div>
        <div class="sw-sub">
          前瞻直播兑换码 · 版本停服维护时间 · 多游戏分服实时状态与订阅推送
        </div>
      </div>
    </div>
    <div class="sw-header-right">
      <div class="sw-top-badges">
        <span class="pill pill-version"><span class="badge-label">{version_badge}</span></span>
        <span class="pill pill-count">
          <span class="badge-label">{game_count_label}</span>
        </span>
      </div>
      {sub_pill_html}
    </div>
  </header>

  <section>
    <div class="sw-sec-head">
      <div class="sw-sec-title">支持游戏清单与实时状态</div>
      <div class="sw-legend">
        <span class="sw-lg-item"><span class="sw-dot status-normal"></span>正常</span>
        <span class="sw-lg-item"><span class="sw-dot status-upcoming"></span>即将维护</span>
        <span class="sw-lg-item"><span class="sw-dot status-ongoing"></span>维护中</span>
        {sub_hint_html}
      </div>
    </div>
    {games_section_body}
  </section>

  <section>
    <div class="sw-sec-head">
      <div class="sw-sec-title">常用指令速查</div>
      <div class="sw-legend">支持国服、国际服和蔚蓝档案日服 · 长清单末尾加 第2页</div>
    </div>
    <div class="sw-cmd-grid">
      <div class="sw-cmd-group">
        <div class="sw-cmd-title">今日动态</div>
        <div class="sw-cmd-items">
          <div class="sw-cmd-item">
            <code class="cmd-code">/radar 今日 [游戏] [区服]</code>
            <span class="sw-cmd-desc">看订阅内的新码、临期和维护。可加“全部”或“第2页”</span>
          </div>
          <div class="sw-cmd-item">
            <code class="cmd-code">/radar 临期 7天</code>
            <span class="sw-cmd-desc">查看明确截止的码和复制清单，可选 1 至 30 天</span>
          </div>
          <div class="sw-cmd-item">
            <code class="cmd-code">/radar 临期 7天 未领</code>
            <span class="sw-cmd-desc">只看你还没标记的临期码，按截止时间排序</span>
          </div>
          <div class="sw-cmd-item">
            <code class="cmd-code">/radar 维护历史 [游戏]</code>
            <span class="sw-cmd-desc">回看已结束提醒的维护、补偿和公告</span>
          </div>
        </div>
      </div>
      <div class="sw-cmd-group">
        <div class="sw-cmd-title">查码与个人记录</div>
        <div class="sw-cmd-items">
          <div class="sw-cmd-item">
            <code class="cmd-code">/radar 查码 ENDFIELD4PC</code>
            <span class="sw-cmd-desc">核对适用区服、平台限制、截止时间和来源</span>
          </div>
          <div class="sw-cmd-item">
            <code class="cmd-code">/radar 已领 兑换码 [游戏] [区服]</code>
            <span class="sw-cmd-desc">只记在你的清单里。发 /radar 撤销 加兑换码可取消</span>
          </div>
          <div class="sw-cmd-item">
            <code class="cmd-code">/radar 已领列表 [游戏] [区服]</code>
            <span class="sw-cmd-desc">回看当前快照能匹配的标记，最近标记的排在前面</span>
          </div>
          <div class="sw-cmd-item">
            <code class="cmd-code">/radar 未领 [游戏] [区服]</code>
            <span class="sw-cmd-desc">列出未标记的码，建议在私聊查看</span>
          </div>
        </div>
      </div>
      <div class="sw-cmd-group">
        <div class="sw-cmd-title">即时查询</div>
        <div class="sw-cmd-items">
          <div class="sw-cmd-item">
            <code class="cmd-code">/兑换码 [游戏] [国服|国际服]</code>
            <span class="sw-cmd-desc">
              按游戏分组，组内按奖励价值排序。也可用 /radar codes 和 /radar 兑换码
            </span>
          </div>
          <div class="sw-cmd-item">
            <code class="cmd-code">/维护 [游戏] [国服|国际服]</code>
            <span class="sw-cmd-desc">
              查看时间、倒计时与补偿，支持 /radar maint 和 /radar 维护
            </span>
          </div>
          <div class="sw-cmd-item">
            <code class="cmd-code">/radar [游戏] [区服]</code>
            <span class="sw-cmd-desc">快捷查看指定游戏维护状态与兑换码（同 /radar status）</span>
          </div>
          <div class="sw-cmd-item">
            <code class="cmd-code">/radar games [dark|light|text]</code>
            <span class="sw-cmd-desc">查看当前支持的全部游戏、常用简称与实时状态卡片</span>
          </div>
        </div>
      </div>

      <div class="sw-cmd-group">
        <div class="sw-cmd-title">推送订阅</div>
        <div class="sw-cmd-items">
          <div class="sw-cmd-item">
            <code class="cmd-code">/radar sub [游戏[区服] ...]</code>
            <span class="sw-cmd-desc">
              可批量订阅，如 /radar sub 鸣潮 原神全服 明日方舟国际服
            </span>
          </div>
          <div class="sw-cmd-item">
            <code class="cmd-code">/radar unsub [游戏[区服] ...]</code>
            <span class="sw-cmd-desc">退订指定游戏或区服，群聊清空全部订阅需要本人确认</span>
          </div>
          <div class="sw-cmd-item">
            <code class="cmd-code">/radar subs [dark|light|text]</code>
            <span class="sw-cmd-desc">查看当前会话订阅状态详情卡片，附加 text 输出纯文本</span>
          </div>
          <div class="sw-cmd-item">
            <code class="cmd-code">/radar 推送设置</code>
            <span class="sw-cmd-desc">选新码或维护，设置免打扰时段、日报和临期提醒</span>
          </div>
        </div>
      </div>

      <div class="sw-cmd-group sw-cmd-wide">
        <div class="sw-cmd-title">管理与帮助</div>
        <div class="sw-cmd-items">
          <div class="sw-cmd-item">
            <code class="cmd-code">/radar doctor [来源|云端] · /radar refresh</code>
            <span class="sw-cmd-desc">管理员查同步和补发，加“云端”查更新任务，refresh 刷新</span>
          </div>
          <div class="sw-cmd-item">
            <code class="cmd-code">/radar help [dark|light|text]</code>
            <span class="sw-cmd-desc">切换深浅主题，传 text 输出纯文本</span>
          </div>
        </div>
      </div>
    </div>
  </section>

  <footer class="sw-footer">
    <div>
      <div class="sw-footer-meta">{data_meta_line}</div>
      <div class="sw-footer-llm">
        支持自然语言直接问机器人（LLM Tool），例如“鸣潮有什么新兑换码？” · 图标归原厂商所有
      </div>
    </div>
    <div class="sw-footer-repo">Kaga33/astrbot_plugin_game_radar</div>
  </footer>
</body>
</html>
"""


def build_subs_card_html(
    subscriptions: Mapping[str, Sequence[str]],
    *,
    radar_data: Any | None = None,
    data_source: str = "",
    checked_at: datetime | None = None,
    enable_push: bool = False,
    push_interval_minutes: int = 30,
    adapters: Sequence[_GameMetadata] | None = None,
    version: str | None = None,
    theme: str | None = None,
    now: datetime | None = None,
    assets_dir: Path | None = None,
) -> str:
    """Build a dedicated HTML card displaying current session subscriptions and live status."""
    adapter_list = _game_metadata(adapters, radar_data)
    adapter_map = {a.game_id: a for a in adapter_list}
    resolved_theme = resolve_card_theme(theme, now=now)
    version_badge = html.escape(_format_version_badge(version), quote=True)

    ordered_gids: list[str] = [a.game_id for a in adapter_list if subscriptions.get(a.game_id)]
    for gid, srvs in subscriptions.items():
        if srvs and gid not in adapter_map:
            ordered_gids.append(gid)

    sub_count = len(ordered_gids)
    pose = "nap"
    if sub_count:
        pose = "listen" if enable_push else "guide"
    push_badge_cls = "pill pill-sub" if enable_push else "pill pill-off"
    push_badge_text = "定时推送已开启" if enable_push else "定时推送未开启"
    push_sub_line = (
        f"已订阅 {sub_count} 款游戏 · 每 {push_interval_minutes} 分钟自动检查新兑换码与维护变化"
        if enable_push
        else f"已订阅 {sub_count} 款游戏 · 请在 AstrBot 插件设置中开启 enable_push 以启用定时推送"
    )

    fallback = "中文码待核实" if _get_field(radar_data, "_snapshot_notice", "") else "暂无有效码"
    if ordered_gids:
        cards_html: list[str] = []
        for gid in ordered_gids:
            adapter = adapter_map.get(gid)
            display_name = adapter.display_name if adapter else gid
            icon_filename = getattr(adapter, "icon_filename", "") if adapter else ""
            raw_srvs = subscriptions.get(gid, ())
            sub_servers = [str(s).strip().lower() for s in raw_srvs if str(s).strip()]
            icon_uri = load_game_icon_data_uri(
                gid,
                display_name,
                icon_filename,
                assets_dir=assets_dir,
            )
            snapshot = _derive_game_status(gid, sub_servers, radar_data)
            safe_name = html.escape(display_name, quote=True)
            safe_gid = html.escape(gid, quote=True)
            safe_overall = snapshot.overall if snapshot.overall in _STATUS_LABELS else "unknown"
            overall_badge = _render_status_badge(snapshot.overall)
            gaps = {srv for srv in sub_servers if code_gap_notice(radar_data, gid, srv)}
            empty_codes = "清单待核实" if gaps else fallback
            total_text = (
                f"收录 {snapshot.total_active_codes} 条" if gaps
                else f"{snapshot.total_active_codes} 个有效码"
            )
            total_codes_badge = (
                '<span class="code-badge has">'
                f'<span class="badge-label">{total_text}</span>'
                "</span>"
                if snapshot.total_active_codes > 0
                else (
                    '<span class="code-badge none">'
                    f'<span class="badge-label">{empty_codes}</span>'
                    "</span>"
                )
            )

            srv_rows: list[str] = []
            for srv in sub_servers:
                srv_info = snapshot.servers.get(srv) or _ServerStatusInfo(
                    server=srv, status="unknown", active_codes=0, maint=None
                )
                srv_label = REGION_NAMES.get(srv, srv)
                srv_cls = f"sw-srv-pill srv-{srv if srv in {'cn', 'global'} else 'other'} is-subbed"
                detail_text = html.escape(_format_maint_detail(srv_info), quote=True)
                codes_cls = (
                    "sub-srv-codes has-codes" if srv_info.active_codes > 0 else "sub-srv-codes"
                )
                codes_text = (
                    f"{srv_info.active_codes} 个有效码"
                    if srv_info.active_codes > 0
                    else fallback
                )
                if srv in gaps:
                    codes_text = (
                        f"收录 {srv_info.active_codes} 码 · 清单待核实"
                        if srv_info.active_codes else "清单待核实"
                    )
                srv_rows.append(
                    '<div class="sub-srv-row">'
                    f'<span class="{srv_cls}">'
                    f'<span class="badge-label">{html.escape(srv_label, quote=True)}</span>'
                    f"{_CHECK_ICON_SVG}"
                    "</span>"
                    f"{_render_status_badge(srv_info.status)}"
                    f'<span class="sub-srv-detail">{detail_text}</span>'
                    f'<span class="{codes_cls}">{codes_text}</span>'
                    "</div>"
                )

            cards_html.append(
                f'<div class="sub-game-block status-{safe_overall}">'
                '<div class="sub-game-head">'
                '<div class="sub-game-ident">'
                '<div class="sw-icon-box">'
                f'<img class="sw-icon" src="{icon_uri}" alt="{safe_name}" width="42" height="42">'
                "</div>"
                '<div class="sub-game-title-wrap">'
                f'<div class="sub-game-name">{safe_name}</div>'
                f'<div class="sub-game-id">{safe_gid}</div>'
                "</div>"
                "</div>"
                '<div class="sub-game-badges">'
                f"{total_codes_badge}"
                f"{overall_badge}"
                "</div>"
                "</div>"
                f'<div class="sub-srv-list">{"".join(srv_rows)}</div>'
                "</div>"
            )
        body_html = f'<div class="subs-feed">{"".join(cards_html)}</div>'
    else:
        body_html = (
            '<div class="empty-state">'
            '<div class="empty-state-title">当前会话暂未订阅任何游戏</div>'
            '<div class="empty-state-desc">'
            "支持批量指定游戏与区服，订阅后将在发现新兑换码或维护状态变化时主动提醒"
            "</div>"
            '<div class="empty-state-cmds">'
            '<code class="cmd-code">/radar sub 鸣潮 原神全服 明日方舟国际服</code>'
            '<code class="cmd-code">/radar help</code>'
            "</div>"
            "</div>"
        )

    data_meta_line = html.escape(
        _format_data_meta(radar_data, data_source, checked_at=checked_at),
        quote=True,
    )
    shared_css = _build_shared_card_css()

    return f"""<!DOCTYPE html>
<html lang="zh-CN" class="theme-{resolved_theme}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=860, initial-scale=1">
<title>当前会话订阅看板 · Game Pulse Radar</title>
<style>{shared_css}</style>
</head>
<body>
  <header class="sw-header">
    <div class="sw-brand">
      {_render_logo_html(assets_dir, pose=pose)}
      <div>
        <div class="sw-title">当前会话订阅看板 · Radar Subscriptions</div>
        <div class="sw-sub">{html.escape(push_sub_line, quote=True)}</div>
      </div>
    </div>
    <div class="sw-header-right">
      <div class="sw-top-badges">
        <span class="pill pill-version"><span class="badge-label">{version_badge}</span></span>
        <span class="{push_badge_cls}">
          <span class="badge-label">{push_badge_text}</span>
        </span>
      </div>
      <span class="pill pill-count">
        <span class="badge-label">共订阅 {sub_count} 款游戏</span>
      </span>
    </div>
  </header>

  <section>
    <div class="sw-sec-head">
      <div class="sw-sec-title">已订阅游戏与分服状态</div>
      <div class="sw-legend">
        <span class="sw-lg-item"><span class="sw-dot status-normal"></span>正常</span>
        <span class="sw-lg-item"><span class="sw-dot status-upcoming"></span>即将维护</span>
        <span class="sw-lg-item"><span class="sw-dot status-ongoing"></span>维护中</span>
      </div>
    </div>
    {body_html}
  </section>

  <footer class="sw-footer">
    <div>
      <div class="sw-footer-meta">{data_meta_line}</div>
      <div class="sw-footer-llm">
        常用管理：/radar sub [游戏[区服]] · /radar unsub · /radar subs [dark|light|text]
      </div>
    </div>
    <div class="sw-footer-repo">Kaga33/astrbot_plugin_game_radar</div>
  </footer>
</body>
</html>
"""


def _format_duration_cn(seconds: float) -> str:
    total_mins = max(1, int(seconds // 60))
    days, rem_mins = divmod(total_mins, 24 * 60)
    hours, mins = divmod(rem_mins, 60)
    if days > 0:
        return f"{days}天{hours}小时" if hours > 0 else f"{days}天"
    if hours > 0:
        return f"{hours}小时{mins}分" if mins > 0 else f"{hours}小时"
    return f"{mins}分钟"


def _format_countdown(
    status: str,
    start_time: datetime | None,
    end_time: datetime | None,
    ref_now: datetime,
) -> str:
    if status == "ongoing":
        if end_time is not None and end_time > ref_now:
            return f"预计还剩 {_format_duration_cn((end_time - ref_now).total_seconds())}"
        return "正在维护中"
    if status == "upcoming":
        if start_time is not None and start_time > ref_now:
            return f"距开始 {_format_duration_cn((start_time - ref_now).total_seconds())}"
        return "即将开始"
    if status == "completed":
        return "维护已完成"
    return _STATUS_LABELS.get(status, status or "未知")


def _format_code_expiry_badge(
    expire_at: datetime | None,
    tags: Sequence[str],
    ref_now: datetime,
) -> str:
    """Return expiry badge HTML only when meaningful; omit '未公布' noise."""
    if expire_at is not None:
        remaining = (expire_at - ref_now).total_seconds()
        cls = "exp-pill urgent" if 0 <= remaining <= 24 * 3600 else "exp-pill normal"
        date_text = expire_at.strftime("%m-%d %H:%M")
        return f'<span class="{cls}"><span class="badge-label">截止 {date_text}</span></span>'
    if any("常驻" in str(t) for t in tags):
        return '<span class="exp-pill perm"><span class="badge-label">常驻有效</span></span>'
    return ""


def _resolve_codes_by_game(
    *,
    radar_data: Any | None = None,
    codes_by_game: Sequence[tuple[str, str, Sequence[Any]]] | None = None,
    game_id: str | None = None,
    server: str | None = None,
    adapter_map: Mapping[str, _GameMetadata],
) -> list[tuple[str, str, list[Any]]]:
    if codes_by_game is not None:
        out: list[tuple[str, str, list[Any]]] = []
        for gid, gname, items in codes_by_game:
            filtered = filter_and_sort_codes(items, include_expired=False, server=server)
            if filtered:
                resolved_name = gname or (
                    adapter_map[gid].display_name if gid in adapter_map else gid
                )
                out.append((gid, resolved_name, filtered))
        return out

    games_map = _get_field(radar_data, "games", None) if radar_data is not None else None
    if not isinstance(games_map, Mapping):
        return []

    target_ids = [game_id] if game_id is not None else list(games_map.keys())
    out = []
    for gid in target_ids:
        if gid is None or gid not in games_map:
            continue
        gdata = games_map[gid]
        raw_codes = _get_field(gdata, "codes", ()) or ()
        filtered = filter_and_sort_codes(raw_codes, include_expired=False, server=server)
        if not filtered:
            continue
        gname = str(
            _get_field(gdata, "name", "")
            or (adapter_map[gid].display_name if gid in adapter_map else gid)
        )
        out.append((gid, gname, filtered))
    return out


def build_codes_card_html(
    *,
    radar_data: Any | None = None,
    codes_by_game: Sequence[tuple[str, str, Sequence[Any]]] | None = None,
    game_id: str | None = None,
    server: str | None = None,
    title_override: str | None = None,
    subtitle_override: str | None = None,
    is_delta: bool = False,
    data_source: str = "",
    checked_at: datetime | None = None,
    adapters: Sequence[_GameMetadata] | None = None,
    version: str | None = None,
    theme: str | None = None,
    now: datetime | None = None,
    assets_dir: Path | None = None,
) -> str:
    """Build a self-contained HTML overview card for valid active redeem codes."""
    adapter_list = _game_metadata(adapters, radar_data)
    adapter_map = {a.game_id: a for a in adapter_list}
    resolved_theme = resolve_card_theme(theme, now=now)
    ref_now = now or now_cn()
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=CN_TZ)
    else:
        ref_now = ref_now.astimezone(CN_TZ)

    version_badge = html.escape(_format_version_badge(version), quote=True)
    grouped = _resolve_codes_by_game(
        radar_data=radar_data,
        codes_by_game=codes_by_game,
        game_id=game_id,
        server=server,
        adapter_map=adapter_map,
    )

    total_codes = sum(len(items) for _, _, items in grouped)
    srv_label = REGION_NAMES.get(server or "", server or "") if server else "全部区服"
    gap = "" if is_delta else code_gap_notice(radar_data, game_id, server)
    title = "已收录兑换码" if gap else "有效兑换码"
    title_text = title_override or (
        f"{grouped[0][1]} · {title}总览"
        if game_id is not None and len(grouped) == 1
        else ("已收录兑换码总览" if gap else "有效兑换码总览 · Active Codes")
    )
    subtitle_text = gap or subtitle_override or (
        f"按游戏分组，组内按奖励价值排序 · 已过滤过期与往期码 · 范围：{srv_label}"
    )
    total_label = f"收录 {total_codes} 条" if gap else f"共 {total_codes} 个有效码"

    if grouped:
        game_blocks: list[str] = []
        global_rank = 0
        for gid, gname, items in grouped:
            adapter = adapter_map.get(gid)
            icon_filename = getattr(adapter, "icon_filename", "") if adapter else ""
            icon_uri = load_game_icon_data_uri(
                gid,
                gname,
                icon_filename,
                assets_dir=assets_dir,
            )
            safe_gname = html.escape(gname, quote=True)
            safe_gid = html.escape(gid, quote=True)

            rows_html: list[str] = []
            for item in items:
                global_rank += 1
                code_str = str(get_code_field(item, "code", "") or "")
                srv = item_region(item)
                channel = str(get_code_field(item, "channel", "") or "").strip()
                rewards = str(get_code_field(item, "rewards", "") or "").strip() or "详见官方公告"
                source_title = str(get_code_field(item, "source_title", "") or "").strip()
                tags = [
                    str(t).strip()
                    for t in display_code_tags(radar_data, item)
                    if str(t).strip()
                ]
                expire_at = _parse_optional_dt(get_code_field(item, "expire_at", None))

                srv_text = REGION_NAMES.get(srv, srv)
                srv_meta = srv_text
                if channel and channel != srv_text:
                    srv_meta += f" · {channel}"
                tag_pills = "".join(
                    f'<span class="code-extra-tag">{html.escape(t, quote=True)}</span>'
                    for t in tags
                )
                source_html = (
                    f'<span>{html.escape(source_title, quote=True)}</span>'
                    if source_title
                    else ""
                )
                exp_badge = _format_code_expiry_badge(expire_at, tags, ref_now)
                rank_cls = "code-rank is-top" if global_rank <= 3 else "code-rank"

                rows_html.append(
                    '<div class="code-item-row">'
                    f'<span class="{rank_cls}">#{global_rank}</span>'
                    '<div class="code-token-wrap">'
                    f'<code class="code-token">{html.escape(code_str, quote=True)}</code>'
                    "</div>"
                    '<div class="code-info-col">'
                    f'<div class="code-reward">{html.escape(rewards, quote=True)}</div>'
                    '<div class="code-source-line">'
                    f'<span class="code-srv-tag">{html.escape(srv_meta, quote=True)}</span>'
                    f"{tag_pills}"
                    f"{source_html}"
                    "</div>"
                    "</div>"
                    f'<div class="code-exp-col">{exp_badge}</div>'
                    "</div>"
                )

            count_label = (
                f"收录 {len(items)} 条" if gap and code_gap_notice(radar_data, gid, server)
                else f"{len(items)} 个有效码"
            )
            game_blocks.append(
                '<div class="code-game-block">'
                '<div class="sub-game-head">'
                '<div class="sub-game-ident">'
                '<div class="sw-icon-box">'
                f'<img class="sw-icon" src="{icon_uri}" alt="{safe_gname}" width="42" height="42">'
                "</div>"
                '<div class="sub-game-title-wrap">'
                f'<div class="sub-game-name">{safe_gname}</div>'
                f'<div class="sub-game-id">{safe_gid}</div>'
                "</div>"
                "</div>"
                '<div class="sub-game-badges">'
                '<span class="code-badge has">'
                f'<span class="badge-label">{count_label}</span>'
                "</span>"
                "</div>"
                "</div>"
                f'<div class="code-list">{"".join(rows_html)}</div>'
                "</div>"
            )
        body_html = f'<div class="codes-feed">{"".join(game_blocks)}</div>'
    else:
        empty_text = "当前暂无有效兑换码"
        if server in SUBREGIONS:
            empty_text = f"暂未收录可确认适用于{REGION_NAMES[server]}的兑换码"
        elif _get_field(radar_data, "_snapshot_notice", ""):
            empty_text = "当前仅有兼容数据，中文码暂无法确认"
        elif gap:
            empty_text = "暂无法确认是否有可用兑换码"
        body_html = (
            '<div class="empty-state">'
            f'<div class="empty-state-title">{empty_text}</div>'
            '<div class="empty-state-desc">已自动过滤过期及往期历史兑换码</div>'
            "</div>"
        )

    data_meta_line = html.escape(
        _format_data_meta(radar_data, data_source, checked_at=checked_at),
        quote=True,
    )
    shared_css = _build_shared_card_css()

    return f"""<!DOCTYPE html>
<html lang="zh-CN" class="theme-{resolved_theme}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=860, initial-scale=1">
<title>{html.escape(title_text, quote=True)}</title>
<style>{shared_css}</style>
</head>
<body>
  <header class="sw-header">
    <div class="sw-brand">
      {_render_logo_html(assets_dir, pose="star")}
      <div>
        <div class="sw-title">{html.escape(title_text, quote=True)}</div>
        <div class="sw-sub">{html.escape(subtitle_text, quote=True)}</div>
      </div>
    </div>
    <div class="sw-header-right">
      <div class="sw-top-badges">
        <span class="pill pill-version"><span class="badge-label">{version_badge}</span></span>
        <span class="pill pill-sub">
          <span class="badge-label">{total_label}</span>
        </span>
      </div>
      <span class="pill pill-count">
        <span class="badge-label">{html.escape(srv_label, quote=True)}</span>
      </span>
    </div>
  </header>

  <section>
    <div class="sw-sec-head">
      <div class="sw-sec-title">{title}清单（奖励高价值优先）</div>
      <div class="sw-legend">共 {len(grouped)} 款游戏有码 · 纯码气泡可长按一键复制</div>
    </div>
    {body_html}
  </section>

  <footer class="sw-footer">
    <div>
      <div class="sw-footer-meta">{data_meta_line}</div>
      <div class="sw-footer-llm">
        提示：群聊合并转发内第 2~N 条为纯兑换码文本；/兑换码 [游戏] [dark|light|text]
      </div>
    </div>
    <div class="sw-footer-repo">Kaga33/astrbot_plugin_game_radar</div>
  </footer>
</body>
</html>
"""


def _resolve_maint_by_game(
    *,
    radar_data: Any | None = None,
    maint_by_game: Sequence[tuple[str, str, Sequence[Any]]] | None = None,
    game_id: str | None = None,
    server: str | None = None,
    adapter_map: Mapping[str, _GameMetadata],
) -> list[tuple[str, str, list[tuple[str, _MaintenanceBrief]]]]:
    out: list[tuple[str, str, list[tuple[str, _MaintenanceBrief]]]] = []
    if maint_by_game is not None:
        for gid, gname, items in maint_by_game:
            selected: list[tuple[str, _MaintenanceBrief]] = []
            for item in items:
                srv = item_region(item)
                if not matches_region(item, server):
                    continue
                selected.append((srv, _to_maint_brief(item)))
            if selected:
                resolved_name = gname or (
                    adapter_map[gid].display_name if gid in adapter_map else gid
                )
                out.append((gid, resolved_name, selected))
        return out

    games_map = _get_field(radar_data, "games", None) if radar_data is not None else None
    if not isinstance(games_map, Mapping):
        return []
    target_ids = [game_id] if game_id is not None else list(games_map.keys())
    for gid in target_ids:
        if gid is None or gid not in games_map:
            continue
        gdata = games_map[gid]
        raw_maint = _get_field(gdata, "maintenance", ()) or ()
        selected = []
        for item in raw_maint:
            srv = item_region(item)
            if not matches_region(item, server):
                continue
            selected.append((srv, _to_maint_brief(item)))
        if not selected:
            continue
        gname = str(
            _get_field(gdata, "name", "")
            or (adapter_map[gid].display_name if gid in adapter_map else gid)
        )
        out.append((gid, gname, selected[:4]))
    return out


def build_maintenance_card_html(
    *,
    radar_data: Any | None = None,
    maint_by_game: Sequence[tuple[str, str, Sequence[Any]]] | None = None,
    game_id: str | None = None,
    server: str | None = None,
    title_override: str | None = None,
    subtitle_override: str | None = None,
    data_source: str = "",
    checked_at: datetime | None = None,
    adapters: Sequence[_GameMetadata] | None = None,
    version: str | None = None,
    theme: str | None = None,
    now: datetime | None = None,
    assets_dir: Path | None = None,
) -> str:
    """Build a self-contained HTML card for game version maintenance status & countdowns."""
    adapter_list = _game_metadata(adapters, radar_data)
    adapter_map = {a.game_id: a for a in adapter_list}
    resolved_theme = resolve_card_theme(theme, now=now)
    ref_now = now or now_cn()
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=CN_TZ)
    else:
        ref_now = ref_now.astimezone(CN_TZ)

    version_badge = html.escape(_format_version_badge(version), quote=True)
    grouped = _resolve_maint_by_game(
        radar_data=radar_data,
        maint_by_game=maint_by_game,
        game_id=game_id,
        server=server,
        adapter_map=adapter_map,
    )

    # Choose from the windows actually shown, including filtered subscription pushes.
    windows = [m for _, _, items in grouped for _, m in items]
    ongoing_cnt = sum(m.status == "ongoing" for m in windows)
    upcoming_cnt = sum(m.status == "upcoming" for m in windows)
    delayed_cnt = sum(m.unresolved_delay for m in windows)
    if any(m.status == "ongoing" and not m.unresolved_delay for m in windows):
        pose = "maint"
    elif delayed_cnt:
        pose = "check"
    elif upcoming_cnt:
        pose = "soon"
    else:
        pose = "guide"

    srv_label = REGION_NAMES.get(server or "", server or "") if server else "全部区服"
    title_text = title_override or (
        f"{grouped[0][1]} · 停服维护情报"
        if game_id is not None and len(grouped) == 1
        else "游戏版本停服维护情报 · Maintenance"
    )
    subtitle = (subtitle_override or "").strip()
    subtitle_html = f'<div class="sw-sub">{html.escape(subtitle)}</div>' if subtitle else ""

    if ongoing_cnt > 0:
        summary_pill = (
            '<span class="sw-badge status-ongoing">'
            f'<span class="badge-label">{ongoing_cnt} 项维护中</span></span>'
        )
    elif upcoming_cnt > 0:
        summary_pill = (
            '<span class="sw-badge status-upcoming">'
            f'<span class="badge-label">{upcoming_cnt} 项即将维护</span></span>'
        )
    elif delayed_cnt:
        summary_pill = (
            '<span class="sw-badge status-unknown">'
            f'<span class="badge-label">{delayed_cnt} 项开服时间未确认</span></span>'
        )
    else:
        summary_pill = (
            '<span class="sw-badge status-completed">'
            '<span class="badge-label">近期无停服</span></span>'
        )

    if grouped:
        blocks: list[str] = []
        for gid, gname, items in grouped:
            adapter = adapter_map.get(gid)
            icon_filename = getattr(adapter, "icon_filename", "") if adapter else ""
            icon_uri = load_game_icon_data_uri(gid, gname, icon_filename, assets_dir=assets_dir)
            statuses = {m.status for _, m in items}
            if "ongoing" in statuses:
                overall = "ongoing"
            elif "upcoming" in statuses:
                overall = "upcoming"
            elif any(m.unresolved_delay for _, m in items):
                overall = "unknown"
            elif "completed" in statuses:
                overall = "completed"
            else:
                overall = "unknown"

            rows_html: list[str] = []
            for srv, m in items:
                safe_status = m.status if m.status in _STATUS_LABELS else "unknown"
                srv_text = REGION_NAMES.get(srv, srv)
                clean_ver = m.version.lstrip("vV") if m.version else ""
                ver_html = (
                    f'<span class="maint-ver-pill">v{html.escape(clean_ver, quote=True)}</span>'
                    if clean_ver
                    else ""
                )
                countdown = _format_countdown(m.status, m.start_time, m.end_time, ref_now)
                if m.unresolved_delay:
                    countdown = "延期，开服时间未确认"
                if m.start_time is not None:
                    start_s = m.start_time.strftime("%Y-%m-%d %H:%M")
                    if m.end_time is not None:
                        end_s = (
                            m.end_time.strftime("%H:%M")
                            if m.end_time.date() == m.start_time.date()
                            else m.end_time.strftime("%Y-%m-%d %H:%M")
                        )
                        est = " (预计)" if m.end_time_estimated else ""
                        time_range = f"{start_s} ~ {end_s}{est}"
                    else:
                        time_range = f"{start_s} 开始"
                else:
                    time_range = "时间待公布"

                escaped_comp = html.escape(m.compensation, quote=True)
                comp_html = (
                    f'<span class="maint-comp">补偿：{escaped_comp}</span>'
                    if m.compensation
                    else ""
                )
                title_line = (
                    f'<div class="maint-title">{html.escape(m.title, quote=True)}</div>'
                    if m.title
                    else ""
                )
                rows_html.append(
                    f'<div class="maint-item-row status-{safe_status}">'
                    '<div class="maint-top-line">'
                    '<div class="maint-top-left">'
                    f'<span class="code-srv-tag">{html.escape(srv_text, quote=True)}</span>'
                    f"{ver_html}"
                    f"{_render_status_badge(safe_status)}"
                    "</div>"
                    f'<span class="maint-countdown status-{safe_status}">'
                    f'<span class="badge-label">{html.escape(countdown, quote=True)}</span>'
                    "</span>"
                    "</div>"
                    f"{title_line}"
                    '<div class="maint-meta-line">'
                    f'<span class="maint-time">{html.escape(time_range, quote=True)}</span>'
                    f"{comp_html}"
                    "</div>"
                    "</div>"
                )

            blocks.append(
                f'<div class="maint-game-block status-{overall}">'
                '<div class="sub-game-head">'
                '<div class="sub-game-ident">'
                '<div class="sw-icon-box">'
                f'<img class="sw-icon" src="{icon_uri}" alt="{html.escape(gname, quote=True)}" '
                'width="42" height="42">'
                "</div>"
                '<div class="sub-game-title-wrap">'
                f'<div class="sub-game-name">{html.escape(gname, quote=True)}</div>'
                f'<div class="sub-game-id">{html.escape(gid, quote=True)}</div>'
                "</div>"
                "</div>"
                f'<div class="sub-game-badges">{_render_status_badge(overall)}</div>'
                "</div>"
                f'<div class="maint-list">{"".join(rows_html)}</div>'
                "</div>"
            )
        body_html = f'<div class="maint-feed">{"".join(blocks)}</div>'
    else:
        body_html = (
            '<div class="empty-state">'
            '<div class="empty-state-title">暂无近期停服维护公告</div>'
            '<div class="empty-state-desc">当前各关注区服暂无维护记录</div>'
            "</div>"
        )

    data_meta_line = html.escape(
        _format_data_meta(radar_data, data_source, checked_at=checked_at),
        quote=True,
    )
    shared_css = _build_shared_card_css()

    return f"""<!DOCTYPE html>
<html lang="zh-CN" class="theme-{resolved_theme}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=860, initial-scale=1">
<title>{html.escape(title_text, quote=True)}</title>
<style>{shared_css}</style>
</head>
<body>
  <header class="sw-header">
    <div class="sw-brand">
      {_render_logo_html(assets_dir, pose=pose)}
      <div>
        <div class="sw-title">{html.escape(title_text, quote=True)}</div>
        {subtitle_html}
      </div>
    </div>
    <div class="sw-header-right">
      <div class="sw-top-badges">
        <span class="pill pill-version"><span class="badge-label">{version_badge}</span></span>
        {summary_pill}
      </div>
      <span class="pill pill-count">
        <span class="badge-label">
          {html.escape(srv_label, quote=True)} · {len(grouped)} 款游戏
        </span>
      </span>
    </div>
  </header>

  <section>
    <div class="sw-sec-head">
      <div class="sw-sec-title">维护时段与倒计时（北京时间）</div>
      <div class="sw-legend">
        <span class="sw-lg-item"><span class="sw-dot status-ongoing"></span>维护中</span>
        <span class="sw-lg-item"><span class="sw-dot status-upcoming"></span>即将维护</span>
        <span class="sw-lg-item"><span class="sw-dot status-completed"></span>已完成</span>
      </div>
    </div>
    {body_html}
  </section>

  <footer class="sw-footer">
    <div>
      <div class="sw-footer-meta">{data_meta_line}</div>
      <div class="sw-footer-llm">
        常用指令：/维护 [游戏] [国服|国际服] · /radar [游戏] · 支持 dark / light / text 切换
      </div>
    </div>
    <div class="sw-footer-repo">Kaga33/astrbot_plugin_game_radar</div>
  </footer>
</body>
</html>
"""


def build_games_card_html(
    adapters: Sequence[_GameMetadata] | None = None,
    version: str | None = None,
    *,
    radar_data: Any | None = None,
    data_source: str = "",
    checked_at: datetime | None = None,
    subscriptions: Mapping[str, Sequence[str]] | None = None,
    theme: str | None = None,
    now: datetime | None = None,
    assets_dir: Path | None = None,
) -> str:
    """Build a dedicated HTML card listing all supported games, aliases, servers & live status."""
    adapter_list = _game_metadata(adapters, radar_data)
    resolved_theme = resolve_card_theme(theme, now=now)
    version_badge = html.escape(_format_version_badge(version), quote=True)
    sub_map = subscriptions or {}

    if adapter_list:
        rows_html: list[str] = []
        for adapter in adapter_list:
            icon_uri = load_game_icon_data_uri(
                adapter.game_id,
                adapter.display_name,
                getattr(adapter, "icon_filename", ""),
                assets_dir=assets_dir,
            )
            safe_name = html.escape(adapter.display_name, quote=True)
            safe_gid = html.escape(adapter.game_id, quote=True)
            all_aliases = []
            seen_a = {adapter.display_name.strip().lower()}
            for raw in getattr(adapter, "aliases", ()):
                cleaned = str(raw).strip()
                if cleaned and cleaned.lower() not in seen_a:
                    seen_a.add(cleaned.lower())
                    all_aliases.append(cleaned)
            alias_str = " / ".join(all_aliases) if all_aliases else adapter.game_id

            servers = tuple(getattr(adapter, "supported_servers", ("cn", "global")))
            sub_set = {str(s).strip().lower() for s in (sub_map.get(adapter.game_id) or ())}
            servers += tuple(s for s in SUBREGIONS if s in sub_set)
            snapshot = _derive_game_status(adapter.game_id, servers, radar_data)
            is_subbed = bool(sub_set)

            server_chips: list[str] = []
            for srv in servers:
                label = REGION_NAMES.get(srv, srv)
                srv_info = snapshot.servers.get(srv)
                srv_status = srv_info.status if srv_info else "unknown"
                safe_srv_status = srv_status if srv_status in _STATUS_LABELS else "unknown"
                srv_status_label = _STATUS_LABELS.get(safe_srv_status, "未知")
                is_srv_subbed = srv in sub_set
                name_cls = "srv-chip-name is-subbed" if is_srv_subbed else "srv-chip-name"
                check_html = _CHECK_ICON_SVG if is_srv_subbed else ""
                server_chips.append(
                    f'<span class="srv-chip srv-{srv if srv in {"cn", "global"} else "other"}">'
                    f'<span class="{name_cls}">'
                    f'<span class="badge-label">{html.escape(label, quote=True)}</span>'
                    f"{check_html}"
                    "</span>"
                    f'<span class="srv-chip-state status-{safe_srv_status}">'
                    f'<span class="badge-label">{html.escape(srv_status_label, quote=True)}</span>'
                    "</span>"
                    "</span>"
                )

            code_badge_html = _inventory_badge(
                radar_data, adapter.game_id, snapshot.total_active_codes,
            )
            sub_tag_html = (
                '<span class="sw-sub-pill"><span class="badge-label">已订阅</span></span>'
                if is_subbed
                else ""
            )
            safe_overall = snapshot.overall if snapshot.overall in _STATUS_LABELS else "unknown"
            row_cls = f"sw-row status-{safe_overall}" + (" is-subscribed" if is_subbed else "")
            rows_html.append(
                f'<div class="{row_cls}">'
                '<div class="sw-col-game">'
                '<div class="sw-icon-box">'
                f'<img class="sw-icon" src="{icon_uri}" alt="{safe_name}" width="42" height="42">'
                "</div>"
                '<div class="sw-game-text">'
                '<div class="sw-name-line">'
                f'<span class="sw-name">{safe_name}</span>'
                f'<code class="games-id-tag">{safe_gid}</code>'
                f"{sub_tag_html}"
                "</div>"
                f'<div class="games-alias-full">简称：{html.escape(alias_str, quote=True)}</div>'
                "</div>"
                "</div>"
                f'<div class="sw-col-srvs">{"".join(server_chips)}</div>'
                f'<div class="sw-col-codes">{code_badge_html}</div>'
                "</div>"
            )
        body_html = (
            '<div class="sw-feed-head">'
            "<div>游戏、ID 与全部简称</div>"
            "<div>分服实时状态</div>"
            '<div class="right">有效兑换码</div>'
            "</div>"
            f'<div class="sw-feed">{"".join(rows_html)}</div>'
        )
    else:
        body_html = '<div class="empty-state">暂未注册游戏适配器</div>'

    data_meta_line = html.escape(
        _format_data_meta(radar_data, data_source, checked_at=checked_at),
        quote=True,
    )
    shared_css = _build_shared_card_css()

    return f"""<!DOCTYPE html>
<html lang="zh-CN" class="theme-{resolved_theme}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=860, initial-scale=1">
<title>支持游戏清单 · Game Pulse Radar</title>
<style>{shared_css}</style>
</head>
<body>
  <header class="sw-header">
    <div class="sw-brand">
      {_render_logo_html(assets_dir, pose="play")}
      <div>
        <div class="sw-title">支持游戏与区服清单 · Supported Games</div>
        <div class="sw-sub">
          共支持 {len(adapter_list)} 款二游 · 均区分国服 / 国际服并展示实时状态
        </div>
      </div>
    </div>
    <div class="sw-header-right">
      <div class="sw-top-badges">
        <span class="pill pill-version"><span class="badge-label">{version_badge}</span></span>
        <span class="pill pill-count">
          <span class="badge-label">{len(adapter_list)} 款游戏支持</span>
        </span>
      </div>
    </div>
  </header>

  <section>
    <div class="sw-sec-head">
      <div class="sw-sec-title">游戏列表、别名与分服状态</div>
      <div class="sw-legend">
        <span class="sw-lg-item"><span class="sw-dot status-normal"></span>正常</span>
        <span class="sw-lg-item"><span class="sw-dot status-upcoming"></span>即将维护</span>
        <span class="sw-lg-item"><span class="sw-dot status-ongoing"></span>维护中</span>
      </div>
    </div>
    {body_html}
  </section>

  <section>
    <div class="sw-sec-head">
      <div class="sw-sec-title">快速上手示例</div>
    </div>
    <div class="sw-cmd-grid">
      <div class="sw-cmd-group">
        <div class="sw-cmd-title">查询示例</div>
        <div class="sw-cmd-items">
          <div class="sw-cmd-item">
            <code class="cmd-code">/兑换码 鸣潮</code>
            <span class="sw-cmd-desc">获取鸣潮全部有效兑换码总览卡片与逐条纯码</span>
          </div>
          <div class="sw-cmd-item">
            <code class="cmd-code">/维护 绝区零 国际服</code>
            <span class="sw-cmd-desc">查询指定游戏与区服的停服维护卡片</span>
          </div>
        </div>
      </div>
      <div class="sw-cmd-group">
        <div class="sw-cmd-title">订阅示例</div>
        <div class="sw-cmd-items">
          <div class="sw-cmd-item">
            <code class="cmd-code">/radar sub 鸣潮 绝区零国服</code>
            <span class="sw-cmd-desc">批量订阅多游戏或指定区服的自动推送</span>
          </div>
          <div class="sw-cmd-item">
            <code class="cmd-code">/radar games text</code>
            <span class="sw-cmd-desc">附加 text 输出纯文本列表，或 dark / light 切换主题</span>
          </div>
        </div>
      </div>
    </div>
  </section>

  <footer class="sw-footer">
    <div>
      <div class="sw-footer-meta">{data_meta_line}</div>
      <div class="sw-footer-llm">图标归原研发/发行厂商所有 · 支持自然语言直接向机器人提问</div>
    </div>
    <div class="sw-footer-repo">Kaga33/astrbot_plugin_game_radar</div>
  </footer>
</body>
</html>
"""


def build_help_text(
    adapters: Sequence[_GameMetadata] | None = None,
    version: str | None = None,
) -> str:
    """Build plain-text help message as CLI / fallback output."""
    adapter_list = _game_metadata(adapters)
    ver_label = _format_version_badge(version)
    lines: list[str] = [
        f"📡 游戏前瞻与维护雷达 ({ver_label}) 指令说明：",
        "• /radar 今日 [游戏] [区服] — 看新码、临期和维护。可加 全部 或 第2页",
        "• /radar 临期 7天 [游戏] — 仅列明确截止的码，可选 1 至 30 天",
        "• /radar 临期 7天 未领 — 只看还没标记的临期码",
        "• /radar 查码 兑换码 — 核对来源、区服、平台和截止时间",
        "• /radar 已领 兑换码 [游戏] [区服] — 个人标记，用 /radar 撤销 加兑换码取消",
        "• /radar 已领列表 [游戏] [区服] — 回看当前快照能匹配的标记，私聊可简写为 /radar 已领",
        "• /radar 未领 [游戏] — 未标记清单。建议在私聊查看，删除记录用 /radar 已领 清空 确认",
        "• /radar 维护历史 [游戏] — 查看已结束提醒的维护和补偿",
        "• 分页时在清单指令末尾加 第2页。精确查日服可用 /维护 蔚蓝档案 日服",
        "• /兑换码 [游戏] [国服|国际服] [text] — 卡片与纯码（同 /radar codes、/radar 兑换码）",
        "• /维护 [游戏] [国服|国际服] [text] — 维护时间与倒计时（同 /radar maint、/radar 维护）",
        "• /radar status [游戏] [区服] — 查看维护与兑换码总览（可简写为 /radar [游戏] [区服]）",
        "• /radar codes [游戏] [区服] — 同 /兑换码",
        "• /radar maint [游戏] [区服] — 同 /维护",
        "• /radar games [dark|light|text] — 查看支持的游戏卡片、简称与区服",
        "• /radar sub [游戏[区服] ...] — 批量订阅推送（如：/radar sub 鸣潮 原神全服）",
        "• /radar unsub [游戏[区服] ...] — 退订指定游戏/区服（群聊留空需本人确认）",
        "• /radar subs [dark|light|text] — 查看当前会话订阅看板（带 text 输出纯文本）",
        "• /radar 推送设置 — 选择内容、免打扰时段、日报与临期提醒",
        "• /radar doctor — 查看快照、异常来源和本会话投递情况（管理员）",
        "• /radar doctor 来源 — 查看本地的镜像和直采成功率、连续失败次数（管理员）",
        "• /radar doctor 云端 — 额外核对项目最近的 GitHub 更新任务（管理员）",
        "• /radar refresh — 强制立即刷新数据（管理员）",
        "• /radar help [dark|light|text] — 显示帮助卡片（支持切换深/浅色，带 text 输出纯文本）",
        "",
        f"🎮 当前支持游戏（共 {len(adapter_list)} 款）：",
    ]
    for adapter in adapter_list:
        srvs = tuple(getattr(adapter, "supported_servers", ("cn", "global")))
        srv_text = "/".join(REGION_NAMES.get(s, s) for s in srvs)
        aliases = _extract_display_aliases(adapter)
        alias_str = "/".join(aliases)
        lines.append(
            f"• {adapter.display_name}（{adapter.game_id} | {srv_text} | 简称：{alias_str}）"
        )
    lines.append("\n💡 也支持直接用自然语言向机器人提问（LLM Tool）。")
    return "\n".join(lines)


def build_today_card_html(
    briefing: Any, *, radar_data: Any, now: datetime,
    data_source: str = "", checked_at: datetime | None = None,
    theme: str | None = None, assets_dir: Path | None = None,
) -> str:
    """One screen of actionable changes. Input is a read-only, duck-typed briefing."""
    esc = html.escape
    resolved = resolve_card_theme(theme, now=now)
    # The headline counts all pages. Only the visible rows determine the pose.
    if any(row.kind == "ongoing" and not _get_field(row, "unresolved_delay", False)
           for row in briefing.rows):
        pose = "maint"
    elif any(_get_field(row, "unresolved_delay", False) for row in briefing.rows):
        pose = "check"
    elif any(row.kind == "upcoming" for row in briefing.rows):
        pose = "soon"
    else:
        pose = "star" if briefing.rows else "nap"
    meta = _format_data_meta(radar_data, data_source, checked_at=checked_at)
    body = []
    if briefing.notice and not _get_field(radar_data, "_snapshot_notice", ""):
        body.append(f'<p class="more">{esc(briefing.notice)}</p>')
    for row in briefing.rows:
        icon = load_game_icon_data_uri(row.game_id, row.title, assets_dir=assets_dir)
        status = row.kind if row.kind in _STATUS_LABELS else "unknown"
        token = f'<code>{esc(row.code)}</code>' if row.code else ""
        body.append(
            f'<article><img src="{icon}" width="45" height="45" alt="">'
            f'<div><h2>{esc(row.title)}</h2>{token}<p>{esc(row.detail)}</p></div>'
            f'<span class="sw-badge status-{status}">'
            f'<span class="badge-label">{esc(row.label)}</span></span></article>'
        )
    if briefing.page_note:
        body.append(f'<p class="more">{esc(briefing.page_note)}</p>')
    css = """
      body { padding: 28px 32px; }
      header time { font: 700 16px var(--font-mono); color: var(--ink-2); }
      h1 { font-size: 21px; line-height: 1.45; margin: 20px 0 8px; }
      article { display: grid; grid-template-columns: 45px minmax(0, 1fr) auto;
        gap: 16px; padding: 16px 0; align-items: start; border-bottom: 1px solid var(--line); }
      article img { border-radius: 9px; background: var(--icon-bg);
        border: 1px solid var(--icon-border); }
      article h2 { font-size: 18px; font-weight: 750; line-height: 1.4; }
      article p, .more { margin-top: 4px; color: var(--ink-2); font-size: 16px; }
      article div, header div, footer { overflow-wrap: anywhere; }
      article code { display: block; font: 700 17px var(--font-mono);
        color: var(--code-accent); margin-top: 5px; }
      article .sw-badge { font-size: 15px; padding: 7px 10px; white-space: nowrap; }
      footer { color: var(--muted); font-size: 14px; margin-top: 18px; }
      footer b { color: var(--code-accent); display: block; font-size: 16px; margin-bottom: 6px; }
    """
    return f"""<!DOCTYPE html>
<html lang="zh-CN" class="theme-{resolved}">
<head><meta charset="utf-8"><meta name="viewport" content="width=860, initial-scale=1">
<title>今日雷达</title><style>{_build_shared_card_css()}{css}</style></head>
<body>
  <header class="sw-header">
    <div class="sw-brand">
      {_render_logo_html(assets_dir, pose=pose)}
      <div><div class="sw-title">今日雷达</div>
      <div class="sw-sub">{esc(briefing.scope)} · 北京时间</div></div>
    </div>
    <time>{now:%Y-%m-%d %H:%M}</time>
  </header>
  <main><h1>{esc(briefing.headline)}</h1>{''.join(body)}</main>
  <footer><b>{esc(briefing.hint)}</b>{esc(meta)}</footer>
</body></html>"""
