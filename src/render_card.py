from __future__ import annotations

import base64
import hashlib
import html
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from .adapters import discover_adapters
from .adapters.base import BaseGameAdapter
from .config import CN_TZ, ROOT_DIR, now_cn

ASSETS_DIR = ROOT_DIR / "assets"

_YAML_VERSION_RE = re.compile(r"(?m)^version:\s*['\"]?([^'\"\r\n#]+)['\"]?")
_TOML_VERSION_RE = re.compile(r'(?m)^version\s*=\s*["\']([^"\']+)["\']')

_SERVER_LABELS: dict[str, str] = {
    "cn": "国服",
    "global": "国际服",
}

_STATUS_LABELS: dict[str, str] = {
    "ongoing": "维护中",
    "upcoming": "即将维护",
    "normal": "正常",
    "unknown": "未知",
}

_SOURCE_LABELS: dict[str, str] = {
    "remote": "远程最新",
    "cache": "本地缓存(实时状态)",
    "direct": "官方直连",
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

_FALLBACK_LOGO_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" width="64" height="64">'
    '<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">'
    '<stop offset="0%" stop-color="#EFF6FF"/>'
    '<stop offset="100%" stop-color="#F3E8FF"/>'
    "</linearGradient></defs>"
    '<rect x="3" y="3" width="58" height="58" rx="14" fill="url(#g)" '
    'stroke="#93C5FD" stroke-width="2"/>'
    '<circle cx="32" cy="32" r="19" fill="none" stroke="#3B82F6" stroke-opacity="0.35" '
    'stroke-width="1.5"/>'
    '<circle cx="32" cy="32" r="12" fill="none" stroke="#06B6D4" stroke-opacity="0.55" '
    'stroke-width="1.5"/>'
    '<circle cx="32" cy="32" r="4.5" fill="#3B82F6"/>'
    "</svg>"
)

_CHECK_ICON_SVG = (
    '<svg class="sub-check-icon" viewBox="0 0 12 12" width="10" height="10" '
    'fill="none" aria-hidden="true">'
    '<path d="M2.0 5.6L4.6 8.2L10.0 2.8" stroke="currentColor" stroke-width="1.8" '
    'stroke-linecap="round" stroke-linejoin="round"/>'
    "</svg>"
)


@dataclass(frozen=True)
class _MaintenanceBrief:
    status: str
    version: str | None
    title: str
    start_time: datetime | None
    end_time: datetime | None
    end_time_estimated: bool
    compensation: str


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


def load_logo_data_uri(assets_dir: Path | None = None) -> str:
    """Load project logo as a self-contained base64 data URI."""
    base_dir = assets_dir or ASSETS_DIR
    for filename, mime in (("logo.svg", "image/svg+xml"), ("logo.png", "image/png")):
        candidate = base_dir / filename
        if candidate.is_file():
            try:
                return _encode_data_uri(candidate.read_bytes(), mime)
            except OSError:
                continue
    return _encode_data_uri(_FALLBACK_LOGO_SVG.encode("utf-8"), "image/svg+xml")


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
    clean_name = Path(icon_filename.strip()).name if icon_filename.strip() else f"{game_id}.png"
    icon_path = base_dir / "icons" / clean_name
    if icon_path.is_file():
        try:
            return _encode_data_uri(icon_path.read_bytes(), _guess_image_mime(icon_path))
        except OSError:
            pass
    fallback_svg = _build_initial_badge_svg(game_id, display_name)
    return _encode_data_uri(fallback_svg.encode("utf-8"), "image/svg+xml")


def _extract_display_aliases(adapter: type[BaseGameAdapter]) -> list[str]:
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
    return _MaintenanceBrief(
        status=str(_get_field(raw_maint, "status", "") or ""),
        version=_get_field(raw_maint, "version", None),
        title=str(_get_field(raw_maint, "title", "") or ""),
        start_time=_parse_optional_dt(_get_field(raw_maint, "start_time", None)),
        end_time=_parse_optional_dt(_get_field(raw_maint, "end_time", None)),
        end_time_estimated=bool(_get_field(raw_maint, "end_time_estimated", False)),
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
    total_codes = 0
    for item in raw_codes:
        if str(_get_field(item, "status", "")) != "active":
            continue
        srv = str(_get_field(item, "server", "cn") or "cn")
        total_codes += 1
        if srv in code_counts:
            code_counts[srv] += 1

    maint_by_srv: dict[str, list[_MaintenanceBrief]] = {srv: [] for srv in servers}
    for item in raw_maint:
        brief = _to_maint_brief(item)
        srv = str(_get_field(item, "server", "cn") or "cn")
        if srv in maint_by_srv:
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
        total_active_codes=total_codes,
        servers=server_infos,
    )


def _format_data_meta(
    radar_data: Any | None,
    data_source: str,
    checked_at: datetime | None = None,
) -> str:
    if radar_data is None:
        return "实时状态暂未同步（拉取失败），游戏状态标记为未知"
    gen_dt = _parse_optional_dt(_get_field(radar_data, "generated_at", None))
    src_label = _SOURCE_LABELS.get(data_source.strip().lower(), data_source.strip() or "缓存")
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
    if info.status == "unknown":
        return "状态未知（数据暂未同步）"
    if info.status == "normal" or info.maint is None:
        return "当前运行正常，暂无待开始停服维护"

    m = info.maint
    parts: list[str] = []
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
        f'<span class="status-badge status-{safe_status}">'
        '<span class="status-dot"></span>'
        f'<span class="badge-label">{html.escape(label, quote=True)}</span>'
        "</span>"
    )


def _render_game_card_html(
    adapter: type[BaseGameAdapter],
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
    snapshot = _derive_game_status(adapter.game_id, servers, radar_data)
    sub_set = {str(s).strip().lower() for s in (subscribed_servers or ())}
    is_game_subbed = bool(sub_set)

    server_pills: list[str] = []
    for srv in servers:
        label = _SERVER_LABELS.get(srv, srv)
        srv_info = snapshot.servers.get(srv)
        srv_status = srv_info.status if srv_info else "unknown"
        is_srv_subbed = srv in sub_set
        cls_parts = ["srv-pill", f"srv-{srv if srv in {'cn', 'global'} else 'other'}"]
        if is_srv_subbed:
            cls_parts.append("is-subbed")
        check_html = _CHECK_ICON_SVG if is_srv_subbed else ""
        server_pills.append(
            f'<span class="{" ".join(cls_parts)}">'
            f'<span class="srv-dot status-{srv_status}"></span>'
            f'<span class="badge-label">{html.escape(label, quote=True)}</span>'
            f"{check_html}"
            "</span>"
        )

    code_badge_html = ""
    if snapshot.total_active_codes > 0:
        code_badge_html = (
            '<span class="code-badge">'
            f'<span class="badge-label">{snapshot.total_active_codes} 码</span>'
            "</span>"
        )

    card_cls = "game-card is-subscribed" if is_game_subbed else "game-card"
    status_badge_html = _render_status_badge(snapshot.overall)

    return (
        f'<div class="{card_cls}">'
        f'<img class="game-icon" src="{icon_uri}" alt="{safe_name}" width="44" height="44">'
        '<div class="game-meta">'
        '<div class="game-top-row">'
        f'<div class="game-name">{safe_name}</div>'
        f"{status_badge_html}"
        "</div>"
        f'<div class="game-aliases">简称：{safe_aliases}</div>'
        '<div class="game-bottom-row">'
        f'<div class="game-servers">{"".join(server_pills)}</div>'
        f"{code_badge_html}"
        "</div>"
        "</div>"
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
  html.theme-dark {
    --page-bg: linear-gradient(145deg, #090E1A 0%, #0F172A 52%, #15182B 100%);
    --shell-bg: radial-gradient(circle at 92% 6%, rgba(99, 102, 241, 0.14), transparent 36%),
      radial-gradient(circle at 8% 94%, rgba(6, 182, 212, 0.12), transparent 38%),
      rgba(15, 23, 42, 0.86);
    --shell-border: rgba(148, 163, 184, 0.22);
    --shell-shadow: 0 18px 42px rgba(2, 6, 23, 0.60), 0 2px 10px rgba(15, 23, 42, 0.40);
    --header-bg: linear-gradient(120deg, rgba(30, 41, 59, 0.90), rgba(22, 33, 54, 0.92));
    --header-border: rgba(100, 116, 139, 0.30);
    --panel-bg: rgba(30, 41, 59, 0.72);
    --panel-border: rgba(148, 163, 184, 0.18);
    --panel-shadow: 0 3px 10px rgba(2, 6, 23, 0.28);
    --sub-card-bg: rgba(30, 58, 95, 0.42);
    --sub-card-border: rgba(56, 189, 248, 0.55);
    --sub-row-bg: rgba(15, 23, 42, 0.56);
    --sub-row-border: rgba(148, 163, 184, 0.16);
    --text-primary: #F1F5F9;
    --text-secondary: #CBD5E1;
    --text-muted: #94A3B8;
    --divider: rgba(148, 163, 184, 0.20);
    --pill-count-bg: rgba(124, 58, 237, 0.22);
    --pill-count-text: #DDD6FE;
    --pill-count-border: rgba(167, 139, 250, 0.38);
    --pill-sub-bg: rgba(14, 165, 233, 0.20);
    --pill-sub-text: #7DD3FC;
    --pill-sub-border: rgba(56, 189, 248, 0.40);
    --pill-off-bg: rgba(100, 116, 139, 0.22);
    --pill-off-text: #CBD5E1;
    --pill-off-border: rgba(148, 163, 184, 0.30);
    --srv-cn-bg: rgba(59, 130, 246, 0.15);
    --srv-cn-text: #93C5FD;
    --srv-cn-border: rgba(96, 165, 250, 0.32);
    --srv-gl-bg: rgba(6, 182, 212, 0.15);
    --srv-gl-text: #67E8F9;
    --srv-gl-border: rgba(34, 211, 238, 0.32);
    --srv-sub-bg: rgba(14, 165, 233, 0.30);
    --srv-sub-text: #E0F2FE;
    --srv-sub-border: rgba(56, 189, 248, 0.65);
    --code-badge-bg: rgba(245, 158, 11, 0.18);
    --code-badge-text: #FCD34D;
    --code-badge-border: rgba(251, 191, 36, 0.34);
    --status-normal-bg: rgba(16, 185, 129, 0.16);
    --status-normal-text: #6EE7B7;
    --status-normal-border: rgba(52, 211, 153, 0.32);
    --status-normal-dot: #34D399;
    --status-upcoming-bg: rgba(245, 158, 11, 0.18);
    --status-upcoming-text: #FCD34D;
    --status-upcoming-border: rgba(251, 191, 36, 0.36);
    --status-upcoming-dot: #FBBF24;
    --status-ongoing-bg: rgba(244, 63, 94, 0.20);
    --status-ongoing-text: #FDA4AF;
    --status-ongoing-border: rgba(251, 113, 133, 0.42);
    --status-ongoing-dot: #FB7185;
    --status-unknown-bg: rgba(100, 116, 139, 0.20);
    --status-unknown-text: #CBD5E1;
    --status-unknown-border: rgba(148, 163, 184, 0.28);
    --status-unknown-dot: #94A3B8;
    --cmd-title-query: #60A5FA;
    --cmd-title-sub: #C084FC;
    --cmd-title-admin: #22D3EE;
    --cmd-code-bg: rgba(30, 58, 138, 0.35);
    --cmd-code-text: #93C5FD;
    --cmd-code-border: rgba(96, 165, 250, 0.32);
    --footer-bg: rgba(15, 23, 42, 0.72);
    --footer-border: rgba(148, 163, 184, 0.20);
    --repo-text: #60A5FA;
  }
  html.theme-light {
    --page-bg: linear-gradient(135deg, #EEF4FF 0%, #F4F8FF 48%, #F6F2FF 100%);
    --shell-bg: radial-gradient(circle at 92% 8%, rgba(168, 85, 247, 0.08), transparent 36%),
      radial-gradient(circle at 8% 92%, rgba(6, 182, 212, 0.09), transparent 38%),
      rgba(255, 255, 255, 0.76);
    --shell-border: rgba(147, 197, 253, 0.60);
    --shell-shadow: 0 14px 36px rgba(59, 130, 246, 0.10), 0 2px 8px rgba(15, 23, 42, 0.04);
    --header-bg: linear-gradient(120deg, rgba(255, 255, 255, 0.96), rgba(239, 246, 255, 0.92));
    --header-border: rgba(147, 197, 253, 0.65);
    --panel-bg: rgba(255, 255, 255, 0.90);
    --panel-border: rgba(191, 219, 254, 0.88);
    --panel-shadow: 0 2px 8px rgba(59, 130, 246, 0.05);
    --sub-card-bg: rgba(239, 246, 255, 0.95);
    --sub-card-border: rgba(59, 130, 246, 0.55);
    --sub-row-bg: rgba(248, 250, 252, 0.92);
    --sub-row-border: rgba(203, 213, 225, 0.75);
    --text-primary: #0F172A;
    --text-secondary: #334155;
    --text-muted: #64748B;
    --divider: rgba(147, 197, 253, 0.65);
    --pill-count-bg: rgba(243, 232, 255, 0.95);
    --pill-count-text: #7E22CE;
    --pill-count-border: rgba(192, 132, 252, 0.48);
    --pill-sub-bg: #E0F2FE;
    --pill-sub-text: #0369A1;
    --pill-sub-border: #7DD3FC;
    --pill-off-bg: #F1F5F9;
    --pill-off-text: #475569;
    --pill-off-border: #CBD5E1;
    --srv-cn-bg: #EFF6FF;
    --srv-cn-text: #1D4ED8;
    --srv-cn-border: #BFDBFE;
    --srv-gl-bg: #ECFEFF;
    --srv-gl-text: #0E7490;
    --srv-gl-border: #A5F3FC;
    --srv-sub-bg: #DBEAFE;
    --srv-sub-text: #1E40AF;
    --srv-sub-border: #60A5FA;
    --code-badge-bg: #FEF3C7;
    --code-badge-text: #B45309;
    --code-badge-border: #FCD34D;
    --status-normal-bg: #ECFDF5;
    --status-normal-text: #047857;
    --status-normal-border: #A7F3D0;
    --status-normal-dot: #10B981;
    --status-upcoming-bg: #FFFBEB;
    --status-upcoming-text: #B45309;
    --status-upcoming-border: #FDE68A;
    --status-upcoming-dot: #F59E0B;
    --status-ongoing-bg: #FFF1F2;
    --status-ongoing-text: #BE123C;
    --status-ongoing-border: #FECDD3;
    --status-ongoing-dot: #F43F5E;
    --status-unknown-bg: #F1F5F9;
    --status-unknown-text: #475569;
    --status-unknown-border: #CBD5E1;
    --status-unknown-dot: #94A3B8;
    --cmd-title-query: #2563EB;
    --cmd-title-sub: #7C3AED;
    --cmd-title-admin: #0891B2;
    --cmd-code-bg: #EFF6FF;
    --cmd-code-text: #1D4ED8;
    --cmd-code-border: #DBEAFE;
    --footer-bg: rgba(248, 250, 252, 0.90);
    --footer-border: rgba(203, 213, 225, 0.80);
    --repo-text: #2563EB;
  }
  html {
    background: var(--page-bg);
    min-height: 100%;
  }
  body {
    font-family: var(--font-sans);
    background: transparent;
    color: var(--text-primary);
    padding: 18px;
    width: 100%;
    max-width: 860px;
    margin: 0 auto;
    line-height: 1.45;
  }
  .card-shell {
    position: relative;
    background: var(--shell-bg);
    border: 1.5px solid var(--shell-border);
    border-radius: 24px;
    padding: 18px;
    box-shadow: var(--shell-shadow);
  }
  .header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 16px;
    padding: 15px 18px;
    background: var(--header-bg);
    border: 1px solid var(--header-border);
    border-radius: 18px;
    margin-bottom: 16px;
  }
  .brand {
    display: flex;
    align-items: center;
    gap: 14px;
    min-width: 0;
  }
  .brand-logo {
    width: 56px;
    height: 56px;
    border-radius: 14px;
    flex-shrink: 0;
    box-shadow: 0 6px 16px rgba(59, 130, 246, 0.22);
  }
  .brand-title {
    font-size: 20px;
    font-weight: 800;
    color: var(--text-primary);
    letter-spacing: -0.2px;
    line-height: 1.25;
  }
  .brand-sub {
    margin-top: 3px;
    font-size: 12.5px;
    color: var(--text-muted);
    line-height: 1.35;
  }
  .header-pills {
    display: flex;
    flex-direction: column;
    align-items: flex-end;
    gap: 6px;
    flex-shrink: 0;
  }
  .header-pills-row {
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
    padding: 0 11px;
    border-radius: 999px;
    font-size: 11.5px;
    font-weight: 700;
    line-height: 1;
    white-space: nowrap;
  }
  .pill-version {
    background: linear-gradient(90deg, #3B82F6, #06B6D4);
    color: #FFFFFF;
    box-shadow: 0 3px 10px rgba(59, 130, 246, 0.28);
  }
  .pill-count {
    background: var(--pill-count-bg);
    color: var(--pill-count-text);
    border: 1px solid var(--pill-count-border);
  }
  .pill-sub {
    background: var(--pill-sub-bg);
    color: var(--pill-sub-text);
    border: 1px solid var(--pill-sub-border);
  }
  .pill-off {
    background: var(--pill-off-bg);
    color: var(--pill-off-text);
    border: 1px solid var(--pill-off-border);
  }
  .section-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    margin: 0 2px 10px;
  }
  .section-title {
    display: inline-flex;
    align-items: center;
    gap: 8px;
    font-size: 14.5px;
    font-weight: 800;
    color: var(--text-primary);
    line-height: 1.2;
  }
  .section-dot {
    width: 8px;
    height: 8px;
    border-radius: 999px;
    background: linear-gradient(135deg, #3B82F6, #06B6D4);
    flex-shrink: 0;
  }
  .section-hint {
    display: inline-flex;
    align-items: center;
    gap: 10px;
    font-size: 11.5px;
    color: var(--text-muted);
    line-height: 1.2;
  }
  .legend-item {
    display: inline-flex;
    align-items: center;
    gap: 4px;
    line-height: 1;
  }
  .games-grid {
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: 10px;
    margin-bottom: 18px;
  }
  .game-card {
    display: flex;
    align-items: center;
    gap: 9px;
    padding: 10px 10px;
    background: var(--panel-bg);
    border: 1px solid var(--panel-border);
    border-radius: 14px;
    box-shadow: var(--panel-shadow);
  }
  .game-card.is-subscribed {
    background: var(--sub-card-bg);
    border-color: var(--sub-card-border);
  }
  .game-icon {
    width: 42px;
    height: 42px;
    border-radius: 10px;
    flex-shrink: 0;
    object-fit: cover;
    display: block;
    box-shadow: 0 2px 8px rgba(2, 6, 23, 0.25);
  }
  .game-meta {
    min-width: 0;
    flex: 1;
    display: flex;
    flex-direction: column;
    gap: 3px;
  }
  .game-top-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 6px;
    min-width: 0;
  }
  .game-name {
    font-size: 13px;
    font-weight: 700;
    color: var(--text-primary);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
    line-height: 1.25;
    min-width: 0;
  }
  .game-aliases {
    font-size: 10.5px;
    color: var(--text-muted);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
    line-height: 1.25;
  }
  .game-bottom-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 4px;
    margin-top: 2px;
  }
  .game-servers {
    display: flex;
    align-items: center;
    gap: 4px;
    flex-wrap: nowrap;
    min-width: 0;
  }
  .status-badge {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 4px;
    height: 20px;
    padding: 0 7px;
    border-radius: 999px;
    font-size: 10px;
    font-weight: 700;
    line-height: 1;
    white-space: nowrap;
    flex-shrink: 0;
  }
  .badge-label {
    display: inline-block;
    line-height: 1;
    transform: translateY(0.5px);
  }
  .status-dot,
  .srv-dot {
    width: 6px;
    height: 6px;
    border-radius: 999px;
    flex-shrink: 0;
  }
  .status-normal {
    background: var(--status-normal-bg);
    color: var(--status-normal-text);
    border: 1px solid var(--status-normal-border);
  }
  .status-dot.status-normal,
  .srv-dot.status-normal,
  .status-normal .status-dot {
    background: var(--status-normal-dot);
    border: none;
  }
  .status-upcoming {
    background: var(--status-upcoming-bg);
    color: var(--status-upcoming-text);
    border: 1px solid var(--status-upcoming-border);
  }
  .status-dot.status-upcoming,
  .srv-dot.status-upcoming,
  .status-upcoming .status-dot {
    background: var(--status-upcoming-dot);
    border: none;
  }
  .status-ongoing {
    background: var(--status-ongoing-bg);
    color: var(--status-ongoing-text);
    border: 1px solid var(--status-ongoing-border);
  }
  .status-dot.status-ongoing,
  .srv-dot.status-ongoing,
  .status-ongoing .status-dot {
    background: var(--status-ongoing-dot);
    border: none;
  }
  .status-unknown {
    background: var(--status-unknown-bg);
    color: var(--status-unknown-text);
    border: 1px solid var(--status-unknown-border);
  }
  .status-dot.status-unknown,
  .srv-dot.status-unknown,
  .status-unknown .status-dot {
    background: var(--status-unknown-dot);
    border: none;
  }
  .srv-pill {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 3px;
    height: 20px;
    padding: 0 5.5px;
    border-radius: 999px;
    font-size: 9.5px;
    font-weight: 700;
    line-height: 1;
    white-space: nowrap;
  }
  .srv-cn {
    background: var(--srv-cn-bg);
    color: var(--srv-cn-text);
    border: 1px solid var(--srv-cn-border);
  }
  .srv-global,
  .srv-other {
    background: var(--srv-gl-bg);
    color: var(--srv-gl-text);
    border: 1px solid var(--srv-gl-border);
  }
  .srv-pill.is-subbed {
    background: var(--srv-sub-bg);
    color: var(--srv-sub-text);
    border-color: var(--srv-sub-border);
  }
  .sub-check-icon {
    display: block;
    width: 9px;
    height: 9px;
    flex-shrink: 0;
  }
  .code-badge {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    height: 20px;
    padding: 0 5.5px;
    border-radius: 999px;
    font-size: 9.5px;
    font-weight: 700;
    line-height: 1;
    white-space: nowrap;
    flex-shrink: 0;
    background: var(--code-badge-bg);
    color: var(--code-badge-text);
    border: 1px solid var(--code-badge-border);
  }
  .cmd-grid {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 12px;
    margin-bottom: 16px;
  }
  .cmd-panel {
    background: var(--panel-bg);
    border: 1px solid var(--panel-border);
    border-radius: 16px;
    padding: 13px 15px;
    box-shadow: var(--panel-shadow);
  }
  .cmd-panel-wide {
    grid-column: 1 / -1;
  }
  .cmd-panel-title {
    font-size: 12.5px;
    font-weight: 800;
    color: var(--cmd-title-query);
    margin-bottom: 9px;
    padding-bottom: 6px;
    border-bottom: 1px dashed var(--divider);
    line-height: 1.2;
  }
  .cmd-panel-title.sub {
    color: var(--cmd-title-sub);
  }
  .cmd-panel-title.admin {
    color: var(--cmd-title-admin);
  }
  .cmd-list {
    display: flex;
    flex-direction: column;
    gap: 8px;
  }
  .cmd-list-wide {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 12px;
  }
  .cmd-item {
    display: flex;
    flex-direction: column;
    align-items: flex-start;
    gap: 3px;
  }
  .cmd-code {
    display: inline-flex;
    align-items: center;
    min-height: 24px;
    padding: 4px 8px 3px;
    font-family: var(--font-mono);
    font-size: 11.5px;
    font-weight: 700;
    line-height: 1.15;
    color: var(--cmd-code-text);
    background: var(--cmd-code-bg);
    border: 1px solid var(--cmd-code-border);
    border-radius: 7px;
  }
  .cmd-desc {
    font-size: 11.5px;
    color: var(--text-secondary);
    padding-left: 2px;
    line-height: 1.4;
  }
  .subs-stack {
    display: flex;
    flex-direction: column;
    gap: 10px;
    margin-bottom: 16px;
  }
  .sub-game-card {
    background: var(--panel-bg);
    border: 1px solid var(--panel-border);
    border-radius: 16px;
    padding: 13px 15px;
    box-shadow: var(--panel-shadow);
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
    gap: 11px;
    min-width: 0;
  }
  .sub-game-title-wrap {
    min-width: 0;
  }
  .sub-game-name {
    font-size: 15px;
    font-weight: 800;
    color: var(--text-primary);
    line-height: 1.25;
  }
  .sub-game-id {
    font-family: var(--font-mono);
    font-size: 11px;
    color: var(--text-muted);
    margin-top: 2px;
  }
  .sub-game-badges {
    display: flex;
    align-items: center;
    gap: 6px;
    flex-shrink: 0;
  }
  .sub-srv-list {
    display: flex;
    flex-direction: column;
    gap: 7px;
  }
  .sub-srv-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    padding: 8px 10px;
    background: var(--sub-row-bg);
    border: 1px solid var(--sub-row-border);
    border-radius: 11px;
  }
  .sub-srv-left {
    display: flex;
    align-items: center;
    gap: 7px;
    min-width: 0;
    flex: 1;
  }
  .sub-srv-detail {
    font-size: 12px;
    color: var(--text-secondary);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
    line-height: 1.3;
  }
  .sub-srv-codes {
    font-size: 11.5px;
    font-weight: 700;
    color: var(--text-muted);
    flex-shrink: 0;
    line-height: 1;
  }
  .sub-srv-codes.has-codes {
    color: var(--code-badge-text);
  }
  .empty-state {
    grid-column: 1 / -1;
    text-align: center;
    padding: 24px 18px;
    color: var(--text-secondary);
    background: var(--panel-bg);
    border: 1px dashed var(--divider);
    border-radius: 16px;
  }
  .empty-state-title {
    font-size: 15px;
    font-weight: 800;
    color: var(--text-primary);
    margin-bottom: 6px;
  }
  .empty-state-desc {
    font-size: 12.5px;
    color: var(--text-muted);
    margin-bottom: 12px;
  }
  .empty-state-cmds {
    display: flex;
    justify-content: center;
    gap: 10px;
    flex-wrap: wrap;
  }
  .footer {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 14px;
    padding: 11px 16px;
    background: var(--footer-bg);
    border: 1px solid var(--footer-border);
    border-radius: 13px;
    font-size: 11.5px;
    color: var(--text-muted);
    line-height: 1.45;
  }
  .footer-meta {
    color: var(--text-secondary);
    font-weight: 600;
  }
  .footer-llm {
    color: var(--text-secondary);
    margin-top: 2px;
  }
  .footer-repo {
    font-family: var(--font-mono);
    font-size: 11px;
    color: var(--repo-text);
    font-weight: 700;
    flex-shrink: 0;
  }
"""


def build_help_card_html(
    adapters: Sequence[type[BaseGameAdapter]] | None = None,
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
    adapter_list = list(adapters) if adapters is not None else discover_adapters()
    resolved_theme = resolve_card_theme(theme, now=now)
    version_badge = html.escape(_format_version_badge(version), quote=True)
    logo_uri = load_logo_data_uri(assets_dir=assets_dir)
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
        games_grid_html = "".join(
            _render_game_card_html(
                adapter,
                radar_data=radar_data,
                subscribed_servers=sub_map.get(adapter.game_id),
                assets_dir=assets_dir,
            )
            for adapter in adapter_list
        )
    else:
        games_grid_html = '<div class="empty-state">暂未注册游戏适配器</div>'

    sub_hint_html = (
        '<span class="legend-item">蓝框与勾选=已订阅</span>'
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
  <div class="card-shell">
    <header class="header">
      <div class="brand">
        <img class="brand-logo" src="{logo_uri}" alt="Game Pulse Radar Logo" width="56" height="56">
        <div>
          <div class="brand-title">游戏前瞻雷达 · Game Pulse Radar</div>
          <div class="brand-sub">
            前瞻直播兑换码 · 版本停服维护时间 · 多游戏分服实时状态与订阅推送
          </div>
        </div>
      </div>
      <div class="header-pills">
        <div class="header-pills-row">
          <span class="pill pill-version"><span class="badge-label">{version_badge}</span></span>
          <span class="pill pill-count">
            <span class="badge-label">{game_count_label}</span>
          </span>
        </div>
        {sub_pill_html}
      </div>
    </header>

    <section>
      <div class="section-head">
        <div class="section-title"><span class="section-dot"></span>支持游戏清单与实时状态</div>
        <div class="section-hint">
          <span class="legend-item"><span class="status-dot status-normal"></span>正常</span>
          <span class="legend-item"><span class="status-dot status-upcoming"></span>即将维护</span>
          <span class="legend-item"><span class="status-dot status-ongoing"></span>维护中</span>
          {sub_hint_html}
        </div>
      </div>
      <div class="games-grid">
        {games_grid_html}
      </div>
    </section>

    <section>
      <div class="section-head">
        <div class="section-title"><span class="section-dot"></span>常用指令速查</div>
        <div class="section-hint">区服可选：国服 / 国际服（留空默认全部）</div>
      </div>
      <div class="cmd-grid">
        <div class="cmd-panel">
          <div class="cmd-panel-title">即时查询</div>
          <div class="cmd-list">
            <div class="cmd-item">
              <code class="cmd-code">/兑换码 [游戏] [国服|国际服]</code>
              <span class="cmd-desc">查询最新有效前瞻/活动兑换码（别名：/radar codes）</span>
            </div>
            <div class="cmd-item">
              <code class="cmd-code">/维护 [游戏] [国服|国际服]</code>
              <span class="cmd-desc">查询版本更新停服维护时间与补偿（别名：/radar maint）</span>
            </div>
            <div class="cmd-item">
              <code class="cmd-code">/radar [游戏] [区服]</code>
              <span class="cmd-desc">快捷查看指定游戏维护状态与兑换码（同 /radar status）</span>
            </div>
            <div class="cmd-item">
              <code class="cmd-code">/radar games</code>
              <span class="cmd-desc">查看当前支持的全部游戏、常用简称与区服</span>
            </div>
          </div>
        </div>

        <div class="cmd-panel">
          <div class="cmd-panel-title sub">推送订阅</div>
          <div class="cmd-list">
            <div class="cmd-item">
              <code class="cmd-code">/radar sub [游戏[区服] ...]</code>
              <span class="cmd-desc">
                批量订阅推送，例：/radar sub 鸣潮 原神全服 明日方舟国际服
              </span>
            </div>
            <div class="cmd-item">
              <code class="cmd-code">/radar unsub [游戏[区服] ...]</code>
              <span class="cmd-desc">退订指定游戏或区服，不传参数则清空当前会话订阅</span>
            </div>
            <div class="cmd-item">
              <code class="cmd-code">/radar subs [dark|light|text]</code>
              <span class="cmd-desc">查看当前会话订阅状态详情卡片，附加 text 输出纯文本</span>
            </div>
          </div>
        </div>

        <div class="cmd-panel cmd-panel-wide">
          <div class="cmd-panel-title admin">管理与帮助</div>
          <div class="cmd-list-wide">
            <div class="cmd-item">
              <code class="cmd-code">/radar refresh</code>
              <span class="cmd-desc">强制立即刷新全量雷达数据（仅管理员可用）</span>
            </div>
            <div class="cmd-item">
              <code class="cmd-code">/radar help [dark|light|text]</code>
              <span class="cmd-desc">显示图文帮助卡片（支持切换深/浅色）；传 text 输出纯文本</span>
            </div>
          </div>
        </div>
      </div>
    </section>

    <footer class="footer">
      <div>
        <div class="footer-meta">{data_meta_line}</div>
        <div class="footer-llm">
          支持自然语言直接问机器人（LLM Tool），例如“鸣潮有什么新兑换码？” · 图标归原厂商所有
        </div>
      </div>
      <div class="footer-repo">Kaga33/astrbot_plugin_game_radar</div>
    </footer>
  </div>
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
    adapters: Sequence[type[BaseGameAdapter]] | None = None,
    version: str | None = None,
    theme: str | None = None,
    now: datetime | None = None,
    assets_dir: Path | None = None,
) -> str:
    """Build a dedicated HTML card displaying current session subscriptions and live status."""
    adapter_list = list(adapters) if adapters is not None else discover_adapters()
    adapter_map = {a.game_id: a for a in adapter_list}
    resolved_theme = resolve_card_theme(theme, now=now)
    version_badge = html.escape(_format_version_badge(version), quote=True)
    logo_uri = load_logo_data_uri(assets_dir=assets_dir)

    ordered_gids: list[str] = [a.game_id for a in adapter_list if subscriptions.get(a.game_id)]
    for gid, srvs in subscriptions.items():
        if srvs and gid not in adapter_map:
            ordered_gids.append(gid)

    sub_count = len(ordered_gids)
    push_badge_cls = "pill pill-sub" if enable_push else "pill pill-off"
    push_badge_text = "定时推送已开启" if enable_push else "定时推送未开启"
    push_sub_line = (
        f"已订阅 {sub_count} 款游戏 · 每 {push_interval_minutes} 分钟自动检查新兑换码与维护变化"
        if enable_push
        else f"已订阅 {sub_count} 款游戏 · 请在 AstrBot 插件设置中开启 enable_push 以启用定时推送"
    )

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
            overall_badge = _render_status_badge(snapshot.overall)
            total_codes_badge = (
                '<span class="code-badge">'
                f'<span class="badge-label">{snapshot.total_active_codes} 个有效码</span>'
                "</span>"
                if snapshot.total_active_codes > 0
                else (
                    '<span class="pill pill-off">'
                    '<span class="badge-label">暂无有效码</span>'
                    "</span>"
                )
            )

            srv_rows: list[str] = []
            for srv in sub_servers:
                srv_info = snapshot.servers.get(srv) or _ServerStatusInfo(
                    server=srv, status="unknown", active_codes=0, maint=None
                )
                srv_label = _SERVER_LABELS.get(srv, srv)
                srv_cls = f"srv-pill srv-{srv if srv in {'cn', 'global'} else 'other'} is-subbed"
                detail_text = html.escape(_format_maint_detail(srv_info), quote=True)
                codes_cls = (
                    "sub-srv-codes has-codes" if srv_info.active_codes > 0 else "sub-srv-codes"
                )
                codes_text = (
                    f"{srv_info.active_codes} 个有效码"
                    if srv_info.active_codes > 0
                    else "暂无有效码"
                )
                srv_rows.append(
                    '<div class="sub-srv-row">'
                    '<div class="sub-srv-left">'
                    f'<span class="{srv_cls}">'
                    f'<span class="srv-dot status-{srv_info.status}"></span>'
                    f'<span class="badge-label">{html.escape(srv_label, quote=True)}</span>'
                    "</span>"
                    f"{_render_status_badge(srv_info.status)}"
                    f'<span class="sub-srv-detail">{detail_text}</span>'
                    "</div>"
                    f'<span class="{codes_cls}">{codes_text}</span>'
                    "</div>"
                )

            cards_html.append(
                '<div class="sub-game-card">'
                '<div class="sub-game-head">'
                '<div class="sub-game-ident">'
                f'<img class="game-icon" src="{icon_uri}" alt="{safe_name}" width="44" height="44">'
                '<div class="sub-game-title-wrap">'
                f'<div class="sub-game-name">{safe_name}</div>'
                f'<div class="sub-game-id">{safe_gid}</div>'
                "</div>"
                "</div>"
                '<div class="sub-game-badges">'
                f"{overall_badge}"
                f"{total_codes_badge}"
                "</div>"
                "</div>"
                f'<div class="sub-srv-list">{"".join(srv_rows)}</div>'
                "</div>"
            )
        body_html = f'<div class="subs-stack">{"".join(cards_html)}</div>'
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
  <div class="card-shell">
    <header class="header">
      <div class="brand">
        <img class="brand-logo" src="{logo_uri}" alt="Game Pulse Radar Logo" width="56" height="56">
        <div>
          <div class="brand-title">当前会话订阅看板 · Radar Subscriptions</div>
          <div class="brand-sub">{html.escape(push_sub_line, quote=True)}</div>
        </div>
      </div>
      <div class="header-pills">
        <div class="header-pills-row">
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
      <div class="section-head">
        <div class="section-title"><span class="section-dot"></span>已订阅游戏与分服状态</div>
        <div class="section-hint">
          <span class="legend-item"><span class="status-dot status-normal"></span>正常</span>
          <span class="legend-item"><span class="status-dot status-upcoming"></span>即将维护</span>
          <span class="legend-item"><span class="status-dot status-ongoing"></span>维护中</span>
        </div>
      </div>
      {body_html}
    </section>

    <footer class="footer">
      <div>
        <div class="footer-meta">{data_meta_line}</div>
        <div class="footer-llm">
          常用管理：/radar sub [游戏[区服]] · /radar unsub · /radar subs [dark|light|text]
        </div>
      </div>
      <div class="footer-repo">Kaga33/astrbot_plugin_game_radar</div>
    </footer>
  </div>
</body>
</html>
"""


def build_help_text(
    adapters: Sequence[type[BaseGameAdapter]] | None = None,
    version: str | None = None,
) -> str:
    """Build plain-text help message as CLI / fallback output."""
    adapter_list = list(adapters) if adapters is not None else discover_adapters()
    ver_label = _format_version_badge(version)
    lines: list[str] = [
        f"📡 游戏前瞻与维护雷达 ({ver_label}) 指令说明：",
        "• /兑换码 [游戏] [国服|国际服] — 查询最新有效兑换码",
        "• /维护 [游戏] [国服|国际服] — 查询版本更新停服维护时间",
        "• /radar status [游戏] [区服] — 查看维护与兑换码总览（可简写为 /radar [游戏] [区服]）",
        "• /radar codes [游戏] [区服] — 同 /兑换码",
        "• /radar maint [游戏] [区服] — 同 /维护",
        "• /radar games — 查看支持的游戏、简称与区服",
        "• /radar sub [游戏[区服] ...] — 批量订阅推送（如：/radar sub 鸣潮 原神全服）",
        "• /radar unsub [游戏[区服] ...] — 退订指定游戏/区服（留空清空）",
        "• /radar subs [dark|light|text] — 查看当前会话订阅看板（带 text 输出纯文本）",
        "• /radar refresh — 强制立即刷新数据（管理员）",
        "• /radar help [dark|light|text] — 显示帮助卡片（支持切换深/浅色，带 text 输出纯文本）",
        "",
        f"🎮 当前支持游戏（共 {len(adapter_list)} 款）：",
    ]
    for adapter in adapter_list:
        srvs = tuple(getattr(adapter, "supported_servers", ("cn", "global")))
        srv_text = "/".join(_SERVER_LABELS.get(s, s) for s in srvs)
        aliases = _extract_display_aliases(adapter)
        alias_str = "/".join(aliases)
        lines.append(
            f"• {adapter.display_name}（{adapter.game_id} | {srv_text} | 简称：{alias_str}）"
        )
    lines.append("\n💡 也支持直接用自然语言向机器人提问（LLM Tool）。")
    return "\n".join(lines)
