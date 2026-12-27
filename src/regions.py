"""Presentation and subscription scopes. The public server field stays cn/global."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Any, Literal

Scope = Literal["cn", "global", "jp", "tw", "kr", "us", "asia"]
REGION_NAMES: dict[Scope, str] = {
    "cn": "国服", "global": "国际服", "jp": "日服", "tw": "台服",
    "kr": "韩服", "us": "美服", "asia": "亚服",
}
SUBREGIONS: tuple[Scope, ...] = ("jp", "tw", "kr", "us", "asia")
# Enable subscriptions only when an adapter provides specific regional evidence.
PRECISE_FEEDS: dict[str, tuple[Scope, ...]] = {"blue_archive": ("jp",)}


def field_value(item: Any, name: str, default: Any = None) -> Any:
    if isinstance(item, Mapping):
        return item.get(name, default)
    return getattr(item, name, default)


def labelled_region(title: str) -> Scope | None:
    for scope in SUBREGIONS:
        if title.startswith(f"[{REGION_NAMES[scope]}]"):
            return scope
    return None


def item_region(item: Any) -> Scope:
    """Only explicit labels count. Never infer applicability from language or time zone."""
    if field_value(item, "server", "cn") != "global":
        return "cn"
    title = field_value(item, "title", "") or ""
    if title:
        return labelled_region(title) or "global"
    channel = field_value(item, "channel")
    tags = field_value(item, "tags", ()) or ()
    for scope in SUBREGIONS:
        label = REGION_NAMES[scope]
        if label == channel or label in tags:
            return scope
    return "global"


def matches_region(item: Any, scope: str | None) -> bool:
    if scope is None:
        return True
    if scope in ("cn", "global"):
        return field_value(item, "server", "cn") == scope
    return item_region(item) == scope


def in_regions(item: Any, scopes: Collection[str]) -> bool:
    return any(matches_region(item, scope) for scope in scopes)


def excludes_region(current: str, removed: Collection[str]) -> bool:
    return current in removed or (current in SUBREGIONS and "global" in removed)
