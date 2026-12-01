from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from src.config import CN_TZ
from src.models import GameData, MaintenanceInfo, RadarData, RedeemCode
from src.render_readme import RADAR_END, RADAR_START, render_dashboard, update_readme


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
        update_readme(readme, "hello")
