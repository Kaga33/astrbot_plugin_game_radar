"""Small persistent delivery ledger. Only save identities, never rendered message bodies."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Annotated, Literal

from pydantic import BaseModel, Field

from .models import CNDateTime, MaintenanceInfo, OptionalCNDateTime, RedeemCode
from .regions import SUBREGIONS, item_region

Minute = Annotated[int, Field(ge=0, lt=24 * 60)]
Topic = Literal["codes", "maintenance", "expiry", "daily"]
MODES = {
    "全部": "all", "仅新码": "codes", "仅维护": "maintenance", "仅日报": "daily", "暂停": "off",
}
RETRY_DELAYS = (timedelta(minutes=1), timedelta(minutes=5))


def _clock(value: str) -> int:
    if not re.fullmatch(r"(?:[01]?\d|2[0-3]):[0-5]\d", value):
        raise ValueError("请输入北京时间，例如 09:00。")
    hour, minute = value.split(":")
    return int(hour) * 60 + int(minute)


def _show(value: int) -> str:
    return f"{value // 60:02d}:{value % 60:02d}"


def next_daily(now: datetime, minute: int) -> datetime:
    when = now.replace(hour=minute // 60, minute=minute % 60, second=0, microsecond=0)
    return when if when > now else when + timedelta(days=1)


class Preferences(BaseModel):
    mode: Literal["all", "codes", "maintenance", "daily", "off"] = "all"
    quiet: tuple[Minute, Minute] | None = None
    daily: Minute | None = None
    expiry_days: int = Field(default=0, ge=0, le=30)

    def is_quiet(self, now: datetime) -> bool:
        if not self.quiet:
            return False
        start, end = self.quiet
        minute = now.hour * 60 + now.minute
        return start <= minute < end if start < end else minute >= start or minute < end

    def wants(self, topic: Topic) -> bool:
        if self.mode == "off":
            return False
        if topic == "daily":
            return self.daily is not None
        if topic == "expiry":
            return self.expiry_days > 0 and self.mode in {"all", "codes"}
        return self.mode in {"all", topic}

    def changed(self, raw: str) -> Preferences:
        setting = self.model_copy()
        if raw == "恢复默认":
            return Preferences()
        if raw in MODES:
            if raw == "仅日报" and self.daily is None:
                raise ValueError("请先设置日报时间，例如 /radar 推送设置 日报 09:00。")
            setting.mode = MODES[raw]
            return setting
        parts = raw.split(maxsplit=1)
        if len(parts) != 2:
            raise ValueError("用 /radar 推送设置 查看可选项。")
        key, value = parts
        if key in {"免打扰", "静默"}:
            if value == "关闭":
                setting.quiet = None
            else:
                clocks = re.split(r"\s*[-~至–]\s*", value)
                if len(clocks) != 2:
                    raise ValueError("请输入完整时段，例如 23:00-07:00。")
                start, end = map(_clock, clocks)
                if start == end:
                    raise ValueError("起止时间不能相同。整天停推可使用 /radar 推送设置 暂停。")
                setting.quiet = (start, end)
        elif key == "日报":
            if value == "关闭" and self.mode == "daily":
                raise ValueError("目前为仅日报模式，请先切换到其他模式。")
            setting.daily = None if value == "关闭" else _clock(value)
        elif key == "临期":
            if value == "关闭":
                setting.expiry_days = 0
            elif match := re.fullmatch(r"([1-9]|[12]\d|30)(?:天|d)?", value):
                setting.expiry_days = int(match[1])
            else:
                raise ValueError("请指定 1 至 30 天，例如 /radar 推送设置 临期 1天。")
        else:
            raise ValueError("用 /radar 推送设置 查看可选项。")
        return setting

    def text(self, enabled: bool) -> str:
        mode = next(label for label, key in MODES.items() if key == self.mode)
        quiet = "–".join(_show(n) for n in self.quiet) if self.quiet else "关闭"
        daily = _show(self.daily) if self.daily is not None else "关闭"
        expiry = f"提前 {self.expiry_days} 天" if self.wants("expiry") else "关闭"
        return "\n".join((
            f"当前会话推送 · {mode} · 北京时间",
            f"免打扰 {quiet} · 日报 {daily} · 临期 {expiry}",
            "后台推送已开启" if enabled else "后台推送未开启，需管理员在插件配置开启 enable_push。",
            "可选 全部 / 仅新码 / 仅维护 / 仅日报 / 暂停 / 恢复默认",
            "/radar 推送设置 免打扰 23:00-07:00",
            "/radar 推送设置 日报 09:00",
            "/radar 推送设置 临期 1天",
            "将时段、时间或天数改为“关闭”可停用对应选项。",
        ))


def event_key(row: RedeemCode | MaintenanceInfo, topic: Topic) -> str:
    base = f"{topic}:{row.game_id}:{item_region(row)}:"
    if topic == "maintenance":
        revision = ""
        if row.unresolved_delay:
            revision = ":delay"
        elif row.confirmed_revision and row.end_time:
            revision = f":{int(row.end_time.timestamp())}"
        return f"{base}{int(row.start_time.timestamp())}:{row.status}{revision}"
    issue = row.reissue_published_at or row.first_seen_at
    suffix = f":{int(row.expire_at.timestamp())}" if topic == "expiry" and row.expire_at else ""
    return f"{base}{row.code}:{int(issue.timestamp())}{suffix}"


class Pending(BaseModel):
    topic: Topic
    due: CNDateTime
    attempt: int = Field(ge=0, le=len(RETRY_DELAYS))
    compact: bool = False
    intro_sent: bool = False


class DeliveryReceipt(BaseModel):
    """Last host result per topic. Never store the message, exception or account here."""

    at: CNDateTime
    result: Literal["accepted", "refused", "unknown"]
    attempt: int = Field(default=0, ge=0, le=len(RETRY_DELAYS))

    def label(self, topic: Topic) -> str:
        topic_label = {
            "codes": "新码", "maintenance": "维护", "daily": "日报", "expiry": "临期",
        }[topic]
        outcome = {
            "accepted": "宿主返回成功", "refused": "明确拒收", "unknown": "结果未知",
        }[self.result]
        retry = f" · 第 {self.attempt} 次补发" if self.attempt else ""
        return f"最近{topic_label}推送 {self.at:%m-%d %H:%M:%S}{retry} · {outcome}"


class DeliveryState(BaseModel):
    prefs: Preferences = Field(default_factory=Preferences)
    pending: dict[str, Pending] = Field(default_factory=dict)
    next_digest: OptionalCNDateTime = None
    last_digest: str = ""
    reminders: dict[str, CNDateTime] = Field(default_factory=dict)
    receipts: dict[Topic, DeliveryReceipt] = Field(default_factory=dict)
    uncertain: int = 0
    exhausted: int = 0
    recovered: int = 0

    def configure(self, raw: str, now: datetime) -> None:
        prefs = self.prefs.changed(raw)
        if prefs.daily != self.prefs.daily:
            self.next_digest = next_daily(now, prefs.daily) if prefs.daily is not None else None
            self.last_digest = ""
            self.pending.pop("daily", None)
        if prefs.expiry_days != self.prefs.expiry_days:
            self.reminders.clear()
        self.prefs = prefs
        self.pending = {k: v for k, v in self.pending.items() if prefs.wants(v.topic)}

    def narrow(self, targets: Mapping[str, Sequence[str]]) -> None:
        def keep(key: str) -> bool:
            parts = key.split(":", 3)
            if len(parts) != 4:
                return False
            _, gid, region, _ = parts
            scopes = targets.get(gid, ())
            return region in scopes or (region in SUBREGIONS and "global" in scopes)

        self.pending = {k: v for k, v in self.pending.items() if k == "daily" or keep(k)}
        self.reminders = {k: v for k, v in self.reminders.items() if keep(k)}

    def defer(
        self, keys: list[str], topic: Topic, now: datetime, *, attempt: int,
        compact: bool = False, intro_sent: bool = False, paused: bool = False,
    ) -> None:
        if attempt > len(RETRY_DELAYS):
            self.exhausted += 1
            return
        if not self.prefs.wants(topic):
            return
        due = now + RETRY_DELAYS[attempt - 1] if attempt and not paused else now
        for key in keys:
            self.pending[key] = Pending(
                topic=topic, due=due, attempt=attempt, compact=compact, intro_sent=intro_sent,
            )
