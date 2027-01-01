"""Safe File Workspace Operations Tool for Zelyr.

Provides atomic and safe file operations:
1. read: Read file contents with line limits.
2. write: Atomic file write with automatic backup in /tmp/zelyr_backups/.
3. patch: Strict single-match verification string replacement with backup.
4. list_tree: Directory tree inspection respecting .gitignore up to depth 3.
"""

from __future__ import annotations

import ast
import fnmatch
import os
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from zelyr.core.file_backups import (
    BackupError,
    atomic_write_bytes,
    compact_backup_event,
    find_latest_backup_for_path,
    get_backup_dir,
    prepare_file_backup,
    undo_backup,
)
from zelyr.core.syntax_check import check_file_syntax
from zelyr.tools.core import BaseTool, ToolParameter, ToolResult

PRIMARY_BACKUP_DIR = Path.home() / ".cache" / "zelyr_backups"
LEGACY_BACKUP_DIR = Path(tempfile.gettempdir()) / "axiom_backups"
BACKUP_DIR = PRIMARY_BACKUP_DIR
DEFAULT_IGNORES = {
    ".git",
    "__pycache__",
    "node_modules",
    ".venv",
    "venv",
    ".cargo",
    "dist",
    "build",
    ".idea",
    ".vscode",
}

_last_modified_file: Optional[Path] = None


def get_last_modified_file() -> Optional[Path]:
    """Returns the last file path modified by write, patch, or rollback."""
    return _last_modified_file


def _unescape_double_escaped_text(text: str, suffix: str = "") -> str:
    """Repair literal \\n / \\t sequences when a model double-escapes multiline text onto one line."""
    if not text or "\n" in text or "\r" in text or "\\n" not in text:
        return text
    suffix_l = suffix.lower()
    is_python = suffix_l == ".py"
    if is_python:
        try:
            ast.parse(text)
            return text
        except SyntaxError:
            pass
    markers = ("\\n    ", "\\ndef ", "\\nclass ", "\\nimport ", "\\nfrom ", "\\nif ", "\\nreturn ", "\\n#")
    if text.count("\\n") < 2 and not any(m in text for m in markers):
        return text
    decoded = re.sub(r"(?<!\\)\\r\\n", "\n", text)
    decoded = re.sub(r"(?<!\\)\\n", "\n", decoded)
    decoded = re.sub(r"(?<!\\)\\t", "\t", decoded)
    if is_python:
        try:
            ast.parse(decoded)
            return decoded
        except SyntaxError:
            if any(m in text for m in markers):
                return decoded
            return text
    return decoded


_PATCH_QUOTE_ESCAPE_RE = re.compile(r'\\(\\|"|\')')
_PATCH_FULL_ESCAPE_RE = re.compile(r'\\(\\|"|\'|n|t|r)')


def _unescape_patch_quotes(text: str) -> str:
    """Decode double-escaped quotes (\\\" / \\') and escaped backslashes without altering newlines."""
    if not text or ('\\"' not in text and "\\'" not in text):
        return text
    return _PATCH_QUOTE_ESCAPE_RE.sub(lambda m: m.group(1), text)


def _unescape_patch_all(text: str) -> str:
    """Decode double-escaped quotes, newlines, tabs, and backslashes in a single pass."""
    if not text or "\\" not in text:
        return text
    _map = {"\\": "\\", '"': '"', "'": "'", "n": "\n", "t": "\t", "r": "\r"}
    return _PATCH_FULL_ESCAPE_RE.sub(lambda m: _map[m.group(1)], text)


def _build_patch_unescape_candidates(
    search_text: str,
    replace_text: str,
    suffix: str,
) -> List[tuple[str, str]]:
    """Build deterministic, deduplicated unescape candidates when exact patch search fails."""
    candidates: List[tuple[str, str]] = []
    seen = {(search_text, replace_text)}

    def _add(s: str, r: str) -> None:
        if s and (s, r) not in seen:
            seen.add((s, r))
            candidates.append((s, r))

    if "\n" not in search_text and "\\n" in search_text:
        _add(
            _unescape_double_escaped_text(search_text, suffix=suffix),
            _unescape_double_escaped_text(replace_text, suffix=suffix),
        )
    if '\\"' in search_text or "\\'" in search_text:
        _add(_unescape_patch_quotes(search_text), _unescape_patch_quotes(replace_text))
    if "\\" in search_text and any(tok in search_text for tok in ('\\"', "\\'", "\\n", "\\t")):
        _add(_unescape_patch_all(search_text), _unescape_patch_all(replace_text))
    return candidates


def _validate_python_syntax(content: str, target_path: Path, action_label: str) -> Optional[ToolResult]:
    """Return an error ToolResult if a .py file has a SyntaxError, else None."""
    if target_path.suffix.lower() != ".py":
        return None
    try:
        ast.parse(content, filename=str(target_path))
        return None
    except SyntaxError as exc:
        return ToolResult(
            False,
            error=(
                f"{action_label} aborted: {target_path.name} has Python SyntaxError "
                f"at line {exc.lineno}: {exc.msg}. Fix syntax/indentation and retry; "
                f"file was left unmodified."
            ),
            error_type="INVALID_ARGUMENTS",
            remedy_hint=(
                "Fix the Python syntax or indentation error (when using 'patch', include exact "
                "leading indentation in both search_text and every line of replace_text) and retry."
            ),
            allowed_actions=["manage_workspace_file"],
        )


class ManageWorkspaceFileTool(BaseTool):
    """Safely reads, writes, patches, rolls back, and inspects files in the workspace with atomic backups."""

    def __init__(self):
        super().__init__(
            tool_id="manage_workspace_file",
            name="manage_workspace_file",
            description=(
                "Tier 1 Safe Workspace File Operations: Inspect, create, edit, and revert repository files with atomic backups. "
                "Prefer 'patch' over 'write' when editing existing files so unrelated code and tests are preserved; "
                "include exact leading indentation in both search_text and replace_text. "
                "Actions: 'read' (read line-numbered contents with optional start_line/end_line and max_lines; returns tree if target is a directory), "
                "'write' (atomic full-file write for new files or intentional full rewrites, with backup), "
                "'patch' / 'replace' (strict single-occurrence replacement with atomic backup and nearby-line diagnostics on mismatch), "
                "'mkdir' / 'create_directory' (create directory with parents), "
                "'rollback' (atomic restore from latest backup), "
                "'list_tree' (tree up to depth 3 respecting .gitignore)."
            ),
        )
        self.parameters = [
            ToolParameter(
                name="action",
                type="string",
                description="File action: 'read', 'write', 'patch' (or 'replace'), 'mkdir', 'rollback', 'list_tree'.",
                required=True,
            ),
            ToolParameter(
                name="path",
                type="string",
                description="Required target file or dir path for read/write/patch.",
                required=False,
                default="",
            ),
            ToolParameter(
                name="content",
                type="string",
                description="String content to write when action is 'write'.",
                required=False,
                default="",
            ),
            ToolParameter(
                name="search_text",
                type="string",
                description=(
                    "Exact raw file text to find and replace when action is 'patch' (must appear exactly once; "
                    "include exact leading indentation and NEVER include line-number prefixes like '12: ')."
                ),
                required=False,
                default="",
            ),
            ToolParameter(
                name="replace_text",
                type="string",
                description=(
                    "Exact replacement raw file text when action is 'patch' "
                    "(match target indentation; NEVER include line-number prefixes like '12: ')."
                ),
                required=False,
                default="",
            ),
            ToolParameter(
                name="start_line",
                type="integer",
                description="Optional 1-based inclusive starting line number when action is 'read'.",
                required=False,
                default=None,
            ),
            ToolParameter(
                name="end_line",
                type="integer",
                description="Optional 1-based inclusive ending line number when action is 'read'.",
                required=False,
                default=None,
            ),
            ToolParameter(
                name="max_lines",
                type="integer",
                description="Maximum lines to read when action is 'read' (default: 200).",
                required=False,
                default=200,
            ),
            ToolParameter(
                name="cwd",
                type="string",
                description="Optional directory override; omit unless intentionally resolving relative paths outside workspace root.",
                required=False,
                default=None,
            ),
        ]

    def _resolve_path(self, path_str: str, cwd: Optional[Path] = None) -> Path:
        base_dir = cwd if cwd is not None else Path.cwd()
        if not path_str or path_str.strip() == "":
            return base_dir
        expanded = os.path.expanduser(path_str.strip()) if path_str.strip().startswith("~") else path_str.strip()
        p = Path(expanded)
        if p.is_absolute():
            return p.resolve()
        return (base_dir / p).resolve()

    def _raw_target_path(self, path_str: str, cwd: Optional[Path] = None) -> Path:
        base_dir = cwd if cwd is not None else Path.cwd()
        if not path_str or path_str.strip() == "":
            return base_dir
        expanded = os.path.expanduser(path_str.strip()) if path_str.strip().startswith("~") else path_str.strip()
        p = Path(expanded)
        if p.is_absolute():
            return p
        return base_dir / p

    def _create_backup(self, file_path: Path) -> Optional[str]:
        if not file_path.is_file():
            return None
        handle = prepare_file_backup(file_path, tool_name="manage_workspace_file")
        handle.finalize_failure("legacy _create_backup helper unused", cleanup_if_untouched=False)
        return handle.backup_path

    def _load_gitignore_patterns(self, root_dir: Path) -> List[str]:
        patterns = list(DEFAULT_IGNORES)
        gitignore = root_dir / ".gitignore"
        if gitignore.is_file():
            try:
                for line in gitignore.read_text(encoding="utf-8", errors="replace").splitlines():
                    cleaned = line.strip()
                    if cleaned and not cleaned.startswith("#"):
                        patterns.append(cleaned.rstrip("/"))
            except Exception:
                pass
        return patterns

    def _is_ignored(self, path: Path, root: Path, patterns: List[str]) -> bool:
        name = path.name
        if name in DEFAULT_IGNORES:
            return True
        try:
            rel = str(path.relative_to(root))
        except ValueError:
            rel = path.name

        for pat in patterns:
            if fnmatch.fnmatch(name, pat) or fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(f"{name}/", pat):
                return True
        return False

    @staticmethod
    def _find_nearby_context(current_content: str, search_text: str, max_context_lines: int = 15) -> List[str]:
        """Return bounded line-numbered snippets near the closest matching line for patch recovery."""
        file_lines = current_content.splitlines()
        if not file_lines:
            return []
        search_lines = [ln.strip() for ln in search_text.splitlines() if ln.strip()]
        anchor = search_lines[0] if search_lines else search_text.strip()
        if not anchor:
            return [f"{i}: {ln}" for i, ln in enumerate(file_lines[:max_context_lines], 1)]

        # Score lines by exact stripped match, substring match, or token overlap
        anchor_low = anchor.lower()
        anchor_tokens = {tok for tok in re.findall(r"[A-Za-z0-9_]+", anchor_low) if len(tok) >= 2}
        best_idx = -1
        best_score = 0
        for idx, fline in enumerate(file_lines):
            stripped = fline.strip()
            low = stripped.lower()
            if not low:
                continue
            score = 0
            if low == anchor_low:
                score = 100
            elif anchor_low in low or (len(low) >= 4 and low in anchor_low):
                score = 60
            elif anchor_tokens:
                line_tokens = set(re.findall(r"[A-Za-z0-9_]+", low))
                overlap = len(anchor_tokens & line_tokens)
                if overlap:
                    score = overlap * 10
            if score > best_score:
                best_score = score
                best_idx = idx

        if best_idx < 0:
            return [f"{i}: {ln}" for i, ln in enumerate(file_lines[:max_context_lines], 1)]

        half = max(2, max_context_lines // 2)
        lo = max(0, best_idx - half)
        hi = min(len(file_lines), lo + max_context_lines)
        return [f"{i}: {file_lines[i - 1]}" for i in range(lo + 1, hi + 1)]

    @staticmethod
    def _find_match_line_numbers(current_content: str, search_text: str) -> List[int]:
        """Return 1-based starting line numbers for every exact occurrence of search_text."""
        positions: List[int] = []
        start = 0
        while True:
            idx = current_content.find(search_text, start)
            if idx < 0:
                break
            line_no = current_content.count("\n", 0, idx) + 1
            positions.append(line_no)
            start = idx + max(1, len(search_text))
        return positions

    @staticmethod
    def _find_trailing_ws_tolerant_spans(
        current_content: str,
        search_text: str,
    ) -> List[tuple[int, int, int]]:
        """Find spans where multiline search_text matches line-for-line ignoring trailing spaces/tabs only.

        Preserves strict leading indentation and every non-trailing-whitespace character on every line.
        Returns a list of (start_char_offset, end_char_offset, 1_based_start_line) tuples.
        """
        if "\n" not in search_text:
            return []
        search_lines = search_text.splitlines(keepends=False)
        if not search_lines:
            return []
        has_trailing_nl = search_text.endswith("\n")
        norm_search = [ln.rstrip(" \t\r") for ln in search_lines]

        file_raw_lines = current_content.splitlines(keepends=True)
        if len(file_raw_lines) < len(search_lines):
            return []
        norm_file = [ln.rstrip("\r\n").rstrip(" \t") for ln in file_raw_lines]

        # Precompute character start offsets for every line in current_content
        line_offsets: List[int] = []
        pos = 0
        for raw_ln in file_raw_lines:
            line_offsets.append(pos)
            pos += len(raw_ln)

        n_search = len(norm_search)
        matches: List[tuple[int, int, int]] = []
        for idx in range(len(norm_file) - n_search + 1):
            if norm_file[idx : idx + n_search] == norm_search:
                start_off = line_offsets[idx]
                last_idx = idx + n_search - 1
                last_raw = file_raw_lines[last_idx]
                if has_trailing_nl:
                    end_off = line_offsets[last_idx] + len(last_raw)
                else:
                    end_off = line_offsets[last_idx] + len(last_raw.rstrip("\r\n"))
                matches.append((start_off, end_off, idx + 1))
        return matches

    @staticmethod
    def _attach_file_preview(payload: Dict[str, Any], content: str, key: str) -> None:
        """Attach line_count and a bounded file content preview for small edits."""
        lines = content.splitlines()
        payload["line_count"] = len(lines)
        if len(lines) <= 60 and len(content) <= 2400:
            payload[key] = content

    def _build_tree(
        self,
        current: Path,
        root: Path,
        patterns: List[str],
        depth: int,
        max_depth: int,
        budget: Optional[List[int]] = None,
    ) -> List[Dict[str, Any]]:
        if depth > max_depth or not current.is_dir():
            return []
        if budget is not None and budget[0] <= 0:
            return []
        items = []
        try:
            entries = sorted(current.iterdir(), key=lambda e: (not e.is_dir(), e.name.lower()))
            for entry in entries:
                if budget is not None and budget[0] <= 0:
                    break
                if self._is_ignored(entry, root, patterns):
                    continue
                if budget is not None:
                    budget[0] -= 1
                item_info: Dict[str, Any] = {
                    "name": entry.name,
                    "path": str(entry.relative_to(root)),
                    "type": "directory" if entry.is_dir() else "file",
                }
                if entry.is_dir() and depth < max_depth and (budget is None or budget[0] > 0):
                    item_info["children"] = self._build_tree(
                        entry, root, patterns, depth + 1, max_depth, budget=budget
                    )
                items.append(item_info)
        except PermissionError:
            pass
        return items

    def _list_directory_tree(
        self,
        target_path: Path,
        path_str: str,
        cwd_dir: Optional[Path],
        *,
        from_read: bool = False,
        max_entries: int = 120,
    ) -> ToolResult:
        """List directory tree with root-path safeguard and bounded entry count."""
        if path_str == "/" and cwd_dir is None and Path.cwd().resolve() != Path("/"):
            return ToolResult(
                False,
                error="Path '/' targets the Linux root filesystem, not the workspace. Pass '.' to inspect the current workspace directory.",
            )
        patterns = self._load_gitignore_patterns(target_path)
        budget = [max_entries]
        tree_items = self._build_tree(target_path, target_path, patterns, depth=1, max_depth=3, budget=budget)
        truncated = budget[0] <= 0
        payload: Dict[str, Any] = {
            "root": str(target_path),
            "depth": 3,
            "entries": tree_items,
            "count": len(tree_items),
            "truncated": truncated,
        }
        if from_read:
            payload["note"] = "Path is a directory; returned directory listing (use action='read' on a file path to read file contents)."
        return ToolResult(True, output=payload)

    async def execute(self, params: Optional[Dict[str, Any]] = None, **kwargs) -> ToolResult:
        global _last_modified_file
        merged = dict(params or {})
        merged.update(kwargs)

        raw_action = str(merged.get("action") or "").strip().lower()
        if not raw_action:
            if any(k in merged for k in ("search_text", "replace_text", "old_text", "new_text")):
                raw_action = "patch"
            elif "content" in merged:
                raw_action = "write"
            else:
                raw_action = "read"
        if raw_action == "replace":
            raw_action = "patch"
        action = raw_action
        path_str = str(merged.get("path") or "").strip()
        cwd_param = merged.get("cwd")
        cwd_clean = str(cwd_param).strip() if cwd_param is not None else ""
        cwd_dir = (
            Path(os.path.expanduser(cwd_clean)).resolve()
            if cwd_clean
            else None
        )
        target_path = self._resolve_path(path_str, cwd=cwd_dir)

        if action == "read":
            if not target_path.exists():
                return ToolResult(False, error=f"File not found: {target_path}")
            if target_path.is_dir():
                return self._list_directory_tree(target_path, path_str, cwd_dir, from_read=True)
            if not target_path.is_file():
                return ToolResult(False, error=f"Path is not a regular file: {target_path}")

            try:
                max_lines = int(merged.get("max_lines") or 200)
            except (ValueError, TypeError):
                max_lines = 200
            max_lines = max(1, min(max_lines, 2000))

            start_line_raw = merged.get("start_line")
            end_line_raw = merged.get("end_line")
            start_line: Optional[int] = None
            end_line: Optional[int] = None
            if start_line_raw is not None:
                try:
                    if isinstance(start_line_raw, bool):
                        raise ValueError("bool")
                    start_line = int(start_line_raw)
                except (ValueError, TypeError):
                    return ToolResult(
                        False,
                        error=f"Invalid argument: 'start_line' must be a positive integer, got {start_line_raw!r}.",
                        error_type="INVALID_ARGUMENTS",
                        remedy_hint="Pass a 1-based integer for 'start_line'.",
                        allowed_actions=["manage_workspace_file"],
                    )
                if start_line < 1:
                    return ToolResult(
                        False,
                        error=f"Invalid argument: 'start_line' must be >= 1, got {start_line}.",
                        error_type="INVALID_ARGUMENTS",
                        remedy_hint="Use 1-based line numbers (start_line >= 1).",
                        allowed_actions=["manage_workspace_file"],
                    )
            if end_line_raw is not None:
                try:
                    if isinstance(end_line_raw, bool):
                        raise ValueError("bool")
                    end_line = int(end_line_raw)
                except (ValueError, TypeError):
                    return ToolResult(
                        False,
                        error=f"Invalid argument: 'end_line' must be a positive integer, got {end_line_raw!r}.",
                        error_type="INVALID_ARGUMENTS",
                        remedy_hint="Pass a 1-based integer for 'end_line'.",
                        allowed_actions=["manage_workspace_file"],
                    )
                if end_line < 1:
                    return ToolResult(
                        False,
                        error=f"Invalid argument: 'end_line' must be >= 1, got {end_line}.",
                        error_type="INVALID_ARGUMENTS",
                        remedy_hint="Use 1-based line numbers (end_line >= 1).",
                        allowed_actions=["manage_workspace_file"],
                    )
            if start_line is not None and end_line is not None and end_line < start_line:
                return ToolResult(
                    False,
                    error=f"Invalid argument: 'end_line' ({end_line}) must be >= 'start_line' ({start_line}).",
                    error_type="INVALID_ARGUMENTS",
                    remedy_hint="Ensure end_line >= start_line.",
                    allowed_actions=["manage_workspace_file"],
                )

            try:
                content = target_path.read_text(encoding="utf-8", errors="replace")
                all_lines = content.splitlines()
                total_lines = len(all_lines)
                eff_start = start_line if start_line is not None else 1
                if total_lines == 0:
                    read_lines: List[str] = []
                    eff_end = 0
                    truncated = False
                else:
                    if eff_start > total_lines:
                        return ToolResult(
                            False,
                            error=f"Invalid argument: start_line ({eff_start}) exceeds total_lines ({total_lines}) in {target_path.name}.",
                            error_type="INVALID_ARGUMENTS",
                            remedy_hint=f"Pass start_line between 1 and {total_lines}.",
                            allowed_actions=["manage_workspace_file"],
                        )
                    req_end = min(end_line, total_lines) if end_line is not None else total_lines
                    capped_end = min(req_end, eff_start + max_lines - 1)
                    read_lines = all_lines[eff_start - 1 : capped_end]
                    eff_end = eff_start + len(read_lines) - 1
                    truncated = capped_end < req_end or (end_line is None and capped_end < total_lines)

                numbered = "\n".join(
                    f"{eff_start + idx}: {line}" for idx, line in enumerate(read_lines)
                )

                return ToolResult(
                    True,
                    output={
                        "path": str(target_path),
                        "content": "\n".join(read_lines),
                        "numbered_content": numbered,
                        "start_line": eff_start if read_lines else 0,
                        "end_line": eff_end,
                        "lines_read": len(read_lines),
                        "total_lines": total_lines,
                        "truncated": truncated,
                    },
                )
            except Exception as e:
                return ToolResult(False, error=f"Failed to read file {target_path}: {e}")

        elif action == "write":
            if not path_str:
                return ToolResult(
                    False,
                    error=(
                        "Target path must be provided for write action. "
                        'Example: {"action": "write", "path": "<file>", "content": "<text>"}'
                    ),
                )

            raw_target = self._raw_target_path(path_str, cwd=cwd_dir)
            content = _unescape_double_escaped_text(
                str(merged.get("content", "")),
                suffix=target_path.suffix,
            )
            syntax_err = _validate_python_syntax(content, target_path, "Write")
            if syntax_err is not None:
                return syntax_err

            try:
                handle = prepare_file_backup(raw_target, tool_name="manage_workspace_file")
            except BackupError as exc:
                return ToolResult(False, error=f"Write aborted ({exc.code}): {exc.message}", error_type=exc.code)

            try:
                encoded = content.encode("utf-8")
                atomic_write_bytes(handle.target_path, encoded, mode=handle.record.get("file_mode"))
                rec = handle.finalize_success(post_bytes=encoded)
                _last_modified_file = handle.target_path
                b_meta = compact_backup_event(rec)
                post_err = check_file_syntax(handle.target_path)
                if post_err is not None:
                    return ToolResult(
                        False,
                        error=f"Syntax check failed for {handle.target_path.name}: {post_err} (backup_id={rec['backup_id']})",
                        error_type="SYNTAX_ERROR",
                        output={
                            "path": str(handle.target_path),
                            "backup": rec.get("backup_path"),
                            **b_meta,
                            "syntax_error": post_err,
                        },
                        metadata=b_meta,
                    )
                out_payload: Dict[str, Any] = {
                    "path": str(handle.target_path),
                    "bytes_written": len(encoded),
                    "backup": rec.get("backup_path"),
                    **b_meta,
                    "message": f"Successfully wrote {len(content)} characters to {handle.target_path.name}.",
                }
                self._attach_file_preview(out_payload, content, "written_content")
                return ToolResult(True, output=out_payload, metadata=b_meta)
            except Exception as e:
                handle.finalize_failure(str(e), cleanup_if_untouched=True)
                return ToolResult(False, error=f"Failed to write file {handle.target_path}: {e}")

        elif action == "patch":
            if not path_str:
                return ToolResult(
                    False,
                    error=(
                        "Missing required parameter 'path' for patch action. "
                        'Example: {"action": "patch", "path": "<file>", "search_text": "<old>", "replace_text": "<new>"}'
                    ),
                )
            if target_path.is_dir():
                return ToolResult(
                    False,
                    error=f"Missing required parameter 'path': expected a file path for patch action, got directory {target_path}.",
                )
            if not target_path.is_file():
                return ToolResult(False, error=f"File does not exist to patch: {target_path}")

            search_text = str(
                merged.get("search_text")
                if merged.get("search_text") is not None
                else merged.get("old_text", "")
            )
            replace_text = str(
                merged.get("replace_text")
                if merged.get("replace_text") is not None
                else merged.get("new_text", "")
            )

            if not search_text:
                return ToolResult(
                    False,
                    error="search_text must not be empty for patch action.",
                    error_type="INVALID_ARGUMENTS",
                    remedy_hint="Provide a non-empty exact 'search_text' block from the file.",
                    allowed_actions=["manage_workspace_file"],
                )

            try:
                current_content = target_path.read_text(encoding="utf-8", errors="replace")
                count = current_content.count(search_text)
                tolerant_span: Optional[tuple[int, int, int]] = None
                tolerant_match_lines: Optional[List[int]] = None

                if count == 0 and "\n" in search_text:
                    tws_spans = self._find_trailing_ws_tolerant_spans(current_content, search_text)
                    if len(tws_spans) == 1:
                        tolerant_span = tws_spans[0]
                        count = 1
                    elif len(tws_spans) > 1:
                        count = len(tws_spans)
                        tolerant_match_lines = [s[2] for s in tws_spans]

                if count == 0:
                    for cand_search, cand_replace in _build_patch_unescape_candidates(
                        search_text, replace_text, target_path.suffix
                    ):
                        c_count = current_content.count(cand_search)
                        c_span: Optional[tuple[int, int, int]] = None
                        c_lines: Optional[List[int]] = None
                        if c_count == 0 and "\n" in cand_search:
                            tws_spans = self._find_trailing_ws_tolerant_spans(current_content, cand_search)
                            if len(tws_spans) == 1:
                                c_span = tws_spans[0]
                                c_count = 1
                            elif len(tws_spans) > 1:
                                c_count = len(tws_spans)
                                c_lines = [s[2] for s in tws_spans]
                        if c_count >= 1:
                            search_text = cand_search
                            replace_text = cand_replace
                            count = c_count
                            tolerant_span = c_span
                            tolerant_match_lines = c_lines
                            break

                if count == 0:
                    nearby = self._find_nearby_context(current_content, search_text)
                    has_line_prefixes = bool(re.search(r"(?:^|\n)\s*\d+:\s", search_text))
                    err_msg = (
                        f"Patch aborted: search_text appeared 0 times in {target_path.name}. "
                        "Verify exact indentation and whitespace."
                    )
                    remedy = (
                        "Remove line-number prefixes (e.g. '12: ') from search_text and replace_text — "
                        "pass only raw file lines with exact leading indentation."
                        if has_line_prefixes
                        else (
                            "Inspect 'nearby_lines' or call manage_workspace_file(action='read', path=..., "
                            "start_line=..., end_line=...) to copy exact raw indentation/whitespace "
                            "(without line-number prefixes like '12: ') before retrying patch."
                        )
                    )
                    return ToolResult(
                        False,
                        output={
                            "success": False,
                            "error_type": "PATCH_TARGET_NOT_FOUND",
                            "path": str(target_path),
                            "occurrences": 0,
                            "nearby_lines": nearby,
                            "error": err_msg,
                            "retryable": True,
                        },
                        error=err_msg,
                        error_type="PATCH_TARGET_NOT_FOUND",
                        remedy_hint=remedy,
                        allowed_actions=["manage_workspace_file"],
                    )
                if count > 1:
                    match_lines = (
                        tolerant_match_lines
                        if tolerant_match_lines is not None
                        else self._find_match_line_numbers(current_content, search_text)
                    )
                    err_msg = (
                        f"Patch aborted: search_text appeared {count} times in {target_path.name} "
                        f"(at lines {match_lines}). Patch requires exact single occurrence to prevent accidental corruption."
                    )
                    return ToolResult(
                        False,
                        output={
                            "success": False,
                            "error_type": "INVALID_ARGUMENTS",
                            "path": str(target_path),
                            "occurrences": count,
                            "match_lines": match_lines,
                            "error": err_msg,
                            "retryable": True,
                        },
                        error=err_msg,
                        error_type="INVALID_ARGUMENTS",
                        remedy_hint=(
                            f"Include surrounding context lines around one of lines {match_lines} so "
                            "'search_text' matches uniquely."
                        ),
                        allowed_actions=["manage_workspace_file"],
                    )

                if tolerant_span is not None:
                    s_off, e_off, _ = tolerant_span
                    new_content = current_content[:s_off] + replace_text + current_content[e_off:]
                else:
                    new_content = current_content.replace(search_text, replace_text, 1)
                syntax_err = _validate_python_syntax(new_content, target_path, "Patch")
                if syntax_err is not None:
                    return syntax_err

                raw_target = self._raw_target_path(path_str, cwd=cwd_dir)
                try:
                    handle = prepare_file_backup(raw_target, tool_name="manage_workspace_file")
                except BackupError as exc:
                    return ToolResult(False, error=f"Patch aborted ({exc.code}): {exc.message}", error_type=exc.code)
                try:
                    encoded = new_content.encode("utf-8")
                    atomic_write_bytes(handle.target_path, encoded, mode=handle.record.get("file_mode"))
                    rec = handle.finalize_success(post_bytes=encoded)
                    _last_modified_file = handle.target_path
                except Exception as patch_exc:
                    handle.finalize_failure(str(patch_exc), cleanup_if_untouched=True)
                    raise

                b_meta = compact_backup_event(rec)
                post_err = check_file_syntax(handle.target_path)
                if post_err is not None:
                    return ToolResult(
                        False,
                        error=f"Syntax check failed for {handle.target_path.name}: {post_err} (backup_id={rec['backup_id']})",
                        error_type="SYNTAX_ERROR",
                        output={
                            "path": str(handle.target_path),
                            "backup": rec.get("backup_path"),
                            **b_meta,
                            "syntax_error": post_err,
                        },
                        metadata=b_meta,
                    )
                out_payload: Dict[str, Any] = {
                    "path": str(handle.target_path),
                    "backup": rec.get("backup_path"),
                    **b_meta,
                    "occurrences_replaced": 1,
                    "message": f"Successfully patched {handle.target_path.name}.",
                }
                self._attach_file_preview(out_payload, new_content, "patched_content")
                return ToolResult(True, output=out_payload, metadata=b_meta)
            except Exception as e:
                return ToolResult(False, error=f"Failed to patch file {target_path}: {e}")

        elif action in ("rollback", "undo", "revert"):
            backup_id_arg = str(merged.get("backup_id") or "").strip()
            if backup_id_arg:
                res = undo_backup(backup_id_arg)
                if res.get("ok"):
                    _last_modified_file = Path(str(res["original_path"])) if res.get("original_path") else None
                    return ToolResult(True, output=res, metadata=res)
                return ToolResult(False, output=res, error=res.get("message") or res.get("error"), error_type=res.get("error"))

            if not path_str:
                return ToolResult(
                    False,
                    error=(
                        "Target path must be provided for rollback action. "
                        'Example: {"action": "rollback", "path": "<file>"}'
                    ),
                )

            latest_meta = find_latest_backup_for_path(target_path)
            if latest_meta is not None:
                res = undo_backup(str(latest_meta["backup_id"]))
                if res.get("ok"):
                    _last_modified_file = target_path
                    return ToolResult(True, output=res, metadata=res)
                return ToolResult(False, output=res, error=res.get("message") or res.get("error"), error_type=res.get("error"))

            candidate_dirs = [get_backup_dir(), PRIMARY_BACKUP_DIR, LEGACY_BACKUP_DIR]
            matching_backups = []
            filename = target_path.name
            for b_dir in candidate_dirs:
                if not b_dir.exists():
                    continue
                for bak in b_dir.glob(f"{filename}.*.bak"):
                    parts = bak.name.rsplit(".", 2)
                    if len(parts) >= 3 and parts[-1] == "bak" and parts[-2].isdigit():
                        try:
                            ts = int(parts[-2])
                            matching_backups.append((ts, bak))
                        except ValueError:
                            pass

            if not matching_backups:
                return ToolResult(False, error=f"No backup found in {PRIMARY_BACKUP_DIR} for this file.")

            matching_backups.sort(key=lambda x: x[0], reverse=True)
            latest_ts, latest_bak = matching_backups[0]

            try:
                content = latest_bak.read_text(encoding="utf-8")
                target_path.parent.mkdir(parents=True, exist_ok=True)
                target_path.write_text(content, encoding="utf-8")
                try:
                    shutil.copymode(latest_bak, target_path)
                except Exception:
                    pass
                _last_modified_file = target_path
                restored_size = len(content.encode("utf-8"))

                try:
                    latest_bak.unlink()
                except Exception:
                    pass

                return ToolResult(
                    True,
                    output={
                        "action": "rollback",
                        "restored_path": str(target_path),
                        "backup_source": str(latest_bak),
                        "timestamp": latest_ts,
                        "bytes": restored_size,
                        "message": f"Successfully restored {target_path.name} from backup {latest_bak.name}.",
                    },
                )
            except Exception as e:
                return ToolResult(False, error=f"Failed to restore file {target_path} from backup: {e}")

        elif action in ("mkdir", "create_directory", "create_dir"):
            if not path_str:
                return ToolResult(False, error="Target directory path must be provided for mkdir action.")
            try:
                target_path.mkdir(parents=True, exist_ok=True)
                return ToolResult(
                    True,
                    output={
                        "path": str(target_path),
                        "created": True,
                        "message": f"Directory ready: {target_path}",
                    },
                )
            except Exception as e:
                return ToolResult(False, error=f"Failed to create directory {target_path}: {e}")

        elif action in ("list_tree", "tree", "list"):
            if not target_path.exists():
                return ToolResult(False, error=f"Directory does not exist: {target_path}")
            if not target_path.is_dir():
                return ToolResult(False, error=f"Path is not a directory: {target_path}")
            return self._list_directory_tree(target_path, path_str, cwd_dir, from_read=False)

        else:
            return ToolResult(
                False,
                error=f"Unsupported file action: '{action}'. Supported actions: read, write, patch, mkdir, rollback, list_tree.",
            )
