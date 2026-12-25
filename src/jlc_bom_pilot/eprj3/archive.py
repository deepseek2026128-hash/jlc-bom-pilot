"""Unified project path resolver and safe .epro2 (ZIP) archive workspace adapter.

EasyEDA Pro exports portable archives as `.epro2` (a ZIP archive containing the exact
unpacked `.eprj3` V3 log files). This module lets JLC-BOM-Pilot transparently inspect,
audit, optimize, verify, and re-pack `.epro2` archives as well as `.eprj3` folders or
`.eprj3` manifest file paths.
"""

from __future__ import annotations

import shutil
import tempfile
import zipfile
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


def resolve_project_dir(path: str | Path) -> Path:
    """Resolve either a `.eprj3` folder or a `.eprj3` manifest file path to its project directory."""
    p = Path(path).resolve()
    if p.is_file() and p.suffix.lower() == ".eprj3":
        return p.parent
    return p


def is_epro2_archive(path: str | Path) -> bool:
    p = Path(path)
    return p.is_file() and p.suffix.lower() == ".epro2"


def extract_epro2_safely(archive_path: Path, dest_dir: Path) -> Path:
    """Extract a `.epro2` zip archive with zip-slip path traversal protection."""
    dest_resolved = dest_dir.resolve()
    with zipfile.ZipFile(archive_path, "r") as zf:
        for member in zf.infolist():
            target = (dest_resolved / member.filename).resolve()
            if dest_resolved not in target.parents and target != dest_resolved:
                raise ValueError(f"Unsafe zip member path detected in {archive_path.name}: {member.filename}")
        zf.extractall(dest_resolved)
    return dest_resolved


def pack_epro2(source_dir: Path, output_archive: Path) -> Path:
    """Pack an `.eprj3` directory into a portable `.epro2` ZIP archive (excluding internal backups)."""
    src = source_dir.resolve()
    out = output_archive.resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for item in sorted(src.rglob("*")):
            if not item.is_file():
                continue
            if item.resolve() == out:
                continue
            if ".jlc_bom_pilot_backup" in item.parts:
                continue
            rel = item.relative_to(src).as_posix()
            zf.write(item, arcname=rel)
    return out


@contextmanager
def open_project_workspace(
    path: str | Path,
    repack_output: str | Path | None = None,
) -> Iterator[tuple[Path, bool, Path | None]]:
    """Context manager yielding `(working_project_dir, is_epro2, packed_output_path)`.

    - For `.eprj3` folders or `.eprj3` manifest files: yields the directory directly.
    - For `.epro2` ZIP archives: extracts into a temp directory; if `repack_output` is given,
      callers can re-pack after applying patches via `pack_epro2`.
    """
    src = Path(path).resolve()
    if is_epro2_archive(src):
        tmp_dir = Path(tempfile.mkdtemp(prefix="jlc_bom_epro2_"))
        try:
            extract_epro2_safely(src, tmp_dir)
            out_path = Path(repack_output).resolve() if repack_output else src.with_name(f"{src.stem}_optimized.epro2")
            yield tmp_dir, True, out_path
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
    else:
        yield resolve_project_dir(src), False, None
