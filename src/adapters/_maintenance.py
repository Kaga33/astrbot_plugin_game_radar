"""Shared guards for global maintenance notices parsed directly from English text."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from ..models import MaintenanceInfo
from ._web_utils import extract_en_compensation, parse_english_maintenance_range
from .base import compute_maintenance_status

_NO_OUTAGE = re.compile(
    r"\b(?:hot[ -]?fix|(?:without|no) (?:any )?(?:server )?(?:downtime|maintenance)|"
    r"(?:does|will) not (?:require|involve|perform|conduct) (?:any )?(?:server )?"
    r"(?:downtime|maintenance)|maintenance (?:has been |is )?cancel(?:led|ed))\b",
    re.I,
)


def build_english_maintenance(
    *,
    game_id: str,
    title: str,
    text: str,
    source_url: str,
    now: datetime,
    default_tz: timezone,
    default_hours: int,
    version: str | None = None,
    published: datetime | None = None,
    schedule: str | None = None,
    fallback_reward: str = "",
) -> MaintenanceInfo | None:
    """Keep event and banner periods out of patch-note downtime windows."""
    header = f"{title}\n{text[:600]}"
    if _NO_OUTAGE.search(header):
        return None
    # Long patch notes may put the named maintenance period below a banner recap.
    # A generic "Date" or "Time" field still needs an explicit maintenance heading.
    named_notice = bool(re.search(r"\bmaintenance\b", header, re.I))
    if schedule and not named_notice:
        return None
    start, end = parse_english_maintenance_range(
        schedule or text, published or now, default_tz=default_tz, require_context=not schedule,
        allow_date_label=named_notice,
    )
    if not start:
        return None
    estimated = end is None
    end = end or start + timedelta(hours=default_hours)
    if not timedelta(0) < end - start <= timedelta(days=1):
        return None
    return MaintenanceInfo(
        game_id=game_id,
        server="global",
        version=version,
        title=title,
        start_time=start,
        end_time=end,
        end_time_estimated=estimated,
        compensation=extract_en_compensation(text) or fallback_reward,
        status=compute_maintenance_status(now, start, end),
        source_url=source_url,
        updated_at=now,
    )
