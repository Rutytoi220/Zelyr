"""Bounded Codebase Search Tool for Zelyr.

Provides fast, context-bounded workspace search using ripgrep (`rg`) when available
with a pure-Python fallback. Automatically ignores build/VCS noise directories
(`.git`, `.venv`, `__pycache__`, `node_modules`, etc.), enforces strict workspace
boundary containment, and caps match count and total output size for 8K-context
local models.
"""

from __future__ import annotations

import asyncio
import fnmatch
import os
from pathlib import Path
import re
import shutil
from typing import Any, Dict, List, Optional, Tuple

from zelyr.tools.core import BaseTool, ToolParameter, ToolResult

SEARCH_DEFAULT_IGNORES: Tuple[str, ...] = (
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    "node_modules",
    "dist",
    "build",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    ".tox",
    ".cargo",
    ".idea",
    ".vscode",
)

DEFAULT_MAX_RESULTS = 40
HARD_MAX_RESULTS = 100
DEFAULT_MAX_OUTPUT_CHARS = 6000
HARD_MAX_OUTPUT_CHARS = 10000
MAX_LINE_PREVIEW_CHARS = 240
MAX_PYTHON_FILE_BYTES = 1024 * 1024  # 1 MiB


def _load_gitignore_patterns(root_dir: Path) -> List[str]:
    patterns = list(SEARCH_DEFAULT_IGNORES)
    gitignore = root_dir / ".gitignore"
    if gitignore.is_file():
        try:
            for line in gitignore.read_text(encoding="utf-8", errors="replace").splitlines():
                cleaned = line.strip()
                if cleaned and not cleaned.startswith("#") and not cleaned.startswith("!"):
                    patterns.append(cleaned.rstrip("/"))
        except Exception:
            pass
    return patterns


def _is_ignored(path: Path, root: Path, patterns: List[str]) -> bool:
    name = path.name
    if name in SEARCH_DEFAULT_IGNORES:
        return True
    try:
        rel = path.relative_to(root).as_posix()
    except ValueError:
        rel = name
    for pat in patterns:
        if fnmatch.fnmatch(name, pat) or fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(f"{name}/", pat):
            return True
    return False


def _matches_file_glob(rel_posix: str, file_glob: str) -> bool:
    if not file_glob:
        return True
    name = Path(rel_posix).name
    return fnmatch.fnmatch(rel_posix, file_glob) or fnmatch.fnmatch(name, file_glob)


def _is_within_root(target: Path, root: Path) -> bool:
    try:
        target.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


class SearchCodeTool(BaseTool):
    """Bounded workspace code search and file discovery tool."""

    def __init__(self) -> None:
        super().__init__(
            tool_id="search_code",
            name="search_code",
            description=(
                "Tier 1 Bounded Codebase Search: Fast workspace code search and file discovery "
                "ignoring .git, .venv, __pycache__, and node_modules. "
                "Use mode='content' (default) with 'query' to get 'file:line: content' matches, "
                "or mode='files' to list workspace files (optionally filtered by 'file_glob')."
            ),
            tier=1,
            token_cost=120,
        )
        self.required_ring = 1
        self.parameters = [
            ToolParameter(
                name="query",
                type="string",
                description="Text or regex pattern to search for when mode='content'.",
                required=False,
                default="",
            ),
            ToolParameter(
                name="mode",
                type="string",
                description="Search mode: 'content' (default, returns file:line: text) or 'files' (lists file paths).",
                required=False,
                default="content",
                enum=["content", "files"],
            ),
            ToolParameter(
                name="path",
                type="string",
                description="Optional relative file or subdirectory within workspace root (default: '.').",
                required=False,
                default=".",
            ),
            ToolParameter(
                name="file_glob",
                type="string",
                description="Optional glob filter such as '*.py' or 'tests/*.py'.",
                required=False,
                default="",
            ),
            ToolParameter(
                name="regex",
                type="boolean",
                description="Treat 'query' as a regular expression (default: false for exact text match).",
                required=False,
                default=False,
            ),
            ToolParameter(
                name="case_sensitive",
                type="boolean",
                description="Whether search is case-sensitive (default: false).",
                required=False,
                default=False,
            ),
            ToolParameter(
                name="max_results",
                type="integer",
                description="Maximum matches/files to return (default: 40, max: 100).",
                required=False,
                default=DEFAULT_MAX_RESULTS,
            ),
            ToolParameter(
                name="cwd",
                type="string",
                description="Optional workspace root directory override.",
                required=False,
                default=None,
            ),
        ]

    @staticmethod
    def _bound_lines(
        lines: List[str],
        *,
        max_results: int,
        max_chars: int,
    ) -> Tuple[List[str], bool]:
        kept: List[str] = []
        used_chars = 0
        truncated = False
        for raw_line in lines:
            if len(kept) >= max_results:
                truncated = True
                break
            line = raw_line if len(raw_line) <= MAX_LINE_PREVIEW_CHARS else raw_line[: MAX_LINE_PREVIEW_CHARS - 3] + "..."
            projected = used_chars + len(line) + (1 if kept else 0)
            if kept and projected > max_chars:
                truncated = True
                break
            kept.append(line)
            used_chars = projected
        return kept, truncated

    async def _rg_search_content(
        self,
        *,
        rg_bin: str,
        workspace_root: Path,
        search_target: Path,
        query: str,
        file_glob: str,
        use_regex: bool,
        case_sensitive: bool,
        max_results: int,
    ) -> Tuple[Optional[List[str]], Optional[str]]:
        cmd: List[str] = [
            rg_bin,
            "--no-heading",
            "--with-filename",
            "--line-number",
            "--color=never",
            "--max-count",
            str(max_results + 1),
        ]
        if not use_regex:
            cmd.append("--fixed-strings")
        if not case_sensitive:
            cmd.append("--ignore-case")
        for ignored in SEARCH_DEFAULT_IGNORES:
            cmd.extend(["--glob", f"!{ignored}/**", "--glob", f"!{ignored}"])
        if file_glob:
            cmd.extend(["--glob", file_glob])

        rel_target = search_target.relative_to(workspace_root).as_posix() or "."
        cmd.extend(["--", query, rel_target])

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(workspace_root),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=8.0)
        except asyncio.TimeoutError:
            return None, "ripgrep timed out"
        except Exception as exc:
            return None, str(exc)

        if proc.returncode == 1:
            return [], None
        if proc.returncode != 0:
            err_txt = stderr_b.decode("utf-8", errors="replace").strip()
            return None, err_txt or f"rg exited with code {proc.returncode}"

        raw_lines = stdout_b.decode("utf-8", errors="replace").splitlines()
        normalized: List[str] = []
        for line in raw_lines:
            cleaned = line[2:] if line.startswith("./") else line
            normalized.append(cleaned)
        return normalized, None

    def _python_list_files(
        self,
        *,
        workspace_root: Path,
        search_target: Path,
        file_glob: str,
        max_results: int,
    ) -> Tuple[List[str], bool]:
        patterns = _load_gitignore_patterns(workspace_root)
        found: List[str] = []
        truncated = False

        if search_target.is_file():
            rel = search_target.relative_to(workspace_root).as_posix()
            if _matches_file_glob(rel, file_glob):
                found.append(rel)
            return found, False

        for dirpath, dirnames, filenames in os.walk(search_target):
            cur = Path(dirpath)
            dirnames[:] = sorted(
                d for d in dirnames if not _is_ignored(cur / d, workspace_root, patterns)
            )
            for fname in sorted(filenames):
                fpath = cur / fname
                if _is_ignored(fpath, workspace_root, patterns):
                    continue
                rel = fpath.relative_to(workspace_root).as_posix()
                if not _matches_file_glob(rel, file_glob):
                    continue
                if len(found) >= max_results:
                    truncated = True
                    return found, truncated
                found.append(rel)
        return found, truncated

    def _python_search_content(
        self,
        *,
        workspace_root: Path,
        search_target: Path,
        query: str,
        file_glob: str,
        use_regex: bool,
        case_sensitive: bool,
        max_results: int,
    ) -> List[str]:
        patterns = _load_gitignore_patterns(workspace_root)
        flags = 0 if case_sensitive else re.IGNORECASE
        compiled = re.compile(query, flags) if use_regex else None
        needle = query if case_sensitive else query.lower()

        matches: List[str] = []

        def _scan_file(fpath: Path) -> None:
            if len(matches) > max_results:
                return
            try:
                if fpath.stat().st_size > MAX_PYTHON_FILE_BYTES:
                    return
                raw = fpath.read_bytes()
                if b"\x00" in raw[:4096]:
                    return
                text = raw.decode("utf-8", errors="replace")
            except Exception:
                return

            rel = fpath.relative_to(workspace_root).as_posix()
            for lineno, line in enumerate(text.splitlines(), 1):
                hit = (
                    bool(compiled.search(line))
                    if compiled is not None
                    else (needle in (line if case_sensitive else line.lower()))
                )
                if hit:
                    matches.append(f"{rel}:{lineno}: {line}")
                    if len(matches) > max_results:
                        return

        if search_target.is_file():
            rel = search_target.relative_to(workspace_root).as_posix()
            if _matches_file_glob(rel, file_glob):
                _scan_file(search_target)
            return matches

        for dirpath, dirnames, filenames in os.walk(search_target):
            if len(matches) > max_results:
                break
            cur = Path(dirpath)
            dirnames[:] = sorted(
                d for d in dirnames if not _is_ignored(cur / d, workspace_root, patterns)
            )
            for fname in sorted(filenames):
                if len(matches) > max_results:
                    break
                fpath = cur / fname
                if _is_ignored(fpath, workspace_root, patterns):
                    continue
                rel = fpath.relative_to(workspace_root).as_posix()
                if not _matches_file_glob(rel, file_glob):
                    continue
                _scan_file(fpath)

        return matches

    async def execute(self, params: Optional[Dict[str, Any]] = None, **kwargs: Any) -> ToolResult:
        merged = dict(params or {})
        merged.update(kwargs)

        mode = str(merged.get("mode") or "content").strip().lower()
        if mode not in ("content", "files"):
            return ToolResult(
                False,
                error=f"Invalid argument: 'mode' was {mode!r}. Expected 'content' or 'files'.",
                error_type="INVALID_ARGUMENTS",
                remedy_hint="Set mode='content' to grep file contents or mode='files' to list workspace files.",
                allowed_actions=["search_code"],
            )

        query = str(merged.get("query") or merged.get("pattern") or "").strip()
        path_str = str(merged.get("path") or ".").strip() or "."
        file_glob = str(merged.get("file_glob") or merged.get("glob") or "").strip()
        use_regex = bool(merged.get("regex", False))
        case_sensitive = bool(merged.get("case_sensitive", False))

        try:
            raw_max = int(merged.get("max_results") or DEFAULT_MAX_RESULTS)
        except (TypeError, ValueError):
            return ToolResult(
                False,
                error="Invalid argument: 'max_results' must be a positive integer.",
                error_type="INVALID_ARGUMENTS",
                remedy_hint="Pass an integer between 1 and 100 for 'max_results'.",
                allowed_actions=["search_code"],
            )
        max_results = max(1, min(raw_max, HARD_MAX_RESULTS))

        try:
            raw_chars = int(merged.get("max_output_chars") or DEFAULT_MAX_OUTPUT_CHARS)
        except (TypeError, ValueError):
            raw_chars = DEFAULT_MAX_OUTPUT_CHARS
        max_chars = max(512, min(raw_chars, HARD_MAX_OUTPUT_CHARS))

        cwd_param = merged.get("cwd")
        cwd_clean = str(cwd_param).strip() if cwd_param is not None else ""
        workspace_root = (
            Path(os.path.expanduser(cwd_clean)).resolve()
            if cwd_clean
            else Path.cwd().resolve()
        )
        if not workspace_root.is_dir():
            return ToolResult(
                False,
                error=f"Workspace root directory does not exist: {workspace_root}",
                error_type="PATH_NOT_FOUND",
                remedy_hint="Verify 'cwd' points to an existing directory.",
                allowed_actions=["search_code", "manage_workspace_file"],
            )

        raw_target = Path(os.path.expanduser(path_str)) if path_str.startswith("~") else Path(path_str)
        search_target = raw_target.resolve() if raw_target.is_absolute() else (workspace_root / raw_target).resolve()

        if not _is_within_root(search_target, workspace_root):
            return ToolResult(
                False,
                error=(
                    f"Invalid argument: path {path_str!r} resolves outside workspace root "
                    f"({workspace_root}). Path traversal outside workspace is blocked."
                ),
                error_type="INVALID_ARGUMENTS",
                remedy_hint="Use a relative path inside the workspace root (e.g., '.' or 'src').",
                allowed_actions=["search_code"],
            )

        if not search_target.exists():
            return ToolResult(
                False,
                error=f"Search path does not exist: {path_str!r} under {workspace_root}",
                error_type="PATH_NOT_FOUND",
                remedy_hint="Run search_code(mode='files') to inspect valid paths in the workspace.",
                allowed_actions=["search_code", "manage_workspace_file"],
            )

        if mode == "files":
            files, list_trunc = self._python_list_files(
                workspace_root=workspace_root,
                search_target=search_target,
                file_glob=file_glob,
                max_results=max_results,
            )
            bounded, char_trunc = self._bound_lines(files, max_results=max_results, max_chars=max_chars)
            return ToolResult(
                True,
                output={
                    "mode": "files",
                    "root": str(workspace_root),
                    "search_path": search_target.relative_to(workspace_root).as_posix() or ".",
                    "file_glob": file_glob or None,
                    "files": bounded,
                    "count": len(bounded),
                    "truncated": bool(list_trunc or char_trunc),
                    "formatted": "\n".join(bounded),
                },
            )

        # mode == "content"
        if not query:
            return ToolResult(
                False,
                error="Invalid argument: 'query' must be non-empty when mode='content'.",
                error_type="INVALID_ARGUMENTS",
                remedy_hint="Provide a non-empty 'query' string, or pass mode='files' to list workspace files.",
                allowed_actions=["search_code"],
            )

        if use_regex:
            try:
                re.compile(query)
            except re.error as exc:
                return ToolResult(
                    False,
                    error=f"Invalid argument: invalid regular expression {query!r}: {exc}",
                    error_type="INVALID_ARGUMENTS",
                    remedy_hint="Fix the regular expression syntax or set regex=false for literal search.",
                    allowed_actions=["search_code"],
                )

        engine = "python"
        raw_matches: Optional[List[str]] = None
        rg_bin = shutil.which("rg")
        if rg_bin and not bool(merged.get("_force_python_fallback", False)):
            rg_matches, rg_err = await self._rg_search_content(
                rg_bin=rg_bin,
                workspace_root=workspace_root,
                search_target=search_target,
                query=query,
                file_glob=file_glob,
                use_regex=use_regex,
                case_sensitive=case_sensitive,
                max_results=max_results,
            )
            if rg_matches is not None:
                raw_matches = rg_matches
                engine = "rg"
            elif rg_err and "regex parse error" in rg_err.lower():
                return ToolResult(
                    False,
                    error=f"Invalid argument: invalid regular expression {query!r}: {rg_err}",
                    error_type="INVALID_ARGUMENTS",
                    remedy_hint="Fix the regular expression syntax or set regex=false for literal search.",
                    allowed_actions=["search_code"],
                )

        if raw_matches is None:
            raw_matches = self._python_search_content(
                workspace_root=workspace_root,
                search_target=search_target,
                query=query,
                file_glob=file_glob,
                use_regex=use_regex,
                case_sensitive=case_sensitive,
                max_results=max_results,
            )

        bounded, truncated = self._bound_lines(raw_matches, max_results=max_results, max_chars=max_chars)
        return ToolResult(
            True,
            output={
                "mode": "content",
                "engine": engine,
                "root": str(workspace_root),
                "search_path": search_target.relative_to(workspace_root).as_posix() or ".",
                "query": query,
                "file_glob": file_glob or None,
                "matches": bounded,
                "match_count": len(bounded),
                "truncated": truncated,
                "formatted": "\n".join(bounded),
            },
        )
