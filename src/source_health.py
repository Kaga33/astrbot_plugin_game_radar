"""Small, plugin-local history of validated snapshots and direct collection outcomes."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, PrivateAttr

from .config import atomic_write_text
from .logger import logger
from .models import OptionalCNDateTime

_STATUS = {"+": "正常", "~": "部分", "-": "失败"}


class SourceStats(BaseModel):
    samples: str = Field(default="", pattern=r"^[+~-]{0,20}$")
    failures: int = Field(default=0, ge=0)
    checked: OptionalCNDateTime = None
    successful: OptionalCNDateTime = None
    published: OptionalCNDateTime = None

    def summary(self) -> str:
        if not self.samples or not self.checked:
            return "暂无记录"
        count, ok = len(self.samples), self.samples.count("+")
        text = (
            f"{_STATUS[self.samples[-1]]} {self.checked:%m-%d %H:%M}"
            f" · 成功 {ok}/{count} ({ok / count:.0%})"
        )
        if partial := self.samples.count("~"):
            text += f" · 部分 {partial}"
        if self.failures:
            text += f" · 连续失败 {self.failures}"
        if self.samples[-1] != "+" and self.successful:
            text += f" · 上次正常 {self.successful:%m-%d %H:%M}"
        if self.published:
            text += f" · 内容 {self.published:%m-%d %H:%M}"
        return text


class SourceHealth(BaseModel):
    # Keys are local slot numbers and installed adapter IDs. Do not store URLs,
    # validation errors, response text, group IDs or redemption codes here.
    feed: str
    stats: dict[str, SourceStats] = Field(default_factory=dict)
    selected: int | None = None
    last_supplement: OptionalCNDateTime = None
    supplement_result: Literal["未完成", "已完成", "失败"] = "未完成"
    _dirty: bool = PrivateAttr(default=False)

    @classmethod
    def load(cls, path: Path, feed: str) -> SourceHealth:
        try:
            info = cls.model_validate_json(path.read_bytes())
            if info.feed == feed:
                return info
        except (OSError, ValueError):
            pass
        return cls(feed=feed)

    def save(self, path: Path) -> None:
        if not self._dirty:
            return
        try:
            atomic_write_text(path, self.model_dump_json(indent=2) + "\n")
            self._dirty = False
        except OSError:
            logger.warning("来源统计未能保存，本次同步结果仍可使用。")

    def supplement(self, now: datetime, result: Literal["未完成", "已完成", "失败"]) -> None:
        self.last_supplement = now
        self.supplement_result = result
        self._dirty = True

    def record(
        self, key: str, now: datetime, *, success: bool, partial: bool = False,
        published: datetime | None = None,
    ) -> None:
        stats = self.stats.setdefault(key, SourceStats())
        mark = "-" if not success else "~" if partial else "+"
        stats.samples = (stats.samples + mark)[-20:]
        stats.checked = now
        stats.failures = 0 if success else stats.failures + 1
        if mark == "+":
            stats.successful = now
        if published is not None:
            stats.published = published
        self._dirty = True

    def report(self, labels: dict[str, str]) -> str:
        lines = ["来源健康 · 北京时间 · 各取最近 20 次实际检查"]
        # Only render known labels, including when the local file has been edited.
        for key, name in labels.items():
            if stats := self.stats.get(key):
                lines.append(f"{name} · {stats.summary()}")
        if len(lines) == 1:
            lines.append("暂无检查记录。下次同步后再查。")
        else:
            lines.append("成功按快照通过校验或直采无异常计算。部分成功单列，缓存命中不计。")
        return "\n".join(lines)
