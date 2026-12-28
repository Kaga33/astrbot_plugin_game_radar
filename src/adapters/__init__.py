from __future__ import annotations

import importlib
import inspect
import pkgutil
from collections.abc import Iterator, Sequence

from .base import BaseGameAdapter


def _iter_subclasses(cls: type[BaseGameAdapter]) -> Iterator[type[BaseGameAdapter]]:
    for sub in cls.__subclasses__():
        yield sub
        yield from _iter_subclasses(sub)


def discover_adapters() -> list[type[BaseGameAdapter]]:
    """Auto-discover all concrete BaseGameAdapter subclasses in src.adapters."""
    for module_info in pkgutil.iter_modules(__path__):
        name = module_info.name
        if name == "base" or name.startswith("_"):
            continue
        importlib.import_module(f"{__name__}.{name}")

    adapters: list[type[BaseGameAdapter]] = []
    seen: set[type[BaseGameAdapter]] = set()
    prefix = f"{__name__}."
    for cls in _iter_subclasses(BaseGameAdapter):
        if cls in seen:
            continue
        seen.add(cls)
        if inspect.isabstract(cls):
            continue
        if not cls.__module__.startswith(prefix):
            continue
        if not getattr(cls, "game_id", None):
            continue
        adapters.append(cls)

    adapters.sort(key=lambda c: c.game_id)
    return adapters


def prepare_collection(instances: Sequence[BaseGameAdapter]) -> None:
    """Share public source state for this run only, including single-game CLI runs."""
    from ._gachafeed import share_feed
    from .hoyoverse_base import BaseHoyoverseAdapter, HoYoLabRequests

    share_feed(instances)
    queue = HoYoLabRequests(interval=0.5)
    for adapter in instances:
        if isinstance(adapter, BaseHoyoverseAdapter):
            adapter.hoyolab = queue
