from __future__ import annotations

import inspect
import socket
import sys

import pytest


def _check_windows_loopback_available(timeout_sec: float = 0.5) -> None:
    """Probe 127.0.0.1 loopback so restricted Windows sandboxes fail fast instead of hanging."""
    lsock: socket.socket | None = None
    csock: socket.socket | None = None
    conn: socket.socket | None = None
    try:
        lsock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        lsock.bind(("127.0.0.1", 0))
        lsock.listen(1)
        lsock.settimeout(timeout_sec)
        port = lsock.getsockname()[1]

        csock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        csock.setblocking(False)
        csock.connect_ex(("127.0.0.1", port))
        conn, _ = lsock.accept()
    finally:
        for sock in (conn, csock, lsock):
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    if sys.platform != "win32":
        return
    has_async = any(
        inspect.iscoroutinefunction(getattr(item, "obj", None))
        or item.get_closest_marker("asyncio") is not None
        for item in items
    )
    if not has_async:
        return
    try:
        _check_windows_loopback_available()
    except OSError as exc:
        raise pytest.UsageError(
            "Windows 127.0.0.1 loopback (needed by asyncio self-pipe socketpair) "
            f"is blocked or timed out in the current sandbox ({exc}). "
            "Run pytest in an environment that allows loopback, or filter to sync tests."
        ) from exc


@pytest.fixture(autouse=True)
def _fast_http_retry_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    """Skip real backoff delays during unit tests."""

    async def _noop_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("src.http_client.asyncio.sleep", _noop_sleep)
