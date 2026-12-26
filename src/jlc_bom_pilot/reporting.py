"""Interactive HTML dashboard, inline SVG cost curves, and JLCPCB SMT BOM CSV exporter."""

from __future__ import annotations

import csv
import html
import json
from collections import defaultdict
from pathlib import Path
from typing import Any

from jlc_bom_pilot.models import BomComponent, CatalogPart, OptimizationResult, ReplacementProposal
from jlc_bom_pilot.supply_chain.cost_model import (
    DEFAULT_EXTENDED_FEEDER_FEE_CNY,
    compute_cost_breakdown,
)
from jlc_bom_pilot.supply_chain.electrical_rules import normalize_package


def _safe_json_for_script(obj: Any) -> str:
    """Serialize JSON safely for inline <script> blocks without XSS script-breakout vectors."""
    raw = json.dumps(obj, ensure_ascii=False)
    return (
        raw.replace("</", "<\\/")
        .replace("<!--", "<\\!--")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def compute_volume_cost_curve(
    before_components: list[BomComponent],
    after_components: list[BomComponent],
    catalog_by_lcsc: dict[str, CatalogPart],
    volumes: tuple[int, ...] = (5, 20, 100, 500),
    feeder_fee_cny: float = DEFAULT_EXTENDED_FEEDER_FEE_CNY,
) -> list[dict[str, Any]]:
    """Compute SMT + BOM total cost comparison across prototype to pilot production volumes."""
    curve: list[dict[str, Any]] = []
    for qty in volumes:
        b = compute_cost_breakdown(before_components, catalog_by_lcsc, board_qty=qty, feeder_fee_per_extended_cny=feeder_fee_cny)
        a = compute_cost_breakdown(after_components, catalog_by_lcsc, board_qty=qty, feeder_fee_per_extended_cny=feeder_fee_cny)
        saved = round(b.total_estimated_cny - a.total_estimated_cny, 2)
        pct = round((saved / b.total_estimated_cny * 100.0) if b.total_estimated_cny > 0 else 0.0, 1)
        curve.append(
            {
                "board_qty": qty,
                "before_total_cny": b.total_estimated_cny,
                "after_total_cny": a.total_estimated_cny,
                "before_feeder_cny": b.smt_feeder_fee_cny,
                "after_feeder_cny": a.smt_feeder_fee_cny,
                "saved_cny": saved,
                "saved_pct": pct,
            }
        )
    return curve


def export_jlc_smt_bom_csv(
    components: list[BomComponent],
    output_path: str | Path,
    proposals: list[ReplacementProposal] | None = None,
    include_avl: bool = False,
) -> dict[str, Any]:
    """Export JLCPCB / 嘉立创 SMT standard BOM CSV grouped by identical LCSC part & footprint.

    Uses UTF-8 with BOM (`utf-8-sig`) so Excel opens Chinese characters cleanly.
    """
    avl_by_lcsc: dict[str, list[str]] = {}
    if include_avl and proposals:
        for p in proposals:
            final_lcsc = (p.target_part.lcsc_part if p.target_part else p.original_lcsc).strip().upper()
            if final_lcsc and p.alternate_parts and final_lcsc not in avl_by_lcsc:
                avl_by_lcsc[final_lcsc] = [ap.lcsc_part for ap in p.alternate_parts[:2]]

    grouped: dict[tuple[str, str, str], list[BomComponent]] = defaultdict(list)
    for c in components:
        if not c.add_into_bom:
            continue
        lcsc = (c.lcsc_part or "").strip().upper()
        fp = normalize_package(c.package or c.footprint_name)
        comment = (c.value or c.name or "").strip()
        # Same LCSC part + footprint MUST consolidate into one JLCPCB SMT BOM line
        # regardless of spelling differences ('10k' vs '10kΩ')
        key = (lcsc, fp, "" if lcsc else comment)
        grouped[key].append(c)

    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    rows_written = 0
    header = [
        "Comment",
        "Designator",
        "Footprint",
        "LCSC Part #",
        "JLCPCB Part Class",
        "Manufacturer",
        "Manufacturer Part",
        "Quantity",
    ]
    if include_avl:
        header.append("Backup LCSC (AVL)")

    with out.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(header)
        for (lcsc, fp, comment), items in sorted(grouped.items(), key=lambda kv: kv[1][0].designator):
            designators = ",".join(sorted(i.designator for i in items))
            rep = items[0]
            row = [
                comment or rep.value or rep.name,
                designators,
                fp or rep.footprint_name or rep.package,
                lcsc,
                rep.jlc_part_class,
                rep.manufacturer,
                rep.manufacturer_part,
                len(items),
            ]
            if include_avl:
                row.append(" / ".join(avl_by_lcsc.get(lcsc, [])))
            writer.writerow(row)
            rows_written += 1

    bom_total = sum(len(items) for items in grouped.values())
    return {"output_path": str(out.resolve()), "bom_groups": rows_written, "total_components": bom_total}


def _render_volume_svg(curve_rows: list[dict[str, Any]]) -> str:
    """Render a zero-dependency responsive inline SVG cost comparison chart."""
    if len(curve_rows) < 2:
        return ""
    w, h = 680, 195
    pad_l, pad_r, pad_t, pad_b = 64, 24, 24, 34
    plot_w = w - pad_l - pad_r
    plot_h = h - pad_t - pad_b
    max_y = max((max(r["before_total_cny"], r["after_total_cny"]) for r in curve_rows), default=100.0)
    max_y = max(max_y * 1.12, 10.0)
    n = len(curve_rows)

    def _xy(idx: int, val: float) -> tuple[float, float]:
        x = pad_l + (plot_w * idx / max(1, n - 1))
        y = pad_t + plot_h * (1.0 - max(0.0, val) / max_y)
        return round(x, 1), round(y, 1)

    grid_lines: list[str] = []
    for step in range(4):
        frac = step / 3.0
        yv = max_y * (1.0 - frac)
        yp = round(pad_t + plot_h * frac, 1)
        grid_lines.append(
            f'<line x1="{pad_l}" y1="{yp}" x2="{w - pad_r}" y2="{yp}" stroke="#1f2937" stroke-dasharray="3 3" />'
            f'<text x="{pad_l - 8}" y="{yp + 4}" text-anchor="end" font-size="10" fill="#9ca3af">¥{yv:.0f}</text>'
        )

    before_pts: list[str] = []
    after_pts: list[str] = []
    markers: list[str] = []
    x_labels: list[str] = []
    for idx, r in enumerate(curve_rows):
        bx, by = _xy(idx, r["before_total_cny"])
        ax, ay = _xy(idx, r["after_total_cny"])
        before_pts.append(f"{bx},{by}")
        after_pts.append(f"{ax},{ay}")
        markers.append(
            f'<circle cx="{bx}" cy="{by}" r="4" fill="#94a3b8" />'
            f'<circle cx="{ax}" cy="{ay}" r="4.5" fill="#22c55e" stroke="#0b1120" stroke-width="1.5" />'
        )
        x_labels.append(
            f'<text x="{ax}" y="{h - 10}" text-anchor="middle" font-size="11" fill="#cbd5e1">{r["board_qty"]} 片</text>'
        )

    return f"""
    <div class="svg-wrap">
      <svg viewBox="0 0 {w} {h}" role="img" aria-label="多批量 SMT 总成本对比曲线">
        {''.join(grid_lines)}
        <polyline fill="none" stroke="#94a3b8" stroke-width="2.2" stroke-dasharray="6 4" points="{' '.join(before_pts)}" />
        <polyline fill="none" stroke="#22c55e" stroke-width="2.8" points="{' '.join(after_pts)}" />
        {''.join(markers)}
        {''.join(x_labels)}
        <g transform="translate({pad_l + 6}, 12)">
          <line x1="0" y1="0" x2="18" y2="0" stroke="#94a3b8" stroke-width="2.2" stroke-dasharray="5 3" />
          <text x="24" y="4" font-size="11" fill="#cbd5e1">优化前总成本</text>
          <line x1="112" y1="0" x2="130" y2="0" stroke="#22c55e" stroke-width="2.8" />
          <text x="136" y="4" font-size="11" fill="#86efac">优化后总成本</text>
        </g>
      </svg>
    </div>
    """


def _build_export_bom_payload(
    proposals: list[ReplacementProposal],
    components: list[BomComponent] | None = None,
) -> list[dict[str, Any]]:
    """Build grouped optimized BOM data for one-click client-side CSV download & copy."""
    comp_by_doc_prim: dict[tuple[str, str], BomComponent] = {}
    comp_by_prim: dict[str, BomComponent] = {}
    if components:
        for c in components:
            if c.doc_uuid:
                comp_by_doc_prim[(c.doc_uuid, c.primitive_id)] = c
            comp_by_prim[c.primitive_id] = c

    grouped: dict[tuple[str, str, str], dict[str, Any]] = {}
    for p in proposals:
        if p.target_part and p.action in {"replace", "consolidate"} and p.safety.passed:
            lcsc = p.target_part.lcsc_part.strip().upper()
            jlc_cls = p.target_part.jlc_part_class
            mfr = p.target_part.manufacturer
            mpn = p.target_part.manufacturer_part or p.target_part.display_title
            val = p.target_part.value or p.original_value
            fp = normalize_package(p.target_part.package or p.target_part.footprint_name) or p.original_package
        else:
            orig_c = comp_by_doc_prim.get((p.doc_uuid, p.primitive_id)) or comp_by_prim.get(p.primitive_id)
            lcsc = (p.original_lcsc or "").strip().upper()
            jlc_cls = p.original_class
            mfr = orig_c.manufacturer if orig_c else ""
            mpn = orig_c.manufacturer_part if orig_c else ""
            val = p.original_value
            fp = p.original_package
        avl = " / ".join(ap.lcsc_part for ap in p.alternate_parts[:2])
        key = (lcsc, fp, "" if lcsc else val)
        if key not in grouped:
            grouped[key] = {
                "comment": val,
                "designators": [p.designator],
                "footprint": fp,
                "lcsc": lcsc,
                "jlc_class": jlc_cls,
                "manufacturer": mfr,
                "mpn": mpn,
                "avl": avl,
            }
        else:
            grouped[key]["designators"].append(p.designator)
            if not grouped[key]["avl"] and avl:
                grouped[key]["avl"] = avl

    rows: list[dict[str, Any]] = []
    for item in sorted(grouped.values(), key=lambda r: r["designators"][0]):
        des_sorted = sorted(item["designators"])
        rows.append(
            {
                "comment": item["comment"],
                "designator": ",".join(des_sorted),
                "footprint": item["footprint"],
                "lcsc": item["lcsc"],
                "jlc_class": item["jlc_class"],
                "manufacturer": item["manufacturer"],
                "mpn": item["mpn"],
                "qty": len(des_sorted),
                "avl": item["avl"],
            }
        )
    return rows


def render_html_dashboard(
    result: OptimizationResult,
    volume_curve: list[dict[str, Any]] | None = None,
    components: list[BomComponent] | None = None,
) -> str:
    """Generate a self-contained interactive dark-mode engineering dashboard HTML report."""
    b = result.cost_before
    a = result.cost_after
    blocked_total = sum(len(p.rejected_candidates) for p in result.proposals)
    fee_pct = round(
        (result.feeder_fee_saved_cny / b.smt_feeder_fee_cny * 100.0) if b.smt_feeder_fee_cny > 0 else 0.0,
        1,
    )

    curve_rows = volume_curve or [
        {
            "board_qty": b.board_qty,
            "before_total_cny": b.total_estimated_cny,
            "after_total_cny": a.total_estimated_cny,
            "saved_cny": result.savings_cny,
            "saved_pct": round(result.savings_cny / max(0.01, b.total_estimated_cny) * 100.0, 1),
        }
    ]
    max_cost = max((max(r["before_total_cny"], r["after_total_cny"]) for r in curve_rows), default=100.0) or 100.0
    svg_chart_html = _render_volume_svg(curve_rows)

    curve_html_parts: list[str] = []
    for r in curve_rows:
        bw = max(4.0, r["before_total_cny"] / max_cost * 100.0)
        aw = max(4.0, r["after_total_cny"] / max_cost * 100.0)
        if r["saved_cny"] >= 0:
            save_cls = "vol-save"
            save_txt = f"省 ¥{r['saved_cny']:.2f} ({r['saved_pct']:.1f}%)"
        else:
            save_cls = "vol-save neg"
            save_txt = f"增 ¥{abs(r['saved_cny']):.2f} (+{abs(r['saved_pct']):.1f}%)"
        curve_html_parts.append(
            f"""
            <div class="vol-row">
              <div class="vol-label">{r['board_qty']} 片</div>
              <div class="vol-bars">
                <div class="bar-track"><div class="bar before" style="width:{bw:.1f}%">优化前 ¥{r['before_total_cny']:.2f}</div></div>
                <div class="bar-track"><div class="bar after" style="width:{aw:.1f}%">优化后 ¥{r['after_total_cny']:.2f}</div></div>
              </div>
              <div class="{save_cls}">{save_txt}</div>
            </div>
            """
        )

    health_kpi_html = ""
    if result.health_before is not None and result.health_after is not None:
        hb, ha = result.health_before, result.health_after
        delta_h = round(ha.score - hb.score, 1)
        grade_cls = {"A": "ok", "B": "ok", "C": "warn", "D": "warn", "F": "danger"}.get(ha.grade, "neutral")
        health_kpi_html = f"""
        <div class="kpi">
          <div class="kpi-title">供应链健康评分 (Health Score)</div>
          <div class="kpi-val">{hb.score:.0f} → {ha.score:.0f} <span class="badge {grade_cls}">Grade {html.escape(ha.grade)}</span></div>
          <div class="kpi-sub">提升 {delta_h:+.1f} 分（基础库 {ha.basic_score:.0f}/30 · 零风险 {ha.risk_free_score:.0f}/25 · AVL {ha.avl_redundancy_score:.0f}/15）</div>
        </div>
        """

    cross_pkg_html = ""
    if result.cross_package_hints:
        hint_cards = []
        for h in result.cross_package_hints:
            des_str = ", ".join(h.get("designators", []))
            hint_cards.append(
                f"""
                <div class="hint-item">
                  <span class="badge warn">跨封装建议</span>
                  <strong>{html.escape(des_str)}</strong>
                  <code>{html.escape(str(h.get('original_lcsc', '')))}</code> ({html.escape(str(h.get('original_package', '')))})
                  → <code>{html.escape(str(h.get('suggested_lcsc', '')))}</code> ({html.escape(str(h.get('suggested_package', '')))})
                  <span class="badge ok">预计省 ¥{float(h.get('estimated_feeder_saved_cny', 20.0)):.0f}</span>
                  <div class="hint-reason">{html.escape(str(h.get('note', '')))}</div>
                </div>
                """
            )
        cross_pkg_html = f"""
        <section class="card">
          <h2>跨封装改板降本建议（仅提示，不自动修改焊盘）</h2>
          {''.join(hint_cards)}
        </section>
        """

    blocked_cards: list[str] = []
    for p in result.proposals:
        for rej in p.rejected_candidates:
            reasons = "；".join(rej.get("hard_failures", []))
            blocked_cards.append(
                f"""
                <div class="guard-item">
                  <span class="badge danger">BLOCKED</span>
                  <strong>{html.escape(p.designator)}</strong> 拦截危险候选
                  <code>{html.escape(str(rej.get('lcsc_part', '')))}</code>
                  ({html.escape(str(rej.get('jlc_part_class', '')))}, {html.escape(str(rej.get('voltage_rating', '-')))})
                  <div class="guard-reason">{html.escape(reasons)}</div>
                </div>
                """
            )
    if not blocked_cards:
        blocked_cards.append('<div class="muted">本工程无危险候选触发拦截。</div>')

    table_rows: list[str] = []
    for p in result.proposals:
        if p.target_part:
            t = p.target_part
            stock_info = f"库存 {t.stock:,} · ¥{t.unit_price_cny:.4f}"
            tgt = (
                f"<code>{html.escape(t.lcsc_part)}</code> "
                f"<span class='sub'>{html.escape(t.jlc_part_class)} | {html.escape(stock_info)}</span>"
            )
        else:
            tgt = "—"
        if p.alternate_parts:
            avl_chips = " ".join(
                f"<code>{html.escape(ap.lcsc_part)}</code>"
                for ap in p.alternate_parts[:2]
            )
            avl_sub = " · ".join(
                f"{ap.jlc_part_class.split()[0]} {ap.stock:,}"
                for ap in p.alternate_parts[:2]
            )
            avl_cell = f"{avl_chips}<div class='sub'>{html.escape(avl_sub)}</div>"
        else:
            avl_cell = "<span class='muted'>—</span>"

        be_html = ""
        if p.breakeven_qty is not None:
            be_html = f"<div class='sub'>盈亏平衡点：{p.breakeven_qty} 片</div>"

        act_cls = {
            "replace": "ok",
            "consolidate": "purple",
            "keep": "neutral",
            "flag_manual": "warn",
        }.get(p.action, "neutral")
        rej_badge = (
            f"<span class='badge danger'>拦截 {len(p.rejected_candidates)} 项</span>"
            if p.rejected_candidates
            else "<span class='badge ok'>PASS</span>"
        )
        table_rows.append(
            f"""
            <tr data-action="{html.escape(p.action)}" data-blocked="{'1' if p.rejected_candidates else '0'}">
              <td><strong>{html.escape(p.designator)}</strong><div class="sub">{html.escape(p.unique_id)}</div></td>
              <td><span class="badge {act_cls}">{html.escape(p.action)}</span>{be_html}</td>
              <td><code>{html.escape(p.original_lcsc)}</code><div class="sub">{html.escape(p.original_class)}</div></td>
              <td>{tgt}</td>
              <td>{avl_cell}</td>
              <td>{html.escape(p.original_value)} / {html.escape(p.original_package)}</td>
              <td>{rej_badge}</td>
              <td>{html.escape(p.reason)}</td>
            </tr>
            """
        )

    ver_html = ""
    if result.verification:
        items = []
        for c in result.verification.checks:
            bcls = "ok" if c.passed else "danger"
            items.append(
                f"<li><span class='badge {bcls}'>{'PASS' if c.passed else 'FAIL'}</span> "
                f"<code>{html.escape(c.name)}</code> (errors={len(c.errors)}, warnings={len(c.warnings)})</li>"
            )
        ver_html = f"""
        <section class="card">
          <h2>四、 回写后双重工程门禁验证</h2>
          <ul class="ver-list">{''.join(items)}</ul>
          <div class="sub">备份快照：{html.escape(str(result.verification.backup_dir or 'N/A'))} | 回滚触发：{result.verification.rolled_back}</div>
        </section>
        """

    pricing_src = (result.pricing_summary or {}).get("source", "builtin_snapshot")
    savings_label = f"¥{result.savings_cny:.2f}" if result.savings_cny >= 0 else f"-¥{abs(result.savings_cny):.2f}"
    export_rows_json = _safe_json_for_script(_build_export_bom_payload(result.proposals, components=components))

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>JLC-BOM-Pilot 供应链优化可视化报告</title>
<style>
  :root {{ --bg:#0b1120; --panel:#111827; --border:#1f2937; --text:#e5e7eb; --muted:#9ca3af; --accent:#38bdf8; --green:#22c55e; --red:#ef4444; --amber:#f59e0b; --purple:#a855f7; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif; background:var(--bg); color:var(--text); line-height:1.55; }}
  .wrap {{ max-width:1280px; margin:0 auto; padding:28px 20px 56px; }}
  header {{ display:flex; flex-wrap:wrap; justify-content:space-between; align-items:flex-end; gap:12px; border-bottom:1px solid var(--border); padding-bottom:16px; margin-bottom:22px; }}
  h1 {{ margin:0; font-size:24px; color:#f8fafc; }}
  h2 {{ margin:0 0 14px; font-size:17px; color:#f1f5f9; }}
  .tag {{ display:inline-block; font-size:12px; padding:3px 9px; border-radius:999px; background:#1e293b; color:var(--accent); border:1px solid #334155; }}
  .kpis {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(215px,1fr)); gap:14px; margin-bottom:22px; }}
  .kpi {{ background:var(--panel); border:1px solid var(--border); border-radius:12px; padding:16px; }}
  .kpi-title {{ font-size:12px; color:var(--muted); text-transform:uppercase; letter-spacing:.04em; }}
  .kpi-val {{ font-size:24px; font-weight:700; margin-top:6px; color:#f8fafc; display:flex; align-items:center; gap:8px; flex-wrap:wrap; }}
  .kpi-sub {{ font-size:12px; color:var(--green); margin-top:4px; }}
  .card {{ background:var(--panel); border:1px solid var(--border); border-radius:12px; padding:18px; margin-bottom:18px; }}
  .svg-wrap {{ background:#0f172a; border:1px solid var(--border); border-radius:8px; padding:10px; margin-bottom:14px; }}
  .svg-wrap svg {{ width:100%; height:auto; max-height:210px; display:block; }}
  .vol-row {{ display:grid; grid-template-columns:68px 1fr 160px; gap:12px; align-items:center; margin-bottom:10px; }}
  .vol-label {{ font-weight:600; color:#cbd5e1; }}
  .bar-track {{ background:#1e293b; border-radius:6px; overflow:hidden; margin:3px 0; }}
  .bar {{ font-size:12px; padding:3px 8px; white-space:nowrap; font-weight:600; color:#fff; }}
  .bar.before {{ background:linear-gradient(90deg,#64748b,#475569); }}
  .bar.after {{ background:linear-gradient(90deg,#0284c7,#22c55e); }}
  .vol-save {{ text-align:right; font-weight:600; color:var(--green); font-size:13px; }}
  .vol-save.neg {{ color:var(--amber); }}
  .guard-item {{ border-left:3px solid var(--red); background:#1f1215; padding:10px 12px; border-radius:6px; margin-bottom:8px; }}
  .guard-reason {{ font-size:12px; color:#fca5a5; margin-top:4px; }}
  .hint-item {{ border-left:3px solid var(--amber); background:#1c170d; padding:10px 12px; border-radius:6px; margin-bottom:8px; }}
  .hint-reason {{ font-size:12px; color:#fde68a; margin-top:4px; }}
  .toolbar {{ display:flex; flex-wrap:wrap; gap:8px; margin-bottom:12px; align-items:center; }}
  .toolbar button {{ background:#1e293b; color:var(--text); border:1px solid #334155; border-radius:8px; padding:6px 12px; cursor:pointer; font-size:13px; }}
  .toolbar button.active {{ background:var(--accent); color:#0b1120; font-weight:700; border-color:var(--accent); }}
  .toolbar button.export-btn {{ background:#0f291e; color:#86efac; border-color:#166534; font-weight:600; }}
  .toolbar button.export-btn:hover {{ background:#14532d; }}
  .toolbar input {{ margin-left:auto; background:#0f172a; color:var(--text); border:1px solid #334155; border-radius:8px; padding:6px 12px; font-size:13px; min-width:210px; }}
  table {{ width:100%; border-collapse:collapse; font-size:13px; }}
  th, td {{ text-align:left; padding:10px 8px; border-bottom:1px solid var(--border); vertical-align:top; }}
  th {{ color:var(--muted); font-weight:600; font-size:12px; }}
  code {{ font-family:ui-monospace,SFMono-Regular,Consolas,monospace; background:#1e293b; padding:2px 5px; border-radius:4px; color:#7dd3fc; }}
  .sub {{ font-size:11px; color:var(--muted); margin-top:2px; }}
  .badge {{ display:inline-block; font-size:11px; font-weight:700; padding:2px 7px; border-radius:6px; }}
  .badge.ok {{ background:#14532d; color:#86efac; }}
  .badge.purple {{ background:#3b0764; color:#d8b4fe; }}
  .badge.danger {{ background:#7f1d1d; color:#fecaca; }}
  .badge.warn {{ background:#78350f; color:#fde68a; }}
  .badge.neutral {{ background:#1e293b; color:#cbd5e1; }}
  .ver-list {{ list-style:none; padding:0; margin:0 0 8px; }}
  .ver-list li {{ margin-bottom:6px; }}
  .muted {{ color:var(--muted); font-size:13px; }}
  #toast {{ position:fixed; bottom:20px; right:20px; background:#14532d; color:#dcfce7; padding:8px 14px; border-radius:8px; font-size:13px; display:none; border:1px solid #22c55e; z-index:99; }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>JLC-BOM-Pilot 供应链优化可视化报告</h1>
      <div class="sub">工程：{html.escape(result.project_dir)} | 策略：{html.escape(result.strategy)} | 引擎：{html.escape(result.provider)} ({html.escape(result.model)}) | 模式：{html.escape(result.mode)} | 价格库存源：{html.escape(str(pricing_src))}</div>
    </div>
    <span class="tag">#嘉立创EDA AI生态热身赛 · AI Agent 赛道</span>
  </header>

  <section class="kpis">
    {health_kpi_html}
    <div class="kpi">
      <div class="kpi-title">基础库覆盖率 (Basic Coverage)</div>
      <div class="kpi-val">{b.basic_coverage_pct:.1f}% → {a.basic_coverage_pct:.1f}%</div>
      <div class="kpi-sub">提升 {result.basic_coverage_delta_pct:+.1f}%（Unique ID 100% 守恒）</div>
    </div>
    <div class="kpi">
      <div class="kpi-title">SMT 扩展库换料费</div>
      <div class="kpi-val">¥{b.smt_feeder_fee_cny:.0f} → ¥{a.smt_feeder_fee_cny:.0f}</div>
      <div class="kpi-sub">直降 ¥{result.feeder_fee_saved_cny:.2f} (-{fee_pct:.1f}%)</div>
    </div>
    <div class="kpi">
      <div class="kpi-title">{b.board_qty} 片打样综合估算节省</div>
      <div class="kpi-val">{savings_label}</div>
      <div class="kpi-sub">¥{b.total_estimated_cny:.2f} → ¥{a.total_estimated_cny:.2f}</div>
    </div>
    <div class="kpi">
      <div class="kpi-title">确定性电气安全门禁拦截</div>
      <div class="kpi-val">{blocked_total} 项</div>
      <div class="kpi-sub">缺货 {b.out_of_stock_count}→{a.out_of_stock_count} | 伪编号 {b.unknown_or_fake_count}→{a.unknown_or_fake_count}</div>
    </div>
  </section>

  <section class="card">
    <h2>一、 多批量贴片成本曲线（5 / 20 / 100 / 500 片对比）</h2>
    {svg_chart_html}
    {''.join(curve_html_parts)}
  </section>

  {cross_pkg_html}

  <section class="card">
    <h2>二、 确定性电气安全门禁拦截记录（防烧板保护审计）</h2>
    {''.join(blocked_cards)}
  </section>

  <section class="card">
    <h2>三、 逐器件优化明细（支持筛选、搜索与一键导出）</h2>
    <div class="toolbar">
      <button class="active" onclick="filterRows('all', this)">全部 ({len(result.proposals)})</button>
      <button onclick="filterRows('replace', this)">基础库替换</button>
      <button onclick="filterRows('consolidate', this)">料号合并</button>
      <button onclick="filterRows('keep', this)">安全保留</button>
      <button onclick="filterRows('blocked', this)">含门禁拦截</button>
      <button class="export-btn" onclick="downloadBomCsv()">导出 BOM CSV</button>
      <button class="export-btn" onclick="copyLcscList()">复制 LCSC 采购清单</button>
      <input id="searchBox" type="text" placeholder="搜索位号 / C编号 / 理由..." oninput="applySearch()" />
    </div>
    <table>
      <thead>
        <tr>
          <th>位号 / Unique ID</th><th>动作</th><th>原器件</th><th>目标器件</th><th>已验证备选 AVL</th><th>规格 / 封装</th><th>安全门禁</th><th>工程理由与证据链</th>
        </tr>
      </thead>
      <tbody id="bomBody">
        {''.join(table_rows)}
      </tbody>
    </table>
  </section>

  {ver_html}
</div>
<div id="toast"></div>
<script>
const OPTIMIZED_BOM = {export_rows_json};
let currentFilter = 'all';
function showToast(msg) {{
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.style.display = 'block';
  clearTimeout(window.__toastTimer);
  window.__toastTimer = setTimeout(() => {{ el.style.display = 'none'; }}, 2600);
}}
function filterRows(mode, btn) {{
  currentFilter = mode;
  document.querySelectorAll('.toolbar button:not(.export-btn)').forEach(b => b.classList.remove('active'));
  if (btn) btn.classList.add('active');
  applySearch();
}}
function applySearch() {{
  const q = (document.getElementById('searchBox').value || '').toLowerCase();
  document.querySelectorAll('#bomBody tr').forEach(tr => {{
    const act = tr.getAttribute('data-action');
    const blk = tr.getAttribute('data-blocked') === '1';
    const matchFilter = currentFilter === 'all' || (currentFilter === 'blocked' ? blk : act === currentFilter);
    const matchText = !q || tr.innerText.toLowerCase().includes(q);
    tr.style.display = (matchFilter && matchText) ? '' : 'none';
  }});
}}
function csvCell(v) {{
  const s = String(v == null ? '' : v);
  return /[",\\r\\n]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s;
}}
function downloadBomCsv() {{
  const header = ['Comment','Designator','Footprint','LCSC Part #','JLCPCB Part Class','Manufacturer','Manufacturer Part','Quantity','Backup LCSC (AVL)'];
  const lines = [header.map(csvCell).join(',')];
  OPTIMIZED_BOM.forEach(r => {{
    lines.push([r.comment, r.designator, r.footprint, r.lcsc, r.jlc_class, r.manufacturer, r.mpn, r.qty, r.avl].map(csvCell).join(','));
  }});
  const blob = new Blob(['\\uFEFF' + lines.join('\\r\\n')], {{ type: 'text/csv;charset=utf-8;' }});
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = 'jlc_smt_bom_optimized.csv';
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  URL.revokeObjectURL(url);
  showToast('已导出嘉立创 SMT 标准 BOM CSV (' + OPTIMIZED_BOM.length + ' 组料号)');
}}
function copyLcscList() {{
  const lines = OPTIMIZED_BOM.filter(r => r.lcsc).map(r => r.lcsc + '\\t' + r.qty + '\\t' + r.designator);
  const txt = lines.join('\\n');
  if (navigator.clipboard && navigator.clipboard.writeText) {{
    navigator.clipboard.writeText(txt).then(() => showToast('已复制 ' + lines.length + ' 组 LCSC 采购清单到剪贴板'));
  }} else {{
    const ta = document.createElement('textarea');
    ta.value = txt;
    document.body.appendChild(ta);
    ta.select();
    document.execCommand('copy');
    document.body.removeChild(ta);
    showToast('已复制 ' + lines.length + ' 组 LCSC 采购清单到剪贴板');
  }}
}}
</script>
</body>
</html>
"""
