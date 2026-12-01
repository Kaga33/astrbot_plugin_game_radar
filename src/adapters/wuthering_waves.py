from __future__ import annotations

from .kuro_base import BaseKuroAdapter


class WutheringWavesAdapter(BaseKuroAdapter):
    game_id = "wuthering_waves"
    display_name = "鸣潮"
    aliases = ("鸣潮", "mc", "ww", "wuthering")
    supported_servers = ("cn", "global")
    icon_filename = "wuthering_waves.png"

    article_menu_url = (
        "https://media-cdn-mingchao.kurogame.com/akiwebsite/website2.0/json/G152/zh/ArticleMenu.json"
    )
    article_detail_url = (
        "https://media-cdn-mingchao.kurogame.com/akiwebsite/website2.0/json/G152/zh/article/{aid}.json"
    )
    article_web_url = "https://mc.kurogame.com/m/main/news/detail/{aid}"
    kurobbs_game_id = "3"
    kurobbs_forum_ids = ("9", "2")
    kurobbs_post_url = "https://www.kurobbs.com/mc/post/{pid}"
    kurobbs_official_uids = frozenset({"10012001", "10013002", "10381395", "10381279"})
    kurobbs_official_names = frozenset({"鸣潮", "哒哒情报站"})
