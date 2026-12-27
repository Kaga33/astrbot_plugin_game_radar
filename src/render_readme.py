from __future__ import annotations

import argparse
import html
import re
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, urlsplit

from .code_ranking import filter_and_sort_codes
from .config import LATEST_PATH, MANUAL_PATH, README_PATH, atomic_write_text
from .models import EXPIRY_CONFLICT, MaintenanceInfo, RadarData, RedeemCode

RADAR_START = "<!-- RADAR_START -->"
RADAR_END = "<!-- RADAR_END -->"

MAIN_REPO_URL = "https://github.com/Kaga33/astrbot_plugin_game_radar"
RAW_DATA_URL = "https://raw.githubusercontent.com/Kaga33/astrbot_plugin_game_radar/data/latest.json"
JSDELIVR_DATA_URL = (
    "https://cdn.jsdelivr.net/gh/Kaga33/astrbot_plugin_game_radar@data/latest.json"
)

_MARKER_RE = re.compile(
    rf"({re.escape(RADAR_START)})(.*?)({re.escape(RADAR_END)})",
    re.DOTALL,
)

_STATUS_LABEL = {
    "upcoming": "🟡 即将开始",
    "ongoing": "🔴 维护中",
    "completed": "🟢 已完成",
}


def _esc(text: str) -> str:
    value = html.escape(" ".join(text.splitlines()).strip(), quote=False)
    return re.sub(r"([\\|`\[\]*_~])", r"\\\1", value)


def _link(title: str, url: str) -> str:
    """Keep unknown schemes, malformed hosts and credentials out of Markdown links."""
    label = _esc(title)
    try:
        parts = urlsplit(url)
        if (
            parts.scheme not in {"http", "https"} or not parts.hostname
            or parts.username is not None or "\\" in url or re.search(r"\s", parts.netloc)
        ):
            return label
        # Accessing port also validates its syntax and range.
        _ = parts.port
    except ValueError:
        return label
    dest = quote(url, safe=":/?#@!$&'+,;=%-._~")
    return f"[{label}]({dest})"


def _fmt_dt(dt: datetime | None) -> str:
    if dt is None:
        return "未公布"
    return dt.strftime("%Y-%m-%d %H:%M")


def _render_maintenance_table(items: list[MaintenanceInfo]) -> list[str]:
    if not items:
        return ["暂无近期维护公告。", ""]
    show_server = any(m.server != "cn" for m in items)
    lines = [
        "| 版本 | 公告标题 | 开始时间 (+08:00) | 结束时间 (+08:00) | 状态 | 补偿说明 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for m in items:
        ver = _esc(m.version or "-")
        title = _link(m.title, m.source_url)
        if show_server:
            srv_tag = "国服" if m.server == "cn" else "国际服"
            title = f"[{srv_tag}] {title}"
        start_str = _fmt_dt(m.start_time)
        end_str = _fmt_dt(m.end_time)
        if m.end_time is not None and m.end_time_estimated:
            end_str = f"约 {end_str}"
        status_str = _STATUS_LABEL.get(m.status, m.status)
        if m.unresolved_delay:
            status_str = "🟠 延期，开服时间未确认"
        comp = _esc(m.compensation or "-")
        lines.append(f"| {ver} | {title} | {start_str} | {end_str} | {status_str} | {comp} |")
    lines.append("")
    return lines


def _render_codes_table(items: list[RedeemCode]) -> list[str]:
    active = filter_and_sort_codes(items, include_expired=False)
    if not active:
        return ["暂无有效兑换码。", ""]
    lines = [
        "| 兑换码 | 服务器 | 奖励内容 | 过期时间 (+08:00) | 来源 |",
        "| --- | --- | --- | --- | --- |",
    ]
    for c in active:
        server_label = "国服 (cn)" if c.server == "cn" else "国际服 (global)"
        if c.channel:
            server_label += f" · {_esc(c.channel)}"
        if c.tags:
            server_label += f" [{'、'.join(_esc(t) for t in c.tags)}]"
        rewards = _esc(c.rewards or "-")
        expire_str = "来源不一致" if EXPIRY_CONFLICT in c.tags else _fmt_dt(c.expire_at)
        src_cell = _link(c.source_title or "查看公告", c.source_url)
        lines.append(f"| `{c.code}` | {server_label} | {rewards} | {expire_str} | {src_cell} |")
    lines.append("")
    return lines


def render_dashboard(data: RadarData) -> str:
    """Render deterministic markdown dashboard purely from RadarData."""
    lines: list[str] = [
        f"> 最后更新：`{data.generated_at.strftime('%Y-%m-%d %H:%M:%S %z')}`（东八区）",
        "",
    ]
    for game_id, game in data.games.items():
        safe_id = " ".join(game_id.split()).replace("`", "")
        lines.append(f"### {_esc(game.name)} (`{safe_id}`)")
        lines.append("")
        lines.append("#### 版本更新维护")
        lines.append("")
        lines.extend(_render_maintenance_table(game.maintenance))
        lines.append("#### 有效兑换码")
        lines.append("")
        lines.extend(_render_codes_table(game.codes))

    return "\n".join(lines).rstrip()


def has_radar_markers(path: Path) -> bool:
    """Return True if path exists and contains RADAR_START/RADAR_END markers."""
    if not path.exists():
        return False
    return _MARKER_RE.search(path.read_text(encoding="utf-8")) is not None


def render_standalone_readme(dashboard_block: str) -> str:
    """Render a standalone live radar dashboard Markdown document for the data branch."""
    header = "\n".join(
        [
            "# Game Pulse Radar · 实时数据看板",
            "",
            (
                "> 本分支 (`data`) 由 GitHub Actions 定时自动更新，"
                "用于托管标准化雷达数据与实时看板。返回主仓库："
                f"[Kaga33/astrbot_plugin_game_radar]({MAIN_REPO_URL})"
            ),
            "",
            "本看板使用完整快照，包含中文兑换码。",
            "",
            f"- 完整快照 [GitHub Raw]({RAW_DATA_URL.replace('latest.', 'latest_v2.')})"
            f" · [jsDelivr]({JSDELIVR_DATA_URL.replace('latest.', 'latest_v2.')})",
            f"- 兼容快照 [GitHub Raw]({RAW_DATA_URL}) · [jsDelivr]({JSDELIVR_DATA_URL})",
            "",
            "---",
            "",
        ]
    )
    return f"{header}{dashboard_block.rstrip()}\n"


def update_readme(
    path: Path,
    dashboard_block: str,
    *,
    standalone_if_missing_markers: bool = True,
) -> bool:
    """Update RADAR_START..RADAR_END section or write a standalone dashboard Markdown."""
    if path.exists():
        original = path.read_text(encoding="utf-8")
        if _MARKER_RE.search(original):
            updated = _MARKER_RE.sub(
                lambda m: f"{m.group(1)}\n{dashboard_block}\n{m.group(3)}",
                original,
                count=1,
            )
        else:
            if not standalone_if_missing_markers:
                raise ValueError(f"在 {path} 中未找到占位符 {RADAR_START} 与 {RADAR_END}")
            updated = render_standalone_readme(dashboard_block)
        if updated == original:
            return False
        atomic_write_text(path, updated)
        return True

    if not standalone_if_missing_markers:
        raise FileNotFoundError(f"README 文件不存在：{path}")
    rendered = render_standalone_readme(dashboard_block)
    atomic_write_text(path, rendered)
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="优先读取 latest_v2.json 生成实时雷达看板")
    parser.add_argument(
        "--readme-out",
        default=None,
        help="指定独立看板输出路径（默认仅更新主 README 的动态标记区域）",
    )
    args = parser.parse_args(argv)
    target = Path(args.readme_out) if args.readme_out else README_PATH
    full_path = LATEST_PATH.with_name("latest_v2.json")
    if target.resolve() in {p.resolve() for p in (LATEST_PATH, full_path, MANUAL_PATH)}:
        print("看板路径与数据文件冲突", file=sys.stderr)
        return 2
    main_target = target.resolve() == README_PATH.resolve()
    if main_target and not has_radar_markers(target):
        print("主 README 无动态标记，已跳过写入。请用 --readme-out 指定独立看板。")
        return 0
    for path in (full_path, LATEST_PATH):
        try:
            data = RadarData.model_validate_json(path.read_text(encoding="utf-8"))
            break
        except (OSError, ValueError):
            continue
    else:
        print("未找到可读的完整或兼容快照", file=sys.stderr)
        return 1
    changed = update_readme(
        target, render_dashboard(data), standalone_if_missing_markers=not main_target
    )
    print(f"README 已更新：{changed} ({target})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
