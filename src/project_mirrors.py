"""Extra read-only paths for this repository's unsigned public data branch."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from datetime import datetime, timedelta

import httpx
from pydantic import BaseModel

from .models import OptionalCNDateTime
from .snapshots import KIND_LABELS, snapshot_kind

_REPO = "Kaga33/astrbot_plugin_game_radar"
_API = f"https://api.github.com/repos/{_REPO}"
_REF = f"{_API}/git/ref/heads/data"
_CDN = f"https://cdn.jsdelivr.net/gh/{_REPO}"


@dataclass(frozen=True)
class Backup:
    # Keep the original publisher identity for validation and disk recovery.
    original: str
    pinned: bool

    @property
    def label(self) -> str:
        host = "jsDelivr 指定提交" if self.pinned else "GitHub API"
        return f"{host} {KIND_LABELS[snapshot_kind(self.original)]}"

    def url(self, sha: str) -> str:
        filename = "latest_v2.json" if snapshot_kind(self.original) == "full" else "latest.json"
        if self.pinned:
            if not re.fullmatch("[a-f0-9]{40}", sha):
                raise ValueError("提交标识无效")
            return f"{_CDN}@{sha}/{filename}"
        return f"{_API}/contents/{filename}?ref=data"


async def fetch(client: httpx.AsyncClient, url: str) -> object:
    headers = {"Accept": "application/vnd.github.raw+json"} if "/contents/" in url else {}
    async with asyncio.timeout(2.5):
        response = await client.get(url, headers=headers, follow_redirects=False)
        response.raise_for_status()
        return response.json()


class ProjectMirrors(BaseModel):
    checked: OptionalCNDateTime = None
    limited: OptionalCNDateTime = None

    def available(self, now: datetime) -> bool:
        return not (
            self.limited and timedelta(0) <= now - self.limited < timedelta(hours=1)
        )

    def due(self, now: datetime) -> bool:
        return self.available(now) and not (
            self.checked and timedelta(0) <= now - self.checked < timedelta(minutes=10)
        )

    async def read(self, client: httpx.AsyncClient, url: str, now: datetime) -> object:
        try:
            return await fetch(client, url)
        except httpx.HTTPStatusError as exc:
            if url.startswith(_API) and exc.response.status_code in (403, 429):
                self.limited = now
            raise

    async def commit(self, client: httpx.AsyncClient, now: datetime) -> str:
        ref = await self.read(client, _REF, now)
        if not isinstance(ref, dict) or ref.get("ref") != "refs/heads/data":
            raise ValueError("数据分支引用无效")
        obj = ref.get("object")
        sha = obj.get("sha") if isinstance(obj, dict) and obj.get("type") == "commit" else None
        if not isinstance(sha, str) or not re.fullmatch("[a-f0-9]{40}", sha):
            raise ValueError("数据分支引用无效")
        return sha
