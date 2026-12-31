from __future__ import annotations

import re
from datetime import datetime
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, PrivateAttr, field_validator

from .config import CN_TZ
from .regions import code_gap_notice, labelled_region

_ASCII_CODE_RE = re.compile(r"^[A-Z0-9]{4,32}$")
_CJK_CODE_RE = re.compile(r"^[\u4e00-\u9fffA-Z0-9]{2,32}$")
_HAS_CJK_RE = re.compile(r"[\u4e00-\u9fff]")

ServerRegion = Literal["cn", "global"]
ALL_SERVERS: tuple[ServerRegion, ...] = ("cn", "global")
EXPIRY_CONFLICT = "期限待核实"


def _normalize_tags(values: list[str]) -> list[str]:
    seen: set[str] = set()
    normalized: list[str] = []
    for item in values:
        cleaned = item.strip()
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        normalized.append(cleaned)
    return normalized


def normalize_cn_datetime(value: datetime) -> datetime:
    """Normalize datetime to +08:00 without microseconds."""
    if value.tzinfo is None:
        return value.replace(tzinfo=CN_TZ, microsecond=0)
    return value.astimezone(CN_TZ).replace(microsecond=0)


def normalize_optional_cn_datetime(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return normalize_cn_datetime(value)


CNDateTime = Annotated[datetime, AfterValidator(normalize_cn_datetime)]
OptionalCNDateTime = Annotated[datetime | None, AfterValidator(normalize_optional_cn_datetime)]


def is_legacy_ascii_code(value: str) -> bool:
    """Return True iff code conforms to the legacy strict ASCII ^[A-Z0-9]{4,32}$ rule."""
    return bool(_ASCII_CODE_RE.fullmatch(value.strip().upper()))


def is_valid_redeem_code(value: str) -> bool:
    """Return True iff value is accepted by RedeemCode / ManualCode validation."""
    code = value.strip().upper()
    if _ASCII_CODE_RE.match(code):
        return True
    return bool(_HAS_CJK_RE.search(code) and _CJK_CODE_RE.match(code))


def _normalize_code(v: str) -> str:
    code = v.strip().upper()
    if _ASCII_CODE_RE.match(code):
        return code
    if _HAS_CJK_RE.search(code) and _CJK_CODE_RE.match(code):
        return code
    raise ValueError(f"Invalid redeem code format: {v!r}")


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class RedeemCode(StrictModel):
    code: str
    game_id: str
    server: ServerRegion = "cn"
    channel: str = ""
    tags: list[str] = Field(default_factory=list)
    rewards: str = ""
    source_title: str = ""
    source_url: str = ""
    expire_at: OptionalCNDateTime = None
    status: Literal["active", "expired"] = "active"
    first_seen_at: CNDateTime
    updated_at: CNDateTime
    # Only the plugin can attach a prior local identity. The public first-seen
    # timestamp remains authoritative for freshness, retention and display.
    _local_issue_at: datetime | None = PrivateAttr(default=None)

    @property
    def issue_started_at(self) -> datetime:
        return self._local_issue_at or self.reissue_published_at or self.first_seen_at

    @field_validator("code")
    @classmethod
    def validate_code(cls, v: str) -> str:
        return _normalize_code(v)

    @field_validator("tags")
    @classmethod
    def validate_tags(cls, v: list[str]) -> list[str]:
        return _normalize_tags(v)

    @property
    def reissue_published_at(self) -> datetime | None:
        """Read the publisher's date without adding fields to the strict v1 schema."""
        if self.expire_at is None or not self.source_url.startswith("https://"):
            return None
        for tag in self.tags:
            if tag.startswith("官方重发 "):
                try:
                    posted = datetime.strptime(tag, "官方重发 %Y-%m-%d %H:%M:%S")
                    posted = posted.replace(tzinfo=CN_TZ)
                except ValueError:
                    continue
                if posted <= self.first_seen_at < self.expire_at:
                    return posted
        return None


def maintenance_region_key(server: ServerRegion, title: str) -> str:
    """Keep explicitly labelled windows distinct within the global bucket."""
    if server == "global" and (region := labelled_region(title)):
        return f"global:{region}"
    return server


class MaintenanceInfo(StrictModel):
    game_id: str
    server: ServerRegion = "cn"
    version: str | None = None
    title: str
    start_time: CNDateTime
    end_time: OptionalCNDateTime = None
    end_time_estimated: bool = False
    compensation: str = ""
    status: Literal["upcoming", "ongoing", "completed"]
    source_url: str = ""
    updated_at: CNDateTime

    @property
    def region_key(self) -> str:
        return maintenance_region_key(self.server, self.title)

    @property
    def unresolved_delay(self) -> bool:
        """A withdrawn end time uses existing nullable fields in both snapshot formats."""
        return (
            self.end_time is None
            and self.end_time_estimated
            and any(word in self.title for word in ("延迟", "延期", "延长"))
        )

    @property
    def confirmed_revision(self) -> bool:
        return (
            self.end_time is not None
            and not self.end_time_estimated
            and any(word in self.title for word in (
                "维护结束", "开服时间更新", "维护完成",
                "维护延长通知", "维护延长公告", "维护延期通知", "维护延期公告",
            ))
        )


class GameData(StrictModel):
    name: str
    codes: list[RedeemCode] = Field(default_factory=list)
    maintenance: list[MaintenanceInfo] = Field(default_factory=list)


class RadarData(StrictModel):
    schema_version: int = 1
    generated_at: CNDateTime
    games: dict[str, GameData] = Field(default_factory=dict)
    # Presentation only. Strict snapshots and local cache files keep exactly three fields.
    _snapshot_notice: str = PrivateAttr(default="")
    _code_gaps: dict[tuple[str, ServerRegion], str] = PrivateAttr(default_factory=dict)
    _published_at: datetime | None = PrivateAttr(default=None)

    def code_notice(self, game_id: str | None = None, server: str | None = None) -> str:
        gap = code_gap_notice(self, game_id, server)
        return "。".join(part for part in (self._snapshot_notice, gap) if part)

    @property
    def content_time(self) -> datetime:
        return self._published_at or self.generated_at


def filter_legacy_compatible_data(data: RadarData) -> RadarData:
    """Return a RadarData copy containing only legacy ASCII ^[A-Z0-9]{4,32}$ redeem codes."""
    filtered_games: dict[str, GameData] = {}
    for gid, gdata in data.games.items():
        filtered_games[gid] = GameData(
            name=gdata.name,
            codes=[c for c in gdata.codes if is_legacy_ascii_code(c.code)],
            maintenance=list(gdata.maintenance),
        )
    return RadarData(
        schema_version=data.schema_version,
        generated_at=data.generated_at,
        games=filtered_games,
    )


class ManualCode(StrictModel):
    code: str
    game_id: str
    server: ServerRegion = "cn"
    channel: str = ""
    tags: list[str] = Field(default_factory=list)
    rewards: str = ""
    source_title: str = "人工录入"
    source_url: str = ""
    expire_at: OptionalCNDateTime = None
    status: Literal["active", "expired"] | None = None
    only_if_present: bool = False
    first_seen_at: OptionalCNDateTime = None
    updated_at: OptionalCNDateTime = None

    @field_validator("code")
    @classmethod
    def validate_code(cls, v: str) -> str:
        return _normalize_code(v)

    @field_validator("tags")
    @classmethod
    def validate_tags(cls, v: list[str]) -> list[str]:
        return _normalize_tags(v)


class ManualMaintenance(StrictModel):
    game_id: str
    server: ServerRegion = "cn"
    version: str | None = None
    title: str
    start_time: CNDateTime
    end_time: OptionalCNDateTime = None
    end_time_estimated: bool | None = None
    compensation: str = ""
    status: Literal["upcoming", "ongoing", "completed"] | None = None
    source_url: str = ""
    updated_at: OptionalCNDateTime = None


class ManualOverride(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    codes: list[ManualCode] = Field(default_factory=list)
    maintenance: list[ManualMaintenance] = Field(default_factory=list)
    suppress_codes: list[str] = Field(default_factory=list)
    # Conflicting sources: withhold only undated entries, never invent an expiry.
    hold_undated: list[str] = Field(default_factory=list)

    @field_validator("suppress_codes", "hold_undated")
    @classmethod
    def normalize_suppress(cls, v: list[str]) -> list[str]:
        return [item.strip().upper() for item in v if item and item.strip()]
