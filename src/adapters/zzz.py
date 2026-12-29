from __future__ import annotations

import re
from datetime import datetime

from ..models import RedeemCode
from . import _bwiki
from .hoyoverse_base import BaseHoyoverseAdapter


class ZZZAdapter(BaseHoyoverseAdapter):
    game_id = "zzz"
    display_name = "绝区零"
    aliases = ("绝区零", "zzz", "绝")
    supported_servers = ("cn", "global")
    icon_filename = "zzz.png"

    ann_content_url = (
        "https://announcement-api.mihoyo.com/common/nap_cn/announcement/api/getAnnContent"
    )
    ann_params = {
        "game": "nap",
        "game_biz": "nap_cn",
        "lang": "zh-cn",
        "bundle_id": "nap_cn",
        "platform": "pc",
        "region": "prod_gf_cn",
        "level": "60",
        "uid": "100000000",
    }
    official_site_url = "https://zzz.mihoyo.com/"
    miyoushe_gids = "8"
    miyoushe_official_uid = "152039148"
    miyoushe_board_slug = "zzz"
    hoyolab_gids = "8"
    prydwen_codes_url = "https://www.prydwen.gg/zenless/codes"
    cn_codes_url = "https://gachage.win/zh/zzz/codes/"
    authoritative_code_sources = (prydwen_codes_url, cn_codes_url)
    dated_fallback_sources = (_bwiki.URLS[game_id],)
    livestream_default_title = "绝区零前瞻特别节目"

    @classmethod
    def is_community_preview(cls, row: RedeemCode, deadline: datetime) -> bool:
        if row.server != "cn" or row.expire_at != deadline:
            return False
        # BWIKI is only used for previews. Gachage also carries unrelated gifts.
        return row.source_url in cls.dated_fallback_sources or (
            row.source_url == cls.cn_codes_url
            and bool(re.search(r"菲林\s*[×*xX]\s*300(?!\d)", row.rewards))
        )
