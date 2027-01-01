"""Isolated sub-agent delegation tool.

``spawn_subagent`` runs a focused subtask in a child ``NativeOrchestrator`` with a
compact system prompt and a tight step budget. Heavy tool output stays inside the
child session; only a concise synthesized summary is returned to the parent
context window.

Safety properties:
* Recursion guard: a child may not spawn a child (``subagent_depth >= 1`` blocks).
* No privilege escalation: the child inherits the caller's capability ring and
  the shared ``ExecutionPolicyEngine`` through the same tool registry/config.
* Fail-closed validation for malformed or empty tasks.
"""

from __future__ import annotations

import contextvars
import logging
from typing import Any, Callable, Dict, Optional

from zelyr.tools.core import BaseTool, ToolParameter, ToolResult

logger = logging.getLogger(__name__)

REQUIRED_RING = 1
TIER = 1

# Maximum nested delegation depth. A depth of 1 means the parent may spawn one
# child, and that child can never spawn another sub-agent.
SUBAGENT_MAX_DEPTH = 1
SUBAGENT_MAX_STEPS = 6
SUBAGENT_TIMEOUT_SECONDS = 180.0
MAX_SUMMARY_CHARS = 4000

SUBAGENT_COMPACT_PROMPT = (
    "[SUB-AGENT MODE]\n"
    "You are an isolated Zelyr sub-agent executing one focused subtask on behalf of the parent session.\n"
    "Keep the reasoning tight: inspect, act with the smallest verifiable steps, then stop.\n"
    "Return ONLY a concise synthesized summary (target <= 200 words) of the key findings, commands run, "
    "and any blockers. Do not include raw tool dumps or conversational filler. Do not spawn sub-agents."
)

_subagent_depth: contextvars.ContextVar[int] = contextvars.ContextVar(
    "_zelyr_subagent_depth", default=0
)


def current_subagent_depth() -> int:
    """Return the active sub-agent nesting depth for this async context."""
    return int(_subagent_depth.get())


def _extract_chunk_text(chunk: Any) -> str:
    """Best-effort extraction of assistant text from streamed chunk shapes."""
    if chunk is None:
        return ""
    if isinstance(chunk, str):
        return chunk
    if not isinstance(chunk, dict):
        return ""
    for key in ("content", "text", "summary"):
        value = chunk.get(key)
        if isinstance(value, str):
            return value
    choices = chunk.get("choices")
    if isinstance(choices, list):
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta")
            if isinstance(delta, dict) and isinstance(delta.get("content"), str):
                return delta["content"]
            message = choice.get("message")
            if isinstance(message, dict) and isinstance(message.get("content"), str):
                return message["content"]
    return ""


class SpawnSubagentTool(BaseTool):
    """Delegate a focused subtask to an isolated child orchestrator."""

    REQUIRED_RING: int = REQUIRED_RING
    TIER: int = TIER
    required_ring: int = REQUIRED_RING

    def __init__(
        self,
        *,
        config: Optional[Any] = None,
        tool_registry: Optional[Any] = None,
        caller_ring: int = 1,
        orchestrator_factory: Optional[Callable[[], Any]] = None,
        max_steps: int = SUBAGENT_MAX_STEPS,
        timeout_seconds: float = SUBAGENT_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(
            tool_id="spawn_subagent",
            name="spawn_subagent",
            description=(
                "Delegate a focused subtask (log analysis, codebase search, multi-URL research, "
                "file audit, etc.) to an isolated child orchestrator. Only a concise synthesized "
                "summary returns to the parent context; the child inherits execution policy and "
                "cannot spawn further sub-agents."
            ),
            tier=TIER,
            token_cost=120,
        )
        self.config = config
        self.tool_registry = tool_registry
        self.caller_ring = caller_ring
        self.orchestrator_factory = orchestrator_factory
        self.max_steps = int(max_steps)
        self.timeout_seconds = float(timeout_seconds)
        self.add_parameter(
            ToolParameter(
                name="task",
                type="string",
                description="Self-contained objective for the sub-agent (what to analyze/search/audit and what to return).",
                required=True,
            )
        )
        self.add_parameter(
            ToolParameter(
                name="context",
                type="string",
                description="Optional compact context (paths, URLs, prior findings) to seed the child session.",
                required=False,
                default="",
            )
        )

    def _resolve_ring(self) -> int:
        ring = self.caller_ring
        if not isinstance(ring, int) or isinstance(ring, bool):
            ring = REQUIRED_RING
        # Never grant more privilege than the tool requires/appears at the caller.
        return max(int(ring), REQUIRED_RING)

    def _create_child(self) -> Any:
        if self.orchestrator_factory is not None:
            return self.orchestrator_factory()
        from zelyr.agents.native_orchestrator import NativeOrchestrator

        return NativeOrchestrator(
            max_steps=self.max_steps,
            max_depth=1,
            config=self.config,
            tool_registry=self.tool_registry,
            caller_ring=self._resolve_ring(),
        )

    async def _run_child(self, child: Any, task: str, context: str) -> str:
        user_content = task if not context else f"{task}\n\nCompact context:\n{context}"
        payload = {
            "messages": [
                {"role": "system", "content": SUBAGENT_COMPACT_PROMPT},
                {"role": "user", "content": user_content},
            ],
            "caller_ring": self._resolve_ring(),
        }
        parts: list[str] = []
        stream = child.generate_stream(payload)
        async for chunk in stream:  # type: ignore[union-attr]
            text = _extract_chunk_text(chunk)
            if text:
                parts.append(text)
        return "".join(parts).strip()

    async def execute(self, params: Optional[Dict[str, Any]] = None, **kwargs: Any) -> ToolResult:
        """Run the subtask in an isolated child orchestrator and return its summary."""
        import asyncio

        data: Dict[str, Any] = params if isinstance(params, dict) else {}
        task = str(data.get("task") or kwargs.get("task") or "").strip()
        context = str(data.get("context") or kwargs.get("context") or "").strip()
        if not task:
            return ToolResult(
                success=False,
                error="InputValidationError: spawn_subagent requires a non-empty 'task'.",
                error_type="invalid_argument",
            )

        depth = current_subagent_depth()
        if depth >= SUBAGENT_MAX_DEPTH:
            return ToolResult(
                success=False,
                error=(
                    "SubagentRecursionError: sub-agents cannot spawn sub-agents "
                    f"(subagent_depth={depth}, max_depth={SUBAGENT_MAX_DEPTH})."
                ),
                error_type="recursion_limit",
                metadata={"subagent_depth": depth, "max_depth": SUBAGENT_MAX_DEPTH},
            )

        requested_ring = data.get("caller_ring", kwargs.get("caller_ring"))
        if requested_ring is not None:
            try:
                req = int(requested_ring)
            except (TypeError, ValueError):
                return ToolResult(
                    success=False,
                    error="PrivilegeEscalationBlocked: caller_ring must be an integer.",
                    error_type="policy_denied",
                )
            if req < REQUIRED_RING:
                return ToolResult(
                    success=False,
                    error=(
                        "PrivilegeEscalationBlocked: spawn_subagent runs at ring "
                        f">= {REQUIRED_RING}; requested ring {req} would escalate privilege."
                    ),
                    error_type="policy_denied",
                )

        child = self._create_child()
        logger.info(
            "spawn_subagent: starting isolated child (depth=%d, max_steps=%d)",
            depth + 1,
            self.max_steps,
        )
        token = _subagent_depth.set(depth + 1)
        try:
            summary = await asyncio.wait_for(
                self._run_child(child, task, context),
                timeout=self.timeout_seconds,
            )
        except asyncio.TimeoutError:
            return ToolResult(
                success=False,
                error=f"SubagentTimeout: child did not finish within {self.timeout_seconds:.0f}s.",
                error_type="timeout",
                metadata={"subagent_depth": depth + 1},
            )
        except Exception as exc:  # pragma: no cover - defensive
            logger.exception("spawn_subagent child failed")
            return ToolResult(
                success=False,
                error=f"SubagentExecutionError: {exc}",
                error_type="execution_error",
                metadata={"subagent_depth": depth + 1},
            )
        finally:
            _subagent_depth.reset(token)

        if not summary:
            return ToolResult(
                success=False,
                error="SubagentExecutionError: child returned an empty summary.",
                error_type="empty_summary",
                metadata={"subagent_depth": depth + 1},
            )
        if len(summary) > MAX_SUMMARY_CHARS:
            summary = summary[:MAX_SUMMARY_CHARS] + "\n…[summary truncated]"
        logger.info("spawn_subagent: child completed (depth=%d)", depth + 1)
        return ToolResult(
            success=True,
            output=summary,
            metadata={
                "subagent_depth": depth + 1,
                "max_steps": self.max_steps,
                "caller_ring": self._resolve_ring(),
                "isolated": True,
            },
        )


__all__ = [
    "SpawnSubagentTool",
    "SUBAGENT_MAX_DEPTH",
    "SUBAGENT_MAX_STEPS",
    "current_subagent_depth",
]
