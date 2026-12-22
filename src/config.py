from __future__ import annotations

import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"
LATEST_PATH = DATA_DIR / "latest.json"
LATEST_V2_PATH = DATA_DIR / "latest_v2.json"
MANUAL_PATH = DATA_DIR / "manual_override.json"
README_PATH = ROOT_DIR / "README.md"

CN_TZ = timezone(timedelta(hours=8))


def now_cn() -> datetime:
    """Return current Asia/Shanghai (+08:00) datetime without microseconds."""
    return datetime.now(CN_TZ).replace(microsecond=0)


def get_code_ttl_days() -> int:
    return int(os.getenv("CODE_TTL_DAYS", "").strip() or "14")


def get_expired_retention_days() -> int:
    return int(os.getenv("EXPIRED_RETENTION_DAYS", "").strip() or "30")


def get_default_maintenance_hours() -> float:
    return float(os.getenv("DEFAULT_MAINTENANCE_HOURS", "").strip() or "5")


def is_bilibili_enabled() -> bool:
    return os.getenv("ENABLE_BILIBILI", "false").strip().lower() in {"1", "true", "yes", "on"}


def get_log_level() -> str:
    return os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO"


def get_llm_vision_model() -> str:
    return os.getenv("LLM_VISION_MODEL", "").strip()


def atomic_write_text(path: Path, content: str) -> None:
    """Atomically write UTF-8/LF text to path via a same-directory temp file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise
