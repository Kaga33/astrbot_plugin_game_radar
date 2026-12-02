from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest

from src import main as cli_main
from src.adapters.base import BaseGameAdapter
from src.config import CN_TZ
from src.models import GameData, MaintenanceInfo, RadarData, RedeemCode
from src.render_readme import (
    JSDELIVR_DATA_URL,
    MAIN_REPO_URL,
    RADAR_END,
    RADAR_START,
    RAW_DATA_URL,
    has_radar_markers,
    render_dashboard,
    update_readme,
)


def test_update_readme_replaces_only_between_markers(tmp_path: Path) -> None:
    readme = tmp_path / "README.md"
    readme.write_text(
        f"# 顶部标题\n\n{RADAR_START}\n旧内容\n{RADAR_END}\n\n## 底部说明\n保留原文\n",
        encoding="utf-8",
    )
    now = datetime(2026, 11, 28, 22, 0, tzinfo=CN_TZ)
    data = RadarData(
        generated_at=now,
        games={
            "zzz": GameData(
                name="绝区零",
                codes=[
                    RedeemCode(
                        code="ZZZ888",
                        game_id="zzz",
                        server="cn",
                        channel="前瞻直播",
                        tags=["限时"],
                        rewards="菲林×300 | 丁尼×10000",
                        source_title="前瞻节目",
                        source_url="https://example.com",
                        expire_at=None,
                        status="active",
                        first_seen_at=now,
                        updated_at=now,
                    )
                ],
                maintenance=[
                    MaintenanceInfo(
                        game_id="zzz",
                        server="cn",
                        version="3.4",
                        title="3.4版本维护",
                        start_time=datetime(2026, 12, 2, 6, 0, tzinfo=CN_TZ),
                        end_time=datetime(2026, 12, 2, 11, 0, tzinfo=CN_TZ),
                        end_time_estimated=True,
                        compensation="菲林×300",
                        status="upcoming",
                        source_url="https://example.com/m",
                        updated_at=now,
                    ),
                    MaintenanceInfo(
                        game_id="zzz",
                        server="global",
                        version="3.4",
                        title="3.4版本国际服维护",
                        start_time=datetime(2026, 12, 2, 8, 0, tzinfo=CN_TZ),
                        end_time=datetime(2026, 12, 2, 13, 0, tzinfo=CN_TZ),
                        status="upcoming",
                        source_url="https://example.com/mg",
                        updated_at=now,
                    ),
                ],
            ),
            "empty_game": GameData(name="测试游戏", codes=[], maintenance=[]),
        },
    )

    block = render_dashboard(data)
    assert update_readme(readme, block) is True
    content = readme.read_text(encoding="utf-8")
    assert "# 顶部标题" in content
    assert "## 底部说明\n保留原文" in content
    assert "`ZZZ888`" in content
    assert "国服 (cn) · 前瞻直播 [限时]" in content
    assert "[国际服] [3.4版本国际服维护]" in content
    assert "未公布" in content
    assert "约 2026-12-02 11:00" in content
    assert "暂无近期维护公告。" in content
    assert "暂无有效兑换码。" in content

    # Idempotent second write returns False
    assert update_readme(readme, block) is False


def test_update_readme_raises_when_markers_missing(tmp_path: Path) -> None:
    readme = tmp_path / "README.md"
    readme.write_text("# No markers here\n", encoding="utf-8")
    with pytest.raises(ValueError, match="未找到占位符"):
        update_readme(readme, "hello", standalone_if_missing_markers=False)


def test_update_readme_generates_standalone_dashboard_and_is_idempotent(tmp_path: Path) -> None:
    now = datetime(2026, 12, 1, 20, 0, tzinfo=CN_TZ)
    data = RadarData(
        generated_at=now,
        games={
            "zzz": GameData(
                name="绝区零",
                codes=[
                    RedeemCode(
                        code="STANDALONE88",
                        game_id="zzz",
                        server="cn",
                        rewards="菲林×300",
                        status="active",
                        first_seen_at=now,
                        updated_at=now,
                    )
                ],
                maintenance=[
                    MaintenanceInfo(
                        game_id="zzz",
                        server="cn",
                        version="3.5",
                        title="3.5版本维护",
                        start_time=now + timedelta(days=1),
                        end_time=now + timedelta(days=1, hours=5),
                        status="upcoming",
                        compensation="菲林×300",
                        updated_at=now,
                    )
                ],
            )
        },
    )
    block = render_dashboard(data)

    # 1. Missing file with nested parent directory
    nested_readme = tmp_path / "nested" / "README.md"
    assert has_radar_markers(nested_readme) is False
    assert update_readme(nested_readme, block) is True
    content = nested_readme.read_text(encoding="utf-8")
    assert "# Game Pulse Radar · 实时数据看板" in content
    assert MAIN_REPO_URL in content
    assert RAW_DATA_URL in content
    assert JSDELIVR_DATA_URL in content
    assert "2026-12-01 20:00:00 +0800" in content
    assert "`STANDALONE88`" in content
    assert "3.5版本维护" in content

    # Second write with same block is idempotent
    assert update_readme(nested_readme, block) is False

    # 2. Existing markerless file gets replaced with standalone dashboard
    plain_readme = tmp_path / "PLAIN.md"
    plain_readme.write_text("# Old static text\n", encoding="utf-8")
    assert update_readme(plain_readme, block) is True
    assert plain_readme.read_text(encoding="utf-8") == content
    assert update_readme(plain_readme, block) is False


class _DummyStubAdapter(BaseGameAdapter):
    game_id = "zzz"
    display_name = "绝区零"

    async def fetch_codes(self) -> list[RedeemCode]:
        return [
            RedeemCode(
                code="IDEMPOTENT1",
                game_id="zzz",
                server="cn",
                rewards="菲林×300",
                expire_at=datetime(2026, 12, 10, 23, 59, tzinfo=CN_TZ),
                status="active",
                first_seen_at=datetime(2026, 12, 1, 20, 0, tzinfo=CN_TZ),
                updated_at=datetime(2026, 12, 1, 20, 0, tzinfo=CN_TZ),
            )
        ]

    async def fetch_maintenance(self) -> list[MaintenanceInfo]:
        return []


async def test_run_radar_readme_out_no_readme_and_idempotency(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    latest_path = tmp_path / "data" / "latest.json"
    manual_path = tmp_path / "data" / "manual_override.json"
    main_readme = tmp_path / "README.md"
    main_readme.write_text("# Static Main README\n", encoding="utf-8")
    branch_readme = tmp_path / "_data_branch" / "README.md"

    t1 = datetime(2026, 12, 1, 20, 0, tzinfo=CN_TZ)
    t2 = t1 + timedelta(hours=1)
    current_time = t1

    monkeypatch.setattr(cli_main, "LATEST_PATH", latest_path)
    monkeypatch.setattr(cli_main, "MANUAL_PATH", manual_path)
    monkeypatch.setattr(cli_main, "README_PATH", main_readme)
    monkeypatch.setattr(cli_main, "discover_adapters", lambda: [_DummyStubAdapter])
    monkeypatch.setattr(cli_main, "now_cn", lambda: current_time)

    # First run with --readme-out creates latest.json and standalone dashboard
    rc1 = await cli_main.run_radar(readme_out=branch_readme)
    assert rc1 == 0
    assert latest_path.exists()
    assert branch_readme.exists()
    latest_before = latest_path.read_text(encoding="utf-8")
    readme_before = branch_readme.read_text(encoding="utf-8")
    assert "`IDEMPOTENT1`" in readme_before
    assert main_readme.read_text(encoding="utf-8") == "# Static Main README\n"

    # Second run 1 hour later with identical business data keeps timestamps & files unchanged
    current_time = t2
    rc2 = await cli_main.run_radar(readme_out=branch_readme)
    assert rc2 == 0
    assert latest_path.read_text(encoding="utf-8") == latest_before
    assert branch_readme.read_text(encoding="utf-8") == readme_before

    # --no-readme skips dashboard write even if target doesn't exist
    skipped_readme = tmp_path / "skipped.md"
    rc3 = await cli_main.run_radar(readme_out=skipped_readme, no_readme=True)
    assert rc3 == 0
    assert not skipped_readme.exists()

    # Default run without --readme-out against markerless main README leaves main README untouched
    rc4 = await cli_main.run_radar()
    assert rc4 == 0
    assert main_readme.read_text(encoding="utf-8") == "# Static Main README\n"
