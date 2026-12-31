"""Read-only checks for mainland Star Rail and Zenless source coverage."""

from __future__ import annotations

from datetime import datetime

import httpx

from .adapters import _bwiki, _gachage, _miyolive
from .adapters._web_utils import request_text
from .adapters.hoyoverse_base import _cms_code_text, _program_deadlines
from .adapters.hsr import HSRAdapter
from .adapters.zzz import ZZZAdapter
from .code_ranking import is_valid_active_code
from .http_client import build_client, is_http_status
from .models import EXPIRY_CONFLICT, RadarData, RedeemCode


def _recap_status(
    posts: list[_miyolive.Article], now: datetime, current: list[RedeemCode] | None,
) -> str:
    if not posts:
        return "近 60 天未检索到可核对的官号前瞻原帖"
    latest = max(posts, key=lambda a: a.published)
    version = _miyolive.program_version(latest.title)
    dates = _program_deadlines(posts).get(version or "", {})
    status = "兑换期限待核对"
    if len(dates) == 1:
        deadline = next(iter(dates))
        state = "已截止" if deadline <= now else "尚未截止"
        status = f"兑换截止 {deadline:%Y-%m-%d %H:%M:%S}（{state}）"
        if deadline > now and current is not None:
            matching = {
                row.code for row in current
                if row.expire_at == deadline and EXPIRY_CONFLICT not in row.tags
                and _miyolive.program_version(row.source_title) == version
            }
            status += f"\n本地同版本且同截止时间的国服码 {len(matching)} 条"
            # A recap may supply only the deadline. Never infer how many codes
            # should exist from a reward total, an image or a search excerpt.
            listed = {
                code for post in posts
                if _miyolive.program_version(post.title) == version
                for code, _, _ in _miyolive.recap_codes(_cms_code_text(post))
            }
            if listed:
                status += f"。官帖列出 {len(listed)} 条明文码，其中匹配 {len(listed & matching)} 条"
    return f"官号 {version} 前瞻 · {status}\n{latest.url}"


def _listing_status(
    panel: _gachage.Panel | None, wiki: _bwiki.Listing | None, now: datetime,
    local: set[str] | None,
) -> list[str]:
    lines = []
    if panel:
        state = "日期在 30 天内" if panel.fresh(now) else "已满 30 天，停止续期"
        lines.append(f"Gachage 国服最近核实 {panel.verified:%Y-%m-%d}（{state}）")
    if wiki:
        lines.append(f"BWIKI 兑换码页修订于 {wiki.updated:%Y-%m-%d %H:%M}")
    if panel and wiki:
        listed = {code for code, _, end in panel.listed if not end}
        undated = {r.code for r in wiki.rows if not r.expiry}
        held = undated & (panel.held | panel.expired)
        common = (listed & undated) - held
        lines.append(f"两页重合的无期限码 {len(common)} 条，仅作对照")
        if local is not None and common:
            lines.append(f"其中本地可见 {len(common & local)} 条，未展示 {len(common - local)} 条")
        if held:
            lines.append("状态不一致或受限，暂不采用 · " + "、".join(sorted(held)[:20]))
        only_one = (listed ^ undated) - held
        if only_one:
            lines.append(f"仅一页列为无期限码 {len(only_one)} 条，需另行核对")
    return lines


async def audit_hoyo_cn(data: RadarData | None, now: datetime) -> tuple[str, bool]:
    """Inspect public sources by game. Never pass the results to merge()."""
    lines = [f"星铁与绝区零 · 国服来源核对 · 北京时间 {now:%Y-%m-%d %H:%M}"]
    if data:
        lines.append(f"本地快照 {data.content_time:%Y-%m-%d %H:%M}，按当前时间检查")
    else:
        lines.append("未提供本地快照，仅核对公开来源")
    blocked: set[str] = set()
    complete = True
    async with build_client() as client:
        for cls in (HSRAdapter, ZZZAdapter):
            game = cls.game_id
            lines.append(f"\n【{cls.display_name}】")
            local = None
            current = None
            if data and game in data.games:
                current = [
                    row for row in data.games[game].codes if row.server == "cn"
                    and is_valid_active_code(row) and (not row.expire_at or row.expire_at > now)
                ]
                undated = sum(not c.expire_at for c in current)
                local = {row.code for row in current}
                lines.append(f"本地可见 {len(current)} 条，其中无期限 {undated} 条")
            elif data:
                lines.append("本地快照缺少该游戏")
            panel = wiki = None
            for source in ("米游社", "Gachage", "BWIKI"):
                if source in blocked:
                    lines.append(f"{source} 本轮受限，已停止请求")
                    continue
                try:
                    if source == "米游社":
                        posts = await _miyolive.recaps(
                            client, cls.miyoushe_gids, cls.miyoushe_official_uid,
                            cls.miyoushe_board_slug, now, history=True,
                        )
                        lines.append(_recap_status(posts, now, current))
                    elif source == "Gachage":
                        page = await request_text(client, "GET", cls.cn_codes_url, max_retries=0)
                        panel = _gachage.inspect_panel(page, "国服", now)
                    else:
                        wiki = await _bwiki.load(client, game, now)
                except Exception as exc:
                    complete = False
                    if (
                        isinstance(exc, _miyolive.Restricted)
                        or is_http_status(exc, 403) or is_http_status(exc, 429)
                    ):
                        blocked.add(source)
                    detail = (
                        f"HTTP {exc.response.status_code}"
                        if isinstance(exc, httpx.HTTPStatusError) else type(exc).__name__
                    )
                    lines.append(f"{source} 未能核对（{detail}）")
            lines.extend(_listing_status(panel, wiki, now, local))
    lines.append("\nGachage 引用了 BWIKI，重合不算两份独立证据。未试兑、续期、写入或推送。")
    return "\n".join(lines), complete
