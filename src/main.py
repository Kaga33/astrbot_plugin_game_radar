from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from dotenv import load_dotenv

from .adapters import discover_adapters
from .adapters.base import BaseGameAdapter
from .card_renderer import export_card_artifact
from .config import LATEST_PATH, MANUAL_PATH, README_PATH, now_cn
from .http_client import build_client
from .llm_parser import LLMParser
from .logger import logger
from .merger import ScrapeResult, dump_json, load_history, load_manual, merge
from .models import RadarData, filter_legacy_compatible_data
from .render_card import (
    build_codes_card_html,
    build_games_card_html,
    build_help_card_html,
    build_help_text,
    build_maintenance_card_html,
    build_subs_card_html,
)
from .render_readme import has_radar_markers, render_dashboard, update_readme
from .service import (
    format_codes_message,
    format_games_message,
    format_maintenance_message,
    parse_game_and_server,
)


async def _run_adapter(adapter: BaseGameAdapter) -> tuple[str, ScrapeResult]:
    codes = None
    maintenance = None
    auth_scopes = None
    try:
        codes = await adapter.fetch_codes()
        auth_scopes = adapter.get_succeeded_authoritative_code_scopes()
    except Exception as exc:
        logger.warning("[%s] 抓取兑换码失败，将沿用历史数据：%s", adapter.game_id, exc)

    try:
        maintenance = await adapter.fetch_maintenance()
    except Exception as exc:
        logger.warning("[%s] 抓取维护公告失败，将沿用历史数据：%s", adapter.game_id, exc)

    return adapter.game_id, ScrapeResult(
        codes=codes,
        maintenance=maintenance,
        authoritative_code_scopes=auth_scopes,
    )


def _resolve_full_snapshot_path(latest_path: Path, full_out: Path | None = None) -> Path:
    if full_out is not None:
        return full_out
    return latest_path.with_name("latest_v2.json")


def _load_best_history(latest_path: Path, full_out: Path | None = None) -> RadarData | None:
    """Prefer full latest_v2.json snapshot as history baseline; fallback to legacy latest.json."""
    full_path = _resolve_full_snapshot_path(latest_path, full_out)
    if full_path != latest_path:
        v2_hist = load_history(full_path)
        if v2_hist is not None:
            return v2_hist
    return load_history(latest_path)


async def run_radar(
    *,
    dry_run: bool = False,
    only_game: str | None = None,
    readme_out: Path | None = None,
    no_readme: bool = False,
    output_path: Path | None = None,
    full_out: Path | None = None,
) -> int:
    load_dotenv()

    now = now_cn()
    all_adapters = discover_adapters()
    if only_game:
        selected_adapters = [a for a in all_adapters if a.game_id == only_game]
        if not selected_adapters:
            available = ", ".join(a.game_id for a in all_adapters)
            logger.error("未找到游戏适配器 %r（可用：%s）", only_game, available)
            return 2
    else:
        selected_adapters = all_adapters

    try:
        manual = load_manual(MANUAL_PATH)
    except ValueError as exc:
        logger.error("%s", exc)
        return 1

    latest_path = output_path if output_path is not None else LATEST_PATH
    full_path = _resolve_full_snapshot_path(latest_path, full_out)
    history = _load_best_history(latest_path, full_path)
    llm = LLMParser.from_env()

    scraped: dict[str, ScrapeResult] = {}
    async with build_client() as client:
        instances = [cls(client=client, llm=llm, now=now) for cls in selected_adapters]
        results = await asyncio.gather(*(_run_adapter(inst) for inst in instances))
        for gid, res in results:
            scraped[gid] = res

    merged = merge(
        history=history,
        scraped=scraped,
        manual=manual,
        adapters=all_adapters,
        now=now,
    )

    if dry_run:
        logger.info("dry-run 模式：跳过写入 latest.json / latest_v2.json 和看板 Markdown")
    else:
        v2_changed = dump_json(merged, full_path)
        legacy_merged = filter_legacy_compatible_data(merged)
        prev_legacy = load_history(latest_path)
        if prev_legacy is not None and legacy_merged.model_dump(
            exclude={"generated_at"}
        ) == prev_legacy.model_dump(exclude={"generated_at"}):
            legacy_merged = legacy_merged.model_copy(
                update={"generated_at": prev_legacy.generated_at}
            )
        json_changed = dump_json(legacy_merged, latest_path)
        if no_readme:
            readme_status = "已跳过（--no-readme）"
        elif readme_out is not None:
            dashboard = render_dashboard(merged)
            readme_changed = update_readme(
                readme_out, dashboard, standalone_if_missing_markers=True
            )
            readme_status = (
                f"已更新（{readme_out}）" if readme_changed else f"无变化（{readme_out}）"
            )
        elif has_radar_markers(README_PATH):
            dashboard = render_dashboard(merged)
            readme_changed = update_readme(
                README_PATH, dashboard, standalone_if_missing_markers=False
            )
            readme_status = "已更新" if readme_changed else "无变化"
        else:
            readme_status = "已跳过（主 README 不含动态标记，如需导出独立看板请使用 --readme-out）"
        logger.info(
            "输出完成：latest.json %s，latest_v2.json %s，看板 %s",
            "已更新" if json_changed else "无变化",
            "已更新" if v2_changed else "无变化",
            readme_status,
        )

    # Summary log
    for gid, gdata in merged.games.items():
        active_codes = [c for c in gdata.codes if c.status == "active"]
        no_expiry = [c.code for c in active_codes if c.expire_at is None]
        latest_maint = gdata.maintenance[0].status if gdata.maintenance else "none"
        res = scraped.get(gid)
        code_ok = (
            "ok"
            if (res and res.codes is not None)
            else ("skipped" if res is None else "fail")
        )
        maint_ok = (
            "ok"
            if (res and res.maintenance is not None)
            else ("skipped" if res is None else "fail")
        )
        logger.info(
            "摘要 [%s]: 抓取(codes=%s, maint=%s) | 有效码=%d（无过期时间=%s）| 最新维护=%s",
            gid,
            code_ok,
            maint_ok,
            len(active_codes),
            ",".join(no_expiry) if no_expiry else "无",
            latest_maint,
        )

    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="game-pulse-radar 数据更新入口")
    parser.add_argument("--dry-run", action="store_true", help="仅抓取和合并，不写入文件")
    parser.add_argument("--only", dest="only_game", default=None, help="仅抓取指定 game_id")
    parser.add_argument(
        "--out",
        default=None,
        help="指定旧版兼容快照输出路径（默认 data/latest.json）",
    )
    parser.add_argument(
        "--full-out",
        default=None,
        help="指定完整快照（含中文兑换码）输出路径（默认与主输出同目录的 latest_v2.json）",
    )
    parser.add_argument(
        "--readme-out",
        default=None,
        help="指定实时看板 Markdown 输出路径（目标不存在或不含标记块时自动生成独立看板）",
    )
    parser.add_argument(
        "--no-readme",
        action="store_true",
        help="跳过实时看板 Markdown 写入",
    )
    parser.add_argument(
        "--export-help-html",
        default=None,
        help="导出静态 HTML 帮助卡片到指定路径并退出",
    )
    parser.add_argument(
        "--export-subs-html",
        default=None,
        help="导出静态 HTML 订阅看板卡片到指定路径并退出",
    )
    parser.add_argument(
        "--export-codes-html",
        default=None,
        help="导出静态 HTML 有效兑换码总览卡片到指定路径并退出",
    )
    parser.add_argument(
        "--export-maint-html",
        default=None,
        help="导出静态 HTML 停服维护情报卡片到指定路径并退出",
    )
    parser.add_argument(
        "--export-games-html",
        default=None,
        help="导出静态 HTML 支持游戏清单卡片到指定路径并退出",
    )
    parser.add_argument(
        "--game",
        default="",
        help="导出兑换码或维护卡片时可选筛选的游戏名称或代号",
    )
    parser.add_argument(
        "--server",
        default="",
        help="导出兑换码或维护卡片时可选筛选的区服（cn / global）",
    )
    parser.add_argument(
        "--render-image",
        action="store_true",
        help="导出卡片时尝试调用本地可选渲染器（如 playwright）导出图片，不可用则自动降级 HTML",
    )
    parser.add_argument(
        "--card-theme",
        choices=("dark", "light", "auto"),
        default="dark",
        help="导出卡片时的主题（默认 dark）",
    )
    args = parser.parse_args(argv)

    def _export_card(out_str: str, html_doc: str, fallback_text: str, label: str) -> int:
        res = asyncio.run(
            export_card_artifact(
                html_doc,
                Path(out_str),
                fallback_text=fallback_text,
                render_image=args.render_image,
            )
        )
        exported_path = res.image_path or res.html_path
        logger.info("已导出%s（mode=%s）：%s", label, res.mode, exported_path)
        return 0

    if args.export_help_html:
        history = _load_best_history(LATEST_PATH)
        html_doc = build_help_card_html(
            radar_data=history,
            data_source="cache" if history is not None else "",
            theme=args.card_theme,
        )
        return _export_card(args.export_help_html, html_doc, build_help_text(), "帮助卡片")
    if args.export_subs_html:
        history = _load_best_history(LATEST_PATH)
        sample_subs = {
            "wuthering_waves": ["cn", "global"],
            "zzz": ["cn"],
        }
        html_doc = build_subs_card_html(
            sample_subs,
            radar_data=history,
            data_source="cache" if history is not None else "",
            enable_push=True,
            theme=args.card_theme,
        )
        return _export_card(args.export_subs_html, html_doc, "", "订阅卡片")
    if args.export_games_html:
        history = _load_best_history(LATEST_PATH)
        html_doc = build_games_card_html(
            radar_data=history,
            data_source="cache" if history is not None else "",
            theme=args.card_theme,
        )
        return _export_card(
            args.export_games_html, html_doc, format_games_message(), "支持游戏卡片"
        )
    if args.export_codes_html or args.export_maint_html:
        try:
            gid, srv = parse_game_and_server(args.game, args.server)
        except ValueError as exc:
            logger.error("%s", exc)
            return 2
        history = _load_best_history(LATEST_PATH)
        src = "cache" if history is not None else ""
        if args.export_codes_html:
            html_doc = build_codes_card_html(
                radar_data=history,
                game_id=gid,
                server=srv,
                data_source=src,
                theme=args.card_theme,
            )
            fallback = format_codes_message(history, gid, server=srv) if history else ""
            return _export_card(args.export_codes_html, html_doc, fallback, "兑换码总览卡片")
        html_doc = build_maintenance_card_html(
            radar_data=history,
            game_id=gid,
            server=srv,
            data_source=src,
            theme=args.card_theme,
        )
        fallback = format_maintenance_message(history, gid, server=srv) if history else ""
        return _export_card(args.export_maint_html, html_doc, fallback, "停服维护卡片")
    readme_out = Path(args.readme_out) if args.readme_out else None
    output_path = Path(args.out) if args.out else None
    full_out = Path(args.full_out) if args.full_out else None
    return asyncio.run(
        run_radar(
            dry_run=args.dry_run,
            only_game=args.only_game,
            readme_out=readme_out,
            no_readme=args.no_readme,
            output_path=output_path,
            full_out=full_out,
        )
    )


if __name__ == "__main__":
    sys.exit(main())
