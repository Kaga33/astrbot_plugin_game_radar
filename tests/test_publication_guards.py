"""Offline guards for publication, isolated CLI use and packaging."""
import re
import tomllib
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import respx

from src import config
from src import main as cli
from src import render_readme as dashboard
from src.adapters.base import BaseGameAdapter
from src.merger import load_history
from src.models import RedeemCode

NOW = datetime(2026, 12, 20, 12, tzinfo=config.CN_TZ)


class _Game(BaseGameAdapter):
    game_id = "guard"
    display_name = "演示"

    async def fetch_codes(self):
        return [
            RedeemCode(
                game_id=self.game_id, code=code, first_seen_at=NOW, updated_at=NOW,
                source_title="[Notice]\r<测试>|", source_url="https://example.org/a (b)",
            ) for code in ("真实格式", "VALID01")
        ]

    async def fetch_maintenance(self):
        return []


class _Failed(_Game):
    game_id = "down"

    async def fetch_codes(self):
        raise RuntimeError("unavailable")

    async def fetch_maintenance(self):
        raise RuntimeError("unavailable")


@pytest.fixture
def local(tmp_path, monkeypatch):
    for module in (cli, dashboard):
        monkeypatch.setattr(module, "LATEST_PATH", tmp_path / "latest.json")
        monkeypatch.setattr(module, "README_PATH", tmp_path / "README.md")
        monkeypatch.setattr(module, "MANUAL_PATH", tmp_path / "manual.json")
    monkeypatch.setattr(cli, "now_cn", lambda: NOW)
    monkeypatch.setattr(cli, "load_dotenv", lambda: None)
    monkeypatch.setattr(cli.LLMParser, "from_env", lambda: None)
    monkeypatch.setattr(cli, "discover_adapters", lambda: [_Game, _Failed])
    cli.README_PATH.write_text("KEEP", encoding="utf-8")
    return tmp_path


def test_reject_collisions_and_no_changes_on_total_failure(local):
    v2 = local / "latest_v2.json"
    assert cli.main(["--out", str(v2)]) == 2
    assert cli.main(["--full-out", str(cli.LATEST_PATH)]) == 2
    assert cli.main(["--readme-out", str(v2)]) == 2
    assert cli.main(["--readme-out", str(cli.README_PATH)]) == 2
    assert cli.main(["--out", str(cli.MANUAL_PATH)]) == 2
    assert cli.main(["--only", "unknown"]) == 2
    assert cli.main(["--only", "down"]) == 1
    assert cli.main(["--dry-run", "--only", "guard"]) == 0
    assert list(local.iterdir()) == [cli.README_PATH]
    assert cli.main([]) == 0
    before = {p: p.read_bytes() for p in local.iterdir()}
    assert cli.main(["--only", "down"]) == 1
    assert before == {p: p.read_bytes() for p in local.iterdir()}


def test_cli_dashboard_stays_separate_and_prefers_full_snapshot(local):
    assert cli.main(["--only", "guard"]) == 0
    assert [c.code for c in load_history(cli.LATEST_PATH).games["guard"].codes] == ["VALID01"]
    assert dashboard.main([]) == 0
    assert cli.README_PATH.read_text(encoding="utf-8") == "KEEP"
    assert dashboard.main(["--readme-out", str(cli.LATEST_PATH)]) == 2
    out = local / "board.md"
    args = ["--readme-out", str(out)]
    assert dashboard.main(args) == 0
    text = out.read_text(encoding="utf-8")
    assert "真实格式" in text and "VALID01" in text
    assert "latest_v2.json" in text and "latest.json" in text
    assert r"\[Notice\] &lt;测试&gt;\|" in text and "/a%20%28b%29" in text
    (local / "latest_v2.json").write_text("{}", encoding="utf-8")
    assert dashboard.main(args) == 0
    assert "真实格式" not in out.read_text(encoding="utf-8")
    assert "VALID01" in out.read_text(encoding="utf-8")


def test_maintenance_cache_is_private_and_never_collides_with_public_outputs(local):
    state = local / ".latest_v2.json.maintenance.json"
    state.write_bytes(b'{"unrecognized":"keep"}')
    assert cli.main(["--out", str(state)]) == 2
    assert cli.main(["--readme-out", str(state)]) == 2
    assert cli.main(["--only", "guard"]) == 0
    assert state.read_bytes() == b'{"unrecognized":"keep"}'
    for name in ("latest.json", "latest_v2.json"):
        data = load_history(local / name)
        assert data and data.games["guard"].codes
        assert b"unrecognized" not in (local / name).read_bytes()


def test_source_cooldown_survives_separate_runs_without_publishing_it(local, monkeypatch):
    state = local / ".latest_v2.json.backoff.json"
    url = "https://www.pockettactics.com/nikke/codes?private=secret"

    class Limited(_Game):
        async def fetch_codes(self):
            (await self.client.get(url)).raise_for_status()
            return await super().fetch_codes()

    monkeypatch.setattr(cli, "discover_adapters", lambda: [Limited])
    assert cli.main(["--out", str(state)]) == 2
    assert cli.main(["--readme-out", str(state)]) == 2
    with respx.mock() as mock:
        route = mock.get(url).respond(403)
        assert cli.main(["--dry-run"]) == 0 and not state.exists()
        assert cli.main([]) == 0 and route.call_count == 2
        first = state.read_bytes()
        assert b"Pocket Tactics" in first and b"secret" not in first
        assert b"Pocket Tactics" not in cli.LATEST_PATH.read_bytes()
        assert b"Pocket Tactics" not in (local / "latest_v2.json").read_bytes()
        monkeypatch.setattr(cli, "now_cn", lambda: NOW + timedelta(minutes=20))
        assert cli.main([]) == 0 and route.call_count == 2
        assert state.read_bytes() == first
        monkeypatch.setattr(cli, "now_cn", lambda: NOW + timedelta(minutes=40))
        route.respond(200)
        assert cli.main(["--dry-run"]) == 0 and state.read_bytes() == first
        assert cli.main([]) == 0 and b"Pocket Tactics" not in state.read_bytes()
        assert route.call_count == 4
        state.write_bytes(b'{"unknown":"keep"}')
        route.respond(429)
        assert cli.main([]) == 0 and state.read_bytes() == b'{"unknown":"keep"}'


@pytest.mark.parametrize("url", ["file:///tmp/x", "data:test", "https://a:b@host/t", "http://["])
def test_unusable_links_keep_only_escaped_label(url):
    assert dashboard._link("[公告]", url) == r"\[公告\]"


def test_release_metadata_and_runtime_requirements_are_synchronized():
    root = Path(__file__).resolve().parents[1]
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    lock = tomllib.loads((root / "uv.lock").read_text(encoding="utf-8"))
    package = next(p for p in lock["package"] if p["name"] == project["name"])
    metadata = (root / "metadata.yaml").read_text(encoding="utf-8")
    version = re.search(r"^version:\s*([\d.]+)\s*$", metadata, re.M)[1]
    assert version == project["version"] == package["version"]
    req = (root / "requirements.txt").read_text(encoding="utf-8")
    assert sorted(s.strip() for s in req.splitlines() if s and not s.startswith("#")) == sorted(
        project["dependencies"]
    )
    assert all(p["name"] != "astrbot" for p in lock["package"])


def test_blank_numeric_config_uses_defaults(monkeypatch):
    for name in ("CODE_TTL_DAYS", "EXPIRED_RETENTION_DAYS", "DEFAULT_MAINTENANCE_HOURS"):
        monkeypatch.setenv(name, "  ")
    assert config.get_code_ttl_days() == 14
    assert config.get_expired_retention_days() == 30
    assert config.get_default_maintenance_hours() == 5
