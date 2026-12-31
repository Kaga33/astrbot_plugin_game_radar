from __future__ import annotations

import re
import unicodedata
from abc import ABC, abstractmethod
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import ClassVar, Literal

import httpx

from ..code_ranking import is_valid_active_code
from ..config import get_code_ttl_days, get_default_maintenance_hours
from ..extractors import (
    extract_code_expire_at,
    extract_codes,
    extract_compensation,
    extract_duration_hours,
    extract_time_range,
    extract_version,
)
from ..llm_parser import LLMAnnouncement, LLMParser
from ..logger import logger
from ..models import MaintenanceInfo, RedeemCode, ServerRegion, normalize_cn_datetime
from ._gachafeed import FeedBatch

_OLD_ISSUE = re.compile(
    r"上期|往期|历史|上次|上一期|已(?:经)?(?:过期|失效|作废|结束)|\b(?:old|expired|previous)\b",
    re.I,
)
_ISSUE_DEADLINE = re.compile(
    r"[ \t]*(?:\([^()\n]{0,100}\)|:[ \t]*[\u4e00-\u9fff]{1,16}[ \t]*[×*x][ \t]*\d{1,8})?"
    r"[\s。:、,，;!*】」]*"
    r"(?:(?:本次|本期|以上|上述|该|此)?(?:兑换码|礼包码|激活码|福利码|直播码))?"
    r"\s*(?:有效期|兑换期限|截止|截至|(?:将)?于(?=\s*\d)|valid until|expires?\b)", re.I,
)


def _has_own_deadline(
    text: str, ref: datetime, code: str, others: set[str], expiry: datetime, structured: bool,
) -> bool:
    """Require stronger attribution for lifting a correction than for everyday parsing."""
    normalized = unicodedata.normalize("NFKC", text).upper()
    lines = [s.strip() for s in normalized.splitlines() if s.strip()]
    chars = "A-Z0-9" if code.isascii() else r"A-Z0-9\u4e00-\u9fff"
    token = re.compile(rf"(?<![{chars}]){re.escape(code)}(?![{chars}])")
    for i, line in enumerate(lines):
        match = token.search(line)
        if not match or _OLD_ISSUE.search(line):
            continue
        if i and _OLD_ISSUE.search(lines[i - 1]) and not re.search(
            r"本期|本次|新(?:的)?兑换码", line
        ):
            continue
        if structured:
            return True
        # Only accept a redemption deadline directly after this code and optional
        # reward. Do not borrow a neighbouring code, mail or event's deadline.
        tail = line[match.end():]
        if i + 1 < len(lines) and not _ISSUE_DEADLINE.match(tail):
            tail += "\n" + lines[i + 1]
        if (
            not _ISSUE_DEADLINE.match(tail) or _OLD_ISSUE.search(tail)
            or any(other in tail for other in others)
        ):
            continue
        if extract_code_expire_at(code + tail, ref, code=code, require_code_context=True) == expiry:
            return True
    return False


def compute_maintenance_status(
    now: datetime,
    start_time: datetime,
    end_time: datetime,
) -> Literal["upcoming", "ongoing", "completed"]:
    if now < start_time:
        return "upcoming"
    if now < end_time:
        return "ongoing"
    return "completed"


@dataclass(frozen=True)
class MaintenanceWithdrawal:
    """A verified edit of one announcement. A missing post is never a withdrawal."""

    server: ServerRegion
    source_url: str
    published_at: datetime
    observed_at: datetime
    start_time: datetime | None = None
    day_start: datetime | None = None

    def matches_start(self, start: datetime) -> bool:
        if self.start_time is not None and start != self.start_time:
            return False
        if self.day_start is None:
            return True
        return self.day_start <= start < self.day_start + timedelta(days=1)

    def target(self, rows: Iterable[MaintenanceInfo]) -> MaintenanceInfo | None:
        # An undated cancellation cannot disambiguate multiple live windows.
        candidates = [
            row for row in rows
            if row.server == self.server and row.source_url == self.source_url
            and self.matches_start(row.start_time)
            and row.status != "completed"
            and (row.end_time is None or row.end_time > self.observed_at)
        ]
        if len(candidates) != 1:
            return None
        row = candidates[0]
        if row.unresolved_delay or row.updated_at > self.observed_at:
            return None
        return row


@dataclass
class PreviewCutoff:
    """A publisher's deadline, even when no rewards could be collected this run."""

    version: str
    deadline: datetime
    # A mirror can explicitly redate cached codes without listing any at this cutoff.
    other_deadlines: set[str] = field(default_factory=set)


class BaseGameAdapter(ABC):
    """Base class for game-specific adapters."""

    game_id: ClassVar[str]
    display_name: ClassVar[str]
    aliases: ClassVar[tuple[str, ...]] = ()
    supported_servers: ClassVar[tuple[ServerRegion, ...]] = ("cn", "global")
    icon_filename: ClassVar[str] = ""
    authoritative_code_sources: ClassVar[tuple[str, ...]] = ()
    # For these mirrors updated_at records feed generation, not request time.
    mirrored_maintenance_sources: ClassVar[tuple[str, ...]] = ()
    # Exact fallback URLs that can fill gaps without replacing a dated primary record.
    dated_fallback_sources: ClassVar[tuple[str, ...]] = ()

    @classmethod
    def keep_primary_deadline(cls, previous: RedeemCode, incoming: RedeemCode) -> bool:
        """Whether a weaker source must defer to a known, dated record for this code."""
        return False

    @classmethod
    def is_primary_preview(cls, row: RedeemCode) -> bool:
        """Whether a first-party record reserves this preview's redemption window."""
        return False

    @classmethod
    def preview_version(cls, row: RedeemCode) -> str | None:
        """Identify a program that accepts version-specific deadline corrections."""
        return None

    @classmethod
    def is_community_preview(cls, row: RedeemCode, deadline: datetime) -> bool:
        """Identify a fallback for a specific official reveal, including a cached row."""
        return False

    def __init__(
        self,
        client: httpx.AsyncClient,
        llm: LLMParser | None,
        now: datetime,
    ) -> None:
        self.feed_batch: FeedBatch | None = None
        self.client = client
        self.llm = llm
        self.now = now
        self._llm_cache: dict[str, LLMAnnouncement | None] = {}
        self._succeeded_authoritative_code_scopes: set[tuple[str, ServerRegion]] = set()
        self.listed_codes: set[tuple[str, ServerRegion, str]] = set()
        # Retain the entire dated post before another source wins display deduplication.
        self.official_issues: list[tuple[RedeemCode, datetime]] = []
        self.agreed_deadlines: set[tuple[str, ServerRegion, datetime]] = set()
        self.expired_code_keys: set[tuple[str, ServerRegion]] = set()
        self.hold_undated_keys: set[tuple[str, ServerRegion]] = set()
        self.corroborated_keys: set[tuple[str, ServerRegion]] = set()
        self.official_preview_deadline: datetime | None = None
        self.preview_cutoff: PreviewCutoff | None = None
        self.cancelled_posts: dict[str, MaintenanceWithdrawal] = {}
        self.source_issues: set[str] = set()

    def note_issue(self, scope: str) -> None:
        """Report partial failures without treating an empty valid result as an error."""
        self.source_issues.add(scope)

    def reset_authoritative_code_scopes(self) -> None:
        """Clear runtime tracking of authoritative (source_prefix, server) scopes."""
        self._succeeded_authoritative_code_scopes.clear()
        self.listed_codes.clear()
        self.official_issues.clear()
        self.agreed_deadlines.clear()
        self.expired_code_keys.clear()
        self.hold_undated_keys.clear()
        self.corroborated_keys.clear()
        self.official_preview_deadline = None
        self.preview_cutoff = None

    def cross_check_listing(
        self, source: str, server: ServerRegion, active: Iterable[str], expired: set[str],
    ) -> None:
        """Compare an independent panel without importing its rows or claiming coverage."""
        self.hold_undated_keys.update((code, server) for code in expired)
        confirmed = set(active) - expired
        self.corroborated_keys.update(
            (code, region) for code, region, url in self.listed_codes
            if region == server and url == source and code in confirmed
        )

    def record_expired(self, codes: Iterable[str], server: ServerRegion) -> None:
        """Keep explicit archive evidence separate from absence in a listing."""
        self.expired_code_keys.update((code.strip().upper(), server) for code in codes)

    def fill_code_deadline(self, original: RedeemCode, evidence: RedeemCode) -> RedeemCode:
        """Keep the original post and fill a missing deadline for the same regional code."""
        if (
            original.expire_at is not None or evidence.expire_at is None
            or (original.game_id, original.server, original.code)
            != (evidence.game_id, evidence.server, evidence.code)
        ):
            return original
        tags = original.tags
        if evidence.expire_at > self.now and is_valid_active_code(evidence):
            tags = [tag for tag in tags if "往期" not in tag]
        return original.model_copy(update={
            "expire_at": evidence.expire_at, "status": evidence.status, "tags": tags,
        })

    def mark_authoritative_code_scope(
        self, source_prefix: str, *servers: ServerRegion, codes: Iterable[RedeemCode] = ()
    ) -> None:
        """Record that an authoritative code source succeeded for the given server(s)."""
        if not source_prefix:
            return
        for srv in servers:
            self._succeeded_authoritative_code_scopes.add((source_prefix, srv))
        # Retain positive evidence before deduplication selects one display URL.
        for item in codes:
            if (
                item.server in servers and item.source_url.startswith(source_prefix)
                and is_valid_active_code(item)
            ):
                self.listed_codes.add((item.code, item.server, item.source_url))

    def get_succeeded_authoritative_code_scopes(
        self,
    ) -> frozenset[tuple[str, ServerRegion]]:
        """Return runtime authoritative (source_prefix, server) scopes that succeeded."""
        return frozenset(self._succeeded_authoritative_code_scopes)

    @abstractmethod
    async def fetch_codes(self) -> list[RedeemCode]:
        """Fetch redeem codes for this game."""

    @abstractmethod
    async def fetch_maintenance(self) -> list[MaintenanceInfo]:
        """Fetch version maintenance announcements for this game."""

    async def _parse_with_llm(self, text: str) -> LLMAnnouncement | None:
        if self.llm is None or not text.strip():
            return None
        key = text[:4000]
        if key not in self._llm_cache:
            self._llm_cache[key] = await self.llm.parse(self.client, text, self.now)
        return self._llm_cache[key]

    async def build_maintenance_from_text(
        self,
        *,
        title: str,
        text: str,
        source_url: str,
        server: ServerRegion = "cn",
        version_hint: str | None = None,
    ) -> MaintenanceInfo | None:
        """Extract MaintenanceInfo using regex first, supplemented by optional LLM."""
        no_outage = r"(?:不|无须|无需|無須|無需|不需要)\s*停(?:服|机|機)|(?:热|熱)更新"
        if not text.strip() or re.search(no_outage, title):
            return None
        if re.search(no_outage, text[:600]) and not re.search(
            r"停[服机機](?:维护|更新|維護)|闪断更新", re.sub(no_outage, "", text[:600])
        ):
            return None
        start, end = extract_time_range(text, self.now)
        duration = extract_duration_hours(text)
        version = version_hint or extract_version(title) or extract_version(text)
        compensation = extract_compensation(text)

        if self.llm is not None and (
            start is None or end is None or not compensation or version is None
        ):
            llm_res = await self._parse_with_llm(f"{title}\n{text}")
            if llm_res is not None:
                if start is None and llm_res.start_time is not None:
                    start = llm_res.start_time
                if end is None and llm_res.end_time is not None:
                    end = llm_res.end_time
                if duration is None and llm_res.duration_hours is not None:
                    duration = llm_res.duration_hours
                if not compensation and llm_res.compensation:
                    compensation = llm_res.compensation
                if version is None and llm_res.version:
                    version = llm_res.version

        if start is None:
            return None

        end_estimated = False
        if end is None:
            if duration is not None:
                if not 0 < duration <= 24:
                    return None
                end = start + timedelta(hours=duration)
            else:
                end = start + timedelta(hours=get_default_maintenance_hours())
                end_estimated = True

        if not timedelta(0) < end - start <= timedelta(days=1):
            return None

        status = compute_maintenance_status(self.now, start, end)
        return MaintenanceInfo(
            game_id=self.game_id,
            server=server,
            version=version,
            title=title,
            start_time=start,
            end_time=end,
            end_time_estimated=end_estimated,
            compensation=compensation,
            status=status,
            source_url=source_url,
            updated_at=self.now,
        )

    async def build_codes_from_text(
        self,
        *,
        title: str,
        text: str,
        source_url: str,
        server: ServerRegion = "cn",
        channel: str = "",
        tags: Sequence[str] = (),
        extra_expiry_texts: Sequence[str] = (),
        structured_codes: Sequence[tuple[str, str, datetime | None]] | None = None,
        published_at: datetime | None = None,
        official_post: bool = False,
    ) -> list[RedeemCode]:
        """Extract RedeemCode entries and run the 4-layer expiry confirmation chain."""
        items: list[tuple[str, str, datetime | None]] = []
        if structured_codes is not None:
            items = list(structured_codes)
        else:
            for code, reward in extract_codes(text):
                items.append((code, reward or "", None))

        if not items:
            return []

        llm_res: LLMAnnouncement | None = None
        llm_checked = False
        date_ref = published_at or self.now

        results: list[RedeemCode] = []
        post_codes = {raw.strip().upper() for raw, _, _ in items if raw.strip()}
        for raw_code, reward, api_expiry in items:
            code = raw_code.strip().upper()
            if not code:
                continue

            # Layer 1 -> Layer 2 (primary text, per-code proximity) -> Layer 3 (related posts)
            expire_at = api_expiry
            if expire_at is None and text:
                expire_at = extract_code_expire_at(
                    text,
                    date_ref,
                    code=code,
                    require_code_context=False,
                )

            # Only dated first-party posts can establish a *new issue* after a manual
            # correction. Do not promote related posts, inferred dates or LLM answers.
            own_deadline = (
                official_post and published_at is not None and expire_at is not None
                and published_at <= self.now < expire_at and source_url.startswith("https://")
                and not _OLD_ISSUE.search(title)
                and _has_own_deadline(
                    text, date_ref, code, post_codes - {code}, expire_at, api_expiry is not None,
                )
            )

            if expire_at is None and extra_expiry_texts:
                # 3a: prefer related posts that explicitly mention this code
                for extra in extra_expiry_texts:
                    if re.search(rf"(?<![A-Z0-9]){re.escape(code)}(?![A-Z0-9])", extra.upper()):
                        expire_at = extract_code_expire_at(
                            extra,
                            date_ref,
                            code=code,
                            require_code_context=False,
                        )
                        if expire_at is not None:
                            break
                # 3b: fallback to related posts with explicit redeem-code/livestream context
                # Guard against stale historical dates (e.g. typo years from unrelated posts)
                if expire_at is None:
                    stale_cutoff = self.now - timedelta(days=60)
                    for extra in extra_expiry_texts:
                        cand = extract_code_expire_at(
                            extra,
                            date_ref,
                            code=None,
                            require_code_context=True,
                        )
                        if cand is not None and cand >= stale_cutoff:
                            expire_at = cand
                            break

            final_reward = reward

            # Layer 4: optional LLM fallback
            if (expire_at is None or not final_reward) and self.llm is not None:
                if not llm_checked:
                    combined = "\n\n".join([f"{title}\n{text}", *extra_expiry_texts])
                    llm_res = await self._parse_with_llm(combined)
                    llm_checked = True
                if llm_res is not None:
                    for llm_item in llm_res.codes:
                        if llm_item.code == code:
                            if expire_at is None and llm_item.expire_at is not None:
                                expire_at = llm_item.expire_at
                            if not final_reward and llm_item.rewards:
                                final_reward = llm_item.rewards
                            break

            code_tags = list(tags)
            if expire_at is None:
                if published_at and self.now - published_at > timedelta(days=get_code_ttl_days()):
                    # An old announcement is not fresh evidence on a cold start.
                    code_tags.append("往期")
                logger.debug(
                    "%s (%s): no expiry found (checked: api, regex, related posts, llm=%s)",
                    code,
                    self.game_id,
                    "on" if self.llm is not None else "off",
                )

            status: Literal["active", "expired"] = (
                "expired" if (expire_at is not None and self.now >= expire_at) else "active"
            )
            results.append(
                RedeemCode(
                    code=code,
                    game_id=self.game_id,
                    server=server,
                    channel=channel,
                    tags=code_tags,
                    rewards=final_reward,
                    source_title=title,
                    source_url=source_url,
                    expire_at=expire_at,
                    status=status,
                    first_seen_at=self.now,
                    updated_at=self.now,
                )
            )
            if own_deadline and published_at is not None:
                self.official_issues.append((results[-1], normalize_cn_datetime(published_at)))
        return results
