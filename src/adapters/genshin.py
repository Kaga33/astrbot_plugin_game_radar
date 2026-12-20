from __future__ import annotations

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
