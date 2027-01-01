"""Context-smart line-numbered codebase search for small local models."""

from __future__ import annotations

import fnmatch
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

from zelyr.tools.core import BaseTool, ToolParameter, ToolResult

REQUIRED_RING = 1
TIER = 1
TUI_HINT = "⌕ Searching codebase..."

EXCLUDED_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", "target", "dist", "build", ".mypy_cache", ".pytest_cache"}
DEFAULT_MAX_CHARS = 12000


def _is_binary(path: Path) -> bool:
    try:
        chunk = path.read_bytes()[:2048]
    except OSError:
        return True
    return b"\x00" in chunk


def _iter_files(root: Path, glob: Optional[str]):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            name for name in dirnames if name not in EXCLUDED_DIRS and not name.startswith(".git")
        )
        for filename in sorted(filenames):
            if glob and not fnmatch.fnmatch(filename, glob):
                continue
            path = Path(dirpath) / filename
            if _is_binary(path):
                continue
            yield path


def _stdlib_search(
    root: Path,
    pattern: re.Pattern[str],
    *,
    glob: Optional[str],
    context_lines: int,
    max_matches: int,
) -> List[Dict[str, Any]]:
    matches: List[Dict[str, Any]] = []
    for path in _iter_files(root, glob):
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for index, line in enumerate(lines):
            if not pattern.search(line):
                continue
            start = max(0, index - context_lines)
            end = min(len(lines), index + context_lines + 1)
            snippet = "\n".join(f"{n + 1:>5}: {lines[n]}" for n in range(start, end))
            matches.append(
                {
                    "file": str(path),
                    "line": index + 1,
                    "text": line.strip()[:300],
                    "snippet": snippet,
                }
            )
            if len(matches) >= max_matches:
                return matches
    return matches


def _context_snippet(path: Path, line_number: int, context_lines: int, fallback: str) -> str:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return fallback
    index = max(0, line_number - 1)
    start = max(0, index - context_lines)
    end = min(len(lines), index + context_lines + 1)
    return "\n".join(f"{n + 1:>5}: {lines[n]}" for n in range(start, end))


def _rg_search(
    root: Path,
    query: str,
    *,
    glob: Optional[str],
    context_lines: int,
    max_matches: int,
) -> List[Dict[str, Any]]:
    argv = [
        "rg",
        "--line-number",
        "--no-heading",
        "--color",
        "never",
        "--max-count",
        str(max(1, max_matches)),
    ]
    if glob:
        argv.extend(["--glob", glob])
    for excluded in sorted(EXCLUDED_DIRS):
        argv.extend(["--glob", f"!**/{excluded}/**"])
    argv.extend(["--", query, str(root)])
    proc = subprocess.run(argv, capture_output=True, text=True, timeout=20)
    matches: List[Dict[str, Any]] = []
    for line in (proc.stdout or "").splitlines():
        path_part, sep, rest = line.partition(":")
        if not sep:
            continue
        number_part, sep2, text = rest.partition(":")
        if not sep2 or not number_part.isdigit():
            continue
        path = Path(path_part)
        line_number = int(number_part)
        matches.append(
            {
                "file": str(path),
                "line": line_number,
                "text": text.strip()[:300],
                "snippet": _context_snippet(
                    path, line_number, context_lines, f"{number_part:>5}: {text}"
                ),
            }
        )
        if len(matches) >= max_matches:
            break
    return matches


class SearchCodebaseTool(BaseTool):
    """Bounded, line-numbered code search optimized for small context windows."""

    REQUIRED_RING: int = REQUIRED_RING
    TIER: int = TIER
    required_ring: int = REQUIRED_RING

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(
            tool_id="search_codebase",
            name="search_codebase",
            description=(
                "Search the workspace for literal/regex text with bounded, line-numbered "
                "snippets (skips .git/.venv/node_modules/target and binary files)."
            ),
            tier=TIER,
            token_cost=100,
        )
        self.add_parameter(ToolParameter("query", "string", "Literal or regex search query.", required=True))
        self.add_parameter(ToolParameter("path", "string", "Root path (default '.').", required=False, default="."))
        self.add_parameter(ToolParameter("glob", "string", "Optional filename glob, e.g. '*.py'.", required=False, default=""))
        self.add_parameter(ToolParameter("context_lines", "integer", "Context lines around each match (default 2).", required=False, default=2))
        self.add_parameter(ToolParameter("max_matches", "integer", "Maximum matches (default 25).", required=False, default=25))
        self.add_parameter(ToolParameter("regex", "boolean", "Treat query as a regex (default true).", required=False, default=True))

    def execute(self, params: Optional[Dict[str, Any]] = None, **kwargs: Any) -> ToolResult:
        data: Dict[str, Any] = params if isinstance(params, dict) else {}
        query = str(data.get("query") or kwargs.get("query") or "").strip()
        if not query:
            return ToolResult(success=False, error="InputValidationError: 'query' is required.", error_type="invalid_argument")
        raw_path = str(data.get("path") or kwargs.get("path") or ".").strip() or "."
        glob = str(data.get("glob") or kwargs.get("glob") or "").strip() or None
        try:
            context_lines = max(0, int(data.get("context_lines", kwargs.get("context_lines", 2))))
        except (TypeError, ValueError):
            context_lines = 2
        try:
            max_matches = max(1, int(data.get("max_matches", kwargs.get("max_matches", 25))))
        except (TypeError, ValueError):
            max_matches = 25
        regex = bool(data.get("regex", kwargs.get("regex", True)))
        workspace_root = data.get("workspace_root") or kwargs.get("workspace_root")

        root = Path(raw_path).expanduser()
        if not root.is_absolute():
            root = Path.cwd() / root
        root = root.resolve(strict=False)
        if workspace_root is not None:
            workspace = Path(str(workspace_root)).expanduser().resolve(strict=False)
            try:
                root.relative_to(workspace)
            except ValueError:
                return ToolResult(
                    success=False,
                    error=f"PathContainmentError: '{root}' escapes workspace '{workspace}'.",
                    error_type="path_containment",
                )
        if not root.exists():
            return ToolResult(success=False, error=f"Path not found: {root}", error_type="not_found")

        flags = 0 if regex else re.IGNORECASE
        try:
            pattern = re.compile(query if regex else re.escape(query), flags)
        except re.error as exc:
            return ToolResult(success=False, error=f"Invalid regex: {exc}", error_type="invalid_argument")

        rg_path = shutil.which("rg")
        if rg_path:
            try:
                matches = _rg_search(root, query, glob=glob, context_lines=context_lines, max_matches=max_matches)
            except Exception:
                matches = _stdlib_search(root, pattern, glob=glob, context_lines=context_lines, max_matches=max_matches)
        else:
            matches = _stdlib_search(root, pattern, glob=glob, context_lines=context_lines, max_matches=max_matches)

        lines: List[str] = []
        used = 0
        for match in matches:
            block = f"{match['file']}:{match['line']}: {match['text']}\n{match['snippet']}\n"
            if used + len(block) > DEFAULT_MAX_CHARS:
                break
            lines.append(block)
            used += len(block)
        output = "".join(lines).rstrip()
        return ToolResult(
            success=True,
            output=output or "No matches found.",
            metadata={
                "query": query,
                "root": str(root),
                "glob": glob,
                "count": len(matches),
                "truncated": used >= DEFAULT_MAX_CHARS,
                "matches": matches[:max_matches],
                "engine": "rg" if rg_path else "python",
            },
        )


__all__ = ["SearchCodebaseTool"]
