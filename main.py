from __future__ import annotations

import asyncio
import inspect
import re
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote, urlsplit

import httpx
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, StarTools

try:
    from astrbot.api.message_components import Image, Node, Nodes, Plain
except ImportError:  # pragma: no cover - fallback when message_components is unavailable
    Image = None  # type: ignore[assignment]
    Node = None  # type: ignore[assignment]
    Nodes = None  # type: ignore[assignment]
    Plain = None  # type: ignore[assignment]

if __package__:
    from .src import briefing, scheduler
    from .src.claims import ClaimStore
    from .src.config import now_cn
    from .src.flash_watch import FlashWatch
    from .src.http_client import format_http_error
    from .src.llm_parser import LLMParser
    from .src.regions import REGION_NAMES, excludes_region
    from .src.render_card import (
        build_codes_card_html,
        build_games_card_html,
        build_help_card_html,
        build_help_text,
        build_maintenance_card_html,
        build_subs_card_html,
        build_today_card_html,
        get_project_version,
    )
    from .src.service import (
        ALL_TARGET_TOKENS,
        DEFAULT_DATA_URL,
        PushPayload,
        RadarService,
        SubscriptionStore,
        build_codes_forward_bundle,
        collect_maintenance_by_game,
        count_active_codes,
        format_codes_message,
        format_games_message,
        format_llm_radar_result,
        format_maintenance_message,
        format_overview_message,
        format_subscriptions_message,
        parse_game_and_server,
        parse_subscription_targets,
        subscription_summary,
    )
else:  # pragma: no cover - fallback when loaded directly as top-level module
    from src import briefing, scheduler
    from src.claims import ClaimStore
    from src.config import now_cn
    from src.flash_watch import FlashWatch
    from src.http_client import format_http_error
    from src.llm_parser import LLMParser
    from src.regions import REGION_NAMES, excludes_region
    from src.render_card import (
        build_codes_card_html,
        build_games_card_html,
        build_help_card_html,
        build_help_text,
        build_maintenance_card_html,
        build_subs_card_html,
        build_today_card_html,
        get_project_version,
    )
    from src.service import (
        ALL_TARGET_TOKENS,
        DEFAULT_DATA_URL,
        PushPayload,
        RadarService,
        SubscriptionStore,
        build_codes_forward_bundle,
        collect_maintenance_by_game,
        count_active_codes,
        format_codes_message,
        format_games_message,
        format_llm_radar_result,
        format_maintenance_message,
        format_overview_message,
        format_subscriptions_message,
        parse_game_and_server,
        parse_subscription_targets,
        subscription_summary,
    )


class _SyncPending(RuntimeError):
    """The shared refresh is still running and no cached view is available."""


_SYNCING = "同步中，使用缓存"
_SYNC_NOTE = "后台正在同步，以下为缓存数据，已按当前时间检查有效期。"
_SYNC_WAIT = "后台正在同步数据，请稍后再查。"


class _DeliveryRefused(RuntimeError):
    """The platform explicitly rejected a message. Keep only the unsent suffix."""

    def __init__(self, payload: PushPayload | None):
        super().__init__("平台未接受消息")
        self.remaining = payload
        self.accepted = 0
        self.compact = False


class _DeliveryUncertain(RuntimeError):
    """The platform may already have the message. Do not retry on a timeout."""


def _onebot_outcome(error: Exception) -> Literal["refused", "uncertain"] | None:
    """Interpret the host's optional OneBot client without inspecting exception text."""
    try:
        from aiocqhttp.exceptions import ActionFailed, ApiNotAvailable, HttpFailed, NetworkError
    except ImportError:
        return None
    if isinstance(error, ActionFailed):
        result = getattr(error, "result", None)
        if isinstance(result, dict) and result.get("status") == "failed":
            return "refused"
        return "uncertain"
    if isinstance(error, (NetworkError, HttpFailed, ApiNotAvailable)):
        return "uncertain"
    return None


def _build_command_patterns(subcommand: str) -> tuple[re.Pattern[str], re.Pattern[str]]:
    escaped = re.escape(subcommand)
    boundary = r"(?:^|(?<=[\s\]】)）>:：/!！.]))(?:[/!！.]?\s*)?"
    primary = re.compile(rf"{boundary}radar\s+{escaped}\b\s*", re.IGNORECASE)
    fallback = re.compile(rf"{boundary}{escaped}\b\s*", re.IGNORECASE)
    return primary, fallback


_CODES_PATTERNS = _build_command_patterns("兑换码")
_MAINTENANCE_PATTERNS = _build_command_patterns("维护")
_SUB_PATTERNS = _build_command_patterns("sub")
_UNSUB_PATTERNS = _build_command_patterns("unsub")
_SUBS_PATTERNS = _build_command_patterns("subs")
_HELP_PATTERNS = _build_command_patterns("help")
_GAMES_PATTERNS = _build_command_patterns("games")
_RADAR_CMD_RE = re.compile(
    r"(?:^|(?<=[\s\]】)）>:：/!！.]))(?:[/!！.]?\s*)?radar\b\s*",
    re.IGNORECASE,
)
_LEADING_IDENTITY_TAG_RE = re.compile(r"^(?:(?:\[[^\]]+\]|【[^】]+】)\s*)+")
_CARD_TEXT_TOKENS = frozenset({"text", "txt", "plain", "纯文本"})
_CARD_THEME_TOKENS: dict[str, str] = {
    "dark": "dark",
    "night": "dark",
    "深色": "dark",
    "暗色": "dark",
    "夜间": "dark",
    "light": "light",
    "day": "light",
    "浅色": "light",
    "亮色": "light",
    "日间": "light",
    "auto": "auto",
    "自动": "auto",
}
_CARD_DATA_TIMEOUT_SECONDS = 6.0
_CARD_RENDER_TIMEOUT_SECONDS = 30.0
_SEND_TIMEOUT_SECONDS = 30.0
_FORWARD_SUPPORTED_PLATFORMS: frozenset[str] = frozenset({"aiocqhttp"})
_DEFAULT_FORWARD_UIN = "10000"
_LLM_TOOL_FORWARD_THRESHOLD = 5
_CODES_PER_FORWARD = 50
_BRIEF_COMMANDS = {
    "今日": "today", "today": "today", "临期": "expiry", "expiry": "expiry",
    "查码": "lookup", "lookup": "lookup", "维护历史": "history", "history": "history",
    "已领": "claim", "claim": "claim", "撤销": "undo", "undo": "undo",
    "已领列表": "claimed", "claimed": "claimed",
    "未领": "unclaimed", "unclaimed": "unclaimed",
}

_HELP_CARD_RENDER_OPTIONS: dict[str, Any] = {
    "type": "jpeg",
    "quality": 92,
    "full_page": True,
    "viewport_width": 860,
    "device_scale_factor_level": "ultra",
}
_HELP_CARD_COMPAT_OPTIONS: dict[str, Any] = {
    "type": "jpeg",
    "quality": 92,
    "full_page": True,
}


def _command_text(event: AstrMessageEvent) -> str:
    raw = str(getattr(event, "message_str", "") or "").strip()
    return _LEADING_IDENTITY_TAG_RE.sub("", raw).strip()


def _personal_expiry(topic: str, raw: str) -> tuple[str, str]:
    """Allow both word orders without interpreting literal claim codes as filters."""
    if topic not in {"expiry", "unclaimed"}:
        return topic, raw
    other = "expiry" if topic == "unclaimed" else "unclaimed"
    tokens = raw.split()
    for index, word in enumerate(tokens):
        if _BRIEF_COMMANDS.get(word.lower()) == other:
            tokens.pop(index)
            return "unclaimed_expiry", " ".join(tokens)
    return topic, raw


def _extract_command_tail(
    event: AstrMessageEvent,
    patterns: tuple[re.Pattern[str], re.Pattern[str]],
    *,
    fallback: str | None = None,
) -> str:
    raw = _command_text(event)
    for pattern in patterns:
        match = pattern.search(raw)
        if match is not None:
            return raw[match.end() :].strip() or fallback or ""
    return raw if fallback is None else fallback


def _extract_radar_tail(event: AstrMessageEvent) -> str:
    target = _command_text(event)
    match = _RADAR_CMD_RE.search(target)
    if match is not None:
        return target[match.end() :].strip()
    return target


def _config_text(raw: object, default: str = "") -> str:
    value = raw.strip() if isinstance(raw, str) else ""
    return value or default


def _config_enabled(raw: object) -> bool:
    return raw is True or raw == 1 or _config_text(raw).lower() in {"1", "true", "yes", "on"}


def _parse_int_config(raw: Any, default: int, *, min_value: int = 0) -> int:
    if raw is None or isinstance(raw, bool):
        return max(min_value, default)
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return max(min_value, default)
    return max(min_value, value)


def _parse_card_mode(raw: str, default_theme: str) -> tuple[bool, str]:
    """Parse optional card flags ('text', 'dark', 'light', 'auto') safely."""
    wants_text = False
    theme = default_theme
    for tok in raw.strip().split():
        lowered = tok.strip().lower()
        if lowered in _CARD_TEXT_TOKENS:
            wants_text = True
        elif lowered in _CARD_THEME_TOKENS:
            theme = _CARD_THEME_TOKENS[lowered]
    return wants_text, theme


def _split_query_and_card_flags(raw: str, default_theme: str) -> tuple[str, bool, str]:
    """Extract optional card flags from query tokens while keeping game/server tokens intact."""
    wants_text = False
    theme = default_theme
    kept: list[str] = []
    for tok in raw.strip().split():
        lowered = tok.strip().lower()
        if lowered in _CARD_TEXT_TOKENS:
            wants_text = True
        elif lowered in _CARD_THEME_TOKENS:
            theme = _CARD_THEME_TOKENS[lowered]
        else:
            kept.append(tok)
    return " ".join(kept), wants_text, theme


def _get_platform_name(event: AstrMessageEvent) -> str:
    platform_name = ""
    get_platform = getattr(event, "get_platform_name", None)
    if callable(get_platform):
        platform_name = str(get_platform() or "").strip().lower()
    if not platform_name:
        meta = getattr(event, "platform_meta", None)
        platform_name = str(getattr(meta, "name", "") or "").strip().lower()
    return platform_name


def _is_private_umo(umo: str) -> bool:
    lowered = (umo or "").strip().lower()
    if not lowered:
        return False
    parts = lowered.split(":")
    if len(parts) >= 2 and parts[1] in {"friendmessage", "private", "friend"}:
        return True
    return any(tok in lowered for tok in (":friendmessage:", ":private:", ":friend:"))


def _is_private_session(event: AstrMessageEvent) -> bool:
    is_private_fn = getattr(event, "is_private_chat", None)
    if callable(is_private_fn):
        try:
            if bool(is_private_fn()):
                return True
        except Exception:
            pass
    get_msg_type = getattr(event, "get_message_type", None)
    if callable(get_msg_type):
        try:
            mtype = str(get_msg_type() or "").strip().lower()
            if "friend" in mtype or "private" in mtype:
                return True
        except Exception:
            pass
    return _is_private_umo(str(getattr(event, "unified_msg_origin", "") or ""))


def _supports_forward_message(event: AstrMessageEvent) -> bool:
    if Node is None or Nodes is None or Plain is None:
        return False
    if not callable(getattr(event, "chain_result", None)):
        return False
    if _is_private_session(event):
        return False
    return _get_platform_name(event) in _FORWARD_SUPPORTED_PLATFORMS


async def _is_admin(event: AstrMessageEvent) -> bool:
    try:
        check = getattr(event, "is_admin", None)
        result = check() if callable(check) else False
        if inspect.isawaitable(result):
            result = await result
        return result is True
    except Exception as exc:
        logger.warning("无法确认管理员权限：%s", type(exc).__name__)
        return False


def _actor_id(event: AstrMessageEvent) -> str:
    """Never use a group ID, self_id or a display name as a user's identity."""
    try:
        getter = getattr(event, "get_sender_id", None)
        if callable(getter):
            return str(getter() or "").strip()
        sender = getattr(getattr(event, "message_obj", None), "sender", None)
        return str(getattr(sender, "user_id", "") or "").strip()
    except Exception:
        return ""


def _normalize_uin(raw: str) -> str:
    cleaned = raw.strip()
    if cleaned.isascii() and cleaned.isdigit() and int(cleaned) > 0:
        return cleaned
    return _DEFAULT_FORWARD_UIN


def _resolve_forward_uin(event: AstrMessageEvent) -> str:
    get_self_id = getattr(event, "get_self_id", None)
    if callable(get_self_id):
        return _normalize_uin(str(get_self_id() or ""))
    return _DEFAULT_FORWARD_UIN


def _build_image_component(img_ref: str) -> Any | None:
    if Image is None or not img_ref:
        return None
    cleaned = img_ref.strip()
    if cleaned.startswith(("http://", "https://")):
        from_url = getattr(Image, "fromURL", None)
        if callable(from_url):
            return from_url(cleaned)
    local_path = cleaned
    if cleaned.startswith("file://"):
        parts = urlsplit(cleaned)
        local_path = unquote(parts.path)
        if re.fullmatch(r"[A-Za-z]:", parts.netloc):
            local_path = parts.netloc + local_path
        elif parts.netloc and parts.netloc.lower() != "localhost":
            local_path = f"//{parts.netloc}{local_path}"
        elif re.match(r"^/[A-Za-z]:/", local_path):
            local_path = local_path[1:]
    from_fs = getattr(Image, "fromFileSystem", None)
    if callable(from_fs):
        return from_fs(local_path)
    try:
        return Image(file=cleaned)  # type: ignore[call-arg]
    except Exception:
        return None


def _build_image_message_chain(img_ref: str) -> MessageChain | None:
    comp = _build_image_component(img_ref)
    if comp is None:
        return None
    try:
        return MessageChain([comp])  # type: ignore[call-arg]
    except TypeError:
        chain = MessageChain()
        chain.chain.append(comp)
        return chain


def _code_batches(
    sections: list[tuple[str, str]],
) -> Iterator[tuple[int, list[tuple[str, str]]]]:
    """Keep the ranked order and never truncate codes to fit one OneBot message."""
    for offset in range(0, len(sections), _CODES_PER_FORWARD):
        yield offset, sections[offset : offset + _CODES_PER_FORWARD]


def _build_nodes_component(sections: list[tuple[str, str]], uin: str) -> Any:
    nodes = [
        Node(uin=uin, name=sender, content=[Plain(text)])
        for sender, text in sections
    ]
    return Nodes(nodes=nodes)


def _build_codes_nodes_component(
    pure_sections: list[tuple[str, str]],
    uin: str,
    *,
    overview_img_ref: str = "",
    overview_text_node: tuple[str, str] | None = None,
) -> tuple[Any, bool]:
    """Build Nodes with card image (or text fallback) first + pure codes as Node 2..N."""
    nodes: list[Any] = []
    used_image = False
    if overview_img_ref:
        img_comp = _build_image_component(overview_img_ref)
        if img_comp is not None:
            nodes.append(Node(uin=uin, name="有效兑换码总览", content=[img_comp]))
            used_image = True
    if not used_image and overview_text_node is not None:
        nodes.append(
            Node(uin=uin, name=overview_text_node[0], content=[Plain(overview_text_node[1])])
        )
    for sender, pure_code in pure_sections:
        nodes.append(Node(uin=uin, name=sender, content=[Plain(pure_code)]))
    return Nodes(nodes=nodes), used_image


def _build_forward_message_chain(nodes_component: Any) -> MessageChain:
    try:
        return MessageChain([nodes_component])  # type: ignore[call-arg]
    except TypeError:
        chain = MessageChain()
        chain.chain.append(nodes_component)
        return chain


class GameRadarPlugin(Star):
    """AstrBot plugin entry point for game-pulse-radar."""

    def __init__(self, context: Context, config: AstrBotConfig | None = None) -> None:
        super().__init__(context)
        self.config: Any = config if config is not None else {}
        self.data_dir = Path(StarTools.get_data_dir())
        self.data_dir.mkdir(parents=True, exist_ok=True)

        raw_mode = _config_text(self.config.get("fetch_mode"), "auto").lower()
        fetch_mode: Literal["auto", "direct", "remote"] = "auto"
        if raw_mode == "direct":
            fetch_mode = "direct"
        elif raw_mode == "remote":
            fetch_mode = "remote"
        data_url = _config_text(self.config.get("data_url"), DEFAULT_DATA_URL)
        cache_ttl = _parse_int_config(self.config.get("cache_ttl_minutes", 15), 15, min_value=0)
        self.enable_push = _config_enabled(self.config.get("enable_push"))
        self.group_admin_only = _config_enabled(self.config.get("group_admin_only"))
        self._clear_requests: dict[str, tuple[str, float, dict]] = {}
        self.push_interval_minutes = _parse_int_config(
            self.config.get("push_interval_minutes", 30), 30, min_value=5
        )

        raw_defaults = self.config.get("default_games")
        self.default_games = [
            game.strip()
            for game in (raw_defaults if isinstance(raw_defaults, list) else [])
            if isinstance(game, str) and game.strip().lower() not in ALL_TARGET_TOKENS
        ]
        if not self.default_games:
            self.default_games = ["wuthering_waves", "zzz"]

        raw_theme = _config_text(self.config.get("card_theme"), "dark").lower()
        self.card_theme = _CARD_THEME_TOKENS.get(raw_theme, "dark")

        llm_parser = self._build_llm_parser()
        bundled_latest = Path(__file__).resolve().parent / "data" / "latest.json"

        self.service = RadarService(
            data_dir=self.data_dir,
            fetch_mode=fetch_mode,
            data_url=data_url,
            cache_ttl_minutes=cache_ttl,
            enable_delay_fallback=_config_enabled(self.config.get("enable_delay_fallback")),
            llm_parser=llm_parser,
            bundled_latest_path=bundled_latest,
        )
        self.subscriptions = SubscriptionStore(self.data_dir, clock=lambda: now_cn())
        if self.enable_push and self.service.fetch_mode != "remote":
            if _config_enabled(self.config.get("enable_ak_watch")):
                self.service.watch = FlashWatch(
                    self.data_dir / "ak_watch.json", subscribed=self._watch_needed,
                )
            if _config_enabled(self.config.get("enable_ak_global_watch")):
                self.service.global_watch = FlashWatch(
                    self.data_dir / "ak_global_watch.json", server="global",
                    subscribed=lambda: self._watch_needed("global"),
                )
        self.claims = ClaimStore(self.data_dir)
        self._push_task: asyncio.Task[None] | None = None
        self._sync_task: asyncio.Task[tuple[Any, str]] | None = None
        self._sync_started = 0.0
        self._sync_forced = False
        self._push_lifecycle_lock = asyncio.Lock()
        self._superseded = False
        self._predecessor = self._registered_predecessor()

        if self.enable_push and self._predecessor is None:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                pass
            else:
                self._ensure_push_task()

    def _build_llm_parser(self) -> LLMParser | None:
        if not _config_enabled(self.config.get("enable_llm_fallback")):
            return None
        api_key = _config_text(self.config.get("llm_api_key"))
        base_url = _config_text(self.config.get("llm_base_url"))
        model = _config_text(self.config.get("llm_model"))
        vision_model = _config_text(self.config.get("llm_vision_model"))
        if api_key and base_url and (model or vision_model):
            return LLMParser(
                api_key=api_key,
                base_url=base_url,
                model=model,
                vision_model=vision_model,
            )
        logger.warning("已开启 enable_llm_fallback 但 LLM 配置不完整，将回退到纯正则模式")
        return None

    def _registered_predecessor(self) -> GameRadarPlugin | None:
        # AstrBot 3.5.20 can construct a replacement from the cached module
        # without terminating the previous instance. The host updates star_cls
        # immediately after this constructor returns.
        lookup = getattr(self.context, "get_registered_star", None)
        if not callable(lookup):
            return None
        metadata = lookup("astrbot_plugin_game_radar")
        old = getattr(metadata, "star_cls", None)
        if (
            type(old) is type(self) and old is not self and old.context is self.context
            and old.data_dir == self.data_dir
            and (
                old._predecessor is not None
                or any(t and not t.done() for t in (old._push_task, old._sync_task))
            )
        ):
            return old
        return None

    def _ensure_push_task(self) -> None:
        if self._superseded or self._predecessor is not None:
            return
        if self.enable_push and (self._push_task is None or self._push_task.done()):
            self._push_task = asyncio.create_task(self._push_loop())

    async def _stop_predecessor(self) -> None:
        old = self._predecessor
        if old is None:
            return
        if any(
            t and not t.done()
            and (t.get_loop() is not asyncio.get_running_loop() or t is asyncio.current_task())
            for t in (old._push_task, old._sync_task)
        ):
            logger.warning("无法安全接管旧任务，已暂停新推送，请完整重启 AstrBot")
            return
        old._superseded = True
        await old.terminate()
        if old._predecessor is None:
            # Cancellation may have just saved the unsent tail of a batch.
            self.subscriptions = SubscriptionStore(self.data_dir, clock=lambda: now_cn())
            self._predecessor = None

    async def initialize(self) -> None:
        async with self._push_lifecycle_lock:
            await self._stop_predecessor()
            self._ensure_push_task()

    async def terminate(self) -> None:
        async with self._push_lifecycle_lock:
            await self._stop_predecessor()
            for task in (self._push_task, self._sync_task):
                if task is not None and not task.done():
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
            self._push_task = self._sync_task = None

    def _umo_supports_forward(self, umo: str) -> tuple[bool, str]:
        if Node is None or Nodes is None or Plain is None:
            return False, _DEFAULT_FORWARD_UIN
        meta = self.subscriptions.get_session_meta(umo)
        uin = _normalize_uin(meta.get("self_id", ""))
        if _is_private_umo(umo):
            return False, uin
        plat = meta.get("platform", "").strip().lower()
        if plat:
            return plat in _FORWARD_SUPPORTED_PLATFORMS, uin

        prefix = umo.split(":", 1)[0].strip().lower()
        if prefix in _FORWARD_SUPPORTED_PLATFORMS:
            return True, uin

        pm = getattr(self.context, "platform_manager", None)
        get_insts = getattr(pm, "get_insts", None)
        if callable(get_insts):
            try:
                for inst in get_insts() or ():
                    meta_fn = getattr(inst, "meta", None)
                    pmeta = meta_fn() if callable(meta_fn) else None
                    pid = str(getattr(pmeta, "id", "") or "").strip().lower()
                    pname = str(getattr(pmeta, "name", "") or "").strip().lower()
                    if pid == prefix and pname in _FORWARD_SUPPORTED_PLATFORMS:
                        return True, uin
            except Exception:
                pass
        return False, uin

    async def _send_checked(
        self, umo: str, chain: MessageChain, push: PushPayload | None = None
    ) -> bool:
        # A refusal needs fallback, a revoked item needs a new, narrower payload.
        if push is not None and not self.subscriptions.push_still_wanted(umo, push):
            return False
        # AstrBot's bool indicates a matching platform. The OneBot driver can
        # raise before that bool is returned. Some other adapters return None.
        try:
            async with asyncio.timeout(_SEND_TIMEOUT_SECONDS):
                accepted = await self.context.send_message(umo, chain)
        except asyncio.CancelledError as exc:
            # A cancelled platform future must not stop the entire background loop.
            if asyncio.current_task().cancelling():
                raise
            raise _DeliveryUncertain("平台取消了投递，结果未知") from exc
        except (TimeoutError, httpx.TransportError, ConnectionError) as exc:
            raise _DeliveryUncertain("平台投递结果未知") from exc
        except Exception as exc:
            outcome = _onebot_outcome(exc)
            if outcome == "refused":
                raise _DeliveryRefused(push) from exc
            if outcome == "uncertain":
                raise _DeliveryUncertain("OneBot 投递结果未知") from exc
            raise
        if accepted is False:
            raise _DeliveryRefused(push)
        return True

    async def _send_code_batches(
        self,
        umo: str,
        uin: str,
        sections: list[tuple[str, str]],
        image: str,
        overview: tuple[str, str] | None,
        job: scheduler.Job | None = None,
    ) -> tuple[int, bool, bool]:
        """Return accepted count, text fallback use, and external overview delivery."""

        push = job.payload if job else None
        mixed = False
        external_overview = False
        for offset, batch in _code_batches(sections):
            if job is not None:
                job.submitted = offset + len(batch)
            ambiguous = False
            card = image if offset == 0 else ""
            try:
                nodes, _ = _build_codes_nodes_component(
                    batch,
                    uin,
                    overview_img_ref=card,
                    overview_text_node=overview if offset == 0 else None,
                )
                chain = _build_forward_message_chain(nodes)
                if not await self._send_checked(umo, chain, push):
                    return offset, mixed, external_overview
                continue
            except _DeliveryUncertain:
                raise
            except Exception as exc:
                ambiguous = not isinstance(exc, _DeliveryRefused)
                logger.warning(
                    "从第 %d 条兑换码起的合并转发失败：%s", offset + 1, format_http_error(exc)
                )

            # Retry just this batch. The overview and earlier batches may already be visible.
            if card:
                try:
                    chain = _build_image_message_chain(card)
                    if chain is not None:
                        if not await self._send_checked(umo, chain, push):
                            return offset, mixed, external_overview
                        external_overview = True
                except _DeliveryUncertain:
                    raise
                except Exception as exc:
                    logger.warning("外发卡片失败，继续发送纯码：%s", format_http_error(exc))
                try:
                    nodes = _build_nodes_component(batch, uin)
                    chain = _build_forward_message_chain(nodes)
                    if not await self._send_checked(umo, chain, push):
                        return offset, mixed, external_overview
                    continue
                except _DeliveryUncertain:
                    raise
                except Exception as exc:
                    ambiguous |= not isinstance(exc, _DeliveryRefused)
                    logger.warning("纯码转发失败，降级纯文本：%s", format_http_error(exc))
            try:
                text = "\n".join(code for _, code in batch)
                if not await self._send_checked(umo, MessageChain().message(text), push):
                    return offset, mixed, external_overview
                mixed = True
            except _DeliveryUncertain:
                raise
            except Exception as exc:
                if push and not ambiguous and isinstance(exc, _DeliveryRefused):
                    exc.accepted = offset
                    exc.compact = external_overview or offset > 0
                    raise
                if job is not None:
                    # submitted is relative to the original keys. Don't trim the
                    # accepted prefix a second time before preserving later batches.
                    raise _DeliveryUncertain("纯文本投递结果未知") from exc
                logger.warning(
                    "仅发送了前 %d 个兑换码，纯文本投递失败：%s", offset, format_http_error(exc)
                )
                return offset, mixed, external_overview
        return len(sections), mixed, external_overview

    async def _prepare_push_card(
        self, umo: str, queued: PushPayload, topic: Literal["codes", "maintenance"],
        **card_options: Any,
    ) -> tuple[PushPayload | None, str]:
        """A render may await a remote service. Discard a stale image before any delivery."""
        data = card_options["radar_data"]
        rendered = card_options.pop("rendered", {})
        payload = self.subscriptions.remaining_push(umo, data, queued)
        while payload is not None:
            codes = topic == "codes"
            if not (payload.codes_by_game if codes else payload.maintenance_by_game):
                break
            if not callable(getattr(self, "html_render", None)):
                return payload, ""
            image = ""
            try:
                if codes:
                    html = build_codes_card_html(
                        codes_by_game=payload.codes_by_game,
                        title_override="新增有效兑换码速报",
                        is_delta=True,
                        **card_options,
                    )
                else:
                    html = build_maintenance_card_html(
                        maint_by_game=payload.maintenance_by_game,
                        title_override="游戏雷达维护更新播报",
                        **card_options,
                    )
                # Share only identical public cards within this run. No personal data in HTML.
                reuse = self._umo_supports_forward(umo)[0]
                if html in rendered and (reuse or not rendered[html]):
                    image = rendered[html]
                else:
                    image = await self._render_card_image(
                        html, "兑换码推送卡片" if codes else "维护推送卡片"
                    )
                    # A stalled renderer should cost at most one wait per identical
                    # card in this run. Local private images may be deleted on send.
                    if (reuse or not image) and len(rendered) < 32:
                        rendered[html] = image
            except Exception as exc:
                logger.warning("推送卡片生成失败：%s", format_http_error(exc))
            remaining = self.subscriptions.remaining_push(umo, data, payload)
            if remaining is payload:
                return payload, image
            # Each retry has strictly fewer items, even if new subscriptions were added.
            payload = remaining
        return None, ""

    async def _push_maintenance(self, job: scheduler.Job, **card_options: Any) -> bool:
        umo = job.umo
        payload, image = await self._prepare_push_card(
            umo, job.payload, "maintenance", **card_options
        )
        if payload is None:
            return False
        job.submitted = len(job.keys)
        if image:
            try:
                chain = _build_image_message_chain(image)
                if chain is not None:
                    return await self._send_checked(umo, chain, payload)
            except _DeliveryUncertain:
                raise
            except Exception as exc:
                logger.warning("维护卡片推送失败，改发纯文本：%s", format_http_error(exc))
                data = card_options["radar_data"]
                payload = self.subscriptions.remaining_push(umo, data, payload)
        if not payload or not payload.maintenance_text:
            return False
        text = MessageChain().message(payload.maintenance_text)
        return await self._send_checked(umo, text, payload)

    async def _push_codes(self, job: scheduler.Job, **card_options: Any) -> bool:
        umo, queued, compact = job.umo, job.payload, job.compact
        data = card_options["radar_data"]
        if compact:
            payload = self.subscriptions.remaining_push(umo, data, queued)
            image = ""
        else:
            payload, image = await self._prepare_push_card(umo, queued, "codes", **card_options)
        if payload is None:
            return False

        supports_forward, uin = self._umo_supports_forward(umo)
        if supports_forward and payload.codes_nodes:
            intro = payload.codes_intro or "🎁 新增有效兑换码推送"
            try:
                if not (job.attempt or job.intro_sent or compact):
                    job.submitted = 0
                    job.intro_sent = await self._send_checked(
                        umo, MessageChain().message(intro), payload,
                    )
            except _DeliveryUncertain:
                raise
            except Exception as exc:
                logger.warning("摘要发送失败，继续发送兑换码：%s", format_http_error(exc))
            if not self.subscriptions.push_still_wanted(umo, payload):
                job.submitted = None
                payload, image = await self._prepare_push_card(
                    umo, payload, "codes", **card_options
                )

            sent = 0
            overview_sent = compact
            while payload is not None and payload.codes_nodes:
                if job.payload is not payload:
                    job.payload = payload
                    job.keys = scheduler.payload_keys(payload, "codes")
                try:
                    accepted, _, external = await self._send_code_batches(
                        umo, uin, payload.codes_nodes, image,
                        None if overview_sent else payload.codes_overview_node, job,
                    )
                except _DeliveryRefused as exc:
                    job.keys = scheduler.payload_keys(payload, "codes")[exc.accepted:]
                    exc.remaining = self.subscriptions.remaining_push(
                        umo, data, payload, sent_codes=exc.accepted,
                    )
                    if exc.remaining is None and not self.subscriptions.preferences(umo).is_quiet(
                        now_cn()
                    ):
                        return sent + exc.accepted > 0
                    exc.compact |= overview_sent
                    raise
                sent += accepted
                overview_sent = overview_sent or external or accepted > 0
                if accepted == len(payload.codes_nodes):
                    return True
                job.keys = scheduler.payload_keys(payload, "codes")[accepted:]
                job.compact = overview_sent
                if self.subscriptions.preferences(umo).is_quiet(now_cn()):
                    return False
                if self.subscriptions.push_still_wanted(umo, payload):
                    raise RuntimeError(f"平台仅接受了前 {sent} 个兑换码")
                # Never replay an accepted batch or reuse the now obsolete overview.
                payload = self.subscriptions.remaining_push(
                    umo, data, payload, sent_codes=accepted, rank_offset=sent
                )
                image = ""
            return sent > 0

        job.submitted = len(job.keys)
        image_accepted = compact
        if image:
            try:
                chain = _build_image_message_chain(image)
                if chain is not None:
                    image_accepted = await self._send_checked(umo, chain, payload)
                    job.compact = image_accepted
                    payload = self.subscriptions.remaining_push(umo, data, payload)
                    if not payload or not payload.codes_pure_text:
                        return False
                    text = MessageChain().message(payload.codes_pure_text)
                    return await self._send_checked(umo, text, payload)
            except _DeliveryUncertain:
                raise
            except Exception as exc:
                logger.warning("兑换码图文推送失败，改发纯文本：%s", format_http_error(exc))
                payload = self.subscriptions.remaining_push(umo, data, payload)
        if not payload or not payload.codes_plain_fallback:
            return False
        # A private chat may have received the image while rejecting the copyable text.
        text = payload.codes_pure_text if compact else payload.codes_plain_fallback
        try:
            return await self._send_checked(umo, MessageChain().message(text), payload)
        except _DeliveryRefused as exc:
            exc.compact = image_accepted
            raise

    def _watch_needed(self, server: Literal["cn", "global"] = "cn") -> bool:
        watch = self.service.watch if server == "cn" else self.service.global_watch
        return bool(
            self.enable_push and watch and self.service.fetch_mode != "remote"
            and any(
                server in subs.get("arknights", ())
                and self.subscriptions.preferences(umo).wants("maintenance")
                for umo, subs in self.subscriptions.targets.items()
            )
        )

    async def _push_once(self, *, refresh: bool = True) -> int:
        if not self.subscriptions.list_targets():
            return 0
        if self._watch_needed():
            await self.service.watch.check(now_cn())
        if refresh:
            data, source = await self._read_radar(force_refresh=True, interactive=False)
        else:
            local = await self.service.local_data()
            if local is None:
                return 0
            data, source = local
        if self._watch_needed("global"):
            watch = self.service.global_watch
            if watch.due(now_cn()):
                await watch.check(now_cn())
                data = watch.overlay(
                    data, now_cn(), withdrawals=self.service.snapshot.maintenance_history.withdrawn,
                )
        if not self.subscriptions.list_targets():
            # The last user may have unsubscribed while the refresh was in flight.
            return 0
        jobs = scheduler.plan(self.subscriptions, data, now_cn())
        card_options = {
            "radar_data": data, "data_source": source, "rendered": {},
            "checked_at": self.service.get_last_checked_at(), "theme": self.card_theme,
        }
        sent: set[str] = set()
        failed: set[str] = set()
        for index, job in enumerate(jobs):
            umo = job.umo
            current = self.subscriptions.preferences(umo)
            if not job.wanted(current) or scheduler.hold_if_quiet(
                self.subscriptions, job, now_cn()
            ):
                continue
            try:
                if job.topic == "maintenance":
                    delivered = await self._push_maintenance(job, **card_options)
                elif job.topic == "codes":
                    delivered = await self._push_codes(job, **card_options)
                else:
                    # Rebuild from the remaining subscriptions, not the original scope.
                    if not self.subscriptions.initialized:
                        continue
                    text = scheduler.current_text(job, self.subscriptions, data, now_cn())
                    if not text:
                        continue
                    job.submitted = len(job.keys)
                    delivered = await self._send_checked(umo, MessageChain().message(text))
            except asyncio.CancelledError:
                scheduler.preserve_unsent(self.subscriptions, jobs[index:], now_cn())
                raise
            except _DeliveryRefused as exc:
                failed.add(umo)
                scheduler.finish(
                    self.subscriptions, job, now_cn(), refused=True, remaining=exc.remaining,
                    compact=exc.compact,
                )
            except Exception as exc:
                failed.add(umo)
                # Zero means only the separate group intro went to the host.
                if job.submitted is not None and job.submitted < len(job.keys):
                    scheduler.preserve_unsent(self.subscriptions, [job], now_cn())
                else:
                    scheduler.finish(self.subscriptions, job, now_cn(), uncertain=True)
                logger.warning("推送结果未知，不自动重发：%s", type(exc).__name__)
            else:
                if delivered:
                    sent.add(umo)
                    scheduler.finish(self.subscriptions, job, now_cn(), save=False)
                else:
                    scheduler.hold_if_quiet(self.subscriptions, job, now_cn())
        if sent:
            # Successful receipts are informational. Persist together so a large
            # broadcast does not rewrite the whole subscription file for every group.
            self.subscriptions.save_receipts()
        return len(sent - failed)

    async def _push_loop(self) -> None:
        try:
            await asyncio.sleep(10)
            next_refresh = 0.0
            while True:
                try:
                    if not self.subscriptions.targets:
                        next_refresh = 0.0
                    else:
                        refresh = time.monotonic() >= next_refresh
                        if refresh:
                            next_refresh = time.monotonic() + self.push_interval_minutes * 60
                        await self._push_once(refresh=refresh)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("定时雷达检查异常：%s", format_http_error(exc))
                await asyncio.sleep(60)
        except asyncio.CancelledError:
            logger.info("GameRadarPlugin 定时推送任务已停止")

    async def _build_codes_results(
        self,
        event: AstrMessageEvent,
        data: Any,
        gid: str | None,
        srv: Any,
        *,
        wants_text: bool = False,
        theme: str | None = None,
        data_source: str = "",
    ) -> list[Any]:
        bundle = build_codes_forward_bundle(data, gid, server=srv)
        note = _SYNC_NOTE + "\n" if data_source == _SYNCING else ""
        if bundle is None or wants_text:
            return [event.plain_result(note + format_codes_message(data, gid, server=srv))]

        img_url = ""
        if callable(getattr(self, "html_render", None)):
            codes_html = build_codes_card_html(
                radar_data=data,
                codes_by_game=bundle.codes_by_game,
                game_id=gid,
                server=srv,
                data_source=data_source,
                checked_at=self.service.get_last_checked_at(),
                theme=theme or self.card_theme,
            )
            img_url = await self._render_card_image(codes_html, "兑换码卡片")

        if _supports_forward_message(event):
            uin = _resolve_forward_uin(event)
            results = [event.plain_result(note + bundle.intro)]
            for offset, batch in _code_batches(bundle.pure_code_nodes):
                card = img_url if offset == 0 else ""
                try:
                    nodes, used_img = _build_codes_nodes_component(
                        batch,
                        uin,
                        overview_img_ref=card,
                        overview_text_node=(
                            bundle.text_overview_node if offset == 0 and not card else None
                        ),
                    )
                    forward = event.chain_result([nodes])
                    if card and not used_img:
                        results.append(event.image_result(card))
                    results.append(forward)
                    continue
                except Exception as exc:
                    logger.warning(
                        "构造第 %d 条起的兑换码合并消息失败：%s", offset + 1, format_http_error(exc)
                    )
                if card:
                    try:
                        results.append(event.image_result(card))
                    except Exception as exc:
                        logger.warning("外发卡片构造失败，继续发送纯码：%s", format_http_error(exc))
                    try:
                        results.append(event.chain_result([_build_nodes_component(batch, uin)]))
                        continue
                    except Exception as exc:
                        logger.warning("纯码转发构造失败：%s", format_http_error(exc))
                results.append(event.plain_result("\n".join(code for _, code in batch)))
            return results

        if img_url:
            return [event.image_result(img_url), event.plain_result(bundle.pure_codes_text)]
        return [event.plain_result(note + format_codes_message(data, gid, server=srv))]

    async def _build_maintenance_results(
        self,
        event: AstrMessageEvent,
        data: Any,
        gid: str | None,
        srv: Any,
        *,
        wants_text: bool = False,
        theme: str | None = None,
        data_source: str = "",
    ) -> list[Any]:
        note = _SYNC_NOTE + "\n" if data_source == _SYNCING else ""
        grouped = collect_maintenance_by_game(data, gid, server=srv)
        if not grouped or wants_text or not callable(getattr(self, "html_render", None)):
            return [event.plain_result(note + format_maintenance_message(data, gid, server=srv))]

        maint_html = build_maintenance_card_html(
            radar_data=data,
            maint_by_game=grouped,
            game_id=gid,
            server=srv,
            data_source=data_source,
            checked_at=self.service.get_last_checked_at(),
            theme=theme or self.card_theme,
        )
        img_url = await self._render_card_image(maint_html, "维护情报卡片")
        if img_url:
            return [event.image_result(img_url)]
        return [event.plain_result(note + format_maintenance_message(data, gid, server=srv))]

    async def _build_overview_results(
        self,
        event: AstrMessageEvent,
        data: Any,
        gid: str | None,
        srv: Any,
        *,
        source_tag: str = "",
        wants_text: bool = False,
        theme: str | None = None,
    ) -> list[Any]:
        if wants_text:
            return [
                event.plain_result(
                    format_overview_message(data, gid, source_tag=source_tag, server=srv)
                )
            ]

        maint_grouped = collect_maintenance_by_game(data, gid, server=srv)
        bundle = build_codes_forward_bundle(data, gid, server=srv)
        if not maint_grouped and bundle is None:
            return [
                event.plain_result(
                    format_overview_message(data, gid, source_tag=source_tag, server=srv)
                )
            ]

        results: list[Any] = []
        if maint_grouped:
            results.extend(
                await self._build_maintenance_results(
                    event,
                    data,
                    gid,
                    srv,
                    wants_text=False,
                    theme=theme,
                    data_source=source_tag,
                )
            )

        if bundle is not None:
            results.extend(
                await self._build_codes_results(
                    event,
                    data,
                    gid,
                    srv,
                    wants_text=False,
                    theme=theme,
                    data_source=source_tag,
                )
            )
        else:
            results.append(event.plain_result(format_codes_message(data, gid, server=srv)))
        return results

    @filter.command("兑换码")
    async def cmd_codes(
        self, event: AstrMessageEvent, game: str = "", server: str = "", mode: str = ""
    ) -> Any:
        """查询游戏最新前瞻/活动兑换码"""
        raw_query = _extract_command_tail(
            event, _CODES_PATTERNS, fallback=f"{game} {server} {mode}".strip()
        )
        cleaned_query, wants_text, theme = _split_query_and_card_flags(raw_query, self.card_theme)
        try:
            cleaned_query, page = briefing.split_page(cleaned_query)
            gid, srv = parse_game_and_server(cleaned_query)
        except ValueError as exc:
            yield event.plain_result(str(exc))
            return
        try:
            data, source = await self._read_radar()
            if page is not None:
                try:
                    data, label = briefing.page_data(data, gid, srv, page, codes=True)
                except ValueError as exc:
                    yield event.plain_result(str(exc))
                    return
                if label:
                    yield event.plain_result(label)
            for res in await self._build_codes_results(
                event,
                data,
                gid,
                srv,
                wants_text=wants_text,
                theme=theme,
                data_source=source,
            ):
                yield res
        except _SyncPending:
            yield event.plain_result(_SYNC_WAIT)
        except Exception as exc:
            logger.error("查询兑换码失败：%s", format_http_error(exc))
            yield event.plain_result("获取兑换码失败，请稍后重试。")

    @filter.command("维护")
    async def cmd_maintenance(
        self, event: AstrMessageEvent, game: str = "", server: str = "", mode: str = ""
    ) -> Any:
        """查询游戏版本更新停服维护时间"""
        raw_query = _extract_command_tail(
            event, _MAINTENANCE_PATTERNS, fallback=f"{game} {server} {mode}".strip()
        )
        cleaned_query, wants_text, theme = _split_query_and_card_flags(raw_query, self.card_theme)
        try:
            cleaned_query, page = briefing.split_page(cleaned_query)
            gid, srv = parse_game_and_server(cleaned_query)
        except ValueError as exc:
            yield event.plain_result(str(exc))
            return
        try:
            data, source = await self._read_radar()
            if page is not None:
                try:
                    data, label = briefing.page_data(data, gid, srv, page, codes=False)
                except ValueError as exc:
                    yield event.plain_result(str(exc))
                    return
                if label:
                    yield event.plain_result(label)
            for res in await self._build_maintenance_results(
                event,
                data,
                gid,
                srv,
                wants_text=wants_text,
                theme=theme,
                data_source=source,
            ):
                yield res
        except _SyncPending:
            yield event.plain_result(_SYNC_WAIT)
        except Exception as exc:
            logger.error("查询维护信息失败：%s", format_http_error(exc))
            yield event.plain_result("获取维护信息失败，请稍后重试。")

    @filter.command("radar")
    async def cmd_radar(self, event: AstrMessageEvent) -> Any:
        """游戏前瞻兑换码与更新维护雷达（支持子命令及 /radar <游戏> [区服] 快捷查询）"""
        tail = _extract_radar_tail(event)
        if not tail:
            async for res in self.radar_help(event):
                yield res
            return

        parts = tail.split(None, 1)
        subcmd = parts[0].lower()
        rest = parts[1].strip() if len(parts) > 1 else ""

        if self.subscriptions.read_error and subcmd in {
            "sub", "unsub", "subs", "推送设置", "settings",
        }:
            yield event.plain_result(self.subscriptions.read_error)
            return
        if subcmd in _BRIEF_COMMANDS:
            async for res in self.radar_briefing(event, _BRIEF_COMMANDS[subcmd], rest):
                yield res
            return
        if subcmd == "status":
            async for res in self.radar_status(event, rest):
                yield res
            return
        if subcmd in {"codes", "code", "兑换码"}:
            async for res in self.radar_codes(event, rest):
                yield res
            return
        if subcmd in {"maint", "maintenance", "维护"}:
            async for res in self.radar_maint(event, rest):
                yield res
            return
        if subcmd in {"sub", "unsub"}:
            handler = self.radar_sub if subcmd == "sub" else self.radar_unsub
            try:
                async for res in handler(event):
                    yield res
            except OSError:
                yield event.plain_result("订阅未更改，请检查插件数据目录是否可写。")
            return
        if subcmd == "subs":
            async for res in self.radar_subs(event, rest):
                yield res
            return
        if subcmd == "games":
            async for res in self.radar_games(event, rest):
                yield res
            return
        if subcmd in {"推送设置", "settings"}:
            umo = event.unified_msg_origin
            if rest and not await self._may_manage(event):
                yield event.plain_result("权限不足，仅管理员可更改群推送设置。")
                return
            try:
                prefs = self.subscriptions.configure(umo, rest, now_cn()) if rest else (
                    self.subscriptions.preferences(umo)
                )
                yield event.plain_result(prefs.text(self.enable_push))
            except ValueError as exc:
                yield event.plain_result(str(exc))
            except OSError:
                yield event.plain_result("推送设置未保存，请检查插件数据目录是否可写。")
            return
        if subcmd in {"doctor", "诊断"}:
            if not await _is_admin(event):
                yield event.plain_result("权限不足，仅管理员可执行 /radar doctor。")
                return
            tokens = rest.split(None, 1)
            if tokens and tokens[0].lower() in {"来源", "sources"}:
                try:
                    report = self.service.source_report(tokens[1] if len(tokens) > 1 else "")
                except ValueError:
                    report = "未识别的游戏。用法为 /radar doctor 来源 [游戏]。"
                yield event.plain_result(report)
                return
            if rest.lower() not in {"", "云端", "upstream"}:
                yield event.plain_result("用法为 /radar doctor [来源|云端]。")
                return
            upstream = await self.service.upstream_report() if rest else ""
            push = f"开启 · 每 {self.push_interval_minutes} 分钟" if self.enable_push else "关闭"
            watches = []
            if self._watch_needed():
                watches.append("国服闪断")
            if self._watch_needed("global"):
                watches.append("国际服短维护")
            watch = "、".join(watches) or "未启用或无对应维护订阅"
            lines = [
                f"雷达诊断 · v{get_project_version()} · 北京时间",
                f"推送 {push} · 方舟补查 {watch}",
                *self.service.diagnostics(upstream=upstream),
                self.subscriptions.delivery_summary(event.unified_msg_origin),
            ]
            if self._sync_task is not None and not self._sync_task.done():
                lines.append("后台同步进行中")
            yield event.plain_result("\n".join(lines))
            return
        if subcmd == "refresh":
            async for res in self.radar_refresh(event):
                yield res
            return
        if subcmd == "help":
            async for res in self.radar_help(event, rest):
                yield res
            return

        cleaned_tail, _, _ = _split_query_and_card_flags(tail, self.card_theme)
        try:
            parse_game_and_server(cleaned_tail)
        except ValueError:
            yield event.plain_result(
                f"未识别的子命令或游戏：{tail}。"
                "发送 /radar help 查看指令，或 /radar games 查看支持的游戏。"
            )
            return

        async for res in self.radar_status(event, tail):
            yield res

    def _sync_finished(self, task: asyncio.Task[tuple[Any, str]]) -> None:
        if self._sync_task is task:
            self._sync_task = None
        if not task.cancelled():
            # The caller may already have received the cached reply. Avoid
            # unhandled exception reports containing remote URLs or payloads.
            task.exception()

    async def _read_radar(
        self, *, force_refresh: bool = False, interactive: bool = True,
    ) -> tuple[Any, str]:
        """Share a refresh across commands and the scheduler, never its fallback reply."""
        while True:
            task = self._sync_task
            if task is None or task.done():
                self._sync_started = time.monotonic()
                self._sync_forced = force_refresh
                task = asyncio.create_task(self.service.get_data(force_refresh=force_refresh))
                self._sync_task = task
                task.add_done_callback(self._sync_finished)
            joined_regular = force_refresh and not self._sync_forced
            if interactive:
                # Later callers share the original deadline. A slow direct run
                # must be able to finish even when no one is still waiting.
                left = self._sync_started + _CARD_DATA_TIMEOUT_SECONDS - time.monotonic()
                await asyncio.wait({task}, timeout=max(0.0, left))
                if not task.done():
                    if not force_refresh and (cached := self.service.cached_view()) is not None:
                        return cached, _SYNCING
                    raise _SyncPending(_SYNC_WAIT)
            data, source = await asyncio.shield(task)
            if joined_regular and source == "cache":
                # A simultaneous cache hit must not swallow a scheduled refresh.
                continue
            return data, source

    async def _briefing_data(self) -> tuple[Any, str]:
        try:
            return await self._read_radar()
        except _SyncPending:
            raise
        except Exception as exc:
            # Validation / HTTP errors may include response bodies. Only show input errors.
            raise RuntimeError("同步失败") from exc

    def _claim_owner(self, event: AstrMessageEvent) -> str:
        account = event.unified_msg_origin.split(":", 1)[0]
        # AstrBot 3.x may put the adapter type, shared by multiple bot
        # instances, at the start of the UMO. Prefer the stable instance ID.
        get_id = getattr(event, "get_platform_id", None)
        if callable(get_id):
            account = str(get_id() or account).strip()
        return self.claims.owner(_get_platform_name(event) or account, account, _actor_id(event))

    def _record_claim(self, data: Any, owner: str, code: str, *, undo: bool) -> str:
        now = now_cn()
        candidates = [
            c for c in briefing.code_matches(data, code)
            if (self.claims.has(owner, c) if undo else briefing.active(c, now))
        ]
        if not candidates:
            if data._snapshot_notice and not code.isascii():
                return f"{data._snapshot_notice}。本次未修改个人标记。"
            if data._code_gaps:
                return f"{data.code_notice()}未找到匹配记录，本次未修改个人标记。"
            return "没有找到匹配的已领记录。" if undo else "没有匹配的有效兑换码，未做标记。"
        if len(candidates) != 1:
            names = "、".join(briefing.row_name(data, c) for c in candidates[:6])
            return f"匹配多条（{names}），请在码后指定游戏和区服，未做更改。"
        row = candidates[0]
        if not undo and any(
            gid == row.game_id and srv != row.server for gid, srv in data._code_gaps
        ):
            return f"{data.code_notice(row.game_id)}请在码后指定区服，未做标记。"
        result = self.claims.set(owner, row, now, undo=undo)
        return f"{briefing.row_name(data, row)} · {row.code} · {result}。"

    async def radar_briefing(self, event: AstrMessageEvent, topic: str, raw: str) -> Any:
        """今日摘要、临期、查码、维护历史与个人领取记录。"""
        try:
            topic, raw = _personal_expiry(topic, raw)
            if topic == "claim" and not raw:
                if not _is_private_session(event):
                    yield event.plain_result(
                        "标记请用 /radar 已领 兑换码。查看个人记录建议私聊发送 /radar 已领列表。"
                    )
                    return
                topic = "claimed"
            owner = ""
            if topic in {"claim", "undo", "claimed", "unclaimed", "unclaimed_expiry"}:
                owner = self._claim_owner(event)
            if topic == "claim" and raw == "清空 确认":
                self.claims.clear(owner)
                yield event.plain_result("已清空你在本平台的全部已领记录。")
                return
            if topic in {"lookup", "claim", "undo"}:
                code, gid, region = briefing.split_code(raw)
                data, source = await self._briefing_data()
                view = briefing.scoped_data(data, gid, region)
                if topic == "lookup":
                    previous = None
                    if view._snapshot_notice and not code.isascii():
                        full = self.service.previous_full()
                        if full:
                            previous = briefing.scoped_data(full, gid, region)
                    rules = None
                    if not briefing.code_matches(view, code):
                        rules = self.service.lookup_rules(code)
                    result = briefing.lookup(
                        view, code, now_cn(), previous=previous, rules=rules, region=region,
                    )
                    if source in {"stale", "bundled"}:
                        result += "\n当前使用离线快照，实际状态可能已变化。"
                else:
                    result = self._record_claim(view, owner, code, undo=topic == "undo")
                if source == _SYNCING:
                    result += "\n后台正在同步，本次按缓存记录核对。"
                yield event.plain_result(result)
                return

            query, wants_text, theme = _split_query_and_card_flags(raw, self.card_theme)
            query, page = briefing.split_page(query)
            days = 7
            if topic in {"expiry", "unclaimed_expiry"}:
                query, days = briefing.split_days(query)
            if topic == "today":
                query, category = briefing.split_today_filter(query)
                today_query = query
            all_games = query == "全部" or query.startswith("全部 ")
            if all_games:
                query = query[2:].strip()
            gid, region = parse_game_and_server(query)
            subs = self.subscriptions.get_subscription_details(event.unified_msg_origin)
            follow = bool(subs) and not all_games and topic != "history"
            follow = follow and (not gid or gid in subs)
            data, source = await self._briefing_data()
            now = now_cn()
            view = briefing.scoped_data(data, gid, region, subs if follow else None)
            scope = "当前订阅" if follow else "全部游戏"
            if gid:
                scope = view.games[gid].name if gid in view.games else gid
                if follow and not region:
                    scope = subscription_summary({gid: subs[gid]})
            if region:
                scope += " · " + REGION_NAMES[region]
            if source == _SYNCING:
                scope += " · " + _SYNCING
            elif source in {"stale", "bundled"}:
                scope += " · 离线快照"
            if not view.games:
                yield event.plain_result("所选范围暂无可用数据。用“全部”可查询订阅外的游戏。")
                return
            if topic == "history":
                history = briefing.maintenance_history(view, page or 1)
                if source == _SYNCING:
                    history = _SYNC_NOTE + "\n" + history
                yield event.plain_result(history)
                return
            if topic == "today":
                reply_mode = "text" if wants_text else (theme if theme != self.card_theme else "")
                report = briefing.today(
                    view, now, f"{scope} · {category}" if category else scope,
                    maintenance=category != "仅兑换码", codes=category != "仅维护",
                    page=page or 1, query=today_query, reply_mode=reply_mode,
                )
                if not wants_text and report.rows and callable(getattr(self, "html_render", None)):
                    html = build_today_card_html(
                        report, radar_data=view, now=now, data_source=source,
                        checked_at=self.service.get_last_checked_at(), theme=theme,
                    )
                    if image := await self._render_card_image(html, "今日雷达"):
                        yield event.image_result(image)
                        return
                yield event.plain_result(report.text(now))
                return
            if topic == "claimed":
                matches = self.claims.matching(
                    owner, (row for game in view.games.values() for row in game.codes),
                )
                result = briefing.claimed_page(view, matches, scope, now, page or 1)
                yield event.plain_result(result)
                return
            if topic == "unclaimed":
                rows = briefing.code_list(view, now)
                title = scope
            else:
                rows = briefing.expiring(view, now, days)
                title = f"未来 {days} 天到期 · {scope}"
            if topic in {"unclaimed", "unclaimed_expiry"}:
                title = f"个人未标记 · {title}"
                remaining = [c for c in rows if not self.claims.has(owner, c)]
                if rows and not remaining:
                    result = f"{title}\n当前快照中匹配的 {len(rows)} 条码都已标记。"
                    if notice := view.code_notice():
                        result += f"\n{notice}"
                    yield event.plain_result(result)
                    return
                rows = remaining
            details, pure = briefing.code_page(view, rows, title, page or 1)
            yield event.plain_result(details)
            if pure and not wants_text:
                yield event.plain_result(pure)
        except ValueError as exc:
            yield event.plain_result(str(exc))
        except _SyncPending:
            yield event.plain_result(_SYNC_WAIT)
        except Exception as exc:
            logger.warning("雷达摘要查询失败：%s", type(exc).__name__)
            yield event.plain_result("查询或保存失败，请稍后重试。")

    async def radar_status(
        self, event: AstrMessageEvent, game: str = "", server: str = ""
    ) -> Any:
        """查看游戏综合雷达状态（维护卡片 + 有效兑换码卡片/合并转发）"""
        raw_query = f"{game} {server}".strip()
        cleaned_query, wants_text, theme = _split_query_and_card_flags(raw_query, self.card_theme)
        try:
            gid, srv = parse_game_and_server(cleaned_query)
        except ValueError as exc:
            yield event.plain_result(str(exc))
            return
        try:
            data, source = await self._read_radar()
            for res in await self._build_overview_results(
                event,
                data,
                gid,
                srv,
                source_tag=source,
                wants_text=wants_text,
                theme=theme,
            ):
                yield res
        except _SyncPending:
            yield event.plain_result(_SYNC_WAIT)
        except Exception as exc:
            logger.error("查询雷达状态失败：%s", format_http_error(exc))
            yield event.plain_result("获取雷达状态失败，请稍后重试。")

    async def radar_codes(
        self, event: AstrMessageEvent, game: str = "", server: str = ""
    ) -> Any:
        """查看有效兑换码"""
        async for res in self.cmd_codes(event, game, server):
            yield res

    async def radar_maint(
        self, event: AstrMessageEvent, game: str = "", server: str = ""
    ) -> Any:
        """查看版本更新维护时间"""
        async for res in self.cmd_maintenance(event, game, server):
            yield res

    async def _may_manage(self, event: AstrMessageEvent) -> bool:
        return not self.group_admin_only or _is_private_session(event) or await _is_admin(event)

    async def radar_sub(self, event: AstrMessageEvent) -> Any:
        """为当前会话订阅雷达自动推送（支持多游戏与按区服批量订阅）"""
        if not await self._may_manage(event):
            yield event.plain_result("权限不足，仅管理员可更改群订阅。")
            return
        tail = _extract_command_tail(event, _SUB_PATTERNS)
        try:
            targets = parse_subscription_targets(tail, default_games=self.default_games)
        except ValueError as exc:
            yield event.plain_result(str(exc))
            return
        saved = self.subscriptions.subscribe_targets(
            event.unified_msg_origin,
            targets,
            platform_name=_get_platform_name(event),
            self_id=_resolve_forward_uin(event),
        )
        self._clear_requests.pop(event.unified_msg_origin, None)
        summary = subscription_summary(saved)
        hint = "\n后台定时推送已开启。"
        if not self.enable_push:
            hint = (
                "\n提示：当前插件配置 enable_push=false，"
                "请在 AstrBot 插件设置中开启以启用定时推送。"
            )
        if any("jp" in srvs and "global" in saved.get(gid, ()) for gid, srvs in targets.items()):
            hint += "\n原国际服订阅已含日服。仅收日服请先退订该游戏的国际服，再订阅日服。"
        yield event.plain_result(f"已为当前会话订阅推送：{summary}{hint}")

    async def radar_unsub(self, event: AstrMessageEvent) -> Any:
        """取消当前会话的雷达自动推送订阅"""
        if not await self._may_manage(event):
            yield event.plain_result("权限不足，仅管理员可更改群订阅。")
            return
        tail = _extract_command_tail(event, _UNSUB_PATTERNS)
        umo = event.unified_msg_origin
        current = self.subscriptions.get_subscription_details(umo)
        confirm = tail.lower() in {"确认", "confirm"}
        if tail.lower() in ALL_TARGET_TOKENS or confirm:
            if not current:
                yield event.plain_result("当前会话没有订阅，未做更改。")
                return
            if not _is_private_session(event):
                actor = _actor_id(event)
                if not actor:
                    yield event.plain_result("无法确认操作者身份，请按游戏逐项退订。")
                    return
                now = time.monotonic()
                self._clear_requests = {
                    k: v for k, v in self._clear_requests.items() if v[1] > now
                }
                if not confirm:
                    self._clear_requests[umo] = (actor, now + 60, current)
                    yield event.plain_result(
                        f"将清空本群订阅（{subscription_summary(current)}）。"
                        "请本人在 60 秒内发送 /radar unsub 确认。"
                    )
                    return
                pending = self._clear_requests.get(umo)
                if not pending or pending[0] != actor or pending[2] != current:
                    yield event.plain_result("确认无效或过期，未更改。请重发 /radar unsub。")
                    return
                self._clear_requests.pop(umo, None)
            elif confirm:
                yield event.plain_result("私聊清空订阅请直接发送 /radar unsub。")
                return
            self.subscriptions.unsubscribe_targets(umo, None)
            yield event.plain_result("已清空当前会话的雷达推送订阅。")
            return

        try:
            targets = parse_subscription_targets(tail)
        except ValueError as exc:
            yield event.plain_result(str(exc))
            return

        if not any(
            excludes_region(region, removed)
            for gid, removed in targets.items()
            for region in current.get(gid, ())
        ):
            yield event.plain_result("当前会话没有匹配的独立订阅，未做更改。")
            return
        self._clear_requests.pop(umo, None)
        remaining = self.subscriptions.unsubscribe_targets(umo, targets)
        if remaining:
            summary = subscription_summary(remaining)
            yield event.plain_result(f"已取消指定订阅，当前仍保留：{summary}")
        else:
            yield event.plain_result("已清空当前会话的雷达推送订阅。")

    async def _fetch_card_data(self) -> tuple[Any | None, str]:
        try:
            return await self._read_radar()
        except _SyncPending:
            return None, "unavailable"
        except Exception as exc:
            logger.warning(
                "渲染卡片前获取游戏状态失败，状态将降级标记为未知：%s", format_http_error(exc)
            )
            return None, "unavailable"

    async def _render_card_image(self, html_str: str, card_label: str) -> str:
        renderer = getattr(self, "html_render", None)
        if not callable(renderer):
            return ""
        try:
            # Both rendering attempts share a single time budget.
            async with asyncio.timeout(_CARD_RENDER_TIMEOUT_SECONDS):
                try:
                    return await renderer(html_str, {}, options=dict(_HELP_CARD_RENDER_OPTIONS))
                except Exception as exc:
                    logger.warning(
                        "%s高清参数渲染失败，尝试兼容参数重试：%s",
                        card_label, format_http_error(exc),
                    )
                return await renderer(html_str, {}, options=dict(_HELP_CARD_COMPAT_OPTIONS))
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            logger.warning("%s渲染被取消，改用文本", card_label)
        except TimeoutError:
            logger.warning("%s渲染超时，改用文本", card_label)
        except Exception as exc:
            logger.warning("%s渲染失败，改用文本：%s", card_label, format_http_error(exc))
        return ""

    async def radar_subs(self, event: AstrMessageEvent, mode: str = "") -> Any:
        """查看当前会话已订阅的游戏与区服（支持状态卡片及 /radar subs text 纯文本降级）"""
        raw_mode = (mode or _extract_command_tail(event, _SUBS_PATTERNS)).strip()
        wants_text, theme = _parse_card_mode(raw_mode, self.card_theme)
        subs = self.subscriptions.get_subscription_details(event.unified_msg_origin)
        renderer = getattr(self, "html_render", None)
        if wants_text or not callable(renderer):
            yield event.plain_result(
                format_subscriptions_message(subs, enable_push=self.enable_push)
            )
            return

        radar_data, data_source = await self._fetch_card_data()
        checked_at = self.service.get_last_checked_at()
        html_str = build_subs_card_html(
            subs,
            radar_data=radar_data,
            data_source=data_source,
            checked_at=checked_at,
            enable_push=self.enable_push,
            push_interval_minutes=self.push_interval_minutes,
            theme=theme,
        )
        img_url = await self._render_card_image(html_str, "订阅卡片")
        if img_url:
            yield event.image_result(img_url)
            return

        yield event.plain_result(
            format_subscriptions_message(subs, enable_push=self.enable_push)
        )

    async def radar_games(self, event: AstrMessageEvent, mode: str = "") -> Any:
        """查看当前支持的所有游戏、别名与区服（支持卡片与 text 降级）"""
        raw_mode = (mode or _extract_command_tail(event, _GAMES_PATTERNS)).strip()
        wants_text, theme = _parse_card_mode(raw_mode, self.card_theme)
        renderer = getattr(self, "html_render", None)
        if wants_text or not callable(renderer):
            yield event.plain_result(format_games_message())
            return

        radar_data, data_source = await self._fetch_card_data()
        checked_at = self.service.get_last_checked_at()
        subs = self.subscriptions.get_subscription_details(event.unified_msg_origin)
        html_str = build_games_card_html(
            radar_data=radar_data,
            data_source=data_source,
            checked_at=checked_at,
            subscriptions=subs,
            theme=theme,
        )
        img_url = await self._render_card_image(html_str, "支持游戏清单卡片")
        if img_url:
            yield event.image_result(img_url)
            return
        yield event.plain_result(format_games_message())

    async def radar_refresh(self, event: AstrMessageEvent) -> Any:
        """强制刷新雷达数据（仅管理员）"""
        if not await _is_admin(event):
            yield event.plain_result("权限不足：仅管理员可执行 /radar refresh。")
            return
        try:
            data, source = await self._read_radar(force_refresh=True)
            for res in await self._build_overview_results(
                event, data, None, None, source_tag=source
            ):
                yield res
        except _SyncPending:
            yield event.plain_result(_SYNC_WAIT)
        except Exception as exc:
            logger.error("强制刷新雷达数据失败：%s", format_http_error(exc))
            yield event.plain_result("强制刷新失败，请稍后重试。")

    async def radar_help(self, event: AstrMessageEvent, mode: str = "") -> Any:
        """显示雷达插件指令帮助（支持图文卡片及 /radar help text 纯文本降级）"""
        raw_mode = (mode or _extract_command_tail(event, _HELP_PATTERNS)).strip()
        wants_text, theme = _parse_card_mode(raw_mode, self.card_theme)
        renderer = getattr(self, "html_render", None)
        if wants_text or not callable(renderer):
            yield event.plain_result(build_help_text())
            return

        radar_data, data_source = await self._fetch_card_data()
        checked_at = self.service.get_last_checked_at()
        subs = self.subscriptions.get_subscription_details(event.unified_msg_origin)
        html_str = build_help_card_html(
            radar_data=radar_data,
            data_source=data_source,
            checked_at=checked_at,
            subscriptions=subs,
            enable_push=self.enable_push,
            theme=theme,
        )
        img_url = await self._render_card_image(html_str, "帮助卡片")
        if img_url:
            yield event.image_result(img_url)
            return

        yield event.plain_result(build_help_text())

    @filter.llm_tool(name="query_game_radar")
    async def query_game_radar(
        self,
        event: AstrMessageEvent,
        game: str = "",
        topic: str = "all",
        server: str = "",
    ) -> str:
        """查询多款二次元游戏的前瞻/活动兑换码以及版本更新停服维护时间。

        支持游戏：鸣潮、绝区零、原神、崩坏：星穹铁道、战双帕弥什、
        胜利女神：妮姬、蔚蓝档案、明日方舟、明日方舟：终末地、异环。

        Args:
            game(string): 游戏名称或代号（如 鸣潮/mc、绝区零/zzz、原神/ys、
                星铁/hsr、战双/pgr、妮姬/nikke、蔚蓝档案/ba、方舟/ak、终末地/endfield、异环/nte），
                留空查全部。
            topic(string): 查询主题，可选 codes（兑换码）、maintenance（维护）、all（全部）。
            server(string): 可选区服筛选，如 cn/国服、global/国际服、jp/日服。留空查全部区服。
                指定日服等细分区服时只返回带明确标识的条目，不扩大到全部国际服。
        """
        try:
            gid, srv = parse_game_and_server(game, server)
        except ValueError as exc:
            return str(exc)

        try:
            data, source = await self._read_radar()
        except _SyncPending:
            return _SYNC_WAIT
        except Exception as exc:
            logger.error("游戏雷达工具获取数据失败：%s", format_http_error(exc))
            return "获取游戏雷达数据失败，请稍后重试。"

        normalized_topic = (topic or "all").strip().lower()
        if normalized_topic in {"maintenance", "maint", "维护"}:
            text = format_maintenance_message(data, gid, server=srv)
            return _SYNC_NOTE + "\n" + text if source == _SYNCING else text

        forwarded_codes = False
        mixed_delivery = False
        if (
            count_active_codes(data, gid, server=srv) > _LLM_TOOL_FORWARD_THRESHOLD
            and _supports_forward_message(event)
        ):
            bundle = build_codes_forward_bundle(data, gid, server=srv)
            if bundle is not None:
                try:
                    uin = _resolve_forward_uin(event)
                    img_url = ""
                    if callable(getattr(self, "html_render", None)):
                        codes_html = build_codes_card_html(
                            radar_data=data,
                            codes_by_game=bundle.codes_by_game,
                            game_id=gid,
                            server=srv,
                            data_source=source,
                            checked_at=self.service.get_last_checked_at(),
                            theme=self.card_theme,
                        )
                        img_url = await self._render_card_image(codes_html, "LLM 兑换码卡片")
                    accepted, mixed_delivery, _ = await self._send_code_batches(
                        event.unified_msg_origin,
                        uin,
                        bundle.pure_code_nodes,
                        img_url,
                        bundle.text_overview_node,
                    )
                    total = len(bundle.pure_code_nodes)
                    if 0 < accepted < total:
                        delivery_note = (
                            f"已向当前会话发送前 {accepted} 个兑换码，其余 {total - accepted} 个"
                            "未能发送。请提醒用户按游戏或区服重新查询，切勿重复已发兑换码。"
                        )
                        if normalized_topic in {"codes", "code", "兑换码"}:
                            return delivery_note
                        maintenance = format_maintenance_message(data, gid, server=srv)
                        return f"{maintenance}\n{delivery_note}"
                    forwarded_codes = accepted == total
                except _DeliveryUncertain:
                    return (
                        "平台未确认兑换码投递结果。请提醒用户先查看聊天记录，"
                        "如有缺失可按游戏或页码查询，请勿重复列出兑换码。"
                    )
                except Exception as exc:
                    logger.warning(
                        "LLM Tool 合并转发失败，已降级为精简文本：%s", format_http_error(exc)
                    )

        result = format_llm_radar_result(
            data,
            gid,
            topic=normalized_topic,
            source_tag=source,
            server=srv,
            forwarded_codes=forwarded_codes,
            mixed_delivery=mixed_delivery,
        )
        if source == _SYNCING and _SYNCING not in result:
            return _SYNC_NOTE + "\n" + result
        return result
