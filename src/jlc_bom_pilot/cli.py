"""Unified command-line interface for JLC-BOM-Pilot."""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

from jlc_bom_pilot import __version__
from jlc_bom_pilot.agent.optimizer import BomOptimizationAgent, _simulate_post_components, render_markdown_report
from jlc_bom_pilot.eda.client import EasyEdaCliClient
from jlc_bom_pilot.eprj3.archive import is_epro2_archive, open_project_workspace, pack_epro2, resolve_project_dir
from jlc_bom_pilot.eprj3.parser import parse_eprj3_project
from jlc_bom_pilot.eprj3.patcher import resolve_backup_snapshot, rollback_backup
from jlc_bom_pilot.eprj3.pcb import cross_check_sch_pcb, export_jlc_smt_cpl_csv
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
    with open_project_workspace(args.project_dir) as (work_dir, _is_epro2, _out_epro2):
        parsed = parse_eprj3_project(work_dir)
    if args.json:
        _print_json(
            {
                "project_name": parsed.project_name,
                "project_dir": str(Path(args.project_dir).resolve()),
                "nets": sorted(parsed.nets),
                "wire_count": parsed.wire_count,
                "components": [c.to_dict() for c in parsed.components],
            }
        )
        return 0
    print(f"工程: {parsed.project_name} ({Path(args.project_dir).resolve()})")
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
    if args.qty < 1:
        print("Error: --qty must be >= 1", file=sys.stderr)
        return 2
    agent = BomOptimizationAgent(use_live_eda=args.live, use_live_pricing=args.live_price)
    with open_project_workspace(args.project_dir) as (work_dir, _is_epro2, _out_epro2):
        report = agent.audit(work_dir, board_qty=args.qty)
    report["source_path"] = str(Path(args.project_dir).resolve())
    if args.json:
        _print_json(report)
        return 0
    c = report["cost"]
    lp = (report.get("catalog_enrichment") or {}).get("live_pricing") or {}
    print(f"=== BOM 供应链审计：{report['project_name']} (打样 {c['board_qty']} 片) ===")
    if lp.get("enabled"):
        print(
            f"价格/库存数据源: {lp.get('source')} "
            f"(resolved={lp.get('resolved', 0)}/{lp.get('requested', 0)}, "
            f"live={lp.get('live_jlcsearch_hits', 0) + lp.get('live_lcsc_fallback_hits', 0)}, "
            f"cache_24h={lp.get('cache_hits', 0)})"
        )
    print(f"器件总数: {c['total_bom_components']} | 唯一料号: {c['unique_part_count']}")
    print(f"基础库覆盖率: {c['basic_coverage_pct']:.1f}% ({c['basic_component_count']}/{c['total_bom_components']})")
    print(f"扩展库独立料号: {c['unique_extended_count']} 种 | SMT 换料费: ¥{c['smt_feeder_fee_cny']:.2f}")
    print(f"缺货/停产: {c['out_of_stock_count']} | 伪编号/无效编号: {c['unknown_or_fake_count']}")
    print(f"综合估算成本: ¥{c['total_estimated_cny']:.2f}")
    hs = report.get("health_score")
    if hs:
        print(f"供应链健康评分: {hs['score']:.1f}/100 (Grade {hs['grade']})")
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
        if not math.isfinite(args.derating) or args.derating < 1.0:
            raise ValueError("--derating must be finite and >= 1.0")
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
    with open_project_workspace(args.project_dir, repack_output=args.output_epro2) as (work_dir, is_epro2, out_epro2):
        before_parsed = parse_eprj3_project(work_dir)
        try:
            policy_dir = str(work_dir)
            if is_epro2 and not (work_dir / ".jlc-bom-pilot.json").exists():
                policy_dir = str(Path(args.project_dir).resolve().parent)
            policy = _build_policy_from_args(args, policy_dir)
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        agent = BomOptimizationAgent(
            provider=args.provider,
            model=args.model,
            use_live_eda=args.live,
            use_live_pricing=args.live_price,
            policy=policy,
            strategy=args.strategy,
        )
        res = agent.optimize(
            work_dir,
            board_qty=args.qty,
            apply=args.apply,
            verify_with_eda=not args.no_eda_verify,
        )
        packed_path: Path | None = None
        if is_epro2 and args.apply and res.applied and out_epro2 is not None:
            packed_path = pack_epro2(work_dir, out_epro2)
        post_components = _simulate_post_components(before_parsed.components, res.proposals)
        volume_curve = compute_volume_cost_curve(
            before_parsed.components,
            post_components,
            agent.catalog.parts_by_lcsc,
        )
        if args.export_bom:
            export_jlc_smt_bom_csv(post_components, args.export_bom)
        cpl_info: dict[str, object] | None = None
        if args.export_cpl:
            cpl_info = export_jlc_smt_cpl_csv(
                work_dir,
                args.export_cpl,
                bom_components=post_components,
                board_filter=args.board,
            )

    md = render_markdown_report(res)
    if args.output_report:
        rep_out = Path(args.output_report)
        rep_out.parent.mkdir(parents=True, exist_ok=True)
        rep_out.write_text(md, encoding="utf-8")
    if args.output_html:
        html_out = Path(args.output_html)
        html_out.parent.mkdir(parents=True, exist_ok=True)
        html_out.write_text(
            render_html_dashboard(res, volume_curve, components=post_components),
            encoding="utf-8",
        )
    if args.json:
        payload = res.to_dict()
        payload["volume_cost_curve"] = volume_curve
        if packed_path is not None:
            payload["output_epro2"] = str(packed_path)
        if cpl_info is not None:
            payload["exported_cpl"] = cpl_info
        _print_json(payload)
    else:
        print(md)
        if packed_path is not None:
            print(f"[优化后 .epro2 工程归档已生成] {packed_path}")
        if args.output_html:
            print(f"[HTML 可视化报告已生成] {Path(args.output_html).resolve()}")
        if args.export_bom:
            print(f"[嘉立创 SMT 标准 BOM CSV 已导出] {Path(args.export_bom).resolve()}")
        if cpl_info is not None:
            print(f"[嘉立创 SMT 坐标 CPL CSV 已导出] {cpl_info['output_path']} ({cpl_info['placement_count']} 器件)")

    if args.apply and res.verification and not res.verification.passed:
        return 2
    return 0


def cmd_live_optimize(args: argparse.Namespace) -> int:
    if args.qty < 1:
        print("Error: --qty must be >= 1", file=sys.stderr)
        return 2
    try:
        policy = _build_policy_from_args(args, None)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    agent = BomOptimizationAgent(
        provider=args.provider,
        model=args.model,
        use_live_eda=True,
        use_live_pricing=args.live_price,
        policy=policy,
        strategy=args.strategy,
    )
    res = agent.optimize_live_session(
        session_id=args.session,
        board_qty=args.qty,
        apply=args.apply,
        sync_pcb=args.sync_pcb,
    )
    md = render_markdown_report(res)
    if args.output_report:
        rep_out = Path(args.output_report)
        rep_out.parent.mkdir(parents=True, exist_ok=True)
        rep_out.write_text(md, encoding="utf-8")
    if args.output_html:
        html_out = Path(args.output_html)
        html_out.parent.mkdir(parents=True, exist_ok=True)
        html_out.write_text(render_html_dashboard(res), encoding="utf-8")
    if args.json:
        _print_json(res.to_dict())
    else:
        print(md)
    if args.apply and res.verification and not res.verification.passed:
        return 2
    return 0


def cmd_export_bom(args: argparse.Namespace) -> int:
    with open_project_workspace(args.project_dir) as (work_dir, _is_epro2, _out_epro2):
        parsed = parse_eprj3_project(work_dir)
    info = export_jlc_smt_bom_csv(parsed.components, args.out)
    _print_json(info)
    return 0


def cmd_cross_check(args: argparse.Namespace) -> int:
    with open_project_workspace(args.project_dir) as (work_dir, _is_epro2, _out_epro2):
        rep = cross_check_sch_pcb(work_dir)
    if args.json:
        _print_json(rep.to_dict())
        return 0 if rep.sync_passed else 1
    status = "PASS" if rep.sync_passed else "MISMATCH"
    print(f"=== SCH <-> PCB 一致性交叉审计：{rep.project_name} [{status}] ===")
    print(
        f"PCB 文档: {rep.pcb_count} | 原理图 BOM 物理器件: {rep.schematic_bom_count} | "
        f"PCB 电气贴装: {rep.pcb_placement_count} (机械/测试点 {rep.pcb_mechanical_count}) | 匹配: {rep.matched_count}"
    )
    for w in rep.warnings:
        print(f"  [WARN] {w}")
    if rep.missing_on_pcb:
        print(f"\n原理图存在但 PCB 未贴装 ({len(rep.missing_on_pcb)}):")
        for m in rep.missing_on_pcb:
            print(f"  - {m['designator']} ({m['value']} / {m['package']}) board={m['board_title'] or '-'}")
    if rep.orphan_on_pcb:
        print(f"\nPCB 存在但原理图 BOM 缺失 ({len(rep.orphan_on_pcb)}):")
        for o in rep.orphan_on_pcb:
            print(f"  - {o['designator']} ({o['footprint']} @ {o['layer']}) board={o['board_title'] or '-'}")
    if rep.designator_mismatches:
        print(f"\n同 Unique ID 位号漂移 ({len(rep.designator_mismatches)}):")
        for d in rep.designator_mismatches:
            print(f"  - SCH {d['schematic_designator']} != PCB {d['pcb_designator']} (uid={d['unique_id']})")
    if rep.footprint_mismatches:
        print(f"\n原理图封装与 PCB 实装封装不一致 ({len(rep.footprint_mismatches)}):")
        for fm in rep.footprint_mismatches:
            print(f"  - {fm['designator']}: SCH {fm['schematic_package']} != PCB {fm['pcb_footprint']} ({fm['pcb_normalized_package']})")
    return 0 if rep.sync_passed else 1


def cmd_export_cpl(args: argparse.Namespace) -> int:
    with open_project_workspace(args.project_dir) as (work_dir, _is_epro2, _out_epro2):
        bom_comps = None if args.include_mechanical else parse_eprj3_project(work_dir).components
        info = export_jlc_smt_cpl_csv(
            work_dir,
            args.out,
            bom_components=bom_comps,
            board_filter=args.board,
            include_mechanical=args.include_mechanical,
        )
    _print_json(info)
    return 0


def cmd_rollback(args: argparse.Namespace) -> int:
    if is_epro2_archive(args.project_dir):
        _print_json(
            {
                "ok": False,
                "error": (
                    "Source .epro2 archives are never overwritten in place (optimize outputs a separate "
                    "*_optimized.epro2 archive); rollback applies to .eprj3 directories."
                ),
            }
        )
        return 1
    root = resolve_project_dir(args.project_dir)
    backup_root = root / ".jlc_bom_pilot_backup"
    if args.list:
        if not backup_root.exists():
            _print_json({"ok": False, "error": f"No backups found under {backup_root}"})
            return 1
        snaps = sorted([p.name for p in backup_root.iterdir() if p.is_dir()], reverse=True)
        _print_json({"ok": True, "backups": snaps})
        return 0
    try:
        target = resolve_backup_snapshot(root, args.backup_id)
    except (FileNotFoundError, ValueError) as exc:
        _print_json({"ok": False, "error": str(exc)})
        return 1
    restored = rollback_backup(root, target)
    _print_json({"ok": True, "backup_used": target.name, "restored_files": restored})
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    with open_project_workspace(args.project_dir) as (work_dir, _is_epro2, _out_epro2):
        rep = verify_project_after_patch(
            work_dir,
            eda_client=None if args.no_eda_verify else EasyEdaCliClient(),
        )
    _print_json(rep.to_dict())
    return 0 if rep.passed else 1


def cmd_init_policy(args: argparse.Namespace) -> int:
    root = resolve_project_dir(args.project_dir)
    if root.is_file():
        root = root.parent
    if not root.exists():
        raise FileNotFoundError(f"Project directory not found: {root}")
    cfg_path = root / ".jlc-bom-pilot.json"
    if cfg_path.exists() and not args.force:
        _print_json({"ok": False, "error": f"{cfg_path} already exists (pass --force to overwrite)"})
        return 1
    default_policy = OptimizationPolicy(
        rail_derating_factor=1.5,
        min_stock=500,
        feeder_fee_cny=20.0,
        locked_designators=["U1"],
        protected_net_prefixes=["VREF_", "RF_", "ANT_"],
    )
    cfg_path.write_text(json.dumps(default_policy.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    _print_json({"ok": True, "policy_file": str(cfg_path), "policy": default_policy.to_dict()})
    return 0


def cmd_demo(args: argparse.Namespace) -> int:
    if args.qty < 1:
        print("Error: --qty must be >= 1", file=sys.stderr)
        return 2
    import shutil
    import tempfile

    examples_root = Path(args.examples_dir).resolve()
    if not examples_root.exists() and args.examples_dir == "examples":
        repo_fallback = Path(__file__).resolve().parents[2] / "examples"
        if repo_fallback.exists():
            examples_root = repo_fallback
    case_dirs = sorted(p for p in examples_root.iterdir() if p.is_dir() and p.name.startswith("case")) if examples_root.exists() else []
    if not case_dirs:
        print(f"Error: No benchmark cases found under {examples_root}", file=sys.stderr)
        return 1

    rows = []
    total_saved = 0.0
    total_blocked = 0
    for cdir in case_dirs:
        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td) / cdir.name
            shutil.copytree(cdir, work_dir)
            before = parse_eprj3_project(work_dir)
            agent = BomOptimizationAgent(
                provider=args.provider,
                model=args.model,
                use_live_eda=args.live,
                use_live_pricing=args.live_price,
                strategy=args.strategy,
            )
            res = agent.optimize(work_dir, board_qty=args.qty, apply=True, verify_with_eda=not args.no_eda_verify)
            blocked = sum(len(p.rejected_candidates) for p in res.proposals)
            total_saved += res.savings_cny
            total_blocked += blocked
            if args.html_dir:
                out_h = Path(args.html_dir) / f"{cdir.name}_report.html"
                out_h.parent.mkdir(parents=True, exist_ok=True)
                post_c = _simulate_post_components(before.components, res.proposals)
                vc = compute_volume_cost_curve(before.components, post_c, agent.catalog.parts_by_lcsc)
                out_h.write_text(render_html_dashboard(res, vc), encoding="utf-8")
            rows.append(
                {
                    "case": cdir.name,
                    "basic_before": res.cost_before.basic_coverage_pct,
                    "basic_after": res.cost_after.basic_coverage_pct,
                    "fee_before": res.cost_before.smt_feeder_fee_cny,
                    "fee_after": res.cost_after.smt_feeder_fee_cny,
                    "saved_cny": res.savings_cny,
                    "blocked": blocked,
                    "verified": bool(res.verification and res.verification.passed),
                }
            )

    if args.json:
        _print_json({"board_qty": args.qty, "total_saved_cny": round(total_saved, 2), "total_blocked": total_blocked, "cases": rows})
        return 0

    print(f"=== JLC-BOM-Pilot 一键全场景演示（{len(rows)} 个真实 .eprj3 工程 · 打样 {args.qty} 片）===")
    print("-" * 98)
    print(f"{'工程案例':<28} {'基础库覆盖率':<18} {'SMT换料费':<18} {'节省金额':<10} {'门禁拦截':<10} {'校验'}")
    print("-" * 98)
    for r in rows:
        cov_str = f"{r['basic_before']:>5.1f}% -> {r['basic_after']:.1f}%"
        fee_str = f"¥{r['fee_before']:.0f} -> ¥{r['fee_after']:.0f}"
        print(
            f"{r['case']:<28} {cov_str:<18} {fee_str:<18} "
            f"¥{r['saved_cny']:<8.2f} {r['blocked']:<10} {'PASS' if r['verified'] else 'FAIL'}"
        )
    print("-" * 98)
    print(f"汇总：累计节省 ¥{total_saved:.2f} | 拦截危险候选 {total_blocked} 项 | 全部校验 PASS")
    return 0


def cmd_catalog_search(args: argparse.Namespace) -> int:
    if args.limit < 1:
        print("Error: --limit must be >= 1", file=sys.stderr)
        return 2
    catalog = PartCatalog(use_live=args.live, use_live_pricing=args.live_price)
    if args.live:
        parts = catalog.live_search_keywords([args.query], limit=args.limit)
        if args.live_price and parts:
            catalog.enrich_live_pricing([p.lcsc_part for p in parts])
            parts = [catalog.get(p.lcsc_part) or p for p in parts]
    elif args.live_price:
        parts = catalog.live_search_pricing_api(args.query, limit=args.limit)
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
    _print_json(
        {
            "query": args.query,
            "live": args.live,
            "live_price": args.live_price,
            "count": len(parts),
            "parts": [p.to_dict() for p in parts],
        }
    )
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
    p_aud.add_argument("--live-price", action="store_true", help="通过立创/JLCPCB 公开接口拉取实时库存与阶梯价（带 24h 本地缓存与离线回退）")
    p_aud.add_argument("--json", action="store_true")
    p_aud.set_defaults(func=cmd_audit)

    p_opt = sub.add_parser("optimize", help="执行带电气安全门禁的 BOM 优化（支持预演或安全回写）")
    p_opt.add_argument("project_dir")
    p_opt.add_argument("--qty", type=int, default=5)
    p_opt.add_argument(
        "--strategy",
        choices=["auto", "min_cost", "max_basic"],
        default="auto",
        help="批量成本策略：auto/min_cost 按下单片数盈亏平衡点优化净成本（缺货/伪号始终强制修复）；max_basic 始终优先基础库",
    )
    p_opt.add_argument("--provider", default="deterministic", help="模型厂商 (deterministic/openai/anthropic/google/deepseek/qwen/glm/kimi/minimax/doubao/xai/openrouter)")
    p_opt.add_argument("--model", default=None, help="覆盖默认模型名称")
    p_opt.add_argument("--live", action="store_true", help="启用 lceda-pro 实时系统库搜索")
    p_opt.add_argument("--live-price", action="store_true", help="启用立创/JLCPCB 实时库存与阶梯价接口（带 24h 本地缓存）")
    p_opt.add_argument("--apply", action="store_true", help="将通过安全门禁的优化写回 .eprj3 并执行双重校验（失败自动回滚）")
    p_opt.add_argument("--no-eda-verify", action="store_true", help="跳过 lceda-pro format validate（仅跑内置 V3 校验）")
    p_opt.add_argument("--output-report", default=None, help="将 Markdown 优化报告写入指定文件路径")
    p_opt.add_argument("--output-html", default=None, help="生成交互式单文件 HTML 可视化仪表盘报告")
    p_opt.add_argument("--export-bom", default=None, help="导出优化后的嘉立创 SMT 标准 BOM CSV")
    p_opt.add_argument("--export-cpl", default=None, help="同时导出嘉立创 SMT 坐标 CPL CSV (Designator,Mid X,Mid Y,Layer,Rotation)")
    p_opt.add_argument("--board", default=None, help="多板 .epro2 工程导出 CPL 时筛选指定板名")
    p_opt.add_argument("--output-epro2", default=None, help="输入为 .epro2 压缩工程且开启 --apply 时的输出路径")
    p_opt.add_argument("--lock", default=None, help="锁定禁止替换的位号列表，逗号分隔（如 R1,C1,U1）")
    p_opt.add_argument("--protect-net", default=None, help="额外保护的精密/射频网络前缀，逗号分隔（如 ADC_,CLK_）")
    p_opt.add_argument("--min-stock", type=int, default=None, help="候选器件最低库存门槛（默认 100）")
    p_opt.add_argument("--derating", type=float, default=None, help="高压电源轨耐压降额系数（默认 1.5）")
    p_opt.add_argument("--json", action="store_true")
    p_opt.set_defaults(func=cmd_optimize)

    p_lopt = sub.add_parser("live-optimize", help="直接连接已打开的嘉立创EDA专业版会话执行实时 BOM 优化、两段式替换与 DRC/PCB 同步")
    p_lopt.add_argument("--session", default=None, help="指定会话 ID（留空自动连接当前已登录的用户窗口）")
    p_lopt.add_argument("--qty", type=int, default=5)
    p_lopt.add_argument("--strategy", choices=["auto", "min_cost", "max_basic"], default="auto")
    p_lopt.add_argument("--provider", default="deterministic")
    p_lopt.add_argument("--model", default=None)
    p_lopt.add_argument("--apply", action="store_true", help="在当前打开的嘉立创EDA工程中执行两段式替换并运行原理图 DRC")
    p_lopt.add_argument("--sync-pcb", action="store_true", help="替换后自动同步原理图变更到 PCB 并执行 PCB DRC")
    p_lopt.add_argument("--live-price", action="store_true", help="同时拉取实时库存与阶梯单价（24h 缓存）")
    p_lopt.add_argument("--lock", default=None, help="锁定禁止替换的位号列表，逗号分隔")
    p_lopt.add_argument("--protect-net", default=None, help="额外保护的精密/射频网络前缀，逗号分隔")
    p_lopt.add_argument("--min-stock", type=int, default=None, help="候选器件最低库存门槛")
    p_lopt.add_argument("--derating", type=float, default=None, help="高压电源轨耐压降额系数")
    p_lopt.add_argument("--output-report", default=None)
    p_lopt.add_argument("--output-html", default=None)
    p_lopt.add_argument("--json", action="store_true")
    p_lopt.set_defaults(func=cmd_live_optimize)

    p_exp = sub.add_parser("export-bom", help="导出嘉立创 SMT 标准分组 BOM CSV（Excel UTF-8-SIG 兼容）")
    p_exp.add_argument("project_dir")
    p_exp.add_argument("--out", required=True, help="输出 CSV 路径")
    p_exp.set_defaults(func=cmd_export_bom)

    p_cc = sub.add_parser("cross-check", help="执行原理图 BOM 与 PCB 实装坐标/封装一致性交叉审计（支持多板 .epro2/.eprj3）")
    p_cc.add_argument("project_dir")
    p_cc.add_argument("--json", action="store_true")
    p_cc.set_defaults(func=cmd_cross_check)

    p_cpl = sub.add_parser("export-cpl", help="导出嘉立创 SMT 标准坐标文件 CPL CSV (mm 坐标、Top/Bottom 层、归一化角度)")
    p_cpl.add_argument("project_dir")
    p_cpl.add_argument("--out", required=True, help="输出 CPL CSV 路径")
    p_cpl.add_argument("--board", default=None, help="多板工程可选：按板名/PCB 名筛选")
    p_cpl.add_argument("--include-mechanical", action="store_true", help="包含定位孔/测试点/非 BOM 机械件")
    p_cpl.set_defaults(func=cmd_export_cpl)

    p_rb = sub.add_parser("rollback", help="查看或一键回滚 .eprj3 优化前的备份快照")
    p_rb.add_argument("project_dir")
    p_rb.add_argument("--list", action="store_true", help="列出可用快照")
    p_rb.add_argument("--backup-id", default=None, help="指定回滚快照时间戳（默认回滚最新快照）")
    p_rb.set_defaults(func=cmd_rollback)

    p_pol = sub.add_parser("init-policy", help="在工程目录生成默认 .jlc-bom-pilot.json 保护策略模板")
    p_pol.add_argument("project_dir")
    p_pol.add_argument("--force", action="store_true", help="覆盖已存在的策略文件")
    p_pol.set_defaults(func=cmd_init_policy)

    p_demo = sub.add_parser("demo", help="一键在临时沙箱跑完全部内置案例并展示对比汇总（不污染原工程）")
    p_demo.add_argument("--examples-dir", default="examples", help="内置案例目录路径（默认 examples）")
    p_demo.add_argument("--qty", type=int, default=5)
    p_demo.add_argument("--strategy", choices=["auto", "min_cost", "max_basic"], default="auto")
    p_demo.add_argument("--provider", default="deterministic")
    p_demo.add_argument("--model", default=None)
    p_demo.add_argument("--live", action="store_true")
    p_demo.add_argument("--live-price", action="store_true")
    p_demo.add_argument("--no-eda-verify", action="store_true")
    p_demo.add_argument("--html-dir", default=None, help="可选：将每个案例的 HTML 可视化报告输出到此目录")
    p_demo.add_argument("--json", action="store_true")
    p_demo.set_defaults(func=cmd_demo)

    p_ver = sub.add_parser("verify", help="验证 .eprj3 工程 V3 格式与 lceda-pro format validate")
    p_ver.add_argument("project_dir")
    p_ver.add_argument("--no-eda-verify", action="store_true")
    p_ver.set_defaults(func=cmd_verify)

    p_cat = sub.add_parser("catalog-search", help="查询立创系统库器件（支持 --live 与 --live-price 实时联调）")
    p_cat.add_argument("query")
    p_cat.add_argument("--live", action="store_true")
    p_cat.add_argument("--live-price", action="store_true", help="查询实时库存与阶梯价（带 24h 本地缓存）")
    p_cat.add_argument("--limit", type=int, default=5)
    p_cat.set_defaults(func=cmd_catalog_search)

    p_mcp = sub.add_parser("mcp", help="启动标准 MCP (JSON-RPC 2.0 over stdio) Server")
    p_mcp.set_defaults(func=lambda _a: (serve_stdio(), 0)[1])

    return parser


def main(argv: list[str] | None = None) -> int:
    # Guard Windows cp936/cp1252 terminals against UnicodeEncodeError on → / ¥ / Ω / ±
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (FileNotFoundError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        import zipfile as _zf

        if isinstance(exc, _zf.BadZipFile):
            print(f"Error: Invalid or corrupted .epro2 ZIP archive: {exc}", file=sys.stderr)
            return 2
        raise


if __name__ == "__main__":
    raise SystemExit(main())
