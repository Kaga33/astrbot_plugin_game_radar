from __future__ import annotations

from ..http_client import format_http_error, is_http_status
from ..logger import logger
from ..models import RedeemCode
from ._web_utils import parse_pockettactics_codes, request_text
from .kuro_base import BaseKuroAdapter

PGR_POCKETTACTICS_CODES_URL = "https://www.pockettactics.com/punishing-gray-raven/codes"


class PGRAdapter(BaseKuroAdapter):
    game_id = "pgr"
    display_name = "战双帕弥什"
    aliases = ("战双", "pgr", "帕弥什")
    supported_servers = ("cn", "global")
    icon_filename = "pgr.png"
    authoritative_code_sources = (PGR_POCKETTACTICS_CODES_URL,)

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

    async def _fetch_extra_codes(
        self,
        existing_cn_codes: list[RedeemCode],
    ) -> tuple[list[RedeemCode], int, Exception | None]:
        del existing_cn_codes
        try:
            page_html = await request_text(self.client, "GET", PGR_POCKETTACTICS_CODES_URL)
        except Exception as exc:
            summary = format_http_error(exc)
            if is_http_status(exc, 403):
                logger.info(
                    "[%s] PocketTactics 国际服源跳过 (HTTP 403): %s",
                    self.game_id,
                    summary,
                )
            else:
                logger.warning(
                    "[%s] PocketTactics 国际服兑换码抓取失败：%s",
                    self.game_id,
                    summary,
                )
            return [], 0, exc

        results: list[RedeemCode] = []
        for code, reward, channel, tags, li_text in parse_pockettactics_codes(page_html):
            results.extend(
                await self.build_codes_from_text(
                    title="PocketTactics Punishing: Gray Raven Codes",
                    text=li_text,
                    source_url=PGR_POCKETTACTICS_CODES_URL,
                    server="global",
                    channel=channel,
                    tags=tags,
                    structured_codes=[(code, reward, None)],
                )
            )
        self.mark_authoritative_code_scope(PGR_POCKETTACTICS_CODES_URL, "global")
        return results, 1, None
