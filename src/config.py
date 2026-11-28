from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"
LATEST_PATH = DATA_DIR / "latest.json"
MANUAL_PATH = DATA_DIR / "manual_override.json"
README_PATH = ROOT_DIR / "README.md"

CN_TZ = timezone(timedelta(hours=8))


def now_cn() -> datetime:
    """Return current Asia/Shanghai (+08:00) datetime without microseconds."""
    return datetime.now(CN_TZ).replace(microsecond=0)


def get_code_ttl_days() -> int:
    return int(os.getenv("CODE_TTL_DAYS", "14"))


def get_expired_retention_days() -> int:
    return int(os.getenv("EXPIRED_RETENTION_DAYS", "30"))


def get_default_maintenance_hours() -> float:
    return float(os.getenv("DEFAULT_MAINTENANCE_HOURS", "5"))


def is_bilibili_enabled() -> bool:
    return os.getenv("ENABLE_BILIBILI", "false").strip().lower() in {"1", "true", "yes", "on"}


def get_log_level() -> str:
    return os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO"
