from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest
import respx

from src.config import CN_TZ, now_cn
from src.models import GameData, MaintenanceInfo, RadarData, RedeemCode
from src.service import (
    DEFAULT_DATA_URL,
    DEFAULT_FALLBACK_DATA_URL,
    RadarService,
    SubscriptionStore,
    format_codes_message,
    format_maintenance_message,
    format_overview_message,
    resolve_game_id,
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
    assert len(data2.games) == 2


async def test_radar_service_auto_fallbacks_to_direct(tmp_path: Path) -> None:
    menu = json.loads((FIXTURES / "ww_article_menu.json").read_text(encoding="utf-8"))
    maint_art = json.loads((FIXTURES / "ww_maint_article.json").read_text(encoding="utf-8"))
    code_art = json.loads((FIXTURES / "ww_code_article.json").read_text(encoding="utf-8"))
    zzz_ann = json.loads((FIXTURES / "zzz_ann_content.json").read_text(encoding="utf-8"))

    service = RadarService(data_dir=tmp_path, fetch_mode="auto", cache_ttl_minutes=0)

    with respx.mock() as mock:
        mock.get(DEFAULT_DATA_URL).mock(return_value=httpx.Response(500, text="gh down"))
        mock.get(DEFAULT_FALLBACK_DATA_URL).mock(
            return_value=httpx.Response(500, text="jsdelivr down")
        )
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


async def test_radar_service_mirror_fallback_and_negative_cache(tmp_path: Path) -> None:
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


async def test_radar_service_auto_skips_remote_during_cooldown(tmp_path: Path) -> None:
    menu = json.loads((FIXTURES / "ww_article_menu.json").read_text(encoding="utf-8"))
    maint_art = json.loads((FIXTURES / "ww_maint_article.json").read_text(encoding="utf-8"))
    code_art = json.loads((FIXTURES / "ww_code_article.json").read_text(encoding="utf-8"))
    zzz_ann = json.loads((FIXTURES / "zzz_ann_content.json").read_text(encoding="utf-8"))

    service = RadarService(data_dir=tmp_path, fetch_mode="auto", cache_ttl_minutes=0)
    with respx.mock() as mock:
        raw_route = mock.get(DEFAULT_DATA_URL).mock(return_value=httpx.Response(500))
        mirror_route = mock.get(DEFAULT_FALLBACK_DATA_URL).mock(return_value=httpx.Response(500))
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

        _, s1 = await service.get_data()
        _, s2 = await service.get_data()

    assert s1 == "direct"
    assert s2 == "direct"
    assert raw_route.call_count == 1
    assert mirror_route.call_count == 1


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
    assert "zzz:STALECODE" in store.pushed_codes

    # 70 days later -> absent keys older than 60 days are pruned
    d2 = RadarData(
        generated_at=t0 + timedelta(days=70),
        games={"zzz": GameData(name="绝区零", codes=[], maintenance=[])},
    )
    assert store.compute_push_notifications(d2) == {}
    assert "zzz:STALECODE" not in store.pushed_codes
