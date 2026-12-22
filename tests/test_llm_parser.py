from __future__ import annotations

import json
from datetime import datetime

import httpx
import respx

from src.config import CN_TZ
from src.http_client import format_http_error
from src.llm_parser import LLMParser


def test_http_summary_omits_credentials_query_and_fragment() -> None:
    url = "https://alice:secret@example.com/news?private=123#hidden"
    req = httpx.Request("GET", url)
    error = httpx.HTTPStatusError("failed", request=req, response=httpx.Response(403))
    assert format_http_error(error) == "HTTP 403 Forbidden (https://example.com/news)"
    assert format_http_error(RuntimeError("failed\n" + url)) == "failed https://example.com/news"
    assert format_http_error(httpx.ReadTimeout("")) == "ReadTimeout"


async def test_null_or_invalid_codes_do_not_discard_maintenance():
    parser = LLMParser("key", "https://llm.local/v1", "model")
    ref = datetime(2026, 12, 20, tzinfo=CN_TZ)
    for codes in (None, [{"code": "TEST001", "expire_at": "bad"}, {"code": "TEST002"}]):
        data = {"start_time": ref.isoformat(), "codes": codes}
        reply = {"choices": [{"message": {"content": json.dumps(data)}}]}
        with respx.mock() as router:
            router.post("https://llm.local/v1/chat/completions").respond(200, json=reply)
            async with httpx.AsyncClient() as client:
                item = await parser.parse(client, "维护，TEST001 / TEST002", ref)
        assert item.start_time == ref
        assert [c.code for c in item.codes] == (["TEST002"] if codes else [])


async def test_vision_rejects_untrusted_origins_and_does_not_follow_redirects():
    calls = []

    def reject(request):
        calls.append(str(request.url))
        return httpx.Response(302, headers={"location": "https://example.org/image"})

    parser = LLMParser("key", "https://llm.local/v1", vision_model="test")
    urls = [
        "https://example.org/news.jpg", "https://yh.wanmei.com:8443/x",
        "https://test@yh.wanmei.com/x", "https://yh.wanmei.com/img.jpg",
    ]
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(reject), follow_redirects=True
    ) as client:
        assert await parser.parse_images(client, urls, datetime(2026, 12, 20, tzinfo=CN_TZ)) == []
    assert calls == [urls[-1]]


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


async def test_from_env_vision_model_switch_guards(monkeypatch) -> None:
    ref = datetime(2026, 12, 10, 12, 0, tzinfo=CN_TZ)

    # 1. Text-only config: vision_model empty -> parse_images must make ZERO HTTP calls
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.setenv("LLM_BASE_URL", "https://llm.local/v1")
    monkeypatch.setenv("LLM_MODEL", "gpt-4o-mini")
    monkeypatch.delenv("LLM_VISION_MODEL", raising=False)
    parser_text_only = LLMParser.from_env()
    assert parser_text_only is not None
    assert parser_text_only.has_text_model is True
    assert parser_text_only.has_vision_model is False

    with respx.mock(assert_all_called=True) as mock:
        async with httpx.AsyncClient() as client:
            assert (
                await parser_text_only.parse_images(
                    client, ["https://yh.wanmei.com/resources/jpg/20261209/a.jpg"], ref
                )
                == []
            )
        assert len(mock.calls) == 0

    # 2. Vision-only config (LLM_MODEL unset): has_vision_model=True, parse() returns None
    monkeypatch.delenv("LLM_MODEL", raising=False)
    monkeypatch.setenv("LLM_VISION_MODEL", "qwen-vl-max")
    parser_vision_only = LLMParser.from_env()
    assert parser_vision_only is not None
    assert parser_vision_only.has_text_model is False
    assert parser_vision_only.has_vision_model is True
    with respx.mock(assert_all_called=True) as mock:
        async with httpx.AsyncClient() as client:
            assert await parser_vision_only.parse(client, "维护公告", ref) is None
        assert len(mock.calls) == 0


async def test_parse_images_success_cross_year_and_validation() -> None:
    parser = LLMParser(
        api_key="test-key",
        base_url="https://llm.local/v1",
        model="text-only-model",
        vision_model="vision-model-v1",
    )
    ref = datetime(2026, 12, 10, 12, 0, tzinfo=CN_TZ)
    publish_date = datetime(2026, 12, 9, 0, 0, tzinfo=CN_TZ)
    img1 = "https://yh.wanmei.com/resources/jpg/20261209/img1.jpg"
    img2 = "https://yh.wanmei.com/resources/jpg/20261209/img2.png"

    captured_payloads: list[dict] = []

    def vlm_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_payloads.append(body)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "codes": [
                                        {
                                            "code": "CRAZYPUKALAND",
                                            "rewards": "环石×100、新锐猎人攻略×5",
                                            "expire_at": "12/13 23:59",
                                        },
                                        {
                                            "code": "RVRomance",
                                            "rewards": "环石×100、资深猎人攻略×5",
                                            "expire_at": "2026-12-13T23:59:59+08:00",
                                        },
                                        {
                                            "code": "FINALE1217",
                                            "rewards": "环石×100、特级猎人攻略×2",
                                            "expire_at": "not-a-valid-date",
                                        },
                                        # Invalid codes that must be rejected
                                        {"code": "BAD-CODE!", "rewards": "bad", "expire_at": None},
                                        {"code": "12345678", "rewards": "num", "expire_at": None},
                                        {"code": "ABC", "rewards": "short", "expire_at": None},
                                    ]
                                }
                            )
                        }
                    }
                ]
            },
        )

    with respx.mock(assert_all_called=True) as mock:
        mock.get(img1).mock(
            return_value=httpx.Response(
                200, content=b"\xff\xd8\xffjpegdata", headers={"content-type": "image/jpeg"}
            )
        )
        mock.get(img2).mock(
            return_value=httpx.Response(
                200,
                content=b"\x89PNGpngdata",
                headers={"content-type": "image/png; charset=binary"},
            )
        )
        mock.post("https://llm.local/v1/chat/completions").mock(side_effect=vlm_handler)

        async with httpx.AsyncClient() as client:
            items = await parser.parse_images(
                client,
                [img1, img2],
                ref,
                article_title="《异环》1.6版本前瞻特别节目 | 情报回顾",
                publish_date=publish_date,
            )

    assert len(captured_payloads) == 1
    assert captured_payloads[0]["model"] == "vision-model-v1"
    user_parts = captured_payloads[0]["messages"][1]["content"]
    img_data_uris = [p["image_url"]["url"] for p in user_parts if p["type"] == "image_url"]
    assert img_data_uris[0].startswith("data:image/jpeg;base64,")
    assert img_data_uris[1].startswith("data:image/png;base64,")

    by_code = {item.code: item for item in items}
    assert set(by_code) == {"CRAZYPUKALAND", "RVROMANCE", "FINALE1217"}
    assert by_code["CRAZYPUKALAND"].expire_at == datetime(2026, 12, 13, 23, 59, 59, tzinfo=CN_TZ)
    assert by_code["RVROMANCE"].expire_at == datetime(2026, 12, 13, 23, 59, 59, tzinfo=CN_TZ)
    assert by_code["FINALE1217"].expire_at is None

    # Cross-year resolution: Dec 28 publish + Jan 3 expiry (both yearless & mis-yeared ISO)
    dec_pub = datetime(2026, 12, 28, 0, 0, tzinfo=CN_TZ)
    with respx.mock(assert_all_called=True) as mock:
        mock.get(img1).mock(
            return_value=httpx.Response(
                200, content=b"webpdata", headers={"content-type": "image/webp"}
            )
        )
        mock.post("https://llm.local/v1/chat/completions").mock(
            return_value=httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "codes": [
                                            {
                                                "code": "NEWYEAR01",
                                                "rewards": "环石×100",
                                                "expire_at": "01/03 23:59",
                                            },
                                            {
                                                "code": "NEWYEAR02",
                                                "rewards": "环石×100",
                                                "expire_at": "2026-01-03T23:59:59+08:00",
                                            },
                                        ]
                                    }
                                )
                            }
                        }
                    ]
                },
            )
        )
        async with httpx.AsyncClient() as client:
            cross_items = await parser.parse_images(
                client, [img1], dec_pub, publish_date=dec_pub
            )

    cross_by_code = {item.code: item for item in cross_items}
    assert cross_by_code["NEWYEAR01"].expire_at == datetime(2027, 1, 3, 23, 59, 59, tzinfo=CN_TZ)
    assert cross_by_code["NEWYEAR02"].expire_at == datetime(2027, 1, 3, 23, 59, 59, tzinfo=CN_TZ)


async def test_parse_images_security_guards_and_error_fallback() -> None:
    parser = LLMParser(
        api_key="test-key",
        base_url="https://llm.local/v1",
        vision_model="vision-model-v1",
    )
    ref = datetime(2026, 12, 10, 12, 0, tzinfo=CN_TZ)
    bad_scheme = "http://yh.wanmei.com/insecure.jpg"
    bad_mime = "https://yh.wanmei.com/not_image.html"
    too_big = "https://yh.wanmei.com/huge.jpg"
    valid_img = "https://yh.wanmei.com/ok.jpg"

    # All candidate images fail guards -> LLM endpoint must NOT be called
    with respx.mock(assert_all_called=False) as mock:
        mock.get(bad_mime).mock(
            return_value=httpx.Response(
                200, text="<html></html>", headers={"content-type": "text/html"}
            )
        )
        mock.get(too_big).mock(
            return_value=httpx.Response(
                200, content=b"x" * 2048, headers={"content-type": "image/jpeg"}
            )
        )
        llm_route = mock.post("https://llm.local/v1/chat/completions").mock(
            return_value=httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})
        )
        async with httpx.AsyncClient() as client:
            res = await parser.parse_images(
                client, [bad_scheme, bad_mime, too_big], ref, max_image_bytes=1024
            )
    assert res == []
    assert llm_route.call_count == 0

    # Network error / HTTP 500 / bad JSON -> gracefully returns [] without raising
    with respx.mock() as mock:
        mock.get(valid_img).mock(
            return_value=httpx.Response(
                200, content=b"imgbytes", headers={"content-type": "image/jpeg"}
            )
        )
        mock.post("https://llm.local/v1/chat/completions").mock(
            return_value=httpx.Response(500, text="upstream error")
        )
        async with httpx.AsyncClient() as client:
            assert await parser.parse_images(client, [valid_img], ref) == []

    with respx.mock() as mock:
        mock.get(valid_img).mock(side_effect=httpx.ConnectTimeout("timeout"))
        async with httpx.AsyncClient() as client:
            assert await parser.parse_images(client, [valid_img], ref) == []


def test_resolve_vision_expire_at_explicit_iso_does_not_blindly_rollover() -> None:
    from src.llm_parser import _resolve_vision_expire_at

    # Mid-year publish + earlier explicit ISO date (>180d earlier) -> MUST NOT add +1 year
    aug_ref = datetime(2026, 8, 15, 0, 0, tzinfo=CN_TZ)
    assert _resolve_vision_expire_at("2026-01-01T23:59:59+08:00", aug_ref) == datetime(
        2026, 1, 1, 23, 59, 59, tzinfo=CN_TZ
    )

    # Dec publish + May explicit ISO date (>180d earlier, non-Jan/Feb) -> MUST NOT add +1 year
    dec_ref = datetime(2026, 12, 15, 0, 0, tzinfo=CN_TZ)
    assert _resolve_vision_expire_at("2026-05-01T23:59:59+08:00", dec_ref) == datetime(
        2026, 5, 1, 23, 59, 59, tzinfo=CN_TZ
    )

    # Prior explicit year -> MUST NOT add +1 year
    assert _resolve_vision_expire_at("2025-12-31T23:59:59+08:00", dec_ref) == datetime(
        2025, 12, 31, 23, 59, 59, tzinfo=CN_TZ
    )

    # Genuine year-end rollover (Dec publish + same-year Jan expiry) -> DOES roll over to 2027
    dec_late = datetime(2026, 12, 28, 0, 0, tzinfo=CN_TZ)
    assert _resolve_vision_expire_at("2026-01-03T23:59:59+08:00", dec_late) == datetime(
        2027, 1, 3, 23, 59, 59, tzinfo=CN_TZ
    )
    assert _resolve_vision_expire_at("01/03 23:59", dec_late) == datetime(
        2027, 1, 3, 23, 59, 59, tzinfo=CN_TZ
    )
