"""Executive workstation briefing aggregating goals, approvals, runs, heartbeat, git."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

GIT_TIMEOUT = 5.0


def _git_report(workspace_dir: Optional[Any]) -> Dict[str, Any]:
    workspace = Path(str(workspace_dir)).expanduser() if workspace_dir else Path.cwd()
    report = {
        "workspace": str(workspace),
        "is_repo": False,
        "branch": None,
        "dirty_files": 0,
        "last_commit": None,
    }
    try:
        status = subprocess.run(
            ["git", "status", "--short", "--branch"],
            cwd=str(workspace),
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT,
        )
    except Exception:
        return report
    if status.returncode != 0:
        return report
    report["is_repo"] = True
    dirty = 0
    for line in (status.stdout or "").splitlines():
        if line.startswith("##"):
            branch_part = line[2:].strip()
            if branch_part.startswith("No commits yet on "):
                report["branch"] = branch_part[len("No commits yet on ") :].split(" ")[0] or None
            else:
                report["branch"] = branch_part.split("...")[0].split(" ")[0] or None
            continue
        if line.strip():
            dirty += 1
    report["dirty_files"] = dirty
    try:
        log = subprocess.run(
            ["git", "log", "-1", "--oneline"],
            cwd=str(workspace),
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT,
        )
        if log.returncode == 0:
            report["last_commit"] = (log.stdout or "").strip() or None
    except Exception:
        pass
    return report


def build_workstation_briefing(
    workspace_dir: Optional[Any] = None,
    config_dir: Optional[Any] = None,
) -> Dict[str, Any]:
    """Collect a compact executive briefing of autonomous workstation state."""
    from zelyr.engine.approvals import list_pending_approvals
    from zelyr.engine.goals import list_goals
    from zelyr.engine.skills_and_memory import read_routine_history, run_heartbeat_check
    from zelyr.engine.workflows import WorkflowStore

    goals = list_goals(config_dir)
    active = [g for g in goals if str(g.get("status")) == "active"]
    blocked = [g for g in goals if str(g.get("status")) == "blocked"]
    completed = [g for g in goals if str(g.get("status")) == "completed"]
    approvals = list_pending_approvals(config_dir)
    try:
        workflow_runs = WorkflowStore(config_dir).history(limit=5)
    except Exception:
        workflow_runs = []
    try:
        routine_runs = read_routine_history(config_dir=config_dir, limit=5)
    except Exception:
        routine_runs = []
    try:
        heartbeat = run_heartbeat_check(config_dir, dry_run=True)
    except Exception as exc:
        heartbeat = {"available": False, "status": "HEARTBEAT_ERROR", "error": str(exc)}
    return {
        "ok": True,
        "goals": {
            "total": len(goals),
            "active": len(active),
            "blocked": len(blocked),
            "completed": len(completed),
            "active_titles": [g.get("title") for g in active],
            "blocked_titles": [g.get("title") for g in blocked],
        },
        "approvals": {
            "count": len(approvals),
            "tickets": [
                {"id": t.get("id"), "tool": t.get("tool"), "reason": t.get("reason")}
                for t in approvals
            ],
        },
        "workflow_runs": workflow_runs,
        "routine_runs": routine_runs,
        "heartbeat": heartbeat,
        "git": _git_report(workspace_dir),
    }


def render_briefing_text(report: Dict[str, Any]) -> str:
    """Render the briefing as a concise plain-text executive summary."""
    goals = report.get("goals") or {}
    approvals = report.get("approvals") or {}
    heartbeat = report.get("heartbeat") or {}
    git = report.get("git") or {}
    workflows = report.get("workflow_runs") or []
    routines = report.get("routine_runs") or []

    lines: List[str] = ["Zelyr workstation briefing"]
    lines.append(
        f"Goals: {goals.get('active', 0)} active · {goals.get('blocked', 0)} blocked · "
        f"{goals.get('completed', 0)} completed"
    )
    for title in goals.get("active_titles") or []:
        lines.append(f"  ▶ {title}")
    for title in goals.get("blocked_titles") or []:
        lines.append(f"  ⚠ {title}")
    lines.append(f"Approvals: {approvals.get('count', 0)} pending")
    for ticket in approvals.get("tickets") or []:
        lines.append(f"  {ticket.get('id')}  {ticket.get('tool')}")
    if heartbeat.get("available"):
        lines.append(
            f"Heartbeat: {heartbeat.get('status')} (alerts={heartbeat.get('alerts', 0)})"
        )
    else:
        lines.append("Heartbeat: not configured")
    if workflows:
        last = workflows[-1]
        lines.append(
            f"Workflows: last {last.get('workflow')} -> {last.get('status')}"
        )
    else:
        lines.append("Workflows: no runs recorded")
    if routines:
        last_routine = routines[-1]
        lines.append(
            f"Routines: last {last_routine.get('skill_name') or last_routine.get('routine_id')} "
            f"-> {last_routine.get('status')}"
        )
    else:
        lines.append("Routines: no runs recorded")
    if git.get("is_repo"):
        lines.append(
            f"Git: branch={git.get('branch') or '?'} dirty={git.get('dirty_files', 0)} "
            f"last={git.get('last_commit') or '-'}"
        )
    else:
        lines.append("Git: not a repository")
    return "\n".join(lines)


__all__ = ["build_workstation_briefing", "render_briefing_text"]


def bootstrap_workstation(
    config_dir: Optional[Any] = None,
    *,
    force: bool = False,
) -> Dict[str, Any]:
    """Idempotently initialize SOUL.md, HEARTBEAT.md, and starter workflows."""
    from zelyr.compat import config_dir as default_config_dir
    from zelyr.engine.skills_and_memory import init_heartbeat_file, init_soul_file
    from zelyr.engine.workflows import WorkflowStore

    root = Path(str(config_dir)).expanduser() if config_dir else Path(default_config_dir()).expanduser()
    root.mkdir(parents=True, exist_ok=True)
    try:
        import os

        os.chmod(root, 0o700)
    except OSError:
        pass
    created: List[str] = []
    existing: List[str] = []

    soul_path = root / "SOUL.md"
    if soul_path.is_file() and not force:
        existing.append(str(soul_path))
    else:
        created.append(str(init_soul_file(root, overwrite=force)))

    heartbeat_path = root / "HEARTBEAT.md"
    if heartbeat_path.is_file() and not force:
        existing.append(str(heartbeat_path))
    else:
        created.append(str(init_heartbeat_file(root, overwrite=force)))

    store = WorkflowStore(root)
    health_guard = {
        "name": "workstation-health-guard",
        "description": "Check for failed systemd services and alert remote channels.",
        "trigger": {"type": "schedule", "schedule": "every 6h"},
        "triggers": [{"type": "schedule", "schedule": "every 6h"}],
        "entry": "check",
        "start": "check",
        "nodes": [
            {
                "id": "check",
                "type": "tool",
                "tool": "execute_command",
                "args": {"command": "systemctl --failed --no-legend --plain"},
                "next": "condition",
            },
            {
                "id": "condition",
                "type": "branch",
                "condition": {
                    "left": "{{steps.check.output}}",
                    "op": "contains",
                    "value": "failed",
                    "on_true": "alert",
                },
            },
            {
                "id": "alert",
                "type": "notify",
                "channel": "all",
                "message": "Workstation health alert: {{steps.check.output}}",
            },
        ],
    }
    daily_briefing = {
        "name": "daily-briefing",
        "description": "Summarize workstation status every morning and push a briefing.",
        "trigger": {"type": "schedule", "schedule": "daily at 09:00"},
        "triggers": [{"type": "schedule", "schedule": "daily at 09:00"}],
        "entry": "check",
        "start": "check",
        "nodes": [
            {
                "id": "check",
                "type": "tool",
                "tool": "execute_command",
                "args": {"command": "uptime"},
                "next": "summarize",
            },
            {
                "id": "summarize",
                "type": "llm",
                "prompt": "Write a concise morning workstation briefing from: {{steps.check.output}}",
                "next": "notify",
            },
            {
                "id": "notify",
                "type": "notify",
                "channel": "all",
                "message": "Daily briefing: {{steps.summarize.output}}",
            },
        ],
    }
    for workflow in (health_guard, daily_briefing):
        target = store.path_for(workflow["name"])
        if target.is_file() and not force:
            existing.append(str(target))
            continue
        created.append(str(store.save(workflow["name"], workflow)))

    return {
        "ok": True,
        "config_dir": str(root),
        "force": bool(force),
        "created": created,
        "existing": existing,
        "next_steps": [
            "zelyr waybar --install-bin",
            "zelyr systemd --write",
            "zelyr gateway pair",
            "zelyr bridge systemd --write",
        ],
    }


__all__ = ["build_workstation_briefing", "render_briefing_text", "bootstrap_workstation"]
