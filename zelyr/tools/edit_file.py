"""Surgical exact-block file editing tool with verification auto-rollback."""

from __future__ import annotations

import os
import shlex
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

from zelyr.core.file_backups import (
    BackupError,
    compact_backup_event,
    prepare_file_backup,
)
from zelyr.core.syntax_check import check_file_syntax
from zelyr.tools.core import BaseTool, ToolParameter, ToolResult

REQUIRED_RING = 1
TIER = 1
TUI_HINT = "✎ Applying surgical file edit..."


def _line_numbers(text: str, needle: str) -> List[int]:
    if not needle:
        return []
    lines: List[int] = []
    start = 0
    while True:
        idx = text.find(needle, start)
        if idx < 0:
            break
        lines.append(text.count("\n", 0, idx) + 1)
        start = idx + max(1, len(needle))
    return lines


def _atomic_write(path: Path, content: str, mode: Optional[int] = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


class EditFileTool(BaseTool):
    """Replace exactly one unique block in a file, with verification and rollback."""

    REQUIRED_RING: int = REQUIRED_RING
    TIER: int = TIER
    required_ring: int = REQUIRED_RING

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(
            tool_id="edit_file",
            name="edit_file",
            description=(
                "Surgically replace exactly one unique block of text in a file "
                "(old_text -> new_text), rejecting ambiguous matches. Creates a .bak "
                "backup and, when verify_cmd is supplied, runs it and automatically "
                "rolls the edit back if verification fails."
            ),
            tier=TIER,
            token_cost=120,
        )
        self.add_parameter(
            ToolParameter(
                name="path",
                type="string",
                description="File path to edit (absolute, or relative to the workspace).",
                required=True,
            )
        )
        self.add_parameter(
            ToolParameter(
                name="old_text",
                type="string",
                description="Exact block of existing text to replace. Must match exactly once.",
                required=True,
            )
        )
        self.add_parameter(
            ToolParameter(
                name="new_text",
                type="string",
                description="Replacement text for the matched block.",
                required=True,
            )
        )
        self.add_parameter(
            ToolParameter(
                name="verify_cmd",
                type="string",
                description="Optional verification command (e.g. 'pytest -q'); non-zero rolls back.",
                required=False,
                default="",
            )
        )

    def execute(self, params: Optional[Dict[str, Any]] = None, **kwargs: Any) -> ToolResult:
        data: Dict[str, Any] = params if isinstance(params, dict) else {}
        raw_path = str(data.get("path") or kwargs.get("path") or "").strip()
        old_text = str(data.get("old_text") if "old_text" in data else kwargs.get("old_text") or "")
        new_text = str(data.get("new_text") if "new_text" in data else kwargs.get("new_text") or "")
        verify_cmd = str(data.get("verify_cmd") or kwargs.get("verify_cmd") or "").strip()
        workspace_root = data.get("workspace_root") or kwargs.get("workspace_root")

        if not raw_path:
            return ToolResult(success=False, error="InputValidationError: 'path' is required.", error_type="invalid_argument")
        if not old_text:
            return ToolResult(success=False, error="InputValidationError: 'old_text' must be non-empty.", error_type="invalid_argument")
        if old_text == new_text:
            return ToolResult(success=False, error="InputValidationError: 'new_text' is identical to 'old_text'.", error_type="invalid_argument")

        raw_candidate = Path(raw_path).expanduser()
        if not raw_candidate.is_absolute():
            raw_candidate = Path.cwd() / raw_candidate
        if raw_candidate.is_symlink():
            return ToolResult(
                success=False,
                error=f"SymlinkRejectedError: Refusing to follow symlink '{raw_candidate}'.",
                error_type="symlink_rejected",
            )
        path = raw_candidate.resolve(strict=False)
        if workspace_root is not None:
            root = Path(str(workspace_root)).expanduser().resolve(strict=False)
            try:
                path.relative_to(root)
            except ValueError:
                return ToolResult(
                    success=False,
                    error=f"PathContainmentError: '{path}' escapes workspace root '{root}'.",
                    error_type="path_containment",
                )
        if not path.is_file():
            return ToolResult(success=False, error=f"File not found: {path}", error_type="not_found")

        original = path.read_text(encoding="utf-8")
        occurrences = original.count(old_text)
        if occurrences == 0:
            return ToolResult(
                success=False,
                error=(
                    "EditConflictError: old_text was not found. Re-read the file and "
                    "copy the exact block, including indentation."
                ),
                error_type="not_found",
                metadata={"path": str(path)},
            )
        if occurrences > 1:
            lines = _line_numbers(original, old_text)
            hints = ", ".join(str(n) for n in lines[:10])
            return ToolResult(
                success=False,
                error=(
                    f"EditConflictError: old_text matches {occurrences} locations "
                    f"(lines {hints}). Add surrounding context so it matches exactly once."
                ),
                error_type="ambiguous_match",
                metadata={"path": str(path), "matches": occurrences, "lines": lines},
            )

        mode = path.stat().st_mode & 0o7777
        checkpoint_id = None
        try:
            from zelyr.engine.checkpoints import record_file_checkpoint

            checkpoint = record_file_checkpoint(path, reason="edit_file")
            if checkpoint:
                checkpoint_id = checkpoint.get("id")
        except Exception:
            checkpoint_id = None
        try:
            handle = prepare_file_backup(
                raw_candidate,
                tool_name="edit_file",
                workspace_root=Path(str(workspace_root)).expanduser() if workspace_root is not None else None,
            )
        except BackupError as exc:
            return ToolResult(
                success=False,
                error=f"BackupError ({exc.code}): {exc.message}",
                error_type=exc.code,
            )

        updated = original.replace(old_text, new_text, 1)
        try:
            _atomic_write(path, updated, mode)
        except Exception as exc:
            handle.finalize_failure(str(exc), cleanup_if_untouched=True)
            return ToolResult(success=False, error=f"EditWriteError: {exc}", error_type="io_error")

        verify_output = ""
        if verify_cmd:
            from zelyr.config import get_config
            from zelyr.engine.execution_policy import evaluate_direct_tool_policy

            decision = evaluate_direct_tool_policy(
                "execute_command",
                {"command": verify_cmd},
                workspace_root=workspace_root,
                zelyr_config=get_config(),
                source_surface="edit_file.verify",
            )
            if not bool(getattr(decision, "allowed", False)):
                _atomic_write(path, original, mode)
                handle.finalize_failure("verify_cmd blocked by policy", cleanup_if_untouched=True)
                return ToolResult(
                    success=False,
                    error=(
                        "VerificationBlocked: verify_cmd was denied by execution policy: "
                        f"{getattr(decision, 'reason', 'denied')}"
                    ),
                    error_type="policy_denied",
                    metadata={"path": str(path), "rolled_back": True},
                )
            try:
                argv = shlex.split(verify_cmd)
                proc = subprocess.run(
                    argv,
                    cwd=str(path.parent),
                    capture_output=True,
                    text=True,
                    timeout=180,
                )
                verify_output = (proc.stdout or "") + (proc.stderr or "")
                if proc.returncode != 0:
                    _atomic_write(path, original, mode)
                    handle.finalize_failure(f"verify_cmd exited {proc.returncode}", cleanup_if_untouched=True)
                    tail = "\n".join(verify_output.strip().splitlines()[-20:])
                    return ToolResult(
                        success=False,
                        error=(
                            f"VerificationFailed: '{verify_cmd}' exited {proc.returncode}. "
                            "Edit rolled back."
                            + (f"\n{tail}" if tail else "")
                        ),
                        error_type="verification_failed",
                        metadata={
                            "path": str(path),
                            "rolled_back": True,
                            "verify_cmd": verify_cmd,
                            "exit_code": proc.returncode,
                            "output": tail,
                        },
                    )
            except Exception as exc:
                _atomic_write(path, original, mode)
                handle.finalize_failure(str(exc), cleanup_if_untouched=True)
                return ToolResult(
                    success=False,
                    error=f"VerificationError: could not run '{verify_cmd}': {exc}. Edit rolled back.",
                    error_type="verification_error",
                    metadata={"path": str(path), "rolled_back": True},
                )

        rec = handle.finalize_success(post_bytes=updated.encode("utf-8"))
        b_meta = compact_backup_event(rec)
        post_err = check_file_syntax(path)
        if post_err is not None:
            return ToolResult(
                success=False,
                error=f"Syntax check failed for {path.name}: {post_err} (backup_id={rec['backup_id']})",
                error_type="syntax_error",
                metadata={
                    "path": str(path),
                    "backup": rec.get("backup_path"),
                    **b_meta,
                    "syntax_error": post_err,
                    "checkpoint_id": checkpoint_id,
                },
            )
        return ToolResult(
            success=True,
            output=(
                f"Edited {path} (1 replacement, {len(old_text)} -> {len(new_text)} chars)"
                + (f"; verification '{verify_cmd}' passed" if verify_cmd else "")
            ),
            metadata={
                "path": str(path),
                "backup": rec.get("backup_path"),
                **b_meta,
                "replaced": 1,
                "verify_cmd": verify_cmd or None,
                "verify_output": verify_output[-4000:] if verify_output else "",
                "checkpoint_id": checkpoint_id,
            },
        )


__all__ = ["EditFileTool"]
