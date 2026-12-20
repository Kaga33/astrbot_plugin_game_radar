from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import httpx
import pytest
import respx

from src.adapters import _web_utils as web_utils_mod
from src.adapters import blue_archive as ba_mod
from src.adapters import discover_adapters
from src.adapters import nte as nte_mod
from src.adapters._web_utils import (
    extract_ali213_cn_scoped_text,
    extract_ali213_codes,
    infer_channel,
    is_en_maintenance_title,
    is_single_use_code_line,
    is_valid_promo_code,
    parse_english_maintenance_range,
    parse_pockettactics_codes,
)
from src.adapters.arknights import ArknightsAdapter
from src.adapters.blue_archive import BlueArchiveAdapter
from src.adapters.endfield import EndfieldAdapter
from src.adapters.nikke import NIKKE_HAYASA_CODES_URL, NikkeAdapter
from src.adapters.nte import NTEAdapter
from src.config import CN_TZ

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def _fast_ali213_for_unit_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(web_utils_mod, "_ALI213_MIN_INTERVAL_SEC", 0.0)
    monkeypatch.setattr(web_utils_mod, "_ALI213_NEXT_ALLOWED_MONO", 0.0)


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
        mock.get(NIKKE_HAYASA_CODES_URL).mock(return_value=httpx.Response(500, text="hayasa down"))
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

    # 1. hayasa + nikke.gg fail (500) -> falls back to PocketTactics
    with respx.mock() as mock:
        mock.get(NIKKE_HAYASA_CODES_URL).mock(return_value=httpx.Response(500, text="down"))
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

    # 2. hayasa + nikke.gg return empty -> falls back to PocketTactics
    with respx.mock() as mock:
        mock.get(NIKKE_HAYASA_CODES_URL).mock(
            return_value=httpx.Response(200, json={"version": 2.5, "cdks": []})
        )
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
        mock.get(NIKKE_HAYASA_CODES_URL).mock(return_value=httpx.Response(500, text="error"))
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
        mock.get(NIKKE_HAYASA_CODES_URL).mock(return_value=httpx.Response(500, text="down"))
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
        mock.get("https://www.pockettactics.com/blue-archive/codes").mock(
            return_value=httpx.Response(
                200,
                text=(
                    "<h2>Active Blue Archive codes</h2><ul>"
                    "<li><strong>DOKIDOKIRAID</strong> - 600 Pyroxene</li></ul>"
                    "<p><strong>Expired codes:</strong></p><ul><li>OLDEXPIRED1</li></ul>"
                ),
            )
        )

        async with httpx.AsyncClient() as client:
            adapter = BlueArchiveAdapter(client=client, llm=None, now=now)
            codes = await adapter.fetch_codes()
            maint = await adapter.fetch_maintenance()

    by_code = {c.code: c for c in codes}
    assert set(by_code) == {"BACNLIVE2026", "BAGLOBALLIVE26", "BAJPLIVE2026", "DOKIDOKIRAID"}
    assert by_code["DOKIDOKIRAID"].server == "global"
    assert "OLDEXPIRED1" not in by_code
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
        mock.get("https://www.pockettactics.com/blue-archive/codes").mock(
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
        mock.get("https://www.pockettactics.com/blue-archive/codes").mock(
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
        mock.get(ba_mod.BA_JP_WEB_NEWS_URL).respond(200, json={"data": {"rows": []}})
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
        mock.get("https://www.pockettactics.com/blue-archive/codes").mock(
            return_value=httpx.Response(200, text="<html></html>")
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

    # If CN + EN(403) + JP + PT all fail, RuntimeError must still be raised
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
        mock.get("https://www.pockettactics.com/blue-archive/codes").mock(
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
        mock.get("https://www.prydwen.gg/arknights-endfield/codes").mock(
            return_value=httpx.Response(500, text="prydwen fallback to pt")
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
        mock.get("https://www.prydwen.gg/arknights-endfield/codes").mock(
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
        mock.get("https://www.prydwen.gg/arknights-endfield/codes").mock(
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
        mock.get(nte_mod.NTE_ALI213_SEARCH_URL).mock(
            return_value=httpx.Response(200, text="<html></html>")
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
        mock.get(nte_mod.NTE_ALI213_SEARCH_URL).mock(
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
        mock.get(nte_mod.NTE_ALI213_SEARCH_URL).mock(
            return_value=httpx.Response(500, text="down")
        )

        async with httpx.AsyncClient() as client:
            adapter = NTEAdapter(client=client, llm=None, now=now)
            with pytest.raises(RuntimeError):
                await adapter.fetch_codes()
            with pytest.raises(RuntimeError):
                await adapter.fetch_maintenance()


def test_nte_html_list_filters_index_and_root_links() -> None:
    page_html = (
        '<div class="listNews">'
        '<a href="https://yh.wanmei.com/index.html">官网首页</a>'
        '<a href="/"><div class="listItem"><h2 class="title">首页入口</h2></div></a>'
        '<a href="/news/gamebroad/index.html">'
        '<div class="listItem"><h2 class="title">公告列表首页</h2></div></a>'
        '<a href="/news/gamebroad/20261209/265463.html">'
        '<div class="listItem">'
        '<h2 class="title">《异环》1.6版本前瞻特别节目 | 情报回顾</h2></div></a>'
        '</div><div class="abs auto listPage"></div>'
    )
    items = nte_mod._parse_list_html(page_html)
    assert len(items) == 1
    assert items[0][0] == "《异环》1.6版本前瞻特别节目 | 情报回顾"
    assert items[0][1] == "/news/gamebroad/20261209/265463.html"
    assert items[0][2] == datetime(2026, 12, 9, 0, 0, tzinfo=CN_TZ)


async def test_nte_official_cn_vision_long_image_extraction() -> None:
    import json

    from src.llm_parser import LLMParser

    now = datetime(2026, 12, 10, 12, 0, tzinfo=CN_TZ)
    cn_js = (
        'var newsdataObj = {"pc": {"news": ['
        '{"title":"《异环》1.6版本前瞻特别节目 | 情报回顾",'
        '"url":"/news/gamebroad/20261209/265463.html","time":"2026-12-09"},'
        '{"title":"《异环》1.3版本前瞻特别节目 | 情报回顾",'
        '"url":"/news/gamenews/20260808/263494.html","time":"2026-08-08"}'
        '], "gamebroad": [], "gamenews": [], "gameevent": []}};'
    )
    recap_16_html = (
        '<html><body><div class="articleContent">'
        "<p>1.6版本前瞻特别节目现已结束，感谢各位鉴定师的收看！</p>"
        '<img src="https://yh.wanmei.com/resources/png/logo.png" width="800"/>'
        '<img src="https://yh.wanmei.com/resources/png/qrcode.png" width="800"/>'
        '<img src="https://yh.wanmei.com/resources/jpg/20261209/small_icon.jpg" width="64"/>'
        '<img src="https://yh.wanmei.com/resources/jpg/20261209/p1.jpg" width="800"/>'
        '<img src="https://yh.wanmei.com/resources/jpg/20261209/p2.jpg" width="800"/>'
        '<img src="https://yh.wanmei.com/resources/jpg/20261209/p3.jpg" width="800"/>'
        '<img src="https://yh.wanmei.com/resources/jpg/20261209/p4.jpg" width="800"/>'
        '<img src="https://yh.wanmei.com/resources/jpg/20261209/p5.jpg" width="800"/>'
        '</div><div class="rel articleBottom"></div></body></html>'
    )
    old_recap_html = (
        '<html><body><div class="articleContent">'
        '<img src="https://yh.wanmei.com/resources/jpg/20260808/old.jpg" width="800"/>'
        '</div><div class="rel articleBottom"></div></body></html>'
    )

    llm = LLMParser(
        api_key="test-key",
        base_url="https://llm.local/v1",
        model="text-model",
        vision_model="vision-model",
    )
    fetched_imgs: list[str] = []

    def img_handler(request: httpx.Request) -> httpx.Response:
        fetched_imgs.append(str(request.url))
        return httpx.Response(
            200, content=b"\xff\xd8\xffdata", headers={"content-type": "image/jpeg"}
        )

    vlm_resp = {
        "choices": [
            {
                "message": {
                    "content": json.dumps(
                        {
                            "codes": [
                                {
                                    "code": "CRAZYPUKALAND",
                                    "rewards": "环石×100、新锐猎人攻略×5、浅色染剂×5、甲硬币×4000",
                                    "expire_at": "12/13 23:59",
                                },
                                {
                                    "code": "RVRomance",
                                    "rewards": "环石×100、资深猎人攻略×5、无彩染剂×5、甲硬币×6000",
                                    "expire_at": "12/13 23:59",
                                },
                                {
                                    "code": "FINALE1217",
                                    "rewards": "环石×100、特级猎人攻略×2、混沌染剂×2、甲硬币×12000",
                                    "expire_at": "12/13 23:59",
                                },
                            ]
                        }
                    )
                }
            }
        ]
    }

    with respx.mock(assert_all_called=False) as mock:
        mock.get("https://www.prydwen.gg/neverness-to-everness/codes").mock(
            return_value=httpx.Response(200, text="<html></html>")
        )
        mock.get("https://www.ntebuild.com/codes").mock(
            return_value=httpx.Response(200, text="<html></html>")
        )
        mock.get("https://www.pockettactics.com/neverness-to-everness/codes").mock(
            return_value=httpx.Response(200, text="<html></html>")
        )
        mock.get("https://yh.wanmei.com/include/newsData20260112.js").mock(
            return_value=httpx.Response(200, text=cn_js)
        )
        mock.get("https://yh.wanmei.com/news/gamebroad/20261209/265463.html").mock(
            return_value=httpx.Response(200, text=recap_16_html)
        )
        mock.get("https://yh.wanmei.com/news/gamenews/20260808/263494.html").mock(
            return_value=httpx.Response(200, text=old_recap_html)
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
        for img_name in ("p3.jpg", "p4.jpg", "p5.jpg"):
            mock.get(f"https://yh.wanmei.com/resources/jpg/20261209/{img_name}").mock(
                side_effect=img_handler
            )
        old_img_route = mock.get("https://yh.wanmei.com/resources/jpg/20260808/old.jpg").mock(
            side_effect=img_handler
        )
        vlm_route = mock.post("https://llm.local/v1/chat/completions").mock(
            return_value=httpx.Response(200, json=vlm_resp)
        )
        ali213_route = mock.get(nte_mod.NTE_ALI213_SEARCH_URL).mock(
            return_value=httpx.Response(200, text="<html></html>")
        )

        async with httpx.AsyncClient() as client:
            adapter = NTEAdapter(client=client, llm=llm, now=now)
            codes = await adapter.fetch_codes()

    # Only last 3 non-decorative content images of recent (<30d) article are sent to VLM
    assert fetched_imgs == [
        "https://yh.wanmei.com/resources/jpg/20261209/p3.jpg",
        "https://yh.wanmei.com/resources/jpg/20261209/p4.jpg",
        "https://yh.wanmei.com/resources/jpg/20261209/p5.jpg",
    ]
    assert old_img_route.call_count == 0
    assert vlm_route.call_count == 1
    # Official VLM produced recent CN codes -> Ali213 backup must NOT be called
    assert ali213_route.call_count == 0

    by_code = {c.code: c for c in codes}
    assert set(by_code) == {"CRAZYPUKALAND", "RVROMANCE", "FINALE1217"}
    for item in codes:
        assert item.server == "cn"
        assert item.channel == "前瞻直播"
        assert item.source_url == "https://yh.wanmei.com/news/gamebroad/20261209/265463.html"
        assert "异环官网" in item.source_title
        assert item.expire_at == datetime(2026, 12, 13, 23, 59, 59, tzinfo=CN_TZ)
        assert item.status == "active"


async def test_nte_ali213_cn_backup_when_no_vision_and_reward_supplement() -> None:
    now = datetime(2026, 12, 11, 12, 0, tzinfo=CN_TZ)
    prydwen_html = (
        '<div id="active-code-list">'
        '<article class="code-card" data-code="CRAZYPUKALAND" data-code-group="livestream" '
        'data-expires-at="" data-manually-expired="false" data-state="active">'
        '<p class="code-rewards"><span class="code-reward">'
        "<span>Annulith ×100</span></span></p>"
        "</article>"
        '<article class="code-card" data-code="RVROMANCE" data-code-group="livestream" '
        'data-expires-at="" data-manually-expired="false" data-state="active">'
        '<p class="code-rewards"><span class="code-reward">'
        "<span>Annulith ×100, Senior Guide ×5</span></span></p>"
        "</article>"
        '<article class="code-card" data-code="FINALE1223" data-code-group="livestream" '
        'data-expires-at="" data-manually-expired="false" data-state="active">'
        '<p class="code-rewards"><span class="code-reward">'
        "<span>Annulith ×100, Elite Guide ×2</span></span></p>"
        "</article>"
        '<article class="code-card" data-code="COMEBACK" data-code-group="general" '
        'data-expires-at="" data-manually-expired="false" data-state="active">'
        '<p class="code-rewards"><span class="code-reward">'
        "<span>Fabricated Dice ×1</span></span></p>"
        "</article>"
        "</div>"
    )
    ali213_search_html = (
        '<ul class="glList">'
        "<li>"
        '<a href="http://m.ali213.net/news/gl2612/1837053.html" class="glTitle">'
        '<span class="titleFront sy">手游</span>'
        '<font class="highlight">异环</font>1.6前瞻兑换码大全</a>'
        '<span class="glLinkTime"><a href="http://m.ali213.net/news/gl2612/1837053.html">'
        "http://m.ali213.net/news/gl2612/1837053.html</a>2026-12-10</span>"
        "</li>"
        "<li>"
        '<a href="http://m.ali213.net/news/gl2609/1809841.html" class="glTitle">'
        '<span class="titleFront sy">手游</span>异环1.4前瞻兑换码大全</a>'
        '<span class="glLinkTime">2026-09-01</span>'
        "</li>"
        "</ul>"
    )
    ali213_detail_html = (
        '<html><body><div class="contentbox">'
        "<p>异环1.6版本绯愿的终幕曲前瞻直播放出三组国服限时兑换码，"
        "全部兑换合计可领取环石、养成素材、经验道具、货币等奖励，"
        "兑换有效期至2026年12月13日23:59，过期失效。</p>"
        "<h3><strong>异环1.6前瞻兑换码大全</strong></h3>"
        "<p><strong>一、兑换码</strong></p>"
        "<p><strong>1、兑换码1</strong>：CRAZYPUKALAND</p>"
        "<p><strong>2、兑换码2</strong>：RVRomance</p>"
        "<p><strong>3、兑换码3</strong>：FINALE1217</p>"
        "<p><strong>二、使用方法</strong></p>"
        "<p>1、主界面按下ESC调出菜单。</p>"
        '<table class="hidden-table"><tr><td>热门攻略</td></tr></table>'
        "</div></body></html>"
    )

    with respx.mock(assert_all_called=False) as mock:
        mock.get("https://www.prydwen.gg/neverness-to-everness/codes").mock(
            return_value=httpx.Response(200, text=prydwen_html)
        )
        mock.get("https://yh.wanmei.com/include/newsData20260112.js").mock(
            return_value=httpx.Response(
                200,
                text=(
                    'var newsdataObj = {"pc": {"news": ['
                    '{"title":"《异环》1.6版本前瞻特别节目 | 情报回顾",'
                    '"url":"/news/gamebroad/20261209/265463.html","time":"2026-12-09"}'
                    '], "gamebroad": [], "gamenews": [], "gameevent": []}};'
                ),
            )
        )
        mock.get("https://yh.wanmei.com/news/gamebroad/20261209/265463.html").mock(
            return_value=httpx.Response(
                200,
                text=(
                    '<div class="articleContent"><p>前瞻回顾见长图</p>'
                    '<img src="https://yh.wanmei.com/a.jpg"/></div>'
                    '<div class="rel articleBottom"></div>'
                ),
            )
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
        mock.get(nte_mod.NTE_ALI213_SEARCH_URL).mock(
            return_value=httpx.Response(200, text=ali213_search_html)
        )
        mock.get("https://m.ali213.net/news/gl2612/1837053.html").mock(
            return_value=httpx.Response(200, text=ali213_detail_html)
        )
        old_ali_route = mock.get("https://m.ali213.net/news/gl2609/1809841.html").mock(
            return_value=httpx.Response(200, text="<html></html>")
        )

        async with httpx.AsyncClient() as client:
            adapter = NTEAdapter(client=client, llm=None, now=now)
            codes = await adapter.fetch_codes()

    # Old (>45d) Ali213 article must not be fetched
    assert old_ali_route.call_count == 0

    by_key = {(c.code, c.server): c for c in codes}
    # Global codes stay strictly global
    assert {c.code for c in codes if c.server == "global"} == {
        "CRAZYPUKALAND",
        "RVROMANCE",
        "FINALE1223",
        "COMEBACK",
    }
    # CN codes come from Ali213 without copying COMEBACK or FINALE1223
    assert {c.code for c in codes if c.server == "cn"} == {
        "CRAZYPUKALAND",
        "RVROMANCE",
        "FINALE1217",
    }
    # Exact matched codes reuse Prydwen per-code reward; CN-only FINALE1217 keeps CN summary reward
    assert by_key[("CRAZYPUKALAND", "cn")].rewards == "Annulith ×100"
    assert by_key[("RVROMANCE", "cn")].rewards == "Annulith ×100, Senior Guide ×5"
    assert "环石" in by_key[("FINALE1217", "cn")].rewards
    assert by_key[("FINALE1217", "cn")].expire_at == datetime(2026, 12, 13, 23, 59, tzinfo=CN_TZ)


def test_nte_ali213_strict_cn_section_isolation() -> None:
    # 1. Dual-server article with separate CN & Global sections
    dual_text = (
        "异环1.6前瞻兑换码汇总（含国服与国际服）\n"
        "一、国服兑换码（有效期至2026年12月13日23:59）\n"
        "1、兑换码1：CRAZYPUKALAND\n"
        "2、兑换码2：RVRomance\n"
        "3、兑换码3：FINALE1217\n"
        "二、国际服兑换码（有效期至2026年12月14日15:59）\n"
        "1、兑换码1：CRAZYPUKALAND\n"
        "2、兑换码2：FINALE1223\n"
        "3、兑换码3：GLOBALONLY99\n"
        "三、使用方法\n"
        "主界面输入兑换码即可。\n"
    )
    scoped = nte_mod._extract_ali213_cn_scoped_text("异环1.6前瞻兑换码汇总", dual_text)
    extracted = [code for code, _ in nte_mod.extract_codes(scoped)]
    assert extracted == ["CRAZYPUKALAND", "RVROMANCE", "FINALE1217"]
    assert "FINALE1223" not in scoped
    assert "GLOBALONLY99" not in scoped
    assert "12月14日" not in scoped

    # 2. Inline server markers
    inline_text = (
        "异环1.6前瞻兑换码一览：\n"
        "兑换码1：CRAZYPUKALAND（国服/国际服通用）\n"
        "兑换码2：FINALE1217（仅国服）\n"
        "兑换码3：FINALE1223（仅国际服）\n"
        "兑换码4：GLOBALCODE88（国服不可用）\n"
    )
    scoped_inline = nte_mod._extract_ali213_cn_scoped_text("异环1.6兑换码", inline_text)
    extracted_inline = [code for code, _ in nte_mod.extract_codes(scoped_inline)]
    assert extracted_inline == ["CRAZYPUKALAND", "FINALE1217"]

    # 3. Global-only article -> empty
    global_only = "异环1.6国际服前瞻兑换码：\n兑换码1：FINALE1223"
    assert nte_mod._extract_ali213_cn_scoped_text("异环1.6国际服兑换码", global_only) == ""

    # 4. Ambiguous article without explicit 国服 mention -> empty
    ambiguous = "异环1.6前瞻兑换码：\n兑换码1：CRAZYPUKALAND\n兑换码2：FINALE1223"
    assert nte_mod._extract_ali213_cn_scoped_text("异环1.6前瞻兑换码", ambiguous) == ""

    # 5. Interleaved code line with Global prefix switches scope for subsequent lines
    interleaved = (
        "国服兑换码\n"
        "兑换码1：FINALE1217\n"
        "国际服兑换码1：FINALE1223\n"
        "兑换码2：COMEBACK\n"
    )
    scoped_interleaved = nte_mod._extract_ali213_cn_scoped_text("异环兑换码", interleaved)
    assert [c for c, _ in nte_mod.extract_codes(scoped_interleaved)] == ["FINALE1217"]
    assert "COMEBACK" not in scoped_interleaved
    assert "FINALE1223" not in scoped_interleaved

    # 6. Negated CN phrasing must NEVER be treated as positive CN evidence
    for neg_phrase in ("国服不可用", "国服无法使用", "不支持国服", "非国服"):
        neg_text = f"{neg_phrase}\n兑换码：FINALE1223\n"
        assert nte_mod._extract_ali213_cn_scoped_text("异环兑换码", neg_text) == ""

    # 7. CN section followed by CN-negated block without mentioning "国际服"
    cn_then_negated = (
        "国服兑换码\n"
        "兑换码1：FINALE1217\n"
        "以下码国服不可用：\n"
        "兑换码2：FINALE1223\n"
    )
    scoped_cn_neg = nte_mod._extract_ali213_cn_scoped_text("异环兑换码", cn_then_negated)
    assert [c for c, _ in nte_mod.extract_codes(scoped_cn_neg)] == ["FINALE1217"]
    assert "FINALE1223" not in scoped_cn_neg


async def test_nte_ali213_triggered_when_new_recap_has_no_codes_despite_old_official() -> None:
    now = datetime(2026, 12, 15, 12, 0, tzinfo=CN_TZ)
    ali213_search = (
        '<ul class="glList"><li>'
        '<a href="https://m.ali213.net/news/gl2612/1837053.html" class="glTitle">'
        "异环1.6前瞻兑换码大全</a>"
        '<span class="glLinkTime">2026-12-10</span>'
        "</li></ul>"
    )
    ali213_detail = (
        '<div class="contentbox">'
        "<p>异环1.6国服限时兑换码，有效期至2026年12月20日23:59</p>"
        "<p>兑换码1：OLDCNCODE1（游侠网低优先级）</p>"
        "<p>兑换码2：NEWLIVECN1</p>"
        "<p>兑换码3：RVRomance</p>"
        "</div>"
    )
    empty_recap_html = (
        '<div class="articleContent"><p>1.6版本前瞻回顾见下方长图</p>'
        '<img src="https://yh.wanmei.com/resources/jpg/20261214/a.jpg" width="800"/>'
        '</div><div class="rel articleBottom"></div>'
    )

    # Scenario A: 6-day-old expired official CN announcement + new image-only recap (no VLM)
    cn_js_6d = (
        'var newsdataObj = {"pc": {"news": ['
        '{"title":"《异环》1.6版本前瞻特别节目 | 情报回顾",'
        '"url":"/news/gamebroad/20261214/265500.html","time":"2026-12-14"},'
        '{"title":"《异环》限时兑换码公告",'
        '"url":"/news/gamenews/20261209/265460.html","time":"2026-12-09"}'
        '], "gamebroad": [], "gamenews": [], "gameevent": []}};'
    )
    expired_6d_html = (
        '<div class="articleContent">'
        "<p>兑换码1：OLDCNCODE1（官方6天前奖励）</p>"
        "<p>有效期至2026年12月10日 23:59</p>"
        '</div><div class="rel articleBottom"></div>'
    )

    with respx.mock(assert_all_called=False) as mock:
        mock.get("https://www.prydwen.gg/neverness-to-everness/codes").mock(
            return_value=httpx.Response(200, text="<html></html>")
        )
        mock.get("https://www.ntebuild.com/codes").mock(
            return_value=httpx.Response(200, text="<html></html>")
        )
        mock.get("https://www.pockettactics.com/neverness-to-everness/codes").mock(
            return_value=httpx.Response(200, text="<html></html>")
        )
        mock.get("https://yh.wanmei.com/include/newsData20260112.js").mock(
            return_value=httpx.Response(200, text=cn_js_6d)
        )
        mock.get("https://yh.wanmei.com/news/gamebroad/20261214/265500.html").mock(
            return_value=httpx.Response(200, text=empty_recap_html)
        )
        mock.get("https://yh.wanmei.com/news/gamenews/20261209/265460.html").mock(
            return_value=httpx.Response(200, text=expired_6d_html)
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
        ali_route_a = mock.get(nte_mod.NTE_ALI213_SEARCH_URL).mock(
            return_value=httpx.Response(200, text=ali213_search)
        )
        mock.get("https://m.ali213.net/news/gl2612/1837053.html").mock(
            return_value=httpx.Response(200, text=ali213_detail)
        )

        async with httpx.AsyncClient() as client:
            adapter = NTEAdapter(client=client, llm=None, now=now)
            codes_a = await adapter.fetch_codes()

    assert ali_route_a.call_count == 1
    by_a = {(c.code, c.server): c for c in codes_a}
    assert ("NEWLIVECN1", "cn") in by_a
    assert ("RVROMANCE", "cn") in by_a
    # Official first-hand record wins over Ali213 on duplicate (OLDCNCODE1, "cn")
    assert by_a[("OLDCNCODE1", "cn")].rewards == "官方6天前奖励"

    # Scenario B: 45-day-old undated official CN code + new image-only recap (no VLM)
    cn_js_45d = (
        'var newsdataObj = {"pc": {"news": ['
        '{"title":"《异环》1.6版本前瞻特别节目 | 情报回顾",'
        '"url":"/news/gamebroad/20261214/265500.html","time":"2026-12-14"},'
        '{"title":"《异环》开服福利兑换码公告",'
        '"url":"/news/gamenews/20261031/264700.html","time":"2026-10-31"}'
        '], "gamebroad": [], "gamenews": [], "gameevent": []}};'
    )
    undated_45d_html = (
        '<div class="articleContent">'
        "<p>兑换码1：OLDCNCODE1（官方45天前无期限奖励）</p>"
        '</div><div class="rel articleBottom"></div>'
    )

    with respx.mock(assert_all_called=False) as mock:
        mock.get("https://www.prydwen.gg/neverness-to-everness/codes").mock(
            return_value=httpx.Response(200, text="<html></html>")
        )
        mock.get("https://www.ntebuild.com/codes").mock(
            return_value=httpx.Response(200, text="<html></html>")
        )
        mock.get("https://www.pockettactics.com/neverness-to-everness/codes").mock(
            return_value=httpx.Response(200, text="<html></html>")
        )
        mock.get("https://yh.wanmei.com/include/newsData20260112.js").mock(
            return_value=httpx.Response(200, text=cn_js_45d)
        )
        mock.get("https://yh.wanmei.com/news/gamebroad/20261214/265500.html").mock(
            return_value=httpx.Response(200, text=empty_recap_html)
        )
        mock.get("https://yh.wanmei.com/news/gamenews/20261031/264700.html").mock(
            return_value=httpx.Response(200, text=undated_45d_html)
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
        ali_route_b = mock.get(nte_mod.NTE_ALI213_SEARCH_URL).mock(
            return_value=httpx.Response(200, text=ali213_search)
        )
        mock.get("https://m.ali213.net/news/gl2612/1837053.html").mock(
            return_value=httpx.Response(200, text=ali213_detail)
        )

        async with httpx.AsyncClient() as client:
            adapter = NTEAdapter(client=client, llm=None, now=now)
            codes_b = await adapter.fetch_codes()

    assert ali_route_b.call_count == 1
    by_b = {(c.code, c.server): c for c in codes_b}
    assert ("NEWLIVECN1", "cn") in by_b
    assert ("RVROMANCE", "cn") in by_b
    assert by_b[("OLDCNCODE1", "cn")].rewards == "官方45天前无期限奖励"


async def test_nte_official_cn_takes_priority_over_ali213() -> None:
    now = datetime(2026, 12, 11, 12, 0, tzinfo=CN_TZ)
    # Official CN has an expired (>30d) article containing CRAZYPUKALAND with official reward,
    # so Ali213 still triggers for recent codes, yet official (CRAZYPUKALAND, "cn") wins!
    cn_js = (
        'var newsdataObj = {"pc": {"news": ['
        '{"title":"《异环》官方前瞻兑换码公告",'
        '"url":"/news/gamenews/20261101/264800.html","time":"2026-11-01"}'
        '], "gamebroad": [], "gamenews": [], "gameevent": []}};'
    )
    official_html = (
        '<div class="articleContent">'
        "<p>兑换码1：CRAZYPUKALAND（官方一手环石×100）</p>"
        "<p>有效期至2026年11月5日 23:59</p>"
        '</div><div class="rel articleBottom"></div>'
    )
    ali213_search = (
        '<ul class="glList"><li>'
        '<a href="https://m.ali213.net/news/gl2612/1837053.html" class="glTitle">'
        "异环1.6前瞻兑换码大全</a>"
        '<span class="glLinkTime">2026-12-10</span>'
        "</li></ul>"
    )
    ali213_detail = (
        '<div class="contentbox">'
        "<p>异环1.6国服前瞻兑换码，有效期至2026年12月13日23:59</p>"
        "<p>兑换码1：CRAZYPUKALAND（游侠网描述）</p>"
        "<p>兑换码2：FINALE1217</p>"
        "</div>"
    )

    with respx.mock(assert_all_called=False) as mock:
        mock.get("https://www.prydwen.gg/neverness-to-everness/codes").mock(
            return_value=httpx.Response(200, text="<html></html>")
        )
        mock.get("https://www.ntebuild.com/codes").mock(
            return_value=httpx.Response(200, text="<html></html>")
        )
        mock.get("https://www.pockettactics.com/neverness-to-everness/codes").mock(
            return_value=httpx.Response(200, text="<html></html>")
        )
        mock.get("https://yh.wanmei.com/include/newsData20260112.js").mock(
            return_value=httpx.Response(200, text=cn_js)
        )
        mock.get("https://yh.wanmei.com/news/gamenews/20261101/264800.html").mock(
            return_value=httpx.Response(200, text=official_html)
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
        mock.get(nte_mod.NTE_ALI213_SEARCH_URL).mock(
            return_value=httpx.Response(200, text=ali213_search)
        )
        mock.get("https://m.ali213.net/news/gl2612/1837053.html").mock(
            return_value=httpx.Response(200, text=ali213_detail)
        )

        async with httpx.AsyncClient() as client:
            adapter = NTEAdapter(client=client, llm=None, now=now)
            codes = await adapter.fetch_codes()

    by_key = {(c.code, c.server): c for c in codes}
    assert by_key[("CRAZYPUKALAND", "cn")].rewards == "官方一手环石×100"
    assert by_key[("CRAZYPUKALAND", "cn")].source_url == (
        "https://yh.wanmei.com/news/gamenews/20261101/264800.html"
    )
    assert ("FINALE1217", "cn") in by_key
    assert by_key[("FINALE1217", "cn")].source_url == (
        "https://m.ali213.net/news/gl2612/1837053.html"
    )


def test_nte_ali213_p1_01_clause_and_negation_isolation() -> None:
    # 1. "不通用" / "并非通用" / "非通用" must NEVER match "通用" or be treated as CN
    for s in (
        "国际服兑换码：COMEBACK（与国服不通用）",
        "国际服兑换码：COMEBACK（和国服不通用）",
        "国际服兑换码：COMEBACK（并非通用）",
        "国际服兑换码：COMEBACK（非通用）",
    ):
        scoped = extract_ali213_cn_scoped_text("异环兑换码", s, require_explicit_cn=True)
        assert scoped == ""
        assert extract_ali213_codes(scoped) == []

    # 2. Expanded CN-negation phrases followed by a code line must NEVER produce CN codes
    for phrase in (
        "国服暂不可用",
        "国服暂不支持",
        "国服暂无",
        "国服无法兑换",
        "国服不可兑换",
        "国服不适用",
        "仅国际服",
        "仅外服",
    ):
        scoped = extract_ali213_cn_scoped_text(
            "异环兑换码", f"{phrase}\n兑换码：COMEBACK\n", require_explicit_cn=True
        )
        assert scoped == ""

    # 3. Single-line multi-clause isolation
    line_a = "通用码：CRAZYPUKALAND，国际服专属：FINALE1223"
    scoped_a = extract_ali213_cn_scoped_text("异环1.6兑换码", line_a, require_explicit_cn=True)
    assert [c for c, _ in extract_ali213_codes(scoped_a)] == ["CRAZYPUKALAND"]

    line_b = "国服：FINALE1217 / 国际服：FINALE1223"
    scoped_b = extract_ali213_cn_scoped_text("异环1.6兑换码", line_b, require_explicit_cn=True)
    assert [c for c, _ in extract_ali213_codes(scoped_b)] == ["FINALE1217"]

    line_c = "兑换码1：CRAZYPUKALAND（国服/国际服通用）；兑换码2：FINALE1223（国际服专属）"
    scoped_c = extract_ali213_cn_scoped_text("异环1.6兑换码", line_c, require_explicit_cn=True)
    assert [c for c, _ in extract_ali213_codes(scoped_c)] == ["CRAZYPUKALAND"]

    # 4. Conflicting server signals in the same clause without "通用" -> conservatively skipped
    ambiguous_clause = "国服国际服兑换码：MYSTERY99"
    scoped_d = extract_ali213_cn_scoped_text(
        "异环1.6兑换码", ambiguous_clause, require_explicit_cn=True
    )
    assert scoped_d == ""


def test_parse_pockettactics_pgr_active_p_strong_and_lowercase() -> None:
    pgr_html = (
        "<html><body>"
        "<p>To help you make a strong start, we update this Punishing Gray Raven code list "
        "frequently with all active and expired codes available.</p>"
        "<h2>Here are the latest Punishing Gray Raven codes</h2>"
        "<p><strong>Active codes:</strong></p>"
        "<ul>"
        "<li><strong>pbnia6p0g</strong> - 100 black cards and three EXP pods</li>"
        "<li><strong>pbsz5dd0g</strong> - 30k overclock</li>"
        "<li><strong>pb26ji40g</strong> - 60k cogs</li>"
        "<li><strong>pbmw3z30g</strong> - 100 basic construct R&amp;D tickets</li>"
        "<li><strong>pb5dj6s0g</strong> - 100 basic construct R&amp;D tickets</li>"
        "</ul>"
        "<p><strong>Expired codes:</strong></p>"
        "<ul><li>C2b83fm30g</li><li>rbybk3k0g</li></ul>"
        "</body></html>"
    )
    parsed = parse_pockettactics_codes(pgr_html)
    assert [c for c, *_ in parsed] == [
        "PBNIA6P0G",
        "PBSZ5DD0G",
        "PB26JI40G",
        "PBMW3Z30G",
        "PB5DJ6S0G",
    ]


async def test_ali213_rate_limiter_and_429_graceful_downgrade(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(web_utils_mod, "_ALI213_MIN_INTERVAL_SEC", 0.01)
    monkeypatch.setattr(web_utils_mod, "_ALI213_429_COOLDOWN_SEC", 0.01)
    monkeypatch.setattr(web_utils_mod, "_ALI213_NEXT_ALLOWED_MONO", 0.0)

    url = "https://so.ali213.net/s/c?keyword=test429"
    with respx.mock() as mock:
        mock.get(url).mock(return_value=httpx.Response(429, text="Too Many Requests"))
        async with httpx.AsyncClient() as client:
            res = await web_utils_mod.ali213_request_text(client, url)
    assert res is None


async def test_nikke_adapter_hayasa_primary_cn_and_global() -> None:
    now = datetime(2026, 12, 15, 12, 0, tzinfo=CN_TZ)
    hayasa_payload = {
        "version": 2.5,
        "lastUpdate": "2026-11-17T08:08:27.000Z",
        "cdks": [
            {
                "type": "group",
                "groupName": "4周年直播",
                "cdks": [
                    {
                        "code": "ToTheFrontline",
                        "name": "奔赴前线",
                        "reward": "珠宝×900",
                        "servers": ["global", "tw"],
                        "status": "可用",
                        "created": "2026-10-24",
                    },
                    {
                        "code": "EXPIREDHAYASA1",
                        "name": "已失效",
                        "reward": "珠宝×100",
                        "servers": ["global"],
                        "status": "已过期",
                        "created": "2026-10-24",
                    },
                ],
            },
            {
                "type": "group",
                "groupName": "[国服]直播 CDK 组合",
                "cdks": [
                    {
                        "code": "NIKKECN2026",
                        "name": "国服最新直播",
                        "reward": "珠宝×300",
                        "servers": ["cn"],
                        "status": "可用",
                        "created": "2026-11-20",
                    },
                    {
                        "code": "SLNSZB1",
                        "name": "国服往期直播",
                        "reward": "芯尘盒：1H×3",
                        "servers": ["cn"],
                        "status": "可用",
                        "created": "2025-06-19",
                    },
                ],
            },
        ],
    }

    with respx.mock(assert_all_called=False) as mock:
        mock.get(NIKKE_HAYASA_CODES_URL).mock(return_value=httpx.Response(200, json=hayasa_payload))
        gg_route = mock.get("https://nikke.gg/cd-keys-guide/").mock(
            return_value=httpx.Response(200, text="<html></html>")
        )
        pt_route = mock.get("https://www.pockettactics.com/nikke/codes").mock(
            return_value=httpx.Response(200, text="<html></html>")
        )
        mock.get("https://nikke.gg/news/").mock(
            return_value=httpx.Response(
                200,
                text=(
                    '<article><h2 class="entry-title">'
                    '<a href="https://nikke.gg/dec-cd-keys/">CD Keys</a></h2></article>'
                ),
            )
        )
        mock.get("https://nikke.gg/dec-cd-keys/").mock(
            return_value=httpx.Response(
                200, text="<p>Redeem code: EXPIREDHAYASA1</p><p>Redeem code: FRESHNEWS9</p>"
            )
        )

        async with httpx.AsyncClient() as client:
            adapter = NikkeAdapter(client=client, llm=None, now=now)
            codes = await adapter.fetch_codes()

    # Primary hayasa yielded fresh global codes -> nikke.gg table & PT must not be called
    assert gg_route.call_count == 0
    assert pt_route.call_count == 0
    # Authoritative scopes must ONLY include actually queried hayasa.link (never unqueried backups)
    scopes = adapter.get_succeeded_authoritative_code_scopes()
    assert scopes == frozenset(
        {
            ("https://nikke.hayasa.link/#/announcement", "cn"),
            ("https://nikke.hayasa.link/#/announcement", "global"),
            (NIKKE_HAYASA_CODES_URL, "cn"),
            (NIKKE_HAYASA_CODES_URL, "global"),
        }
    )
    assert ("https://nikke.gg/cd-keys-guide/", "global") not in scopes
    assert ("https://www.pockettactics.com/nikke/codes", "global") not in scopes

    by_key = {(c.code, c.server): c for c in codes}
    assert ("TOTHEFRONTLINE", "global") in by_key
    assert by_key[("TOTHEFRONTLINE", "global")].channel == "前瞻直播"
    assert ("NIKKECN2026", "cn") in by_key
    assert "往期" not in by_key[("NIKKECN2026", "cn")].tags
    assert ("SLNSZB1", "cn") in by_key
    assert "往期" in by_key[("SLNSZB1", "cn")].tags
    # Expired global code from hayasa cross-filters news code
    assert ("EXPIREDHAYASA1", "global") not in by_key
    assert ("FRESHNEWS9", "global") in by_key


async def test_endfield_adapter_prydwen_primary_and_pt_fallback() -> None:
    now = datetime(2026, 12, 15, 12, 0, tzinfo=CN_TZ)
    prydwen_html = (
        '<article class="code-card" data-code="AKEGACHAGAMING" data-code-group="general" '
        'data-expires-at="2027-12-31T15:59:00Z" data-manually-expired="false" data-state="active">'
        '<p class="code-rewards"><span class="code-reward"><span>Oroberyl ×500</span></span></p>'
        "</article>"
        '<table class="codes-archive"><tr data-archive-code="AKENDFIELDSUB"></tr></table>'
    )

    with respx.mock(assert_all_called=False) as mock:
        mock.get("https://endfield.hypergryph.com/news").mock(
            return_value=httpx.Response(200, text="<html></html>")
        )
        mock.get("https://endfield.gryphline.com/en-us/news").mock(
            return_value=httpx.Response(200, text="<html></html>")
        )
        mock.get("https://www.prydwen.gg/arknights-endfield/codes").mock(
            return_value=httpx.Response(200, text=prydwen_html)
        )
        pt_route = mock.get("https://www.pockettactics.com/arknights-endfield/codes").mock(
            return_value=httpx.Response(200, text="<html></html>")
        )

        async with httpx.AsyncClient() as client:
            adapter = EndfieldAdapter(client=client, llm=None, now=now)
            codes = await adapter.fetch_codes()

    assert pt_route.call_count == 0
    assert [(c.code, c.server) for c in codes] == [("AKEGACHAGAMING", "global")]
    assert codes[0].expire_at == datetime(2027, 12, 31, 23, 59, tzinfo=CN_TZ)


def test_ali213_p1_01_enumeration_comma_and_period_per_code_isolation() -> None:
    # Defender Dragon exact repro cases: enumeration comma (、) and Chinese period (。)
    for sep in ("、", "。"):
        line = f"兑换码1：CRAZYPUKALAND（国服/国际服通用）{sep}兑换码2：COMEBACK（国际服）"
        scoped = nte_mod._extract_ali213_cn_scoped_text("异环1.6前瞻兑换码", line)
        codes = [c for c, _ in web_utils_mod.extract_ali213_codes(scoped)]
        assert codes == ["CRAZYPUKALAND"], f"Failed for separator {sep!r}: {codes}"
        assert "COMEBACK" not in scoped

    # Inner enumeration comma inside parentheses stays intact, outer splits cleanly
    inner_paren = "兑换码1：CRAZYPUKALAND（国服、国际服通用）、兑换码2：COMEBACK（国际服）"
    scoped_inner = nte_mod._extract_ali213_cn_scoped_text("异环兑换码", inner_paren)
    assert [c for c, _ in web_utils_mod.extract_ali213_codes(scoped_inner)] == ["CRAZYPUKALAND"]

    # Untagged sibling code on the same mixed line is conservatively skipped (ambiguous)
    ambig_line = (
        "兑换码1：CRAZYPUKALAND（国服/国际服通用）、"
        "兑换码2：MYSTERY999、兑换码3：COMEBACK（国际服）"
    )
    scoped_ambig = nte_mod._extract_ali213_cn_scoped_text("异环兑换码", ambig_line)
    assert [c for c, _ in web_utils_mod.extract_ali213_codes(scoped_ambig)] == ["CRAZYPUKALAND"]
    assert "MYSTERY999" not in scoped_ambig
    assert "COMEBACK" not in scoped_ambig

    # Partially tagged inline list WITHOUT any "国际服" keyword anywhere -> still per-code scoped!
    for partial in (
        "兑换码1：CNONLY99（国服）、兑换码2：WUTHERINGGIFT",
        "兑换码1：WUTHERINGGIFT、兑换码2：CNONLY99（国服）",
    ):
        scoped_partial = nte_mod._extract_ali213_cn_scoped_text("异环国服兑换码", partial)
        assert [c for c, _ in web_utils_mod.extract_ali213_codes(scoped_partial)] == ["CNONLY99"]
        assert "WUTHERINGGIFT" not in scoped_partial

    # Pure CN announcement without inline per-code server tags keeps all codes intact
    pure_cn = "国服兑换码\n兑换码1：AAA11111\n兑换码2：BBB22222"
    scoped_pure = nte_mod._extract_ali213_cn_scoped_text("异环兑换码", pure_cn)
    assert [c for c, _ in web_utils_mod.extract_ali213_codes(scoped_pure)] == [
        "AAA11111",
        "BBB22222",
    ]


async def test_nikke_adapter_hayasa_cjk_cn_codes_and_strict_server_filtering() -> None:
    now = datetime(2026, 12, 15, 12, 0, tzinfo=CN_TZ)
    hayasa_payload = {
        "version": 2.5,
        "lastUpdate": "2026-12-15T00:00:00.000Z",
        "cdks": [
            {
                "type": "group",
                "groupName": "[国服]周年庆中文口令",
                "cdks": [
                    {
                        "code": "胜利女神公测福利",
                        "name": "国服中文口令码",
                        "reward": "珠宝×300",
                        "servers": ["cn"],
                        "status": "可用",
                        "created": "2026-12-10",
                    }
                ],
            },
            {
                "type": "group",
                "groupName": "多服混合测试",
                "cdks": [
                    {
                        "code": "GLOBALANDTW1",
                        "name": "国际服与台服共存",
                        "reward": "珠宝×100",
                        "servers": ["global", "tw"],
                        "status": "可用",
                        "created": "2026-12-10",
                    },
                    {
                        "code": "TWONLYCODE1",
                        "name": "仅台服",
                        "reward": "珠宝×100",
                        "servers": ["tw"],
                        "status": "可用",
                        "created": "2026-12-10",
                    },
                    {
                        "code": "JPUNKNOWNCODE",
                        "name": "未知区服",
                        "reward": "珠宝×100",
                        "servers": ["jp"],
                        "status": "可用",
                        "created": "2026-12-10",
                    },
                    {
                        "code": "NOSERVERCODE",
                        "name": "空区服",
                        "reward": "珠宝×100",
                        "servers": [],
                        "status": "可用",
                        "created": "2026-12-10",
                    },
                ],
            },
        ],
    }

    with respx.mock(assert_all_called=False) as mock:
        mock.get(NIKKE_HAYASA_CODES_URL).mock(return_value=httpx.Response(200, json=hayasa_payload))
        mock.get("https://nikke.gg/news/").mock(
            return_value=httpx.Response(200, text="<html></html>")
        )

        async with httpx.AsyncClient() as client:
            adapter = NikkeAdapter(client=client, llm=None, now=now)
            codes = await adapter.fetch_codes()

    by_key = {(c.code, c.server): c for c in codes}
    assert ("胜利女神公测福利", "cn") in by_key
    assert ("GLOBALANDTW1", "global") in by_key
    assert ("TWONLYCODE1", "global") not in by_key
    assert ("TWONLYCODE1", "cn") not in by_key
    assert ("JPUNKNOWNCODE", "global") not in by_key
    assert ("NOSERVERCODE", "global") not in by_key
    assert len(by_key) == 2
