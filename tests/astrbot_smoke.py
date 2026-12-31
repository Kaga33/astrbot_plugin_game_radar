"""Run a release ZIP in an isolated AstrBot environment against a loopback OneBot API.

This is an opt-in host integration check, separate from the project's pytest environment.
Run as a new process with an existing AstrBot installation. See CONTRIBUTING.md.
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import os
import sys
import tempfile
from contextlib import asynccontextmanager, chdir, nullcontext
from datetime import timedelta
from importlib.metadata import version
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zipfile import ZipFile

NAME = "astrbot_plugin_game_radar"
MODULE = f"data.plugins.{NAME}.main"
GOOD = 555001
BAD = 555002


def only_loopback(event: str, args: tuple) -> None:
    if event == "socket.connect" and isinstance(args[1], tuple) and args[1][0] != "127.0.0.1":
        raise PermissionError("The integration check can only connect to its local fixtures")


@asynccontextmanager
async def local_api():
    from aiohttp import web

    packets = []
    state = SimpleNamespace(
        snapshot={}, outcome="ok", packets=packets,
        received=asyncio.Event(), release=asyncio.Event(), requests=0,
        syncing=asyncio.Event(), resume=asyncio.Event(),
    )

    async def serve(_):
        state.requests += 1
        if state.outcome == "slow_snapshot":
            state.syncing.set()
            await state.resume.wait()
        return web.json_response(state.snapshot)

    async def receive(request):
        action = request.match_info["action"]
        body = await request.json()
        target = int(body.get("group_id") or body["user_id"])
        packets.append((target, action, body))
        if target == BAD and state.outcome == "failed":
            return web.json_response({"status": "failed", "retcode": 100})
        if target == BAD and (
            (state.outcome == "timeout" and action == "send_group_forward_msg")
            or (state.outcome == "intro_timeout" and action == "send_group_msg")
        ):
            await asyncio.sleep(1.5)
        if target == GOOD and state.outcome == "pause" and action == "send_group_forward_msg":
            state.received.set()
            await state.release.wait()
        return web.json_response(
            {"status": "ok", "retcode": 0, "data": {"message_id": len(packets)}},
        )

    app = web.Application()
    app.router.add_get("/latest_v2.json", serve)
    app.router.add_post("/{action}", receive)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        state.url = f"http://127.0.0.1:{runner.addresses[0][1]}"
        yield state
    finally:
        await runner.cleanup()


async def install(manager, star_map, archive, previous):
    """Use disposable uploads. AstrBot 3 uses the basename as the module name."""
    upload = Path.cwd() / "data" / "temp" / f"{NAME}.zip"

    async def send(path):
        with ZipFile(path) as release:
            for name in release.namelist():
                if not name.startswith(NAME + "/") or ".." in Path(name).parts:
                    raise ValueError(f"Unexpected file in release: {name}")
        upload.write_bytes(path.read_bytes())
        result = await manager.install_plugin_from_file(str(upload))
        assert result and result["name"] == NAME and result["repo"].endswith(NAME)

    if previous is None:
        await send(archive)
        return

    await send(previous)
    old = star_map[MODULE].star_cls
    assert not old.enable_push and old._push_task is None
    room = "qa_qq:GroupMessage:7771111"
    old.subscriptions.subscribe_targets(room, {"arknights": ["cn"], "nikke": ["global"]})
    has_settings = hasattr(old.subscriptions, "configure")
    if has_settings:
        old.subscriptions.configure(room, "免打扰 23:00-07:00", sys.modules[MODULE].now_cn())
        old.subscriptions.subscribe_targets("qa_qq:GroupMessage:7772222", {"blue_archive": ["jp"]})
    expected = old.subscriptions.list_target_details()
    state = old.data_dir / "subscriptions.json"
    before = state.read_bytes()
    prior_task = None
    if previous == archive:
        # Re-uploading this build also exercises v3's cached-class load path.
        old.enable_push = True
        old._ensure_push_task()
        prior_task = old._push_task
        await asyncio.sleep(0)
        assert prior_task is not None and not prior_task.done()
    await send(archive)
    if prior_task is not None:
        assert prior_task.done() and old._push_task is None
        assert not star_map[MODULE].star_cls.enable_push
        assert star_map[MODULE].star_cls._push_task is None
        print("Reinstall OK: prior push task stopped during upload")
    if version("astrbot").startswith("3."):
        # Earlier builds can stay cached after an upload. Only enable a
        # running push task above when the old code has the handover guard.
        loaded, error = await manager.reload(NAME)
        assert loaded, error
    current = star_map[MODULE].star_cls
    assert current is not old and current.data_dir == old.data_dir
    assert state.read_bytes() == before
    assert current.subscriptions.list_target_details() == expected
    if has_settings:
        assert "23:00" in current.subscriptions.preferences(room).text(False)
    for target in expected:
        current.subscriptions.unsubscribe_targets(target, None)
    print(f"Upgrade OK: {len(expected)} subscriptions preserved, settings={has_settings}")


async def load_plugin(api, config, db, archive, previous):
    from aiocqhttp import CQHttp
    from astrbot.api.star import Context
    from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_platform_adapter import (
        AiocqhttpAdapter,
    )
    from astrbot.core.provider.register import llm_tools
    from astrbot.core.star import star_manager
    from astrbot.core.star.star_manager import PluginManager, star_handlers_registry, star_map

    queue = asyncio.Queue()
    adapter = AiocqhttpAdapter(
        {"id": "qa_qq", "type": "aiocqhttp", "ws_reverse_host": "127.0.0.1",
         "ws_reverse_port": 0},
        {"unique_session": False}, queue,
    )
    adapter.bot = CQHttp(api_root=api.url, api_timeout_sec=0.5, import_name="aiocqhttp")
    services = {
        "provider_manager": SimpleNamespace(llm_tools=llm_tools),
        "platform_manager": SimpleNamespace(platform_insts=[adapter]),
        "astrbot_config_mgr": SimpleNamespace(get_conf=lambda _: config),
        "conversation_manager": None, "message_history_manager": None,
        "persona_manager": None, "knowledge_base_manager": None, "cron_manager": None,
    }
    params = inspect.signature(Context).parameters
    ctx = Context(queue, config, db, **{k: v for k, v in services.items() if k in params})
    manager = PluginManager(ctx, config)
    assert Path(manager.plugin_store_path).resolve() == (Path.cwd() / "data/plugins").resolve()
    # Exercise the WebUI installation path without letting the host report metrics.
    metric = getattr(star_manager, "Metric", None)
    with patch.object(metric, "upload", new=AsyncMock()) if metric else nullcontext():
        await install(manager, star_map, archive, previous)
    meta = star_map[MODULE]
    assert meta.name == meta.root_dir_name == NAME and meta.star_cls is not None
    handlers = [h for h in star_handlers_registry if h.handler_module_path == MODULE]
    assert {"cmd_radar", "cmd_maintenance", "cmd_codes"} <= {h.handler_name for h in handlers}
    assert any(t.name == "query_game_radar" and t.active for t in llm_tools.func_list)
    print(f"AstrBot {version('astrbot')} | aiocqhttp {version('aiocqhttp')} | {meta.version}")
    return meta.star_cls, adapter, handlers


async def route(adapter, handlers, command, *, group=GOOD, uid=777001, private=False, admin=False):
    from aiocqhttp import Event
    from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
        AiocqhttpMessageEvent,
    )

    raw = Event(
        self_id=999001, user_id=uid, message_id=10001, time=1, post_type="message",
        message_type="private" if private else "group",
        sub_type="friend" if private else "normal", sender={"user_id": uid, "nickname": "QA"},
        message=[{"type": "text", "data": {"text": "/" + command}}], raw_message="/" + command,
    )
    if not private:
        raw["group_id"] = group
    msg = await adapter.convert_message(raw)
    event = AiocqhttpMessageEvent(
        msg.message_str.removeprefix("/"), msg, adapter.meta(), msg.session_id, adapter.bot,
    )
    event.is_at_or_wake_command = True
    event.role = "admin" if admin else "member"
    for handler in handlers:
        if not handler.event_filters or not handler.event_filters[0].filter(event, adapter.config):
            continue
        async for reply in handler.handler(event, **(event.get_extra("parsed_params") or {})):
            await event.send(reply)
        return event.unified_msg_origin
    raise AssertionError(f"Command not recognized: {command}")


async def verify(root, api, plugin, adapter, handlers):
    module = sys.modules[MODULE]
    now = module.now_cn()
    assert plugin.data_dir == root / "data" / "plugin_data" / NAME
    assert not plugin.enable_push and plugin._push_task is None
    plugin.service.fetch_mode = "remote"
    plugin.service.data_urls = [api.url + "/latest.json"]
    # Supply an offline image. Both AstrBot's image conversion and OneBot encoding are real.
    image = root / "data" / "plugins" / NAME / "logo.png"
    plugin.html_render = AsyncMock(return_value=str(image))
    rows = []
    api.snapshot = {
        "generated_at": now.isoformat(), "games": {"zzz": {"name": "绝区零", "codes": rows}},
    }

    def add(code):
        rows.append({
            "game_id": "zzz", "server": "cn", "code": code,
            "first_seen_at": now.isoformat(), "updated_at": now.isoformat(),
            "expire_at": (now + timedelta(hours=20)).isoformat(), "rewards": "菲林×60",
        })

    async def command(text, **options):
        api.packets.clear()
        await route(adapter, handlers, text, **options)
        assert api.packets
        return "\n".join(
            segment["data"]["text"] for _, _, body in api.packets
            for segment in body.get("message", []) if segment["type"] == "text"
        )

    await plugin.service.get_data(force_refresh=True)
    checks = api.requests
    assert "权限不足" in await command("radar doctor 来源")
    report = await command("radar doctor 来源", admin=True)
    assert "候选 1 完整快照" in report and "100%" in report and api.url not in report
    assert "暂无该游戏的直采记录" in await command("radar 诊断 来源 星铁", admin=True)
    assert api.requests == checks and (plugin.data_dir / "source_health.json").is_file()
    for gid in (GOOD, BAD):
        assert "已为当前会话订阅" in await command("radar sub 绝区零国服", group=gid)
    failed = next(k for k in plugin.subscriptions.targets if k.endswith(f":{BAD}"))
    api.packets.clear()
    assert await plugin._push_once() == 0 and not api.packets
    add("CHECK101")
    add("CHECK102")
    # Hold the actual snapshot HTTP response. Several interactive commands
    # must share it without treating old data as a completed new refresh.
    api.outcome = "slow_snapshot"
    before = api.requests
    try:
        with patch.object(module, "_CARD_DATA_TIMEOUT_SECONDS", 0.05):
            assert "后台正在同步" in await command("radar refresh", admin=True)
            await asyncio.wait_for(api.syncing.wait(), 2)
            pending = plugin._sync_task
            assert pending is not None and not pending.done()
            assert "后台同步进行中" in await command("radar doctor", admin=True)
            cached = await command("radar 今日 text")
            assert "缓存" in cached and "CHECK101" not in cached
            assert "缓存" in await command("兑换码 绝区零 国服 text")
            assert api.requests == before + 1
            api.packets.clear()
    finally:
        api.resume.set()
        api.outcome = "ok"
    await asyncio.wait_for(pending, 3)
    assert not api.packets and api.requests == before + 1
    assert "今日雷达" in await command("radar 今日 text")
    assert "CHECK102" in await command("radar 临期 1天")
    assert "权限不足" in await command("radar doctor")
    assert "已标记" in await command("radar 已领 CHECK101", private=True)
    assert "CHECK101" in await command("radar 已领", private=True)
    assert "CHECK101" in await command("radar 已领列表 绝区零", private=True)
    assert "CHECK101" not in await command("radar 已领列表", private=True, uid=777002)
    assert "私聊" in await command("radar 已领")
    due = await command("radar 临期 1天 未领", private=True)
    assert "CHECK102" in due and "CHECK101" not in due
    assert "CHECK101" in await command("radar 临期 1天")
    assert "CHECK101" not in await command("radar 未领 text", private=True)
    assert "CHECK101" in await command("radar 未领 text", private=True, uid=777002)
    assert "已撤销" in await command("radar 撤销 CHECK101", private=True)
    assert "CHECK101\nCHECK102" in await command("兑换码 绝区零 国服", private=True)
    assert all(target == 777001 for target, _, _ in api.packets)
    assert api.packets[0][2]["message"][0]["type"] == "image"
    await command("兑换码 绝区零 国服")
    assert len(api.packets) == 2 and api.packets[1][1] == "send_group_forward_msg"
    nodes = [entry["data"]["content"][0] for entry in api.packets[1][2]["messages"]]
    assert nodes[0]["type"] == "image"
    assert [node["data"]["text"] for node in nodes[1:]] == ["CHECK101", "CHECK102"]

    # The host should send a single copy line in private, but preserve separate
    # server labels in group nodes. Simulate a missing CN listing afterwards.
    view = plugin.service.cached_view().model_copy(deep=True)
    tokens = view.games["zzz"].codes
    other = next(row for row in tokens if row.code == "CHECK101").model_copy(
        update={"server": "global", "rewards": "菲林×30"},
    )
    tokens.append(other)
    with patch.object(plugin.service, "get_data", AsyncMock(return_value=(view, "direct"))):
        private = await command("兑换码 绝区零", private=True)
        assert private.splitlines() == ["CHECK101", "CHECK102"]
        await command("兑换码 绝区零")
        nodes = api.packets[1][2]["messages"]
        assert len(nodes) == 4
        assert [n["data"]["content"][0]["data"]["text"] for n in nodes[1:]].count("CHECK101") == 2
        view._code_gaps = {("zzz", "cn"): "绝区零"}
        await command("兑换码 绝区零 国服", private=True)
        assert "收录 2 条" in plugin.html_render.await_args.args[0]
        tokens[:] = [other]
        assert "清单可能不全" in await command("兑换码 绝区零 国服", private=True)
        assert "清单可能不全" not in await command("兑换码 绝区零 国际服 text")
        assert "未做标记" in await command("radar 已领 CHECK101", private=True)
        assert "已标记" in await command("radar 已领 CHECK101 绝区零 国际服", private=True)
        assert "已撤销" in await command("radar 撤销 CHECK101 绝区零 国际服", private=True)

    with patch.object(module, "now_cn", lambda: now):
        api.outcome = "failed"
        api.packets.clear()
        assert await plugin._push_once() == 1
        assert len(plugin.subscriptions.delivery[failed].pending) == 2
        plugin.subscriptions = module.SubscriptionStore(plugin.data_dir, clock=lambda: now)
        api.outcome = "ok"
        refused = await command("radar doctor", group=BAD, admin=True)
        assert "明确拒收" in refused and "下次补发最早" in refused
        assert str(GOOD) not in refused and "CHECK101" not in refused
        accepted = await command("radar doctor", admin=True)
        assert "宿主返回成功" in accepted and "明确拒收" not in accepted
        assert str(BAD) not in accepted and "下次补发" not in accepted
        now += timedelta(minutes=1)
        api.packets.clear()
        assert await plugin._push_once() == 1
        assert [(to, op) for to, op, _ in api.packets] == [(BAD, "send_group_forward_msg")]
        assert not plugin.subscriptions.delivery[failed].pending
        recovered = await command("radar doctor", group=BAD, admin=True)
        assert "第 1 次补发 · 宿主返回成功" in recovered and "下次补发" not in recovered

        add("CHECK103")
        api.outcome = "timeout"
        api.packets.clear()
        assert await plugin._push_once() == 1
        assert [op for to, op, _ in api.packets if to == BAD] == [
            "send_group_msg", "send_group_forward_msg",
        ]
        assert plugin.subscriptions.delivery[failed].uncertain == 1
        api.outcome = "ok"
        uncertain = await command("radar doctor", group=BAD, admin=True)
        assert "结果未知 1 批" in uncertain and "下次补发" not in uncertain
        now += timedelta(minutes=6)
        api.packets.clear()
        assert await plugin._push_once() == 0 and not api.packets

        # Stop after the first group's forward reached the HTTP listener but before
        # it replied. Only the second group should be eligible after a store reload.
        add("CHECK104")
        api.outcome = "pause"
        plugin._push_task = asyncio.create_task(plugin._push_once())
        try:
            await asyncio.wait_for(api.received.wait(), 5)
            await plugin.terminate()
        finally:
            api.release.set()
            api.outcome = "ok"
        assert [to for to, _, _ in api.packets] == [GOOD, GOOD]
        plugin.subscriptions = module.SubscriptionStore(plugin.data_dir, clock=lambda: now)
        api.packets.clear()
        assert await plugin._push_once() == 1
        assert [(to, op) for to, op, _ in api.packets] == [
            (BAD, "send_group_msg"), (BAD, "send_group_forward_msg"),
        ]
        assert api.packets[-1][2]["messages"][1]["data"]["content"][0]["data"]["text"] == "CHECK104"
        api.packets.clear()
        assert await plugin._push_once() == 0 and not api.packets

        # A separate intro carries no codes. A timeout on it must leave exactly
        # one forward for the affected group, without repeating the intro.
        add("CHECK105")
        api.outcome = "intro_timeout"
        assert await plugin._push_once() == 1
        assert [(to, op) for to, op, _ in api.packets] == [
            (GOOD, "send_group_msg"), (GOOD, "send_group_forward_msg"), (BAD, "send_group_msg"),
        ]
        api.outcome = "ok"
        now += timedelta(minutes=1)
        plugin.subscriptions = module.SubscriptionStore(plugin.data_dir, clock=lambda: now)
        api.packets.clear()
        assert await plugin._push_once() == 1
        assert [(to, op) for to, op, _ in api.packets] == [(BAD, "send_group_forward_msg")]
        assert api.packets[0][2]["messages"][1]["data"]["content"][0]["data"]["text"] == "CHECK105"
        api.packets.clear()
        assert await plugin._push_once() == 0 and not api.packets

        plugin.group_admin_only = True
        assert "权限不足" in await command("radar unsub")
        assert "权限不足" in await command("radar 推送设置 暂停")
        assert "日服" in await command("radar sub 蔚蓝档案日服", admin=True)
        assert "23:00" in await command("radar 推送设置 免打扰 23:00-07:00", admin=True)
        assert "60 秒" in await command("radar unsub", admin=True)
        assert "确认无效" in await command("radar unsub 确认", uid=777002, admin=True)
        assert "已清空" in await command("radar unsub 确认", admin=True)
        assert list(plugin.subscriptions.targets) == [failed]
        assert "已为当前会话订阅" in await command("radar sub 绝区零国服", private=True)
        assert "已清空" in await command("radar unsub", private=True)
        assert list(plugin.subscriptions.targets) == [failed]
        print("OK: plugin, group/DM, claims, refusal, reload, retry, timeout, doctor, ACL")


async def run(root, archive, previous):
    from astrbot.core import astrbot_config, db_helper

    if hasattr(db_helper, "initialize"):
        await db_helper.initialize()
    try:
        async with local_api() as api:
            plugin, adapter, handlers = await load_plugin(
                api, astrbot_config, db_helper, archive, previous,
            )
            try:
                await verify(root, api, plugin, adapter, handlers)
            finally:
                await plugin.terminate()
    finally:
        if hasattr(db_helper, "engine"):
            await db_helper.engine.dispose()
        elif hasattr(db_helper, "conn"):
            # AstrBot 3 holds a SQLite file handle until explicitly closed on Windows.
            db_helper.conn.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path, help="Trusted ZIP built from this checkout")
    parser.add_argument("--upgrade-from", type=Path, help="Trusted earlier ZIP, same layout")
    args = parser.parse_args()
    archive = args.archive.resolve()
    previous = args.upgrade_from.resolve() if args.upgrade_from else None
    if not __debug__:
        parser.error("Run without -O so all checks execute")
    sys.addaudithook(only_loopback)
    with tempfile.TemporaryDirectory(prefix="radar-host-") as tmp, chdir(tmp):
        root = Path(tmp).resolve()
        os.environ.update(
            ASTRBOT_ROOT=str(root), ASTRBOT_RELOAD="0", NO_PROXY="127.0.0.1",
            PIP_NO_INDEX="1", UV_OFFLINE="1",
        )
        sys.path.insert(0, str(root))
        for subdir in ("config", "temp", "plugins"):
            (root / "data" / subdir).mkdir(parents=True)
        asyncio.run(run(root, archive, previous))


if __name__ == "__main__":
    main()
