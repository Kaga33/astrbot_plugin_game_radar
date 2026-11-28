from __future__ import annotations

import json
from datetime import datetime

import httpx
import respx

from src.config import CN_TZ
from src.llm_parser import LLMParser


def test_from_env_disabled_when_missing(monkeypatch) -> None:
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.setenv("LLM_BASE_URL", "https://api.example.com/v1")
    monkeypatch.setenv("LLM_MODEL", "gpt-4o-mini")
    assert LLMParser.from_env() is None


async def test_llm_parser_success_and_hallucination_filter() -> None:
    parser = LLMParser(api_key="test-key", base_url="https://llm.local/v1", model="test-model")
    ref = datetime(2026, 11, 28, 20, 0, tzinfo=CN_TZ)
    source_text = "3.5版本维护于12月4日06:00开始，预计5小时。兑换码 REALCODE99 奖励星声100。"

    payload = {
        "choices": [
            {
                "message": {
                    "content": json.dumps(
                        {
                            "version": "3.5",
                            "start_time": "2026-12-04T06:00:00+08:00",
                            "end_time": None,
                            "duration_hours": 5,
                            "compensation": "星声×300",
                            "codes": [
                                {"code": "realcode99", "rewards": "星声100", "expire_at": None},
                                {"code": "FAKECODE88", "rewards": "编造的", "expire_at": None},
                            ],
                        }
                    )
                }
            }
        ]
    }

    with respx.mock(assert_all_called=True) as mock:
        mock.post("https://llm.local/v1/chat/completions").mock(
            return_value=httpx.Response(200, json=payload)
        )
        async with httpx.AsyncClient() as client:
            res = await parser.parse(client, source_text, ref)

    assert res is not None
    assert res.version == "3.5"
    assert res.duration_hours == 5.0
    assert [c.code for c in res.codes] == ["REALCODE99"]


async def test_llm_parser_retries_without_response_format_on_400() -> None:
    parser = LLMParser(api_key="test-key", base_url="https://llm.local/v1", model="test-model")
    ref = datetime(2026, 11, 28, 20, 0, tzinfo=CN_TZ)
    calls: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        calls.append(body)
        if len(calls) == 1:
            return httpx.Response(400, json={"error": "response_format unsupported"})
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"content": '```json\n{"version": "3.5", "codes": []}\n```'}}
                ]
            },
        )

    with respx.mock(assert_all_called=True) as mock:
        mock.post("https://llm.local/v1/chat/completions").mock(side_effect=handler)
        async with httpx.AsyncClient() as client:
            res = await parser.parse(client, "3.5版本维护通知", ref)

    assert res is not None
    assert res.version == "3.5"
    assert "response_format" in calls[0]
    assert "response_format" not in calls[1]


async def test_llm_parser_graceful_fallback_on_500_or_bad_json() -> None:
    parser = LLMParser(api_key="test-key", base_url="https://llm.local/v1", model="test-model")
    ref = datetime(2026, 11, 28, 20, 0, tzinfo=CN_TZ)

    with respx.mock() as mock:
        mock.post("https://llm.local/v1/chat/completions").mock(
            return_value=httpx.Response(500, text="Internal error")
        )
        async with httpx.AsyncClient() as client:
            assert await parser.parse(client, "维护公告", ref) is None

    with respx.mock() as mock:
        mock.post("https://llm.local/v1/chat/completions").mock(
            return_value=httpx.Response(
                200, json={"choices": [{"message": {"content": "not json"}}]}
            )
        )
        async with httpx.AsyncClient() as client:
            assert await parser.parse(client, "维护公告", ref) is None
