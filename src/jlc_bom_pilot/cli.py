"""Unified command-line interface for JLC-BOM-Pilot."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from jlc_bom_pilot import __version__
from jlc_bom_pilot.agent.optimizer import BomOptimizationAgent, _simulate_post_components, render_markdown_report
from jlc_bom_pilot.eda.client import EasyEdaCliClient
from jlc_bom_pilot.eprj3.parser import parse_eprj3_project
from jlc_bom_pilot.eprj3.patcher import rollback_backup
from jlc_bom_pilot.eprj3.validator import verify_project_after_patch
from jlc_bom_pilot.llm.providers import list_configured_providers
from jlc_bom_pilot.mcp.server import serve_stdio
from jlc_bom_pilot.models import OptimizationPolicy
from jlc_bom_pilot.reporting import (
    compute_volume_cost_curve,
    export_jlc_smt_bom_csv,
    render_html_dashboard,
)
from jlc_bom_pilot.supply_chain.catalog import PartCatalog


def _print_json(data: object) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def cmd_doctor(_args: argparse.Namespace) -> int:
    eda = EasyEdaCliClient()
    eda_doc = eda.doctor() if eda.is_available() else {"ok": False, "error": {"code": "CLI_NOT_FOUND"}}
    info = {
        "jlc_bom_pilot_version": __version__,
        "python": sys.version.split()[0],
        "lceda_pro_executable": eda.executable,
        "lceda_pro_doctor": eda_doc,
        "supported_global_vendors": list_configured_providers(),
    }
    _print_json(info)
    return 0


def cmd_inspect(args: argparse.Namespace) -> int:
    parsed = parse_eprj3_project(args.project_dir)
    if args.json:
        _print_json(
            {
                "project_name": parsed.project_name,
                "project_dir": parsed.project_dir,
                "nets": sorted(parsed.nets),
                "wire_count": parsed.wire_count,
                "components": [c.to_dict() for c in parsed.components],
            }
        )
        return 0
    print(f"工程: {parsed.project_name} ({parsed.project_dir})")
    print(f"器件数: {len(parsed.components)} | 网络数: {len(parsed.nets)} | 导线组: {parsed.wire_count}")
    print("-" * 92)
    print(f"{'位号':<8} {'类别':<10} {'值':<12} {'封装':<10} {'立创编号':<12} {'贴片库':<14} {'推断轨压'}")
    print("-" * 92)
    for c in parsed.components:
        rail = f"{c.inferred_rail_voltage:g}V" if c.inferred_rail_voltage is not None else "-"
        print(
            f"{c.designator:<8} {c.component_category:<10} {c.value:<12} {c.package:<10} "
            f"{c.lcsc_part:<12} {c.jlc_part_class:<14} {rail}"
        )
    return 0


def cmd_audit(args: argparse.Namespace) -> int:
    agent = BomOptimizationAgent(use_live_eda=args.live)
    report = agent.audit(args.project_dir, board_qty=args.qty)
    if args.json:
        _print_json(report)
        return 0
    c = report["cost"]
    print(f"=== BOM 供应链审计：{report['project_name']} (打样 {c['board_qty']} 片) ===")
    print(f"器件总数: {c['total_bom_components']} | 唯一料号: {c['unique_part_count']}")
    print(f"基础库覆盖率: {c['basic_coverage_pct']:.1f}% ({c['basic_component_count']}/{c['total_bom_components']})")
    print(f"扩展库独立料号: {c['unique_extended_count']} 种 | SMT 换料费: ¥{c['smt_feeder_fee_cny']:.2f}")
    print(f"缺货/停产: {c['out_of_stock_count']} | 伪编号/无效编号: {c['unknown_or_fake_count']}")
    print(f"综合估算成本: ¥{c['total_estimated_cny']:.2f}")
    if report["risks"]:
        print("\n检出风险：")
        for r in report["risks"]:
            print(f"  [{r['severity'].upper()}] {r['message']}")
    if report["consolidation_opportunities"]:
        print("\n可合并冗余料号：")
        for g in report["consolidation_opportunities"]:
            print(f"  - {g['category']} {g['value']} ({g['package']}): {g['designators']} -> {g['distinct_lcsc_codes']}")
    return 0


def _build_policy_from_args(args: argparse.Namespace, project_dir: str | None = None) -> OptimizationPolicy:
    policy = OptimizationPolicy.load_from_project(project_dir) if project_dir else OptimizationPolicy()
    if getattr(args, "derating", None) is not None:
        if args.derating < 1.0:
            raise ValueError("--derating must be >= 1.0")
        policy.rail_derating_factor = float(args.derating)
    if getattr(args, "min_stock", None) is not None:
        if args.min_stock < 0:
            raise ValueError("--min-stock must be >= 0")
        policy.min_stock = int(args.min_stock)
    if getattr(args, "lock", None):
        extra = [x.strip() for x in args.lock.split(",") if x.strip()]
        policy.locked_designators = sorted(set(policy.locked_designators + extra))
    if getattr(args, "protect_net", None):
        extra_nets = [x.strip() for x in args.protect_net.split(",") if x.strip()]
        policy.protected_net_prefixes = sorted(set(policy.protected_net_prefixes + extra_nets))
    return policy


def cmd_optimize(args: argparse.Namespace) -> int:
    if args.qty < 1:
        print("Error: --qty must be >= 1", file=sys.stderr)
        return 2
    before_parsed = parse_eprj3_project(args.project_dir)
    policy = _build_policy_from_args(args, args.project_dir)
    agent = BomOptimizationAgent(
        provider=args.provider,
        model=args.model,
        use_live_eda=args.live,
        policy=policy,
    )
    res = agent.optimize(
        args.project_dir,
        board_qty=args.qty,
        apply=args.apply,
        verify_with_eda=not args.no_eda_verify,
    )
    post_components = _simulate_post_components(before_parsed.components, res.proposals)
    volume_curve = compute_volume_cost_curve(
        before_parsed.components,
        post_components,
        agent.catalog.parts_by_lcsc,
    )
    md = render_markdown_report(res)
    if args.output_report:
        Path(args.output_report).write_text(md, encoding="utf-8")
    if args.output_html:
        Path(args.output_html).write_text(render_html_dashboard(res, volume_curve), encoding="utf-8")
    if args.export_bom:
        export_jlc_smt_bom_csv(post_components, args.export_bom)
    if args.json:
        payload = res.to_dict()
        payload["volume_cost_curve"] = volume_curve
        _print_json(payload)
    else:
        print(md)
        if args.output_html:
            print(f"[HTML 可视化报告已生成] {Path(args.output_html).resolve()}")
        if args.export_bom:
            print(f"[嘉立创 SMT 标准 BOM CSV 已导出] {Path(args.export_bom).resolve()}")

    if args.apply and res.verification and not res.verification.passed:
        return 2
    return 0


def cmd_live_optimize(args: argparse.Namespace) -> int:
    agent = BomOptimizationAgent(
        provider=args.provider,
        model=args.model,
        use_live_eda=True,
    )
    res = agent.optimize_live_session(
        session_id=args.session,
        board_qty=args.qty,
        apply=args.apply,
        sync_pcb=args.sync_pcb,
    )
    md = render_markdown_report(res)
    if args.output_report:
        Path(args.output_report).write_text(md, encoding="utf-8")
    if args.output_html:
        Path(args.output_html).write_text(render_html_dashboard(res), encoding="utf-8")
    if args.json:
        _print_json(res.to_dict())
    else:
        print(md)
    if args.apply and res.verification and not res.verification.passed:
        return 2
    return 0


def cmd_export_bom(args: argparse.Namespace) -> int:
    parsed = parse_eprj3_project(args.project_dir)
    info = export_jlc_smt_bom_csv(parsed.components, args.out)
    _print_json(info)
    return 0


def cmd_rollback(args: argparse.Namespace) -> int:
    root = Path(args.project_dir).resolve()
    backup_root = root / ".jlc_bom_pilot_backup"
    if not backup_root.exists():
        _print_json({"ok": False, "error": f"No backups found under {backup_root}"})
        return 1
    snaps = sorted([p for p in backup_root.iterdir() if p.is_dir()], reverse=True)
    if args.list:
        _print_json({"ok": True, "backups": [p.name for p in snaps]})
        return 0
    if not snaps:
        _print_json({"ok": False, "error": "Backup directory is empty"})
        return 1
    target = (backup_root / args.backup_id) if args.backup_id else snaps[0]
    if not target.exists():
        _print_json({"ok": False, "error": f"Backup '{args.backup_id}' not found"})
        return 1
    restored = rollback_backup(root, target)
    _print_json({"ok": True, "backup_used": target.name, "restored_files": restored})
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    rep = verify_project_after_patch(
        args.project_dir,
        eda_client=None if args.no_eda_verify else EasyEdaCliClient(),
    )
    _print_json(rep.to_dict())
    return 0 if rep.passed else 1


def cmd_catalog_search(args: argparse.Namespace) -> int:
    catalog = PartCatalog(use_live=args.live)
    if args.live:
        parts = catalog.live_search_keywords([args.query], limit=args.limit)
    else:
        tokens = args.query.lower().split()
        parts = [
            p
            for p in catalog.parts_by_lcsc.values()
            if all(
                (tok in f"{p.lcsc_part} {p.display_title} {p.value} {p.package} {p.jlc_part_class} {p.description}".lower())
                or (tok == "基础" and "basic" in p.jlc_part_class.lower())
                for tok in tokens
            )
        ][: args.limit]
    _print_json({"query": args.query, "live": args.live, "count": len(parts), "parts": [p.to_dict() for p in parts]})
    return 0


def cmd_sessions(_args: argparse.Namespace) -> int:
    eda = EasyEdaCliClient()
    res = eda.list_sessions()
    _print_json(res)
    return 0 if res.get("ok") else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="jlc-bom-pilot",
        description="JLC-BOM-Pilot：立创供应链驱动的嘉立创EDA (.eprj3 & CLI) AI BOM 降本与基础库优化 Agent",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_doc = sub.add_parser("doctor", help="检查嘉立创EDA专业版 CLI 连通性与已配置的全球模型厂商")
    p_doc.set_defaults(func=cmd_doctor)

    p_ses = sub.add_parser("sessions", help="列出当前正在运行的嘉立创EDA专业版编辑器会话")
    p_ses.set_defaults(func=cmd_sessions)

    p_ins = sub.add_parser("inspect", help="解析 .eprj3 工程器件、网络与推断轨压")
    p_ins.add_argument("project_dir")
    p_ins.add_argument("--json", action="store_true")
    p_ins.set_defaults(func=cmd_inspect)

    p_aud = sub.add_parser("audit", help="核算 SMT 扩展库换料费、基础库覆盖率与供应链风险")
    p_aud.add_argument("project_dir")
    p_aud.add_argument("--qty", type=int, default=5, help="打样/贴片板数（默认 5）")
    p_aud.add_argument("--live", action="store_true", help="通过 lceda-pro 实时检索立创系统库")
    p_aud.add_argument("--json", action="store_true")
    p_aud.set_defaults(func=cmd_audit)

    p_opt = sub.add_parser("optimize", help="执行带电气安全门禁的 BOM 优化（支持预演或安全回写）")
    p_opt.add_argument("project_dir")
    p_opt.add_argument("--qty", type=int, default=5)
    p_opt.add_argument("--provider", default="deterministic", help="模型厂商 (deterministic/openai/anthropic/google/deepseek/qwen/glm/kimi/minimax/doubao/xai/openrouter)")
    p_opt.add_argument("--model", default=None, help="覆盖默认模型名称")
    p_opt.add_argument("--live", action="store_true", help="启用 lceda-pro 实时系统库搜索")
    p_opt.add_argument("--apply", action="store_true", help="将通过安全门禁的优化写回 .eprj3 并执行双重校验（失败自动回滚）")
    p_opt.add_argument("--no-eda-verify", action="store_true", help="跳过 lceda-pro format validate（仅跑内置 V3 校验）")
    p_opt.add_argument("--output-report", default=None, help="将 Markdown 优化报告写入指定文件路径")
    p_opt.add_argument("--output-html", default=None, help="生成交互式单文件 HTML 可视化仪表盘报告")
    p_opt.add_argument("--export-bom", default=None, help="导出优化后的嘉立创 SMT 标准 BOM CSV")
    p_opt.add_argument("--lock", default=None, help="锁定禁止替换的位号列表，逗号分隔（如 R1,C1,U1）")
    p_opt.add_argument("--protect-net", default=None, help="额外保护的精密/射频网络前缀，逗号分隔（如 ADC_,CLK_）")
    p_opt.add_argument("--min-stock", type=int, default=None, help="候选器件最低库存门槛（默认 100）")
    p_opt.add_argument("--derating", type=float, default=None, help="高压电源轨耐压降额系数（默认 1.5）")
    p_opt.add_argument("--json", action="store_true")
    p_opt.set_defaults(func=cmd_optimize)

    p_lopt = sub.add_parser("live-optimize", help="直接连接已打开的嘉立创EDA专业版会话执行实时 BOM 优化、两段式替换与 DRC/PCB 同步")
    p_lopt.add_argument("--session", default=None, help="指定会话 ID（留空自动连接当前已登录的用户窗口）")
    p_lopt.add_argument("--qty", type=int, default=5)
    p_lopt.add_argument("--provider", default="deterministic")
    p_lopt.add_argument("--model", default=None)
    p_lopt.add_argument("--apply", action="store_true", help="在当前打开的嘉立创EDA工程中执行两段式替换并运行原理图 DRC")
    p_lopt.add_argument("--sync-pcb", action="store_true", help="替换后自动同步原理图变更到 PCB 并执行 PCB DRC")
    p_lopt.add_argument("--output-report", default=None)
    p_lopt.add_argument("--output-html", default=None)
    p_lopt.add_argument("--json", action="store_true")
    p_lopt.set_defaults(func=cmd_live_optimize)

    p_exp = sub.add_parser("export-bom", help="导出嘉立创 SMT 标准分组 BOM CSV（Excel UTF-8-SIG 兼容）")
    p_exp.add_argument("project_dir")
    p_exp.add_argument("--out", required=True, help="输出 CSV 路径")
    p_exp.set_defaults(func=cmd_export_bom)

    p_rb = sub.add_parser("rollback", help="查看或一键回滚 .eprj3 优化前的备份快照")
    p_rb.add_argument("project_dir")
    p_rb.add_argument("--list", action="store_true", help="列出可用快照")
    p_rb.add_argument("--backup-id", default=None, help="指定回滚快照时间戳（默认回滚最新快照）")
    p_rb.set_defaults(func=cmd_rollback)

    p_ver = sub.add_parser("verify", help="验证 .eprj3 工程 V3 格式与 lceda-pro format validate")
    p_ver.add_argument("project_dir")
    p_ver.add_argument("--no-eda-verify", action="store_true")
    p_ver.set_defaults(func=cmd_verify)

    p_cat = sub.add_parser("catalog-search", help="查询立创系统库器件（支持 --live 实时联调）")
    p_cat.add_argument("query")
    p_cat.add_argument("--live", action="store_true")
    p_cat.add_argument("--limit", type=int, default=5)
    p_cat.set_defaults(func=cmd_catalog_search)

    p_mcp = sub.add_parser("mcp", help="启动标准 MCP (JSON-RPC 2.0 over stdio) Server")
    p_mcp.set_defaults(func=lambda _a: (serve_stdio(), 0)[1])

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
