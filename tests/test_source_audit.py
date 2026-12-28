from datetime import datetime, timedelta

import pytest
import respx

from src.config import CN_TZ
from src.main import main
from src.models import GameData, ManualCode, ManualOverride, RadarData, RedeemCode
from src.service import RadarService
from src.source_audit import GUIDE, compare_guide, source_summary

NOW = datetime(2026, 12, 27, 17, tzinfo=CN_TZ)
PAGE = """
<title>Genshin Impact codes December 2026</title>
<meta property="article:modified_time" content="2026-12-26T03:01:00Z" />
<h2>Active codes</h2><ul>
<li><b>OVERLAP123</b> - promogems</li>
<li><b>HOLD234</b> - rewards</li>
<li><b>HIDDEN345</b> - rewards</li>
<li><b>CANDIDATE4</b> - rewards</li>
<li><b>HISTORY5</b> - rewards</li>
</ul><h2>Expired codes</h2><ul><li><b>IGNORE123</b> - other</li></ul>
"""


def sample():
    rows = [
        RedeemCode(
            game_id="genshin", server=server, code=code,
            first_seen_at=NOW - timedelta(days=2), updated_at=NOW, source_url=url,
            expire_at=NOW if code == "HISTORY5" else None,
        )
        for server, code, url in [
            ("global", "OVERLAP123", "https://www.prydwen.gg/genshin-impact/codes/"),
            ("global", "SNAPSHOT1", "https://www.prydwen.gg.example.org/private?key=secret"),
            ("global", "HISTORY5", "https://example.org/old"),
            ("cn", "CANDIDATE4", "https://www.prydwen.gg"),
        ]
    ]
    return RadarData(generated_at=NOW, games={"genshin": GameData(name="原神", codes=rows)})


def test_compare_without_new_evidence_or_reactivation(tmp_path):
    data = sample()
    original = data.model_dump_json()
    manual = ManualOverride(
        hold_undated=["genshin:global:HOLD234"], suppress_codes=["HIDDEN345"],
    )
    result = compare_guide(data, manual, PAGE, NOW)
    assert "快照可见 2 条，独立清单 5 条，重合 1 条" in result
    assert "规则已拦截 2 条，历史或未展示 1 条" in result
    assert "待人工核对 1 条 · CANDIDATE4" in result and "IGNORE123" not in result
    assert "1/2" in source_summary(data, NOW)
    assert data.model_dump_json() == original
    svc = RadarService(tmp_path)
    svc._memory_data = data
    output = " ".join(svc.diagnostics())
    assert "secret" not in output and "example.org" not in output


def test_guide_only_accepts_evidence_for_the_exact_issue_and_scope():
    rule = ManualCode(
        game_id="genshin", server="global", code="CANDIDATE4",
        expire_at=NOW, source_url="https://example.org/game/1",
    )

    def compare(**changes):
        manual = ManualOverride(codes=[rule.model_copy(update=changes)])
        return compare_guide(sample(), manual, PAGE, NOW)

    assert "往期截止 2026-12-27 17:00 · CANDIDATE4" in compare()
    for changes in (
        {"game_id": "hsr"}, {"server": "cn"}, {"expire_at": NOW + timedelta(seconds=1)},
        {"source_url": ""}, {"expire_at": None},
    ):
        assert "待人工核对 3 条 · CANDIDATE4" in compare(**changes)
    assert "往期截止" not in compare(code="OVERLAP123")


@pytest.mark.parametrize("wrong", [
    PAGE.replace("Genshin Impact", "Unrelated Game"), PAGE.replace("modified_time", "missing"),
    PAGE.replace("2026-12-26", "2026-09-26"), PAGE.replace("2026-12-26", "2026-12-31"),
    PAGE.replace("Active codes", "Introduction"),
])
def test_only_compare_trustworthy_current_lists(wrong):
    with pytest.raises(ValueError):
        compare_guide(sample(), ManualOverride(), wrong, NOW)


def test_explicit_audit_uses_one_request_and_never_writes(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("src.main.now_cn", lambda: NOW)
    monkeypatch.setattr("src.main.MANUAL_PATH", tmp_path / "empty.json")
    path = tmp_path / "latest_v2.json"
    saved = sample().model_dump_json()
    path.write_text(saved, encoding="utf-8")
    args = ["--audit-genshin", "--snapshot", str(path)]
    with respx.mock() as mock:
        route = mock.get(GUIDE).respond(200, text=PAGE)
        assert main(args) == 0
        assert "重合 1 条" in capsys.readouterr().out
        assert main([*args, "--export-today-html", str(tmp_path / "test.html")]) == 2
        assert len(mock.calls) == 1
        route.respond(403)
        assert main(args) == 1 and len(mock.calls) == 2
    assert list(tmp_path.iterdir()) == [path]
    assert path.read_text(encoding="utf-8") == saved
