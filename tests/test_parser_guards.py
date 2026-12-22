"""Regression cases for expiry, maintenance timing and source-specific list boundaries."""

from datetime import datetime
from unittest.mock import AsyncMock

import httpx
import pytest
import respx

from src.adapters import hoyoverse_base as hoyo
from src.adapters import pgr
from src.adapters._web_utils import (
    _is_valid_ali213_article_url,
    extract_ali213_cn_scoped_text,
    extract_ali213_codes,
    parse_english_maintenance_range,
    parse_pockettactics_codes,
)
from src.adapters.genshin import GenshinAdapter
from src.config import CN_TZ
from src.extractors import (
    extract_code_expire_at,
    extract_codes,
    extract_compensation,
    extract_expire_at,
    extract_time_range,
    parse_cn_datetime,
)
from src.merger import run_adapter

NOW = datetime(2026, 12, 22, 12, tzinfo=CN_TZ)


@pytest.mark.parametrize(
    "text,expected",
    [
        ("有效期：2026年12月20日 12:00 至 2026年12月25日 23:59", "2026-12-25 23:59:00"),
        ("兑换有效期：12月20日12:00 ~ 12月25日 23:59 (UTC+9)", "2026-12-25 22:59:00"),
        ("兑换期间：12月31日 16:00 至 1月1日 00:30", "2027-01-01 00:30:00"),
        ("有效期：2026-12-20 12:00 (UTC+9) - 23:59", "2026-12-20 22:59:00"),
        ("有效期：12月20日 22:00 至 01:00", "2026-12-21 01:00:00"),
        ("兑换期限：2026-12-20 至 2026-12-25", "2026-12-25 23:59:59"),
        ("12月25日23:59前有效", "2026-12-25 23:59:00"),
    ],
)
def test_deadline_uses_the_end_of_the_validity_period(text, expected):
    assert extract_expire_at(text, NOW) == datetime.fromisoformat(expected).replace(tzinfo=CN_TZ)


@pytest.mark.parametrize("tz", ["UTC+24", "GMT-25", "UTC+05:60"])
def test_malformed_offset_fails_locally(tz):
    assert extract_expire_at(f"有效期至12月25日 23:59 ({tz})", NOW) is None
    assert extract_expire_at(f"有效期：12月20日 12:00 - 23:59 ({tz})", NOW) is None
    for time in (f"11:00 - 12:00 ({tz})", f"11:00 ({tz}) - 12:00 (UTC)"):
        assert parse_english_maintenance_range(f"December 20, 2026, {time}", NOW) == (None, None)


def test_maintenance_and_clock_boundaries():
    assert parse_cn_datetime("12月22日中午11:30", NOW) == NOW.replace(hour=11, minute=30)
    assert parse_cn_datetime("12月22日晚上12:00", NOW) == NOW.replace(day=23, hour=0)
    assert extract_time_range(
        "更新时间待定。" + "说明" * 80 + "维护开始时间：12月22日 12:00", NOW
    ) == (NOW, None)
    assert extract_time_range("维护时间：12月22日12:00 - 12月21日11:00", NOW) == (None, None)
    assert extract_expire_at("有效期：12月22日12:00 - 12月21日11:00", NOW) is None
    assert parse_english_maintenance_range(
        "Maintenance time: December 22, 2026, 22:00 (UTC+8) - 24:00", NOW,
        require_context=True,
    ) == (NOW.replace(hour=22), NOW.replace(hour=0, day=23))
    assert parse_english_maintenance_range("12/22 22:00 - 24:10 (UTC)", NOW) == (None, None)
    assert extract_compensation("【维护补偿】") == ""
    assert extract_compensation("【维护补偿】\n\n星琼*300\n领取条件：登录") == "星琼*300"


def test_announcement_context_filters_activity_deadlines_and_urls():
    for context in (False, True):
        assert extract_code_expire_at(
            "兑换码：FREE2026\n【直播抽奖】\n截止时间：12月25日23:59",
            NOW, code="FREE2026", require_code_context=context,
        ) is None
    targets = extract_codes("兑换码：FREE2026\nhttps://" + "a." * 2048 + "net/NOTACODE12")
    assert [code for code, _ in targets] == ["FREE2026"]


async def test_old_post_year_and_code_token_boundary():
    async with httpx.AsyncClient() as client:
        adapter = GenshinAdapter(client, None, NOW)
        kwargs = dict(
            title="福利", text="兑换码：COMING", source_url="https://example.com/review"
        )
        [past] = await adapter.build_codes_from_text(
            **kwargs, published_at=NOW.replace(month=1, day=1),
            extra_expiry_texts=["COMING 有效期到1月2日 23:59"],
        )
        assert past.expire_at == NOW.replace(month=1, day=2, hour=23, minute=59)
        assert past.status == "expired"
        [pending] = await adapter.build_codes_from_text(
            **kwargs, extra_expiry_texts=["UPCOMING 截止时间：12月25日 23:59"],
        )
        assert pending.expire_at is None


@pytest.mark.parametrize("term", ["全平台通用", "通用奖励", "全服发放"])
def test_universal_rewards_do_not_end_a_global_section(term):
    body = (
        "国服兑换码：\n兑换码：CNONLY88\n国际服兑换码：\n"
        f"兑换码：GGONLY12（{term}）\n{term}\n兑换码：GLOB2222\n"
        "使用方法\n国服兑换码：LATE9912"
    )
    scoped = extract_ali213_cn_scoped_text("异环兑换码", body)
    assert [code for code, _ in extract_ali213_codes(scoped)] == ["CNONLY88"]
    mixed = extract_ali213_cn_scoped_text(
        "异环兑换码", "兑换码：CN12567（国服）\n兑换码：UNKN4433"
    )
    assert [code for code, _ in extract_ali213_codes(mixed)] == ["CN12567"]


def test_article_urls_and_active_list_boundaries():
    assert _is_valid_ali213_article_url("https://m.ali213.net/news/001.html")
    for url in (
        "ftp://m.ali213.net/news/001.html", "https://m.ali213.net.invalid/123.html",
        "https://notali213.net/123.html", "https://www.ali213.net@other.test/news.html",
    ):
        assert not _is_valid_ali213_article_url(url)
    page = """
    <p>We also track gifts for the Taiwan server and others.</p>
    <ul><li>PREAMBLE1 - events</li></ul><h2>Active codes</h2>
    <nav><ul><li>REDEEM99 - navigation</li></ul></nav>
    <ul><li><strong>REDEEM</strong> <strong>GIFT4455</strong> - 10 gems</li></ul>
    <h3>Japan only</h3><ul><li>JAPAN333 - tickets</li></ul>
    <h2>Expired codes</h2><ul><li>CLOSED99 - gems</li></ul>
    """
    [row] = parse_pockettactics_codes(page, now=NOW)
    assert row[:2] == ("GIFT4455", "10 gems")
    with pytest.raises(ValueError, match="长期未更新"):
        parse_pockettactics_codes(
            '<meta content="2022-01-14T10:00:00Z" property="article:modified_time">' + page,
            now=NOW,
        )
    with pytest.raises(ValueError):
        parse_pockettactics_codes("<h2>Active codes</h2><h2>Expired codes</h2>", now=NOW)
    assert parse_pockettactics_codes(
        "<p>There are no active codes.</p><h2>Expired codes</h2>", now=NOW
    ) == []


def test_program_must_be_identifiable_and_card_status_is_local():
    assert hoyo._same_program("4.8前瞻特别节目", "4.8版本前瞻")
    assert not hoyo._same_program("前瞻特别节目", "4.8版本前瞻")
    assert not hoyo._same_program("前瞻特别节目", "前瞻特别节目")
    assert not hoyo._same_program("4.7版本前瞻", "4.8版本前瞻")
    [card] = hoyo._gachage_cards(
        '<div class="card code-row active"><div>礼包</div><b>FREE2026</b></div>已过期'
    )
    assert "FREE2026" in card and "已过期" not in card
    with pytest.raises(ValueError):
        list(hoyo._gachage_cards('<div class="card code-row"><div>broken</div>'))


async def test_in_game_announcement_does_not_use_a_predownload_window():
    notice = {
        "title": "4.8版本更新公告",
        "content": (
            "<p>预下载时间：2026/12/20 10:00 - 2026/12/23 06:00</p>"
            "<p>更新开始时间：2026/12/23 06:00，预计需要5小时。</p>"
        ),
    }
    with respx.mock() as router:
        router.get(GenshinAdapter.ann_content_url).respond(json={"data": {"list": [notice]}})
        router.route().respond(403)
        async with httpx.AsyncClient() as client:
            [record] = await GenshinAdapter(client, None, NOW).fetch_maintenance()
    assert record.start_time == NOW.replace(day=23, hour=6)
    assert record.end_time == NOW.replace(day=23, hour=11)


@pytest.mark.parametrize("cls", [GenshinAdapter, pgr.PGRAdapter])
async def test_failed_listing_contributes_neither_scope_nor_partial_rows(cls, monkeypatch):
    build = cls.build_codes_from_text
    attempts = []

    async def fail_second(self, **kwargs):
        attempts.append(kwargs["structured_codes"][0][0])
        if attempts[-1] == "BROKEN88":
            raise ValueError("malformed reward")
        return await build(self, **kwargs)

    monkeypatch.setattr(cls, "build_codes_from_text", fail_second)
    with respx.mock() as router:
        if cls is GenshinAdapter:
            router.get(cls.prydwen_codes_url).respond(text=(
                '<article class="code-card" data-code="FIRST777" data-state="active"></article>'
                '<article class="code-card" data-code="BROKEN88" data-state="active"></article>'
            ))
        else:
            router.get(pgr.PGR_POCKETTACTICS_CODES_URL).respond(text=(
                "<h2>Active codes</h2><ul><li>FIRST777 - gifts</li>"
                "<li>BROKEN88 - gifts</li></ul>"
            ))
        router.route().respond(403)
        async with httpx.AsyncClient() as client:
            adapter = cls(client, None, NOW)
            _, result = await run_adapter(adapter)
    assert attempts == ["FIRST777", "BROKEN88"]
    assert result.codes is None
    assert not adapter.get_succeeded_authoritative_code_scopes()
    assert not result.listed_codes
    assert ("global/Prydwen" if cls is GenshinAdapter else "global/PocketTactics") in (
        result.code_issues
    )


@pytest.mark.parametrize("title,borrow", [
    ("4.8前瞻直播", True), ("4.7前瞻直播", False), ("前瞻直播", False),
])
async def test_kuro_post_deadlines_need_the_same_version(title, borrow, monkeypatch):
    async def detail(pid):
        return {"postNewH5Content": (
            "兑换码：PREVIEW8" if pid == "1" else "直播兑换码有效期至12月24日 20:00"
        )}

    async with httpx.AsyncClient() as client:
        adapter = pgr.PGRAdapter(client, None, NOW)
        monkeypatch.setattr(adapter, "_get_article_menu", AsyncMock(return_value=[]))
        monkeypatch.setattr(adapter, "_get_kurobbs_official_posts", AsyncMock(return_value=[
            {"postId": "1", "postTitle": "4.8前瞻直播"},
            {"postId": "2", "postTitle": title},
        ]))
        monkeypatch.setattr(adapter, "_fetch_kurobbs_detail", detail)
        monkeypatch.setattr(adapter, "_fetch_extra_codes", AsyncMock(side_effect=ValueError))
        [code] = await adapter.fetch_codes()
    assert code.expire_at == (NOW.replace(day=24, hour=20) if borrow else None)
    assert code.code == "PREVIEW8"
