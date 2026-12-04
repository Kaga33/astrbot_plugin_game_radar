from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Any, Literal

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, StarTools

try:
    from astrbot.api.message_components import Node, Nodes, Plain
except ImportError:  # pragma: no cover - fallback when message_components is unavailable
    Node = None  # type: ignore[assignment]
    Nodes = None  # type: ignore[assignment]
    Plain = None  # type: ignore[assignment]

if __package__:
    from .src.llm_parser import LLMParser
    from .src.render_card import build_help_card_html, build_help_text, build_subs_card_html
    from .src.service import (
        DEFAULT_DATA_URL,
        RadarService,
        SubscriptionStore,
        build_codes_forward_bundle,
        count_active_codes,
        format_codes_message,
        format_games_message,
        format_llm_radar_result,
        format_maintenance_message,
        format_overview_message,
        format_overview_without_codes,
        format_servers_label,
        format_subscriptions_message,
        parse_game_and_server,
        parse_subscription_targets,
    )
else:  # pragma: no cover - fallback when loaded directly as top-level module
    from src.llm_parser import LLMParser
    from src.render_card import build_help_card_html, build_help_text, build_subs_card_html
    from src.service import (
        DEFAULT_DATA_URL,
        RadarService,
        SubscriptionStore,
        build_codes_forward_bundle,
        count_active_codes,
        format_codes_message,
        format_games_message,
        format_llm_radar_result,
        format_maintenance_message,
        format_overview_message,
        format_overview_without_codes,
        format_servers_label,
        format_subscriptions_message,
        parse_game_and_server,
        parse_subscription_targets,
    )

def _build_command_patterns(subcommand: str) -> tuple[re.Pattern[str], re.Pattern[str]]:
    escaped = re.escape(subcommand)
    boundary = r"(?:^|(?<=[\s\]】)）>:：/!！.]))(?:[/!！.]?\s*)?"
    primary = re.compile(rf"{boundary}radar\s+{escaped}\b\s*", re.IGNORECASE)
    fallback = re.compile(rf"{boundary}{escaped}\b\s*", re.IGNORECASE)
    return primary, fallback


_SUB_PATTERNS = _build_command_patterns("sub")
_UNSUB_PATTERNS = _build_command_patterns("unsub")
_SUBS_PATTERNS = _build_command_patterns("subs")
_HELP_PATTERNS = _build_command_patterns("help")
_RADAR_CMD_RE = re.compile(
    r"(?:^|(?<=[\s\]】)）>:：/!！.]))(?:[/!！.]?\s*)?radar\b\s*",
    re.IGNORECASE,
)
_LEADING_IDENTITY_TAG_RE = re.compile(r"^(?:\[[^\]]+\]\s*)+")
_ALL_RESET_TOKENS = {"", "all", "全部", "全服", "所有"}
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
_FORWARD_SUPPORTED_PLATFORMS: frozenset[str] = frozenset({"aiocqhttp"})
_DEFAULT_FORWARD_UIN = "10000"
_LLM_TOOL_FORWARD_THRESHOLD = 5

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


def _extract_command_tail(
    event: AstrMessageEvent,
    patterns: tuple[re.Pattern[str], re.Pattern[str]],
) -> str:
    raw = str(getattr(event, "message_str", "") or "").strip()
    if not raw:
        return ""
    for pattern in patterns:
        match = pattern.search(raw)
        if match is not None:
            return raw[match.end() :].strip()
    return raw


def _extract_radar_tail(event: AstrMessageEvent) -> str:
    raw = str(getattr(event, "message_str", "") or "").strip()
    if not raw:
        return ""
    stripped = _LEADING_IDENTITY_TAG_RE.sub("", raw).strip()
    target = stripped or raw
    match = _RADAR_CMD_RE.search(target)
    if match is not None:
        return target[match.end() :].strip()
    return target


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


def _get_platform_name(event: AstrMessageEvent) -> str:
    platform_name = ""
    get_platform = getattr(event, "get_platform_name", None)
    if callable(get_platform):
        platform_name = str(get_platform() or "").strip().lower()
    if not platform_name:
        meta = getattr(event, "platform_meta", None)
        platform_name = str(getattr(meta, "name", "") or "").strip().lower()
    return platform_name


def _supports_forward_message(event: AstrMessageEvent) -> bool:
    if Node is None or Nodes is None or Plain is None:
        return False
    if not callable(getattr(event, "chain_result", None)):
        return False
    return _get_platform_name(event) in _FORWARD_SUPPORTED_PLATFORMS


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


def _build_nodes_component(sections: list[tuple[str, str]], uin: str) -> Any:
    nodes = [
        Node(uin=uin, name=sender, content=[Plain(text)])
        for sender, text in sections
    ]
    return Nodes(nodes=nodes)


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

        raw_mode = str(self.config.get("fetch_mode", "auto")).strip().lower()
        fetch_mode: Literal["auto", "direct", "remote"] = "auto"
        if raw_mode == "direct":
            fetch_mode = "direct"
        elif raw_mode == "remote":
            fetch_mode = "remote"
        data_url = str(self.config.get("data_url", DEFAULT_DATA_URL)).strip() or DEFAULT_DATA_URL
        cache_ttl = _parse_int_config(self.config.get("cache_ttl_minutes", 15), 15, min_value=0)
        self.enable_push = bool(self.config.get("enable_push", False))
        self.push_interval_minutes = _parse_int_config(
            self.config.get("push_interval_minutes", 30), 30, min_value=5
        )

        raw_defaults = self.config.get("default_games", ["wuthering_waves", "zzz"])
        if isinstance(raw_defaults, list) and raw_defaults:
            self.default_games = [str(g).strip() for g in raw_defaults if str(g).strip()]
        else:
            self.default_games = ["wuthering_waves", "zzz"]

        raw_theme = str(self.config.get("card_theme", "dark")).strip().lower()
        self.card_theme = _CARD_THEME_TOKENS.get(raw_theme, "dark")

        llm_parser = self._build_llm_parser()
        bundled_latest = Path(__file__).resolve().parent / "data" / "latest.json"

        self.service = RadarService(
            data_dir=self.data_dir,
            fetch_mode=fetch_mode,
            data_url=data_url,
            cache_ttl_minutes=cache_ttl,
            llm_parser=llm_parser,
            bundled_latest_path=bundled_latest,
        )
        self.subscriptions = SubscriptionStore(self.data_dir)
        self._push_task: asyncio.Task[None] | None = None

        if self.enable_push:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                pass
            else:
                self._ensure_push_task()

    def _build_llm_parser(self) -> LLMParser | None:
        if not bool(self.config.get("enable_llm_fallback", False)):
            return None
        api_key = str(self.config.get("llm_api_key", "")).strip()
        base_url = str(self.config.get("llm_base_url", "")).strip()
        model = str(self.config.get("llm_model", "")).strip()
        if api_key and base_url and model:
            return LLMParser(api_key=api_key, base_url=base_url, model=model)
        logger.warning("已开启 enable_llm_fallback 但 LLM 配置不完整，将回退到纯正则模式")
        return None

    def _ensure_push_task(self) -> None:
        if self.enable_push and (self._push_task is None or self._push_task.done()):
            self._push_task = asyncio.create_task(self._push_loop())

    async def initialize(self) -> None:
        self._ensure_push_task()

    async def terminate(self) -> None:
        if self._push_task is not None and not self._push_task.done():
            self._push_task.cancel()
            try:
                await self._push_task
            except asyncio.CancelledError:
                pass
        self._push_task = None

    def _umo_supports_forward(self, umo: str) -> tuple[bool, str]:
        if Node is None or Nodes is None or Plain is None:
            return False, _DEFAULT_FORWARD_UIN
        meta = self.subscriptions.get_session_meta(umo)
        uin = _normalize_uin(meta.get("self_id", ""))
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

    async def _push_once(self) -> int:
        targets = self.subscriptions.list_targets()
        if not targets:
            return 0
        data, _ = await self.service.get_data(force_refresh=True)
        payloads = self.subscriptions.compute_push_payloads(data)
        sent = 0
        for umo, payload in payloads.items():
            try:
                supports_forward, uin = self._umo_supports_forward(umo)
                if payload.codes_nodes and supports_forward:
                    outside_text = (
                        f"{payload.maintenance_text}\n\n{payload.codes_intro}"
                        if payload.maintenance_text
                        else str(payload.codes_intro)
                    )
                    await self.context.send_message(umo, MessageChain().message(outside_text))
                    try:
                        nodes_comp = _build_nodes_component(payload.codes_nodes, uin)
                        await self.context.send_message(
                            umo, _build_forward_message_chain(nodes_comp)
                        )
                    except Exception as fwd_exc:
                        logger.warning(
                            "推送兑换码合并转发消息到 %s 失败，已降级为纯文本：%s",
                            umo,
                            fwd_exc,
                        )
                        fallback = payload.codes_plain_fallback or payload.plain_text
                        await self.context.send_message(umo, MessageChain().message(fallback))
                    sent += 1
                    continue

                await self.context.send_message(umo, MessageChain().message(payload.plain_text))
                sent += 1
            except Exception as exc:
                logger.warning("推送消息到 %s 失败：%s", umo, exc)
        return sent

    async def _push_loop(self) -> None:
        try:
            await asyncio.sleep(10)
            while True:
                try:
                    await self._push_once()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("定时雷达检查异常：%s", exc)
                await asyncio.sleep(self.push_interval_minutes * 60)
        except asyncio.CancelledError:
            logger.info("GameRadarPlugin 定时推送任务已停止")

    def _build_codes_results(
        self,
        event: AstrMessageEvent,
        data: Any,
        gid: str | None,
        srv: Any,
    ) -> list[Any]:
        if _supports_forward_message(event):
            bundle = build_codes_forward_bundle(data, gid, server=srv)
            if bundle is not None:
                try:
                    uin = _resolve_forward_uin(event)
                    nodes_comp = _build_nodes_component(bundle.nodes, uin)
                    forward_res = event.chain_result([nodes_comp])
                    return [event.plain_result(bundle.intro), forward_res]
                except Exception as exc:
                    logger.warning("构造兑换码合并转发消息失败，已降级为纯文本：%s", exc)
        return [event.plain_result(format_codes_message(data, gid, server=srv))]

    def _build_overview_results(
        self,
        event: AstrMessageEvent,
        data: Any,
        gid: str | None,
        srv: Any,
        *,
        source_tag: str = "",
    ) -> list[Any]:
        if _supports_forward_message(event):
            bundle = build_codes_forward_bundle(data, gid, server=srv)
            if bundle is not None:
                try:
                    uin = _resolve_forward_uin(event)
                    nodes_comp = _build_nodes_component(bundle.nodes, uin)
                    forward_res = event.chain_result([nodes_comp])
                    outside = format_overview_without_codes(
                        data,
                        gid,
                        source_tag=source_tag,
                        server=srv,
                        codes_intro=bundle.intro,
                    )
                    return [event.plain_result(outside), forward_res]
                except Exception as exc:
                    logger.warning("构造雷达总览合并转发消息失败，已降级为纯文本：%s", exc)
        return [
            event.plain_result(
                format_overview_message(data, gid, source_tag=source_tag, server=srv)
            )
        ]

    @filter.command("兑换码")
    async def cmd_codes(self, event: AstrMessageEvent, game: str = "", server: str = "") -> Any:
        """查询游戏最新前瞻/活动兑换码"""
        try:
            gid, srv = parse_game_and_server(f"{game} {server}".strip())
        except ValueError as exc:
            yield event.plain_result(str(exc))
            return
        try:
            data, _ = await self.service.get_data()
            for res in self._build_codes_results(event, data, gid, srv):
                yield res
        except Exception as exc:
            logger.error("查询兑换码失败：%s", exc)
            yield event.plain_result(f"获取兑换码失败，请稍后重试：{exc}")

    @filter.command("维护")
    async def cmd_maintenance(
        self, event: AstrMessageEvent, game: str = "", server: str = ""
    ) -> Any:
        """查询游戏版本更新停服维护时间"""
        try:
            gid, srv = parse_game_and_server(f"{game} {server}".strip())
        except ValueError as exc:
            yield event.plain_result(str(exc))
            return
        try:
            data, _ = await self.service.get_data()
            yield event.plain_result(format_maintenance_message(data, gid, server=srv))
        except Exception as exc:
            logger.error("查询维护信息失败：%s", exc)
            yield event.plain_result(f"获取维护信息失败，请稍后重试：{exc}")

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

        if subcmd == "status":
            async for res in self.radar_status(event, rest):
                yield res
            return
        if subcmd in {"codes", "code"}:
            async for res in self.radar_codes(event, rest):
                yield res
            return
        if subcmd in {"maint", "maintenance"}:
            async for res in self.radar_maint(event, rest):
                yield res
            return
        if subcmd == "sub":
            async for res in self.radar_sub(event):
                yield res
            return
        if subcmd == "unsub":
            async for res in self.radar_unsub(event):
                yield res
            return
        if subcmd == "subs":
            async for res in self.radar_subs(event, rest):
                yield res
            return
        if subcmd == "games":
            async for res in self.radar_games(event):
                yield res
            return
        if subcmd == "refresh":
            is_admin = getattr(event, "is_admin", None)
            if callable(is_admin) and not is_admin():
                yield event.plain_result("权限不足：仅管理员可执行 /radar refresh。")
                return
            async for res in self.radar_refresh(event):
                yield res
            return
        if subcmd == "help":
            async for res in self.radar_help(event, rest):
                yield res
            return

        try:
            parse_game_and_server(tail)
        except ValueError:
            yield event.plain_result(
                f"未识别的子命令或游戏：{tail}。"
                "发送 /radar help 查看指令，或 /radar games 查看支持的游戏。"
            )
            return

        async for res in self.radar_status(event, tail):
            yield res

    async def radar_status(
        self, event: AstrMessageEvent, game: str = "", server: str = ""
    ) -> Any:
        """查看游戏综合雷达状态（维护外显 + 有效兑换码合并转发）"""
        try:
            gid, srv = parse_game_and_server(f"{game} {server}".strip())
        except ValueError as exc:
            yield event.plain_result(str(exc))
            return
        try:
            data, source = await self.service.get_data()
            for res in self._build_overview_results(event, data, gid, srv, source_tag=source):
                yield res
        except Exception as exc:
            logger.error("查询雷达状态失败：%s", exc)
            yield event.plain_result(f"获取雷达状态失败：{exc}")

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

    async def radar_sub(self, event: AstrMessageEvent) -> Any:
        """为当前会话订阅雷达自动推送（支持多游戏与按区服批量订阅）"""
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
        summary = "、".join(f"{gid}({format_servers_label(srvs)})" for gid, srvs in saved.items())
        hint = ""
        if not self.enable_push:
            hint = (
                "\n提示：当前插件配置 enable_push=false，"
                "请在 AstrBot 插件设置中开启以启用定时推送。"
            )
        yield event.plain_result(f"已为当前会话订阅推送：{summary}{hint}")

    async def radar_unsub(self, event: AstrMessageEvent) -> Any:
        """取消当前会话的雷达自动推送订阅"""
        tail = _extract_command_tail(event, _UNSUB_PATTERNS)
        if tail.lower() in _ALL_RESET_TOKENS:
            self.subscriptions.unsubscribe_targets(event.unified_msg_origin, None)
            yield event.plain_result("已清空当前会话的雷达推送订阅。")
            return

        try:
            targets = parse_subscription_targets(tail)
        except ValueError as exc:
            yield event.plain_result(str(exc))
            return

        remaining = self.subscriptions.unsubscribe_targets(event.unified_msg_origin, targets)
        if remaining:
            summary = "、".join(
                f"{gid}({format_servers_label(srvs)})" for gid, srvs in remaining.items()
            )
            yield event.plain_result(f"已取消指定订阅，当前仍保留：{summary}")
        else:
            yield event.plain_result("已清空当前会话的雷达推送订阅。")

    async def _fetch_card_data(self) -> tuple[Any | None, str]:
        try:
            return await asyncio.wait_for(
                self.service.get_data(force_refresh=False),
                timeout=_CARD_DATA_TIMEOUT_SECONDS,
            )
        except Exception as exc:
            logger.warning("渲染卡片前获取游戏状态失败，状态将降级标记为未知：%s", exc)
            return None, "unavailable"

    async def _render_card_image(self, html_str: str, card_label: str) -> str:
        renderer = getattr(self, "html_render", None)
        if not callable(renderer):
            return ""
        try:
            return await renderer(html_str, {}, options=dict(_HELP_CARD_RENDER_OPTIONS))
        except Exception as exc:
            logger.warning("%s高清参数渲染失败，尝试兼容参数重试：%s", card_label, exc)
            try:
                return await renderer(html_str, {}, options=dict(_HELP_CARD_COMPAT_OPTIONS))
            except Exception as retry_exc:
                logger.warning("%s渲染失败，已自动降级为纯文本：%s", card_label, retry_exc)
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

    async def radar_games(self, event: AstrMessageEvent) -> Any:
        """查看当前支持的所有游戏、别名与区服"""
        yield event.plain_result(format_games_message())

    async def radar_refresh(self, event: AstrMessageEvent) -> Any:
        """强制刷新雷达数据（仅管理员）"""
        try:
            data, source = await self.service.get_data(force_refresh=True)
            for res in self._build_overview_results(event, data, None, None, source_tag=source):
                yield res
        except Exception as exc:
            logger.error("强制刷新雷达数据失败：%s", exc)
            yield event.plain_result(f"强制刷新失败：{exc}")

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
        胜利女神：妮姬、蔚蓝档案、明日方舟、明日方舟：终末地。

        Args:
            game(string): 游戏名称或代号（如 鸣潮/mc、绝区零/zzz、原神/ys、
                星铁/hsr、战双/pgr、妮姬/nikke、蔚蓝档案/ba、方舟/ak、终末地/endfield），
                留空查全部。
            topic(string): 查询主题，可选 codes（兑换码）、maintenance（维护）、all（全部）。
            server(string): 可选区服筛选，如 cn/国服、global/国际服，留空查全部区服。
        """
        try:
            gid, srv = parse_game_and_server(game, server)
        except ValueError as exc:
            return str(exc)

        try:
            data, source = await self.service.get_data()
        except Exception as exc:
            return f"获取游戏雷达数据失败：{exc}"

        normalized_topic = (topic or "all").strip().lower()
        if normalized_topic in {"maintenance", "maint", "维护"}:
            return format_maintenance_message(data, gid, server=srv)

        forwarded_codes = False
        if (
            count_active_codes(data, gid, server=srv) > _LLM_TOOL_FORWARD_THRESHOLD
            and _supports_forward_message(event)
        ):
            bundle = build_codes_forward_bundle(data, gid, server=srv)
            if bundle is not None:
                try:
                    uin = _resolve_forward_uin(event)
                    nodes_comp = _build_nodes_component(bundle.nodes, uin)
                    await self.context.send_message(
                        event.unified_msg_origin,
                        _build_forward_message_chain(nodes_comp),
                    )
                    forwarded_codes = True
                except Exception as exc:
                    logger.warning("LLM Tool 发送兑换码合并转发失败，已降级为精简文本：%s", exc)

        return format_llm_radar_result(
            data,
            gid,
            topic=normalized_topic,
            source_tag=source,
            server=srv,
            forwarded_codes=forwarded_codes,
        )
