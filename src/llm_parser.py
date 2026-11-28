from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime

import httpx
from pydantic import BaseModel, ConfigDict, Field

from .models import OptionalCNDateTime

logger = logging.getLogger(__name__)

_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


class LLMCodeItem(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    code: str
    rewards: str | None = None
    expire_at: OptionalCNDateTime = None


class LLMAnnouncement(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    version: str | None = None
    start_time: OptionalCNDateTime = None
    end_time: OptionalCNDateTime = None
    duration_hours: float | None = None
    compensation: str | None = None
    codes: list[LLMCodeItem] = Field(default_factory=list)


class LLMParser:
    """Optional OpenAI-compatible structured extraction helper."""

    def __init__(self, api_key: str, base_url: str, model: str) -> None:
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.model = model

    @classmethod
    def from_env(cls) -> LLMParser | None:
        api_key = os.getenv("LLM_API_KEY", "").strip()
        base_url = os.getenv("LLM_BASE_URL", "").strip()
        model = os.getenv("LLM_MODEL", "").strip()
        if not (api_key and base_url and model):
            logger.info("LLM 未配置（需要 LLM_API_KEY / LLM_BASE_URL / LLM_MODEL），使用纯正则模式")
            return None
        logger.info("已启用 LLM 辅助解析（模型：%s）", model)
        return cls(api_key=api_key, base_url=base_url, model=model)

    async def parse(
        self,
        client: httpx.AsyncClient,
        text: str,
        ref: datetime,
    ) -> LLMAnnouncement | None:
        """Extract structured maintenance/code info from announcement text.

        Never raises; returns None on any API, network, or validation failure.
        """
        if not text.strip():
            return None

        system_prompt = (
            "你是一个精准的游戏公告信息抽取助手。只根据用户提供的公告正文提取结构化 JSON，"
            "严禁编造正文里没有的信息，未知字段一律填 null。\n"
            f"当前参考时间（东八区 +08:00）：{ref.isoformat()}\n"
            "输出必须是严格的 JSON 对象，格式如下：\n"
            "{\n"
            '  "version": "版本号如 2.4，没有填 null",\n'
            '  "start_time": "ISO-8601 (+08:00)，如 2026-12-04T06:00:00+08:00，没有填 null",\n'
            '  "end_time": "ISO-8601 带 +08:00 时区，没有填 null",\n'
            '  "duration_hours": 数字（预计维护小时数，如 5 或 5.0），没有填 null,\n'
            '  "compensation": "停服/更新补偿描述，没有填 null",\n'
            '  "codes": [{"code": "大写码", "rewards": "奖励或 null", '
            '"expire_at": "ISO-8601 +08:00 或 null"}]\n'
            "}"
        )
        truncated = text[:6000]
        endpoint = f"{self.base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        payload: dict = {
            "model": self.model,
            "temperature": 0,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": truncated},
            ],
        }

        try:
            resp = await client.post(endpoint, headers=headers, json=payload, timeout=30.0)
            if resp.status_code == 400:
                payload.pop("response_format", None)
                resp = await client.post(endpoint, headers=headers, json=payload, timeout=30.0)
            resp.raise_for_status()
            body = resp.json()
            content = body["choices"][0]["message"]["content"]
            cleaned = _CODE_FENCE_RE.sub("", content.strip()).strip()
            raw_obj = json.loads(cleaned)
            parsed = LLMAnnouncement.model_validate(raw_obj)
        except Exception as exc:
            logger.warning("LLM 解析失败，已回退到纯正则模式：%s", exc)
            return None

        upper_source = text.upper()
        filtered_codes: list[LLMCodeItem] = []
        for item in parsed.codes:
            norm_code = item.code.strip().upper()
            if norm_code and norm_code in upper_source:
                filtered_codes.append(
                    LLMCodeItem(
                        code=norm_code,
                        rewards=item.rewards,
                        expire_at=item.expire_at,
                    )
                )
        parsed.codes = filtered_codes
        return parsed
