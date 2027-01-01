"""Durable multi-step goals (goals.json, 0o600) with milestone progression."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional

GOALS_FILENAME = "goals.json"
DEFAULT_STEP_TITLES = [
    "Inspect the current state",
    "Execute the plan safely",
    "Verify the outcome",
]
DEFAULT_HEADLESS_STEPS = 8


def resolve_root(config_dir: Optional[Any] = None) -> Path:
    if config_dir is not None:
        return Path(config_dir).expanduser()
    from zelyr.compat import config_dir as config_dir_fn

    return Path(config_dir_fn()).expanduser()


def goals_path(config_dir: Optional[Any] = None) -> Path:
    root = resolve_root(config_dir)
    root.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass
    return root / GOALS_FILENAME


def load_goals(config_dir: Optional[Any] = None) -> Dict[str, Any]:
    try:
        data = json.loads(goals_path(config_dir).read_text(encoding="utf-8"))
    except Exception:
        return {"goals": {}}
    if not isinstance(data, dict) or not isinstance(data.get("goals"), dict):
        return {"goals": {}}
    return data


def save_goals(config_dir: Optional[Any], data: Mapping[str, Any]) -> None:
    path = goals_path(config_dir)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    tmp.write_text(json.dumps(dict(data), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def normalize_step_titles(steps: Optional[Iterable[Any]]) -> List[str]:
    titles = [str(step).strip() for step in (steps or []) if str(step).strip()]
    return titles or list(DEFAULT_STEP_TITLES)


def create_goal(
    title: str,
    steps: Optional[Iterable[Any]] = None,
    *,
    config_dir: Optional[Any] = None,
) -> Dict[str, Any]:
    clean_title = str(title or "").strip()
    if not clean_title:
        raise ValueError("Goal title must be non-empty.")
    now = time.time()
    goal = {
        "id": f"goal_{secrets.token_hex(4)}",
        "title": clean_title,
        "status": "active",
        "steps": [
            {"id": f"s{index + 1}", "title": step, "status": "pending", "result": ""}
            for index, step in enumerate(normalize_step_titles(steps))
        ],
        "created_at": now,
        "updated_at": now,
    }
    data = load_goals(config_dir)
    data.setdefault("goals", {})[goal["id"]] = goal
    save_goals(config_dir, data)
    return {"ok": True, "goal": goal}


def list_goals(config_dir: Optional[Any] = None) -> List[Dict[str, Any]]:
    data = load_goals(config_dir)
    goals = [g for g in (data.get("goals") or {}).values() if isinstance(g, dict)]
    return sorted(goals, key=lambda item: item.get("created_at") or 0, reverse=True)


def get_goal(goal_id: str, config_dir: Optional[Any] = None) -> Optional[Dict[str, Any]]:
    return (load_goals(config_dir).get("goals") or {}).get(str(goal_id or "").strip())


def save_goal(goal: Dict[str, Any], config_dir: Optional[Any]) -> None:
    data = load_goals(config_dir)
    data.setdefault("goals", {})[goal["id"]] = goal
    save_goals(config_dir, data)


def _default_step_runner(goal_title: str, step_title: str) -> str:
    from zelyr.agents.native_orchestrator import NativeOrchestrator
    from zelyr.config import get_config

    orchestrator = NativeOrchestrator(
        max_steps=DEFAULT_HEADLESS_STEPS,
        config=get_config(),
        headless_approval=True,
        approval_source="goal",
    )
    payload = {
        "messages": [
            {
                "role": "system",
                "content": (
                    "You are advancing one milestone of a durable Zelyr goal. "
                    "Act safely, keep the turn bounded, and end with a concise result summary."
                ),
            },
            {
                "role": "user",
                "content": (
                    f"Goal: {goal_title}\nCurrent step: {step_title}\nComplete this step now."
                ),
            },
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


def advance_goal(
    goal_id: str,
    step_runner: Optional[Callable[[str, str], Any]] = None,
    *,
    config_dir: Optional[Any] = None,
    notify_transports: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Advance the next pending step; complete the goal when all steps are done."""
    data = load_goals(config_dir)
    goal = (data.get("goals") or {}).get(str(goal_id or "").strip())
    if not isinstance(goal, dict):
        return {"ok": False, "error": f"Goal '{goal_id}' not found."}
    if str(goal.get("status")) == "paused":
        return {"ok": False, "error": f"Goal '{goal_id}' is paused."}
    if str(goal.get("status")) == "completed":
        return {"ok": False, "error": f"Goal '{goal_id}' is already completed."}

    steps = goal.get("steps") or []
    pending = next(
        (
            step
            for step in steps
            if isinstance(step, dict) and str(step.get("status")) == "pending"
        ),
        None,
    )
    if pending is None:
        goal["status"] = "completed"
        goal["updated_at"] = time.time()
        save_goal(goal, config_dir)
        return {"ok": True, "goal": goal, "completed": True, "step": None}

    runner = step_runner or _default_step_runner
    try:
        output = runner(str(goal.get("title") or ""), str(pending.get("title") or ""))
        if hasattr(output, "__await__"):
            output = asyncio.run(output)
        output_text = str(output or "").strip()
    except Exception as exc:
        pending["status"] = "blocked"
        pending["result"] = f"error: {exc}"
        goal["status"] = "blocked"
        goal["updated_at"] = time.time()
        save_goal(goal, config_dir)
        return {"ok": False, "goal": goal, "step": pending, "error": str(exc)}

    pending["result"] = output_text
    if "Paused for approval" in output_text:
        pending["status"] = "blocked"
        goal["status"] = "blocked"
    else:
        pending["status"] = "done"
    goal["updated_at"] = time.time()
    remaining = [
        step
        for step in steps
        if isinstance(step, dict) and str(step.get("status")) == "pending"
    ]
    completed = not remaining and all(
        isinstance(step, dict) and str(step.get("status")) == "done" for step in steps
    )
    if completed:
        goal["status"] = "completed"
    save_goal(goal, config_dir)

    if completed:
        try:
            from zelyr.engine.remote_router import send_remote_notification

            send_remote_notification(
                f"Goal completed: {goal.get('title')} ({goal.get('id')})",
                config_dir=config_dir,
                transports=dict(notify_transports or {}),
            )
        except Exception:
            pass
    return {"ok": True, "goal": goal, "step": pending, "completed": completed}


def pause_goal(goal_id: str, *, config_dir: Optional[Any] = None) -> Dict[str, Any]:
    goal = get_goal(goal_id, config_dir)
    if goal is None:
        return {"ok": False, "error": f"Goal '{goal_id}' not found."}
    goal["status"] = "paused"
    goal["updated_at"] = time.time()
    save_goal(goal, config_dir)
    return {"ok": True, "goal": goal}


def remove_goal(goal_id: str, *, config_dir: Optional[Any] = None) -> Dict[str, Any]:
    data = load_goals(config_dir)
    goals = data.setdefault("goals", {})
    if str(goal_id) not in goals:
        return {"ok": False, "error": f"Goal '{goal_id}' not found."}
    goals.pop(str(goal_id), None)
    save_goals(config_dir, data)
    return {"ok": True, "removed": str(goal_id)}


async def advance_due_goals(
    config_dir: Optional[Any] = None,
    *,
    step_runner: Optional[Callable[[str, str], Any]] = None,
    notify_transports: Optional[Mapping[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Advance at most one step per active goal (bounded background ticks)."""
    results: List[Dict[str, Any]] = []
    for goal in list_goals(config_dir):
        if str(goal.get("status")) != "active":
            continue
        results.append(
            advance_goal(
                goal["id"],
                step_runner=step_runner,
                config_dir=config_dir,
                notify_transports=notify_transports,
            )
        )
    return results


__all__ = [
    "create_goal",
    "list_goals",
    "get_goal",
    "advance_goal",
    "pause_goal",
    "remove_goal",
    "advance_due_goals",
]
