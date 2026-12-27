from __future__ import annotations

import json
import os
import ssl
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import certifi
import httpx
import pytest
import respx

from src.code_ranking import is_valid_active_code
from src.config import CN_TZ, now_cn
from src.http_client import build_ssl_context, format_http_error, is_http_status
from src.models import GameData, MaintenanceInfo, RadarData, RedeemCode
from src.service import (
    DEFAULT_DATA_URL,
    DEFAULT_FALLBACK_DATA_URL,
    LEGACY_DATA_URL_MAP,
    RadarService,
    SubscriptionStore,
    _parse_data_urls,
    build_codes_forward_bundle,
    count_active_codes,
    derive_jsdelivr_mirror,
    format_codes_message,
    format_games_message,
    format_llm_radar_result,
    format_maintenance_message,
    format_overview_message,
    format_overview_without_codes,
    format_subscriptions_message,
    parse_game_and_server,
    parse_subscription_targets,
    resolve_game_id,
    resolve_server,
)

FIXTURES = Path(__file__).parent / "fixtures"


def test_resolve_game_id_aliases_and_errors() -> None:
    assert resolve_game_id("") is None
    assert resolve_game_id(None) is None
    assert resolve_game_id("all") is None
    assert resolve_game_id("全部") is None
    assert resolve_game_id("鸣潮") == "wuthering_waves"
    assert resolve_game_id("MC") == "wuthering_waves"
    assert resolve_game_id("ww") == "wuthering_waves"
    assert resolve_game_id("绝区零") == "zzz"
    assert resolve_game_id("ZZZ") == "zzz"

    with pytest.raises(ValueError, match="未识别的游戏"):
        resolve_game_id("unknown_game")


async def test_radar_service_remote_cache_and_manual_override(tmp_path: Path) -> None:
    now = now_cn()
    remote_payload = RadarData(
        generated_at=now,
        games={
            "wuthering_waves": GameData(name="鸣潮", codes=[], maintenance=[]),
            "zzz": GameData(
                name="绝区零",
                codes=[
                    RedeemCode(
                        code="REMOTECODE",
                        game_id="zzz",
                        server="cn",
                        rewards="菲林×100",
                        expire_at=now + timedelta(days=2),
                        status="active",
                        first_seen_at=now,
                        updated_at=now,
                    )
                ],
                maintenance=[],
            ),
        },
    ).model_dump(mode="json")

    (tmp_path / "manual_override.json").write_text(
        json.dumps(
            {
                "codes": [
                    {
                        "code": "MANUAL99",
                        "game_id": "wuthering_waves",
                        "rewards": "星声×60",
                    }
                ],
                "maintenance": [],
                "suppress_codes": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    service = RadarService(
        data_dir=tmp_path,
        fetch_mode="remote",
        data_url=DEFAULT_DATA_URL,
        cache_ttl_minutes=15,
    )

    with respx.mock(assert_all_called=True) as mock:
        route = mock.get(DEFAULT_DATA_URL).mock(
            return_value=httpx.Response(200, json=remote_payload)
        )
        data1, src1 = await service.get_data()
        data2, src2 = await service.get_data()

    assert route.call_count == 1
    assert src1 == "remote"
    assert src2 == "cache"
    assert [c.code for c in data1.games["zzz"].codes] == ["REMOTECODE"]
    assert [c.code for c in data1.games["wuthering_waves"].codes] == ["MANUAL99"]
    assert (tmp_path / "cache.json").exists()
    assert {"wuthering_waves", "zzz"}.issubset(data2.games)


@pytest.fixture
def auto_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """Keep the dated CDN fixtures inside both adapter windows, without shipped rules."""
    from src.adapters.wuthering_waves import WutheringWavesAdapter
    from src.adapters.zzz import ZZZAdapter

    now = datetime(2026, 11, 28, 12, 0, tzinfo=CN_TZ)
    monkeypatch.setattr("src.service.now_cn", lambda: now)
    monkeypatch.setattr("src.service.MANUAL_PATH", tmp_path / "shipped.json")
    monkeypatch.setattr(
        "src.service.discover_adapters",
        lambda: [WutheringWavesAdapter, ZZZAdapter],
    )
    menu = json.loads((FIXTURES / "ww_article_menu.json").read_text(encoding="utf-8"))
    maint_art = json.loads((FIXTURES / "ww_maint_article.json").read_text(encoding="utf-8"))
    code_art = json.loads((FIXTURES / "ww_code_article.json").read_text(encoding="utf-8"))
    zzz_ann = json.loads((FIXTURES / "zzz_ann_content.json").read_text(encoding="utf-8"))

    service = RadarService(data_dir=tmp_path, fetch_mode="auto", cache_ttl_minutes=0)

    with respx.mock() as mock:
        remote_routes = [
            mock.get(base.replace("latest.json", filename)).mock(
                return_value=httpx.Response(500)
            )
            for base in (DEFAULT_DATA_URL, DEFAULT_FALLBACK_DATA_URL)
            for filename in ("latest_v2.json", "latest.json")
        ]
        mock.get(
            "https://media-cdn-mingchao.kurogame.com/akiwebsite/website2.0/json/G152/zh/ArticleMenu.json"
        ).mock(return_value=httpx.Response(200, json=menu))
        mock.get(
            "https://media-cdn-mingchao.kurogame.com/akiwebsite/website2.0/json/G152/zh/article/5723.json"
        ).mock(return_value=httpx.Response(200, json=maint_art))
        mock.get(
            "https://media-cdn-mingchao.kurogame.com/akiwebsite/website2.0/json/G152/zh/article/5730.json"
        ).mock(return_value=httpx.Response(200, json=code_art))
        mock.post("https://api.kurobbs.com/forum/list").mock(
            return_value=httpx.Response(200, json={"code": 200, "data": {"postList": []}})
        )
        mock.get(
            "https://announcement-api.mihoyo.com/common/nap_cn/announcement/api/getAnnContent"
        ).mock(return_value=httpx.Response(200, json=zzz_ann))
        mock.get("https://bbs-api.miyoushe.com/post/wapi/userPost").mock(
            return_value=httpx.Response(200, json={"retcode": 0, "data": {"list": []}})
        )
        mock.get("https://bbs-api.miyoushe.com/painter/wapi/getNewsList").mock(
            return_value=httpx.Response(200, json={"retcode": 0, "data": {"list": []}})
        )
        mock.get("https://bbs-api-os.hoyolab.com/community/post/wapi/getNewsList").mock(
            return_value=httpx.Response(200, json={"retcode": 0, "data": {"list": []}})
        )

        yield service, remote_routes


async def test_radar_service_auto_fallbacks_to_direct(auto_fallback) -> None:
    service, _ = auto_fallback
    data, source = await service.get_data()

    assert source == "direct"
    assert len(data.games["wuthering_waves"].maintenance) == 1
    assert len(data.games["zzz"].maintenance) == 1


def test_subscription_store_baseline_and_notifications(tmp_path: Path) -> None:
    now = datetime(2026, 11, 28, 20, 0, tzinfo=CN_TZ)
    store = SubscriptionStore(tmp_path)
    assert store.subscribe("qq:group:1001", ["zzz"]) == ["zzz"]
    assert store.subscribe("qq:group:1002", ["wuthering_waves"]) == ["wuthering_waves"]

    d1 = RadarData(
        generated_at=now,
        games={
            "wuthering_waves": GameData(name="鸣潮", codes=[], maintenance=[]),
            "zzz": GameData(
                name="绝区零",
                codes=[
                    RedeemCode(
                        code="OLDCODE",
                        game_id="zzz",
                        server="cn",
                        status="active",
                        first_seen_at=now,
                        updated_at=now,
                    )
                ],
                maintenance=[],
            ),
        },
    )
    # First run builds baseline without pushing historical codes
    assert store.compute_push_notifications(d1) == {}

    d2 = RadarData(
        generated_at=now,
        games={
            "wuthering_waves": GameData(name="鸣潮", codes=[], maintenance=[]),
            "zzz": GameData(
                name="绝区零",
                codes=[
                    RedeemCode(
                        code="OLDCODE",
                        game_id="zzz",
                        server="cn",
                        status="active",
                        first_seen_at=now,
                        updated_at=now,
                    ),
                    RedeemCode(
                        code="NEWZZZ888",
                        game_id="zzz",
                        server="cn",
                        rewards="菲林×300",
                        status="active",
                        first_seen_at=now,
                        updated_at=now,
                    ),
                ],
                maintenance=[
                    MaintenanceInfo(
                        game_id="zzz",
                        version="3.4",
                        title="3.4维护",
                        start_time=now + timedelta(days=2),
                        end_time=now + timedelta(days=2, hours=5),
                        status="upcoming",
                        updated_at=now,
                    )
                ],
            ),
        },
    )
    pushes = store.compute_push_notifications(d2)
    assert list(pushes.keys()) == ["qq:group:1001"]
    assert "NEWZZZ888" in pushes["qq:group:1001"]
    assert "v3.4" in pushes["qq:group:1001"]

    # Repeated check produces no duplicate notifications
    assert store.compute_push_notifications(d2) == {}

    # Reload from disk and unsubscribe
    reloaded = SubscriptionStore(tmp_path)
    assert reloaded.get_subscriptions("qq:group:1001") == ["zzz"]
    assert reloaded.unsubscribe("qq:group:1001") == []
    assert reloaded.get_subscriptions("qq:group:1001") == []


def test_chat_formatters() -> None:
    now = datetime(2026, 11, 28, 22, 0, tzinfo=CN_TZ)
    data = RadarData(
        generated_at=now,
        games={
            "wuthering_waves": GameData(name="鸣潮", codes=[], maintenance=[]),
            "zzz": GameData(
                name="绝区零",
                codes=[
                    RedeemCode(
                        code="ZZZ999",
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
                        version="3.4",
                        title="3.4维护",
                        start_time=now + timedelta(hours=2),
                        end_time=now + timedelta(hours=7),
                        end_time_estimated=True,
                        compensation="菲林×300",
                        status="upcoming",
                        updated_at=now,
                    )
                ],
            ),
        },
    )
    codes_msg = format_codes_message(data, "zzz")
    assert "ZZZ999" in codes_msg
    assert "菲林×300" in codes_msg
    assert "暂无有效兑换码" in format_codes_message(data, "wuthering_waves")

    maint_msg = format_maintenance_message(data, "zzz")
    assert "🟡 即将开始" in maint_msg
    assert "约 " in maint_msg

    overview = format_overview_message(data, source_tag="remote")
    assert "数据源：remote" in overview
    assert "鸣潮" in overview
    assert "绝区零" in overview


async def test_radar_service_mirror_fallback_and_negative_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from src.adapters.wuthering_waves import WutheringWavesAdapter
    from src.adapters.zzz import ZZZAdapter

    monkeypatch.setattr(
        "src.service.discover_adapters",
        lambda: [WutheringWavesAdapter, ZZZAdapter],
    )
    now = now_cn()
    mirror_payload = RadarData(
        generated_at=now,
        games={
            "wuthering_waves": GameData(name="鸣潮", codes=[], maintenance=[]),
            "zzz": GameData(
                name="绝区零",
                codes=[
                    RedeemCode(
                        code="MIRROR888",
                        game_id="zzz",
                        server="cn",
                        status="active",
                        first_seen_at=now,
                        updated_at=now,
                    )
                ],
                maintenance=[],
            ),
        },
    ).model_dump(mode="json")

    # 1. Raw fails -> jsDelivr mirror succeeds
    service = RadarService(data_dir=tmp_path / "m1", fetch_mode="remote", cache_ttl_minutes=0)
    with respx.mock(assert_all_called=True) as mock:
        mock.get(DEFAULT_DATA_URL).mock(return_value=httpx.Response(500))
        mock.get(DEFAULT_FALLBACK_DATA_URL).mock(
            return_value=httpx.Response(200, json=mirror_payload)
        )
        data, source = await service.get_data()

    assert source == "remote"
    assert [c.code for c in data.games["zzz"].codes] == ["MIRROR888"]

    # 2. direct all sources fail -> bundled fallback, negative cache, force_refresh bypass
    bundled_path = tmp_path / "bundled.json"
    bundled_path.write_text(json.dumps(mirror_payload), encoding="utf-8")
    svc2 = RadarService(
        data_dir=tmp_path / "m2",
        fetch_mode="direct",
        cache_ttl_minutes=0,
        bundled_latest_path=bundled_path,
    )
    with respx.mock() as mock:
        ww_menu = mock.get(
            "https://media-cdn-mingchao.kurogame.com/akiwebsite/website2.0/json/G152/zh/ArticleMenu.json"
        ).mock(return_value=httpx.Response(500))
        mock.post("https://api.kurobbs.com/forum/list").mock(return_value=httpx.Response(500))
        mock.get(
            "https://announcement-api.mihoyo.com/common/nap_cn/announcement/api/getAnnContent"
        ).mock(return_value=httpx.Response(500))
        mock.get("https://bbs-api.miyoushe.com/post/wapi/userPost").mock(
            return_value=httpx.Response(500)
        )
        mock.get("https://bbs-api.miyoushe.com/painter/wapi/getNewsList").mock(
            return_value=httpx.Response(500)
        )
        mock.get("https://bbs-api-os.hoyolab.com/community/post/wapi/getNewsList").mock(
            return_value=httpx.Response(500)
        )

        d1, s1 = await svc2.get_data()
        assert s1 == "bundled"
        assert [c.code for c in d1.games["zzz"].codes] == ["MIRROR888"]
        calls_after_first = ww_menu.call_count

        # Second non-forced call uses negative cache without re-hitting upstream
        d2, s2 = await svc2.get_data()
        assert s2 == "bundled"
        assert ww_menu.call_count == calls_after_first

        # force_refresh bypasses negative cache
        await svc2.get_data(force_refresh=True)
        assert ww_menu.call_count > calls_after_first


async def test_radar_service_auto_skips_remote_during_cooldown(auto_fallback) -> None:
    service, remote_routes = auto_fallback
    _, s1 = await service.get_data()
    _, s2 = await service.get_data()

    assert s1 == "direct"
    assert s2 == "direct"
    assert all(route.call_count == 1 for route in remote_routes)


@pytest.mark.parametrize("future", ["file", "memory", "fallback", "remote"])
async def test_clock_rollback_does_not_suppress_a_new_fetch(tmp_path, monkeypatch, future):
    now = datetime(2027, 1, 7, 12, tzinfo=CN_TZ)
    later = now + timedelta(hours=12)
    monkeypatch.setattr("src.service.now_cn", lambda: now)
    service = RadarService(tmp_path)
    service.cache_path.write_text(RadarData(generated_at=later).model_dump_json(), encoding="utf-8")
    mtime = (later if future == "file" else now - timedelta(hours=1)).timestamp()
    os.utime(service.cache_path, (mtime, mtime))
    if future == "memory":
        service._memory_fetched_at = later
    elif future == "fallback":
        service._fallback_served_at = later
    elif future == "remote":
        service._remote_failed_at = later
    service._fetch_remote = AsyncMock(return_value=RadarData(generated_at=now))
    service._fetch_direct = AsyncMock(return_value=RadarData(generated_at=now))

    assert (await service.get_data())[1] == "remote"
    assert (await service.get_data())[1] == "cache"
    service._fetch_remote.assert_awaited_once_with(now)
    service._fetch_direct.assert_not_awaited()


async def test_malformed_remote_does_not_prevent_startup_or_block_healthy_mirror(tmp_path):
    service = RadarService(
        tmp_path, fetch_mode="remote", data_url=f"https://[invalid, {DEFAULT_DATA_URL}"
    )
    now = now_cn()
    with respx.mock() as mock:
        mock.get(DEFAULT_DATA_URL.replace("latest.json", "latest_v2.json")).respond(
            json=RadarData(
                generated_at=now, games={"zzz": GameData(name="绝区零")}
            ).model_dump(mode="json")
        )
        result, source = await service.get_data()
    assert source == "remote" and result.games
    assert service._use_shipped_rules


async def test_remote_failure_hides_config_and_validation_details(tmp_path, monkeypatch):
    url = "https://demo:fake-pass@example.invalid/private/latest.json?token=fake-key"
    service = RadarService(data_dir=tmp_path, fetch_mode="remote", data_url=url)
    warnings = []

    async def unavailable(client, method, url, **kwargs):
        if "latest_v2.json" in url:
            return {"invalid": "private-response"}
        request = httpx.Request(method, url)
        httpx.Response(503, request=request).raise_for_status()

    monkeypatch.setattr("src.service.request_json", unavailable)
    monkeypatch.setattr(
        "src.service.logger.warning", lambda fmt, *args: warnings.append(fmt % args)
    )
    with pytest.raises(RuntimeError, match="HTTP 503") as err:
        await service.get_data()
    diagnostic = str(err.value) + " ".join(warnings)
    assert "ValidationError" in diagnostic
    for token in ("fake-pass", "fake-key", "example.invalid", "private-response"):
        assert token not in diagnostic


@pytest.mark.parametrize("damaged", [
    b'{"targets":{"secret-session":', b'\xff', b'[]', b'{"targets":[]}',
    b'{"schema_version":3,"targets":{}}', b'{"targets":{"secret-session":{"zzz":["other"]}}}',
    b'{"targets":{"old":["zzz"]},"delivery":[]}',
])
def test_unreadable_or_newer_subscription_format_is_never_overwritten(tmp_path, damaged):
    path = tmp_path / "subscriptions.json"
    path.write_bytes(damaged)
    store = SubscriptionStore(tmp_path)
    assert store.read_error and "secret-session" not in store.delivery_summary("user")
    assert not store.targets and not store.initialized
    with pytest.raises(OSError):
        store.subscribe_targets("user", {"zzz": ["cn"]})
    store.save_receipts()
    assert not store.targets and path.read_bytes() == damaged
    path.write_text('{"targets":{"old":["zzz"]}}')
    repaired = SubscriptionStore(tmp_path)
    assert not repaired.read_error
    repaired.subscribe_targets("user", {"zzz": ["cn"]})
    assert set(SubscriptionStore(tmp_path).list_targets()) == {"old", "user"}


@pytest.mark.parametrize("broken", [True, 123, "bad", {"bad": "value"}, [None], None])
def test_subscription_malformed_dedup_rebuilds_baseline_without_replaying(tmp_path, broken):
    now = datetime(2026, 12, 1, tzinfo=CN_TZ)
    raw = {
        "initialized": True,
        "targets": {"qq:group:test": {"zzz": ["cn"]}},
        "pushed_codes": broken,
        "pushed_maintenance": 1,
    }
    (tmp_path / "subscriptions.json").write_text(json.dumps(raw), encoding="utf-8")
    store = SubscriptionStore(tmp_path)
    assert store.list_targets() == {"qq:group:test": ["zzz"]}
    assert not store.initialized and not store.pushed_codes and not store.pushed_maintenance
    code = RedeemCode(game_id="zzz", code="KNOWN", first_seen_at=now, updated_at=now)
    current = RadarData(generated_at=now, games={"zzz": GameData(name="绝区零", codes=[code])})
    assert store.compute_push_payloads(current) == {}
    restored = SubscriptionStore(tmp_path)
    assert restored.initialized and restored.pushed_codes == {"zzz:cn:KNOWN"}


@pytest.mark.parametrize("remove", [None, {"zzz": ["cn"]}])
def test_last_unsubscribe_only_resets_baseline_when_every_session_is_gone(tmp_path, remove):
    now = datetime(2026, 12, 1, tzinfo=CN_TZ)
    store = SubscriptionStore(tmp_path)
    for target in ("alpha", "beta"):
        store.subscribe_targets(target, {"zzz": ["cn"]}, platform_name="aiocqhttp")
    store.compute_push_payloads(RadarData(generated_at=now))
    store.unsubscribe_targets("alpha", remove)
    assert store.initialized and not store.get_session_meta("alpha")
    store.unsubscribe_targets("beta", remove)
    assert not store.initialized
    restored = SubscriptionStore(tmp_path)
    restored.subscribe("beta", ["zzz"])
    code = RedeemCode(game_id="zzz", code="BACKLOG", first_seen_at=now, updated_at=now)
    data = RadarData(generated_at=now, games={"zzz": GameData(name="绝区零", codes=[code])})
    assert restored.compute_push_notifications(data) == {}
    data.games["zzz"].codes.append(code.model_copy(update={"code": "NEWCODE"}))
    message = restored.compute_push_notifications(data)["beta"]
    assert "NEWCODE" in message and "BACKLOG" not in message


def test_subscription_store_maint_dedup_across_version_and_key_pruning(tmp_path: Path) -> None:
    t0 = datetime(2026, 10, 1, 10, 0, tzinfo=CN_TZ)
    maint_start = datetime(2026, 10, 5, 6, 0, tzinfo=CN_TZ)
    store = SubscriptionStore(tmp_path)
    store.subscribe("qq:group:1", ["zzz"])

    # Baseline with a code and a versionless maintenance
    d0 = RadarData(
        generated_at=t0,
        games={
            "zzz": GameData(
                name="绝区零",
                codes=[
                    RedeemCode(
                        code="STALECODE",
                        game_id="zzz",
                        server="cn",
                        status="active",
                        first_seen_at=t0,
                        updated_at=t0,
                    )
                ],
                maintenance=[
                    MaintenanceInfo(
                        game_id="zzz",
                        version=None,
                        title="维护预告",
                        start_time=maint_start,
                        end_time=maint_start + timedelta(hours=5),
                        status="upcoming",
                        updated_at=t0,
                    )
                ],
            )
        },
    )
    assert store.compute_push_notifications(d0) == {}

    # Same maintenance later gains version="3.4" -> must NOT push again
    d1 = RadarData(
        generated_at=t0 + timedelta(hours=2),
        games={
            "zzz": GameData(
                name="绝区零",
                codes=[],
                maintenance=[
                    MaintenanceInfo(
                        game_id="zzz",
                        version="3.4",
                        title="3.4维护",
                        start_time=maint_start,
                        end_time=maint_start + timedelta(hours=5),
                        status="upcoming",
                        updated_at=t0 + timedelta(hours=2),
                    )
                ],
            )
        },
    )
    assert store.compute_push_notifications(d1) == {}
    # STALECODE is still within 60-day retention grace period
    assert "zzz:cn:STALECODE" in store.pushed_codes

    # 70 days later -> absent keys older than 60 days are pruned
    d2 = RadarData(
        generated_at=t0 + timedelta(days=70),
        games={"zzz": GameData(name="绝区零", codes=[], maintenance=[])},
    )
    assert store.compute_push_notifications(d2) == {}
    assert "zzz:cn:STALECODE" not in store.pushed_codes


def test_resolve_server_and_parse_game_and_server() -> None:
    assert resolve_server("") is None
    assert resolve_server("全服") is None
    assert resolve_server("国服") == "cn"
    assert resolve_server("CN") == "cn"
    assert resolve_server("国际服") == "global"
    assert resolve_server("日服") == "jp"
    with pytest.raises(ValueError, match="未识别的区服"):
        resolve_server("火星服")

    assert parse_game_and_server("") == (None, None)
    assert parse_game_and_server("国服") == (None, "cn")
    assert parse_game_and_server("鸣潮") == ("wuthering_waves", None)
    assert parse_game_and_server("鸣潮 国服") == ("wuthering_waves", "cn")
    assert parse_game_and_server("国际服 绝区零") == ("zzz", "global")
    assert parse_game_and_server("鸣潮全服") == ("wuthering_waves", None)
    assert parse_game_and_server("绝区零:global") == ("zzz", "global")
    assert parse_game_and_server("绝区零", "国际服") == ("zzz", "global")
    assert parse_game_and_server("胜利女神：妮姬") == ("nikke", None)
    assert parse_game_and_server("崩坏：星穹铁道") == ("hsr", None)
    assert parse_game_and_server("明日方舟：终末地") == ("endfield", None)
    assert parse_game_and_server("胜利女神：妮姬国服") == ("nikke", "cn")
    assert parse_game_and_server("崩坏：星穹铁道：国际服") == ("hsr", "global")
    assert parse_game_and_server("明日方舟：终末地:cn") == ("endfield", "cn")
    assert parse_game_and_server("崩坏：星穹铁道/global") == ("hsr", "global")
    assert parse_game_and_server("明日方舟：终末地/cn") == ("endfield", "cn")
    assert parse_game_and_server("胜利女神：妮姬/cn") == ("nikke", "cn")
    assert parse_game_and_server("鸣潮国服", "cn") == ("wuthering_waves", "cn")
    assert parse_game_and_server("鸣潮国服 cn") == ("wuthering_waves", "cn")
    with pytest.raises(ValueError, match="区服参数冲突"):
        parse_game_and_server("鸣潮国服", "global")
    with pytest.raises(ValueError):
        parse_game_and_server("鸣潮国服 global")
    assert parse_game_and_server("异环") == ("nte", None)
    assert parse_game_and_server("yh") == ("nte", None)
    assert parse_game_and_server("异环国服") == ("nte", "cn")
    assert parse_game_and_server("nte:global") == ("nte", "global")
    with pytest.raises(ValueError):
        parse_game_and_server("鸣潮 绝区零")


def test_parse_subscription_targets_batch_and_errors() -> None:
    assert parse_subscription_targets("", default_games=["wuthering_waves"]) == {
        "wuthering_waves": ["cn", "global"]
    }
    assert parse_subscription_targets("鸣潮 绝区零国服") == {
        "wuthering_waves": ["cn", "global"],
        "zzz": ["cn"],
    }
    assert parse_subscription_targets("鸣潮, 绝区零:国际服") == {
        "wuthering_waves": ["cn", "global"],
        "zzz": ["global"],
    }
    assert parse_subscription_targets("鸣潮 国服 绝区零 国际服") == {
        "wuthering_waves": ["cn"],
        "zzz": ["global"],
    }
    assert parse_subscription_targets("鸣潮国服 鸣潮国际服") == {
        "wuthering_waves": ["cn", "global"],
    }
    parsed_colon = parse_subscription_targets(
        "胜利女神：妮姬 崩坏：星穹铁道：国际服 明日方舟：终末地:cn"
    )
    assert parsed_colon == {
        "nikke": ["cn", "global"],
        "hsr": ["global"],
        "endfield": ["cn"],
    }
    assert parse_subscription_targets("胜利女神：妮姬国服") == {
        "nikke": ["cn"],
    }
    assert parse_subscription_targets("胜利女神：妮姬/cn 崩坏：星穹铁道/global") == {
        "nikke": ["cn"],
        "hsr": ["global"],
    }
    assert parse_subscription_targets("异环 异环国服 nte:global") == {
        "nte": ["cn", "global"],
    }

    with pytest.raises(ValueError, match="请先指定要订阅的游戏名称"):
        parse_subscription_targets("国服")
    with pytest.raises(ValueError, match="未识别的游戏或区服"):
        parse_subscription_targets("鸣潮 未知游戏")


def test_formatters_server_filter_channel_tags_games_and_subs() -> None:
    now = datetime(2026, 11, 28, 22, 0, tzinfo=CN_TZ)
    data = RadarData(
        generated_at=now,
        games={
            "zzz": GameData(
                name="绝区零",
                codes=[
                    RedeemCode(
                        code="ZZZCN1",
                        game_id="zzz",
                        server="cn",
                        channel="前瞻直播",
                        tags=["限时"],
                        rewards="菲林×300",
                        status="active",
                        first_seen_at=now,
                        updated_at=now,
                    ),
                    RedeemCode(
                        code="ZZZGL1",
                        game_id="zzz",
                        server="global",
                        channel="Discord",
                        tags=["海外"],
                        rewards="Polychrome×300",
                        status="active",
                        first_seen_at=now,
                        updated_at=now,
                    ),
                ],
                maintenance=[
                    MaintenanceInfo(
                        game_id="zzz",
                        server="cn",
                        version="3.4",
                        title="国服维护",
                        start_time=now + timedelta(hours=2),
                        end_time=now + timedelta(hours=7),
                        status="upcoming",
                        updated_at=now,
                    ),
                    MaintenanceInfo(
                        game_id="zzz",
                        server="global",
                        version="3.4",
                        title="国际服维护",
                        start_time=now + timedelta(hours=4),
                        end_time=now + timedelta(hours=9),
                        status="upcoming",
                        updated_at=now,
                    ),
                ],
            ),
        },
    )
    cn_msg = format_codes_message(data, "zzz", server="cn")
    assert "ZZZCN1（国服 · 前瞻直播） [限时]" in cn_msg
    assert "ZZZGL1" not in cn_msg

    gl_msg = format_codes_message(data, "zzz", server="global")
    assert "ZZZGL1（国际服 · Discord） [海外]" in gl_msg
    assert "ZZZCN1" not in gl_msg

    maint_gl = format_maintenance_message(data, "zzz", server="global")
    assert "[国际服]" in maint_gl
    assert "国际服" in maint_gl

    games_msg = format_games_message()
    assert "鸣潮" in games_msg
    assert "绝区零" in games_msg

    subs_msg = format_subscriptions_message(
        {"wuthering_waves": ["cn"], "zzz": ["cn", "global"]},
        enable_push=False,
    )
    assert "鸣潮 (`wuthering_waves`)：仅国服" in subs_msg
    assert "绝区零 (`zzz`)：国服 / 国际服" in subs_msg
    assert "enable_push=false" in subs_msg
    assert "暂未订阅任何游戏" in format_subscriptions_message({})


def test_subscription_store_legacy_migration_and_per_server_push(tmp_path: Path) -> None:
    t0 = datetime(2026, 11, 28, 20, 0, tzinfo=CN_TZ)
    legacy_payload = {
        "initialized": True,
        "targets": {"qq:group:legacy": ["zzz"]},
        "pushed_codes": ["zzz:OLDCODE"],
        "pushed_maintenance": [f"zzz:{(t0 + timedelta(days=1)).isoformat()}:upcoming"],
        "pushed_last_seen": {},
    }
    (tmp_path / "subscriptions.json").write_text(
        json.dumps(legacy_payload, ensure_ascii=False), encoding="utf-8"
    )

    store = SubscriptionStore(tmp_path)
    assert store.get_subscription_details("qq:group:legacy") == {"zzz": ["cn", "global"]}
    store.subscribe_targets("qq:group:cn_only", {"zzz": ["cn"]})

    data = RadarData(
        generated_at=t0,
        games={
            "zzz": GameData(
                name="绝区零",
                codes=[
                    RedeemCode(
                        code="OLDCODE",
                        game_id="zzz",
                        server="cn",
                        status="active",
                        first_seen_at=t0,
                        updated_at=t0,
                    ),
                    RedeemCode(
                        code="CNNEW01",
                        game_id="zzz",
                        server="cn",
                        status="active",
                        first_seen_at=t0,
                        updated_at=t0,
                    ),
                    RedeemCode(
                        code="GLNEW01",
                        game_id="zzz",
                        server="global",
                        status="active",
                        first_seen_at=t0,
                        updated_at=t0,
                    ),
                ],
                maintenance=[
                    MaintenanceInfo(
                        game_id="zzz",
                        server="cn",
                        version=None,
                        title="旧维护",
                        start_time=t0 + timedelta(days=1),
                        end_time=t0 + timedelta(days=1, hours=5),
                        status="upcoming",
                        updated_at=t0,
                    )
                ],
            )
        },
    )

    pushes = store.compute_push_notifications(data)
    assert "OLDCODE" not in pushes["qq:group:legacy"]
    assert "CNNEW01" in pushes["qq:group:legacy"]
    assert "GLNEW01" in pushes["qq:group:legacy"]

    assert "CNNEW01" in pushes["qq:group:cn_only"]
    assert "GLNEW01" not in pushes["qq:group:cn_only"]

    # Partial unsubscribe removes only cn from legacy session
    rem = store.unsubscribe_targets("qq:group:legacy", {"zzz": ["cn"]})
    assert rem == {"zzz": ["global"]}


def test_default_data_urls_and_jsdelivr_mirror_derivation() -> None:
    assert (
        DEFAULT_DATA_URL
        == "https://raw.githubusercontent.com/Kaga33/astrbot_plugin_game_radar/data/latest.json"
    )
    assert (
        DEFAULT_FALLBACK_DATA_URL
        == "https://cdn.jsdelivr.net/gh/Kaga33/astrbot_plugin_game_radar@data/latest.json"
    )

    assert derive_jsdelivr_mirror(DEFAULT_DATA_URL) == DEFAULT_FALLBACK_DATA_URL
    assert (
        derive_jsdelivr_mirror(
            "https://raw.githubusercontent.com/Kaga33/astrbot_plugin_game_radar/refs/heads/data/latest.json"
        )
        == DEFAULT_FALLBACK_DATA_URL
    )
    assert (
        derive_jsdelivr_mirror("https://raw.githubusercontent.com/foo/bar/main/path/file.json")
        == "https://cdn.jsdelivr.net/gh/foo/bar@main/path/file.json"
    )
    assert derive_jsdelivr_mirror("https://example.com/latest.json") is None
    signed = DEFAULT_DATA_URL + "?token=private"
    assert _parse_data_urls(signed) == [signed]

    assert _parse_data_urls("") == [DEFAULT_DATA_URL, DEFAULT_FALLBACK_DATA_URL]
    assert _parse_data_urls(DEFAULT_DATA_URL) == [DEFAULT_DATA_URL, DEFAULT_FALLBACK_DATA_URL]
    assert _parse_data_urls("https://example.com/a.json, https://example.com/b.json") == [
        "https://example.com/a.json",
        "https://example.com/b.json",
    ]

    schema_path = Path(__file__).resolve().parent.parent / "_conf_schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    assert schema["data_url"]["default"] == DEFAULT_DATA_URL


def test_legacy_data_url_migration_and_third_party_isolation(tmp_path: Path) -> None:
    legacy_raw = "https://raw.githubusercontent.com/Kaga33/astrbot_plugin_game_radar/main/data/latest.json"
    legacy_refs = (
        "https://raw.githubusercontent.com/Kaga33/astrbot_plugin_game_radar/"
        "refs/heads/main/data/latest.json"
    )
    legacy_cdn = (
        "https://cdn.jsdelivr.net/gh/Kaga33/astrbot_plugin_game_radar@main/data/latest.json"
    )

    assert set(LEGACY_DATA_URL_MAP) == {legacy_raw, legacy_refs, legacy_cdn}
    assert _parse_data_urls(legacy_raw) == [DEFAULT_DATA_URL, DEFAULT_FALLBACK_DATA_URL]
    assert _parse_data_urls(legacy_refs) == [DEFAULT_DATA_URL, DEFAULT_FALLBACK_DATA_URL]
    assert _parse_data_urls(legacy_cdn) == [DEFAULT_FALLBACK_DATA_URL]
    assert _parse_data_urls(f"{legacy_raw}, {legacy_cdn}") == [
        DEFAULT_DATA_URL,
        DEFAULT_FALLBACK_DATA_URL,
    ]

    # Third-party / fork URLs must not be rewritten
    fork_url = "https://raw.githubusercontent.com/foo/bar/main/data/latest.json"
    assert _parse_data_urls(fork_url) == [
        fork_url,
        "https://cdn.jsdelivr.net/gh/foo/bar@main/data/latest.json",
    ]

    svc = RadarService(data_dir=tmp_path, fetch_mode="remote", data_url=legacy_raw)
    assert svc.data_urls == [DEFAULT_DATA_URL, DEFAULT_FALLBACK_DATA_URL]


def test_build_ssl_context_and_http_error_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    ctx = build_ssl_context()
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is True

    monkeypatch.setenv("SSL_CERT_FILE", certifi.where())
    env_ctx = build_ssl_context()
    assert isinstance(env_ctx, ssl.SSLContext)
    assert env_ctx.verify_mode == ssl.CERT_REQUIRED
    assert env_ctx.check_hostname is True

    req = httpx.Request("GET", "https://example.com/api")
    resp_403 = httpx.Response(403, request=req)
    exc_403 = httpx.HTTPStatusError(
        "Client error '403 Forbidden' for url 'https://example.com/api'\n"
        "For more information check: https://developer.mozilla.org/en-US/docs/Web/HTTP/Status/403",
        request=req,
        response=resp_403,
    )
    assert is_http_status(exc_403, 403) is True
    assert is_http_status(exc_403, 500) is False
    assert is_http_status(RuntimeError("boom"), 403) is False

    formatted = format_http_error(exc_403)
    assert formatted == "HTTP 403 Forbidden (https://example.com/api)"
    assert "developer.mozilla.org" not in formatted
    assert "\n" not in formatted

    multiline_err = RuntimeError("line one\n   line two\tline three")
    assert format_http_error(multiline_err) == "line one line two line three"


def test_build_codes_forward_bundle_single_multi_and_empty() -> None:
    now = datetime(2026, 12, 3, 12, 0, tzinfo=CN_TZ)
    exp = now + timedelta(days=2)

    data = RadarData(
        generated_at=now,
        games={
            "wuthering_waves": GameData(name="鸣潮", codes=[], maintenance=[]),
            "zzz": GameData(
                name="绝区零",
                codes=[
                    RedeemCode(
                        code="ZZZCN888",
                        game_id="zzz",
                        server="cn",
                        channel="前瞻直播",
                        tags=["限额"],
                        rewards="菲林×300",
                        source_title="3.4 前瞻特别节目",
                        expire_at=exp,
                        status="active",
                        first_seen_at=now,
                        updated_at=now,
                    ),
                    RedeemCode(
                        code="ZZZGL999",
                        game_id="zzz",
                        server="global",
                        channel="Discord",
                        rewards="Polychrome×100",
                        expire_at=exp,
                        status="active",
                        first_seen_at=now,
                        updated_at=now,
                    ),
                    RedeemCode(
                        code="ZZZOLD00",
                        game_id="zzz",
                        server="cn",
                        rewards="丁尼×5000",
                        expire_at=now - timedelta(days=1),
                        status="expired",
                        first_seen_at=now - timedelta(days=5),
                        updated_at=now,
                    ),
                ],
                maintenance=[],
            ),
        },
    )

    # Single game: intro + overview node + pure-code nodes (sorted by reward value)
    bundle = build_codes_forward_bundle(data, "zzz")
    assert bundle is not None
    assert "【绝区零】" in bundle.intro
    assert "国服·前瞻直播 / 国际服·Discord" in bundle.intro
    assert "2 个有效兑换码" in bundle.intro
    assert [code for _, code in bundle.pure_code_nodes] == ["ZZZCN888", "ZZZGL999"]
    assert bundle.pure_codes_text == "ZZZCN888\nZZZGL999"
    assert len(bundle.nodes) == 3
    assert bundle.nodes[0][0] == "有效兑换码总览"
    assert "ZZZCN888" in bundle.nodes[0][1]
    assert "ZZZGL999" in bundle.nodes[0][1]
    assert bundle.nodes[1] == ("#1 绝区零 · 国服 · 菲林×300", "ZZZCN888")
    assert bundle.nodes[2] == ("#2 绝区零 · 国际服 · Polychrome×100", "ZZZGL999")
    assert "ZZZOLD00" not in "\n".join(text for _, text in bundle.nodes)

    # Empty game, unmatched server, or unknown game -> None
    assert build_codes_forward_bundle(data, "wuthering_waves") is None
    assert build_codes_forward_bundle(data, "wuthering_waves", server="cn") is None
    assert build_codes_forward_bundle(data, "unknown_game") is None

    # Single game with > 15 codes -> all pure-code nodes in the default bundle
    many_codes = [
        RedeemCode(
            code=f"LONG{idx:02d}",
            game_id="zzz",
            server="cn",
            channel="社区聚合",
            rewards="菲林×10",
            expire_at=exp,
            status="active",
            first_seen_at=now,
            updated_at=now,
        )
        for idx in range(1, 19)
    ]
    many_data = RadarData(
        generated_at=now,
        games={"zzz": GameData(name="绝区零", codes=many_codes, maintenance=[])},
    )
    paged_bundle = build_codes_forward_bundle(many_data, "zzz")
    assert paged_bundle is not None
    assert "来自 国服·社区聚合 的 18 个有效兑换码" in paged_bundle.intro
    assert len(paged_bundle.pure_code_nodes) == 18
    assert paged_bundle.pure_code_nodes[0][1] == "LONG01"
    assert paged_bundle.pure_code_nodes[17][1] == "LONG18"

    # All games query: sorted by top reward value across games; empty games omitted
    all_data = RadarData(
        generated_at=now,
        games={
            "wuthering_waves": GameData(name="鸣潮", codes=[], maintenance=[]),
            "genshin": GameData(
                name="原神",
                codes=[
                    RedeemCode(
                        code="GENSHIN1",
                        game_id="genshin",
                        server="cn",
                        channel="米游社",
                        rewards="原石×60",
                        status="active",
                        first_seen_at=now,
                        updated_at=now,
                    )
                ],
                maintenance=[],
            ),
            "zzz": GameData(name="绝区零", codes=many_codes[:10], maintenance=[]),
        },
    )
    all_bundle = build_codes_forward_bundle(all_data)
    assert all_bundle is not None
    assert "全游戏兑换码" in all_bundle.intro
    assert "原神、绝区零" in all_bundle.intro
    assert "共 11 个有效兑换码" in all_bundle.intro
    assert [gid for gid, _, _ in all_bundle.codes_by_game] == ["genshin", "zzz"]
    assert all_bundle.pure_code_nodes[0] == ("#1 原神 · 原石×60", "GENSHIN1")
    assert len(all_bundle.pure_code_nodes) == 11
    assert "鸣潮" not in all_bundle.text_overview_node[1]

    # All games with zero active codes -> None
    zero_data = RadarData(
        generated_at=now,
        games={
            "wuthering_waves": GameData(name="鸣潮", codes=[], maintenance=[]),
            "zzz": GameData(name="绝区零", codes=[], maintenance=[]),
        },
    )
    assert build_codes_forward_bundle(zero_data) is None


def test_subscription_store_push_payloads_and_session_meta(tmp_path: Path) -> None:
    now = datetime(2026, 12, 3, 12, 0, tzinfo=CN_TZ)
    store = SubscriptionStore(tmp_path)
    store.subscribe_targets(
        "qq:group:1001",
        {"zzz": ["cn"], "wuthering_waves": ["cn"]},
        platform_name="aiocqhttp",
        self_id="10086",
    )
    assert store.get_session_meta("qq:group:1001") == {
        "platform": "aiocqhttp",
        "self_id": "10086",
    }

    reloaded = SubscriptionStore(tmp_path)
    assert reloaded.get_session_meta("qq:group:1001") == {
        "platform": "aiocqhttp",
        "self_id": "10086",
    }

    # Baseline run
    d1 = RadarData(
        generated_at=now,
        games={
            "wuthering_waves": GameData(name="鸣潮", codes=[], maintenance=[]),
            "zzz": GameData(name="绝区零", codes=[], maintenance=[]),
        },
    )
    assert reloaded.compute_push_payloads(d1) == {}

    # 1) Codes-only push
    d2 = RadarData(
        generated_at=now + timedelta(minutes=10),
        games={
            "wuthering_waves": GameData(name="鸣潮", codes=[], maintenance=[]),
            "zzz": GameData(
                name="绝区零",
                codes=[
                    RedeemCode(
                        code="PUSHCN1",
                        game_id="zzz",
                        server="cn",
                        channel="前瞻直播",
                        rewards="菲林×300",
                        status="active",
                        first_seen_at=now,
                        updated_at=now,
                    )
                ],
                maintenance=[],
            ),
        },
    )
    p2 = reloaded.compute_push_payloads(d2)["qq:group:1001"]
    assert p2.maintenance_text is None
    assert p2.codes_intro is not None
    assert "绝区零（来自 国服·前瞻直播）新增 1 个有效兑换码" in p2.codes_intro
    assert len(p2.codes_nodes) == 1
    assert p2.codes_nodes[0] == ("#1 绝区零 · 菲林×300", "PUSHCN1")
    assert p2.codes_pure_text == "PUSHCN1"
    assert p2.codes_plain_fallback is not None and "PUSHCN1" in p2.codes_plain_fallback
    assert "PUSHCN1" in p2.plain_text

    # 2) Maintenance-only push
    d3 = RadarData(
        generated_at=now + timedelta(minutes=20),
        games={
            "wuthering_waves": GameData(
                name="鸣潮",
                codes=[],
                maintenance=[
                    MaintenanceInfo(
                        game_id="wuthering_waves",
                        version="3.5",
                        title="3.5维护",
                        start_time=now + timedelta(days=1),
                        end_time=now + timedelta(days=1, hours=5),
                        status="upcoming",
                        updated_at=now,
                    )
                ],
            ),
            "zzz": d2.games["zzz"],
        },
    )
    p3 = reloaded.compute_push_payloads(d3)["qq:group:1001"]
    assert p3.maintenance_text is not None and "v3.5" in p3.maintenance_text
    assert p3.codes_intro is None
    assert p3.codes_nodes == []
    assert p3.codes_plain_fallback is None

    # 3) Combined codes + maintenance push across multiple games
    d4 = RadarData(
        generated_at=now + timedelta(minutes=30),
        games={
            "wuthering_waves": GameData(
                name="鸣潮",
                codes=[
                    RedeemCode(
                        code="WWNEW1",
                        game_id="wuthering_waves",
                        server="cn",
                        channel="官方公告",
                        rewards="星声×100",
                        status="active",
                        first_seen_at=now,
                        updated_at=now,
                    )
                ],
                maintenance=d3.games["wuthering_waves"].maintenance,
            ),
            "zzz": GameData(
                name="绝区零",
                codes=d2.games["zzz"].codes,
                maintenance=[
                    MaintenanceInfo(
                        game_id="zzz",
                        version="3.4",
                        title="3.4维护",
                        start_time=now + timedelta(days=2),
                        end_time=now + timedelta(days=2, hours=5),
                        status="upcoming",
                        updated_at=now,
                    )
                ],
            ),
        },
    )
    p4 = reloaded.compute_push_payloads(d4)["qq:group:1001"]
    assert p4.maintenance_text is not None and "v3.4" in p4.maintenance_text
    assert p4.codes_intro is not None and "WWNEW1" not in p4.codes_intro
    assert "鸣潮（来自 国服·官方公告）新增 1 个有效兑换码" in p4.codes_intro
    assert any("WWNEW1" in text for _, text in p4.codes_nodes)
    assert "WWNEW1" in p4.plain_text and "v3.4" in p4.plain_text

    # Unsubscribing all clears session_meta
    reloaded.unsubscribe_targets("qq:group:1001", None)
    assert reloaded.get_session_meta("qq:group:1001") == {}


def test_overview_without_codes_and_llm_radar_result_anti_spam() -> None:
    now = datetime(2026, 12, 3, 12, 0, tzinfo=CN_TZ)
    codes = [
        RedeemCode(
            code=f"NIKKE{idx:02d}",
            game_id="nikke",
            server="global" if idx <= 10 else "cn",
            channel="社区聚合",
            rewards=f"Gems x{idx * 10}",
            status="active",
            first_seen_at=now - timedelta(minutes=idx),
            updated_at=now,
        )
        for idx in range(1, 13)
    ]
    data = RadarData(
        generated_at=now,
        games={
            "nikke": GameData(
                name="胜利女神：妮姬",
                codes=codes,
                maintenance=[
                    MaintenanceInfo(
                        game_id="nikke",
                        server="global",
                        title="Patch Maintenance",
                        start_time=now - timedelta(hours=2),
                        end_time=now - timedelta(hours=1),
                        status="completed",
                        updated_at=now,
                    )
                ],
            )
        },
    )

    assert count_active_codes(data, "nikke") == 12
    assert count_active_codes(data, "nikke", server="global") == 10
    assert count_active_codes(data, "nikke", server="cn") == 2

    bundle = build_codes_forward_bundle(data, "nikke")
    assert bundle is not None
    outside = format_overview_without_codes(
        data, "nikke", source_tag="remote", codes_intro=bundle.intro
    )
    assert "数据源：remote" in outside
    assert "版本维护" in outside
    assert "已完成" in outside
    assert bundle.intro in outside
    assert "NIKKE01" not in outside

    # forwarded_codes=True -> maintenance + preview (sorted descending: NIKKE12 first)
    fwd_summary = format_llm_radar_result(
        data,
        "nikke",
        topic="all",
        source_tag="remote",
        forwarded_codes=True,
        preview_limit=3,
    )
    assert "共 12 个（前 3 条预览）" in fwd_summary
    assert "NIKKE12" in fwd_summary
    assert "NIKKE10" in fwd_summary
    assert "NIKKE09" not in fwd_summary
    assert "其余 9 个已收进合并转发卡片" in fwd_summary
    assert "切勿逐条复述兑换码" in fwd_summary

    # forwarded_codes=False with > plain_max_codes -> truncates to top plain_max_codes
    trunc_summary = format_llm_radar_result(
        data,
        "nikke",
        topic="codes",
        forwarded_codes=False,
        plain_max_codes=4,
    )
    assert "NIKKE12" in trunc_summary
    assert "NIKKE09" in trunc_summary
    assert "NIKKE08" not in trunc_summary
    assert "其余 8 个有效兑换码已省略" in trunc_summary

    # maintenance topic -> full maintenance message
    maint_only = format_llm_radar_result(data, "nikke", topic="maintenance")
    assert "版本停服维护情报" in maint_only


async def test_radar_service_prefers_latest_v2_and_falls_back_to_latest_on_404(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.service import derive_v2_data_url

    # Transport selection should never depend on a release's historical corrections.
    now = datetime(2027, 1, 6, 12, 0, 1, tzinfo=CN_TZ)
    monkeypatch.setattr("src.service.now_cn", lambda: now)
    monkeypatch.setattr("src.service.MANUAL_PATH", tmp_path / "empty_manual.json")
    v2_url = derive_v2_data_url(DEFAULT_DATA_URL)
    v2_mirror_url = derive_v2_data_url(DEFAULT_FALLBACK_DATA_URL)
    assert v2_url is not None
    assert v2_url.endswith("/latest_v2.json")
    assert v2_mirror_url is not None
    assert v2_mirror_url.endswith("/latest_v2.json")
    assert derive_v2_data_url("https://example.com/custom.json") is None

    v2_payload = RadarData(
        generated_at=now,
        games={
            "genshin": GameData(
                name="原神",
                codes=[
                    RedeemCode(
                        code="她所眷爱的世界",
                        game_id="genshin",
                        server="cn",
                        rewards="原石×100",
                        expire_at=now + timedelta(days=1),
                        status="active",
                        first_seen_at=now,
                        updated_at=now,
                    )
                ],
                maintenance=[],
            )
        },
    ).model_dump(mode="json")

    v1_payload = RadarData(
        generated_at=now,
        games={
            "genshin": GameData(
                name="原神",
                codes=[
                    RedeemCode(
                        code="GENSHINGIFT",
                        game_id="genshin",
                        server="global",
                        rewards="原石×50",
                        status="active",
                        first_seen_at=now,
                        updated_at=now,
                    )
                ],
                maintenance=[],
            )
        },
    ).model_dump(mode="json")

    # 1. When latest_v2.json is available, RadarService prefers it and does NOT hit latest.json
    svc_v2 = RadarService(
        data_dir=tmp_path / "v2_ok",
        fetch_mode="remote",
        data_url=DEFAULT_DATA_URL,
        cache_ttl_minutes=0,
    )
    with respx.mock(assert_all_called=False) as mock:
        v2_route = mock.get(v2_url).mock(return_value=httpx.Response(200, json=v2_payload))
        v1_route = mock.get(DEFAULT_DATA_URL).mock(
            return_value=httpx.Response(200, json=v1_payload)
        )
        data_v2, src_v2 = await svc_v2.get_data()

    assert src_v2 == "remote"
    assert v2_route.call_count == 1
    assert v1_route.call_count == 0
    assert [c.code for c in data_v2.games["genshin"].codes] == ["她所眷爱的世界"]
    (stored,) = data_v2.games["genshin"].codes
    assert is_valid_active_code(stored) and stored.expire_at == now + timedelta(days=1)

    # 2. When latest_v2.json returns 404 across mirrors, seamlessly fall back to latest.json
    svc_fb = RadarService(
        data_dir=tmp_path / "v2_404",
        fetch_mode="remote",
        data_url=DEFAULT_DATA_URL,
        cache_ttl_minutes=0,
    )
    with respx.mock(assert_all_called=True) as mock:
        mock.get(v2_url).mock(return_value=httpx.Response(404))
        mock.get(v2_mirror_url).mock(return_value=httpx.Response(404))
        mock.get(DEFAULT_DATA_URL).mock(return_value=httpx.Response(200, json=v1_payload))
        data_fb, src_fb = await svc_fb.get_data()

    assert src_fb == "remote"
    assert [c.code for c in data_fb.games["genshin"].codes] == ["GENSHINGIFT"]
    assert is_valid_active_code(data_fb.games["genshin"].codes[0])


async def test_radar_service_remote_and_cache_merge_do_not_resurrect_expired_code(
    tmp_path: Path,
) -> None:
    now = now_cn()
    remote_payload = RadarData(
        generated_at=now - timedelta(hours=1),
        games={
            "nikke": GameData(
                name="胜利女神：妮姬",
                codes=[
                    RedeemCode(
                        code="EXPIREDNODATE",
                        game_id="nikke",
                        server="global",
                        rewards="300 Gems",
                        expire_at=None,
                        status="expired",
                        first_seen_at=now - timedelta(days=1),
                        updated_at=now - timedelta(hours=2),
                    ),
                    RedeemCode(
                        code="ACTIVENIKKE1",
                        game_id="nikke",
                        server="global",
                        rewards="300 Gems",
                        expire_at=None,
                        status="active",
                        first_seen_at=now - timedelta(days=1),
                        updated_at=now - timedelta(hours=2),
                    ),
                ],
                maintenance=[],
            )
        },
    ).model_dump(mode="json")

    svc = RadarService(
        data_dir=tmp_path,
        fetch_mode="remote",
        data_url=DEFAULT_DATA_URL,
        cache_ttl_minutes=15,
    )
    with respx.mock(assert_all_called=False) as mock:
        mock.get(DEFAULT_DATA_URL).mock(return_value=httpx.Response(200, json=remote_payload))
        d1, s1 = await svc.get_data()
        d2, s2 = await svc.get_data()

    assert s1 == "remote"
    assert s2 == "cache"
    for snap in (d1, d2):
        by_code = {c.code: c for c in snap.games["nikke"].codes}
        assert by_code["EXPIREDNODATE"].status == "expired"
        assert by_code["ACTIVENIKKE1"].status == "active"
        msg = format_codes_message(snap, "nikke")
        assert "ACTIVENIKKE1" in msg
        assert "EXPIREDNODATE" not in msg
