from __future__ import annotations

from datetime import datetime

from ..models import RedeemCode
from . import _hsr_preview
from .hoyoverse_base import BaseHoyoverseAdapter


class HSRAdapter(BaseHoyoverseAdapter):
    game_id = "hsr"
    display_name = "崩坏：星穹铁道"
    aliases = ("星铁", "崩铁", "铁道", "hsr", "崩坏星穹铁道")
    supported_servers = ("cn", "global")
    icon_filename = "hsr.png"

    ann_content_url = (
        "https://hkrpg-ann-api.mihoyo.com/common/hkrpg_cn/announcement/api/getAnnContent"
    )
    ann_params = {
        "game": "hkrpg",
        "game_biz": "hkrpg_cn",
        "lang": "zh-cn",
        "bundle_id": "hkrpg_cn",
        "platform": "pc",
        "region": "prod_gf_cn",
        "level": "60",
        "uid": "100000000",
    }
    official_site_url = "https://sr.mihoyo.com/"
    miyoushe_gids = "6"
    miyoushe_official_uid = "288909600"
    miyoushe_board_slug = "sr"
    hoyolab_gids = "6"
    prydwen_codes_url = "https://www.prydwen.gg/star-rail/codes"
    cn_codes_url = "https://gachage.win/zh/hsr/codes/"
    authoritative_code_sources = (prydwen_codes_url, cn_codes_url)
    dated_fallback_sources = (_hsr_preview.SOURCE,)
    livestream_default_title = "星穹铁道前瞻特别节目"

    @classmethod
    def is_community_preview(cls, row: RedeemCode, deadline: datetime) -> bool:
        return (
            row.server == "cn" and row.expire_at == deadline
            and row.source_url in cls.dated_fallback_sources
        )

    @classmethod
    def keep_primary_deadline(cls, previous: RedeemCode, incoming: RedeemCode) -> bool:
        # A matching pair of mirrors cannot prove a new issue or extend a known one.
        if incoming.source_url in cls.dated_fallback_sources:
            return (
                previous.source_url != incoming.source_url
                or previous.expire_at != incoming.expire_at
                or previous.status != "active"
            )
        if previous.source_url == _hsr_preview.SOURCE and incoming.source_url == cls.cn_codes_url:
            return True
        return super().keep_primary_deadline(previous, incoming)
