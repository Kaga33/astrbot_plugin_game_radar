from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Literal

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, StarTools

if __package__:
    from .src.llm_parser import LLMParser
    from .src.service import (
        DEFAULT_DATA_URL,
        RadarService,
        SubscriptionStore,
        format_codes_message,
        format_maintenance_message,
        format_overview_message,
        resolve_game_id,
    )
else:  # pragma: no cover - fallback when loaded directly as top-level module
    from src.llm_parser import LLMParser
    from src.service import (
        DEFAULT_DATA_URL,
        RadarService,
        SubscriptionStore,
        format_codes_message,
        format_maintenance_message,
        format_overview_message,
        resolve_game_id,
    )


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
    async def cmd_codes(self, event: AstrMessageEvent, game: str = "") -> Any:
        """查询游戏最新前瞻/活动兑换码"""
        try:
            gid = resolve_game_id(game)
        except ValueError as exc:
            yield event.plain_result(str(exc))
            return
        try:
            data, _ = await self.service.get_data()
            yield event.plain_result(format_codes_message(data, gid))
        except Exception as exc:
            logger.error("查询兑换码失败：%s", exc)
            yield event.plain_result(f"获取兑换码失败，请稍后重试：{exc}")

    @filter.command("维护")
    async def cmd_maintenance(self, event: AstrMessageEvent, game: str = "") -> Any:
        """查询游戏版本更新停服维护时间"""
        try:
            gid = resolve_game_id(game)
        except ValueError as exc:
            yield event.plain_result(str(exc))
            return
        try:
            data, _ = await self.service.get_data()
            yield event.plain_result(format_maintenance_message(data, gid))
        except Exception as exc:
            logger.error("查询维护信息失败：%s", exc)
            yield event.plain_result(f"获取维护信息失败，请稍后重试：{exc}")

    @filter.command_group("radar")
    def radar_group(self) -> None:
        """游戏前瞻兑换码与更新维护雷达"""

    @radar_group.command("status")
    async def radar_status(self, event: AstrMessageEvent, game: str = "") -> Any:
        """查看游戏综合雷达状态（维护 + 有效兑换码）"""
        try:
            gid = resolve_game_id(game)
        except ValueError as exc:
            yield event.plain_result(str(exc))
            return
        try:
            data, source = await self.service.get_data()
            yield event.plain_result(format_overview_message(data, gid, source_tag=source))
        except Exception as exc:
            logger.error("查询雷达状态失败：%s", exc)
            yield event.plain_result(f"获取雷达状态失败：{exc}")

    @radar_group.command("codes")
    async def radar_codes(self, event: AstrMessageEvent, game: str = "") -> Any:
        """查看有效兑换码"""
        async for res in self.cmd_codes(event, game):
            yield res

    @radar_group.command("maint")
    async def radar_maint(self, event: AstrMessageEvent, game: str = "") -> Any:
        """查看版本更新维护时间"""
        async for res in self.cmd_maintenance(event, game):
            yield res

    @radar_group.command("sub")
    async def radar_sub(self, event: AstrMessageEvent, game: str = "") -> Any:
        """为当前会话订阅雷达自动推送"""
        try:
            gid = resolve_game_id(game)
        except ValueError as exc:
            yield event.plain_result(str(exc))
            return
        targets = [gid] if gid else list(self.default_games)
        saved = self.subscriptions.subscribe(event.unified_msg_origin, targets)
        hint = ""
        if not self.enable_push:
            hint = (
                "\n提示：当前插件配置 enable_push=false，"
                "请在 AstrBot 插件设置中开启以启用定时推送。"
            )
        yield event.plain_result(f"已为当前会话订阅推送：{', '.join(saved)}{hint}")

    @radar_group.command("unsub")
    async def radar_unsub(self, event: AstrMessageEvent, game: str = "") -> Any:
        """取消当前会话的雷达自动推送订阅"""
        try:
            gid = resolve_game_id(game)
        except ValueError as exc:
            yield event.plain_result(str(exc))
            return
        remaining = self.subscriptions.unsubscribe(
            event.unified_msg_origin,
            [gid] if gid else None,
        )
        if remaining:
            yield event.plain_result(f"已取消订阅，当前仍保留：{', '.join(remaining)}")
        else:
            yield event.plain_result("已清空当前会话的雷达推送订阅。")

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
    async def radar_help(self, event: AstrMessageEvent) -> Any:
        """显示雷达插件指令帮助"""
        help_text = (
            "📡 游戏前瞻与维护雷达指令说明：\n"
            "• /兑换码 [鸣潮|绝区零] — 查询最新有效兑换码\n"
            "• /维护 [鸣潮|绝区零] — 查询版本更新停服维护时间\n"
            "• /radar status [游戏] — 查看维护与兑换码总览\n"
            "• /radar codes [游戏] — 同 /兑换码\n"
            "• /radar maint [游戏] — 同 /维护\n"
            "• /radar sub [游戏] — 为当前会话订阅新码/维护推送\n"
            "• /radar unsub [游戏] — 取消当前会话订阅\n"
            "• /radar refresh — 强制立即刷新数据（管理员）"
        )
        yield event.plain_result(help_text)

    @filter.llm_tool(name="query_game_radar")
    async def query_game_radar(
        self,
        event: AstrMessageEvent,
        game: str = "",
        topic: str = "all",
    ) -> str:
        """查询鸣潮、绝区零等游戏的前瞻/活动兑换码以及版本更新停服维护时间。

        Args:
            game(string): 游戏名称或代号（如 鸣潮/mc/wuthering_waves、绝区零/zzz），留空查全部。
            topic(string): 查询主题，可选 codes（兑换码）、maintenance（维护）、all（全部）。
        """
        try:
            gid = resolve_game_id(game)
        except ValueError as exc:
            return str(exc)

        try:
            data, source = await self.service.get_data()
        except Exception as exc:
            return f"获取游戏雷达数据失败：{exc}"

        normalized_topic = (topic or "all").strip().lower()
        if normalized_topic in {"codes", "code", "兑换码"}:
            return format_codes_message(data, gid)
        if normalized_topic in {"maintenance", "maint", "维护"}:
            return format_maintenance_message(data, gid)
        return format_overview_message(data, gid, source_tag=source)
