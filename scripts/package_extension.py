#!/usr/bin/env python3
"""Deterministic packager for the Zelyr Browser Bridge extension (.xpi / .zip).

Produces a clean, root-level archive (``manifest.json`` at archive root, zero
nested wrapper folder and zero junk files) suitable for permanent installation
in Floorp / Firefox / Zen Browser or unpacked updates in Chromium.

Never modifies any live browser profile or ``/etc/firefox`` policies.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SOURCE_DIR = REPO_ROOT / "zelyr" / "tools" / "extension"
DEFAULT_OUTPUT_DIR = Path.home() / ".local" / "share" / "zelyr" / "extensions"
DEFAULT_XPI_NAME = "zelyr-browser-bridge.xpi"
DEFAULT_ZIP_NAME = "zelyr-browser-bridge.zip"

_FIXED_ZIP_TIME = (2020, 1, 1, 0, 0, 0)
_EXCLUDED_NAMES = {".DS_Store", "Thumbs.db", "__pycache__"}
_EXCLUDED_SUFFIXES = (".pyc", ".pyo", ".swp", ".tmp", ".bak", ".xpi", ".zip")


def _is_excluded(rel_path: Path) -> bool:
    for part in rel_path.parts:
        if part in _EXCLUDED_NAMES or part.startswith(".git"):
            return True
    name = rel_path.name
    return name.startswith("._") or name.endswith(_EXCLUDED_SUFFIXES)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _write_deterministic_zip(source_dir: Path, out_path: Path) -> List[str]:
    entries: List[tuple[str, Path]] = []
    for root, dirs, files in os.walk(source_dir):
        dirs[:] = sorted(d for d in dirs if d not in _EXCLUDED_NAMES and not d.startswith(".git"))
        for fname in sorted(files):
            full = Path(root) / fname
            rel = full.relative_to(source_dir)
            if _is_excluded(rel):
                continue
            entries.append((rel.as_posix(), full))

    entries.sort(key=lambda item: item[0])
    if not any(arc == "manifest.json" for arc, _ in entries):
        raise FileNotFoundError(f"manifest.json not found at root of {source_dir}")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_name(f".{out_path.name}.tmp")
    try:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
            for arc_name, full_path in entries:
                info = zipfile.ZipInfo(filename=arc_name, date_time=_FIXED_ZIP_TIME)
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o100644 << 16
                zf.writestr(info, full_path.read_bytes())
        tmp_path.replace(out_path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)

    # Verify archive integrity and root-level manifest.json.
    with zipfile.ZipFile(out_path, "r") as zf:
        names = zf.namelist()
        if "manifest.json" not in names:
            raise RuntimeError("Packaged archive is missing root-level manifest.json")
        json.loads(zf.read("manifest.json").decode("utf-8"))
        return names


def build_policies_snippet(extension_id: str, xpi_path: Path) -> Dict[str, Any]:
    """Build a ready-to-paste Floorp/Firefox ``policies.json`` snippet."""
    return {
        "policies": {
            "ExtensionSettings": {
                extension_id: {
                    "installation_mode": "force_installed",
                    "install_url": xpi_path.resolve().as_uri(),
                }
            }
        }
    }


def package_extension(
    *,
    source_dir: Optional[Path] = None,
    out_path: Optional[Path] = None,
    also_zip: bool = False,
) -> Dict[str, Any]:
    """Package ``zelyr/tools/extension`` deterministically into an ``.xpi`` (and optional ``.zip``)."""
    src = (source_dir or DEFAULT_SOURCE_DIR).resolve()
    manifest_file = src / "manifest.json"
    if not manifest_file.is_file():
        raise FileNotFoundError(f"Extension manifest not found: {manifest_file}")
    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    ext_id = (
        ((manifest.get("browser_specific_settings") or {}).get("gecko") or {}).get("id")
        or "zelyr-bridge@local"
    )
    version = str(manifest.get("version") or "0.0.0")

    target_xpi = (out_path or (DEFAULT_OUTPUT_DIR / DEFAULT_XPI_NAME)).expanduser().resolve()
    contents = _write_deterministic_zip(src, target_xpi)
    result: Dict[str, Any] = {
        "source_dir": str(src),
        "extension_id": ext_id,
        "version": version,
        "xpi_path": str(target_xpi),
        "size_bytes": target_xpi.stat().st_size,
        "sha256": _sha256_file(target_xpi),
        "contents": contents,
        "policies_json": build_policies_snippet(ext_id, target_xpi),
        "web_ext_sign_cmd": (
            f"npx web-ext sign --channel=unlisted --source-dir {src} "
            '--api-key "$AMO_JWT_ISSUER" --api-secret "$AMO_JWT_SECRET"'
        ),
    }

    if also_zip:
        target_zip = target_xpi.with_name(DEFAULT_ZIP_NAME)
        _write_deterministic_zip(src, target_zip)
        result["zip_path"] = str(target_zip)
        result["zip_sha256"] = _sha256_file(target_zip)

    return result


def format_install_report(info: Dict[str, Any]) -> str:
    """Render a concise human-readable package & permanent-install report."""
    policies_str = json.dumps(info["policies_json"], indent=2)
    lines = [
        f"Packaged Zelyr Browser Bridge v{info['version']} ({info['extension_id']})",
        f"  Source:   {info['source_dir']}",
        f"  XPI:      {info['xpi_path']}",
        f"  Size:     {info['size_bytes']} bytes",
        f"  SHA-256:  {info['sha256']}",
        f"  Contents: {', '.join(info['contents'])}",
    ]
    if info.get("zip_path"):
        lines.append(f"  ZIP:      {info['zip_path']} (sha256: {info['zip_sha256']})")
    lines.extend([
        "",
        "Permanent install for Floorp / Firefox / Zen (nothing was modified automatically):",
        "  Option A1 — Enterprise policies.json (no AMO account; copy to <Floorp>/distribution/policies.json or /etc/firefox/policies/policies.json):",
        policies_str,
        "  Option A2 — Unsigned local drag-and-drop (Floorp / ESR / Dev / Nightly only):",
        f"    about:config -> set xpinstall.signatures.required = false, then drag {info['xpi_path']} into the browser.",
        "  Option B — Stock release Firefox/Floorp/Zen (AMO unlisted self-distribution, zero about:config tweaks):",
        f"    {info['web_ext_sign_cmd']}",
        "",
        "Chromium / Chrome / Brave / Vivaldi / Edge:",
        f"  chrome://extensions -> Developer mode -> Load unpacked -> {info['source_dir']} (click Reload after edits).",
    ])
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Package Zelyr Browser Bridge extension into a deterministic .xpi.")
    parser.add_argument("--source-dir", type=Path, default=None, help="Path to extension source directory")
    parser.add_argument("--out", type=Path, default=None, help=f"Output .xpi path (default: {DEFAULT_OUTPUT_DIR / DEFAULT_XPI_NAME})")
    parser.add_argument("--zip", action="store_true", help="Also emit zelyr-browser-bridge.zip next to the .xpi")
    parser.add_argument("--json", action="store_true", help="Output structured JSON")
    args = parser.parse_args(argv)

    info = package_extension(source_dir=args.source_dir, out_path=args.out, also_zip=args.zip)
    if args.json:
        print(json.dumps(info, indent=2))
    else:
        print(format_install_report(info))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
