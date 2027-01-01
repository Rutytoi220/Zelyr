"""Concurrent read-only sub-agent fan-out (max 4 workers, isolated children)."""

from __future__ import annotations

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, List, Optional

from zelyr.tools.core import BaseTool, ToolParameter, ToolResult

REQUIRED_RING = 1
TIER = 1
MAX_TASKS = 4
DEFAULT_MAX_STEPS = 5
MAX_RESULT_CHARS = 1500

# Strict read-only allowlist: parallel workers can inspect/search but never mutate.
PARALLEL_READ_ONLY_TOOLS = [
    "file_read",
    "file_search",
    "search_codebase",
    "web_search",
    "fetch_web_page",
    "recall",
    "system_info",
    "echo",
]
DENIED_MUTATING_TOOLS = frozenset(
    {"write_file", "edit_file", "delete_file", "execute_command", "shell", "manage_workspace_file"}
)


class ParallelSubagentsTool(BaseTool):
    REQUIRED_RING: int = REQUIRED_RING
    TIER: int = TIER
    required_ring: int = REQUIRED_RING

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(
            tool_id="parallel_subagents",
            name="parallel_subagents",
            description=(
                "Fan out 1-4 independent read-only research/inspection subtasks to "
                "isolated child orchestrators in parallel, returning bounded summaries. "
                "Writers, shell execution, and recursive sub-agents are blocked."
            ),
            tier=TIER,
            token_cost=140,
        )
        self.add_parameter(
            ToolParameter(
                "tasks",
                "array",
                "Self-contained read-only subtasks (1-4).",
                required=True,
            )
        )
        self.add_parameter(
            ToolParameter(
                "max_steps",
                "integer",
                "Per-worker max orchestration steps (default 5).",
                required=False,
                default=DEFAULT_MAX_STEPS,
            )
        )

    def _make_child(self, task: str, max_steps: int, factory: Optional[Callable[..., Any]]) -> Any:
        if factory is not None:
            return factory(task=task, max_steps=max_steps, allowed_tools=list(PARALLEL_READ_ONLY_TOOLS))
        from zelyr.agents.native_orchestrator import NativeOrchestrator
        from zelyr.config import get_config

        return NativeOrchestrator(
            max_steps=max_steps,
            config=get_config(),
            allowed_tools=list(PARALLEL_READ_ONLY_TOOLS),
            headless_approval=True,
            approval_source="parallel",
        )

    def _run_one(self, task: str, max_steps: int, factory: Optional[Callable[..., Any]]) -> Dict[str, Any]:
        from zelyr.tools.spawn_subagent import _subagent_depth

        token = _subagent_depth.set(1)
        try:
            child = self._make_child(task, max_steps, factory)
            payload = {
                "messages": [
                    {
                        "role": "system",
                        "content": (
                            "[PARALLEL READ-ONLY WORKER]\n"
                            "You may only inspect/search/research. Never write files, run shell "
                            "commands, or spawn sub-agents. Return a concise summary (<= 1500 chars)."
                        ),
                    },
                    {"role": "user", "content": task},
                ]
            }

            async def _collect() -> str:
                parts: List[str] = []
                async for chunk in child.generate_stream(payload):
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

            summary = asyncio.run(_collect())
        except Exception as exc:
            return {"task": task, "status": "failed", "summary": "", "error": str(exc)}
        finally:
            _subagent_depth.reset(token)
        if len(summary) > MAX_RESULT_CHARS:
            summary = summary[:MAX_RESULT_CHARS] + "…[truncated]"
        return {
            "task": task,
            "status": "ok" if summary else "empty",
            "summary": summary,
            "error": None if summary else "worker returned no summary",
        }

    async def execute(self, params: Optional[Dict[str, Any]] = None, **kwargs: Any) -> ToolResult:
        from zelyr.tools.spawn_subagent import current_subagent_depth

        data: Dict[str, Any] = params if isinstance(params, dict) else {}
        raw_tasks = data.get("tasks") if "tasks" in data else kwargs.get("tasks")
        if not isinstance(raw_tasks, list):
            return ToolResult(False, error="InputValidationError: 'tasks' must be a list.", error_type="invalid_argument")
        tasks = [str(task).strip() for task in raw_tasks if str(task).strip()][:MAX_TASKS]
        if not tasks:
            return ToolResult(False, error="InputValidationError: at least one task is required.", error_type="invalid_argument")
        try:
            max_steps = max(1, min(int(data.get("max_steps", kwargs.get("max_steps", DEFAULT_MAX_STEPS))), 12))
        except (TypeError, ValueError):
            max_steps = DEFAULT_MAX_STEPS

        if current_subagent_depth() >= 1:
            return ToolResult(
                False,
                error=(
                    "SubagentRecursionError: parallel_subagents cannot run inside a sub-agent "
                    f"(depth={current_subagent_depth()})."
                ),
                error_type="recursion_limit",
            )

        factory = data.get("orchestrator_factory") or kwargs.get("orchestrator_factory")
        workers = min(MAX_TASKS, len(tasks))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [
                pool.submit(self._run_one, task, max_steps, factory) for task in tasks
            ]
            results = [future.result() for future in futures]

        payload = {
            "ok": all(item.get("status") == "ok" for item in results),
            "count": len(results),
            "allowed_tools": list(PARALLEL_READ_ONLY_TOOLS),
            "denied_mutating_tools": sorted(DENIED_MUTATING_TOOLS),
            "results": results,
        }
        return ToolResult(
            success=bool(payload["ok"]),
            output=json.dumps(payload, ensure_ascii=False, default=str),
            error=None if payload["ok"] else "One or more parallel workers failed.",
            metadata={
                "count": len(results),
                "max_steps": max_steps,
                "workers": workers,
                "read_only": True,
            },
        )


__all__ = ["ParallelSubagentsTool", "PARALLEL_READ_ONLY_TOOLS", "DENIED_MUTATING_TOOLS"]
