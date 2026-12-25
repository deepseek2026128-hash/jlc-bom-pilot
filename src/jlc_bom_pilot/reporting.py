"""Interactive HTML dashboard, multi-volume SMT cost curves, and JLCPCB SMT BOM CSV exporter."""

from __future__ import annotations

import csv
import html
import json
from collections import defaultdict
from pathlib import Path
from typing import Any

from jlc_bom_pilot.models import BomComponent, CatalogPart, OptimizationResult
from jlc_bom_pilot.supply_chain.cost_model import (
    DEFAULT_EXTENDED_FEEDER_FEE_CNY,
    compute_cost_breakdown,
)
from jlc_bom_pilot.supply_chain.electrical_rules import normalize_package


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
) -> dict[str, Any]:
    """Export JLCPCB / 嘉立创 SMT standard BOM CSV grouped by identical LCSC part & footprint.

    Uses UTF-8 with BOM (`utf-8-sig`) so Excel opens Chinese characters cleanly.
    """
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
    with out.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(
            [
                "Comment",
                "Designator",
                "Footprint",
                "LCSC Part #",
                "JLCPCB Part Class",
                "Manufacturer",
                "Manufacturer Part",
                "Quantity",
            ]
        )
        for (lcsc, fp, comment), items in sorted(grouped.items(), key=lambda kv: kv[1][0].designator):
            designators = ",".join(sorted(i.designator for i in items))
            rep = items[0]
            writer.writerow(
                [
                    comment or rep.value or rep.name,
                    designators,
                    fp or rep.footprint_name or rep.package,
                    lcsc,
                    rep.jlc_part_class,
                    rep.manufacturer,
                    rep.manufacturer_part,
                    len(items),
                ]
            )
            rows_written += 1

    bom_total = sum(len(items) for items in grouped.values())
    return {"output_path": str(out.resolve()), "bom_groups": rows_written, "total_components": bom_total}


def render_html_dashboard(
    result: OptimizationResult,
    volume_curve: list[dict[str, Any]] | None = None,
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
              <td><span class="badge {act_cls}">{html.escape(p.action)}</span></td>
              <td><code>{html.escape(p.original_lcsc)}</code><div class="sub">{html.escape(p.original_class)}</div></td>
              <td>{tgt}</td>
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
  .wrap {{ max-width:1240px; margin:0 auto; padding:28px 20px 56px; }}
  header {{ display:flex; flex-wrap:wrap; justify-content:space-between; align-items:flex-end; gap:12px; border-bottom:1px solid var(--border); padding-bottom:16px; margin-bottom:22px; }}
  h1 {{ margin:0; font-size:24px; color:#f8fafc; }}
  h2 {{ margin:0 0 14px; font-size:17px; color:#f1f5f9; }}
  .tag {{ display:inline-block; font-size:12px; padding:3px 9px; border-radius:999px; background:#1e293b; color:var(--accent); border:1px solid #334155; }}
  .kpis {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(210px,1fr)); gap:14px; margin-bottom:22px; }}
  .kpi {{ background:var(--panel); border:1px solid var(--border); border-radius:12px; padding:16px; }}
  .kpi-title {{ font-size:12px; color:var(--muted); text-transform:uppercase; letter-spacing:.04em; }}
  .kpi-val {{ font-size:26px; font-weight:700; margin-top:6px; color:#f8fafc; }}
  .kpi-sub {{ font-size:12px; color:var(--green); margin-top:4px; }}
  .card {{ background:var(--panel); border:1px solid var(--border); border-radius:12px; padding:18px; margin-bottom:18px; }}
  .vol-row {{ display:grid; grid-template-columns:68px 1fr 150px; gap:12px; align-items:center; margin-bottom:10px; }}
  .vol-label {{ font-weight:600; color:#cbd5e1; }}
  .bar-track {{ background:#1e293b; border-radius:6px; overflow:hidden; margin:3px 0; }}
  .bar {{ font-size:12px; padding:3px 8px; white-space:nowrap; font-weight:600; color:#fff; }}
  .bar.before {{ background:linear-gradient(90deg,#64748b,#475569); }}
  .bar.after {{ background:linear-gradient(90deg,#0284c7,#22c55e); }}
  .vol-save {{ text-align:right; font-weight:600; color:var(--green); font-size:13px; }}
  .vol-save.neg {{ color:var(--amber); }}
  .guard-item {{ border-left:3px solid var(--red); background:#1f1215; padding:10px 12px; border-radius:6px; margin-bottom:8px; }}
  .guard-reason {{ font-size:12px; color:#fca5a5; margin-top:4px; }}
  .toolbar {{ display:flex; flex-wrap:wrap; gap:8px; margin-bottom:12px; align-items:center; }}
  .toolbar button {{ background:#1e293b; color:var(--text); border:1px solid #334155; border-radius:8px; padding:6px 12px; cursor:pointer; font-size:13px; }}
  .toolbar button.active {{ background:var(--accent); color:#0b1120; font-weight:700; border-color:var(--accent); }}
  .toolbar input {{ margin-left:auto; background:#0f172a; color:var(--text); border:1px solid #334155; border-radius:8px; padding:6px 12px; font-size:13px; min-width:220px; }}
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
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>JLC-BOM-Pilot 供应链优化可视化报告</h1>
      <div class="sub">工程：{html.escape(result.project_dir)} | 引擎：{html.escape(result.provider)} ({html.escape(result.model)}) | 模式：{html.escape(result.mode)} | 价格库存源：{html.escape(str(pricing_src))}</div>
    </div>
    <span class="tag">#嘉立创EDA AI生态热身赛 · AI Agent 赛道</span>
  </header>

  <section class="kpis">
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
      <div class="kpi-val">¥{result.savings_cny:.2f}</div>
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
    {''.join(curve_html_parts)}
  </section>

  <section class="card">
    <h2>二、 确定性电气安全门禁拦截记录（防烧板保护审计）</h2>
    {''.join(blocked_cards)}
  </section>

  <section class="card">
    <h2>三、 逐器件优化明细（支持筛选与搜索）</h2>
    <div class="toolbar">
      <button class="active" onclick="filterRows('all', this)">全部 ({len(result.proposals)})</button>
      <button onclick="filterRows('replace', this)">基础库替换</button>
      <button onclick="filterRows('consolidate', this)">料号合并</button>
      <button onclick="filterRows('keep', this)">安全保留</button>
      <button onclick="filterRows('blocked', this)">含门禁拦截</button>
      <input id="searchBox" type="text" placeholder="搜索位号 / C编号 / 理由..." oninput="applySearch()" />
    </div>
    <table>
      <thead>
        <tr>
          <th>位号 / Unique ID</th><th>动作</th><th>原器件</th><th>目标器件</th><th>规格 / 封装</th><th>安全门禁</th><th>工程理由与证据链</th>
        </tr>
      </thead>
      <tbody id="bomBody">
        {''.join(table_rows)}
      </tbody>
    </table>
  </section>

  {ver_html}
</div>
<script>
let currentFilter = 'all';
function filterRows(mode, btn) {{
  currentFilter = mode;
  document.querySelectorAll('.toolbar button').forEach(b => b.classList.remove('active'));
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
</script>
</body>
</html>
"""
