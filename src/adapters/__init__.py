from __future__ import annotations

import importlib
import inspect
import pkgutil

from .base import BaseGameAdapter


def discover_adapters() -> list[type[BaseGameAdapter]]:
    """Auto-discover all concrete BaseGameAdapter subclasses in src.adapters."""
    for module_info in pkgutil.iter_modules(__path__):
        name = module_info.name
        if name == "base" or name.startswith("_"):
            continue
        importlib.import_module(f"{__name__}.{name}")

    adapters: list[type[BaseGameAdapter]] = []
    prefix = f"{__name__}."
    for cls in BaseGameAdapter.__subclasses__():
        if inspect.isabstract(cls):
            continue
        if not cls.__module__.startswith(prefix):
            continue
        if not getattr(cls, "game_id", None):
            continue
        adapters.append(cls)

    adapters.sort(key=lambda c: c.game_id)
    return adapters
