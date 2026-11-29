from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _fast_http_retry_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    """Skip real backoff delays during unit tests."""

    async def _noop_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("src.http_client.asyncio.sleep", _noop_sleep)
