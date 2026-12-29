import json
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest
import respx

from src.adapters import nikke, nte
from src.adapters._web_utils import parse_pockettactics_codes, parse_prydwen_codes
from src.adapters.arknights import AK_GLOBAL_REPOST_RSS, ArknightsAdapter
from src.adapters.genshin import GenshinAdapter
from src.adapters.hoyoverse_base import HOYOLAB_NEWS_URL
from src.code_ranking import is_valid_active_code
from src.config import CN_TZ
from src.extractors import is_maintenance_title
from src.merger import merge, run_adapter
from src.models import ManualOverride

NOW = datetime(2026, 12, 20, 12, tzinfo=CN_TZ)


def test_pockettactics_region_blocks_and_aged_tables():
    page = """
    <h2>Active codes</h2><ul><li>CANDIDATE88 - Taiwan server only</li></ul>
    <h2>Taiwan only</h2><ul><li>NEWTAIWAN32 - 100 cards</li></ul>
    <h2>Global active codes</h2><ul><li>REALCODE99 - 10 gems</li>
    <li>JPONLY77 - only available in Japan (Japan only)</li></ul>
    <p><strong>Expired codes:</strong></p><ul><li>OLDKEY22 - 20 gems</li></ul>
    """
    assert [r[0] for r in parse_pockettactics_codes(page, now=NOW)] == ["REALCODE99"]
    with pytest.raises(ValueError):
        parse_pockettactics_codes(
            '<meta property="article:modified_time" content="2022-01-14T10:00:00Z">' + page, now=NOW
        )
    with pytest.raises(ValueError):
        parse_pockettactics_codes("<html>unknown response</html>", now=NOW)


def test_prydwen_nested_cards_archive_and_malformed_payload():
    page = """
    <article class="codes-page">
      <article data-code="LIVE123" class="code-card featured" data-state="active"></article>
      <article class="code-card" data-code="BADCN01" data-region="cn" data-state="active"></article>
      <article class="code-card" data-code="BADTW01" data-state="active">Taiwan only</article>
      <article class="code-card" data-code="BADUS01" data-state="active">America-only</article>
      <article class="code-card is-expired" data-code="OLD111"></article>
      <article class="code-card" data-code="ARCHIVED11" data-state="active"></article>
      <span data-archive-code="ARCHIVED11"></span>
    </article>"""
    active, expired = parse_prydwen_codes(page)
    assert [r[0] for r in active] == ["LIVE123"]
    assert expired == {"ARCHIVED11", "OLD111"}
    for bad in (
        "<html>oops</html>",
        page.replace('data-code="LIVE123"', ""),
        page.replace('data-state="active"', ""),
        page.replace('data-state="active"', 'data-state="active" data-expires-at="broken"'),
    ):
        with pytest.raises(ValueError):
            parse_prydwen_codes(bad)


@pytest.mark.parametrize("reverse", [False, True])
def test_prydwen_archive_requires_the_same_region_and_respects_dated_reissues(reverse):
    active = """
    <article class="code-card" data-code="ACTIVE88" data-state="active"></article>
    <article class="code-card" data-code="RETURN99" data-state="active"
             data-expires-at="2026-12-28T23:00:00Z"></article>
    """
    other = """
    <article class="code-card" data-code="ACTIVE88" data-server="cn" data-state="expired">
    </article>
    <article class="code-card" data-code="ACTIVE88" data-state="expired">Taiwan only</article>
    <tr data-archive-code="ACTIVE88" data-region="jp"></tr>
    <tr data-archive-code="ACTIVE88"><td>CN server only</td></tr>
    <article class="code-card" data-code="RETURN99" data-state="active"></article>
    <tr data-archive-code="RETURN99"></tr>
    <article class="code-card" data-code="PASTONLY" data-state="expired"></article>
    """
    rows, expired = parse_prydwen_codes(
        other + active if reverse else active + other, now=NOW
    )
    assert expired == {"PASTONLY"}
    visible = {row[0]: row[4] for row in rows}
    assert visible == {"ACTIVE88": None, "RETURN99": NOW.replace(day=29, hour=7)}


@pytest.mark.parametrize("cls", [GenshinAdapter, nte.NTEAdapter])
async def test_fresh_global_deadline_completes_an_old_official_post(cls):
    old = NOW - timedelta(days=18)
    title, body = "兑换码公告", "兑换码：REISSUE8"
    page = (
        '<article class="code-card" data-code="REISSUE8" data-state="active" '
        'data-expires-at="2026-12-23T23:00:00Z"></article>'
    )
    with respx.mock(assert_all_called=False) as router:
        async with httpx.AsyncClient() as client:
            adapter = cls(client, None, NOW)
            if cls is GenshinAdapter:
                post = {
                    "subject": title, "content": body,
                    "created_at": int(old.timestamp()), "post_id": "88",
                }
                router.get(HOYOLAB_NEWS_URL).respond(json={"data": {"list": [{"post": post}]}})
                listing = cls.prydwen_codes_url
                official = "https://www.hoyolab.com/article/88"
            else:
                listing = nte.NTE_PRYDWEN_CODES_URL
                official = nte.NTE_GLOBAL_BASE_URL + "/news/88"
                adapter._cn_articles_cache = []
                adapter._global_articles_cache = [nte._NTEArticle(title, official, body, "", old)]
            router.get(listing).respond(text=page)
            router.route().respond(403)
            gid, res = await run_adapter(adapter)
    data = merge(None, {gid: res}, ManualOverride(), [cls], NOW)
    [result] = data.games[gid].codes
    assert result.source_url == official
    assert result.expire_at == NOW.replace(day=24, hour=7)
    assert is_valid_active_code(result)


async def test_nikke_exact_servers_and_gamekee_expiry_without_fabricating_missing_scopes():
    def benefit(server, code, expiry="2026-12-30T16:00:00Z", label=""):
        return {"serverName": server, "code": code, "expiresAt": expiry, "label": label}

    rows = [
        benefit("国服", "圣诞福利"),
        benefit("国际服", "ONLYGLOBAL"),
        benefit("港澳台", "TWONLY"),
        benefit("亚服", "OTHERASIA"),
        benefit("国服", "LIMIT00", label="限单账号"),
        benefit("国际服", "OLD000", "2026-12-20T04:00:00Z"),
        benefit("国服", "UNKNOWNDATE", ""),
    ]
    with respx.mock(assert_all_called=False) as mock:
        mock.get(nikke.GAMEKEE_URL).respond(200, json={"config": {"benefits": rows}})
        mock.get(nikke.NIKKE_HAYASA_CODES_URL).respond(
            200,
            json={
                "cdks": [
                    {"code": "OLD000", "servers": ["global"], "status": "active"},
                    {"code": "ONEGAME", "servers": ["global"], "status": "可用"},
                ]
            },
        )
        mock.get(nikke.NIKKE_GG_NEWS_URL).respond(200, text="<html></html>")
        async with httpx.AsyncClient() as client:
            adapter = nikke.NikkeAdapter(client, None, NOW)
            codes = await adapter.fetch_codes()
    assert {(c.server, c.code) for c in codes} == {
        ("cn", "圣诞福利"),
        ("global", "ONLYGLOBAL"),
        ("global", "ONEGAME"),
    }
    assert next(c.expire_at for c in codes if c.server == "cn") == datetime(
        2026, 12, 31, tzinfo=CN_TZ
    )
    assert ("OLD000", "global") in adapter.expired_code_keys
    assert {s for _, s in adapter.get_succeeded_authoritative_code_scopes()} == {"global"}


async def test_nikke_official_cn_filters_unrelated_authors_and_updates():
    app = "https://www.taptap.cn/app/737341"
    human = "https://www.taptap.cn/moment/"

    def post(idx, title, author="Organization", url=app):
        obj = {
            "url": human + str(idx),
            "headline": title + " - 游戏论坛",
            "author": {"@type": author, "url": url},
            "datePublished": "2026-11-18T08:00:00+08:00",
            "text": "停服更新，11月19日凌晨2点至5点。发放珠宝*300作为停服补偿。",
        }
        return (
            '<script data-hid="moment-ld-json">' + json.dumps(obj, ensure_ascii=False) + "</script>"
        )

    with respx.mock() as mock:
        listing = "".join(f'<a href="/moment/{i}">临时停服更新公告</a>' for i in range(1, 5))
        mock.get(app + "/topic").respond(200, text=listing)
        for i, body in enumerate(
            [
                post(1, "停服更新公告", "Person"),
                post(2, "停服更新公告", url=app + "9"),
                post(3, "不停服更新公告"),
                post(4, "临时停服更新公告"),
            ],
            1,
        ):
            mock.get(human + str(i)).respond(200, text=body)
        async with httpx.AsyncClient() as client:
            (item,) = await nikke.NikkeAdapter(client, None, NOW)._fetch_cn_maintenance()
    assert item.server == "cn" and item.source_url == human + "4"
    assert (item.start_time.hour, item.end_time.hour) == (2, 5)
    assert item.compensation == "珠宝*300"


async def test_arknights_dated_utc_repost_is_strict_and_cannot_be_mistaken_for_cn():
    link = "https://arknights-global-news.tumblr.com/post/"

    def entry(url, verb="will perform", published="Wed, 16 Dec 2026 14:30:00 +0000"):
        return f"""<item><pubDate>{published}</pubDate><link>{url}</link>
        <description>We {verb} server maintenance on December 17
        from 04:00 to 08:00 (UTC-7)
        &lt;a href="https://twitter.com/ArknightsEN/status/2133034381140721680"&gt;
        Original Tweet&lt;/a&gt;</description></item>"""

    feed = (
        "<rss><channel>"
        + entry(link + "100")
        + entry(link + "101", "will not perform")
        + entry("https://example.org/post/666")
        + entry(link + "102", published="Sun, 1 Nov 2026 12:00:00 +0000")
        + "</channel></rss>"
    )
    with respx.mock() as mock:
        mock.get(AK_GLOBAL_REPOST_RSS).respond(200, text=feed)
        async with httpx.AsyncClient() as client:
            (item,) = await ArknightsAdapter(client, None, NOW)._fetch_global_reposts()
    assert item.server == "global" and "转载" in item.title
    assert item.start_time == NOW.replace(day=17, hour=19)
    assert item.end_time == item.start_time + timedelta(hours=4)
    for title in ("不停服更新维护公告", "無需停機維護說明", "版本热更新维护公告"):
        assert not is_maintenance_title(title)


async def test_nte_undated_cross_check_is_not_a_full_backup_scrape():
    table = (Path(__file__).parent / "fixtures" / "nte_ntebuild_codes.html").read_text(
        encoding="utf8"
    )
    primary = "".join(
        f'<article class="code-card" data-code="{c}" data-state="active"></article>'
        for c in ("OLDEXPIRE", "COMEBACK")
    )
    with respx.mock(assert_all_called=False) as router:
        router.get(nte.NTE_PRYDWEN_CODES_URL).respond(200, text=primary)
        check = router.get(nte.NTE_NTEBUILD_CODES_URL).respond(200, text=table)
        router.route().respond(403)
        async with httpx.AsyncClient() as client:
            _, res = await run_adapter(nte.NTEAdapter(client, None, NOW))
    assert check.call_count == 1
    assert res.authoritative_code_scopes == {(nte.NTE_PRYDWEN_CODES_URL, "global")}
    assert res.hold_undated_keys == {("OLDEXPIRE", "global")}
    assert res.corroborated_keys == {("COMEBACK", "global")}
    data = merge(None, {"nte": res}, ManualOverride(), [nte.NTEAdapter], NOW)
    assert [c.code for c in data.games["nte"].codes] == ["COMEBACK"]
