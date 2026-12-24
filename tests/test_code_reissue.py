"""A past deadline is evidence about one issue, not permission to revive undated listings."""

from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
import respx

from src.adapters.genshin import GenshinAdapter
from src.code_ranking import is_valid_active_code
from src.config import CN_TZ
from src.merger import ScrapeResult, merge, run_adapter
from src.models import (
    ManualCode,
    ManualOverride,
    RadarData,
    RedeemCode,
    filter_legacy_compatible_data,
)
from src.service import DEFAULT_DATA_URL, RadarService, SubscriptionStore, derive_v2_data_url

NOW = datetime(2027, 1, 8, 12, tzinfo=CN_TZ)
CUTOFF = NOW - timedelta(days=32)
PUBLISHED = NOW - timedelta(days=1)
EXPIRES = NOW + timedelta(days=1)
POST = "https://example.invalid/announcements/2"
RULE = ManualCode(
    code="RETURN123", game_id="genshin", source_url="https://example.invalid/announcements/1",
    source_title="上期公告", rewards="原石×10", tags=["往期"], expire_at=CUTOFF,
)
RULES = ManualOverride(codes=[RULE])


def _item(**fields):
    return RedeemCode(
        game_id="genshin", code="RETURN123", source_title="本期公告", source_url=POST,
        rewards="原石×80", first_seen_at=NOW, updated_at=NOW, expire_at=EXPIRES,
    ).model_copy(update=fields)


def _batch(*rows, published=PUBLISHED):
    return ScrapeResult(
        codes=list(rows),
        official_issues=tuple(
            (row, published) for row in rows
            if row.source_url == POST and row.expire_at == EXPIRES
            and row.code == "RETURN123" and row.server == "cn"
        ),
    )


def _merge(history=None, batch=None, rules=RULES, now=NOW):
    return merge(history, {"genshin": batch} if batch else {}, rules, [GenshinAdapter], now)


def _visible(data):
    return [c for c in data.games["genshin"].codes if is_valid_active_code(c)]


@pytest.mark.parametrize("reverse", [False, True])
def test_new_official_issue_survives_old_scrapes_outage_and_cache_until_its_own_expiry(reverse):
    old = _merge(now=CUTOFF)
    (expired,) = old.games["genshin"].codes
    assert expired.status == "expired"
    rows = [_item(), expired, _item(source_url="https://example.invalid/guide")]
    batch = _batch(*(reversed(rows) if reverse else rows))
    issued = _merge(old, batch)
    (new,) = _visible(issued)
    assert (new.expire_at, new.source_url, new.rewards) == (EXPIRES, POST, "原石×80")
    assert new.first_seen_at == NOW and new.reissue_published_at == PUBLISHED
    assert _merge(None, batch) == issued
    assert filter_legacy_compatible_data(issued) == issued

    saved = RadarData.model_validate_json(issued.model_dump_json())
    for scrape in (
        batch, None, ScrapeResult(), ScrapeResult(codes=[]),
        ScrapeResult(codes=[expired]), ScrapeResult(codes=[_item(expire_at=None)]),
        ScrapeResult(codes=[_item(expire_at=EXPIRES + timedelta(days=100))]),
    ):
        assert _merge(saved, scrape, now=NOW + timedelta(hours=1)) == saved
    done = _merge(saved, now=EXPIRES)
    (inactive,) = done.games["genshin"].codes
    assert inactive.status == "expired" and inactive.expire_at == EXPIRES
    assert _merge(done, now=EXPIRES + timedelta(days=1)) == done
    assert not _merge(done, now=EXPIRES + timedelta(days=31)).games["genshin"].codes


@pytest.mark.parametrize("batch", [
    ScrapeResult(codes=[_item()]),  # A later date alone, e.g. midnight vs. end of the day.
    _batch(_item(), published=CUTOFF),
    _batch(_item(), published=NOW + timedelta(minutes=1)),
    _batch(_item(expire_at=None)),
    _batch(_item(expire_at=EXPIRES + timedelta(hours=1))),
    _batch(_item(source_url="https://example.invalid/not-the-post")),
    _batch(_item(tags=["往期"])),
    _batch(_item(status="expired")),
    _batch(_item(), published=CUTOFF - timedelta(days=1)),
])
def test_a_later_claim_must_match_the_exact_announced_issue(batch):
    assert not _visible(_merge(batch=batch))


def test_old_manual_deadline_cannot_be_replaced_by_a_community_end_of_day_guess():
    midnight = NOW.replace(hour=0)
    manual = ManualOverride(codes=[RULE.model_copy(update={"expire_at": midnight, "tags": []})])
    guessed = _item(expire_at=midnight + timedelta(days=1, seconds=-1))
    (saved,) = _merge(batch=ScrapeResult(codes=[guessed]), rules=manual).games["genshin"].codes
    assert saved.status == "expired" and saved.expire_at == midnight


def test_reissue_evidence_never_crosses_regions_codes_or_forced_rules():
    forced = ManualOverride(codes=[RULE.model_copy(update={"status": "expired"})])
    muted = ManualOverride(codes=[RULE], suppress_codes=["genshin:cn:RETURN123"])
    corrections = ManualOverride(codes=[
        RULE, RULE.model_copy(update={"server": "global"}),
        RULE.model_copy(update={"code": "OTHER123"}),
    ])
    batch = _batch(_item(), _item(server="global"), _item(code="OTHER123"))
    assert [(c.server, c.code) for c in _visible(_merge(batch=batch, rules=corrections))] == [
        ("cn", "RETURN123")
    ]
    for override in (forced, muted):
        assert not _visible(_merge(batch=_batch(_item()), rules=override))
        assert not _visible(_merge(_merge(batch=_batch(_item())), rules=override))


@pytest.mark.parametrize("official,posted,body,expected", [
    (True, PUBLISHED, "兑换码：RETURN123。兑换码有效期至1月9日12:00", True),
    (True, None, "兑换码：RETURN123。兑换码有效期至1月9日12:00", False),
    (True, PUBLISHED, "兑换码：RETURN123", False),
    (True, PUBLISHED, "兑换码：RETURN123\n奖励邮件有效期至1月9日12:00", False),
    (True, PUBLISHED, "兑换码：RETURN123。邮件有效期至1月9日12:00", False),
    (True, PUBLISHED, "兑换码：RETURN123。直播回放有效期至1月9日12:00", False),
    (True, PUBLISHED, "兑换码：RETURN123。活动截至1月9日12:00", False),
    (True, PUBLISHED, "兑换码：RETURN123\n兑换码 NEWER123 有效期至1月9日12:00", False),
    (True, PUBLISHED, "兑换码：RETURN123。兑换码：NEWER123 有效期至1月9日12:00", False),
    (True, PUBLISHED, "兑换码：RETURN123\n本次兑换码将于1月9日12:00失效", True),
    (True, PUBLISHED, "兑换码：RETURN123\n本次兑换码有效期至1月9日12:00", True),
    (False, PUBLISHED, "兑换码：RETURN123。兑换码有效期至1月9日12:00", False),
])
async def test_only_current_official_posts_with_their_own_deadline_can_confirm_an_issue(
    official, posted, body, expected,
):
    async with httpx.AsyncClient() as client:
        adapter = GenshinAdapter(client, None, NOW)

        async def fetch():
            return await adapter.build_codes_from_text(
                text=body, title="本期福利", source_url=POST, published_at=posted,
                structured_codes=[("RETURN123", "原石×80", None)], official_post=official,
                extra_expiry_texts=["兑换码 RETURN123 有效期至1月9日12:00"],
            )

        adapter.fetch_codes = fetch
        adapter.fetch_maintenance = AsyncMock(return_value=[])
        _, result = await run_adapter(adapter)
        assert result.codes[0].expire_at == EXPIRES
        assert bool(_visible(_merge(batch=result))) is expected
        adapter.fetch_codes = AsyncMock(return_value=result.codes)
        _, later = await run_adapter(adapter)
        assert not later.official_issues and not _visible(_merge(batch=later))


async def test_confirmed_chinese_reissue_only_appears_in_the_full_snapshot():
    code = "她所眷爱的世界"
    manual = ManualOverride(codes=[RULE.model_copy(update={"code": code})])
    async with httpx.AsyncClient() as client:
        adapter = GenshinAdapter(client, None, NOW)

        async def fetch():
            return await adapter.build_codes_from_text(
                text=f"兑换码：{code}（原石*100）\n有效期至1月9日12:00",
                title="本期福利", source_url=POST, published_at=PUBLISHED,
                structured_codes=[(code, "原石×100", None)], official_post=True,
            )

        adapter.fetch_codes = fetch
        adapter.fetch_maintenance = AsyncMock(return_value=[])
        _, batch = await run_adapter(adapter)

    data = _merge(batch=batch, rules=manual)
    (active,) = _visible(data)
    assert active.code == code and active.reissue_published_at == PUBLISHED
    assert not filter_legacy_compatible_data(data).games["genshin"].codes
    reread = RadarData.model_validate_json(data.model_dump_json())
    assert _merge(reread, rules=manual, now=NOW + timedelta(hours=1)) == data


async def test_official_reissue_survives_plugin_paths_but_never_beats_local_veto(
    tmp_path, monkeypatch,
):
    shipped = tmp_path / "shipped.json"
    shipped.write_text(RULES.model_dump_json(), encoding="utf-8")
    monkeypatch.setattr("src.service.MANUAL_PATH", shipped)
    monkeypatch.setattr("src.service.now_cn", lambda: NOW)
    monkeypatch.setattr("src.service.discover_adapters", lambda: [GenshinAdapter])
    batch = _batch(_item())
    published = _merge(batch=batch)
    monkeypatch.setattr("src.service.run_adapter", AsyncMock(return_value=("genshin", batch)))
    direct = RadarService(tmp_path / "direct", fetch_mode="direct")
    assert await direct.get_data() == (published, "direct")
    assert await direct.get_data() == (published, "cache")
    remote = RadarService(tmp_path / "remote", fetch_mode="remote")
    with respx.mock() as mock:
        mock.get(derive_v2_data_url(DEFAULT_DATA_URL)).respond(json=published.model_dump(mode="json"))
        assert await remote.get_data() == (published, "remote")
        assert await remote.get_data() == (published, "cache")
        for reader in (remote, direct):
            reader.manual_path.write_bytes(shipped.read_bytes())
            assert not _visible((await reader.get_data(force_refresh=True))[0])
            assert reader.manual_path.read_bytes() == shipped.read_bytes()


def test_a_new_issue_notifies_once_per_post_even_after_restart_and_edits(tmp_path):
    store = SubscriptionStore(tmp_path)
    store.subscribe("chat", ["genshin"])
    old = _merge(batch=ScrapeResult(codes=[_item()]), rules=ManualOverride())
    assert not store.compute_push_payloads(old)
    assert not store.compute_push_payloads(_merge(now=CUTOFF))
    new = _merge(batch=_batch(_item()))
    assert store.compute_push_payloads(new)["chat"].codes_pure_text == "RETURN123"
    reloaded = SubscriptionStore(tmp_path)
    assert not reloaded.compute_push_payloads(new)
    record = new.games["genshin"].codes[0]
    record.expire_at += timedelta(hours=1)
    record.rewards = "原石×100"
    assert not reloaded.compute_push_payloads(new)
    assert not reloaded.compute_push_payloads(old)


def _announcement(item, published):
    return ScrapeResult(
        codes=[item],
        official_issues=((item, published),),
    )


@pytest.mark.parametrize("community_claim", [False, True])
def test_archived_issue_needs_a_new_announcement_not_the_same_old_post(community_claim):
    issued = _merge(batch=_batch(_item()))
    withdrawal = ScrapeResult(
        codes=[_item(source_url="https://example.invalid/guide")] if community_claim else [],
        expired_code_keys=frozenset({("RETURN123", "cn")}),
    )
    archived = _merge(issued, withdrawal, now=NOW + timedelta(minutes=10))
    assert not _visible(archived)
    assert _merge(archived, _batch(_item()), now=NOW + timedelta(minutes=20)) == archived
    assert _merge(archived, withdrawal, now=NOW + timedelta(minutes=30)) == archived


def test_late_official_post_wins_by_publication_time_and_reposts_do_not_push_again(tmp_path):
    store = SubscriptionStore(tmp_path)
    store.subscribe("chat", ["genshin"])
    assert not store.compute_push_payloads(_merge(now=CUTOFF))
    issued = _merge(batch=_batch(_item()))
    assert store.compute_push_payloads(issued)["chat"].codes_pure_text == "RETURN123"
    revised = _item(source_url=POST + "-revision", rewards="原石×90")
    announcement = _announcement(revised, PUBLISHED + timedelta(hours=6))
    warm = _merge(issued, announcement, now=NOW + timedelta(minutes=15))
    cold = _merge(batch=announcement)
    for data in (warm, cold):
        (row,) = _visible(data)
        assert (row.source_url, row.rewards) == (revised.source_url, "原石×90")
        assert _merge(data, _batch(_item()), now=NOW + timedelta(minutes=30)) == data
        assert not SubscriptionStore(tmp_path).compute_push_payloads(data)

    later = _announcement(
        _item(source_url=POST + "-repost", expire_at=EXPIRES + timedelta(hours=1)),
        NOW + timedelta(hours=1),
    )
    repost = _merge(warm, later, now=NOW + timedelta(hours=2))
    assert not SubscriptionStore(tmp_path).compute_push_payloads(repost)
    next_post = _announcement(
        _item(source_url=POST + "-next", expire_at=EXPIRES + timedelta(days=3)),
        EXPIRES + timedelta(days=1),
    )
    new = _merge(repost, next_post, now=EXPIRES + timedelta(days=2))
    assert SubscriptionStore(tmp_path).compute_push_payloads(new)["chat"].codes_pure_text == (
        "RETURN123"
    )


def test_changing_link_or_removing_old_rule_does_not_transfer_announcement_proof(tmp_path):
    issued = _merge(batch=_batch(_item()))
    store = SubscriptionStore(tmp_path)
    store.subscribe("chat", ["genshin"])
    assert not store.compute_push_payloads(issued)
    other = "https://example.invalid/guide"
    for data in (
        _merge(issued, ScrapeResult(codes=[_item(source_url=other)]), rules=ManualOverride()),
        _merge(issued, rules=ManualOverride(codes=[
            ManualCode(game_id="genshin", code="RETURN123", source_url=other)
        ])),
    ):
        (row,) = _visible(data)
        assert not store.compute_push_payloads(data)
        assert not any(t.startswith("官方重发") for t in row.tags)
