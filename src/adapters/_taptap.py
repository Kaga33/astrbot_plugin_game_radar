"""Public TapTap forum previews and publisher-authored JSON-LD posts."""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from datetime import datetime

import httpx

from ..http_client import format_http_error, is_http_status
from ..logger import logger
from ._web_utils import parse_iso_to_cn, request_text, strip_style_script_html

_MOMENT = re.compile(
    r'<a\b[^>]*href="/moment/(\d+)(?:\?[^"]*)?"[^>]*>(.{0,4000}?)</a>', re.S
)
_POST = re.compile(
    r'<script\b[^>]*data-hid="moment-ld-json"[^>]*>(.*?)</script>', re.S
)


async def official_posts(
    client: httpx.AsyncClient,
    app_id: str,
    query: str,
    keywords: re.Pattern[str],
    *,
    limit: int = 4,
) -> AsyncIterator[tuple[str, str, str, datetime]]:
    app = f"https://www.taptap.cn/app/{app_id}"
    page = await request_text(client, "GET", f"{app}/topic?{query}")
    if not _MOMENT.search(page):
        raise ValueError("TapTap 帖子列表结构缺失")
    seen: set[str] = set()
    loaded = 0
    failed = False
    for pid, snippet in _MOMENT.findall(page):
        # A player discussion is not a publisher post. Bound detail requests
        # separately so noisy forum pages cannot trigger an unlimited crawl.
        if loaded >= limit or len(seen) >= limit * 3:
            break
        if pid in seen or not keywords.search(strip_style_script_html(snippet)):
            continue
        seen.add(pid)
        url = f"https://www.taptap.cn/moment/{pid}"
        try:
            page = await request_text(client, "GET", url)
            match = _POST.search(page)
            if not match:
                raise ValueError("TapTap 帖子正文缺失")
            post = json.loads(match[1])
            author = post.get("author") or {}
            if author.get("@type") == "Person":
                continue
            if author.get("@type") != "Organization" or author.get("url") != app:
                raise ValueError("TapTap 运营方身份不匹配")
            when = parse_iso_to_cn(post["datePublished"])
            if not when or post.get("url") != url or not post.get("text"):
                raise ValueError("TapTap 运营方原帖链接、日期或正文缺失")
            title = post["headline"].split(" - ", 1)[0].strip()
            loaded += 1
            yield title, post["text"], url, when
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
            if is_http_status(exc, 403) or is_http_status(exc, 429):
                raise
            failed = True
            logger.debug("TapTap %s: %s", pid, format_http_error(exc))
    if failed and not loaded:
        raise ValueError("TapTap 候选帖均未取得可用的运营方正文")
