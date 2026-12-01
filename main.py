from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Any, Literal

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, StarTools

if __package__:
    from .src.llm_parser import LLMParser
    from .src.render_card import build_help_card_html, build_help_text
    from .src.service import (
        DEFAULT_DATA_URL,
        RadarService,
        SubscriptionStore,
        format_codes_message,
        format_games_message,
        format_maintenance_message,
        format_overview_message,
        format_servers_label,
        format_subscriptions_message,
        parse_game_and_server,
        parse_subscription_targets,
    )
else:  # pragma: no cover - fallback when loaded directly as top-level module
    from src.llm_parser import LLMParser
    from src.render_card import build_help_card_html, build_help_text
    from src.service import (
        DEFAULT_DATA_URL,
        RadarService,
        SubscriptionStore,
        format_codes_message,
        format_games_message,
        format_maintenance_message,
        format_overview_message,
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
_HELP_PATTERNS = _build_command_patterns("help")
_ALL_RESET_TOKENS = {"", "all", "全部", "全服", "所有"}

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


def _parse_int_config(raw: Any, default: int, *, min_value: int = 0) -> int:
    if raw is None or isinstance(raw, bool):
        return max(min_value, default)
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return max(min_value, default)
    return max(min_value, value)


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

    async def _push_once(self) -> int:
        targets = self.subscriptions.list_targets()
        if not targets:
            return 0
        data, _ = await self.service.get_data(force_refresh=True)
        notifications = self.subscriptions.compute_push_notifications(data)
        sent = 0
        for umo, text in notifications.items():
            try:
                await self.context.send_message(umo, MessageChain().message(text))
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
            yield event.plain_result(format_codes_message(data, gid, server=srv))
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

    @filter.command_group("radar")
    def radar_group(self) -> None:
        """游戏前瞻兑换码与更新维护雷达"""

    @radar_group.command("status")
    async def radar_status(
        self, event: AstrMessageEvent, game: str = "", server: str = ""
    ) -> Any:
        """查看游戏综合雷达状态（维护 + 有效兑换码）"""
        try:
            gid, srv = parse_game_and_server(f"{game} {server}".strip())
        except ValueError as exc:
            yield event.plain_result(str(exc))
            return
        try:
            data, source = await self.service.get_data()
            yield event.plain_result(
                format_overview_message(data, gid, source_tag=source, server=srv)
            )
        except Exception as exc:
            logger.error("查询雷达状态失败：%s", exc)
            yield event.plain_result(f"获取雷达状态失败：{exc}")

    @radar_group.command("codes")
    async def radar_codes(
        self, event: AstrMessageEvent, game: str = "", server: str = ""
    ) -> Any:
        """查看有效兑换码"""
        async for res in self.cmd_codes(event, game, server):
            yield res

    @radar_group.command("maint")
    async def radar_maint(
        self, event: AstrMessageEvent, game: str = "", server: str = ""
    ) -> Any:
        """查看版本更新维护时间"""
        async for res in self.cmd_maintenance(event, game, server):
            yield res

    @radar_group.command("sub")
    async def radar_sub(self, event: AstrMessageEvent) -> Any:
        """为当前会话订阅雷达自动推送（支持多游戏与按区服批量订阅）"""
        tail = _extract_command_tail(event, _SUB_PATTERNS)
        try:
            targets = parse_subscription_targets(tail, default_games=self.default_games)
        except ValueError as exc:
            yield event.plain_result(str(exc))
            return
        saved = self.subscriptions.subscribe_targets(event.unified_msg_origin, targets)
        summary = "、".join(f"{gid}({format_servers_label(srvs)})" for gid, srvs in saved.items())
        hint = ""
        if not self.enable_push:
            hint = (
                "\n提示：当前插件配置 enable_push=false，"
                "请在 AstrBot 插件设置中开启以启用定时推送。"
            )
        yield event.plain_result(f"已为当前会话订阅推送：{summary}{hint}")

    @radar_group.command("unsub")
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

    @radar_group.command("subs")
    async def radar_subs(self, event: AstrMessageEvent) -> Any:
        """查看当前会话已订阅的游戏与区服"""
        subs = self.subscriptions.get_subscription_details(event.unified_msg_origin)
        yield event.plain_result(
            format_subscriptions_message(subs, enable_push=self.enable_push)
        )

    @radar_group.command("games")
    async def radar_games(self, event: AstrMessageEvent) -> Any:
        """查看当前支持的所有游戏、别名与区服"""
        yield event.plain_result(format_games_message())

    @filter.permission_type(filter.PermissionType.ADMIN)
    @radar_group.command("refresh")
    async def radar_refresh(self, event: AstrMessageEvent) -> Any:
        """强制刷新雷达数据（仅管理员）"""
        try:
            data, source = await self.service.get_data(force_refresh=True)
            yield event.plain_result(format_overview_message(data, source_tag=source))
        except Exception as exc:
            logger.error("强制刷新雷达数据失败：%s", exc)
            yield event.plain_result(f"强制刷新失败：{exc}")

    @radar_group.command("help")
    async def radar_help(self, event: AstrMessageEvent, mode: str = "") -> Any:
        """显示雷达插件指令帮助（支持图文卡片及 /radar help text 纯文本降级）"""
        resolved_mode = (mode or _extract_command_tail(event, _HELP_PATTERNS)).strip().lower()
        if resolved_mode in {"text", "txt", "plain", "纯文本"}:
            yield event.plain_result(build_help_text())
            return

        html_str = build_help_card_html()
        renderer = getattr(self, "html_render", None)
        if callable(renderer):
            img_url = ""
            try:
                img_url = await renderer(html_str, {}, options=dict(_HELP_CARD_RENDER_OPTIONS))
            except Exception as exc:
                logger.warning("帮助卡片高清参数渲染失败，尝试兼容参数重试：%s", exc)
                try:
                    img_url = await renderer(html_str, {}, options=dict(_HELP_CARD_COMPAT_OPTIONS))
                except Exception as retry_exc:
                    logger.warning("帮助卡片渲染失败，已自动降级为纯文本：%s", retry_exc)
                    img_url = ""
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
        if normalized_topic in {"codes", "code", "兑换码"}:
            return format_codes_message(data, gid, server=srv)
        if normalized_topic in {"maintenance", "maint", "维护"}:
            return format_maintenance_message(data, gid, server=srv)
        return format_overview_message(data, gid, source_tag=source, server=srv)
