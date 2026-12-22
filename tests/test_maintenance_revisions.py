from datetime import datetime, timedelta

from src.adapters.nte import NTEAdapter, _apply_revision, _NTEArticle
from src.config import CN_TZ
from src.merger import ScrapeResult, merge
from src.models import MaintenanceInfo, ManualMaintenance, ManualOverride, RadarData
from src.render_card import build_maintenance_card_html
from src.render_readme import render_dashboard
from src.service import SubscriptionStore, format_maintenance_message

START = datetime(2026, 12, 17, 6, tzinfo=CN_TZ)
NOW = START + timedelta(hours=4)


def _maint(server="cn", start=START):
    return MaintenanceInfo(
        title="1.6 版本停服维护公告",
        server=server,
        game_id="nte",
        start_time=start,
        end_time=start + timedelta(hours=5),
        status="ongoing",
        compensation="环石*300",
        updated_at=NOW,
        source_url="https://example.com/schedule",
    )


def _revision(confirmed=False):
    return _NTEArticle(
        title="开服时间更新" if confirmed else "延迟开服公告",
        url="https://example.com/new" if confirmed else "https://example.com/delay",
        published_at=START.replace(hour=0),
        text=(
            "原定于今日6:00-11:00进行的版本更新维护将延长。"
            + ("开服时间调整为12:00。" if confirmed else "具体开服时间待定。")
            + "维护每延迟1小时将追加环石*100。补偿领取条件：将于19:00结束。"
        ),
        html_fragment="",
    )


def _merged(records, history=None, at=NOW):
    return merge(
        history, {"nte": ScrapeResult(maintenance=records)}, ManualOverride(), [NTEAdapter], at
    )


def test_revision_supersedes_schedule_then_confirmed_end_survives_reordered_posts(tmp_path):
    items = [_maint(), _maint("global")]
    schedule = _merged(items)
    store = SubscriptionStore(tmp_path)
    store.subscribe_targets("private", {"nte": ["cn"]})
    assert store.compute_push_payloads(_merged([])) == {}
    assert set(store.compute_push_payloads(schedule)) == {"private"}
    _apply_revision(_revision(), items, NOW, "cn")
    assert items[1] == _maint("global")
    assert items[0].end_time is None
    assert items[0].compensation == "环石*300，每延迟1小时将追加环石*100"
    delayed = _merged(items, schedule, NOW + timedelta(minutes=1))
    assert set(store.compute_push_payloads(delayed)) == {"private"}
    assert store.compute_push_payloads(delayed) == {}
    assert _merged([_maint()], delayed) == delayed
    _apply_revision(_revision(True), items, NOW, "cn")
    assert items[0].end_time == START + timedelta(hours=6)
    assert items[0].compensation.count("追加") == 1
    confirmed = _merged(items, delayed, NOW + timedelta(minutes=2))
    assert set(store.compute_push_payloads(confirmed)) == {"private"}
    assert not SubscriptionStore(tmp_path).compute_push_payloads(confirmed)
    assert _merged([_maint()], confirmed) == confirmed
    assert _merged(delayed.games["nte"].maintenance, confirmed) == confirmed


def test_unknown_delay_keeps_legacy_schema_without_announcing_a_false_end(tmp_path):
    # Original details can time out independently of the revision.
    items = []
    _apply_revision(_revision(), items, NOW, "cn")
    data = _merged(items, _merged([_maint()]), NOW + timedelta(days=2))
    (info,) = data.games["nte"].maintenance
    assert info.unresolved_delay and info.end_time is None
    assert info.compensation.startswith("环石*300，")
    assert "unresolved_delay" not in info.model_dump()
    assert RadarData.model_validate_json(data.model_dump_json()) == data
    card = build_maintenance_card_html(radar_data=data, game_id="nte", server="cn", now=NOW)
    assert "近期无停服" not in card
    for view in (card, format_maintenance_message(data, "nte"), render_dashboard(data)):
        assert "开服时间未确认" in view
        assert "12-17 11:00" not in view
    store = SubscriptionStore(tmp_path)
    store.subscribe("test", ["nte"])
    store.compute_push_payloads(_merged([]))
    assert not store.compute_push_payloads(data)


def test_delayed_base_notice_can_fill_a_missing_reward_without_reverting_the_revision():
    for confirmed in (False, True):
        items = []
        _apply_revision(_revision(confirmed), items, NOW, "cn")
        updated = _merged([_maint()], _merged(items))
        [result] = updated.games["nte"].maintenance
        assert result.compensation == "环石*300，每延迟1小时将追加环石*100"
        assert result.title == items[0].title
        assert result.source_url == items[0].source_url
        assert result.end_time == items[0].end_time
        assert _merged([_maint()], updated) == updated
        assert _merged([*items, _maint()]) == _merged([_maint(), *items])


def test_unrelated_ambiguous_delay_does_not_replace_windows_and_latest_is_retained_per_server():
    windows = [_maint(), _maint(start=START + timedelta(hours=7))]
    before = list(windows)
    article = _NTEArticle("延迟开服公告", "https://example.org", "开服延期", "", START)
    _apply_revision(article, windows, NOW, "cn")
    assert before == windows
    items = [*windows, _maint("global", START - timedelta(days=39))]
    out = _merged(items, at=NOW + timedelta(days=80))
    assert [(m.server, m.start_time) for m in out.games["nte"].maintenance] == [
        ("cn", windows[1].start_time),
        ("global", items[2].start_time),
    ]


def test_distinct_windows_in_one_version_and_confirmation_of_added_compensation():
    first = _maint().model_copy(update={"version": "1.6"})
    second = first.model_copy(update={
        "start_time": START + timedelta(days=1), "end_time": START + timedelta(days=1, hours=2),
        "title": "1.6 临时停服", "compensation": "",
    })
    update = first.model_copy(update={
        "title": "开服时间更新", "end_time": START + timedelta(hours=8),
        "compensation": "每延迟1小时将追加环石*100",
    })
    out = _merged([second, update], _merged([first]))
    later, earlier = out.games["nte"].maintenance
    assert later.compensation == ""
    assert earlier.compensation == "环石*300，每延迟1小时将追加环石*100"
    assert _merged([first, update, second], out) == out
    assert _merged([update.model_copy(update={"compensation": "环石*300"})], out) == out


def test_manual_delay_withdraws_original_end_and_never_uses_default():
    manual = ManualOverride(maintenance=[ManualMaintenance(
        title="开服延期公告", start_time=START, game_id="nte", end_time_estimated=True,
    )])
    for history in (None, _merged([_maint()])):
        out = merge(history, {}, manual, [NTEAdapter], NOW)
        (record,) = out.games["nte"].maintenance
        assert record.unresolved_delay and record.end_time is None
        assert merge(out, {}, manual, [NTEAdapter], NOW) == out


def test_latest_japanese_window_survives_beside_newer_global():
    jp = _maint("global", START - timedelta(days=46)).model_copy(update={"title": "[日服] 维护"})
    out = _merged([jp, _maint("global")])
    assert {m.region_key for m in out.games["nte"].maintenance} == {"global", "global:jp"}
