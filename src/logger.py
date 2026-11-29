from __future__ import annotations

import sys
from typing import Any

from .config import get_log_level, now_cn

_LEVELS: dict[str, int] = {
    "DEBUG": 10,
    "INFO": 20,
    "WARNING": 30,
    "WARN": 30,
    "ERROR": 40,
    "CRITICAL": 50,
}


class _StandaloneLogger:
    """Lightweight stderr logger used only in standalone CLI mode without AstrBot."""

    def _emit(self, level: str, msg: Any, *args: Any) -> None:
        threshold = _LEVELS.get(get_log_level(), 20)
        if _LEVELS.get(level, 20) < threshold:
            return
        text = str(msg)
        if args:
            try:
                text = text % args
            except (TypeError, ValueError):
                text = f"{text} {' '.join(map(str, args))}"
        ts = now_cn().strftime("%Y-%m-%d %H:%M:%S")
        sys.stderr.write(f"{ts} [{level}] game-pulse-radar: {text}\n")

    def debug(self, msg: Any, *args: Any, **kwargs: Any) -> None:
        self._emit("DEBUG", msg, *args)

    def info(self, msg: Any, *args: Any, **kwargs: Any) -> None:
        self._emit("INFO", msg, *args)

    def warning(self, msg: Any, *args: Any, **kwargs: Any) -> None:
        self._emit("WARNING", msg, *args)

    def error(self, msg: Any, *args: Any, **kwargs: Any) -> None:
        self._emit("ERROR", msg, *args)

    def critical(self, msg: Any, *args: Any, **kwargs: Any) -> None:
        self._emit("CRITICAL", msg, *args)

    def exception(self, msg: Any, *args: Any, **kwargs: Any) -> None:
        self._emit("ERROR", msg, *args)


logger: Any
try:
    from astrbot.api import logger
except ImportError:  # pragma: no cover - standalone CLI / GitHub Actions mode
    logger = _StandaloneLogger()
