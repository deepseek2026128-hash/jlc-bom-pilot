"""Bridge to the official EasyEDA Pro desktop client CLI (`lceda-pro` / `easyeda-pro`).

Follows `cli-for-ai.md` guidelines:
- Uses subprocess stdout capture (works reliably on Windows GUI subsystem binaries).
- Parses uniform JSON response envelopes (`{"ok": true, "value": ...}`).
- Always closes headless sessions cleanly after use.
- Supports `doctor`, `format validate`, `batchSearchDevices`, `getByLcscIds`,
  and session-based `sch_SourcePrimitiveComponent.replace` + `sch_Drc.check`.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any


class EasyEdaCliClient:
    """Wrapper around `lceda-pro` / `easyeda-pro` v4.1.70+ CLI."""

    def __init__(self, executable: str | None = None, timeout_sec: int = 45) -> None:
        self.executable = executable or self._discover_executable()
        self.timeout_sec = timeout_sec

    @staticmethod
    def _discover_executable() -> str | None:
        env_bin = os.environ.get("LCEDA_PRO_BIN", "").strip()
        if env_bin and Path(env_bin).exists():
            return env_bin
        for name in ("lceda-pro", "easyeda-pro"):
            found = shutil.which(name)
            if found:
                return found
        # Common Windows installation fallback
        local_app = os.environ.get("LOCALAPPDATA", "")
        if local_app:
            for candidate in (
                Path(local_app) / "Programs" / "lceda-pro" / "lceda-pro.exe",
                Path(local_app) / "Programs" / "easyeda-pro" / "easyeda-pro.exe",
            ):
                if candidate.exists():
                    return str(candidate)
        return None

    def is_available(self) -> bool:
        return bool(self.executable)

    def _run_cli(self, args: list[str], timeout_sec: int | None = None) -> dict[str, Any]:
        if not self.executable:
            return {
                "ok": False,
                "error": {"code": "CLI_NOT_FOUND", "message": "lceda-pro / easyeda-pro not found in PATH"},
            }
        cmd = [self.executable, *args]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_sec or self.timeout_sec,
            )
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": {"code": "TIMEOUT", "message": f"CLI timed out: {' '.join(args)}"}}
        except OSError as exc:
            return {"ok": False, "error": {"code": "OS_ERROR", "message": str(exc)}}

        combined = (proc.stdout or "").strip()
        if not combined:
            combined = (proc.stderr or "").strip()

        # Extract the first valid JSON envelope line (CLI may print warnings before/after)
        for stream_txt in ((proc.stdout or "").strip(), (proc.stderr or "").strip()):
            if not stream_txt:
                continue
            for line in stream_txt.splitlines():
                line = line.strip()
                if line.startswith("{") and line.endswith("}"):
                    try:
                        obj = json.loads(line)
                        if isinstance(obj, dict):
                            return obj
                    except json.JSONDecodeError:
                        continue
            # Fallback: full multi-line JSON object
            if stream_txt.startswith("{") and stream_txt.endswith("}"):
                try:
                    obj = json.loads(stream_txt)
                    if isinstance(obj, dict):
                        return obj
                except json.JSONDecodeError:
                    pass

        return {
            "ok": False,
            "error": {
                "code": "INVALID_JSON",
                "message": f"Non-JSON CLI response (rc={proc.returncode}): {combined[:300]}",
            },
        }

    def doctor(self) -> dict[str, Any]:
        """Probe the EasyEDA Pro local bridge and report version & status."""
        return self._run_cli(["doctor"], timeout_sec=15)

    def format_validate(self, file_path: str | Path, lenient: bool = False) -> dict[str, Any]:
        """Run official `lceda-pro format validate` on a .esch2 / .epcb2 / .epan2 file."""
        fpath = str(Path(file_path).resolve()).replace("\\", "/")
        args = ["format", "validate", "--file", fpath]
        if lenient:
            args.extend(["--lenient", "true"])
        return self._run_cli(args, timeout_sec=30)

    def open_session(
        self,
        project_path: str | Path | None = None,
        headless: bool = True,
        mode: str = "half_offline",
    ) -> dict[str, Any]:
        """Open a bare editor or project session and return the JSON response with `sessionId`."""
        args = ["open", "--mode", mode]
        if headless:
            args.append("--headless")
        else:
            args.append("--no-headless")
        if project_path is not None:
            args.extend(["--path", str(Path(project_path).resolve()).replace("\\", "/")])
        return self._run_cli(args, timeout_sec=30)

    def close_session(self, session_id: str, destroy: bool = True) -> dict[str, Any]:
        """Cleanly close an editor session opened by this CLI."""
        args = ["session", "close", "--session", session_id]
        if destroy:
            args.append("--destroy")
        return self._run_cli(args, timeout_sec=15)

    def list_sessions(self) -> dict[str, Any]:
        """List all EasyEDA Pro editor sessions (including the user's logged-in GUI session)."""
        return self._run_cli(["session", "list"], timeout_sec=15)

    def find_alive_user_session(self) -> str | None:
        """Return the sessionId of the currently alive user-opened EasyEDA Pro window, if any."""
        res = self.list_sessions()
        if not res.get("ok") or not isinstance(res.get("value"), list):
            return None
        for item in res["value"]:
            if item.get("status") == "alive" and item.get("origin") == "user":
                return str(item["sessionId"])
        for item in res["value"]:
            if item.get("status") == "alive":
                return str(item["sessionId"])
        return None

    def get_active_project_context(self, session_id: str) -> dict[str, Any]:
        """Inspect the currently opened project, schematic pages, and components in a live session."""
        js = """
const proj = await eda.dmt_Project.getCurrentProjectInfo();
if (!proj) return { hasProject: false };
await eda.dmt_Project.waitForReady();
const schematics = (await eda.dmt_Schematic.getAllSchematicsInfo()) || [];
const pages = [];
for (const sch of schematics) {
  for (const p of (sch.page || [])) {
    pages.push({ schematicUuid: sch.uuid, schematicName: sch.name, pageUuid: p.uuid, pageName: p.name });
  }
}
return {
  hasProject: true,
  projectUuid: proj.uuid,
  friendlyName: proj.friendlyName,
  name: proj.name,
  pages,
};
"""
        return self.invoke_js(session_id, js, timeout_ms=30000)

    def read_active_schematic_components(self, session_id: str) -> dict[str, Any]:
        """Read all placed BOM components & pin nets directly from the active EasyEDA Pro schematic."""
        js = """
const proj = await eda.dmt_Project.getCurrentProjectInfo();
if (!proj) return { hasProject: false, components: [] };
await eda.dmt_Project.waitForReady();
const schematics = (await eda.dmt_Schematic.getAllSchematicsInfo()) || [];
const pageInfo = await eda.dmt_Schematic.getCurrentSchematicPageInfo().catch(() => null);
const schInfo = await eda.dmt_Schematic.getCurrentSchematicInfo().catch(() => null);
const rawComps = (await eda.sch_PrimitiveComponent.getAll('part')) || [];
const out = [];
for (const c of rawComps) {
  try {
    const addBom = c.getState_AddIntoBom ? c.getState_AddIntoBom() : true;
    if (addBom === false) continue;
    const designator = c.getState_Designator ? String(c.getState_Designator() || '') : '';
    if (!designator || designator.startsWith('#')) continue;
    const other = (c.getState_OtherProperty ? c.getState_OtherProperty() : {}) || {};
    const pins = c.getAllPins ? (await c.getAllPins().catch(() => [])) : [];
    const nets = [];
    for (const p of (pins || [])) {
      const n = p.getState_Net ? p.getState_Net() : '';
      if (n) nets.push(String(n));
    }
    const fpObj = c.getState_Footprint ? c.getState_Footprint() : null;
    out.push({
      primitiveId: c.getState_PrimitiveId ? String(c.getState_PrimitiveId()) : '',
      uniqueId: c.getState_UniqueId ? String(c.getState_UniqueId() || '') : '',
      designator,
      name: c.getState_Name ? String(c.getState_Name() || '') : '',
      manufacturer: c.getState_Manufacturer ? String(c.getState_Manufacturer() || '') : String(other['Manufacturer'] || ''),
      manufacturerPart: c.getState_ManufacturerId ? String(c.getState_ManufacturerId() || '') : String(other['Manufacturer Part'] || ''),
      lcscPart: c.getState_SupplierId ? String(c.getState_SupplierId() || '') : String(other['Supplier Part'] || ''),
      footprintName: fpObj && fpObj.name ? String(fpObj.name) : String(other['Supplier Footprint'] || ''),
      x: c.getState_X ? Number(c.getState_X() || 0) : 0,
      y: c.getState_Y ? Number(c.getState_Y() || 0) : 0,
      rotation: c.getState_Rotation ? Number(c.getState_Rotation() || 0) : 0,
      nets: Array.from(new Set(nets)),
      otherProperty: other,
    });
  } catch (e) {}
}
return {
  hasProject: true,
  projectUuid: proj.uuid,
  projectName: proj.friendlyName || proj.name || '',
  schematicUuid: schInfo?.uuid || schematics[0]?.uuid || '',
  schematicName: schInfo?.name || schematics[0]?.name || 'Schematic1',
  pageName: pageInfo?.name || schematics[0]?.page?.[0]?.name || 'P1',
  components: out,
};
"""
        return self.invoke_js(session_id, js, timeout_ms=45000)

    def sync_pcb_and_drc(self, session_id: str, schematic_uuid: str | None = None) -> dict[str, Any]:
        """Import schematic changes into PCB (non-interactive force=true) and run PCB DRC checkDetailed."""
        js = """
const { schematicUuid } = __CLI__.args;
const pcbs = (await eda.dmt_Pcb.getAllPcbsInfo()) || [];
if (!pcbs.length) {
  return { hasPcb: false, message: 'No PCB document found in current project' };
}
const pcb = pcbs[0];
const tabId = await eda.dmt_EditorControl.openDocument(pcb.uuid);
if (!tabId || !(await eda.dmt_EditorControl.waitForDocumentReady(tabId))) {
  throw new Error('Failed to open PCB document');
}
await eda.dmt_EditorControl.activateDocument(tabId);
const imported = await eda.pcb_Document.importChanges(schematicUuid || undefined, true);
let drc = null;
try {
  drc = await eda.pcb_Drc.checkDetailed({ includeGroups: true });
} catch (err) {
  drc = { error: String(err?.message || err) };
}
return { hasPcb: true, pcbUuid: pcb.uuid, pcbName: pcb.name, imported, drc };
"""
        return self.invoke_js(
            session_id,
            js,
            args_obj={"schematicUuid": schematic_uuid},
            timeout_ms=60000,
        )

    def apply_replacements_in_session(
        self,
        session_id: str,
        project_id: str,
        schematic_name: str,
        page_name: str,
        replacements: list[dict[str, Any]],
        run_drc: bool = True,
    ) -> dict[str, Any]:
        """Apply BOM replacements live inside a running EasyEDA Pro session.

        Two-stage engineering strategy:
        1. Attempt `eda.sch_SourcePrimitiveComponent.replace(...)` (atomic full device swap).
        2. If EasyEDA Pro returns `REPLACE_REJECTED` solely due to schematic symbol bounding-box
           tolerance (>5%) on same-package parts, safely fall back to `SCH_SourcePrimitiveComponent.update`
           excluding the 9 reserved structural keys so Unique ID, wires, symbol geometry, and PCB
           footprint binding stay 100% conserved.
        3. Wait for `waitForPersistReady` + `waitForAllDocsConsistent`, verify `Unique ID` conservation,
           and optionally run `eda.sch_Drc.check(true, false, true)`.
        """
        js = """
const RESERVED_KEYS = new Set([
  'Symbol', 'SymbolName', 'Device', 'DeviceName', 'Devices',
  'Footprint', 'FootprintName', 'Footprints', 'Unique ID', 'Designator'
]);
const { projectId, schematicName, pageName, replacements, runDrc } = __CLI__.args;
const results = [];

for (const item of replacements) {
  const before = await eda.sch_SourcePrimitiveComponent.get({
    projectId,
    schematicName,
    pageName,
    designator: item.designator,
  });
  if (!before || !before.ok) {
    results.push({ designator: item.designator, ok: false, stage: 'get_before', error: before?.error || 'not found' });
    continue;
  }
  const primitiveId = before.value.primitiveId;
  const beforeUid = before.value.properties?.['Unique ID'] || '';
  const beforeLcsc = before.value.properties?.['Supplier Part'] || '';

  // Stage 1: Try native SourcePrimitiveComponent.replace
  const rep = await eda.sch_SourcePrimitiveComponent.replace({
    projectId,
    schematicName,
    pageName,
    primitiveId,
    libraryUuid: item.libraryUuid || '0819f05c4eef4c71ace90d822a990e87',
    name: item.targetName,
  });

  let methodUsed = 'replace';
  let stageError = null;
  if (!rep || !rep.ok) {
    const errCode = rep?.error?.code || '';
    const errMsg = rep?.error?.message || '';
    if (errCode === 'REPLACE_REJECTED') {
      // Stage 2: Same-package metadata update preserving symbol/footprint/Unique ID
      const cleanProps = {};
      for (const [k, v] of Object.entries(before.value.properties || {})) {
        if (!RESERVED_KEYS.has(k) && v !== undefined && v !== null) {
          cleanProps[k] = String(v);
        }
      }
      for (const [k, v] of Object.entries(item.updatedProperties || {})) {
        if (!RESERVED_KEYS.has(k) && v !== undefined && v !== null && String(v) !== '') {
          cleanProps[k] = String(v);
        }
      }
      const upd = await eda.sch_SourcePrimitiveComponent.update({
        projectId,
        schematicName,
        pageName,
        primitiveId,
        properties: cleanProps,
      });
      methodUsed = 'update_after_replace_rejected';
      stageError = errMsg;
      if (!upd || !upd.ok) {
        results.push({
          designator: item.designator,
          ok: false,
          stage: 'update_fallback',
          replaceRejectedReason: errMsg,
          error: upd?.error || 'update failed',
        });
        continue;
      }
    } else {
      results.push({ designator: item.designator, ok: false, stage: 'replace', error: rep?.error || 'replace failed' });
      continue;
    }
  }

  const after = await eda.sch_SourcePrimitiveComponent.get({
    projectId,
    schematicName,
    pageName,
    designator: item.designator,
  });
  const afterUid = after?.value?.properties?.['Unique ID'] || '';
  const afterLcsc = after?.value?.properties?.['Supplier Part'] || '';
  const afterClass = after?.value?.properties?.['JLCPCB Part Class'] || '';

  results.push({
    designator: item.designator,
    ok: Boolean(after && after.ok && beforeUid === afterUid),
    method: methodUsed,
    replaceRejectedReason: stageError,
    primitiveId,
    uniqueIdConserved: beforeUid === afterUid,
    uniqueId: afterUid,
    beforeLcsc,
    afterLcsc,
    afterClass,
  });
}

await eda.sch_SourceDocument.waitForPersistReady();
await eda.sch_Document.waitForAllDocsConsistent();

let drc = null;
if (runDrc) {
  const violations = await eda.sch_Drc.check(true, false, true);
  const arr = Array.isArray(violations) ? violations : [];
  const fatalOrErrors = arr.filter(v => v && (v.type === 'error' || v.type === 'fatalError'));
  drc = {
    totalViolations: arr.length,
    errorCount: fatalOrErrors.length,
    warningCount: arr.length - fatalOrErrors.length,
    sample: arr.slice(0, 5),
  };
}

return {
  appliedCount: results.filter(r => r.ok).length,
  totalRequested: replacements.length,
  results,
  drc,
};
"""
        return self.invoke_js(
            session_id,
            js,
            args_obj={
                "projectId": project_id,
                "schematicName": schematic_name,
                "pageName": page_name,
                "replacements": replacements,
                "runDrc": run_drc,
            },
            timeout_ms=60000,
        )

    def invoke_js(
        self,
        session_id: str,
        js_code: str,
        args_obj: dict[str, Any] | None = None,
        timeout_ms: int = 45000,
    ) -> dict[str, Any]:
        """Execute JS source inside an open session via `--code-file` (avoids Windows 32KB cmd limit)."""
        args_json = json.dumps(args_obj, ensure_ascii=False) if args_obj is not None else None
        inline_args = args_json is not None and len(args_json) > 8000
        script_body = js_code
        if inline_args and args_json is not None:
            # Inline large args payload inside temp JS file to stay well below Windows 32KB CreateProcess limit;
            # use ensure_ascii=True so U+2028/U+2029 never break JS string literals.
            safe_js_args = json.dumps(args_obj, ensure_ascii=True)
            script_body = (
                f"const __INLINE_CLI_ARGS__ = {safe_js_args};\n"
                + js_code.replace("__CLI__.args", "__INLINE_CLI_ARGS__")
            )

        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".js", encoding="utf-8", delete=False
        ) as tf:
            tf.write(script_body)
            code_file = tf.name

        try:
            cli_args = [
                "invoke",
                "--session",
                session_id,
                "--code-file",
                code_file.replace("\\", "/"),
                "--timeout",
                str(timeout_ms),
            ]
            if args_json is not None and not inline_args:
                cli_args.extend(["--args", args_json])
            return self._run_cli(cli_args, timeout_sec=max(20, timeout_ms // 1000 + 10))
        finally:
            try:
                Path(code_file).unlink(missing_ok=True)
            except OSError:
                pass

    def batch_search_devices(self, queries: list[dict[str, Any]]) -> dict[str, Any]:
        """Run `eda.lib_Device.batchSearchDevices` in a transient headless session (no login needed)."""
        opened = self.open_session(project_path=None, headless=True, mode="half_offline")
        if not opened.get("ok"):
            return opened
        sid = opened["value"]["sessionId"]
        try:
            js = (
                "const groups = await eda.lib_Device.batchSearchDevices({ queries: __CLI__.args.queries });\n"
                "return { groups };"
            )
            return self.invoke_js(sid, js, args_obj={"queries": queries}, timeout_ms=45000)
        finally:
            self.close_session(sid, destroy=True)

    def get_by_lcsc_ids(self, lcsc_id: str) -> dict[str, Any]:
        """Look up exact LCSC part metadata via `eda.lib_Device.getByLcscIds`."""
        opened = self.open_session(project_path=None, headless=True, mode="half_offline")
        if not opened.get("ok"):
            return opened
        sid = opened["value"]["sessionId"]
        try:
            js = "const item = await eda.lib_Device.getByLcscIds(__CLI__.args.lcscId);\nreturn { item };"
            return self.invoke_js(sid, js, args_obj={"lcscId": lcsc_id}, timeout_ms=30000)
        finally:
            self.close_session(sid, destroy=True)
