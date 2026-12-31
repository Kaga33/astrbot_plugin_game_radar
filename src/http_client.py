from __future__ import annotations

import asyncio
import os
import re
import ssl
from typing import Any

import httpx

from .logger import logger
from .source_backoff import SourcePaused

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}


def build_ssl_context() -> ssl.SSLContext:
    """Build an SSL context trusting both the OS CA store and certifi's Mozilla bundle."""
    cert_file = os.environ.get("SSL_CERT_FILE") or None
    cert_dir = os.environ.get("SSL_CERT_DIR") or None
    if cert_file or cert_dir:
        return ssl.create_default_context(cafile=cert_file, capath=cert_dir)

    ctx = ssl.create_default_context()
    try:
        import certifi

        ca_bundle = certifi.where()
        if ca_bundle:
            ctx.load_verify_locations(cafile=ca_bundle)
    except Exception as exc:
        logger.debug("加载 certifi CA 证书包失败，将仅使用系统默认证书库：%s", exc)
    return ctx


def is_http_status(exc: Exception, status_code: int) -> bool:
    """Return True if exc is an HTTPStatusError with the specified status code."""
    return isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == status_code


def url_for_log(raw: str) -> str:
    """Omit credentials, query parameters and fragments from diagnostics."""
    try:
        url = httpx.URL(raw)
        if url.scheme in {"http", "https"} and url.host:
            return str(url.copy_with(username=None, password=None, query=None, fragment=None))
    except (httpx.InvalidURL, ValueError):
        pass
    return "[URL]"


def format_http_error(exc: Exception) -> str:
    """Format HTTP/network exceptions as a concise single-line summary without MDN noise."""
    if isinstance(exc, SourcePaused):
        return str(exc)
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        reason = (exc.response.reason_phrase or "").strip()
        url = url_for_log(str(exc.request.url))
        parts = [f"HTTP {code}"]
        if reason:
            parts.append(reason)
        if url:
            parts.append(f"({url})")
        return " ".join(" ".join(parts).split())
    message = " ".join(str(exc).split()) or type(exc).__name__
    return re.sub(r"https?://[^\s'\"<>]+", lambda m: url_for_log(m[0]), message, flags=re.I)


def build_client() -> httpx.AsyncClient:
    """Create a shared async HTTP client with standard timeouts and headers."""
    return httpx.AsyncClient(
        timeout=httpx.Timeout(15.0, connect=10.0),
        follow_redirects=True,
        headers=DEFAULT_HEADERS,
        verify=build_ssl_context(),
    )


async def request_json(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    max_retries: int = 2,
    **kwargs: Any,
) -> Any:
    """Perform an HTTP request and parse JSON, retrying transport and 5xx errors."""
    last_exc: Exception | None = None
    for attempt in range(max_retries + 1):
        try:
            resp = await client.request(method, url, **kwargs)
            if 400 <= resp.status_code < 500:
                resp.raise_for_status()
            if resp.status_code >= 500:
                raise httpx.HTTPStatusError(
                    f"Server error {resp.status_code}",
                    request=resp.request,
                    response=resp,
                )
            return resp.json()
        except (httpx.TransportError, httpx.HTTPStatusError) as exc:
            if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code < 500:
                raise
            last_exc = exc
            if attempt < max_retries:
                delay = float(attempt + 1)
                logger.debug(
                    "HTTP %s %s failed (%s), retrying in %.1fs...",
                    method,
                    url_for_log(url),
                    format_http_error(exc),
                    delay,
                )
                await asyncio.sleep(delay)
    assert last_exc is not None
    raise last_exc
