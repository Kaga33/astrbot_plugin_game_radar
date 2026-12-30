from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from test_astrbot_plugin import _collect, _install_astrbot_stubs, _load_plugin_as_package

from src import briefing
from src.claims import ClaimStore
from src.config import CN_TZ
from src.main import main as cli
from src.models import GameData, MaintenanceInfo, RadarData, RedeemCode
from src.render_card import build_today_card_html

NOW = datetime(2026, 12, 27, 12, tzinfo=CN_TZ)
DAY = timedelta(days=1)


def code(value, *, gid="zzz", server="cn", age=3, expiry=None, **extra):
    return RedeemCode(
        code=value, game_id=gid, server=server, first_seen_at=NOW - DAY * age, updated_at=NOW,
        expire_at=expiry, **extra,
    )


def window(server="cn", *, offset=10, status="upcoming", **extra):
    start = NOW + timedelta(minutes=offset)
    return MaintenanceInfo(
        game_id="zzz", server=server, title=extra.pop("title", "停机维护"),
        start_time=start, end_time=extra.pop("end_time", start + timedelta(hours=2)),
        updated_at=NOW, status=status, **extra,
    )


def sample():
    return RadarData(
        generated_at=NOW, games={
            "zzz": GameData(
                name="绝区零", codes=[
                    code("FRESH", age=0, rewards="菲林×50", channel="仅限 PC"),
                    code("CNONLY", expiry=NOW + DAY, rewards="菲林×300"),
                    code("无截止时间", age=13, tags=["在架"]),
                    code("OLDHIST", tags=["往期"], age=0, expiry=NOW + DAY),
                    code("CUTOFF", age=0, expiry=NOW),
                    code("NEARER", age=0, expiry=NOW + timedelta(hours=12)),
                    code("ROUND", age=0, expiry=NOW + DAY * 30,
                         tags=["官方重发 2026-12-27 09:00:00"],
                         source_url="https://example.org/post"),
                ],
                maintenance=[
                    window(), window("global"),
                    window(offset=-30, status="ongoing", compensation="菲林×80"),
                    window(offset=-600, status="completed", title="国服延期",
                           end_time=None, end_time_estimated=True),
                ],
            ),
            "hsr": GameData(
                name="星铁", codes=[
                    code("DUAL", gid="hsr", expiry=NOW + DAY * 7),
                    code("DUAL", gid="hsr", server="global", expiry=NOW + DAY * 7),
                    code("OUTSIDE", gid="hsr", expiry=NOW + DAY * 7 + timedelta(seconds=1)),
                ],
            ),
        },
    )


def test_today_window_new_reissue_deadlines_and_history():
    data = sample()
    result = briefing.today(data, NOW, "全部游戏")
    text = result.text(NOW)
    assert "1 个区服维护中" in text and "2 个即将维护" in text
    assert "国服 / 国际服" in text and "10 分钟后" in text and "菲林×80" in text
    assert "官方重发" in text and "ROUND" in text and "仅限 PC" in text
    assert text.count("NEARER") == 1 and "12-27 晚兑换" in text
    for code_ in ("OLDHIST", "CUTOFF", "DUAL", "无截止时间", "OUTSIDE"):
        assert code_ not in text
    assert [c.code for c in briefing.expiring(data, NOW, 7)] == [
        "NEARER", "CNONLY", "DUAL", "DUAL",
    ]
    assert "开服时间未确认" in briefing.maintenance_history(data)
    assert "已过期" in briefing.lookup(data, "CUTOFF", NOW)
    assert "往期" in briefing.lookup(data, "OLDHIST", NOW)
    assert "截止时间 未公布" in briefing.lookup(data, "无截止时间", NOW)
    assert "未收录" in briefing.lookup(data, "MISS", NOW)


def test_card_escapes_text_and_restricts_external_links():
    data = sample()
    row = data.games["zzz"].codes[0]
    row.rewards = "<script>boom()</script>"
    row.source_url = "https://example.org/post?board=300&key=secret&thread=100#token"
    report = briefing.today(data, NOW, "群组 <tag>")
    html = build_today_card_html(report, radar_data=data, now=NOW, theme="auto")
    assert "theme-light" in html and "data:image/" in html and "width=860" in html
    assert "&lt;tag&gt;" in html and "&lt;script&gt;" in html and "<script>" not in html
    assert "https://example.org" not in html
    text = briefing.lookup(data, "FRESH", NOW)
    assert "board=300&thread=100" in text and "secret" not in text
    row.source_url = "https://name:pass@example.org/post"
    assert "example.org" not in briefing.lookup(data, "FRESH", NOW)


def test_lookup_keeps_only_the_official_miyolive_event_id():
    data = sample()
    row = data.games["zzz"].codes[0]
    page = "https://webstatic.mihoyo.com/bbs/event/live/index.html"
    key = "act_id=ea202601010000000001"
    row.source_url = f"{page}?token=private&{key}&id=123#secret"
    text = briefing.lookup(data, "FRESH", NOW)
    assert f"{page}?{key}" in text.splitlines()
    assert all(part not in text for part in ("private", "id=123", "secret"))
    for raw in (
        f"{page}?{key}&{key}", f"{page}?{key}&act_id=", f"{page}?{key}x",
        f"{page}?act_id=private", f"{page}/other?{key}",
        f"https://example.org/bbs/event/live/index.html?{key}",
    ):
        row.source_url = raw
        assert "act_id=" not in briefing.lookup(data, "FRESH", NOW)


def test_expiry_tiebreaks_and_conservative_limits():
    data = sample()
    data.games["zzz"].codes.append(code("XTRA", expiry=NOW + DAY, rewards="菲林×100"))
    assert [c.code for c in briefing.expiring(data, NOW, 1)] == ["NEARER", "CNONLY", "XTRA"]
    assert briefing.split_days("星铁 2天 日服") == ("星铁 日服", 2)
    for invalid in ("0天", "31天", "3天 7天"):
        with pytest.raises(ValueError):
            briefing.split_days(invalid)
    assert briefing.split_page("星铁 第2页") == ("星铁", 2)
    assert briefing.split_page("page 12") == ("", 12)
    with pytest.raises(ValueError):
        briefing.split_page("第0页")
    with pytest.raises(ValueError):
        briefing.page_slice(14, 3, 10)


def test_subscription_intersection_and_7_day_preview():
    data = sample()
    assert not briefing.scoped_data(data, None, "global", {"zzz": ["cn"]}).games
    hsr = briefing.scoped_data(data, targets={"hsr": ["cn"]})
    report = briefing.today(hsr, NOW, "当前订阅")
    assert report.headline == "未来 7 天有 1 条码到期"
    assert "DUAL" in report.text(NOW) and "国际服" not in report.text(NOW)
    hsr.games["hsr"].codes.clear()
    assert not briefing.today(hsr, NOW, "星铁").rows


@pytest.fixture
def runner(tmp_path, monkeypatch):
    _install_astrbot_stubs(monkeypatch, tmp_path)
    module = _load_plugin_as_package(monkeypatch)
    monkeypatch.setattr(module, "now_cn", lambda: NOW)
    plugin = module.GameRadarPlugin(module.Context())
    plugin.service.get_data = AsyncMock(return_value=(sample(), "remote"))
    ev = module.AstrMessageEvent()

    async def command(raw):
        ev.message_str = "[主人(1)] /radar " + raw
        return await _collect(plugin.cmd_radar(ev))

    return plugin, ev, command


async def test_v3_same_platform_name_keeps_bot_instances_separate(runner):
    _, ev, run = runner
    ev.unified_msg_origin = "aiocqhttp:GroupMessage:1"
    ev.get_platform_id = lambda: "qa-one"
    assert "已标记" in (await run("已领 FRESH"))[0]
    ev.unified_msg_origin = "aiocqhttp:FriendMessage:2"
    assert "FRESH" not in (await run("未领 绝区零 text"))[0]
    ev.get_platform_id = lambda: "qa-two"
    assert "FRESH" in (await run("未领 绝区零 text"))[0]


async def test_lookup_missing_project_code_can_explain_past_issue_and_dispute(runner):
    plugin, _, run = runner
    game = GameData(name="原神")
    data = RadarData(generated_at=NOW, games={"genshin": game})
    plugin.service.get_data.return_value = (data, "remote")
    archived, = await run("查码 archonsanswers 原神 国际服")
    assert "上次发放已过期" in archived and "2026-11-29 00:00" in archived
    assert "genshin.hoyoverse.com/m/en/news/detail/167340" in archived
    assert "来源存在分歧" in (await run("查码 genshingift"))[0]
    for scope in ("原神国服", "原神日服", "星铁"):
        assert "原神 · 国际服" not in (await run("查码 GENSHINGIFT " + scope))[0]
        assert "上次发放" not in (await run("查码 ARCHONSANSWERS " + scope))[0]
    assert not game.codes
    game.codes.append(code("ARCHONSANSWERS", gid="genshin", server="global", expiry=NOW + DAY))
    current, = await run("查码 ARCHONSANSWERS")
    assert "在列" in current and "上次发放" not in current


async def test_lookup_missing_never_publishes_local_or_fork_corrections(runner):
    plugin, _, run = runner
    data = RadarData(generated_at=NOW, games={"genshin": GameData(name="原神")})
    plugin.service.get_data.return_value = (data, "remote")
    plugin.service._use_shipped_rules = False
    assert "来源存在分歧" not in (await run("查码 GENSHINGIFT"))[0]
    plugin.service._use_shipped_rules = True
    plugin.service.manual_path.write_text(
        '{"suppress_codes":["GENSHINGIFT"],"codes":[{"game_id":"genshin","server":"global",'
        '"code":"ARCHONSANSWERS","source_url":"https://local.example/secret",'
        '"expire_at":"2026-12-01T00:00:00+08:00"}]}', encoding="utf-8",
    )
    for name in ("GENSHINGIFT", "ARCHONSANSWERS"):
        result, = await run("查码 " + name)
        assert "未收录" in result and "分歧" not in result and "https://" not in result


async def test_partial_inventory_does_not_silently_choose_the_remaining_server(runner):
    plugin, _, run = runner
    data = sample()
    data.games["hsr"].codes = [code("DUAL", gid="hsr", server="global", expiry=NOW + DAY)]
    data._code_gaps = {("hsr", "cn"): "星铁"}
    plugin.service.get_data.return_value = (data, "direct")
    assert "清单可能不全" in (await run("查码 DUAL 星铁"))[0]
    assert "清单可能不全" not in (await run("查码 DUAL 星铁 国际服"))[0]
    assert "清单可能不全" not in (await run("查码 FRESH"))[0]
    assert "未做标记" in (await run("已领 DUAL"))[0]
    assert "未修改" in (await run("已领 DUAL 星铁 国服"))[0]
    assert "DUAL" not in (await run("已领列表 星铁 国际服"))[0]
    assert "已标记" in (await run("已领 DUAL 星铁 国际服"))[0]
    assert "清单可能不全" in (await run("未领 星铁"))[0]
    assert "清单可能不全" not in (await run("未领 星铁 国际服"))[0]
    assert "清单可能不全" in (await run("已领列表 星铁"))[0]
    assert "已标记" in (await run("已领 FRESH"))[0]
    assert "清单可能不全" not in (await run("今日 仅维护 星铁 text"))[0]
    await run("sub 星铁国际服")
    assert "清单可能不全" not in (await run("今日 text"))[0]
    assert "清单可能不全" in (await run("今日 全部 text"))[0]


async def test_briefing_commands_subscriptions_and_fallback(runner):
    plugin, ev, run = runner
    await run("sub 星铁国服")
    plugin.html_render = AsyncMock(return_value="https://example.org/radar.jpg")
    assert (await run("今日 light"))[0].startswith("[IMAGE:")
    html = plugin.html_render.await_args.args[0]
    assert "theme-light" in html and "DUAL" in html and "CNONLY" not in html
    assert "当前订阅" in (await run("today text"))[0]
    assert "CNONLY" in (await run("今日 全部 text"))[0]
    assert "暂无可用数据" in (await run("今日 国际服 text"))[0]
    details, pure = await run("临期 7天")
    assert "星铁" in details and "国际服" not in details and pure == "DUAL"
    details, pure = await run("临期 7天 全部")
    assert pure == "NEARER\nCNONLY\nDUAL"
    assert details.count("DUAL") == 2  # retain rewards per server
    assert "仅限 PC" in (await run("查码 fresh"))[0]
    assert "未确认" in (await run("维护历史 绝区零"))[0]
    plugin.html_render = AsyncMock(side_effect=RuntimeError("unavailable"))
    assert "新码" in (await run("今日 绝区零"))[0]
    plugin.service.get_data = AsyncMock(side_effect=ValueError("private-token"))
    assert "private-token" not in (await run("今日"))[0]


async def test_claim_commands_private_by_actor_game_region_and_issue(runner, tmp_path):
    plugin, event, run = runner
    event.sender_id = "private-user-id"
    assert "匹配多条" in (await run("已领 DUAL"))[0]
    assert not (tmp_path / "claims.json").exists()
    assert "已标记" in (await run("已领 DUAL 星铁 国服"))[0]
    assert "不重复" in (await run("已领 DUAL 星铁 国服"))[0]
    saved = (tmp_path / "claims.json").read_text(encoding="utf-8")
    assert all(value not in saved for value in ("private-user-id", "DUAL", "qq:group"))
    plugin.claims = ClaimStore(tmp_path)
    assert "DUAL" not in (await run("未领 星铁 国服 text"))[0]
    assert "DUAL" in (await run("未领 星铁 国际服 text"))[0]
    # Group messages remain independent of the member's checkmarks.
    assert "DUAL" in (await run("临期 7天 星铁 国服 text"))[0]
    event.sender_id = "bob"
    assert "DUAL" in (await run("未领 星铁 国服 text"))[0]
    event.sender_id = "private-user-id"
    assert "已撤销" in (await run("撤销 DUAL 星铁 国服"))[0]
    assert "DUAL" in (await run("未领 星铁 国服 text"))[0]
    assert "没有匹配" in (await run("已领 OLDHIST"))[0]
    assert "已清空" in (await run("已领 清空 确认"))[0]
    event.sender_id = ""
    assert "身份" in (await run("已领 FRESH"))[0]


def test_claim_lifecycle_and_damaged_file(tmp_path):
    store = ClaimStore(tmp_path)
    owner = store.owner("qq", "bot", "user")
    with pytest.raises(ValueError, match="身份"):
        store.owner("qq", " ", "user")
    row = code("SAME")
    store.set(owner, row, NOW, undo=False)
    row.rewards = "new"
    row.expire_at = NOW + DAY
    assert store.has(owner, row)
    assert not store.has(store.owner("qq", "bot2", "user"), row)
    assert not store.has(owner, code("SAME", gid="hsr"))
    assert not store.has(owner, code("SAME", age=0))
    store.path.write_text("invalid", encoding="utf-8")
    with pytest.raises(ValueError, match="暂不可读"):
        ClaimStore(tmp_path).set(owner, row, NOW, undo=True)
    assert store.path.read_text() == "invalid"


async def test_claimed_list_is_explicit_in_groups_and_private_by_owner(runner, tmp_path):
    plugin, ev, run = runner
    await run("已领 FRESH")
    await run("已领 DUAL 星铁 国服")
    before = plugin.claims.path.read_bytes()
    plugin.claims = ClaimStore(tmp_path)
    plugin.service.get_data.reset_mock()
    prompt, = await run("已领")
    assert "用 /radar 已领" in prompt and "私聊" in prompt and "FRESH" not in prompt
    plugin.service.get_data.assert_not_awaited()
    await run("sub 星铁国服")
    text, = await run("已领列表")
    assert "DUAL" in text and "FRESH" not in text
    text, = await run("claimed 全部")
    assert "2 条" in text and text.index("DUAL") < text.index("FRESH")
    assert "DUAL" not in (await run("已领列表 全部 星铁 国际服"))[0]
    ev.unified_msg_origin = "qq:FriendMessage:1234"
    assert "FRESH" in (await run("已领"))[0]
    ev.sender_id = "other"
    assert "没有匹配" in (await run("已领列表"))[0]
    assert plugin.claims.path.read_bytes() == before
    ev.sender_id = ""
    assert "身份" in (await run("已领列表"))[0]
    assert "身份" in (await run("未领 临期 7天"))[0]
    assert "NEARER" in (await run("临期 7天"))[0]


@pytest.mark.parametrize("query", [
    "临期 未领 7天", "临期 7天 未领", "未领 临期", "unclaimed 7d expiry", "expiry UNCLAIMED",
])
async def test_unclaimed_deadlines_apply_personal_filter_before_copying(runner, query):
    plugin, ev, run = runner
    await run("已领 NEARER")
    await run("已领 DUAL 星铁 国服")
    details, pure = await run(query)
    assert pure == "CNONLY\nDUAL"
    assert "NEARER" not in details and "无截止时间" not in details
    assert "星铁 · 国际服" in details and "星铁 · 国服" not in details
    assert "2 条" in details and "个人未标记" in details
    await run("sub 星铁国服")
    text, = await run(query)
    assert "都已标记" in text and "DUAL" not in text
    assert "DUAL" in (await run("临期 7天 text"))[0]
    text, = await run(query + " 全部 text")
    assert "CNONLY" in text and "DUAL" in text and "NEARER" not in text
    ev.sender_id = "visitor"
    assert "NEARER" in (await run(query + " 全部"))[0]


async def test_personal_pages_filter_before_pagination_and_preserve_code_tokens(runner):
    plugin, _, run = runner
    data = sample()
    values = ["LIST", "TEXT", "未领", "临期", *(f"CODE{i:02}" for i in range(20))]
    data.games["zzz"].codes = [code(v, expiry=NOW + DAY) for v in values]
    plugin.service.get_data = AsyncMock(return_value=(data, "remote"))
    for value in values[:12]:
        assert "已标记" in (await run(f"已领 {value}"))[0]
    text, = await run("已领列表 绝区零 第2页")
    assert "第 2/2 页" in text and "LIST" in text and "TEXT" in text and "CODE" not in text
    text, pure = await run("临期 1天 未领 绝区零 第2页")
    assert "共 12 条" in text and len(pure.splitlines()) == 2
    assert set(pure.splitlines()) <= set(values[12:])
    assert "共 2 页" in (await run("claimed zzz page 3"))[0]
    assert "1 到 30 天" in (await run("未领 临期 0天"))[0]
    assert "1 到 30 天" in (await run("未领 临期 1天 7天"))[0]


async def test_matching_claims_respect_issue_changes_expiry_and_legacy_fallback(runner):
    plugin, _, run = runner
    data = sample()
    plugin.service.get_data = AsyncMock(return_value=(data, "remote"))
    await run("已领 CNONLY")
    await run("已领 无截止时间")
    await run("已领 ROUND")
    by_code = {c.code: c for c in data.games["zzz"].codes}
    by_code["ROUND"].tags = ["官方重发 2026-12-27 10:00:00"]
    by_code["CNONLY"].expire_at = NOW
    data.games["zzz"].codes.remove(by_code["无截止时间"])
    data._snapshot_notice = "兼容数据，中文码暂无法确认"
    message, = await run("已领列表")
    assert "已过期" in message and "CNONLY" in message
    assert "ROUND" not in message and "中文码暂无法确认" in message
    assert "ROUND" in (await run("未领 text"))[0]
    assert "中文码暂无法确认" in (await run("撤销 无截止时间"))[0]
    data._snapshot_notice = ""
    data.games["zzz"].codes.append(by_code["无截止时间"])
    assert "无截止时间" in (await run("已领列表"))[0]
    assert "已撤销" in (await run("撤销 CNONLY"))[0]
    assert "CNONLY" not in (await run("已领列表"))[0]


async def test_code_pagination_keeps_sort_and_does_not_mutate_data(runner):
    plugin, event, run = runner
    snap = sample()
    snap.games["zzz"].codes = [code(f"ITEM{i:03}", rewards=f"菲林×{i}") for i in range(13)]
    plugin.service.get_data = AsyncMock(return_value=(snap, "cache"))
    header, text = await run("兑换码 绝区零 第2页 text")
    assert "2/2" in header and text.count("ITEM") == 3 and "ITEM000" in text
    assert "ITEM012" not in text
    assert "共 2 页" in (await run("codes zzz page 3"))[0]
    assert (await run("codes zzz text"))[0].count("ITEM") == 13


def test_cli_replay_and_now_are_distinct_and_read_only(tmp_path, monkeypatch):
    data = sample()
    path = tmp_path / "latest_v2.json"
    initial = data.model_dump_json()
    path.write_text(initial, encoding="utf-8")
    dest = tmp_path / "card.html"
    monkeypatch.setattr("src.main.now_cn", lambda: NOW + DAY)
    command = ["--snapshot", str(path), "--export-codes-html", str(dest)]
    assert cli(command) == 0
    assert "CNONLY" not in dest.read_text()
    assert cli([*command, "--card-time", "snapshot"]) == 0
    assert "CNONLY" in dest.read_text()
    assert cli(["--snapshot", str(path), "--export-today-html", str(dest)]) == 0
    assert "今日雷达" in dest.read_text()
    assert cli(["--snapshot", str(path), "--export-today-html", str(path)]) == 2
    assert path.read_text(encoding="utf-8") == initial


def test_lookup_suspended_entry_has_one_clear_dispute_notice_and_no_expiry_claim():
    row = code("CHECK2026", status="expired", tags=["来源冲突暂缓", "直播"])
    data = RadarData(generated_at=NOW, games={"zzz": GameData(name="绝区零", codes=[row])})
    response = briefing.lookup(data, row.code, NOW)
    assert response.count("暂缓") == 1
    assert "暂缓推荐" in response and "直播" in response
    assert "已过期" not in response


def _busy_day():
    game = GameData(
        name="绝区零",
        codes=[code(f"DAYCN{i:02}", age=0) for i in range(13)]
        + [code(f"DAYGL{i:02}", age=0, server="global") for i in range(7)],
        maintenance=[window(offset=90 + i * 60) for i in range(7)],
    )
    return RadarData(generated_at=NOW, games={"zzz": game})


def test_today_pagination_keeps_global_priority_and_does_not_drop_equal_rank_entries():
    data = _busy_day()
    expected = briefing.code_list(data, NOW)
    pages = [briefing.today(data, NOW, "全部游戏", page=i) for i in range(1, 6)]
    assert [len(p.rows) for p in pages] == [6, 6, 6, 6, 3]
    assert [p.more for p in pages] == [21, 15, 9, 3, 0]
    rows = [r for p in pages for r in p.rows]
    assert all(not r.code for r in rows[:7])
    assert [r.code for r in rows[7:]] == [c.code for c in expected]
    assert all(p.headline == pages[0].headline for p in pages)
    assert pages[0].page_note.endswith("/radar 今日 第2页")
    assert pages[-1].page_note == "第 5/5 页"
    for page in (0, 6):
        with pytest.raises(ValueError, match="共 5 页"):
            briefing.today(data, NOW, "全部游戏", page=page)


async def test_today_next_commands_keep_subscription_server_and_output_flags(runner):
    plugin, _, run = runner
    plugin.service.get_data.return_value = (_busy_day(), "cache")
    await run("sub 绝区零国服")
    first, = await run("今日 仅兑换码 text")
    assert "第 1/3 页" in first and "DAYGL" not in first and "维护" not in first
    second = "今日 仅兑换码 第2页 text"
    assert "/radar " + second in first
    middle, = await run(second)
    last, = await run("今日 仅兑换码 第3页 text")
    assert "第 2/3 页" in middle and "第 3/3 页" in last
    assert "DAYGL" not in middle + last
    assert all((first + middle + last).count(f"DAYCN{i:02}") == 1 for i in range(13))
    assert "共 3 页" in (await run("今日 仅兑换码 第4页 text"))[0]
    all_regions, = await run("today 全部 绝区零 国际服 text")
    command = "今日 全部 绝区零 国际服 第2页 text"
    assert "/radar " + command in all_regions
    global_last, = await run(command)
    assert "DAYCN" not in global_last and global_last.count("DAYGL") == 1
    assert "第 2/2 页" in global_last
    notices, = await run("今日 仅维护 text")
    assert "/radar 今日 仅维护 第2页 text" in notices and "DAYCN" not in notices
    tail, = await run("今日 仅维护 page 2 text")
    assert "第 2/2 页" in tail and "DAYCN" not in tail and "即将维护" in tail
    assert "一次请选择" in (await run("今日 仅维护 仅兑换码"))[0]
    assert "页码从 1 开始" in (await run("今日 第0页"))[0]


async def test_today_card_next_command_preserves_light_theme_and_topic(runner):
    plugin, _, run = runner
    plugin.service.get_data.return_value = (_busy_day(), "direct")
    plugin.html_render = AsyncMock(return_value="https://example.invalid/today.jpg")
    await run("今日 仅兑换码 全部 国际服 light")
    first = plugin.html_render.await_args.args[0]
    command = "今日 仅兑换码 全部 国际服 第2页 light"
    assert "/radar " + command in first and first.count("DAYGL") == 6
    await run(command)
    second = plugin.html_render.await_args.args[0]
    assert 'class="theme-light"' in second and "第 2/2 页" in second
    assert second.count("DAYGL") == 1 and "DAYCN" not in second


def test_daily_summary_keeps_its_topic_and_sends_only_the_first_page():
    data = _busy_day()
    for topic, options in (("仅维护", {"codes": False}), ("仅兑换码", {"maintenance": False})):
        result = briefing.today(data, NOW, "当前订阅", **options)
        text = result.text(NOW)
        assert f"/radar 今日 {topic} 第2页" in text and len(result.rows) == 6
        assert all(bool(r.code) == (topic == "仅兑换码") for r in result.rows)


def test_today_cli_pages_are_read_only_and_reject_out_of_range_or_unrelated_exports(tmp_path):
    path = tmp_path / "latest_v2.json"
    initial = _busy_day().model_dump_json()
    path.write_text(initial, encoding="utf-8")
    dest = tmp_path / "card.html"
    command = [
        "--snapshot", str(path), "--export-today-html", str(dest), "--card-time", "snapshot",
        "--game", "绝区零", "--server", "国际服",
    ]
    assert cli(command) == 0
    first = dest.read_text(encoding="utf-8")
    assert "/radar 今日 全部 绝区零 国际服 第2页" in first and first.count("DAYGL") == 6
    assert cli([*command, "--today-page", "2"]) == 0
    second = dest.read_text(encoding="utf-8")
    assert "第 2/2 页" in second and second.count("DAYGL") == 1
    assert "DAYCN" not in first + second
    for page in ("0", "-1", "3"):
        assert cli([*command, "--today-page", page]) == 2
    assert cli(["--today-page", "1"]) == 2
    assert cli(["--today-page", "1", "--export-help-html", str(dest)]) == 2
    assert dest.read_text(encoding="utf-8") == second
    assert path.read_text(encoding="utf-8") == initial
