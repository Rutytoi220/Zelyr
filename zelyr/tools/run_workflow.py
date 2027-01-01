"""First-class workflow execution tool (Ring 1 / Tier 1)."""

from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, Optional

from zelyr.tools.core import BaseTool, ToolParameter, ToolResult

REQUIRED_RING = 1
TIER = 1
TUI_HINT = "⚙ Running Zelyr workflow..."


class RunWorkflowTool(BaseTool):
    """Execute or dry-run a declarative workflow stored in the Zelyr config dir."""

    REQUIRED_RING: int = REQUIRED_RING
    TIER: int = TIER
    required_ring: int = REQUIRED_RING

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(
            tool_id="run_workflow",
            name="run_workflow",
            description=(
                "Run a declarative multi-step workflow (tool/branch/trajectory/llm nodes) "
                "stored under <config_dir>/workflows/<name>.json. Nodes are gated by "
                "ExecutionPolicyEngine; runs are logged to workflow_runs.jsonl."
            ),
            tier=TIER,
            token_cost=120,
        )
        self.add_parameter(
            ToolParameter(
                name="workflow",
                type="string",
                description="Workflow name under <config_dir>/workflows/ (without .json).",
                required=True,
            )
        )
        self.add_parameter(
            ToolParameter(
                name="dry_run",
                type="boolean",
                description="Validate the pipeline and policy gates without executing tools.",
                required=False,
                default=False,
            )
        )
        self.add_parameter(
            ToolParameter(
                name="inputs",
                type="object",
                description="Optional input values available to steps via {{inputs.<key>}}.",
                required=False,
                default={},
            )
        )

    async def execute(self, params: Optional[Dict[str, Any]] = None, **kwargs: Any) -> ToolResult:
        from zelyr.engine.workflows import run_workflow

        data: Dict[str, Any] = params if isinstance(params, dict) else {}
        name = str(data.get("workflow") or kwargs.get("workflow") or "").strip()
        if not name:
            return ToolResult(
                success=False,
                error="InputValidationError: run_workflow requires a non-empty 'workflow'.",
                error_type="invalid_argument",
            )
        dry_run = bool(data.get("dry_run", kwargs.get("dry_run", False)))
        inputs = data.get("inputs") or kwargs.get("inputs") or {}
        if not isinstance(inputs, dict):
            inputs = {}
        config_dir = kwargs.get("config_dir") or data.get("config_dir")
        try:
            result = await run_workflow(
                name,
                config_dir=config_dir,
                dry_run=dry_run,
                trigger={"type": "tool", "inputs": inputs},
            )
        except Exception as exc:
            return ToolResult(
                success=False,
                error=f"WorkflowError: {exc}",
                error_type="execution_error",
            )
        return ToolResult(
            success=bool(result.get("ok")),
            output=json.dumps(result, ensure_ascii=False, default=str),
            error=None if result.get("ok") else str(result.get("error") or result.get("status")),
            metadata={"workflow": name, "run_id": result.get("run_id"), "status": result.get("status")},
        )


__all__ = ["RunWorkflowTool"]
