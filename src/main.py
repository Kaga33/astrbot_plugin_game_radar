from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from dotenv import load_dotenv

from .adapters import discover_adapters, prepare_collection
from .briefing import scoped_data, today
from .card_renderer import export_card_artifact
from .code_ranking import is_valid_active_code
from .config import LATEST_PATH, MANUAL_PATH, README_PATH, atomic_write_text, now_cn
from .hoyo_audit import audit_hoyo_cn
from .http_client import build_client
from .llm_parser import LLMParser
from .logger import logger
from .merger import (
    MaintenanceHistory,
    ScrapeResult,
    dump_json,
    load_history,
    load_manual,
    merge,
    run_adapter,
)
from .models import ManualOverride, RadarData, filter_legacy_compatible_data
from .render_card import (
    build_codes_card_html,
    build_games_card_html,
    build_help_card_html,
    build_help_text,
    build_maintenance_card_html,
    build_subs_card_html,
    build_today_card_html,
)
from .render_readme import has_radar_markers, render_dashboard, update_readme
from .service import (
    collect_maintenance_by_game,
    format_codes_message,
    format_games_message,
    format_maintenance_message,
    parse_game_and_server,
)
from .source_audit import audit_genshin
from .source_backoff import SourceBackoff
from .upstream import UpstreamProbe


def _outcome(issues: tuple[str, ...]) -> str:
    return "partial[" + ",".join(issues) + "]" if issues else "ok"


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
    state_path = full_path.with_name(f".{full_path.name}.maintenance.json")
    backoff_path = full_path.with_name(f".{full_path.name}.backoff.json")
    if not dry_run:
        snapshots = {
            latest_path.resolve(), full_path.resolve(),
            state_path.resolve(), backoff_path.resolve(),
        }
        reserved = {README_PATH.resolve(), MANUAL_PATH.resolve()}
        if len(snapshots) != 4 or snapshots & reserved:
            logger.error("请为两份快照、维护记录、来源退避、主 README 和人工规则指定不同路径")
            return 2
        if not no_readme and readme_out is not None:
            target = readme_out.resolve()
            if target in snapshots or target == MANUAL_PATH.resolve() or (
                target == README_PATH.resolve() and not has_radar_markers(README_PATH)
            ):
                logger.error("看板路径与已有数据或无占位符的主 README 冲突")
                return 2
    history = _load_best_history(latest_path, full_path)
    try:
        observations = MaintenanceHistory.model_validate_json(state_path.read_bytes())
    except FileNotFoundError:
        observations = MaintenanceHistory()
    except (OSError, ValueError):
        # A damaged mirror clock must not block updates to unaffected sources.
        logger.warning("维护记录缓存无法读取，保留原件并按快照核对：%s", state_path)
        observations = None
    previous = observations.model_copy(deep=True) if observations is not None else None
    try:
        backoff = SourceBackoff.model_validate_json(backoff_path.read_bytes())
        prior = backoff.model_dump_json()
    except FileNotFoundError:
        backoff = SourceBackoff()
        prior = backoff.model_dump_json()
    except (OSError, ValueError):
        logger.warning("来源退避记录无法读取，保留原件：%s", backoff_path)
        backoff = SourceBackoff()
        prior = None
    llm = LLMParser.from_env()

    scraped: dict[str, ScrapeResult] = {}
    async with build_client() as client:
        client = backoff.wrap(client, now)
        instances = [cls(client=client, llm=llm, now=now) for cls in selected_adapters]
        prepare_collection(instances)
        results = await asyncio.gather(*(run_adapter(inst) for inst in instances))
        for gid, res in results:
            scraped[gid] = res

    if not any(r.codes is not None or r.maintenance is not None for r in scraped.values()):
        logger.error("所有选定游戏均抓取失败，保留原快照和看板")
        return 1

    merged = merge(
        history=history,
        scraped=scraped,
        manual=manual,
        adapters=all_adapters,
        now=now,
        maintenance_history=observations,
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
        if observations is not None and observations != previous:
            atomic_write_text(state_path, observations.model_dump_json(indent=2) + "\n")
        if prior is not None and backoff.model_dump_json() != prior:
            try:
                atomic_write_text(backoff_path, backoff.model_dump_json(indent=2) + "\n")
            except OSError:
                logger.warning("未能保存来源退避记录，下一轮可能提前检查。")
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
        active_codes = [c for c in gdata.codes if is_valid_active_code(c)]
        no_expiry = [f"{c.server}/{c.code}" for c in active_codes if c.expire_at is None]
        latest_maint = []
        for server in ("cn", "global"):
            item = next((m for m in gdata.maintenance if m.server == server), None)
            status = item.status if item else "none"
            if item and item.unresolved_delay:
                status = "delay-unconfirmed"
            latest_maint.append(f"{server}={status}")
        res = scraped.get(gid)
        code_ok = (
            _outcome(res.code_diagnostics(gdata))
            if (res and res.codes is not None)
            else ("skipped" if res is None else "fail")
        )
        maint_ok = (
            _outcome(res.maintenance_issues)
            if (res and res.maintenance is not None)
            else ("skipped" if res is None else "fail")
        )
        logger.info(
            "摘要 [%s]: 抓取(codes=%s, maint=%s) | 有效码=%d（无过期时间=%d）| 最新维护=%s",
            gid,
            code_ok,
            maint_ok,
            len(active_codes),
            len(no_expiry),
            ", ".join(latest_maint),
        )
        if no_expiry:
            logger.debug("[%s] 未给出截止时间的可见码：%s", gid, ", ".join(no_expiry))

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
        "--export-today-html", help="从本地快照导出今日雷达卡片",
    )
    parser.add_argument(
        "--today-page", type=int, help="指定今日雷达导出页码，默认导出第 1 页",
    )
    parser.add_argument(
        "--audit-upstream", action="store_true",
        help="仅核对项目公开的 GitHub 更新任务，不读取凭据、不刷新快照",
    )
    parser.add_argument(
        "--audit-genshin", action="store_true",
        help="单独读取公开的 Pocket Tactics 清单，与本地原神国际服快照核对，不写入数据",
    )
    parser.add_argument(
        "--audit-hoyo-cn", action="store_true",
        help="只读核对星铁、绝区零国服的官号前瞻期限、社区清单时效与本地收录情况",
    )
    parser.add_argument(
        "--snapshot", type=Path, help="指定卡片导出或来源核对使用的本地快照",
    )
    parser.add_argument(
        "--card-time", choices=("now", "snapshot"), default="now",
        help="导出时按当前时间重算状态，或选择 snapshot 复现原快照",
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
        help="按区服筛选兑换码、维护和今日雷达卡片（如 cn / global / jp）",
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

    exports = [value for name, value in vars(args).items() if name.startswith("export_") and value]
    if args.today_page is not None and not args.export_today_html:
        logger.error("--today-page 仅用于 --export-today-html")
        return 2
    if args.audit_upstream:
        if (
            exports or args.audit_genshin or args.audit_hoyo_cn or args.only_game or args.snapshot
            or args.out or args.full_out or args.readme_out
        ):
            logger.error("云端任务核对请单独运行，无需指定快照或输出路径")
            return 2
        check = asyncio.run(UpstreamProbe().check(now_cn()))
        print("Update Radar · 北京时间")
        print(check.report())
        return 0 if check.available else 1
    if args.audit_genshin or args.audit_hoyo_cn:
        if (
            exports or args.only_game or args.out or args.full_out or args.readme_out
            or (args.audit_genshin and args.audit_hoyo_cn)
        ):
            logger.error("来源核对请单独运行，可以用 --snapshot 选择本地快照")
            return 2
        data = load_history(args.snapshot) if args.snapshot else _load_best_history(LATEST_PATH)
        if args.audit_genshin and (not data or "genshin" not in data.games):
            logger.error("未找到包含原神的本地快照")
            return 1
        if args.snapshot and not data:
            logger.error("无法核对指定快照")
            return 1
        now = now_cn()
        try:
            current = None
            if data:
                current = merge(data, {}, ManualOverride(), discover_adapters(), now)
                current._published_at = data.generated_at
            if args.audit_hoyo_cn:
                report, complete = asyncio.run(audit_hoyo_cn(current, now))
                print(report)
                return 0 if complete else 1
            print(asyncio.run(audit_genshin(current, load_manual(MANUAL_PATH), now)))
        except Exception as exc:
            logger.warning("独立核对暂不可用，未修改快照或推送（%s）", type(exc).__name__)
            return 1
        return 0
    if len(exports) > 1 or (not exports and args.snapshot):
        logger.error("请指定一项卡片导出指令")
        return 2
    if exports:
        snapshot = args.snapshot
        protected = [LATEST_PATH, LATEST_PATH.with_name("latest_v2.json"), MANUAL_PATH, README_PATH]
        if snapshot:
            protected.append(snapshot)
        if Path(exports[0]).resolve() in {path.resolve() for path in protected}:
            logger.error("卡片输出路径不能覆盖输入快照、人工规则或项目说明")
            return 2
        if snapshot:
            history = load_history(snapshot)
        else:
            snapshot = _resolve_full_snapshot_path(LATEST_PATH)
            history = load_history(snapshot)
            if not history:
                snapshot = LATEST_PATH
                history = load_history(snapshot)
        if not history and (args.snapshot or args.export_today_html):
            logger.error("未找到可读的本地快照")
            return 1
        ref = now_cn()
        src = ""
        if history:
            published = history.generated_at
            if args.card_time == "snapshot":
                ref = published
                src = "快照回放"
            else:
                # The input already contains publication rules. Time transitions only.
                installed = [a for a in discover_adapters() if a.game_id in history.games]
                history = merge(history, {}, ManualOverride(), installed, ref)
                history._published_at = published
                src = f"按 {ref:%m-%d %H:%M} 重算"
            if snapshot.name == "latest.json":
                history._snapshot_notice = "兼容数据，中文码暂无法确认"
        card_options = dict(
            radar_data=history, data_source=src, theme=args.card_theme, now=ref,
        )

    if args.export_help_html:
        html_doc = build_help_card_html(**card_options)
        return _export_card(args.export_help_html, html_doc, build_help_text(), "帮助卡片")
    if args.export_subs_html:
        sample = {"wuthering_waves": ["cn", "global"], "zzz": ["cn"]}
        html_doc = build_subs_card_html(sample, enable_push=True, **card_options)
        return _export_card(args.export_subs_html, html_doc, "", "订阅卡片")
    if args.export_games_html:
        html_doc = build_games_card_html(**card_options)
        return _export_card(
            args.export_games_html, html_doc, format_games_message(), "支持游戏卡片"
        )
    if args.export_codes_html or args.export_maint_html or args.export_today_html:
        try:
            gid, srv = parse_game_and_server(args.game, args.server)
        except ValueError as exc:
            logger.error("%s", exc)
            return 2
        if args.export_today_html:
            view = scoped_data(history, gid, srv)
            scope = " · ".join(filter(None, (args.game, args.server))) or "全部游戏"
            query = " ".join(filter(None, ("全部", args.game, args.server)))
            try:
                report = today(
                    view, ref, scope, page=args.today_page if args.today_page is not None else 1,
                    query=query,
                )
            except ValueError as exc:
                logger.error("%s", exc)
                return 2
            html_doc = build_today_card_html(report, **card_options)
            return _export_card(args.export_today_html, html_doc, report.text(ref), "今日雷达")
        if args.export_codes_html:
            html_doc = build_codes_card_html(game_id=gid, server=srv, **card_options)
            fallback = format_codes_message(history, gid, server=srv) if history else ""
            return _export_card(args.export_codes_html, html_doc, fallback, "兑换码总览卡片")
        html_doc = build_maintenance_card_html(
            maint_by_game=collect_maintenance_by_game(history, gid, server=srv) if history else [],
            game_id=gid, server=srv, **card_options,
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
