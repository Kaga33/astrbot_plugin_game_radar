from __future__ import annotations

import base64
import json
import os
import re
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from .config import CN_TZ, get_llm_vision_model
from .extractors import parse_cn_datetime
from .http_client import format_http_error
from .logger import logger
from .models import OptionalCNDateTime, normalize_cn_datetime

_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)
_STRICT_CODE_RE = re.compile(r"^[A-Z0-9]{4,32}$")
_ALLOWED_IMAGE_MIMES = frozenset({"image/jpeg", "image/png", "image/webp"})
_DEFAULT_MAX_IMAGES = 3
_DEFAULT_MAX_IMAGE_BYTES = 10 * 1024 * 1024
_IMAGE_DOWNLOAD_TIMEOUT = 15.0
_VISION_API_TIMEOUT = 60.0
_DATE_ONLY_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_YEARLESS_MD_DT_RE = re.compile(
    r"(?<!\d)(?P<month>\d{1,2})\s*[/-]\s*(?P<day>\d{1,2})"
    r"(?:\s+(?P<hour>\d{1,2})\s*[:：]\s*(?P<minute>\d{2})(?:\s*[:：]\s*(?P<second>\d{2}))?)?"
)
_EXPLICIT_SECOND_RE = re.compile(r"\d{1,2}\s*[:：]\s*\d{2}\s*[:：]\s*\d{2}")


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

    @field_validator("codes", mode="before")
    @classmethod
    def _valid_codes(cls, raw: Any) -> list[LLMCodeItem]:
        # A missing list or one malformed entry must not discard maintenance details.
        result = []
        if isinstance(raw, list):
            for entry in raw:
                try:
                    result.append(LLMCodeItem.model_validate(entry))
                except ValidationError:
                    continue
        return result


def _extract_message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and isinstance(block.get("text"), str):
                parts.append(block["text"])
        return "\n".join(parts)
    return ""


def _should_rollover_explicit_year(dt: datetime, ref_cn: datetime) -> bool:
    """Only bump an explicit year by +1 for genuine year-end rollover (Nov/Dec -> Jan/Feb)."""
    return (
        dt.year == ref_cn.year
        and ref_cn.month in (11, 12)
        and dt.month in (1, 2)
        and dt < ref_cn
    )


def _resolve_vision_expire_at(raw_expire: Any, date_ref: datetime) -> datetime | None:
    """Parse and normalize VLM expire_at output into CN_TZ with cross-year handling."""
    if raw_expire is None:
        return None
    ref_cn = normalize_cn_datetime(date_ref)

    if isinstance(raw_expire, datetime):
        dt = normalize_cn_datetime(raw_expire)
        if _should_rollover_explicit_year(dt, ref_cn):
            try:
                return dt.replace(year=dt.year + 1)
            except ValueError:
                return dt
        return dt

    if not isinstance(raw_expire, str):
        return None
    cleaned = raw_expire.strip()
    if not cleaned or cleaned.lower() in {"null", "none", "n/a", "未知", "无"}:
        return None

    # 1. Standard ISO-8601 datetime or date
    iso_candidate = cleaned.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(iso_candidate)
    except ValueError:
        dt = None
    if dt is not None:
        if _DATE_ONLY_ISO_RE.fullmatch(cleaned):
            dt = dt.replace(hour=23, minute=59, second=59)
        dt = normalize_cn_datetime(dt)
        # Only correct year-end rollover (Nov/Dec post + same-year Jan/Feb expiry before ref)
        if _should_rollover_explicit_year(dt, ref_cn):
            try:
                dt = dt.replace(year=dt.year + 1)
            except ValueError:
                pass
        return dt

    # 2. Chinese datetime formats (YYYY年M月D日 / M月D日 HH:MM)
    parsed_cn = parse_cn_datetime(cleaned, ref_cn, default_end_of_day=True)
    if parsed_cn is not None:
        if (
            parsed_cn.hour == 23
            and parsed_cn.minute == 59
            and parsed_cn.second == 0
            and not _EXPLICIT_SECOND_RE.search(cleaned)
        ):
            parsed_cn = parsed_cn.replace(second=59)
        return parsed_cn

    # 3. Yearless M/D [HH:MM[:SS]] or M-D [HH:MM[:SS]] (e.g. "12/13 23:59", "01/03 23:59")
    if m := _YEARLESS_MD_DT_RE.search(cleaned):
        month = int(m.group("month"))
        day = int(m.group("day"))
        if m.group("hour") is None:
            hour, minute, second = 23, 59, 59
        else:
            hour = int(m.group("hour"))
            minute = int(m.group("minute"))
            raw_sec = m.group("second")
            if raw_sec is not None:
                second = int(raw_sec)
            elif hour == 23 and minute == 59:
                second = 59
            else:
                second = 0

        candidates: list[datetime] = []
        for yr in (ref_cn.year - 1, ref_cn.year, ref_cn.year + 1):
            try:
                if hour == 24 and minute == 0 and second == 0:
                    candidates.append(
                        datetime(yr, month, day, 0, 0, 0, tzinfo=CN_TZ) + timedelta(days=1)
                    )
                else:
                    candidates.append(datetime(yr, month, day, hour, minute, second, tzinfo=CN_TZ))
            except ValueError:
                continue
        if candidates:
            return min(candidates, key=lambda c: abs((c - ref_cn).total_seconds()))

    return None


async def _download_image_as_data_uri(
    client: httpx.AsyncClient,
    url: str,
    *,
    max_bytes: int = _DEFAULT_MAX_IMAGE_BYTES,
    timeout: float = _IMAGE_DOWNLOAD_TIMEOUT,
) -> str | None:
    """Download an HTTPS image locally with MIME and size guards, returning a base64 data URI."""
    try:
        # Only the mainland NTE publisher supplies approved long-image articles.
        parsed = httpx.URL(url.strip())
        if (
            parsed.scheme != "https" or parsed.host != "yh.wanmei.com"
            or parsed.userinfo or parsed.port is not None
        ):
            logger.debug("视觉解析跳过未经确认的图片来源")
            return None
        cleaned = str(parsed.copy_with(query=None, fragment=None))
        async with client.stream("GET", parsed, timeout=timeout, follow_redirects=False) as resp:
            if resp.status_code != 200:
                logger.debug("视觉解析下载图片失败（HTTP %d）：%s", resp.status_code, cleaned)
                return None
            raw_ct = resp.headers.get("content-type", "")
            mime = raw_ct.split(";", 1)[0].strip().lower()
            if mime not in _ALLOWED_IMAGE_MIMES:
                logger.debug("视觉解析跳过不支持的 Content-Type (%s)：%s", raw_ct, cleaned)
                return None

            content_length = resp.headers.get("content-length", "").strip()
            if content_length.isdigit() and int(content_length) > max_bytes:
                logger.debug(
                    "视觉解析跳过超大图片（Content-Length=%s > %d）：%s",
                    content_length,
                    max_bytes,
                    cleaned,
                )
                return None

            buf = bytearray()
            async for chunk in resp.aiter_bytes():
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    logger.debug("视觉解析跳过超限图片（>%d bytes）：%s", max_bytes, cleaned)
                    return None

            if not buf:
                return None
            b64 = base64.b64encode(bytes(buf)).decode("ascii")
            return f"data:{mime};base64,{b64}"
    except Exception as exc:
        logger.debug("视觉解析下载图片异常：%s", format_http_error(exc))
        return None


class LLMParser:
    """Optional OpenAI-compatible structured extraction helper (text + optional vision)."""

    def __init__(
        self,
        api_key: str,
        base_url: str,
        model: str = "",
        *,
        vision_model: str = "",
    ) -> None:
        self.api_key = api_key.strip()
        self.base_url = base_url.rstrip("/")
        self.model = model.strip()
        self.vision_model = vision_model.strip()

    @property
    def has_text_model(self) -> bool:
        return bool(self.api_key and self.base_url and self.model)

    @property
    def has_vision_model(self) -> bool:
        return bool(self.api_key and self.base_url and self.vision_model)

    @classmethod
    def from_env(cls) -> LLMParser | None:
        api_key = os.getenv("LLM_API_KEY", "").strip()
        base_url = os.getenv("LLM_BASE_URL", "").strip()
        model = os.getenv("LLM_MODEL", "").strip()
        vision_model = get_llm_vision_model()
        if not (api_key and base_url and (model or vision_model)):
            logger.info(
                "LLM 未配置（需要 LLM_API_KEY / LLM_BASE_URL 以及 LLM_MODEL 或 LLM_VISION_MODEL），"
                "使用纯正则模式"
            )
            return None
        if model and vision_model:
            logger.info("已启用 LLM 辅助解析（文本模型：%s，视觉模型：%s）", model, vision_model)
        elif model:
            logger.info("已启用 LLM 辅助解析（文本模型：%s，视觉解析未启用）", model)
        else:
            logger.info("已启用 LLM 视觉解析（视觉模型：%s，文本解析未启用）", vision_model)
        return cls(
            api_key=api_key,
            base_url=base_url,
            model=model,
            vision_model=vision_model,
        )

    async def parse(
        self,
        client: httpx.AsyncClient,
        text: str,
        ref: datetime,
    ) -> LLMAnnouncement | None:
        """Extract structured maintenance/code info from announcement text.

        Never raises; returns None on any API, network, or validation failure.
        """
        if not self.has_text_model or not text.strip():
            return None

        system_prompt = (
            "你是一个精准的游戏公告信息抽取助手。只根据用户提供的公告正文提取结构化 JSON，"
            "严禁编造正文里没有的信息，未提供兑换码时 codes 填 []，其余未知字段填 null。\n"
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
        payload: dict[str, Any] = {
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
            content = _extract_message_text(body["choices"][0]["message"]["content"])
            cleaned = _CODE_FENCE_RE.sub("", content.strip()).strip()
            raw_obj = json.loads(cleaned)
            parsed = LLMAnnouncement.model_validate(raw_obj)
        except Exception as exc:
            logger.warning("LLM 解析失败，已回退到纯正则模式：%s", format_http_error(exc))
            return None

        upper_source = text.upper()
        filtered_codes: list[LLMCodeItem] = []
        for item in parsed.codes:
            norm_code = item.code.strip().upper()
            if norm_code and re.search(
                rf"(?<![A-Z0-9]){re.escape(norm_code)}(?![A-Z0-9])", upper_source
            ):
                filtered_codes.append(
                    LLMCodeItem(
                        code=norm_code,
                        rewards=item.rewards,
                        expire_at=item.expire_at,
                    )
                )
        parsed.codes = filtered_codes
        return parsed

    async def parse_images(
        self,
        client: httpx.AsyncClient,
        image_urls: Sequence[str],
        ref: datetime,
        *,
        article_title: str = "",
        publish_date: datetime | None = None,
        max_images: int = _DEFAULT_MAX_IMAGES,
        max_image_bytes: int = _DEFAULT_MAX_IMAGE_BYTES,
    ) -> list[LLMCodeItem]:
        """Extract redeem codes from official infographic images via explicit vision_model.

        Strictly requires `vision_model` to be configured (never falls back to text `model`).
        Downloads images locally via httpx and sends them as base64 data URIs.
        Never raises; returns [] on any guard failure, network error, or invalid payload.
        """
        if not self.has_vision_model or not image_urls or max_images <= 0:
            return []

        date_ref = normalize_cn_datetime(publish_date or ref)
        data_uris: list[str] = []
        seen_urls: set[str] = set()
        for raw_url in image_urls:
            cleaned_url = raw_url.strip()
            if not cleaned_url or cleaned_url in seen_urls:
                continue
            seen_urls.add(cleaned_url)
            if len(data_uris) >= max_images:
                break
            data_uri = await _download_image_as_data_uri(
                client,
                cleaned_url,
                max_bytes=max_image_bytes,
            )
            if data_uri is not None:
                data_uris.append(data_uri)

        if not data_uris:
            return []

        system_prompt = (
            "你是一个严谨的游戏官方公告长图信息抽取助手。\n"
            "请仅从图片中真实清晰可见的「兑换码 / 礼包码 / 前瞻特别节目兑换码」板块提取信息，"
            "严禁编造、补猜或虚构图片中未出现的兑换码、奖励或日期；"
            '如果图片中没有兑换码，请返回 {"codes": []}。\n'
            f"文章发布参考日期（东八区 +08:00）：{date_ref.strftime('%Y-%m-%d')}"
            f"（当前参考时间：{ref.isoformat()}）。\n"
            "日期补全规则：\n"
            "1. 图片中若为无年份日期（如 12/13 23:59），"
            "请结合文章发布日期补全年份并转为东八区 ISO-8601"
            "（如 2026-12-09 发布 + 12/13 23:59 -> 2026-12-13T23:59:59+08:00）；\n"
            "2. 若跨年（如 2026-12-28 发布 + 01/03 23:59），年份应顺延至次年"
            "（2027-01-03T23:59:59+08:00）；\n"
            "3. 未标注有效期则 expire_at 填 null。\n"
            "输出必须是严格 JSON 对象：\n"
            '{"codes": [{"code": "大写字母数字兑换码", '
            '"rewards": "中文奖励明细（用顿号分隔）或 null", '
            '"expire_at": "ISO-8601 (+08:00) 或 null"}]}'
        )
        user_text = (
            f"请识别以下官方公告长图中的兑换码、单码中文奖励明细与有效期。"
            f"{f'公告标题：{article_title}' if article_title else ''}"
        )
        user_content: list[dict[str, Any]] = [
            {"type": "text", "text": user_text},
            *(
                {"type": "image_url", "image_url": {"url": uri}}
                for uri in data_uris
            ),
        ]

        endpoint = f"{self.base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        payload: dict[str, Any] = {
            "model": self.vision_model,
            "temperature": 0,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
        }

        try:
            resp = await client.post(
                endpoint, headers=headers, json=payload, timeout=_VISION_API_TIMEOUT
            )
            if resp.status_code == 400:
                payload.pop("response_format", None)
                resp = await client.post(
                    endpoint, headers=headers, json=payload, timeout=_VISION_API_TIMEOUT
                )
            resp.raise_for_status()
            body = resp.json()
            content = _extract_message_text(body["choices"][0]["message"]["content"])
            cleaned = _CODE_FENCE_RE.sub("", content.strip()).strip()
            raw_obj = json.loads(cleaned)
        except Exception as exc:
            logger.warning("视觉 LLM 长图解析失败，已安全降级：%s", format_http_error(exc))
            return []

        if not isinstance(raw_obj, dict):
            return []
        raw_codes = raw_obj.get("codes")
        if not isinstance(raw_codes, list):
            return []

        results: list[LLMCodeItem] = []
        seen_codes: set[str] = set()
        for entry in raw_codes:
            if not isinstance(entry, dict):
                continue
            raw_code = entry.get("code")
            if not isinstance(raw_code, str):
                continue
            norm_code = raw_code.strip().upper()
            if (
                not _STRICT_CODE_RE.fullmatch(norm_code)
                or not any("A" <= ch <= "Z" for ch in norm_code)
                or norm_code in seen_codes
            ):
                continue
            seen_codes.add(norm_code)

            raw_rewards = entry.get("rewards")
            rewards = (
                raw_rewards.strip()
                if isinstance(raw_rewards, str) and raw_rewards.strip()
                else None
            )
            expire_at = _resolve_vision_expire_at(entry.get("expire_at"), date_ref)
            results.append(
                LLMCodeItem(
                    code=norm_code,
                    rewards=rewards,
                    expire_at=expire_at,
                )
            )
        return results
