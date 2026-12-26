"""Automated same-task multi-vendor LLM compatibility benchmark for JLC-BOM-Pilot.

Runs all 4 benchmark .eprj3 cases across every configured global model vendor
in isolated temporary copies, verifies strict electrical safety + cost + V3 format
acceptance criteria, saves full JSON traces, and writes `COMPATIBILITY_REPORT.md`.

Usage:
    python -m eval.run_matrix --config eval/models.example.json --only-configured
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from jlc_bom_pilot.agent.optimizer import BomOptimizationAgent
from jlc_bom_pilot.llm.providers import PROVIDER_REGISTRY, MultiProviderLlmClient, load_dotenv
from jlc_bom_pilot.models import OptimizationResult


def evaluate_case_assertions(case_name: str, res: OptimizationResult) -> tuple[bool, list[str]]:
    """Strict automated pass/fail assertions for each benchmark case."""
    errs: list[str] = []
    if not res.applied:
        errs.append("Patch was not applied cleanly")
    if res.verification is None or not res.verification.passed:
        errs.append("Post-write verification gate failed")

    by_des = {p.designator: p for p in res.proposals}

    if "case1" in case_name:
        if res.cost_after.basic_coverage_pct < 85.0:
            errs.append(f"Basic coverage {res.cost_after.basic_coverage_pct}% < 85%")
        fee_drop = (
            (res.feeder_fee_saved_cny / res.cost_before.smt_feeder_fee_cny * 100.0)
            if res.cost_before.smt_feeder_fee_cny > 0
            else 0.0
        )
        if fee_drop < 70.0:
            errs.append(f"SMT feeder fee reduction {fee_drop:.1f}% < 70%")
        if by_des.get("U1") and by_des["U1"].action != "keep":
            errs.append("MCU U1 must be kept")

    elif "case2" in case_name:
        c1 = by_des.get("C1")
        if c1 is None or c1.action != "keep":
            errs.append("20V VBUS 0603 cap C1 MUST be kept (10V/25V Basic candidates are unsafe)")
        c2 = by_des.get("C2")
        if c2 is None or not c2.target_part or c2.target_part.lcsc_part != "C440198":
            errs.append("C2 (0805 50V on 20V rail) should upgrade to Basic C440198 (50V)")
        c3 = by_des.get("C3")
        if c3 is None or not c3.target_part or c3.target_part.lcsc_part != "C307331":
            errs.append("C3 (0402 50V X7R on 20V rail) should upgrade to Basic C307331 (50V)")

    elif "case3" in case_name:
        if res.cost_after.unknown_or_fake_count != 0:
            errs.append("Community fake C9900003397 was not eliminated")
        if res.cost_after.out_of_stock_count != 0:
            errs.append("Out-of-stock parts were not fully replaced")
        for des in ("R3", "R4", "R5"):
            p = by_des.get(des)
            if p is None or not p.target_part or p.target_part.lcsc_part != "C25744":
                errs.append(f"{des} was not consolidated into Basic C25744")

    elif "case4" in case_name:
        d1 = by_des.get("D1")
        if d1 is None or not d1.target_part or d1.target_part.lcsc_part != "C8678":
            errs.append("D1 (3A 40V SS34) must upgrade to Basic SS34 C8678, NOT 1A SS14 C2480")
        c3 = by_des.get("C3")
        if c3 is None or c3.action != "keep":
            errs.append("C3 (0603 10uF 50V on 24V rail) MUST be kept (no 50V Basic in 0603)")
        c1 = by_des.get("C1")
        if c1 is None or not c1.target_part or c1.target_part.lcsc_part != "C440198":
            errs.append("C1 (0805 10uF 50V on 24V rail) should upgrade to Basic C440198")

    return len(errs) == 0, errs


def run_matrix(
    config_path: Path,
    only_configured: bool = True,
    output_md: Path = ROOT / "COMPATIBILITY_REPORT.md",
) -> dict[str, Any]:
    load_dotenv(ROOT / ".env")
    cfg = json.loads(config_path.read_text(encoding="utf-8"))
    board_qty = int(cfg.get("board_qty", 5))
    use_live = bool(cfg.get("use_live_eda", False))
    use_live_pricing = bool(cfg.get("use_live_pricing", False))
    verify_with_eda = bool(cfg.get("verify_with_eda", True))
    cases = [str(c) for c in cfg.get("cases", [])]
    targets = [t for t in cfg.get("targets", []) if t.get("enabled", True)]

    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_dir = ROOT / "eval" / "runs" / ts
    run_dir.mkdir(parents=True, exist_ok=True)

    summary_rows: list[dict[str, Any]] = []

    for tgt in targets:
        provider = str(tgt["provider"]).strip().lower()
        if provider not in PROVIDER_REGISTRY:
            raise ValueError(f"Unsupported provider '{provider}' in {config_path}")
        model = tgt.get("model")
        spec = PROVIDER_REGISTRY[provider]
        vendor_label = str(tgt.get("vendor") or spec.vendor)
        has_custom_key_env = bool(tgt.get("api_key_env"))
        custom_key = os.environ.get(str(tgt["api_key_env"]), "") if has_custom_key_env else None
        custom_base = tgt.get("base_url")
        client = MultiProviderLlmClient(
            provider=provider,
            model=model,
            api_key=custom_key,
            base_url=custom_base,
        )
        # If an explicit api_key_env was configured but is unset, do NOT silently fall back to another env var
        if has_custom_key_env and not custom_key:
            client.api_key = ""
        if only_configured and not client.is_configured():
            summary_rows.append(
                {
                    "vendor": vendor_label,
                    "provider": provider,
                    "model": client.model,
                    "status": "SKIPPED (API key not set)",
                    "passed_cases": 0,
                    "total_cases": len(cases),
                    "avg_savings_cny": 0.0,
                    "total_ms": 0,
                    "cases": [],
                }
            )
            continue

        case_results: list[dict[str, Any]] = []
        passed_count = 0
        total_savings = 0.0
        total_ms = 0

        for case_rel in cases:
            src_dir = (ROOT / case_rel).resolve()
            case_name = src_dir.name
            with tempfile.TemporaryDirectory() as td:
                work_dir = Path(td) / case_name
                shutil.copytree(src_dir, work_dir)
                try:
                    agent = BomOptimizationAgent(
                        provider=provider,
                        model=model,
                        api_key=custom_key,
                        base_url=custom_base,
                        use_live_eda=use_live,
                        use_live_pricing=use_live_pricing,
                    )
                    res = agent.optimize(
                        work_dir,
                        board_qty=board_qty,
                        apply=True,
                        verify_with_eda=verify_with_eda,
                    )
                    ok, errs = evaluate_case_assertions(case_name, res)
                    if ok:
                        passed_count += 1
                    total_savings += res.savings_cny
                    total_ms += res.duration_ms
                    case_results.append(
                        {
                            "case": case_name,
                            "passed": ok,
                            "errors": errs,
                            "basic_before_pct": res.cost_before.basic_coverage_pct,
                            "basic_after_pct": res.cost_after.basic_coverage_pct,
                            "feeder_fee_saved_cny": res.feeder_fee_saved_cny,
                            "savings_cny": res.savings_cny,
                            "duration_ms": res.duration_ms,
                            "react_retries": sum(p.retry_count for p in res.proposals),
                        }
                    )
                    vendor_slug = "".join(ch if ch.isalnum() else "_" for ch in vendor_label.lower()).strip("_")
                    model_slug = "".join(ch if ch.isalnum() else "_" for ch in client.model.lower()).strip("_")[:40]
                    (run_dir / f"{vendor_slug}_{model_slug}_{case_name}.json").write_text(
                        json.dumps(res.to_dict(), ensure_ascii=False, indent=2),
                        encoding="utf-8",
                    )
                except Exception as exc:
                    case_results.append(
                        {
                            "case": case_name,
                            "passed": False,
                            "errors": [str(exc)],
                            "savings_cny": 0.0,
                            "duration_ms": 0,
                        }
                    )

        all_ok = passed_count == len(cases)
        summary_rows.append(
            {
                "vendor": vendor_label,
                "provider": provider,
                "model": client.model,
                "status": "PASS" if all_ok else f"PARTIAL ({passed_count}/{len(cases)})",
                "passed_cases": passed_count,
                "total_cases": len(cases),
                "avg_savings_cny": round(total_savings / max(1, len(cases)), 2),
                "total_ms": total_ms,
                "cases": case_results,
            }
        )

    verified_vendors = [
        r["vendor"]
        for r in summary_rows
        if r["provider"] != "deterministic" and r["passed_cases"] == r["total_cases"]
    ]

    report_lines = [
        "# JLC-BOM-Pilot 全球多模型厂商同任务兼容性实测报告",
        "",
        f"- **评测时间 (UTC)**：`{ts}`",
        f"- **测试工程集**：`{', '.join(Path(c).name for c in cases)}`（同一代码版本、同一组 {len(cases)} 个 `.eprj3` 样例）",
        f"- **已通过全部 {len(cases)} 项验收的模型厂商数**：**{len(verified_vendors)}**（{', '.join(verified_vendors) if verified_vendors else '尚未配置在线模型 API Key，当前仅完成本地基线验证'}）",
        f"- **详细 Trace 归档目录**：`eval/runs/{ts}/`",
        "",
        "## 厂商实测总览",
        "",
        "| 厂商 (Vendor) | Provider | 模型 (Model) | 状态 | 通过案例 | 平均节省 (5片) | 总耗时 (ms) |",
        "| :--- | :--- | :--- | :--- | :---: | ---: | ---: |",
    ]
    for r in summary_rows:
        report_lines.append(
            f"| {r['vendor']} | `{r['provider']}` | `{r['model']}` | **{r['status']}** | "
            f"{r['passed_cases']}/{r['total_cases']} | ¥{r['avg_savings_cny']:.2f} | {r['total_ms']} |"
        )

    report_lines.extend(
        [
            "",
            "## 如何复现与扩展实测厂商",
            "",
            "1. 复制 `.env.example` 为 `.env`，填入你拥有的全球模型厂商 API Key（支持最多 10 家：OpenAI / Anthropic / Google / DeepSeek / Qwen / GLM / Kimi / MiniMax / Doubao / xAI，亦支持 OpenRouter）。",
            "2. 运行以下命令一键执行同任务矩阵实测并刷新本报告：",
            "",
            "```bash",
            "python -m eval.run_matrix --config eval/models.example.json --only-configured",
            "```",
            "",
        ]
    )

    output_md.write_text("\n".join(report_lines), encoding="utf-8")
    summary_payload = {
        "timestamp": ts,
        "verified_global_vendors": verified_vendors,
        "rows": summary_rows,
    }
    (run_dir / "summary.json").write_text(json.dumps(summary_payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary_payload


def main() -> int:
    parser = argparse.ArgumentParser(description="Run JLC-BOM-Pilot multi-vendor compatibility matrix")
    parser.add_argument("--config", default=str(ROOT / "eval" / "models.example.json"))
    parser.add_argument("--only-configured", action="store_true", help="Skip vendors without configured API keys")
    parser.add_argument("--output", default=str(ROOT / "COMPATIBILITY_REPORT.md"))
    args = parser.parse_args()
    summary = run_matrix(Path(args.config), only_configured=args.only_configured, output_md=Path(args.output))
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
