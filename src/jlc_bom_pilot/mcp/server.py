"""Zero-dependency MCP (Model Context Protocol, JSON-RPC 2.0 over stdio) Server.

Allows Google Antigravity, Claude Code, Cursor, Codex, OpenClaw, Trae, Windsurf,
and any MCP-compatible host Agent to invoke JLC-BOM-Pilot tools natively.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
import sys
from typing import Any

from jlc_bom_pilot import __version__
from jlc_bom_pilot.agent.optimizer import BomOptimizationAgent, render_markdown_report
from jlc_bom_pilot.eda.client import EasyEdaCliClient
from jlc_bom_pilot.eprj3.archive import is_epro2_archive, open_project_workspace, pack_epro2, resolve_project_dir
from jlc_bom_pilot.eprj3.parser import parse_eprj3_project
from jlc_bom_pilot.eprj3.patcher import resolve_backup_snapshot, rollback_backup
from jlc_bom_pilot.eprj3.pcb import cross_check_sch_pcb, export_jlc_smt_cpl_csv
from jlc_bom_pilot.eprj3.validator import verify_project_after_patch
from jlc_bom_pilot.models import OptimizationPolicy
from jlc_bom_pilot.reporting import export_jlc_smt_bom_csv
from jlc_bom_pilot.supply_chain.catalog import PartCatalog

MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "jlc_bom_inspect",
        "description": "Parse an EasyEDA Pro .eprj3 project and return all BOM components, nets, and inferred rail voltages.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_dir": {"type": "string", "description": "Path to .eprj3 project directory"}
            },
            "required": ["project_dir"],
        },
    },
    {
        "name": "jlc_bom_audit",
        "description": "Audit JLCPCB SMT Extended feeder fees, Basic Part coverage, stock shortages, fake C99 IDs, and consolidation opportunities (supports .eprj3 and .epro2).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_dir": {"type": "string", "description": "Path to .eprj3 directory, .eprj3 file, or .epro2 archive"},
                "board_qty": {"type": "integer", "default": 5},
                "live_eda": {"type": "boolean", "default": False},
                "live_pricing": {"type": "boolean", "default": False},
            },
            "required": ["project_dir"],
        },
    },
    {
        "name": "jlc_bom_optimize",
        "description": "Run electrical-safety-gated BOM optimization (Basic Part upgrade, shortage replacement, consolidation) and optionally patch & verify the .eprj3 / .epro2 project.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_dir": {"type": "string", "description": "Path to .eprj3 directory, .eprj3 file, or .epro2 archive"},
                "board_qty": {"type": "integer", "default": 5},
                "strategy": {
                    "type": "string",
                    "enum": ["auto", "min_cost", "max_basic"],
                    "default": "auto",
                    "description": "Volume-aware strategy: auto/min_cost respects breakeven qty while always rescuing OOS/fake parts; max_basic maximizes Basic Part coverage.",
                },
                "provider": {"type": "string", "default": "deterministic"},
                "model": {"type": "string"},
                "live_eda": {"type": "boolean", "default": False},
                "live_pricing": {"type": "boolean", "default": False},
                "apply": {"type": "boolean", "default": False},
                "output_epro2": {"type": "string"},
                "locked_designators": {"type": "array", "items": {"type": "string"}},
                "min_stock": {"type": "integer"},
                "rail_derating_factor": {"type": "number"},
            },
            "required": ["project_dir"],
        },
    },
    {
        "name": "jlc_bom_verify",
        "description": "Validate .eprj3 / .epro2 V3 log structure, LF line endings, parent references, and official lceda-pro format validate.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_dir": {"type": "string", "description": "Path to .eprj3 directory, .eprj3 file, or .epro2 archive"},
                "no_eda_verify": {"type": "boolean", "default": False},
            },
            "required": ["project_dir"],
        },
    },
    {
        "name": "jlc_catalog_search",
        "description": "Search LCSC / JLCPCB Basic & Extended parts (supports live EasyEDA Pro CLI, live JLCPCB/LCSC pricing API with 24h cache, or offline snapshot).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search keywords, e.g. '10k 0402 基础' or 'AMS1117-3.3'"},
                "live_eda": {"type": "boolean", "default": False},
                "live_pricing": {"type": "boolean", "default": False},
                "limit": {"type": "integer", "default": 5},
            },
            "required": ["query"],
        },
    },
    {
        "name": "jlc_bom_export_csv",
        "description": "Export a JLCPCB SMT ready grouped BOM CSV (Comment, Designator, Footprint, LCSC Part #) from an .eprj3 project.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_dir": {"type": "string"},
                "output_path": {"type": "string"},
            },
            "required": ["project_dir", "output_path"],
        },
    },
    {
        "name": "jlc_bom_rollback",
        "description": "Restore an .eprj3 project byte-for-byte from its latest backup snapshot.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_dir": {"type": "string"},
                "backup_id": {"type": "string"},
            },
            "required": ["project_dir"],
        },
    },
    {
        "name": "jlc_bom_cross_check",
        "description": "Audit SCH-to-PCB consistency across single-board or multi-board .eprj3 / .epro2 projects (detects unplaced BOM parts, orphan PCB parts, designator drift, and footprint mismatches).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_dir": {"type": "string", "description": "Path to .eprj3 directory, .eprj3 file, or .epro2 archive"}
            },
            "required": ["project_dir"],
        },
    },
    {
        "name": "jlc_bom_export_cpl",
        "description": "Export a JLCPCB SMT Pick-and-Place CPL CSV (Designator, Mid X, Mid Y, Layer, Rotation in mm) from an .eprj3 or .epro2 project.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_dir": {"type": "string"},
                "output_path": {"type": "string"},
                "board_filter": {"type": "string", "description": "Optional board or PCB title filter for multi-board archives"},
                "include_mechanical": {"type": "boolean", "default": False},
            },
            "required": ["project_dir", "output_path"],
        },
    },
]


def _require_str_arg(arguments: dict[str, Any], key: str) -> str:
    val = arguments.get(key)
    if val is None or not str(val).strip():
        raise ValueError(f"Missing required argument: '{key}'")
    return str(val)


def handle_tool_call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(arguments, dict):
        raise ValueError("Tool arguments must be a JSON object")

    if name == "jlc_bom_inspect":
        proj = _require_str_arg(arguments, "project_dir")
        with open_project_workspace(proj) as (work_dir, _is_epro2, _out_epro2):
            parsed = parse_eprj3_project(work_dir)
        return {
            "project_name": parsed.project_name,
            "component_count": len(parsed.components),
            "nets": sorted(parsed.nets),
            "components": [c.to_dict() for c in parsed.components],
        }

    if name == "jlc_bom_audit":
        proj = _require_str_arg(arguments, "project_dir")
        board_qty = int(arguments.get("board_qty", 5))
        if board_qty < 1:
            raise ValueError(f"board_qty must be >= 1, got {board_qty}")
        agent = BomOptimizationAgent(
            use_live_eda=bool(arguments.get("live_eda", False)),
            use_live_pricing=bool(arguments.get("live_pricing", False)),
        )
        with open_project_workspace(proj) as (work_dir, _is_epro2, _out_epro2):
            return agent.audit(work_dir, board_qty=board_qty)

    if name == "jlc_bom_optimize":
        proj = _require_str_arg(arguments, "project_dir")
        board_qty = int(arguments.get("board_qty", 5))
        if board_qty < 1:
            raise ValueError(f"board_qty must be >= 1, got {board_qty}")
        with open_project_workspace(
            proj, repack_output=arguments.get("output_epro2")
        ) as (work_dir, is_epro2, out_epro2):
            policy_dir = work_dir
            if is_epro2 and not (work_dir / ".jlc-bom-pilot.json").exists():
                policy_dir = Path(proj).resolve().parent
            policy = OptimizationPolicy.load_from_project(policy_dir)
            if arguments.get("locked_designators"):
                extra_locks = [str(x).strip() for x in arguments["locked_designators"] if str(x).strip()]
                policy.locked_designators = sorted(set(policy.locked_designators + extra_locks))
            if arguments.get("min_stock") is not None:
                ms = int(arguments["min_stock"])
                if ms < 0:
                    raise ValueError(f"min_stock must be >= 0, got {ms}")
                policy.min_stock = ms
            if arguments.get("rail_derating_factor") is not None:
                df = float(arguments["rail_derating_factor"])
                if not math.isfinite(df) or df < 1.0:
                    raise ValueError(f"rail_derating_factor must be finite and >= 1.0, got {df}")
                policy.rail_derating_factor = df
            agent = BomOptimizationAgent(
                provider=str(arguments.get("provider", "deterministic")),
                model=arguments.get("model"),
                use_live_eda=bool(arguments.get("live_eda", False)),
                use_live_pricing=bool(arguments.get("live_pricing", False)),
                policy=policy,
                strategy=str(arguments.get("strategy", "auto")),
            )
            res = agent.optimize(
                work_dir,
                board_qty=board_qty,
                apply=bool(arguments.get("apply", False)),
            )
            packed_path = None
            if is_epro2 and bool(arguments.get("apply", False)) and res.applied and out_epro2 is not None:
                packed_path = pack_epro2(work_dir, out_epro2)
        out = res.to_dict()
        out["markdown_report"] = render_markdown_report(res)
        if packed_path is not None:
            out["output_epro2"] = str(packed_path)
        return out

    if name == "jlc_bom_verify":
        proj = _require_str_arg(arguments, "project_dir")
        with open_project_workspace(proj) as (work_dir, _is_epro2, _out_epro2):
            rep = verify_project_after_patch(
                work_dir,
                eda_client=None if bool(arguments.get("no_eda_verify", False)) else EasyEdaCliClient(),
            )
        return rep.to_dict()

    if name == "jlc_catalog_search":
        live = bool(arguments.get("live_eda", False))
        live_pricing = bool(arguments.get("live_pricing", False))
        limit = int(arguments.get("limit", 5))
        if limit < 1:
            raise ValueError(f"limit must be >= 1, got {limit}")
        q = _require_str_arg(arguments, "query").strip()
        catalog = PartCatalog(use_live=live, use_live_pricing=live_pricing)
        if live:
            parts = catalog.live_search_keywords([q], limit=limit)
            if live_pricing and parts:
                catalog.enrich_live_pricing([p.lcsc_part for p in parts])
                parts = [catalog.get(p.lcsc_part) or p for p in parts]
            return {"source": "live_lceda_cli", "count": len(parts), "parts": [p.to_dict() for p in parts]}
        if live_pricing:
            parts = catalog.live_search_pricing_api(q, limit=limit)
            return {"source": "live_jlc_api", "count": len(parts), "parts": [p.to_dict() for p in parts]}
        ql = q.lower().split()
        matched = []
        for p in catalog.parts_by_lcsc.values():
            hay = f"{p.lcsc_part} {p.display_title} {p.value} {p.package} {p.jlc_part_class} {p.description}".lower()
            if all(tok in hay or (tok == "基础" and "basic" in hay) for tok in ql):
                matched.append(p.to_dict())
        return {"source": "builtin_snapshot", "count": len(matched[:limit]), "parts": matched[:limit]}

    if name == "jlc_bom_export_csv":
        proj = _require_str_arg(arguments, "project_dir")
        out_path = _require_str_arg(arguments, "output_path")
        with open_project_workspace(proj) as (work_dir, _is_epro2, _out_epro2):
            parsed = parse_eprj3_project(work_dir)
        return export_jlc_smt_bom_csv(parsed.components, out_path)

    if name == "jlc_bom_rollback":
        proj = _require_str_arg(arguments, "project_dir")
        if is_epro2_archive(proj):
            raise ValueError("Source .epro2 archives are never modified in place; rollback applies to .eprj3 directories.")
        root = resolve_project_dir(proj)
        target = resolve_backup_snapshot(root, arguments.get("backup_id"))
        restored = rollback_backup(root, target)
        return {"ok": True, "backup_used": target.name, "restored_files": restored}

    if name == "jlc_bom_cross_check":
        proj = _require_str_arg(arguments, "project_dir")
        with open_project_workspace(proj) as (work_dir, _is_epro2, _out_epro2):
            rep = cross_check_sch_pcb(work_dir)
        return rep.to_dict()

    if name == "jlc_bom_export_cpl":
        proj = _require_str_arg(arguments, "project_dir")
        out_path = _require_str_arg(arguments, "output_path")
        include_mech = bool(arguments.get("include_mechanical", False))
        with open_project_workspace(proj) as (work_dir, _is_epro2, _out_epro2):
            bom_comps = None if include_mech else parse_eprj3_project(work_dir).components
            return export_jlc_smt_cpl_csv(
                work_dir,
                out_path,
                bom_components=bom_comps,
                board_filter=arguments.get("board_filter"),
                include_mechanical=include_mech,
            )

    raise ValueError(f"Unknown MCP tool: {name}")


def handle_jsonrpc_request(request: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(request, dict):
        return {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32600, "message": "Invalid Request: expected JSON object"},
        }
    req_id = request.get("id")
    method = request.get("method", "")
    raw_params = request.get("params")
    if raw_params is not None and not isinstance(raw_params, dict):
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32602, "message": "Invalid params: expected JSON object"},
        }
    params = raw_params or {}

    if method == "notifications/initialized":
        return None

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "resources/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"resources": []}}

    if method == "prompts/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"prompts": []}}

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "jlc-bom-pilot", "version": __version__},
            },
        }

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}}

    if method == "tools/call":
        tool_name = str(params.get("name", ""))
        tool_args = params.get("arguments") or {}
        try:
            data = handle_tool_call(tool_name, tool_args)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=2)}],
                    "isError": False,
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"error": str(exc)}, ensure_ascii=False)}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def serve_stdio() -> None:
    """Run newline-delimited JSON-RPC 2.0 MCP server over stdin/stdout."""
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            resp = handle_jsonrpc_request(req)
            if resp is not None:
                sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()
        except Exception as exc:
            err = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse/Internal error: {exc}"},
            }
            sys.stdout.write(json.dumps(err, ensure_ascii=False) + "\n")
            sys.stdout.flush()
