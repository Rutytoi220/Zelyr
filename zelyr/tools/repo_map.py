"""Compact AST/symbol repo map for small local-model context windows."""

from __future__ import annotations

import ast
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from zelyr.tools.core import BaseTool, ToolParameter, ToolResult

REQUIRED_RING = 1
TIER = 1
DEFAULT_MAX_FILES = 60
DEFAULT_MAX_CHARS = 3000
EXCLUDED_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", "target", "dist", "build"}

_RUST_RE = re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(struct|enum|trait|fn|impl)\s+([A-Za-z_][\w]*)")
_TS_RE = re.compile(
    r"^\s*(?:export\s+)?(?:default\s+)?(class|function|interface|type|const)\s+([A-Za-z_$][\w$]*)"
)
_GO_RE = re.compile(r"^\s*(type|func)\s+(?:\([^)]*\)\s*)?([A-Za-z_][\w]*)")


def _iter_source_files(root: Path) -> List[Path]:
    files: List[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            name
            for name in dirnames
            if name not in EXCLUDED_DIRS and not name.startswith(".")
        )
        for filename in sorted(filenames):
            path = Path(dirpath) / filename
            if path.suffix.lower() in {".py", ".rs", ".ts", ".tsx", ".js", ".go"}:
                files.append(path)
    return files


def _python_symbols(path: Path) -> List[str]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except (SyntaxError, OSError):
        return []
    symbols: List[str] = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            symbols.append(f"{node.name} (L{node.lineno})")
            for inner in node.body:
                if isinstance(inner, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    symbols.append(f"  {inner.name} (L{inner.lineno})")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            symbols.append(f"{node.name} (L{node.lineno})")
    return symbols


def _regex_symbols(path: Path) -> List[str]:
    suffix = path.suffix.lower()
    pattern = _RUST_RE if suffix == ".rs" else _GO_RE if suffix == ".go" else _TS_RE
    symbols: List[str] = []
    try:
        for index, line in enumerate(
            path.read_text(encoding="utf-8", errors="replace").splitlines(), start=1
        ):
            match = pattern.match(line)
            if match:
                kind, name = match.group(1), match.group(2)
                symbols.append(f"{name} ({kind}, L{index})")
    except OSError:
        return []
    return symbols


def build_repo_map(
    root: Any = ".",
    *,
    max_files: int = DEFAULT_MAX_FILES,
    max_chars: int = DEFAULT_MAX_CHARS,
    workspace_root: Any = None,
) -> Dict[str, Any]:
    """Generate a bounded architectural outline of a workspace."""
    base = Path(str(root)).expanduser()
    if not base.is_absolute():
        base = Path.cwd() / base
    base = base.resolve(strict=False)
    if workspace_root is not None:
        workspace = Path(str(workspace_root)).expanduser().resolve(strict=False)
        try:
            base.relative_to(workspace)
        except ValueError:
            raise ValueError(f"Path '{base}' escapes workspace '{workspace}'.")
    if not base.is_dir():
        raise ValueError(f"Repo map path not found: {base}")

    files = _iter_source_files(base)
    lines: List[str] = []
    used = 0
    included = 0
    symbol_count = 0
    truncated = False
    for path in files:
        if included >= max(1, int(max_files)):
            truncated = True
            break
        symbols = _python_symbols(path) if path.suffix.lower() == ".py" else _regex_symbols(path)
        if not symbols:
            continue
        rel = path.relative_to(base).as_posix()
        block = f"{rel}: " + ", ".join(symbols) + "\n"
        if used + len(block) > max_chars:
            truncated = True
            break
        lines.append(block)
        used += len(block)
        included += 1
        symbol_count += len(symbols)
    if truncated:
        lines.append(f"... (truncated: {len(files)} source files discovered)")
    text = "".join(lines).strip() or "No symbols found."
    if len(text) > max_chars:
        text = text[:max_chars] + "\n…[truncated]"
    return {
        "root": str(base),
        "files_discovered": len(files),
        "files_included": included,
        "symbols": symbol_count,
        "truncated": truncated,
        "text": text,
    }


class RepoMapTool(BaseTool):
    REQUIRED_RING: int = REQUIRED_RING
    TIER: int = TIER
    required_ring: int = REQUIRED_RING

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(
            tool_id="repo_map",
            name="repo_map",
            description=(
                "Generate a compact, line-numbered architectural outline (classes/functions/"
                "structs) of a workspace for small local context windows."
            ),
            tier=TIER,
            token_cost=110,
        )
        self.add_parameter(ToolParameter("path", "string", "Workspace root (default '.').", required=False, default="."))
        self.add_parameter(ToolParameter("max_files", "integer", "Maximum files to outline (default 60).", required=False, default=DEFAULT_MAX_FILES))
        self.add_parameter(ToolParameter("max_chars", "integer", "Maximum output characters (default 3000).", required=False, default=DEFAULT_MAX_CHARS))

    def execute(self, params: Optional[Dict[str, Any]] = None, **kwargs: Any) -> ToolResult:
        data: Dict[str, Any] = params if isinstance(params, dict) else {}
        try:
            max_files = int(data.get("max_files", kwargs.get("max_files", DEFAULT_MAX_FILES)))
        except (TypeError, ValueError):
            max_files = DEFAULT_MAX_FILES
        try:
            max_chars = int(data.get("max_chars", kwargs.get("max_chars", DEFAULT_MAX_CHARS)))
        except (TypeError, ValueError):
            max_chars = DEFAULT_MAX_CHARS
        try:
            result = build_repo_map(
                data.get("path") or kwargs.get("path") or ".",
                max_files=max_files,
                max_chars=max_chars,
                workspace_root=data.get("workspace_root") or kwargs.get("workspace_root"),
            )
        except ValueError as exc:
            return ToolResult(False, error=str(exc), error_type="invalid_argument")
        return ToolResult(
            success=True,
            output=result["text"],
            metadata={k: result[k] for k in ("root", "files_discovered", "files_included", "symbols", "truncated")},
        )


__all__ = ["RepoMapTool", "build_repo_map"]
