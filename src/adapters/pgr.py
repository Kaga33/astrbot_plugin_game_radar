from __future__ import annotations

from .kuro_base import BaseKuroAdapter


class PGRAdapter(BaseKuroAdapter):
    game_id = "pgr"
    display_name = "战双帕弥什"
    aliases = ("战双", "pgr", "帕弥什")
    supported_servers = ("cn", "global")
    icon_filename = "pgr.png"

    article_menu_url = (
        "https://media-cdn-zspms.kurogame.com/pnswebsite/website2.0/json/G144/ArticleMenu.json"
    )
    article_detail_url = (
        "https://media-cdn-zspms.kurogame.com/pnswebsite/website2.0/json/G144/article/{aid}.json"
    )
    article_web_url = "https://pns.kurogames.com/news/{aid}"
    kurobbs_game_id = "2"
    kurobbs_forum_ids = ("3", "2", "9")
    kurobbs_post_url = "https://www.kurobbs.com/pns/post/{pid}"
    kurobbs_official_uids = frozenset({"10001001"})
    kurobbs_official_names = frozenset({"战双帕弥什", "赛利卡"})
