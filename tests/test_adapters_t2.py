from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import httpx
import pytest
import respx

from src.adapters import blue_archive as ba_mod
from src.adapters import discover_adapters
from src.adapters import nte as nte_mod
from src.adapters._web_utils import (
    infer_channel,
    is_en_maintenance_title,
    is_single_use_code_line,
    is_valid_promo_code,
    parse_english_maintenance_range,
)
from src.adapters.arknights import ArknightsAdapter
from src.adapters.blue_archive import BlueArchiveAdapter
from src.adapters.endfield import EndfieldAdapter
from src.adapters.nikke import NikkeAdapter
from src.adapters.nte import NTEAdapter
from src.config import CN_TZ

FIXTURES = Path(__file__).parent / "fixtures"


def test_discover_adapters_registers_t2_games() -> None:
    ids = {cls.game_id for cls in discover_adapters()}
    assert {"arknights", "blue_archive", "endfield", "nikke", "nte"}.issubset(ids)


def test_web_utils_helpers() -> None:
    ref = datetime(2026, 11, 20, 12, 0, tzinfo=CN_TZ)

    assert infer_channel("Livestream reward code") == "前瞻直播"
    assert infer_channel("Join our Discord event") == "Discord"
    assert infer_channel("Follow on Twitter for rewards") == "X/推特"
    assert infer_channel("B站特别活动") == "B站"
    assert infer_channel("TapTap专属福利") == "TapTap"
    assert infer_channel("媒体合作礼包") == "媒体合作"
    assert infer_channel("Pyroxene x480", default="") == ""

    assert is_single_use_code_line("ABC12345 - single-use personal code")
    assert is_single_use_code_line("one-per-account unique key")
    assert is_single_use_code_line("一人一码 限单账号使用")
    assert not is_single_use_code_line("NIKKE2026LIVE - Gems x300")

    assert is_en_maintenance_title("11/24(Tue) Maintenance Notice")
    assert is_en_maintenance_title("December 3 Patch Notes")
    assert is_en_maintenance_title("メンテナンスのお知らせ")
    assert not is_en_maintenance_title("Character Spotlight: Shiroko")

    assert is_valid_promo_code("NIKKE2026LIVE")
    assert not is_valid_promo_code("REPORTED")
    assert not is_valid_promo_code("FF00AA")
    assert not is_valid_promo_code("123456")

    start, end = parse_english_maintenance_range("11/24 (Tue) 02:00 – 06:00 (UTC)", ref)
    assert start == datetime(2026, 11, 24, 10, 0, tzinfo=CN_TZ)
    assert end == datetime(2026, 11, 24, 14, 0, tzinfo=CN_TZ)


async def test_nikke_adapter_normal_and_filtering() -> None:
    now = datetime(2026, 12, 1, 12, 0, tzinfo=CN_TZ)
    cd_keys_html = (FIXTURES / "nikke_cd_keys.html").read_text(encoding="utf-8")
    pt_html = (FIXTURES / "nikke_pockettactics.html").read_text(encoding="utf-8")
    news_html = (
        (FIXTURES / "nikke_news.html").read_text(encoding="utf-8")
        + '\n<article><h2 class="entry-title">'
        '<a href="https://nikke.gg/december-cd-keys-live/">December CD Keys</a>'
        "</h2></article>"
    )
    patch_html = (FIXTURES / "nikke_patch_notes.html").read_text(encoding="utf-8")
    news_code_html = (
        "<html><body><p>Redeem code: EXPIREDTABLE1 - Gems x300</p>"
        "<p>Redeem code: NEWSCODE2026 - Gems x100</p></body></html>"
    )

    with respx.mock(assert_all_called=False) as mock:
        mock.get("https://nikke.gg/cd-keys-guide/").mock(
            return_value=httpx.Response(200, text=cd_keys_html)
        )
        pt_route = mock.get("https://www.pockettactics.com/nikke/codes").mock(
            return_value=httpx.Response(200, text=pt_html)
        )
        mock.get("https://nikke.gg/news/").mock(return_value=httpx.Response(200, text=news_html))
        mock.get("https://nikke.gg/december-3-patch-notes/").mock(
            return_value=httpx.Response(200, text=patch_html)
        )
        mock.get("https://nikke.gg/december-cd-keys-live/").mock(
            return_value=httpx.Response(200, text=news_code_html)
        )

        async with httpx.AsyncClient() as client:
            adapter = NikkeAdapter(client=client, llm=None, now=now)
            codes = await adapter.fetch_codes()
            maint = await adapter.fetch_maintenance()

    # Primary nikke.gg succeeded -> PocketTactics must not be called
    assert pt_route.call_count == 0
    by_code = {c.code: c for c in codes}
    assert set(by_code) == {"NIKKE2026LIVE", "NIKKE1104", "NIKKEOLD2025", "NEWSCODE2026"}
    assert by_code["NIKKE2026LIVE"].channel == "前瞻直播"
    assert "限额" in by_code["NIKKE2026LIVE"].tags
    assert "常驻" in by_code["NIKKE1104"].tags
    assert "往期" in by_code["NIKKEOLD2025"].tags
    assert "MAXEDCODE88" not in by_code
    assert "SINGLEUSE999" not in by_code
    assert "OLDROWCODE" not in by_code
    assert "EXPIREDTABLE1" not in by_code
    assert "NIKKEDISCORD1" not in by_code

    assert len(maint) == 1
    assert maint[0].server == "global"
    assert maint[0].start_time == datetime(2026, 12, 3, 10, 0, tzinfo=CN_TZ)
    assert maint[0].end_time == datetime(2026, 12, 3, 14, 0, tzinfo=CN_TZ)
    assert "Gems x300" in maint[0].compensation


async def test_nikke_adapter_pockettactics_fallback_when_primary_fails_or_empty() -> None:
    now = datetime(2026, 12, 1, 12, 0, tzinfo=CN_TZ)
    pt_html = (FIXTURES / "nikke_pockettactics.html").read_text(encoding="utf-8")

    # 1. nikke.gg fails (500) -> falls back to PocketTactics
    with respx.mock() as mock:
        mock.get("https://nikke.gg/cd-keys-guide/").mock(
            return_value=httpx.Response(500, text="down")
        )
        pt_route = mock.get("https://www.pockettactics.com/nikke/codes").mock(
            return_value=httpx.Response(200, text=pt_html)
        )
        mock.get("https://nikke.gg/news/").mock(return_value=httpx.Response(500, text="down"))

        async with httpx.AsyncClient() as client:
            adapter = NikkeAdapter(client=client, llm=None, now=now)
            codes = await adapter.fetch_codes()

    assert pt_route.call_count == 1
    assert {c.code for c in codes} == {"NIKKEDISCORD1", "NIKKE2026LIVE"}
    assert {c.channel for c in codes if c.code == "NIKKEDISCORD1"} == {"Discord"}

    # 2. nikke.gg returns empty table -> falls back to PocketTactics
    with respx.mock() as mock:
        mock.get("https://nikke.gg/cd-keys-guide/").mock(
            return_value=httpx.Response(200, text="<html><body></body></html>")
        )
        pt_route2 = mock.get("https://www.pockettactics.com/nikke/codes").mock(
            return_value=httpx.Response(200, text=pt_html)
        )
        mock.get("https://nikke.gg/news/").mock(
            return_value=httpx.Response(200, text="<html><body></body></html>")
        )

        async with httpx.AsyncClient() as client:
            adapter = NikkeAdapter(client=client, llm=None, now=now)
            codes_empty = await adapter.fetch_codes()

    assert pt_route2.call_count == 1
    assert {c.code for c in codes_empty} == {"NIKKEDISCORD1", "NIKKE2026LIVE"}


async def test_nikke_adapter_partial_failure_and_all_fail() -> None:
    now = datetime(2026, 12, 1, 12, 0, tzinfo=CN_TZ)
    cd_keys_html = (FIXTURES / "nikke_cd_keys.html").read_text(encoding="utf-8")

    with respx.mock(assert_all_called=False) as mock:
        mock.get("https://nikke.gg/cd-keys-guide/").mock(
            return_value=httpx.Response(200, text=cd_keys_html)
        )
        pt_route = mock.get("https://www.pockettactics.com/nikke/codes").mock(
            return_value=httpx.Response(500, text="error")
        )
        mock.get("https://nikke.gg/news/").mock(return_value=httpx.Response(500, text="error"))

        async with httpx.AsyncClient() as client:
            adapter = NikkeAdapter(client=client, llm=None, now=now)
            codes = await adapter.fetch_codes()
            with pytest.raises(RuntimeError):
                await adapter.fetch_maintenance()

    assert pt_route.call_count == 0
    assert {c.code for c in codes} == {"NIKKE2026LIVE", "NIKKE1104", "NIKKEOLD2025"}

    with respx.mock() as mock:
        mock.get("https://nikke.gg/cd-keys-guide/").mock(
            return_value=httpx.Response(500, text="down")
        )
        mock.get("https://www.pockettactics.com/nikke/codes").mock(
            return_value=httpx.Response(500, text="down")
        )
        mock.get("https://nikke.gg/news/").mock(return_value=httpx.Response(500, text="down"))

        async with httpx.AsyncClient() as client:
            adapter = NikkeAdapter(client=client, llm=None, now=now)
            with pytest.raises(RuntimeError):
                await adapter.fetch_codes()


async def test_blue_archive_adapter_cn_global_jp() -> None:
    now = datetime(2026, 11, 24, 12, 0, tzinfo=CN_TZ)
    cn_news = json.loads((FIXTURES / "ba_cn_news.json").read_text(encoding="utf-8"))
    en_threads = json.loads((FIXTURES / "ba_en_threads.json").read_text(encoding="utf-8"))
    en_maint = json.loads((FIXTURES / "ba_en_maint_thread.json").read_text(encoding="utf-8"))
    en_event = json.loads((FIXTURES / "ba_en_event_thread.json").read_text(encoding="utf-8"))
    jp_index = json.loads((FIXTURES / "ba_jp_index.json").read_text(encoding="utf-8"))
    jp_notice = (FIXTURES / "ba_jp_notice.html").read_text(encoding="utf-8")

    with respx.mock() as mock:
        mock.get("https://bluearchive-cn.com/api/news/list").mock(
            return_value=httpx.Response(200, json=cn_news)
        )
        for bid in (3217, 3218, 3219):
            mock.get(f"https://forum.nexon.com/api/v1/board/{bid}/threads").mock(
                return_value=httpx.Response(200, json=en_threads)
            )
        mock.get("https://forum.nexon.com/api/v1/thread/3584147").mock(
            return_value=httpx.Response(200, json=en_maint)
        )
        mock.get("https://forum.nexon.com/api/v1/thread/3587150").mock(
            return_value=httpx.Response(200, json=en_event)
        )
        mock.get("https://prod-noticeindex.bluearchiveyostar.com/prod/index.json").mock(
            return_value=httpx.Response(200, json=jp_index)
        )
        mock.get("https://prod-notice.bluearchiveyostar.com/prod/1085/notice.html").mock(
            return_value=httpx.Response(200, text=jp_notice)
        )
        mock.get("https://prod-notice.bluearchiveyostar.com/prod/1086/code.html").mock(
            return_value=httpx.Response(200, text=jp_notice)
        )

        async with httpx.AsyncClient() as client:
            adapter = BlueArchiveAdapter(client=client, llm=None, now=now)
            codes = await adapter.fetch_codes()
            maint = await adapter.fetch_maintenance()

    by_code = {c.code: c for c in codes}
    assert set(by_code) == {"BACNLIVE2026", "BAGLOBALLIVE26", "BAJPLIVE2026"}
    assert by_code["BACNLIVE2026"].server == "cn"
    assert by_code["BAGLOBALLIVE26"].server == "global"
    assert by_code["BAJPLIVE2026"].server == "global"
    assert by_code["BAJPLIVE2026"].channel == "日服"
    assert "日服" in by_code["BAJPLIVE2026"].tags
    assert "BASINGLE999" not in by_code

    assert len(maint) == 3
    servers = {m.server for m in maint}
    assert servers == {"cn", "global"}
    jp_maint = [m for m in maint if "[日服]" in m.title]
    assert len(jp_maint) == 1
    assert jp_maint[0].start_time == datetime(2026, 11, 25, 10, 0, tzinfo=CN_TZ)
    assert jp_maint[0].end_time == datetime(2026, 11, 25, 18, 0, tzinfo=CN_TZ)


async def test_blue_archive_adapter_partial_failure_and_all_fail() -> None:
    now = datetime(2026, 11, 24, 12, 0, tzinfo=CN_TZ)
    cn_news = json.loads((FIXTURES / "ba_cn_news.json").read_text(encoding="utf-8"))

    with respx.mock() as mock:
        mock.get("https://bluearchive-cn.com/api/news/list").mock(
            return_value=httpx.Response(200, json=cn_news)
        )
        for bid in (3217, 3218, 3219):
            mock.get(f"https://forum.nexon.com/api/v1/board/{bid}/threads").mock(
                return_value=httpx.Response(500, text="down")
            )
        mock.get("https://prod-noticeindex.bluearchiveyostar.com/prod/index.json").mock(
            return_value=httpx.Response(500, text="down")
        )

        async with httpx.AsyncClient() as client:
            adapter = BlueArchiveAdapter(client=client, llm=None, now=now)
            codes = await adapter.fetch_codes()
            maint = await adapter.fetch_maintenance()

    assert [c.code for c in codes] == ["BACNLIVE2026"]
    assert len(maint) == 1 and maint[0].server == "cn"

    with respx.mock() as mock:
        mock.get("https://bluearchive-cn.com/api/news/list").mock(
            return_value=httpx.Response(500, text="down")
        )
        for bid in (3217, 3218, 3219):
            mock.get(f"https://forum.nexon.com/api/v1/board/{bid}/threads").mock(
                return_value=httpx.Response(500, text="down")
            )
        mock.get("https://prod-noticeindex.bluearchiveyostar.com/prod/index.json").mock(
            return_value=httpx.Response(500, text="down")
        )

        async with httpx.AsyncClient() as client:
            adapter = BlueArchiveAdapter(client=client, llm=None, now=now)
            with pytest.raises(RuntimeError):
                await adapter.fetch_codes()
            with pytest.raises(RuntimeError):
                await adapter.fetch_maintenance()


async def test_blue_archive_nexon_403_short_circuits_and_caches_across_fetches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 11, 24, 12, 0, tzinfo=CN_TZ)
    cn_news = json.loads((FIXTURES / "ba_cn_news.json").read_text(encoding="utf-8"))
    jp_index = json.loads((FIXTURES / "ba_jp_index.json").read_text(encoding="utf-8"))
    jp_notice = (FIXTURES / "ba_jp_notice.html").read_text(encoding="utf-8")

    info_logs: list[str] = []
    warn_logs: list[str] = []

    class _LogSpy:
        def debug(self, *a, **kw):
            pass

        def info(self, msg, *args, **kw):
            info_logs.append(msg % args if args else str(msg))

        def warning(self, msg, *args, **kw):
            warn_logs.append(msg % args if args else str(msg))

    monkeypatch.setattr(ba_mod, "logger", _LogSpy())

    with respx.mock(assert_all_called=False) as mock:
        mock.get("https://bluearchive-cn.com/api/news/list").mock(
            return_value=httpx.Response(200, json=cn_news)
        )
        b3217 = mock.get("https://forum.nexon.com/api/v1/board/3217/threads").mock(
            return_value=httpx.Response(403, text="Forbidden")
        )
        b3218 = mock.get("https://forum.nexon.com/api/v1/board/3218/threads").mock(
            return_value=httpx.Response(403, text="Forbidden")
        )
        b3219 = mock.get("https://forum.nexon.com/api/v1/board/3219/threads").mock(
            return_value=httpx.Response(403, text="Forbidden")
        )
        mock.get("https://prod-noticeindex.bluearchiveyostar.com/prod/index.json").mock(
            return_value=httpx.Response(200, json=jp_index)
        )
        mock.get("https://prod-notice.bluearchiveyostar.com/prod/1085/notice.html").mock(
            return_value=httpx.Response(200, text=jp_notice)
        )
        mock.get("https://prod-notice.bluearchiveyostar.com/prod/1086/code.html").mock(
            return_value=httpx.Response(200, text=jp_notice)
        )

        async with httpx.AsyncClient() as client:
            adapter = BlueArchiveAdapter(client=client, llm=None, now=now)
            codes = await adapter.fetch_codes()
            maint = await adapter.fetch_maintenance()

    assert {c.code for c in codes} == {"BACNLIVE2026", "BAJPLIVE2026"}
    assert len(maint) == 2
    assert b3217.call_count == 1
    assert b3218.call_count == 0
    assert b3219.call_count == 0
    assert len(info_logs) == 1
    assert "HTTP 403" in info_logs[0]
    assert warn_logs == []

    # If CN + EN(403) + JP all fail, RuntimeError must still be raised
    with respx.mock(assert_all_called=False) as mock:
        mock.get("https://bluearchive-cn.com/api/news/list").mock(
            return_value=httpx.Response(500, text="down")
        )
        mock.get("https://forum.nexon.com/api/v1/board/3217/threads").mock(
            return_value=httpx.Response(403, text="Forbidden")
        )
        mock.get("https://prod-noticeindex.bluearchiveyostar.com/prod/index.json").mock(
            return_value=httpx.Response(500, text="down")
        )

        async with httpx.AsyncClient() as client:
            adapter = BlueArchiveAdapter(client=client, llm=None, now=now)
            with pytest.raises(RuntimeError):
                await adapter.fetch_codes()
            with pytest.raises(RuntimeError):
                await adapter.fetch_maintenance()


async def test_arknights_adapter_cn_meta_global() -> None:
    now = datetime(2026, 12, 1, 12, 0, tzinfo=CN_TZ)
    cn_news = json.loads((FIXTURES / "ak_cn_news.json").read_text(encoding="utf-8"))
    cn_maint_html = (FIXTURES / "ak_cn_maint_detail.html").read_text(encoding="utf-8")
    cn_code_html = (FIXTURES / "ak_cn_code_detail.html").read_text(encoding="utf-8")
    meta_json = json.loads((FIXTURES / "ak_announce_meta.json").read_text(encoding="utf-8"))
    global_json = json.loads((FIXTURES / "ak_global_news.json").read_text(encoding="utf-8"))

    with respx.mock() as mock:
        mock.get("https://ak.hypergryph.com/api/news").mock(
            return_value=httpx.Response(200, json=cn_news)
        )
        mock.get("https://ak.hypergryph.com/news/6239").mock(
            return_value=httpx.Response(200, text=cn_maint_html)
        )
        mock.get("https://ak.hypergryph.com/news/6240").mock(
            return_value=httpx.Response(200, text=cn_code_html)
        )
        mock.get(
            "https://ak-conf.hypergryph.com/config/prod/announce_meta/Android/announcement.meta.json"
        ).mock(return_value=httpx.Response(200, json=meta_json))
        mock.get("https://ak.hycdn.cn/announce/Android/announcement/2069.html").mock(
            return_value=httpx.Response(
                200, text="<p>闪断更新时间：2026年11月20日 16:00 ~ 16:10</p>"
            )
        )
        mock.get("https://www.arknights.global/api/resource/news/list").mock(
            return_value=httpx.Response(200, json=global_json)
        )

        async with httpx.AsyncClient() as client:
            adapter = ArknightsAdapter(client=client, llm=None, now=now)
            codes = await adapter.fetch_codes()
            maint = await adapter.fetch_maintenance()

    assert {c.code for c in codes} == {"AKCN2026GIFT", "AKGLOBAL2026"}
    assert len(maint) == 3
    global_m = [m for m in maint if m.server == "global"][0]
    assert global_m.start_time == datetime(2026, 12, 3, 15, 0, tzinfo=CN_TZ)
    assert global_m.end_time == datetime(2026, 12, 3, 21, 0, tzinfo=CN_TZ)


async def test_arknights_adapter_partial_failure_and_all_fail() -> None:
    now = datetime(2026, 12, 1, 12, 0, tzinfo=CN_TZ)
    cn_news = json.loads((FIXTURES / "ak_cn_news.json").read_text(encoding="utf-8"))
    cn_maint_html = (FIXTURES / "ak_cn_maint_detail.html").read_text(encoding="utf-8")
    cn_code_html = (FIXTURES / "ak_cn_code_detail.html").read_text(encoding="utf-8")

    with respx.mock() as mock:
        mock.get("https://ak.hypergryph.com/api/news").mock(
            return_value=httpx.Response(200, json=cn_news)
        )
        mock.get("https://ak.hypergryph.com/news/6239").mock(
            return_value=httpx.Response(200, text=cn_maint_html)
        )
        mock.get("https://ak.hypergryph.com/news/6240").mock(
            return_value=httpx.Response(200, text=cn_code_html)
        )
        mock.get(
            "https://ak-conf.hypergryph.com/config/prod/announce_meta/Android/announcement.meta.json"
        ).mock(return_value=httpx.Response(500, text="down"))
        mock.get("https://www.arknights.global/api/resource/news/list").mock(
            return_value=httpx.Response(500, text="down")
        )

        async with httpx.AsyncClient() as client:
            adapter = ArknightsAdapter(client=client, llm=None, now=now)
            codes = await adapter.fetch_codes()
            maint = await adapter.fetch_maintenance()

    assert [c.code for c in codes] == ["AKCN2026GIFT"]
    assert len(maint) == 1 and maint[0].server == "cn"

    with respx.mock() as mock:
        mock.get("https://ak.hypergryph.com/api/news").mock(
            return_value=httpx.Response(500, text="down")
        )
        mock.get(
            "https://ak-conf.hypergryph.com/config/prod/announce_meta/Android/announcement.meta.json"
        ).mock(return_value=httpx.Response(500, text="down"))
        mock.get("https://www.arknights.global/api/resource/news/list").mock(
            return_value=httpx.Response(500, text="down")
        )

        async with httpx.AsyncClient() as client:
            adapter = ArknightsAdapter(client=client, llm=None, now=now)
            with pytest.raises(RuntimeError):
                await adapter.fetch_codes()
            with pytest.raises(RuntimeError):
                await adapter.fetch_maintenance()


async def test_endfield_adapter_cn_global_and_pockettactics() -> None:
    now = datetime(2026, 11, 25, 9, 0, tzinfo=CN_TZ)
    cn_news = (FIXTURES / "endfield_cn_news.html").read_text(encoding="utf-8")
    cn_maint = (FIXTURES / "endfield_cn_maint_detail.html").read_text(encoding="utf-8")
    cn_code = (FIXTURES / "endfield_cn_code_detail.html").read_text(encoding="utf-8")
    gl_news = (FIXTURES / "endfield_global_news.html").read_text(encoding="utf-8")
    gl_maint = (FIXTURES / "endfield_global_detail.html").read_text(encoding="utf-8")
    pt_html = (FIXTURES / "endfield_pockettactics.html").read_text(encoding="utf-8")

    with respx.mock() as mock:
        mock.get("https://endfield.hypergryph.com/news").mock(
            return_value=httpx.Response(200, text=cn_news)
        )
        mock.get("https://endfield.hypergryph.com/news/5979").mock(
            return_value=httpx.Response(200, text=cn_maint)
        )
        mock.get("https://endfield.hypergryph.com/news/0419").mock(
            return_value=httpx.Response(200, text=cn_code)
        )
        mock.get("https://endfield.gryphline.com/en-us/news").mock(
            return_value=httpx.Response(200, text=gl_news)
        )
        mock.get("https://endfield.gryphline.com/en-us/news/0740").mock(
            return_value=httpx.Response(200, text=gl_maint)
        )
        mock.get("https://www.pockettactics.com/arknights-endfield/codes").mock(
            return_value=httpx.Response(200, text=pt_html)
        )

        async with httpx.AsyncClient() as client:
            adapter = EndfieldAdapter(client=client, llm=None, now=now)
            codes = await adapter.fetch_codes()
            maint = await adapter.fetch_maintenance()

    by_code = {c.code: c for c in codes}
    assert set(by_code) == {"ENDFIELDCN2026", "ENDFIELDGIFT", "AKENDFIELDSUB"}
    assert by_code["ENDFIELDCN2026"].server == "cn"
    assert by_code["AKENDFIELDSUB"].channel == "Discord"
    assert "ENDFIELDSINGLE" not in by_code
    assert "RETURNOFALL" not in by_code

    assert len(maint) == 2
    by_server = {m.server: m for m in maint}
    assert by_server["cn"].status == "ongoing"
    assert "嵌晶玉" in by_server["cn"].compensation
    assert by_server["global"].start_time == datetime(2026, 11, 25, 6, 0, tzinfo=CN_TZ)
    assert by_server["global"].end_time == datetime(2026, 11, 25, 12, 0, tzinfo=CN_TZ)


async def test_endfield_adapter_partial_failure_and_all_fail() -> None:
    now = datetime(2026, 11, 25, 9, 0, tzinfo=CN_TZ)
    pt_html = (FIXTURES / "endfield_pockettactics.html").read_text(encoding="utf-8")
    cn_news = (FIXTURES / "endfield_cn_news.html").read_text(encoding="utf-8")
    cn_maint = (FIXTURES / "endfield_cn_maint_detail.html").read_text(encoding="utf-8")
    cn_code = (FIXTURES / "endfield_cn_code_detail.html").read_text(encoding="utf-8")

    with respx.mock() as mock:
        mock.get("https://endfield.hypergryph.com/news").mock(
            return_value=httpx.Response(200, text=cn_news)
        )
        mock.get("https://endfield.hypergryph.com/news/5979").mock(
            return_value=httpx.Response(200, text=cn_maint)
        )
        mock.get("https://endfield.hypergryph.com/news/0419").mock(
            return_value=httpx.Response(200, text=cn_code)
        )
        mock.get("https://endfield.gryphline.com/en-us/news").mock(
            return_value=httpx.Response(500, text="down")
        )
        mock.get("https://www.pockettactics.com/arknights-endfield/codes").mock(
            return_value=httpx.Response(200, text=pt_html)
        )

        async with httpx.AsyncClient() as client:
            adapter = EndfieldAdapter(client=client, llm=None, now=now)
            codes = await adapter.fetch_codes()
            maint = await adapter.fetch_maintenance()

    assert {c.code for c in codes} == {"ENDFIELDCN2026", "ENDFIELDGIFT", "AKENDFIELDSUB"}
    assert len(maint) == 1 and maint[0].server == "cn"

    with respx.mock() as mock:
        mock.get("https://endfield.hypergryph.com/news").mock(
            return_value=httpx.Response(500, text="down")
        )
        mock.get("https://endfield.gryphline.com/en-us/news").mock(
            return_value=httpx.Response(500, text="down")
        )
        mock.get("https://www.pockettactics.com/arknights-endfield/codes").mock(
            return_value=httpx.Response(500, text="down")
        )

        async with httpx.AsyncClient() as client:
            adapter = EndfieldAdapter(client=client, llm=None, now=now)
            with pytest.raises(RuntimeError):
                await adapter.fetch_codes()
            with pytest.raises(RuntimeError):
                await adapter.fetch_maintenance()


async def test_nte_adapter_cn_global_and_prydwen_primary() -> None:
    now = datetime(2026, 12, 1, 12, 0, tzinfo=CN_TZ)
    cn_js = (FIXTURES / "nte_cn_news.js").read_text(encoding="utf-8")
    cn_maint = (FIXTURES / "nte_cn_maint_detail.html").read_text(encoding="utf-8")
    cn_code = (FIXTURES / "nte_cn_code_detail.html").read_text(encoding="utf-8")
    gl_js = (FIXTURES / "nte_global_news.js").read_text(encoding="utf-8")
    gl_maint = (FIXTURES / "nte_global_maint_detail.html").read_text(encoding="utf-8")
    prydwen_html = (FIXTURES / "nte_prydwen_codes.html").read_text(encoding="utf-8")

    with respx.mock(assert_all_called=False) as mock:
        cn_js_route = mock.get("https://yh.wanmei.com/include/newsData20260112.js").mock(
            return_value=httpx.Response(200, text=cn_js)
        )
        mock.get("https://yh.wanmei.com/news/gamebroad/20261125/265226.html").mock(
            return_value=httpx.Response(200, text=cn_maint)
        )
        mock.get("https://yh.wanmei.com/news/gamebroad/20261104/264869.html").mock(
            return_value=httpx.Response(200, text="<html><body><p>暂无详情</p></body></html>")
        )
        mock.get("https://yh.wanmei.com/news/gamenews/20261101/264800.html").mock(
            return_value=httpx.Response(200, text=cn_code)
        )
        gl_js_route = mock.get("https://nte.perfectworld.com/include/newsData20260112.js").mock(
            return_value=httpx.Response(200, text=gl_js)
        )
        gl_maint_route = mock.get(
            "https://nte.perfectworld.com/cn/article/news/gamebroad/20261130/265296.html"
        ).mock(return_value=httpx.Response(200, text=gl_maint))
        mock.get("https://www.prydwen.gg/neverness-to-everness/codes").mock(
            return_value=httpx.Response(200, text=prydwen_html)
        )
        ntebuild_route = mock.get("https://www.ntebuild.com/codes").mock(
            return_value=httpx.Response(200, text="<html></html>")
        )
        pt_route = mock.get("https://www.pockettactics.com/neverness-to-everness/codes").mock(
            return_value=httpx.Response(200, text="<html></html>")
        )

        async with httpx.AsyncClient() as client:
            adapter = NTEAdapter(client=client, llm=None, now=now)
            codes = await adapter.fetch_codes()
            maint = await adapter.fetch_maintenance()

    # Single-run caching & deduplication
    assert cn_js_route.call_count == 1
    assert gl_js_route.call_count == 1
    assert gl_maint_route.call_count == 1
    # Prydwen succeeded -> fallback aggregators must not be called
    assert ntebuild_route.call_count == 0
    assert pt_route.call_count == 0

    by_code = {c.code: c for c in codes}
    assert set(by_code) == {"COMEBACK", "NTEGIFT", "NTECN2026LIVE"}
    assert by_code["COMEBACK"].server == "global"
    assert by_code["COMEBACK"].rewards == "Fabricated Dice ×1"
    assert by_code["NTEGIFT"].channel == "前瞻直播"
    assert by_code["NTEGIFT"].rewards == "Annulith ×50, Rising Hunter Guide ×5"
    assert by_code["NTEGIFT"].expire_at == datetime(2026, 12, 20, 23, 59, tzinfo=CN_TZ)
    assert by_code["NTECN2026LIVE"].server == "cn"
    assert by_code["NTECN2026LIVE"].expire_at == datetime(2026, 12, 31, 23, 59, tzinfo=CN_TZ)
    assert "MANUALEXP" not in by_code
    assert "ARCHIVED01" not in by_code
    assert "SINGLE99" not in by_code
    assert "NTESINGLE123" not in by_code

    assert len(maint) == 2
    by_srv = {m.server: m for m in maint}
    assert by_srv["cn"].start_time == datetime(2026, 11, 26, 6, 0, tzinfo=CN_TZ)
    assert by_srv["cn"].end_time == datetime(2026, 11, 26, 11, 0, tzinfo=CN_TZ)
    assert "环石*300" in by_srv["cn"].compensation
    assert by_srv["global"].start_time == datetime(2026, 12, 2, 6, 0, tzinfo=CN_TZ)
    assert by_srv["global"].end_time == datetime(2026, 12, 2, 11, 0, tzinfo=CN_TZ)


async def test_nte_adapter_fallbacks_and_html_listing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 1, 12, 0, tzinfo=CN_TZ)
    ntebuild_html = (FIXTURES / "nte_ntebuild_codes.html").read_text(encoding="utf-8")
    pt_html = (FIXTURES / "nte_pockettactics_codes.html").read_text(encoding="utf-8")
    cn_maint = (FIXTURES / "nte_cn_maint_detail.html").read_text(encoding="utf-8")
    cn_board_html = (
        '<div class="header"><a href="/ignore.html"><h2 class="title">Header</h2></a></div>'
        '<div class="listNews">'
        '<a href="/news/gamebroad/20261125/265226.html">'
        '<div class="listItem"><h2 class="title">《异环》11月26日停服维护公告</h2></div></a>'
        '<a href="/news/gamebroad/20261113/265045.html">'
        '<div class="listItem"><h2 class="title">《异环》11月13日不停服更新公告</h2></div></a>'
        "</div><div class=\"abs auto listPage\"></div>"
    )

    info_logs: list[str] = []
    warn_logs: list[str] = []

    class _LogSpy:
        def debug(self, *a, **kw):
            pass

        def info(self, msg, *args, **kw):
            info_logs.append(msg % args if args else str(msg))

        def warning(self, msg, *args, **kw):
            warn_logs.append(msg % args if args else str(msg))

    monkeypatch.setattr(nte_mod, "logger", _LogSpy())

    # 1. Prydwen 403 -> logs INFO and falls back to NTEBuild; JS 404 -> falls back to HTML listing
    with respx.mock(assert_all_called=False) as mock:
        mock.get("https://www.prydwen.gg/neverness-to-everness/codes").mock(
            return_value=httpx.Response(403, text="Forbidden")
        )
        mock.get("https://www.ntebuild.com/codes").mock(
            return_value=httpx.Response(200, text=ntebuild_html)
        )
        pt_route = mock.get("https://www.pockettactics.com/neverness-to-everness/codes").mock(
            return_value=httpx.Response(200, text=pt_html)
        )
        mock.get("https://yh.wanmei.com/include/newsData20260112.js").mock(
            return_value=httpx.Response(404, text="not found")
        )
        mock.get("https://yh.wanmei.com/news/gamebroad/index.html").mock(
            return_value=httpx.Response(200, text=cn_board_html)
        )
        mock.get("https://yh.wanmei.com/news/gamenews/index.html").mock(
            return_value=httpx.Response(200, text='<div class="listNews"></div>')
        )
        mock.get("https://yh.wanmei.com/news/gamebroad/20261125/265226.html").mock(
            return_value=httpx.Response(200, text=cn_maint)
        )
        mock.get("https://nte.perfectworld.com/include/newsData20260112.js").mock(
            return_value=httpx.Response(500, text="down")
        )
        mock.get("https://nte.perfectworld.com/cn/article/news/gamebroad/index.html").mock(
            return_value=httpx.Response(500, text="down")
        )
        mock.get("https://nte.perfectworld.com/cn/article/news/gamenews/index.html").mock(
            return_value=httpx.Response(500, text="down")
        )

        async with httpx.AsyncClient() as client:
            adapter = NTEAdapter(client=client, llm=None, now=now)
            codes = await adapter.fetch_codes()
            maint = await adapter.fetch_maintenance()

    assert pt_route.call_count == 0
    by_code = {c.code: c for c in codes}
    assert set(by_code) == {"CALLELYMS", "COMEBACK"}
    assert by_code["CALLELYMS"].rewards == "30 Annulith, 20,000 Fons"
    assert len(maint) == 1 and maint[0].server == "cn"
    assert any("HTTP 403" in log for log in info_logs)

    # 2. Prydwen + NTEBuild fail -> falls back to PocketTactics
    with respx.mock(assert_all_called=False) as mock:
        mock.get("https://www.prydwen.gg/neverness-to-everness/codes").mock(
            return_value=httpx.Response(500, text="down")
        )
        mock.get("https://www.ntebuild.com/codes").mock(
            return_value=httpx.Response(500, text="down")
        )
        mock.get("https://www.pockettactics.com/neverness-to-everness/codes").mock(
            return_value=httpx.Response(200, text=pt_html)
        )
        mock.get("https://yh.wanmei.com/include/newsData20260112.js").mock(
            return_value=httpx.Response(200, text="var newsdataObj = {};")
        )
        mock.get("https://yh.wanmei.com/news/gamebroad/index.html").mock(
            return_value=httpx.Response(200, text="<html></html>")
        )
        mock.get("https://yh.wanmei.com/news/gamenews/index.html").mock(
            return_value=httpx.Response(200, text="<html></html>")
        )
        mock.get("https://nte.perfectworld.com/include/newsData20260112.js").mock(
            return_value=httpx.Response(200, text="var newsdataObj = {};")
        )
        mock.get("https://nte.perfectworld.com/cn/article/news/gamebroad/index.html").mock(
            return_value=httpx.Response(200, text="<html></html>")
        )
        mock.get("https://nte.perfectworld.com/cn/article/news/gamenews/index.html").mock(
            return_value=httpx.Response(200, text="<html></html>")
        )

        async with httpx.AsyncClient() as client:
            adapter = NTEAdapter(client=client, llm=None, now=now)
            pt_codes = await adapter.fetch_codes()

    assert {c.code for c in pt_codes} == {"NTEGIFT", "NTESUB01"}


async def test_nte_adapter_all_sources_fail() -> None:
    now = datetime(2026, 12, 1, 12, 0, tzinfo=CN_TZ)
    with respx.mock(assert_all_called=False) as mock:
        mock.get("https://www.prydwen.gg/neverness-to-everness/codes").mock(
            return_value=httpx.Response(500, text="down")
        )
        mock.get("https://www.ntebuild.com/codes").mock(
            return_value=httpx.Response(500, text="down")
        )
        mock.get("https://www.pockettactics.com/neverness-to-everness/codes").mock(
            return_value=httpx.Response(500, text="down")
        )
        mock.get("https://yh.wanmei.com/include/newsData20260112.js").mock(
            return_value=httpx.Response(500, text="down")
        )
        mock.get("https://yh.wanmei.com/news/gamebroad/index.html").mock(
            return_value=httpx.Response(500, text="down")
        )
        mock.get("https://yh.wanmei.com/news/gamenews/index.html").mock(
            return_value=httpx.Response(500, text="down")
        )
        mock.get("https://nte.perfectworld.com/include/newsData20260112.js").mock(
            return_value=httpx.Response(500, text="down")
        )
        mock.get("https://nte.perfectworld.com/cn/article/news/gamebroad/index.html").mock(
            return_value=httpx.Response(500, text="down")
        )
        mock.get("https://nte.perfectworld.com/cn/article/news/gamenews/index.html").mock(
            return_value=httpx.Response(500, text="down")
        )

        async with httpx.AsyncClient() as client:
            adapter = NTEAdapter(client=client, llm=None, now=now)
            with pytest.raises(RuntimeError):
                await adapter.fetch_codes()
            with pytest.raises(RuntimeError):
                await adapter.fetch_maintenance()
