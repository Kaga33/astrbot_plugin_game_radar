from __future__ import annotations

import re
from datetime import timedelta

from ..config import get_code_ttl_days
from ..models import RedeemCode
from . import _gachafeed
from .hoyoverse_base import BaseHoyoverseAdapter


class GenshinAdapter(BaseHoyoverseAdapter):
    game_id = "genshin"
    display_name = "原神"
    aliases = ("原神", "ys", "gi", "genshin")
    supported_servers = ("cn", "global")
    icon_filename = "genshin.png"

    ann_content_url = (
        "https://hk4e-ann-api.mihoyo.com/common/hk4e_cn/announcement/api/getAnnContent"
    )
    ann_params = {
        "game": "hk4e",
        "game_biz": "hk4e_cn",
        "lang": "zh-cn",
        "bundle_id": "hk4e_cn",
        "platform": "pc",
        "region": "cn_gf01",
        "level": "60",
        "uid": "100000000",
    }
    official_site_url = "https://ys.mihoyo.com/"
    miyoushe_gids = "2"
    miyoushe_official_uid = "75276539"
    miyoushe_board_slug = "ys"
    hoyolab_gids = "2"
    prydwen_codes_url = "https://www.prydwen.gg/genshin-impact/codes"
    cn_codes_url = "https://gachage.win/zh/genshin/codes/"
    authoritative_code_sources = (prydwen_codes_url, cn_codes_url)
    livestream_default_title = "原神前瞻特别节目"

    async def _global_supplement(self) -> list[RedeemCode]:
        """Fill gaps between official social announcements and the international listings."""
        payload = await _gachafeed.read_feed(self)
        results = {}
        for candidate in _gachafeed.candidates(payload, self.game_id, self.now):
            code, first, end, rewards, post = candidate
            # Only undated public giveaways. Timed codes need their own unambiguous
            # deadline in the primary sources, including an independent time zone.
            if end or self.now - min(post.published, first) > timedelta(days=get_code_ttl_days()):
                continue
            if re.search(
                r"\b(?:expires?|expiration|deadline|valid (?:until|to)|limited time|"
                r"redeem (?:before|by)|redemption period|until|livestream)\b", post.text, re.I,
            ):
                continue
            if not re.search(
                rf"^[ \t]*(?:🎁\s*)?Redemption Code[ \t]*[:：][ \t]*{re.escape(code)}[ \t]*$",
                post.text, re.M | re.I | re.ASCII,
            ):
                continue
            results.setdefault(code, RedeemCode(
                game_id=self.game_id, server="global", code=code, rewards=rewards,
                source_url=post.url, source_title="原神国际服官号（GachaFeed 转载）",
                first_seen_at=min(post.published, first), updated_at=self.now,
            ))
        return list(results.values())
