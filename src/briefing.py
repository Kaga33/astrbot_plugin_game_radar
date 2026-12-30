"""Read-only, time-bounded views over the same snapshots used by cards and pushes."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .code_ranking import is_historical_code, is_valid_active_code, sort_codes_by_reward_value
from .models import (
    ALL_SERVERS,
    EXPIRY_CONFLICT,
    GameData,
    MaintenanceInfo,
    ManualOverride,
    RadarData,
    RedeemCode,
    is_valid_redeem_code,
)
from .regions import (
    REGION_NAMES,
    SUBREGIONS,
    Scope,
    code_gap_notice,
    in_regions,
    item_region,
    matches_region,
)
from .service import (
    build_codes_forward_bundle,
    collect_maintenance_by_game,
    distinct_pure_codes,
    parse_game_and_server,
)
from .source_audit import past_deadlines

_DAY = timedelta(days=1)
_PAGE_RE = re.compile(r"(?:第(\d{1,5})页|page\s*(\d{1,5}))", re.I)
_DAYS_RE = re.compile(r"(\d{1,3})(?:天|d)?", re.I)
_PUBLIC_IDS = {
    ("nikke-en.com", "/newsdetail.html"): ("content_id", r"[a-f0-9]{36}"),
    ("webstatic.mihoyo.com", "/bbs/event/live/index.html"): ("act_id", r"ea[0-9]{18}"),
}


def split_page(raw: str) -> tuple[str, int | None]:
    match = re.search(r"(?:^|\s)(" + _PAGE_RE.pattern + r")\s*$", raw, re.I)
    if not match:
        return raw, None
    page = int(match[2] or match[3])
    if not page:
        raise ValueError("页码从 1 开始，例如 第2页。")
    return raw[:match.start()].strip(), page


def page_slice(size: int, page: int, capacity: int) -> tuple[slice, str]:
    count = max(1, (size + capacity - 1) // capacity)
    if not 1 <= page <= count:
        raise ValueError(f"共 {count} 页，请选择 1 到 {count} 之间的页码。")
    return slice((page - 1) * capacity, page * capacity), f"第 {page}/{count} 页"


def split_today_filter(raw: str) -> tuple[str, str]:
    """Keep the topic on follow-up pages, including a topic-only daily digest."""
    tokens = raw.split()
    selected = [token for token in tokens if token in {"仅维护", "仅兑换码"}]
    if not selected:
        return raw, ""
    if len(selected) != 1:
        raise ValueError("今日雷达可选“仅维护”或“仅兑换码”，一次请选择一种。")
    tokens.remove(selected[0])
    return " ".join(tokens), selected[0]


def split_days(raw: str) -> tuple[str, int]:
    tokens = raw.split()
    matches = [(index, _DAYS_RE.fullmatch(word)) for index, word in enumerate(tokens)]
    requested = [(i, int(match[1])) for i, match in matches if match]
    if not requested:
        return raw, 7
    index, days = requested[0]
    if len(requested) != 1 or not 1 <= days <= 30:
        raise ValueError("请选择 1 到 30 天，例如 /radar 临期 7天 星铁。")
    tokens.pop(index)
    return " ".join(tokens), days


def split_code(raw: str) -> tuple[str, str | None, Scope | None]:
    tokens = raw.split(maxsplit=1)
    if not tokens or not is_valid_redeem_code(tokens[0]):
        raise ValueError("请先输入完整兑换码，再按需指定游戏和区服。例如 /radar 查码 ENDFIELD4PC")
    gid, scope = parse_game_and_server(tokens[1] if len(tokens) == 2 else "")
    return tokens[0].upper(), gid, scope


def scoped_data(
    data: RadarData, game_id: str | None = None, region: Scope | None = None,
    targets: Mapping[str, Sequence[Scope]] | None = None,
) -> RadarData:
    """Intersect subscriptions and explicit filters. An empty intersection must stay empty."""
    games = {}
    for gid, game in data.games.items():
        if game_id and gid != game_id:
            continue
        if targets is not None:
            selected = targets.get(gid, ())
            if not selected:
                continue
            if region and region not in selected:
                narrower = region in SUBREGIONS and "global" in selected
                broader = region == "global" and any(s in SUBREGIONS for s in selected)
                if not (narrower or broader):
                    continue

        def matches(row: RedeemCode | MaintenanceInfo, game_key: str = gid) -> bool:
            return matches_region(row, region) and (
                targets is None or in_regions(row, targets[game_key])
            )

        games[gid] = game.model_copy(update={
            "codes": [row for row in game.codes if matches(row)],
            "maintenance": [row for row in game.maintenance if matches(row)],
        })
    view = data.model_copy(update={"games": games})
    view._code_gaps = {
        (gid, srv): name for (gid, srv), name in data._code_gaps.items()
        if gid in games and (not region or region == srv)
        and (targets is None or srv in targets[gid])
    }
    return view


def page_data(
    data: RadarData, gid: str | None, region: Scope | None, page: int, *, codes: bool,
) -> tuple[RadarData, str]:
    """Page after filtering and ranking, then let existing platform delivery render all rows."""
    if codes:
        bundle = build_codes_forward_bundle(data, gid, server=region)
        groups = bundle.codes_by_game if bundle else []
    else:
        groups = collect_maintenance_by_game(data, gid, server=region)
    flat = [(key, name, row) for key, name, rows in groups for row in rows]
    if not flat:
        return data, ""
    section, label = page_slice(len(flat), page, 10 if codes else 6)
    games: dict[str, GameData] = {}
    for key, name, row in flat[section]:
        game = games.setdefault(key, GameData(name=name))
        if codes:
            game.codes.append(row)
        else:
            game.maintenance.append(row)
    return data.model_copy(update={"games": games}), f"{label} · 共 {len(flat)} 条"


def _short(text: str, limit: int = 72) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _public_link(raw: str) -> str:
    """Hide credentials, fragments and unrecognised query parameters on custom feeds."""
    try:
        parts = urlsplit(raw)
        if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
            return ""
        if any(c.isspace() for c in raw) or len(raw) > 512:
            return ""
        params = parse_qsl(parts.query, keep_blank_values=True)
        if rule := _PUBLIC_IDS.get((parts.netloc, parts.path)):
            key, pattern = rule
            ids = [v for k, v in params if k == key]
            query = [(key, ids[0])] if len(ids) == 1 and re.fullmatch(pattern, ids[0]) else []
        else:
            keys = {"board", "thread", "id", "post_id", "article_id", "articleId"}
            query = [(k, v) for k, v in params if k in keys and v.isdigit()]
        return urlunsplit(("https", parts.netloc, parts.path, urlencode(query), ""))
    except ValueError:
        return ""


def row_name(data: RadarData, row: RedeemCode | MaintenanceInfo) -> str:
    return f"{data.games[row.game_id].name} · {REGION_NAMES[item_region(row)]}"


def active(row: RedeemCode, now: datetime) -> bool:
    # The merger owns TTL, retirement and manual rules. Always recheck an explicit cutoff.
    return is_valid_active_code(row) and (row.expire_at is None or now < row.expire_at)


def code_list(data: RadarData, now: datetime) -> list[RedeemCode]:
    return sort_codes_by_reward_value([
        c for game in data.games.values() for c in game.codes if active(c, now)
    ])


def expiring(data: RadarData, now: datetime, days: int) -> list[RedeemCode]:
    """Unknown expiry, including TTL-based retirement, is never a redeem deadline."""
    until = now + timedelta(days=days)
    # Rank only candidates. Most live codes have no date and cannot be reminders.
    due = [
        c for game in data.games.values() for c in game.codes
        if c.expire_at and c.expire_at <= until and EXPIRY_CONFLICT not in c.tags
        and active(c, now)
    ]
    return sorted(sort_codes_by_reward_value(due), key=lambda c: c.expire_at)


def code_matches(data: RadarData, code: str) -> list[RedeemCode]:
    return [c for game in data.games.values() for c in game.codes if c.code == code]


def _code_status(row: RedeemCode, now: datetime) -> str:
    if is_historical_code(row):
        return "往期"
    if "已归档" in row.tags:
        return "已归档"
    if "来源冲突暂缓" in row.tags:
        return "来源存在分歧，暂缓推荐"
    if row.expire_at and row.expire_at <= now:
        return "已过期"
    if not active(row, now):
        return "已停止展示"
    return "在列，兑换资格以游戏内为准"


def _lookup_missing(
    data: RadarData, code: str, now: datetime, rules: ManualOverride, region: Scope | None,
) -> str:
    past = {
        (c.game_id, c.server): c for c in past_deadlines(rules, now) if c.code == code
    }
    lines = []
    for gid, game in data.games.items():
        for server in ALL_SERVERS:
            if region and region != server:
                continue
            key = f"{gid}:{server}:{code}".upper()
            if {key, f"{server.upper()}:{code}", code}.intersection(rules.suppress_codes):
                continue
            label = f"{game.name} · {REGION_NAMES[server]}"
            if row := past.get((gid, server)):
                lines.append(
                    f"{label} · 上次发放已过期，截止 {row.expire_at:%Y-%m-%d %H:%M} 北京时间"
                )
                if link := _public_link(row.source_url):
                    lines.append(link)
            elif key in rules.hold_undated:
                lines.append(f"{label} · 无明确期限，来源存在分歧，暂缓推荐。")
    if not lines:
        return ""
    lines.append("当前快照未收录，无法确认本期可兑换。")
    if notice := data.code_notice(server=region):
        lines.append(notice)
    return "\n".join([f"兑换码 · {code}", *lines])


def lookup(
    data: RadarData, code: str, now: datetime, *, previous: RadarData | None = None,
    rules: ManualOverride | None = None, region: Scope | None = None,
) -> str:
    rows = code_matches(data, code)
    if not rows:
        if data._snapshot_notice and previous and not code.isascii():
            old = code_matches(previous, code)
            if old:
                names = "、".join(dict.fromkeys(row_name(previous, row) for row in old))
                return f"{data._snapshot_notice}。\n仅作历史核对，上次完整快照曾收录于{names}。"
        if rules and (note := _lookup_missing(data, code, now, rules, region)):
            return note
        if notice := code_gap_notice(data, server=region):
            return f"{notice}当前快照未收录该码或所选区服，无法确认有效性。"
        return data._snapshot_notice or "当前快照未收录该码或所选区服，无法确认有效性。"
    lines = [f"兑换码 · {code}"]
    for row in rows[:8]:
        lines.append(f"{row_name(data, row)} · {_code_status(row, now)}")
        deadline = row.expire_at.strftime("%Y-%m-%d %H:%M 北京时间") if row.expire_at else "未公布"
        lines.append(
            "截止时间待核实，来源标注不一致" if EXPIRY_CONFLICT in row.tags
            else f"截止时间 {deadline}"
        )
        if row.rewards:
            lines.append(f"奖励 {_short(row.rewards, 120)}")
        notes = [
            v for v in [row.channel, *row.tags]
            if v and v not in {"在架", "已归档", "来源冲突暂缓", EXPIRY_CONFLICT}
        ]
        if notes:
            lines.append(_short(" · ".join(dict.fromkeys(notes))))
        if row.source_title:
            lines.append(f"来源 {_short(row.source_title)}")
        if link := _public_link(row.source_url):
            lines.append(link)
    if len(rows) > 8:
        lines.append("还有其他匹配项，可在码后加游戏和区服。")
    for gid in dict.fromkeys(row.game_id for row in rows[:8]):
        if notice := code_gap_notice(data, gid, region):
            lines.append(notice)
    return "\n".join(lines)


def _code_deadline(row: RedeemCode) -> str:
    if EXPIRY_CONFLICT in row.tags:
        return "来源期限不一致，待核实"
    return _deadline(row.expire_at) if row.expire_at else "截止时间未公布"


def _deadline(dt: datetime) -> str:
    label = dt.strftime("%m-%d %H:%M 截止")
    if not (dt.hour or dt.minute or dt.second):
        label += f"（建议 {(dt - _DAY):%m-%d} 晚兑换）"
    return label


def _window(row: MaintenanceInfo) -> str:
    start = row.start_time.strftime("%m-%d %H:%M")
    if row.unresolved_delay:
        return f"{start} 起 · 延期，开服时间未确认"
    if not row.end_time:
        return f"{start} 起 · 结束时间未公布"
    same_day = row.end_time.date() == row.start_time.date()
    end = row.end_time.strftime("%H:%M" if same_day else "%m-%d %H:%M")
    return f"{start}–{'约 ' if row.end_time_estimated else ''}{end}"


def maintenance_history(data: RadarData, page: int = 1) -> str:
    rows = [
        m for game in data.games.values() for m in game.maintenance if m.status == "completed"
    ]
    rows.sort(key=lambda m: m.start_time, reverse=True)
    if not rows:
        return "当前快照未收录该范围的历史维护记录。"
    section, label = page_slice(len(rows), page, 6)
    lines = [f"维护历史与补偿 · {label} · 北京时间"]
    for row in rows[section]:
        version = f" · v{row.version}" if row.version else ""
        lines.append(f"\n{row_name(data, row)}{version}\n{_window(row)}")
        lines.append(f"补偿 {_short(row.compensation, 130) or '未公布'}")
        if link := _public_link(row.source_url):
            lines.append(link)
    return "\n".join(lines)


def claimed_page(
    data: RadarData, rows: list[RedeemCode], scope: str, now: datetime, page: int,
) -> str:
    """Show checkmarks even if a matching code has since expired. No copyable code batch."""
    heading = f"个人已领记录 · {scope}"
    lines = [heading]
    if notice := data.code_notice():
        lines.append(notice)
    if not rows:
        lines.append("当前快照中没有匹配的个人标记。")
        return "\n".join(lines)
    section, label = page_slice(len(rows), page, 10)
    lines.append(f"当前快照匹配 {len(rows)} 条 · {label} · 最近标记在前 · 北京时间")
    for row in rows[section]:
        note = _code_deadline(row) if active(row, now) else _code_status(row, now)
        lines.append(f"{row_name(data, row)} · {row.code} · {note}")
    if section.stop < len(rows):
        lines.append(f"用 /radar 已领列表 加原查询范围和 第{page + 1}页 继续查看。")
    lines.append("仅记录个人标记。用 /radar 撤销 兑换码 [游戏] [区服] 取消标记。")
    return "\n".join(lines)


def code_page(
    data: RadarData, rows: list[RedeemCode], heading: str, page: int = 1,
) -> tuple[str, str]:
    if not rows:
        return data.code_notice() or f"{heading} · 当前范围没有匹配的已收录兑换码。", ""
    section, label = page_slice(len(rows), page, 10)
    lines = [f"{heading} · 共 {len(rows)} 条 · {label} · 北京时间"]
    if notice := data.code_notice():
        lines.append(notice)
    for row in rows[section]:
        details = f"{row_name(data, row)} · {row.code}"
        if row.channel and row.channel != REGION_NAMES[item_region(row)]:
            details += f" · {_short(row.channel, 24)}"
        lines.append(details)
        deadline = _code_deadline(row)
        source = _short(row.source_title, 32)
        lines.append(" · ".join(s for s in (deadline, _short(row.rewards, 40), source) if s))
    if section.stop < len(rows):
        lines.append(f"在原指令末尾加 第{page + 1}页 继续查看。")
    return "\n".join(lines), distinct_pure_codes(rows[section])


@dataclass(frozen=True)
class BriefRow:
    kind: str
    label: str
    game_id: str
    title: str
    detail: str
    code: str = ""
    unresolved_delay: bool = False


@dataclass(frozen=True)
class Briefing:
    scope: str
    headline: str
    rows: tuple[BriefRow, ...]
    more: int
    hint: str
    notice: str = ""
    page_note: str = ""

    def text(self, now: datetime) -> str:
        lines = [f"今日雷达 · {now:%m-%d %H:%M} · {self.scope} · 北京时间", self.headline]
        if self.notice:
            lines.append(self.notice)
        for row in self.rows:
            lines.append(f"\n{row.label} · {row.title}")
            if row.code:
                lines.append(row.code)
            if row.detail:
                lines.append(row.detail)
        if self.page_note:
            lines.append(self.page_note)
        if self.hint:
            lines.append(f"\n{self.hint}")
        return "\n".join(lines)


def today(
    data: RadarData, now: datetime, scope: str, *, codes: bool = True, maintenance: bool = True,
    page: int = 1, query: str = "", reply_mode: str = "",
) -> Briefing:
    """Rank live windows, upcoming maintenance, known deadlines and newly collected codes."""
    rows: list[BriefRow] = []
    summary = []
    notices = [
        row for game in data.games.values() for row in game.maintenance
        if maintenance and row.status in {"ongoing", "upcoming"}
        and row.start_time <= now + _DAY and (not row.end_time or row.end_time > now)
    ]
    notices.sort(key=lambda m: (m.status != "ongoing", m.start_time))
    live = sum(row.status == "ongoing" for row in notices)
    if live:
        summary.append(f"{live} 个区服维护中")
    if upcoming := len(notices) - live:
        summary.append(f"{upcoming} 个即将维护")
    grouped = {}
    for notice in notices:
        key = (notice.game_id, notice.start_time, notice.end_time, notice.end_time_estimated,
               notice.unresolved_delay, notice.status, notice.compensation)
        grouped.setdefault(key, []).append(notice)
    for group in grouped.values():
        notice = group[0]
        titles = " / ".join(dict.fromkeys(REGION_NAMES[item_region(m)] for m in group))
        name = f"{data.games[notice.game_id].name} · {titles}"
        ongoing = notice.status == "ongoing"
        detail = _window(notice)
        if notice.compensation:
            detail += f" · 补偿 {_short(notice.compensation, 52)}"
        elif not ongoing:
            detail += " · 请提前下线"
        label = "维护中" if ongoing else "即将维护"
        seconds = (notice.start_time - now).total_seconds()
        if not ongoing and 0 < seconds <= 3600:
            label = f"{int((seconds + 59) // 60)} 分钟后"
        rows.append(BriefRow(
            "ongoing" if ongoing else "upcoming", label, notice.game_id, name, detail,
            unresolved_delay=notice.unresolved_delay,
        ))

    due = expiring(data, now, 7) if codes else []
    urgent = [c for c in due if c.expire_at <= now + _DAY]
    if urgent:
        summary.append(f"{len(urgent)} 条码将在 24 小时内到期")
    fresh = [
        row for row in (code_list(data, now) if codes else [])
        if now - _DAY < (row.reissue_published_at or row.first_seen_at) <= now
        and row not in urgent
    ]
    if fresh:
        summary.append(f"{len(fresh)} 条新码")
    for row in [*urgent, *fresh]:
        near = row in urgent
        label = "即将到期" if near else ("官方重发" if row.reissue_published_at else "新收录")
        cutoff = _code_deadline(row)
        detail = " · ".join(s for s in (cutoff, _short(row.channel, 24), _short(row.rewards)) if s)
        rows.append(BriefRow(
            "upcoming" if near else "normal", label, row.game_id, row_name(data, row),
            detail, row.code,
        ))

    hint = ""
    show_later = not notices and len(rows) < 4
    if show_later:
        later: dict[tuple[str, Scope, datetime], list[RedeemCode]] = {}
        for row in due:
            if row not in urgent and row not in fresh:
                later.setdefault((row.game_id, item_region(row), row.expire_at), []).append(row)
        if later:
            count = sum(map(len, later.values()))
            summary.append(
                f"另有 {count} 条码在 7 天内到期" if rows else f"未来 7 天有 {count} 条码到期"
            )
        for (gid, _, cutoff), group in later.items():
            detail = _deadline(cutoff)
            if len(group) == 1 and group[0].rewards:
                detail += f" · {_short(group[0].rewards)}"
            rows.append(BriefRow(
                "upcoming", f"{len(group)} 条临期码", gid, row_name(data, group[0]),
                detail, group[0].code if len(group) == 1 else "",
            ))
    if urgent or (due and show_later):
        hint = "发送 /radar 临期 7天 查看清单和纯码"
    elif fresh:
        hint = "发送 /radar 查码 加兑换码 查看来源与限制"
    elif notices:
        hint = "发送 /维护 加游戏名 查看公告与补偿"
        if due:
            hint += f" · 另有 {len(due)} 条码将在 7 天内到期"
    if not summary:
        summary.append(
            "已收录内容暂无新动态" if codes and data._code_gaps else "当前范围暂无新动态"
        )
        if not codes:
            hint = "已检查进行中的维护和未来 24 小时维护"
        elif not maintenance:
            hint = "已检查近 24 小时新码和 7 天内明确到期的码"
        else:
            hint = "已检查近 24 小时新码、未来 24 小时维护及 7 天内明确到期的码"

    section, label = page_slice(len(rows), page, 6)
    more = max(0, len(rows) - section.stop)
    page_note = label if page > 1 else ""
    if more:
        topic = "仅维护" if not codes else ("仅兑换码" if not maintenance else "")
        parts = ("/radar 今日", topic, query.strip(), f"第{page + 1}页", reply_mode)
        command = " ".join(filter(None, parts))
        page_note = f"{label} · 另有 {more} 项，发送 {command}"
    return Briefing(
        scope, "，".join(summary), tuple(rows[section]), more, hint,
        data.code_notice() if codes else "", page_note,
    )
