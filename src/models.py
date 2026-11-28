from __future__ import annotations

import re
from datetime import datetime
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator

from .config import CN_TZ

_CODE_RE = re.compile(r"^[A-Z0-9]{4,32}$")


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


def _normalize_code(v: str) -> str:
    code = v.strip().upper()
    if not _CODE_RE.match(code):
        raise ValueError(f"Invalid redeem code format: {v!r}")
    return code


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class RedeemCode(StrictModel):
    code: str
    game_id: str
    server: Literal["cn", "global"] = "cn"
    rewards: str = ""
    source_title: str = ""
    source_url: str = ""
    expire_at: OptionalCNDateTime = None
    status: Literal["active", "expired"] = "active"
    first_seen_at: CNDateTime
    updated_at: CNDateTime

    @field_validator("code")
    @classmethod
    def validate_code(cls, v: str) -> str:
        return _normalize_code(v)


class MaintenanceInfo(StrictModel):
    game_id: str
    version: str | None = None
    title: str
    start_time: CNDateTime
    end_time: OptionalCNDateTime = None
    end_time_estimated: bool = False
    compensation: str = ""
    status: Literal["upcoming", "ongoing", "completed"]
    source_url: str = ""
    updated_at: CNDateTime


class GameData(StrictModel):
    name: str
    codes: list[RedeemCode] = Field(default_factory=list)
    maintenance: list[MaintenanceInfo] = Field(default_factory=list)


class RadarData(StrictModel):
    schema_version: int = 1
    generated_at: CNDateTime
    games: dict[str, GameData] = Field(default_factory=dict)


class ManualCode(StrictModel):
    code: str
    game_id: str
    server: Literal["cn", "global"] = "cn"
    rewards: str = ""
    source_title: str = "人工录入"
    source_url: str = ""
    expire_at: OptionalCNDateTime = None
    status: Literal["active", "expired"] | None = None
    first_seen_at: OptionalCNDateTime = None
    updated_at: OptionalCNDateTime = None

    @field_validator("code")
    @classmethod
    def validate_code(cls, v: str) -> str:
        return _normalize_code(v)


class ManualMaintenance(StrictModel):
    game_id: str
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

    @field_validator("suppress_codes")
    @classmethod
    def normalize_suppress(cls, v: list[str]) -> list[str]:
        return [item.strip().upper() for item in v if item and item.strip()]
