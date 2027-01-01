"""manage_goal tool: create, list, advance, pause, or remove durable goals."""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from zelyr.tools.core import BaseTool, ToolParameter, ToolResult

REQUIRED_RING = 1
TIER = 1
TUI_HINT = "◈ Advancing durable goal..."


class ManageGoalTool(BaseTool):
    REQUIRED_RING: int = REQUIRED_RING
    TIER: int = TIER
    required_ring: int = REQUIRED_RING

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(
            tool_id="manage_goal",
            name="manage_goal",
            description=(
                "Create, list, advance, pause, or remove durable multi-step goals "
                "stored at <config_dir>/goals.json (0o600)."
            ),
            tier=TIER,
            token_cost=90,
        )
        self.add_parameter(
            ToolParameter(
                "action",
                "string",
                "Action: create | list | advance | pause | remove.",
                required=True,
                enum=["create", "list", "advance", "pause", "remove"],
            )
        )
        self.add_parameter(ToolParameter("title", "string", "Goal title (for create).", required=False, default=""))
        self.add_parameter(
            ToolParameter(
                "steps",
                "array",
                "Optional explicit step titles for create.",
                required=False,
                default=[],
            )
        )
        self.add_parameter(ToolParameter("goal_id", "string", "Goal ID for advance/pause/remove.", required=False, default=""))

    def execute(self, params: Optional[Dict[str, Any]] = None, **kwargs: Any) -> ToolResult:
        from zelyr.engine import goals

        data: Dict[str, Any] = params if isinstance(params, dict) else {}
        action = str(data.get("action") or kwargs.get("action") or "").strip().lower()
        goal_id = str(data.get("goal_id") or kwargs.get("goal_id") or "").strip()

        if action == "create":
            title = str(data.get("title") or kwargs.get("title") or "").strip()
            steps = data.get("steps") if "steps" in data else kwargs.get("steps")
            try:
                result = goals.create_goal(title, steps if isinstance(steps, list) else None)
            except ValueError as exc:
                return ToolResult(False, error=str(exc), error_type="invalid_argument")
        elif action in ("list", "ls"):
            return ToolResult(
                True,
                output=json.dumps({"ok": True, "goals": goals.list_goals()}, default=str),
                metadata={"count": len(goals.list_goals())},
            )
        elif action == "advance":
            if not goal_id:
                return ToolResult(False, error="goal_id is required.", error_type="invalid_argument")
            result = goals.advance_goal(goal_id)
        elif action == "pause":
            if not goal_id:
                return ToolResult(False, error="goal_id is required.", error_type="invalid_argument")
            result = goals.pause_goal(goal_id)
        elif action == "remove":
            if not goal_id:
                return ToolResult(False, error="goal_id is required.", error_type="invalid_argument")
            result = goals.remove_goal(goal_id)
        else:
            return ToolResult(False, error=f"Unknown action '{action}'.", error_type="invalid_argument")

        return ToolResult(
            success=bool(result.get("ok")),
            output=json.dumps(result, default=str),
            error=None if result.get("ok") else str(result.get("error")),
            metadata={"action": action, "goal_id": (result.get("goal") or {}).get("id") or goal_id},
        )


__all__ = ["ManageGoalTool"]
