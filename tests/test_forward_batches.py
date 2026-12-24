from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from test_astrbot_plugin import (
    _collect,
    _extract_forward_nodes,
    _install_astrbot_stubs,
    _load_plugin_as_package,
)

from src.config import now_cn
from src.models import GameData, RadarData, RedeemCode


def _setup(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, count: int, *, multi: bool = False):
    sent = _install_astrbot_stubs(monkeypatch, tmp_path)
    module = _load_plugin_as_package(monkeypatch)
    plugin = module.GameRadarPlugin(module.Context())
    event = module.AstrMessageEvent()
    now = now_cn()
    games = {"zzz": GameData(name="绝区零")}
    if multi:
        games["genshin"] = GameData(name="原神")
    for rank in range(count, 0, -1):
        gid = "genshin" if multi and rank > count // 2 else "zzz"
        currency = "原石" if gid == "genshin" else "菲林"
        games[gid].codes.append(
            RedeemCode(
                code=f"BATCH{rank:04}",
                game_id=gid,
                rewards=f"{currency}×{count + 1 - rank}",
                first_seen_at=now,
                updated_at=now,
            )
        )
    data = RadarData(generated_at=now, games=games)

    async def get_data(*, force_refresh=False):
        return data, "cache"

    async def render(*args, **kwargs):
        return "https://example.invalid/card.jpg"

    plugin.service.get_data = get_data
    plugin.html_render = render
    plugin.subscriptions.subscribe_targets(
        event.unified_msg_origin,
        {gid: ["cn"] for gid in games},
        platform_name="aiocqhttp",
        self_id=event.self_id,
    )
    plugin.subscriptions.compute_push_payloads(RadarData(generated_at=now))
    expected = [f"BATCH{rank:04}" for rank in range(1, count + 1)]
    return plugin, event, sent, expected


def _check_batches(chains: list[Any], expected: list[str]) -> None:
    groups = [_extract_forward_nodes(chain) for chain in chains]
    assert groups[0][0][2].startswith("[IMAGE:")
    groups[0] = groups[0][1:]
    assert len(groups) == (len(expected) + 49) // 50
    assert all(0 < len(group) <= 50 for group in groups)
    rows = [row for group in groups for row in group]
    assert [row[2] for row in rows] == expected
    for rank, (uin, sender, _) in enumerate(rows, 1):
        assert uin == "10086"
        assert sender.startswith(f"#{rank} ")


@pytest.mark.parametrize("count", [50, 51, 100, 101])
async def test_group_queries_batch_without_truncation(monkeypatch, tmp_path, count):
    plugin, event, sent, expected = _setup(monkeypatch, tmp_path, count)
    for query in (plugin.cmd_codes, plugin.radar_status):
        results = await _collect(query(event, "绝区零"))
        assert f"{count} 个有效兑换码" in results[0]
        _check_batches(results[1:], expected)
    assert not sent

    event.unified_msg_origin = "qq:FriendMessage:123"
    private = await _collect(plugin.cmd_codes(event, "绝区零"))
    assert len(private) == 2 and private[0].startswith("[IMAGE:")
    assert private[1].splitlines() == expected


async def test_multi_game_push_and_tool_send_all_ranked_nodes(monkeypatch, tmp_path):
    plugin, event, sent, expected = _setup(monkeypatch, tmp_path, 107, multi=True)
    assert await plugin._push_once() == 1
    assert "107 个有效兑换码" in sent[0][1].parts[0]
    _check_batches([chain.chain for _, chain in sent[1:]], expected)
    assert await plugin._push_once() == 0

    sent.clear()
    result = await plugin.query_game_radar(event, topic="codes")
    assert "全部 107 个有效兑换码" in result and "切勿逐条复述" in result
    _check_batches([chain.chain for _, chain in sent], expected)


@pytest.mark.parametrize("during", ["render", "intro", "batch", "rejected"])
async def test_withdrawal_shrinks_onebot_queue_without_replaying_batches(
    monkeypatch, tmp_path, during
):
    plugin, event, sent, expected = _setup(monkeypatch, tmp_path, 107, multi=True)
    umo = event.unified_msg_origin
    original = plugin.context.send_message
    renders = []
    changed = False

    def withdraw():
        nonlocal changed
        changed = True
        plugin.subscriptions.unsubscribe(umo, ["genshin"])

    async def render(html, *args, **kwargs):
        renders.append(html)
        if during == "render" and not changed:
            withdraw()
        return f"https://example.invalid/{len(renders)}.jpg"

    async def send(target, chain):
        if not changed and during == "rejected" and len(sent) == 1:
            withdraw()
            return False
        await original(target, chain)
        if (during == "intro" and len(sent) == 1) or (during == "batch" and len(sent) == 2):
            withdraw()

    plugin.html_render = render
    plugin.context.send_message = send
    assert await plugin._push_once() == 1 and changed
    assert await plugin._push_once() == 0
    assert len(sent) == 3
    if during == "render":
        assert "53 个有效兑换码" in sent[0][1].parts[0] and "原神" not in sent[0][1].parts[0]
    groups = [_extract_forward_nodes(msg.chain) for _, msg in sent[1:]]
    overview = groups[0].pop(0)[2]
    if during in ("render", "intro"):
        assert "BATCH0107" in renders[0] and "BATCH0107" not in renders[1]
        assert "2.jpg" in overview
    if during == "rejected":
        assert "BATCH0053" in overview and "BATCH0054" not in overview
    rows = groups[0] + groups[1]
    assert [row[2] for row in rows] == expected[:53]
    assert [row[1].split()[0] for row in rows] == [f"#{i}" for i in range(1, 54)]


@pytest.mark.parametrize("target", ["query", "push", "llm"])
async def test_only_rejected_batch_falls_back_to_text(monkeypatch, tmp_path, target):
    plugin, event, sent, expected = _setup(monkeypatch, tmp_path, 103)
    from astrbot.api.message_components import Nodes

    def reject_middle(chain):
        if isinstance(chain[0], Nodes) and chain[0].nodes[0].name.startswith("#51 "):
            raise RuntimeError("middle batch rejected")

    if target == "query":

        def build(chain):
            reject_middle(chain)
            return chain

        event.chain_result = build
        results = await _collect(plugin.cmd_codes(event))
        chains = results[1:]
    else:
        orig_send = plugin.context.send_message

        async def send(umo, chain):
            reject_middle(chain.chain)
            await orig_send(umo, chain)

        plugin.context.send_message = send
        if target == "push":
            assert await plugin._push_once() == 1
            assert "新增" in sent.pop(0)[1].parts[0]
        else:
            result = await plugin.query_game_radar(event, topic="codes")
            assert "已直接发送" in result
            assert "已通过合并转发卡片" not in result
        chains = [chain.parts[0] if chain.parts else chain.chain for _, chain in sent]

    assert len(chains) == 3
    first = _extract_forward_nodes(chains[0])
    assert first[0][2].startswith("[IMAGE:")
    assert [row[2] for row in first[1:]] == expected[:50]
    assert chains[1].splitlines() == expected[50:100]
    assert [row[2] for row in _extract_forward_nodes(chains[2])] == expected[100:]


async def test_partial_withdrawal_during_external_card_does_not_duplicate_overview(
    monkeypatch, tmp_path,
):
    plugin, _, sent, expected = _setup(monkeypatch, tmp_path, 107, multi=True)
    from astrbot.api.message_components import Image, Nodes

    original = plugin.context.send_message

    async def send(umo, chain):
        component = chain.chain[0]
        if isinstance(component, Nodes) and isinstance(component.nodes[0].content[0], Image):
            return False
        await original(umo, chain)
        if isinstance(component, Image):
            plugin.subscriptions.unsubscribe(umo, ["genshin"])

    plugin.context.send_message = send
    assert await plugin._push_once() == 1
    assert len(sent) == 4 and isinstance(sent[1][1].chain[0], Image)
    rows = [row for _, msg in sent[2:] for row in _extract_forward_nodes(msg.chain)]
    assert [row[2] for row in rows] == expected[:53]


async def test_last_unsubscribe_and_immediate_resubscribe_discards_queued_push(
    monkeypatch, tmp_path,
):
    plugin, event, sent, _ = _setup(monkeypatch, tmp_path, 51)
    umo = event.unified_msg_origin

    async def render(*args, **kwargs):
        plugin.subscriptions.unsubscribe(umo)
        plugin.subscriptions.subscribe(umo, ["zzz"])
        return "https://example.invalid/discard.jpg"

    plugin.html_render = render
    assert await plugin._push_once() == 0
    assert not plugin.subscriptions.initialized
    assert await plugin._push_once() == 0 and plugin.subscriptions.initialized
    assert not sent


async def test_push_image_rejection_retries_pure_nodes_once(monkeypatch, tmp_path):
    plugin, _, sent, expected = _setup(monkeypatch, tmp_path, 52)
    from astrbot.api.message_components import Image, Nodes

    orig_send = plugin.context.send_message

    async def reject_embedded_image(umo, chain):
        block = chain.chain[0]
        if isinstance(block, Nodes) and isinstance(block.nodes[0].content[0], Image):
            return False
        await orig_send(umo, chain)

    plugin.context.send_message = reject_embedded_image
    assert await plugin._push_once() == 1
    assert len(sent) == 4
    assert "新增" in sent[0][1].parts[0]
    assert isinstance(sent[1][1].chain[0], Image)
    rows = [row for _, msg in sent[2:] for row in _extract_forward_nodes(msg.chain)]
    assert [row[2] for row in rows] == expected


async def test_partial_delivery_does_not_claim_success_or_repeat_prefix(monkeypatch, tmp_path):
    plugin, event, sent, expected = _setup(monkeypatch, tmp_path, 52)
    orig_send = plugin.context.send_message

    async def refuse_after_first(umo, chain):
        if sent:
            raise RuntimeError("connection closed")
        await orig_send(umo, chain)

    plugin.context.send_message = refuse_after_first
    result = await plugin.query_game_radar(event, topic="codes")
    assert "其余 2 个未能发送" in result and "BATCH" not in result
    _check_batches([msg.chain for _, msg in sent], expected[:50])


async def test_group_without_renderer_has_one_text_overview(monkeypatch, tmp_path):
    plugin, event, _, expected = _setup(monkeypatch, tmp_path, 53)
    plugin.html_render = None
    intro, first, tail = await _collect(plugin.radar_codes(event))
    assert "53 个有效兑换码" in intro
    rows = _extract_forward_nodes(first)
    assert rows[0][1] == "有效兑换码总览" and expected[-1] in rows[0][2]
    assert [row[2] for row in rows[1:] + _extract_forward_nodes(tail)] == expected


async def test_group_unavailable_embedded_image_keeps_only_pure_nodes(monkeypatch, tmp_path):
    plugin, event, _, expected = _setup(monkeypatch, tmp_path, 51)
    from astrbot.api.message_components import Image

    monkeypatch.setattr(Image, "fromURL", lambda url: None)
    intro, image, first, tail = await _collect(plugin.cmd_codes(event))
    assert "51 个有效兑换码" in intro and image.startswith("[IMAGE:")
    rows = _extract_forward_nodes(first) + _extract_forward_nodes(tail)
    assert [row[2] for row in rows] == expected
