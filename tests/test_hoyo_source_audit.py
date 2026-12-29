"""The two CN inventories may share an upstream. An audit must never renew codes."""

import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import respx

from src.adapters import _bwiki, _gachage, _miyolive
from src.adapters.hsr import HSRAdapter
from src.adapters.zzz import ZZZAdapter
from src.config import CN_TZ
from src.main import main
from src.models import GameData, RadarData, RedeemCode

FIXTURES = Path(__file__).parent / "fixtures"
PROGRAM = json.loads((FIXTURES / "hoyo_cn_program.json").read_text(encoding="utf-8"))
TABLE = (FIXTURES / "hoyo_cn_table.html").read_text(encoding="utf-8")
GACHA = (FIXTURES / "gachage_regions.html").read_text(encoding="utf-8")
NOW = datetime(2026, 12, 29, 15, tzinfo=CN_TZ)


@pytest.fixture
def snapshot(monkeypatch, tmp_path):
    path = tmp_path / "snapshot.json"
    old = NOW - timedelta(days=2)
    data = RadarData(
        generated_at=old,
        games={
            "hsr": GameData(name="星铁", codes=[
                RedeemCode(
                    code=code, game_id="hsr", server=region, expire_at=until,
                    first_seen_at=old, updated_at=old,
                ) for code, region, until in [
                    ("CN2026", "cn", None), ("EXPIRED1", "cn", NOW), ("GLOBAL1", "global", None),
                ]
            ]),
            "zzz": GameData(name="绝区零"),
        },
    )
    path.write_text(data.model_dump_json(), encoding="utf-8")
    monkeypatch.setattr("src.main.now_cn", lambda: NOW)
    monkeypatch.setattr("src.main.LATEST_PATH", tmp_path / "absent.json")
    return path


def _routes(router):
    search = router.get(_miyolive.SEARCH).respond(
        200, json={"retcode": 0, "data": {"posts": [PROGRAM["zzz"], PROGRAM["hsr"]]}},
    )
    router.get(HSRAdapter.cn_codes_url).respond(
        200, text=GACHA.replace("2026-12-19", "2026-11-29", 1),
    )
    router.get(ZZZAdapter.cn_codes_url).respond(200, text=GACHA)
    router.get(_bwiki.URLS["hsr"]).respond(
        200, text=TABLE.replace("/zzz/", "/sr/").replace("WAIT99", "CN2026"),
    )
    router.get(_bwiki.URLS["zzz"]).respond(200, text=TABLE)
    return search


def test_freshness_last_official_cutoff_and_pending_rows_are_reported_separately(
    snapshot, capsys,
):
    before = snapshot.read_bytes()
    with respx.mock() as router:
        search = _routes(router)
        assert main(["--audit-hoyo-cn", "--snapshot", str(snapshot)]) == 0
        assert len(router.calls) == 6 and search.call_count == 2
        assert all(c.request.method == "GET" for c in router.calls)
    report = capsys.readouterr().out
    assert "2026-12-14 00:00:00（已截止）" in report
    assert "2026-11-22 23:59:59（已截止）" in report
    assert "2026-11-29（已满 30 天，停止续期）" in report
    assert "2026-12-19（日期在 30 天内）" in report
    assert "重合的无期限码 1 条" in report and "暂不采用 · WAIT99" in report
    assert "其中本地可见 1 条，未展示 0 条" in report
    assert "本地可见 1 条，其中无期限 1 条" in report
    assert "本地可见 0 条" in report
    assert "GLOBAL1" not in report and "SAMPLEZZZ001" not in report
    assert "未试兑、续期、写入或推送" in report
    assert snapshot.read_bytes() == before and list(snapshot.parent.iterdir()) == [snapshot]


@pytest.mark.parametrize("page", [
    GACHA + GACHA, GACHA.replace("WAIT99", "cn2026"),
    GACHA.replace("最近核实", "最近核实：2026-11-01 最近核实", 1),
])
def test_duplicate_region_code_or_check_date_cannot_validate_an_inventory(page):
    with pytest.raises(ValueError):
        _gachage.inspect_panel(page, "国服", NOW)


@pytest.mark.parametrize("status", [403, 429, 1034])
def test_audit_stops_on_challenge_and_still_inspects_other_sites(snapshot, capsys, status):
    with respx.mock() as router:
        search = _routes(router)
        if status == 1034:
            search.respond(200, json={"retcode": 1034, "message": "private"})
        else:
            search.respond(status, text="private")
        assert main(["--audit-hoyo-cn"]) == 1
        assert search.call_count == 1 and len(router.calls) == 5
    report = capsys.readouterr().out
    assert "仅核对公开来源" in report and "已停止请求" in report
    assert "private" not in report and report.count("BWIKI 兑换码页") == 2
    assert report.count("Gachage 国服最近核实") == 2


def test_audit_rejects_write_or_other_actions_before_reading_network(snapshot):
    with respx.mock() as router:
        assert main(["--audit-hoyo-cn", "--snapshot", str(snapshot.parent / "missing")]) == 1
        for other in [
            ["--only", "zzz"], ["--out", "out.json"], ["--full-out", "out.json"],
            ["--readme-out", "README.md"], ["--export-today-html", "index.html"],
            ["--audit-genshin"], ["--audit-upstream"],
        ]:
            assert main(["--audit-hoyo-cn", *other]) == 2
        assert not router.calls
