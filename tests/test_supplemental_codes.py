from datetime import datetime, timedelta

import httpx
import pytest
import respx

from src.adapters import nikke, pgr
from src.config import CN_TZ
from src.merger import ScrapeResult, merge
from src.models import ManualOverride

NOW = datetime(2026, 12, 20, 12, tzinfo=CN_TZ)


def _cell(items):
    return {
        "type": "tableCell",
        "content": [
            {"type": "paragraph", "content": [{"type": "text", "text": value}]}
            for value in items.split("\n")
        ],
    }


def _guide(*rows):
    header = ("服务器", "CDK", "奖励内容", "发布时间")
    contents = [
        {"type": "tableRow", "content": [_cell(column) for column in row]}
        for row in (header, *rows)
    ]
    return {
        "id": "170958",
        "status": "published",
        "title": "CDKEY兑换码汇总",
        "contentJson": {"type": "doc", "content": [{"type": "table", "content": contents}]},
    }


def _page(cards="", *, updated="2026-12-19"):
    return (
        "<h2>Active NIKKE Codes</h2>"
        f'<p class="codes-edited">Updated <time dateTime="{updated}">19 Dec</time></p>'
        f'{cards}<tr data-archive-code="ARCHIVE123"></tr>'
    )


def _card(code, attrs="", text=""):
    return (
        f'<article class="code-card" data-state="active" data-code="{code}" {attrs}>'
        f'<p class="code-rewards"><span class="code-reward">Gems x10</span></p>{text}</article>'
    )


def test_gamekee_dated_rows_preserve_paragraphs_and_do_not_inherit_a_server_or_a_deadline():
    until = "到期时间：2026/12/31"
    article = _guide(
        ("国服", "\ufeff测试福利甲\n测试福利乙", "两条合计十抽", until),
        ("外服通用", "Summer2026", "Gems ×100", "到期时间：2026/12/20/22:59"),
        ("国际服", "EVENT2026", "Gift", "截止时间: 2026/12/20 14:30"),
        ("", "UNSCOPED", "", until),
        ("日服", "ONLYJAPAN", "", until),
        ("港澳台服", "TAIWAN123", "", until),
        ("国际服", "RELEASE1", "", "发布时间：2026/12/31"),
        ("国际服", "UNKNOWN1", "", "即将到期"),
        ("国际服", "LIMITED1", "一人一码", until),
        ("外服通用", "NONGLOBAL", "JP only", until),
        ("国际服", "PASTCDK1", "", "到期时间：2026/12/20/12:00"),
        ("国际服", "NOTREAL1", "", "到期时间：2026/02/30/15:00"),
        ("国际服", "国服限定码", "", until),
    )
    items, expired = nikke._guide_codes(article, NOW)
    assert expired == {("PASTCDK1", "global")}
    assert [(c.code, c.server) for c in items] == [
        ("测试福利甲", "cn"),
        ("测试福利乙", "cn"),
        ("SUMMER2026", "global"),
        ("EVENT2026", "global"),
    ]
    assert items[0].expire_at == NOW.replace(day=31, hour=0)
    assert "来源仅标日期" in items[0].tags
    assert not items[0].rewards and not items[1].rewards
    assert items[2].expire_at == NOW.replace(hour=22, minute=59)
    assert items[2].rewards == "Gems ×100" and items[2].source_url == nikke.GAMEKEE_POST_WEB


@pytest.mark.parametrize("change", [{"status": "draft"}, {"id": "1234"}, {"title": "其它表格"}])
def test_gamekee_rejects_wrong_or_unpublished_guides(change):
    article = _guide(("国服", "测试福利", "", "到期时间：2026/12/31"))
    with pytest.raises(ValueError):
        nikke._guide_codes(article | change, NOW)


async def test_guide_fallback_respects_gamekee_benefit_expiry_and_waf():
    article = _guide(
        ("国服", "福利甲乙", "", "到期时间：2026/12/31"),
        ("国际服", "OLDGLOBAL", "", "到期时间：2026/12/31"),
    )
    prior = {
        "config": {
            "benefits": [
                {"code": "OLDGLOBAL", "serverName": "国际服", "expiresAt": "2026-12-10T00:00:00Z"}
            ]
        }
    }
    with respx.mock() as mock:
        mock.get(nikke.GAMEKEE_URL).mock(
            side_effect=[
                httpx.Response(200, json=prior),
                httpx.Response(200, json={}),
                httpx.Response(403),
            ]
        )
        guide = mock.get(nikke.GAMEKEE_POST).respond(200, json=article)
        mock.route().respond(403)
        async with httpx.AsyncClient() as client:
            inst = nikke.NikkeAdapter(client, None, NOW)
            assert [c.code for c in await inst.fetch_codes()] == ["福利甲乙"]
            assert ("OLDGLOBAL", "global") in inst.expired_code_keys
            assert not inst.get_succeeded_authoritative_code_scopes()
            separate = nikke.NikkeAdapter(client, None, NOW)
            assert {c.code for c in await separate.fetch_codes()} == {"福利甲乙", "OLDGLOBAL"}
            assert "cn+global/GameKee" in separate.source_issues
            with pytest.raises(RuntimeError):
                await nikke.NikkeAdapter(client, None, NOW).fetch_codes()
            assert guide.call_count == 2


async def test_nikke_reissue_needs_a_new_dated_source_and_expiry_is_per_server():
    article = _guide(
        ("国服", "ARCHIVE123", "", "到期时间：2026/12/15"),
        ("国际服", "RETURNED1", "", "到期时间：2026/12/18"),
        ("国际服", "EXPIRED1", "", "到期时间：2026/12/18"),
        ("国际服", "MISSING1", "", "到期时间：2026/12/31"),
    )
    benefits = [
        {"serverName": server, "code": code, "expiresAt": "2026-12-23T16:00:00Z"}
        for server, code in [("国际服", "ARCHIVE123"), ("国服", "CNGIFT01")]
    ]
    with respx.mock() as mock:
        mock.get(nikke.GAMEKEE_URL).respond(200, json={"config": {"benefits": benefits}})
        mock.get(nikke.GAMEKEE_POST).respond(200, json=article)
        mock.get(nikke.NIKKE_PRYDWEN).respond(
            200,
            text=_page(
                _card("RETURNED1", 'data-expires-at="2026-12-25T16:00:00Z"') + _card("EXPIRED1")
            ),
        )
        mock.route().respond(403)
        async with httpx.AsyncClient() as client:
            instance = nikke.NikkeAdapter(client, None, NOW)
            codes = await instance.fetch_codes()
            assert {(c.server, c.code) for c in codes} == {
                ("cn", "CNGIFT01"),
                ("global", "ARCHIVE123"),
                ("global", "RETURNED1"),
                ("global", "MISSING1"),
            }
            assert instance.expired_code_keys == {("ARCHIVE123", "cn"), ("EXPIRED1", "global")}


async def test_nikke_prydwen_scopes_require_current_explicit_global_list():
    cards = (
        _card("ACTIVE123")
        + _card("ONLYJAPAN", 'data-region="jp"')
        + _card("ONLYTAIWAN", text="Taiwan only")
        + _card("EXPIRED123", 'data-expires-at="2026-12-20T04:00:00Z"')
        + _card("SINGLE123", text="Single-use code")
    )
    with respx.mock() as mock:
        mock.get(nikke.NIKKE_PRYDWEN).mock(
            side_effect=[
                httpx.Response(200, text=p)
                for p in (
                    _page(cards),
                    _page(_card("OTHERCODE"), updated="2026-08-11"),
                    _page(),
                    _page("No active codes are listed."),
                )
            ]
        )
        mock.route().respond(403)
        async with httpx.AsyncClient() as client:
            inst = nikke.NikkeAdapter(client, None, NOW)
            (item,) = await inst.fetch_codes()
            assert (
                item.code == "ACTIVE123" and item.server == "global" and item.rewards == "Gems x10"
            )
            assert inst.get_succeeded_authoritative_code_scopes() == {
                (nikke.NIKKE_PRYDWEN, "global")
            }
            assert inst.expired_code_keys == {("EXPIRED123", "global"), ("ARCHIVE123", "global")}
            for _ in range(2):
                with pytest.raises(RuntimeError):
                    await inst.fetch_codes()
                assert not inst.get_succeeded_authoritative_code_scopes()
            assert await inst.fetch_codes() == []
            assert inst.get_succeeded_authoritative_code_scopes() == {
                (nikke.NIKKE_PRYDWEN, "global")
            }


def _pgr_payload(*, post=None, row=None):
    item = {
        "game": "pgr",
        "code": "GLOBALGIFT",
        "reports": 0,
        "status": "active",
        "sources": ["x-codes"],
        "firstSeenAt": "2026-12-19T11:10:00Z",
        "expiresAt": "2026-12-20T14:59:00Z",
        "rewards": "Black Card ×100",
    }
    message = {
        "game": "pgr",
        "id": "123",
        "url": "https://x.com/PGR_GLOBAL/status/123",
        "publishedAt": "2026-12-19T11:00:00Z",
        "title": "Gift Code: GLOBALGIFT",
    }
    return {
        "generatedAt": NOW.isoformat(),
        "games": {"pgr": {"codes": [item | (row or {})], "x": [message | (post or {})]}},
    }


def test_gachafeed_pgr_dated_repost_only_matches_exact_global_account_and_label():
    (code,) = pgr._verified_global_codes(_pgr_payload(), NOW)
    assert code.server == "global" and code.code == "GLOBALGIFT"
    assert code.source_url == "https://x.com/PGR_GLOBAL/status/123"
    assert code.expire_at == NOW.replace(hour=22, minute=59)
    data = merge(None, {"pgr": ScrapeResult(codes=[code])}, ManualOverride(), [pgr.PGRAdapter], NOW)
    assert data.games["pgr"].codes[0].status == "active"
    expired = merge(data, {}, ManualOverride(), [pgr.PGRAdapter], code.expire_at)
    assert expired.games["pgr"].codes[0].status == "expired"
    wrong_region = _pgr_payload(post={"url": "https://x.com/punigray_staff/status/123"})
    with pytest.raises(ValueError):
        pgr._verified_global_codes(wrong_region, NOW)
    with pytest.raises(ValueError):
        pgr._verified_global_codes(_pgr_payload(), NOW + timedelta(days=2))


@pytest.mark.parametrize(
    ("post", "row"),
    [
        ({"title": "A new version is live!"}, {}),
        ({"title": "Gift Code: GLOBALGIFT JP only"}, {}),
        ({"title": "Referral code: GLOBALGIFT"}, {}),
        ({"title": "Gift code: GLOBALGIFTEXTRA"}, {}),
        ({"title": "Gift code: GLOBALGIFT expired"}, {}),
        ({"title": "Gift code: GLOBALGIFT is no longer valid."}, {}),
        ({"title": "Gift code: GLOBALGIFT (jp)"}, {}),
        ({"title": "Gift code: GLOBALGIFT, one per account"}, {}),
        ({"title": "Gift code: GLOBALGIFT. Valid until Dec 20, 2026 13:00 (UTC)"}, {}),
        ({}, {"sources": ["manual"]}),
        ({}, {"reports": 1}),
        ({}, {"status": "expired"}),
        ({}, {"expiresAt": None}),
        ({}, {"expiresAt": "2026-12-31"}),
        ({}, {"expiresAt": "2026-12-20T04:00:00Z"}),
        ({}, {"code": "GlobalGift"}),
    ],
)
def test_gachafeed_skips_unconfirmed_or_unsafe_rows(post, row):
    assert pgr._verified_global_codes(_pgr_payload(post=post, row=row), NOW) == []


async def test_gachafeed_is_a_supplement_not_a_retirement_list():
    with respx.mock() as mock:
        feed = mock.get(pgr.PGR_GACHAFEED).mock(
            side_effect=[
                httpx.Response(200, json=_pgr_payload()),
                httpx.Response(200, json={"games": {}}),
            ]
        )
        mock.route().respond(403)
        async with httpx.AsyncClient() as client:
            instance = pgr.PGRAdapter(client, None, NOW)
            (code,) = await instance.fetch_codes()
            assert (code.server, code.code) == ("global", "GLOBALGIFT")
            assert not instance.get_succeeded_authoritative_code_scopes()
            assert "global/GachaFeed" not in instance.source_issues
            with pytest.raises(RuntimeError):
                await instance.fetch_codes()
            assert "global/GachaFeed" in instance.source_issues
            assert not instance.get_succeeded_authoritative_code_scopes()
            assert feed.call_count == 2
