from __future__ import annotations

import re
import sys
from datetime import datetime
from pathlib import Path

from .config import LATEST_PATH, README_PATH, atomic_write_text
from .models import MaintenanceInfo, RadarData, RedeemCode

RADAR_START = "<!-- RADAR_START -->"
RADAR_END = "<!-- RADAR_END -->"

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
    return text.replace("|", "\\|").replace("\r\n", " ").replace("\n", " ").strip()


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
        raw_title = _esc(m.title)
        title = f"[{raw_title}]({m.source_url})" if m.source_url else raw_title
        if show_server:
            srv_tag = "国服" if m.server == "cn" else "国际服"
            title = f"[{srv_tag}] {title}"
        start_str = _fmt_dt(m.start_time)
        end_str = _fmt_dt(m.end_time)
        if m.end_time is not None and m.end_time_estimated:
            end_str = f"约 {end_str}"
        status_str = _STATUS_LABEL.get(m.status, m.status)
        comp = _esc(m.compensation or "-")
        lines.append(f"| {ver} | {title} | {start_str} | {end_str} | {status_str} | {comp} |")
    lines.append("")
    return lines


def _render_codes_table(items: list[RedeemCode]) -> list[str]:
    active = [c for c in items if c.status == "active"]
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
        expire_str = _fmt_dt(c.expire_at)
        src_title = _esc(c.source_title or "查看公告")
        src_cell = f"[{src_title}]({c.source_url})" if c.source_url else src_title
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
        lines.append(f"### {game.name} (`{game_id}`)")
        lines.append("")
        lines.append("#### 版本更新维护")
        lines.append("")
        lines.extend(_render_maintenance_table(game.maintenance))
        lines.append("#### 有效兑换码")
        lines.append("")
        lines.extend(_render_codes_table(game.codes))

    return "\n".join(lines).rstrip()


def update_readme(path: Path, dashboard_block: str) -> bool:
    """Replace content between RADAR_START and RADAR_END markers in README.md."""
    if not path.exists():
        raise FileNotFoundError(f"README 文件不存在：{path}")
    original = path.read_text(encoding="utf-8")
    if not _MARKER_RE.search(original):
        raise ValueError(f"在 {path} 中未找到占位符 {RADAR_START} 与 {RADAR_END}")

    updated = _MARKER_RE.sub(
        lambda m: f"{m.group(1)}\n{dashboard_block}\n{m.group(3)}",
        original,
        count=1,
    )
    if updated == original:
        return False
    atomic_write_text(path, updated)
    return True


def main() -> int:
    if not LATEST_PATH.exists():
        print(f"未找到数据文件：{LATEST_PATH}", file=sys.stderr)
        return 1
    data = RadarData.model_validate_json(LATEST_PATH.read_text(encoding="utf-8"))
    block = render_dashboard(data)
    changed = update_readme(README_PATH, block)
    print(f"README 已更新：{changed}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
