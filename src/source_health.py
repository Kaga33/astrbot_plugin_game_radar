"""Small, plugin-local history of validated snapshots and direct collection outcomes."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, PrivateAttr

from .config import atomic_write_text
from .logger import logger
from .merger import ScrapeResult
from .models import OptionalCNDateTime
from .project_mirrors import ProjectMirrors
from .source_backoff import SourceBackoff

_STATUS = {"+": "正常", "~": "部分", "-": "失败"}
_INVENTORIES = {
    # Match a verified inventory or an explicit failure. A comparison,
    # a skipped fallback or a display link alone cannot signal success.
    "Gachage 国服": ("gachage.win", "cn", {"cn/Gachage"}),
    "Prydwen 国际服": ("www.prydwen.gg", "global", {"global/Prydwen", "prydwen_codes"}),
    "Pocket Tactics 国际服": (
        "www.pockettactics.com", "global", {"global/PocketTactics", "pockettactics_codes"},
    ),
    "NTEBuild 国际服": ("www.ntebuild.com", "global", {"ntebuild_codes"}),
    "Nikke.gg 国际服": ("nikke.gg", "global", {"global/Nikke.gg-codes"}),
    "Hayasa": ("nikke.hayasa.link", None, {"cn+global/Hayasa"}),
}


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
    mirrors: ProjectMirrors = Field(default_factory=ProjectMirrors)
    backoff: SourceBackoff = Field(default_factory=SourceBackoff)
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

    def limit_api(self, now: datetime) -> None:
        self.mirrors.limited = now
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

    def direct(self, gid: str, result: ScrapeResult, now: datetime) -> None:
        self.record(
            f"{gid}/codes", now, success=result.codes is not None,
            partial=bool(result.code_issues),
        )
        self.record(
            f"{gid}/maintenance", now, success=result.maintenance is not None,
            partial=bool(result.maintenance_issues),
        )
        checked = set()
        for url, server in result.authoritative_code_scopes or ():
            try:
                checked.add((urlsplit(url).hostname, server))
            except ValueError:
                continue
        for name, (host, region, failures) in _INVENTORIES.items():
            if self.backoff.inventory_skipped(gid, host):
                continue
            success = any(h == host and (not region or region == s) for h, s in checked)
            failed = not failures.isdisjoint(result.code_issues)
            if success or failed:
                self.record(f"{gid}/{name}", now, success=success, partial=failed)

    def report(self, labels: dict[str, str], *, game: str | None = None) -> str:
        lines = ["来源健康 · 北京时间 · 各取最近 20 次实际检查"]
        if game:
            labels.update({f"{game}/{name}": name for name in _INVENTORIES})
        # Only render known labels, including when the local file has been edited.
        for key, name in labels.items():
            if stats := self.stats.get(key):
                lines.append(f"{name} · {stats.summary()}")
        if len(lines) == 1:
            lines.append(
                "暂无该游戏的直采记录，远程快照不含各站检查结果。"
                if game else "暂无检查记录。下次同步后再查。"
            )
        else:
            lines.append("成功按快照通过校验或直采无异常计算。部分成功单列，缓存命中不计。")
            if not game:
                lines.append("用 /radar doctor 来源 星铁 查看单款游戏的直采清单。")
        return "\n".join(lines)
