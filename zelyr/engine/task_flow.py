"""Lightweight SQLite durable resumable multi-step task engine (``TaskFlow``).

Complements JSON single-turn snapshots in ``zelyr.engine.task_checkpoints`` by
persisting step-level execution state (``task_id``, ``step_index``, ``status``,
``model_used``, ``input_hash``, ``output_summary``, ``error``, ``updated_at``)
so crashed, timed-out, or model-swapped runs resume cleanly from step N.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from zelyr.compat import config_dir

VALID_STEP_STATUSES = ("pending", "running", "completed", "failed")


def default_task_flows_db_path() -> Path:
    """Resolve SQLite path for durable task flows (respects ZELYR_CONFIG_DIR)."""
    override = os.environ.get("ZELYR_CONFIG_DIR", "").strip()
    base = Path(os.path.expanduser(override)) if override else config_dir()
    base.mkdir(parents=True, exist_ok=True)
    return base / "task_flows.db"


def compute_input_hash(payload: Any) -> str:
    """Return a short deterministic SHA-256 hash of a step's input payload."""
    raw = str(payload if payload is not None else "").encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


@dataclass(frozen=True)
class TaskFlowStep:
    task_id: str
    step_index: int
    title: str
    status: str
    model_used: str
    input_hash: str
    output_summary: str
    error: str
    updated_at: float


@dataclass(frozen=True)
class TaskFlowSummary:
    task_id: str
    goal: str
    status: str
    current_step: int
    total_steps: int
    model_used: str
    updated_at: float


class TaskFlowStore:
    """SQLite-backed store for durable, resumable multi-step tasks."""

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else default_task_flows_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS task_flows (
                    task_id TEXT PRIMARY KEY,
                    goal TEXT NOT NULL,
                    status TEXT NOT NULL,
                    current_step INTEGER NOT NULL DEFAULT 0,
                    total_steps INTEGER NOT NULL DEFAULT 0,
                    model_used TEXT NOT NULL DEFAULT '',
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS task_flow_steps (
                    task_id TEXT NOT NULL,
                    step_index INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    status TEXT NOT NULL,
                    model_used TEXT NOT NULL DEFAULT '',
                    input_hash TEXT NOT NULL DEFAULT '',
                    output_summary TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (task_id, step_index),
                    FOREIGN KEY (task_id) REFERENCES task_flows(task_id)
                );
                """
            )

    def create_flow(
        self,
        goal: str,
        steps: Sequence[str],
        *,
        task_id: Optional[str] = None,
        model_used: str = "",
    ) -> str:
        """Create a new durable task flow with ``pending`` steps."""
        now = time.time()
        tid = str(task_id or f"flow_{int(now)}_{uuid.uuid4().hex[:6]}")
        step_list = [str(s) for s in steps]
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO task_flows (task_id, goal, status, current_step, total_steps, model_used, updated_at)
                VALUES (?, ?, 'pending', 0, ?, ?, ?)
                """,
                (tid, str(goal), len(step_list), str(model_used), now),
            )
            for idx, title in enumerate(step_list):
                conn.execute(
                    """
                    INSERT INTO task_flow_steps
                    (task_id, step_index, title, status, model_used, input_hash, output_summary, error, updated_at)
                    VALUES (?, ?, ?, 'pending', ?, ?, '', '', ?)
                    """,
                    (tid, idx, title, str(model_used), compute_input_hash(title), now),
                )
        return tid

    def get_flow(self, task_id: str) -> Optional[TaskFlowSummary]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM task_flows WHERE task_id = ?", (task_id,)).fetchone()
        if row is None:
            return None
        return TaskFlowSummary(
            task_id=row["task_id"],
            goal=row["goal"],
            status=row["status"],
            current_step=int(row["current_step"]),
            total_steps=int(row["total_steps"]),
            model_used=row["model_used"],
            updated_at=float(row["updated_at"]),
        )

    def get_steps(self, task_id: str) -> List[TaskFlowStep]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM task_flow_steps WHERE task_id = ? ORDER BY step_index ASC",
                (task_id,),
            ).fetchall()
        return [
            TaskFlowStep(
                task_id=r["task_id"],
                step_index=int(r["step_index"]),
                title=r["title"],
                status=r["status"],
                model_used=r["model_used"],
                input_hash=r["input_hash"],
                output_summary=r["output_summary"],
                error=r["error"],
                updated_at=float(r["updated_at"]),
            )
            for r in rows
        ]

    def list_flows(self, limit: int = 20) -> List[TaskFlowSummary]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM task_flows ORDER BY updated_at DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        return [
            TaskFlowSummary(
                task_id=r["task_id"],
                goal=r["goal"],
                status=r["status"],
                current_step=int(r["current_step"]),
                total_steps=int(r["total_steps"]),
                model_used=r["model_used"],
                updated_at=float(r["updated_at"]),
            )
            for r in rows
        ]

    def next_incomplete_step(self, task_id: str) -> Optional[TaskFlowStep]:
        for step in self.get_steps(task_id):
            if step.status != "completed":
                return step
        return None

    def record_step(
        self,
        task_id: str,
        step_index: int,
        *,
        status: str,
        model_used: str = "",
        input_hash: Optional[str] = None,
        output_summary: str = "",
        error: str = "",
    ) -> None:
        if status not in VALID_STEP_STATUSES:
            raise ValueError(f"Invalid step status: {status!r}")
        now = time.time()
        with self._connect() as conn:
            if input_hash is None:
                conn.execute(
                    """
                    UPDATE task_flow_steps
                    SET status = ?, model_used = ?, output_summary = ?, error = ?, updated_at = ?
                    WHERE task_id = ? AND step_index = ?
                    """,
                    (status, str(model_used), str(output_summary)[:500], str(error)[:500], now, task_id, int(step_index)),
                )
            else:
                conn.execute(
                    """
                    UPDATE task_flow_steps
                    SET status = ?, model_used = ?, input_hash = ?, output_summary = ?, error = ?, updated_at = ?
                    WHERE task_id = ? AND step_index = ?
                    """,
                    (
                        status,
                        str(model_used),
                        str(input_hash),
                        str(output_summary)[:500],
                        str(error)[:500],
                        now,
                        task_id,
                        int(step_index),
                    ),
                )
            steps = conn.execute(
                "SELECT step_index, status FROM task_flow_steps WHERE task_id = ? ORDER BY step_index ASC",
                (task_id,),
            ).fetchall()
            completed = sum(1 for r in steps if r["status"] == "completed")
            if status == "failed":
                flow_status = "failed"
            elif completed == len(steps) and steps:
                flow_status = "completed"
            else:
                flow_status = "running"
            next_idx = next((int(r["step_index"]) for r in steps if r["status"] != "completed"), len(steps))
            conn.execute(
                """
                UPDATE task_flows
                SET status = ?, current_step = ?, model_used = ?, updated_at = ?
                WHERE task_id = ?
                """,
                (flow_status, next_idx, str(model_used), now, task_id),
            )

    def run_or_resume(
        self,
        task_id: str,
        step_runner: Callable[[TaskFlowStep], str],
        *,
        model_used: str = "",
    ) -> Dict[str, Any]:
        """Execute remaining steps from the first non-``completed`` step onward."""
        flow = self.get_flow(task_id)
        if flow is None:
            raise KeyError(f"TaskFlow not found: {task_id}")
        executed: List[int] = []
        skipped: List[int] = []
        for step in self.get_steps(task_id):
            if step.status == "completed":
                skipped.append(step.step_index)
                continue
            self.record_step(task_id, step.step_index, status="running", model_used=model_used)
            try:
                summary = str(step_runner(step) or "")
            except Exception as exc:
                self.record_step(
                    task_id,
                    step.step_index,
                    status="failed",
                    model_used=model_used,
                    error=str(exc),
                )
                return {
                    "task_id": task_id,
                    "status": "failed",
                    "failed_step": step.step_index,
                    "error": str(exc),
                    "executed": executed,
                    "skipped": skipped,
                    "model_used": model_used,
                }
            self.record_step(
                task_id,
                step.step_index,
                status="completed",
                model_used=model_used,
                output_summary=summary,
                error="",
            )
            executed.append(step.step_index)
        final = self.get_flow(task_id)
        return {
            "task_id": task_id,
            "status": final.status if final else "completed",
            "executed": executed,
            "skipped": skipped,
            "model_used": model_used,
        }
