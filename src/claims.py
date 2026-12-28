"""Private, local checkmarks. No game credentials, QQ numbers or message contents on disk."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path

from pydantic import TypeAdapter

from .config import atomic_write_text
from .models import RedeemCode
from .regions import item_region

_Records = dict[str, dict[str, int]]
_records = TypeAdapter(_Records)


def _key(*parts: str) -> str:
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


def issue_id(row: RedeemCode) -> str:
    """A verified reissue starts a new period. Reward and expiry edits do not."""
    issued = row.reissue_published_at or row.first_seen_at
    return _key(row.game_id, item_region(row), row.code, issued.isoformat())


class ClaimStore:
    def __init__(self, data_dir: Path):
        self.path = data_dir / "claims.json"
        self._data: _Records | None = None

    def _load(self) -> _Records:
        if self._data is None:
            try:
                self._data = _records.validate_json(self.path.read_bytes(), strict=True)
            except FileNotFoundError:
                self._data = {}
            except (OSError, ValueError) as exc:
                # Never replace unreadable personal data with an empty file.
                raise ValueError("已领记录暂不可读，请管理员检查插件数据目录。") from exc
        return self._data

    @staticmethod
    def owner(platform: str, account: str, actor: str) -> str:
        if not (actor.strip() and platform.strip() and account.strip()):
            raise ValueError("无法确认用户身份，未读取或修改任何个人记录。")
        return _key(platform, account, actor)

    def has(self, owner: str, row: RedeemCode) -> bool:
        return issue_id(row) in self._load().get(owner, {})

    def matching(self, owner: str, rows: Iterable[RedeemCode]) -> list[RedeemCode]:
        """Match only current snapshot issues. Never persist code strings for history."""
        entries = self._load().get(owner, {})
        if not entries:
            return []
        found = {key: row for row in rows if (key := issue_id(row)) in entries}
        # The file keeps insertion order, including checkmarks made in the same second.
        newest = sorted(reversed(entries), key=entries.__getitem__, reverse=True)
        return [found[key] for key in newest if key in found]

    def _write(self, owner: str, entries: dict[str, int]) -> None:
        data = self._load().copy()
        if entries:
            data[owner] = entries
        else:
            data.pop(owner, None)
        atomic_write_text(self.path, _records.dump_json(data).decode() + "\n")
        self._data = data

    def set(self, owner: str, row: RedeemCode, now: datetime, *, undo: bool) -> str:
        entries = self._load().get(owner, {}).copy()
        key = issue_id(row)
        if undo:
            if key not in entries:
                return "本期尚未标记，未做更改"
            entries.pop(key)
        elif key in entries:
            return "本期已标记，不重复记录"
        else:
            entries[key] = int(now.timestamp())
            if len(entries) > 500:
                entries.pop(min(entries, key=entries.get))
        self._write(owner, entries)
        return "已撤销本期标记" if undo else "已标记为已领，仅影响你的未领清单"

    def clear(self, owner: str) -> None:
        self._write(owner, {})
