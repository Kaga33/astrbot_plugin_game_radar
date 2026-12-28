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


def code_gap_notice(
    data: Any, game_id: str | None = None, server: str | None = None,
) -> str:
    """Scope a direct collection warning without modifying public rows or pure codes."""
    names = [
        f"{name} · {REGION_NAMES[region]}"
        for (gid, region), name in field_value(data, "_code_gaps", {}).items()
        if (not game_id or gid == game_id) and (not server or region == server)
    ]
    if not names:
        return ""
    scope = "、".join(names[:3])
    if len(names) > 3:
        scope += f"等 {len(names)} 个区服"
    return f"{scope} 的部分来源未核实，兑换码清单可能不全。"


def display_code_tags(data: Any, row: Any) -> list[str]:
    """A retained listing is historical evidence when its inventory did not refresh."""
    key = field_value(row, "game_id"), field_value(row, "server", "cn")
    incomplete = key in field_value(data, "_code_gaps", {})
    return [
        "待复核" if incomplete and tag == "在架" else tag
        for tag in field_value(row, "tags", ()) or ()
    ]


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
