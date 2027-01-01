"""Safe git workspace inspection and explicit-file commit tool."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

from zelyr.tools.core import BaseTool, ToolParameter, ToolResult

REQUIRED_RING = 1
TIER = 1
MAX_OUTPUT = 3000
FORBIDDEN_TOKENS = ("--force", "-f", "reset", "hard", "clean", "-fd", "push", "-A", "--all", ".")


def _run_git(args: List[str], cwd: Path, timeout: float = 20.0) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _bounded(text: str) -> str:
    text = str(text or "").strip()
    if len(text) > MAX_OUTPUT:
        return text[:MAX_OUTPUT] + "\n…[truncated]"
    return text


class GitWorkspaceTool(BaseTool):
    REQUIRED_RING: int = REQUIRED_RING
    TIER: int = TIER
    required_ring: int = REQUIRED_RING

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(
            tool_id="git_workspace",
            name="git_workspace",
            description=(
                "Read-only git status/diff/log/branch plus an explicit-file, policy-gated commit. "
                "Destructive flags, resets, cleans, and pushes are forbidden."
            ),
            tier=TIER,
            token_cost=100,
        )
        self.add_parameter(ToolParameter("action", "string", "status | diff | log | branch | commit.", required=True, enum=["status", "diff", "log", "branch", "commit"]))
        self.add_parameter(ToolParameter("path", "string", "Repository path (default '.').", required=False, default="."))
        self.add_parameter(ToolParameter("cwd", "string", "Optional working directory override.", required=False, default=None))
        self.add_parameter(ToolParameter("files", "array", "Explicit files to stage for commit.", required=False, default=[]))
        self.add_parameter(ToolParameter("message", "string", "Commit message (required for commit).", required=False, default=""))
        self.add_parameter(ToolParameter("staged", "boolean", "Diff staged changes instead of working tree.", required=False, default=False))
        self.add_parameter(ToolParameter("limit", "integer", "Log entry limit (default 10).", required=False, default=10))
        self.add_parameter(ToolParameter("confirmed", "boolean", "Explicit confirmation for policy-gated commit.", required=False, default=False))

    def execute(self, params: Optional[Dict[str, Any]] = None, **kwargs: Any) -> ToolResult:
        data: Dict[str, Any] = params if isinstance(params, dict) else {}
        action = str(data.get("action") or kwargs.get("action") or "").strip().lower()
        raw_path = str(data.get("path") or kwargs.get("path") or "").strip()
        raw_cwd = str(data.get("cwd") or kwargs.get("cwd") or "").strip()
        base_dir = Path(raw_cwd).expanduser().resolve() if raw_cwd else Path.cwd()
        if not raw_path or raw_path == ".":
            repo = base_dir
        else:
            p = Path(raw_path).expanduser()
            repo = p if p.is_absolute() else (base_dir / p)
        repo = repo.resolve(strict=False)
        if not repo.is_dir():
            return ToolResult(False, error=f"Repository path not found: {repo}", error_type="not_found")
        try:
            probe = _run_git(["rev-parse", "--is-inside-work-tree"], repo)
        except Exception as exc:
            return ToolResult(False, error=f"git unavailable: {exc}", error_type="execution_error")
        if probe.returncode != 0 or probe.stdout.strip() != "true":
            return ToolResult(False, error=f"Not a git repository: {repo}", error_type="not_found")

        if action == "status":
            proc = _run_git(["status", "--short", "--branch"], repo)
            output = _bounded(proc.stdout) or "(clean)"
            return ToolResult(proc.returncode == 0, output=output, error=proc.stderr.strip() or None)

        if action == "diff":
            args = ["diff"]
            if bool(data.get("staged") or kwargs.get("staged")):
                args.append("--cached")
            target = str(data.get("path_filter") or kwargs.get("path_filter") or "").strip()
            if target:
                args.extend(["--", target])
            proc = _run_git(args, repo)
            return ToolResult(proc.returncode == 0, output=_bounded(proc.stdout) or "(no diff)", error=proc.stderr.strip() or None)

        if action == "log":
            try:
                limit = max(1, min(int(data.get("limit", kwargs.get("limit", 10))), 50))
            except (TypeError, ValueError):
                limit = 10
            proc = _run_git(["log", "--oneline", "-n", str(limit)], repo)
            return ToolResult(proc.returncode == 0, output=_bounded(proc.stdout) or "(no commits)", error=proc.stderr.strip() or None)

        if action == "branch":
            proc = _run_git(["branch", "--show-current"], repo)
            branch = (proc.stdout or "").strip() or "HEAD (detached)"
            return ToolResult(proc.returncode == 0, output=branch, error=proc.stderr.strip() or None)

        if action == "commit":
            raw_files = data.get("files") if "files" in data else kwargs.get("files")
            message = str(data.get("message") or kwargs.get("message") or "").strip()
            if not isinstance(raw_files, list) or not raw_files:
                return ToolResult(False, error="CommitError: 'files' must be a non-empty explicit list.", error_type="invalid_argument")
            if not message:
                return ToolResult(False, error="CommitError: commit message must be non-empty.", error_type="invalid_argument")
            files: List[str] = []
            for item in raw_files:
                candidate = str(item).strip()
                if not candidate or candidate in (".", "-A", "--all"):
                    return ToolResult(False, error="CommitError: refusing '.', '-A', or empty paths.", error_type="invalid_argument")
                if any(token in candidate for token in ("--force", "--hard", "reset", "clean", "push")):
                    return ToolResult(False, error=f"CommitError: forbidden path token in '{candidate}'.", error_type="forbidden_action")
                path_obj = (repo / candidate).resolve(strict=False)
                try:
                    path_obj.relative_to(repo)
                except ValueError:
                    return ToolResult(False, error=f"CommitError: '{candidate}' escapes the repository.", error_type="path_containment")
                files.append(candidate)

            if "push" in message.lower() or "reset --hard" in message.lower() or "clean -fd" in message.lower():
                return ToolResult(False, error="CommitError: destructive operations are forbidden.", error_type="forbidden_action")

            from zelyr.config import get_config
            from zelyr.engine.execution_policy import evaluate_direct_tool_policy

            add_cmd = "git add -- " + " ".join(files)
            commit_cmd = f"git commit -m {message}"
            confirmed = bool(data.get("confirmed") or kwargs.get("confirmed"))
            confirm_cb = (lambda _decision: True) if confirmed else None
            for command in (add_cmd, commit_cmd):
                decision = evaluate_direct_tool_policy(
                    "execute_command",
                    {"command": command},
                    workspace_root=repo,
                    zelyr_config=get_config(),
                    confirm_callback=confirm_cb,
                    source_surface="git_workspace.commit",
                )
                if not bool(getattr(decision, "allowed", False)):
                    return ToolResult(
                        False,
                        error=(
                            f"Policy denied commit step '{command}': "
                            f"{getattr(decision, 'reason', 'confirmation required')}"
                            + ("" if confirmed else " (pass confirmed=true to approve)")
                        ),
                        error_type="policy_denied",
                    )
            add_proc = _run_git(["add", "--", *files], repo)
            if add_proc.returncode != 0:
                return ToolResult(False, error=_bounded(add_proc.stderr) or "git add failed", error_type="execution_error")
            commit_proc = _run_git(["commit", "-m", message], repo)
            sha_proc = _run_git(["rev-parse", "--short", "HEAD"], repo)
            output = _bounded((commit_proc.stdout or "") + (commit_proc.stderr or ""))
            return ToolResult(
                success=commit_proc.returncode == 0,
                output=output,
                error=None if commit_proc.returncode == 0 else output,
                metadata={
                    "files": files,
                    "message": message,
                    "sha": (sha_proc.stdout or "").strip() or None,
                },
            )

        return ToolResult(False, error=f"Unknown action '{action}'.", error_type="invalid_argument")


__all__ = ["GitWorkspaceTool"]
