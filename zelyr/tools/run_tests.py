"""Compact test/lint runner and bounded self-repair loop."""

from __future__ import annotations

import asyncio
import json
import re
import shlex
import subprocess
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional

from zelyr.tools.core import BaseTool, ToolParameter, ToolResult

REQUIRED_RING = 1
TIER = 1
DEFAULT_TIMEOUT = 300.0
MAX_EXCERPT_CHARS = 2500


def detect_test_command(root: Path) -> str:
    """Detect the workspace test/lint runner."""
    root = Path(root)
    if (root / "pyproject.toml").is_file() or (root / "pytest.ini").is_file() or (root / "tests").is_dir():
        return "pytest -q"
    if (root / "Cargo.toml").is_file():
        return "cargo test"
    if (root / "package.json").is_file():
        return "npm test --silent"
    if (root / "go.mod").is_file():
        return "go test ./..."
    return "pytest -q"


def _compress_output(exit_code: int, output: str, runner: str, root: Path) -> Dict[str, Any]:
    lines = str(output or "").splitlines()
    passed_match = re.search(r"(\d+)\s+passed", output or "")
    failed_tests: List[str] = []
    failure_lines: List[str] = []
    for line in lines:
        stripped = line.strip()
        if re.match(r"^(FAILED|ERROR)\s+", stripped):
            failed_tests.append(stripped[:240])
            failure_lines.append(stripped)
        elif re.search(r'(^|[\s(])(?:[^\s:]+\.(?:py|rs|ts|js|go)):\d+(?::\d+)?', stripped):
            if exit_code != 0:
                failure_lines.append(stripped[:240])
        elif stripped.startswith(("E   ", "assert ", "----", "Traceback")):
            if exit_code != 0:
                failure_lines.append(stripped[:240])
    excerpt = "\n".join(failure_lines)
    if exit_code != 0 and not excerpt:
        excerpt = "\n".join(line[:200] for line in lines[-25:])
    if len(excerpt) > MAX_EXCERPT_CHARS:
        excerpt = excerpt[:MAX_EXCERPT_CHARS] + "\n…[truncated]"
    return {
        "passed": int(passed_match.group(1)) if passed_match else None,
        "exit_code": int(exit_code),
        "runner": runner,
        "root": str(root),
        "failed_tests": failed_tests[:20],
        "excerpt": excerpt,
    }


def execute_test_command(
    command: str,
    *,
    root: Any = ".",
    timeout: float = DEFAULT_TIMEOUT,
    workspace_root: Any = None,
) -> Dict[str, Any]:
    """Run a test/lint command under policy and return a compact summary."""
    from zelyr.config import get_config
    from zelyr.engine.execution_policy import evaluate_direct_tool_policy

    resolved_root = Path(str(root)).expanduser()
    if not resolved_root.is_absolute():
        resolved_root = Path.cwd() / resolved_root
    resolved_root = resolved_root.resolve(strict=False)
    cmd = str(command or "").strip()
    if not cmd:
        raise ValueError("Test command must be non-empty.")
    decision = evaluate_direct_tool_policy(
        "execute_command",
        {"command": cmd},
        workspace_root=workspace_root,
        zelyr_config=get_config(),
        source_surface="run_tests",
    )
    if not bool(getattr(decision, "allowed", False)):
        return {
            "passed": None,
            "exit_code": 1,
            "runner": cmd,
            "root": str(resolved_root),
            "failed_tests": [],
            "excerpt": f"Blocked by execution policy: {getattr(decision, 'reason', 'denied')}",
            "blocked": True,
        }
    try:
        proc = subprocess.run(
            shlex.split(cmd),
            cwd=str(resolved_root),
            capture_output=True,
            text=True,
            timeout=max(1.0, float(timeout)),
        )
    except subprocess.TimeoutExpired:
        return {
            "passed": None,
            "exit_code": 124,
            "runner": cmd,
            "root": str(resolved_root),
            "failed_tests": [],
            "excerpt": f"Command timed out after {timeout}s.",
            "timeout": True,
        }
    except Exception as exc:
        return {
            "passed": None,
            "exit_code": 127,
            "runner": cmd,
            "root": str(resolved_root),
            "failed_tests": [],
            "excerpt": f"Failed to start command: {exc}",
        }
    return _compress_output(
        proc.returncode, (proc.stdout or "") + (proc.stderr or ""), cmd, resolved_root
    )


class RunTestsTool(BaseTool):
    REQUIRED_RING: int = REQUIRED_RING
    TIER: int = TIER
    required_ring: int = REQUIRED_RING

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(
            tool_id="run_tests",
            name="run_tests",
            description=(
                "Run the workspace test/lint suite (auto-detected or explicit) and return a "
                "token-efficient summary with passed count, exit code, failed tests, and file:line excerpts."
            ),
            tier=TIER,
            token_cost=110,
        )
        self.add_parameter(ToolParameter("command", "string", "Explicit test/lint command (auto-detected when omitted).", required=False, default=""))
        self.add_parameter(ToolParameter("path", "string", "Workspace root (default '.').", required=False, default="."))
        self.add_parameter(ToolParameter("timeout", "number", "Timeout seconds (default 300).", required=False, default=DEFAULT_TIMEOUT))

    def execute(self, params: Optional[Dict[str, Any]] = None, **kwargs: Any) -> ToolResult:
        data: Dict[str, Any] = params if isinstance(params, dict) else {}
        raw_root = str(data.get("path") or kwargs.get("path") or ".").strip() or "."
        root = Path(raw_root).expanduser()
        if not root.is_absolute():
            root = Path.cwd() / root
        root = root.resolve(strict=False)
        if not root.is_dir():
            return ToolResult(False, error=f"Workspace root not found: {root}", error_type="not_found")
        command = str(data.get("command") or kwargs.get("command") or "").strip()
        runner = command or detect_test_command(root)
        try:
            timeout = float(data.get("timeout", kwargs.get("timeout", DEFAULT_TIMEOUT)))
        except (TypeError, ValueError):
            timeout = DEFAULT_TIMEOUT
        summary = execute_test_command(
            runner,
            root=root,
            timeout=timeout,
            workspace_root=data.get("workspace_root") or kwargs.get("workspace_root"),
        )
        success = int(summary.get("exit_code") or 0) == 0
        return ToolResult(
            success=success,
            output=json.dumps(summary, ensure_ascii=False, default=str),
            error=None if success else "Tests failed; inspect failed_tests/excerpt.",
            metadata={
                "runner": runner,
                "exit_code": summary.get("exit_code"),
                "passed": summary.get("passed"),
                "failed": len(summary.get("failed_tests") or []),
            },
        )


def _default_repair_runner(prompt: str) -> str:
    from zelyr.agents.native_orchestrator import NativeOrchestrator
    from zelyr.config import get_config

    orchestrator = NativeOrchestrator(
        max_steps=8,
        config=get_config(),
        headless_approval=True,
        approval_source="self_repair",
    )
    payload = {
        "messages": [
            {
                "role": "system",
                "content": (
                    "You are in a bounded self-repair loop. Diagnose the failing tests, make the "
                    "smallest safe edit (prefer edit_file), then stop."
                ),
            },
            {"role": "user", "content": prompt},
        ]
    }

    async def _collect() -> str:
        parts: List[str] = []
        async for chunk in orchestrator.generate_stream(payload):
            if isinstance(chunk, str):
                parts.append(chunk)
                continue
            if not isinstance(chunk, dict):
                continue
            for choice in chunk.get("choices") or []:
                delta = choice.get("delta") or {}
                if isinstance(delta, dict) and isinstance(delta.get("content"), str):
                    parts.append(delta["content"])
        return "".join(parts).strip()

    return asyncio.run(_collect())


def run_self_repair_loop(
    issue: str,
    *,
    target_path: Optional[str] = None,
    test_cmd: Optional[str] = None,
    max_attempts: int = 3,
    orchestrator_runner: Optional[Callable[[str], Any]] = None,
    root: Any = ".",
    workspace_root: Any = None,
) -> Dict[str, Any]:
    """Bounded issue -> repair -> re-test loop."""
    clean_issue = str(issue or "").strip()
    if not clean_issue:
        return {"ok": False, "error": "Issue description must be non-empty."}
    attempts_allowed = max(1, min(int(max_attempts or 3), 5))
    resolved_root = Path(str(root)).expanduser()
    if not resolved_root.is_absolute():
        resolved_root = Path.cwd() / resolved_root
    resolved_root = resolved_root.resolve(strict=False)
    runner_cmd = str(test_cmd or "").strip() or detect_test_command(resolved_root)
    runner = orchestrator_runner or _default_repair_runner

    initial = execute_test_command(
        runner_cmd, root=resolved_root, workspace_root=workspace_root
    )
    attempts: List[Dict[str, Any]] = []
    last_summary = initial

    def _exit_ok(summary: Mapping[str, Any]) -> bool:
        value = summary.get("exit_code")
        return int(value) == 0 if value is not None else False

    if _exit_ok(initial):
        return {
            "ok": True,
            "issue": clean_issue,
            "attempts": [],
            "test": initial,
            "note": "Tests already pass; no repair needed.",
        }
    for attempt in range(1, attempts_allowed + 1):
        prompt = (
            f"Issue: {clean_issue}\n"
            + (f"Target file: {target_path}\n" if target_path else "")
            + f"Runner: {runner_cmd}\n"
            + "Latest failure summary:\n"
            + json.dumps(last_summary, ensure_ascii=False, default=str)[:2500]
        )
        try:
            repair = runner(prompt)
            if hasattr(repair, "__await__"):
                repair = asyncio.run(repair)
            repair_text = str(repair or "").strip()
        except Exception as exc:
            return {
                "ok": False,
                "issue": clean_issue,
                "attempts": attempts,
                "error": f"Repair runner failed: {exc}",
                "test": last_summary,
            }
        result = execute_test_command(
            runner_cmd, root=resolved_root, workspace_root=workspace_root
        )
        attempts.append(
            {
                "attempt": attempt,
                "repair_summary": repair_text[:1500],
                "exit_code": result.get("exit_code"),
                "passed": result.get("passed"),
                "failed_tests": result.get("failed_tests"),
            }
        )
        last_summary = result
        if _exit_ok(result):
            return {
                "ok": True,
                "issue": clean_issue,
                "attempts": attempts,
                "test": result,
            }
    return {
        "ok": False,
        "issue": clean_issue,
        "attempts": attempts,
        "test": last_summary,
        "error": f"Tests still failing after {attempts_allowed} attempt(s).",
    }


__all__ = [
    "RunTestsTool",
    "detect_test_command",
    "execute_test_command",
    "run_self_repair_loop",
]
