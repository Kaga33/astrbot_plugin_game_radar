import json
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest
import respx

from src.adapters import hoyoverse_base as hoyo
from src.adapters.genshin import GenshinAdapter
from src.adapters.hsr import HSRAdapter
from src.adapters.zzz import ZZZAdapter
from src.config import CN_TZ
from src.merger import ScrapeResult, merge
from src.models import GameData, ManualOverride, RadarData

NOW = datetime(2026, 12, 1, 16, tzinfo=CN_TZ)
ROWS = json.loads(
    (Path(__file__).parent / "fixtures/hoyo_global_announcements.json").read_text("utf-8")
)
ZZZ_URL = "https://sg-announcement-api.hoyoverse.com/common/nap_global/announcement/api/getAnnContent"


def feed(*rows):
    return {"retcode": 0, "data": {"list": list(rows)}}


@pytest.mark.parametrize("cls,host,game,region,day,version,reward", [
    (GenshinAdapter, "sg-hk4e-api", "hk4e", "os_asia", 16, "7.3", "原石*300"),
    (HSRAdapter, "sg-hkrpg-api", "hkrpg", "prod_official_asia", 23, "4.8", "星琼*300"),
    (ZZZAdapter, "sg-announcement-api", "nap", "prod_gf_jp", 2, "3.4", "菲林*300"),
])
async def test_public_global_announcements_independent_of_blocked_sources(
    cls, host, game, region, day, version, reward,
):
    biz = f"{game}_global"
    url = f"https://{host}.hoyoverse.com/common/{biz}/announcement/api/getAnnContent"
    row = ROWS[cls.game_id]
    now = NOW.replace(day=day, hour=8)
    with respx.mock() as router:
        backup = router.get(url).respond(json=feed(row, row))
        router.route().respond(403)
        async with httpx.AsyncClient() as client:
            adapter = cls(client, None, now)
            info, = await adapter.fetch_maintenance()
    assert backup.call_count == 1
    assert dict(backup.calls[0].request.url.params) == {
        "game": game, "game_biz": biz, "bundle_id": biz, "lang": "zh-cn", "platform": "pc",
        "region": region, "level": "60", "uid": "0",
    }
    assert info.server == "global" and info.version == version
    assert info.game_id == cls.game_id and info.compensation == reward
    assert info.start_time == now.replace(hour=6) and info.end_time == now.replace(hour=11)
    assert info.status == "ongoing" and not info.end_time_estimated
    assert "global/HoYoLAB" in adapter.source_issues
    assert "global/游戏内公告" not in adapter.source_issues


@pytest.mark.parametrize("change", [
    ("UTC+8", "UTC-5"), ("（UTC+8）", ""), ("菲林", "原石"),
    ("更新开始时间", "预下载时间"), ("预计5个小时", "预计25个小时"),
    ("更新开始时间", "领取时间"), ("预计5个小时", "领取时间为5个小时"),
    ("2026/12/02", "2026/02/30"), ("2026/12/02", "2026/06/02"),
    ("2026/12/02", "2027/06/02"), ("停服更新", "不停服更新"),
    ("停服更新", "国服停服更新"), ("停服更新", "热更新"), ("停服更新", "延期停服更新"),
    ("停服更新补偿", "无停服更新补偿"), ("停服更新补偿", "不发放停服更新补偿"),
    ("5个小时", "5个小时30分钟"), ("5个小时", "5个小时半"),
    ("5个小时", "5个小时<br>30分钟"), ("5个小时", "5个小时至6个小时"),
    ("06:00", "<s>06:00</s>"), ("06:00", "<DEL>06:00</DEL>"),
    ("06:00", "&lt;strike&gt;06:00&lt;/strike&gt;"),
    ("06:00", '<span style="text-decoration: line-through;">06:00</span>'),
    ("5个小时", '<span style="text-decoration-line: line-through">5个小时</span>'),
])
async def test_ambiguous_international_body_never_adds_a_window(change):
    row = ROWS["zzz"]
    bad = dict(row, content=row["content"].replace(*change))
    with respx.mock() as router:
        router.get(ZZZ_URL).respond(json=feed(bad))
        router.route().respond(403)
        async with httpx.AsyncClient() as client:
            adapter = ZZZAdapter(client, None, NOW)
            assert await adapter.fetch_maintenance() == []


@pytest.mark.parametrize("warning", [
    "原定维护已取消", "本次更新撤回", "维护公告作废", "本次为热更", "本次为热修复",
    "本次更新不影响正常登录", "本次更新无需关闭服务器",
])
async def test_cancellation_and_hotfix_override_retained_schedule(warning):
    row = ROWS["zzz"]
    notices = [
        dict(row, title=f"【{warning}】" + row["title"]),
        dict(row, content=f"<p>{warning}</p>" + row["content"]),
        dict(row, title=f"<s>{row['title']}</s>"),
    ]
    with respx.mock() as router:
        router.get(ZZZ_URL).respond(json=feed(*notices))
        router.route().respond(403)
        async with httpx.AsyncClient() as client:
            assert await ZZZAdapter(client, None, NOW).fetch_maintenance() == []


async def test_expired_window_and_unrelated_patch_changes_do_not_trigger_new_alerts():
    row = ROWS["zzz"]
    body = row["content"] + "<p>【更新方式】</p><p><s>延长</s>活动已取消</p>"
    with respx.mock() as router:
        router.get(ZZZ_URL).respond(json=feed(dict(row, content=body)))
        router.route().respond(403)
        async with httpx.AsyncClient() as client:
            recent = ZZZAdapter(client, None, NOW + timedelta(days=40))
            item, = await recent.fetch_maintenance()
            assert item.status == "completed"
            old = ZZZAdapter(client, None, NOW + timedelta(days=62))
            assert await old.fetch_maintenance() == []


@pytest.mark.parametrize("bad", [
    None, {}, feed(), feed({}), feed(dict(ROWS["zzz"], lang="en-us")),
    {**feed(ROWS["zzz"]), "retcode": 1034},
])
async def test_invalid_200_or_restricted_backup_does_not_mask_total_failure(bad):
    with respx.mock() as router:
        backup = router.get(ZZZ_URL).respond(403 if bad is None else 200, json=bad)
        router.route().respond(403)
        async with httpx.AsyncClient() as client:
            adapter = ZZZAdapter(client, None, NOW)
            with pytest.raises(RuntimeError, match="所有维护公告"):
                await adapter.fetch_maintenance()
    assert backup.call_count == 1
    assert "global/游戏内公告" in adapter.source_issues


@pytest.mark.parametrize("title,known_end", [
    ("开服时间更新", True), ("维护延长通知", True), ("维护延期", False),
])
async def test_global_fallback_preserves_cn_and_previously_revised_windows(title, known_end):
    row = ROWS["zzz"]
    with respx.mock() as router:
        router.get(ZZZAdapter.ann_content_url).respond(json=feed(row))
        router.get(ZZZ_URL).respond(json=feed(row))
        router.route().respond(403)
        async with httpx.AsyncClient() as client:
            adapter = ZZZAdapter(client, None, NOW)
            rows = await adapter.fetch_maintenance()
    assert len(rows) == 2 and {r.server for r in rows} == {"global", "cn"}
    global_row = next(r for r in rows if r.server == "global")
    revised = global_row.model_copy(update={
        "title": title, "end_time_estimated": not known_end,
        "end_time": global_row.end_time + timedelta(hours=1) if known_end else None,
        "compensation": "菲林*300，每延迟1小时追加",
    })
    history = RadarData(
        generated_at=NOW, games={"zzz": GameData(name="绝区零", maintenance=[revised])},
    )
    scraped = {"zzz": ScrapeResult(maintenance=rows)}
    data = merge(history, scraped, ManualOverride(), [ZZZAdapter], NOW)
    assert len(data.games["zzz"].maintenance) == 2
    assert revised in data.games["zzz"].maintenance
    assert merge(data, scraped, ManualOverride(), [ZZZAdapter], NOW) == data


@pytest.mark.parametrize("blocked", [False, True])
async def test_only_fetch_on_hoyolab_failure_and_prefer_existing_post(blocked):
    post = {
        "post_id": "123", "subject": "3.4版本更新公告",
        "content": "停服维护时间：2026/12/02 06:00-12:00\n维护补偿：菲林*360",
    }
    with respx.mock(assert_all_called=False) as router:
        router.get(hoyo.HOYOLAB_NEWS_URL).respond(json=feed({"post": post}))
        router.get(hoyo.HOYOLAB_POST_FULL_URL).respond(
            403 if blocked else 200, json={"retcode": 0, "data": {"post": {"post": post}}},
        )
        backup = router.get(ZZZ_URL).respond(json=feed(ROWS["zzz"]))
        router.route().respond(403)
        async with httpx.AsyncClient() as client:
            adapter = ZZZAdapter(client, None, NOW)
            row, = await adapter.fetch_maintenance()
    assert backup.call_count == int(blocked)
    assert row.server == "global" and row.end_time.hour == 12
    assert row.source_url == "https://www.hoyolab.com/article/123"
