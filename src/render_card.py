from __future__ import annotations

import base64
import hashlib
import html
import re
from collections.abc import Sequence
from pathlib import Path

from .adapters import discover_adapters
from .adapters.base import BaseGameAdapter
from .config import ROOT_DIR

ASSETS_DIR = ROOT_DIR / "assets"

_YAML_VERSION_RE = re.compile(r"(?m)^version:\s*['\"]?([^'\"\r\n#]+)['\"]?")
_TOML_VERSION_RE = re.compile(r'(?m)^version\s*=\s*["\']([^"\']+)["\']')

_SERVER_LABELS: dict[str, str] = {
    "cn": "国服",
    "global": "国际服",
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


def _render_game_card_html(
    adapter: type[BaseGameAdapter],
    *,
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
    server_pills = []
    for srv in servers:
        label = _SERVER_LABELS.get(srv, srv)
        cls = "srv-pill srv-cn" if srv == "cn" else "srv-pill srv-global"
        server_pills.append(f'<span class="{cls}">{html.escape(label, quote=True)}</span>')
    servers_html = "".join(server_pills)

    return (
        '<div class="game-card">'
        f'<img class="game-icon" src="{icon_uri}" alt="{safe_name}" width="36" height="36">'
        '<div class="game-meta">'
        f'<div class="game-name">{safe_name}</div>'
        f'<div class="game-aliases">简称：{safe_aliases}</div>'
        f'<div class="game-servers">{servers_html}</div>'
        "</div>"
        "</div>"
    )


def _format_version_badge(version: str | None) -> str:
    ver = (version or get_project_version()).strip() or "0.2.0"
    return ver if ver.lower().startswith("v") else f"v{ver}"


def build_help_card_html(
    adapters: Sequence[type[BaseGameAdapter]] | None = None,
    version: str | None = None,
    *,
    assets_dir: Path | None = None,
) -> str:
    """Build a self-contained anime-fresh HTML help card with base64-inlined assets."""
    adapter_list = list(adapters) if adapters is not None else discover_adapters()
    version_badge = html.escape(_format_version_badge(version), quote=True)
    logo_uri = load_logo_data_uri(assets_dir=assets_dir)
    game_count_label = html.escape(f"{len(adapter_list)} 款游戏支持", quote=True)

    if adapter_list:
        games_grid_html = "".join(
            _render_game_card_html(adapter, assets_dir=assets_dir) for adapter in adapter_list
        )
    else:
        games_grid_html = '<div class="empty-state">暂未注册游戏适配器</div>'

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=860, initial-scale=1">
<title>游戏前瞻雷达 · Game Pulse Radar</title>
<style>
  * {{
    box-sizing: border-box;
    margin: 0;
    padding: 0;
  }}
  html {{
    background: linear-gradient(135deg, #F4F8FF 0%, #EEF4FF 48%, #F9F5FF 100%);
    min-height: 100%;
  }}
  body {{
    font-family: "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", "Segoe UI", sans-serif;
    background: transparent;
    color: #1E293B;
    padding: 24px;
    width: 100%;
    max-width: 860px;
    margin: 0 auto;
    line-height: 1.45;
  }}
  .card-shell {{
    position: relative;
    background: radial-gradient(circle at 92% 8%, rgba(168, 85, 247, 0.08), transparent 36%),
                radial-gradient(circle at 8% 92%, rgba(6, 182, 212, 0.09), transparent 38%),
                rgba(255, 255, 255, 0.72);
    border: 1.5px solid rgba(147, 197, 253, 0.55);
    border-radius: 24px;
    padding: 24px;
    box-shadow: 0 14px 36px rgba(59, 130, 246, 0.10), 0 2px 8px rgba(15, 23, 42, 0.04);
  }}
  .header {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 16px;
    padding: 16px 20px;
    background: linear-gradient(120deg, rgba(255, 255, 255, 0.94), rgba(239, 246, 255, 0.90));
    border: 1px solid rgba(147, 197, 253, 0.6);
    border-radius: 18px;
    margin-bottom: 18px;
  }}
  .brand {{
    display: flex;
    align-items: center;
    gap: 14px;
  }}
  .brand-logo {{
    width: 58px;
    height: 58px;
    border-radius: 15px;
    flex-shrink: 0;
    box-shadow: 0 6px 16px rgba(59, 130, 246, 0.16);
  }}
  .brand-title {{
    font-size: 21px;
    font-weight: 800;
    color: #0F172A;
    letter-spacing: -0.2px;
  }}
  .brand-sub {{
    margin-top: 3px;
    font-size: 12.5px;
    color: #64748B;
  }}
  .header-pills {{
    display: flex;
    flex-direction: column;
    align-items: flex-end;
    gap: 6px;
    flex-shrink: 0;
  }}
  .pill {{
    display: inline-flex;
    align-items: center;
    padding: 4px 11px;
    border-radius: 999px;
    font-size: 12px;
    font-weight: 700;
  }}
  .pill-version {{
    background: linear-gradient(90deg, #3B82F6, #06B6D4);
    color: #FFFFFF;
    box-shadow: 0 3px 10px rgba(59, 130, 246, 0.25);
  }}
  .pill-count {{
    background: rgba(243, 232, 255, 0.92);
    color: #7E22CE;
    border: 1px solid rgba(192, 132, 252, 0.45);
  }}
  .section-head {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    margin: 0 2px 10px;
  }}
  .section-title {{
    font-size: 14.5px;
    font-weight: 800;
    color: #1E293B;
    display: flex;
    align-items: center;
    gap: 7px;
  }}
  .section-dot {{
    width: 8px;
    height: 8px;
    border-radius: 999px;
    background: linear-gradient(135deg, #3B82F6, #06B6D4);
    display: inline-block;
  }}
  .section-hint {{
    font-size: 11.5px;
    color: #64748B;
  }}
  .games-grid {{
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: 10px;
    margin-bottom: 18px;
  }}
  .game-card {{
    display: flex;
    align-items: center;
    gap: 10px;
    padding: 10px 12px;
    background: rgba(255, 255, 255, 0.88);
    border: 1px solid rgba(191, 219, 254, 0.85);
    border-radius: 14px;
    box-shadow: 0 2px 8px rgba(59, 130, 246, 0.05);
  }}
  .game-icon {{
    width: 36px;
    height: 36px;
    border-radius: 10px;
    flex-shrink: 0;
    object-fit: cover;
  }}
  .game-meta {{
    min-width: 0;
    flex: 1;
  }}
  .game-name {{
    font-size: 13.5px;
    font-weight: 700;
    color: #1E293B;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }}
  .game-aliases {{
    font-size: 11px;
    color: #64748B;
    margin-top: 1px;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }}
  .game-servers {{
    display: flex;
    gap: 5px;
    margin-top: 4px;
    flex-wrap: wrap;
  }}
  .srv-pill {{
    font-size: 10px;
    font-weight: 700;
    padding: 1px 7px;
    border-radius: 999px;
  }}
  .srv-cn {{
    background: #EFF6FF;
    color: #2563EB;
    border: 1px solid #BFDBFE;
  }}
  .srv-global {{
    background: #ECFEFF;
    color: #0891B2;
    border: 1px solid #A5F3FC;
  }}
  .cmd-grid {{
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 12px;
    margin-bottom: 16px;
  }}
  .cmd-panel {{
    background: rgba(255, 255, 255, 0.88);
    border: 1px solid rgba(191, 219, 254, 0.85);
    border-radius: 16px;
    padding: 13px 15px;
  }}
  .cmd-panel-wide {{
    grid-column: 1 / -1;
  }}
  .cmd-panel-title {{
    font-size: 12.5px;
    font-weight: 800;
    color: #2563EB;
    margin-bottom: 8px;
    padding-bottom: 5px;
    border-bottom: 1px dashed rgba(147, 197, 253, 0.65);
  }}
  .cmd-panel-title.sub {{
    color: #7C3AED;
  }}
  .cmd-panel-title.admin {{
    color: #0891B2;
  }}
  .cmd-list {{
    display: flex;
    flex-direction: column;
    gap: 7px;
  }}
  .cmd-list-wide {{
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 12px;
  }}
  .cmd-item {{
    display: flex;
    flex-direction: column;
    gap: 2px;
  }}
  .cmd-code {{
    display: inline-block;
    width: fit-content;
    font-family: "Cascadia Code", "JetBrains Mono", Consolas, monospace;
    font-size: 12px;
    font-weight: 700;
    color: #1D4ED8;
    background: #EFF6FF;
    border: 1px solid #DBEAFE;
    border-radius: 7px;
    padding: 2px 7px;
  }}
  .cmd-desc {{
    font-size: 11.5px;
    color: #475569;
    padding-left: 2px;
  }}
  .footer {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    padding: 11px 16px;
    background: rgba(248, 250, 252, 0.88);
    border: 1px solid rgba(203, 213, 225, 0.75);
    border-radius: 13px;
    font-size: 11.5px;
    color: #64748B;
  }}
  .footer-llm {{
    color: #334155;
    font-weight: 600;
  }}
  .footer-repo {{
    font-family: "Cascadia Code", Consolas, monospace;
    font-size: 11px;
    color: #3B82F6;
    font-weight: 600;
    flex-shrink: 0;
  }}
  .empty-state {{
    grid-column: 1 / -1;
    text-align: center;
    padding: 18px;
    color: #64748B;
    background: rgba(255, 255, 255, 0.8);
    border-radius: 12px;
  }}
</style>
</head>
<body>
  <div class="card-shell">
    <header class="header">
      <div class="brand">
        <img class="brand-logo" src="{logo_uri}" alt="Game Pulse Radar Logo" width="58" height="58">
        <div>
          <div class="brand-title">游戏前瞻雷达 · Game Pulse Radar</div>
          <div class="brand-sub">前瞻直播兑换码 · 版本停服维护时间 · 多游戏分服自动推送</div>
        </div>
      </div>
      <div class="header-pills">
        <span class="pill pill-version">{version_badge}</span>
        <span class="pill pill-count">{game_count_label}</span>
      </div>
    </header>

    <section>
      <div class="section-head">
        <div class="section-title"><span class="section-dot"></span>支持游戏清单</div>
        <div class="section-hint">查询与订阅均支持中文名、英文代号或常见简称</div>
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
              <code class="cmd-code">/radar status [游戏] [区服]</code>
              <span class="cmd-desc">查看维护状态与有效兑换码综合雷达总览</span>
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
              <code class="cmd-code">/radar subs</code>
              <span class="cmd-desc">查看当前会话已订阅的游戏、区服与定时推送状态</span>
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
              <code class="cmd-code">/radar help [text]</code>
              <span class="cmd-desc">显示图文帮助卡片；附加 text 参数可输出纯文本帮助</span>
            </div>
          </div>
        </div>
      </div>
    </section>

    <footer class="footer">
      <div>
        <div>数据均采集自公开免登录官方公告与社区聚合页，仅供参考，请以游戏内为准。</div>
        <div class="footer-llm">
          💡 支持自然语言直接问机器人（LLM Tool），例如“鸣潮有什么新兑换码？”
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
        "• /radar status [游戏] [区服] — 查看维护与兑换码总览",
        "• /radar codes [游戏] [区服] — 同 /兑换码",
        "• /radar maint [游戏] [区服] — 同 /维护",
        "• /radar games — 查看支持的游戏、简称与区服",
        "• /radar sub [游戏[区服] ...] — 批量订阅推送（如：/radar sub 鸣潮 原神全服）",
        "• /radar unsub [游戏[区服] ...] — 退订指定游戏/区服（留空清空）",
        "• /radar subs — 查看当前会话已订阅的游戏及区服",
        "• /radar refresh — 强制立即刷新数据（管理员）",
        "• /radar help [text] — 显示帮助卡片（带 text 参数输出纯文本）",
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
