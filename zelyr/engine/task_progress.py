"""Lightweight multi-step task progress tracking.

The tracker is intentionally independent from the heavier :mod:`zelyr.engine.task_graph`
module. It records a compact ordered list of milestones (``step_id``, ``title``,
``status``, ``evidence``) that can be persisted inside an execution checkpoint and
rendered as a small ``[TASK PROGRESS]`` block for model turn context.

Statuses are constrained to ``pending | in_progress | completed | failed`` so the
progress block stays deterministic and easy for small local models to follow.
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional

TASK_PROGRESS_VERSION = 1
VALID_MILESTONE_STATUSES: tuple[str, ...] = ("pending", "in_progress", "completed", "failed")
TERMINAL_MILESTONE_STATUSES: frozenset[str] = frozenset({"completed", "failed"})
MAX_STEP_ID_CHARS = 80
MAX_TITLE_CHARS = 240
MAX_EVIDENCE_CHARS = 400
MAX_MILESTONES = 64
_STEP_ID_RE = re.compile(r"[^a-zA-Z0-9_.:-]+")


class TaskProgressError(ValueError):
    """Raised when a progress payload is structurally invalid."""


def _clean_status(status: Any) -> str:
    value = str(status or "pending").strip().lower().replace("-", "_").replace(" ", "_")
    if value in VALID_MILESTONE_STATUSES:
        return value
    raise TaskProgressError(
        f"Invalid milestone status {status!r}; expected one of {list(VALID_MILESTONE_STATUSES)}."
    )


def _clean_step_id(step_id: Any) -> str:
    raw = str(step_id or "").strip()
    cleaned = _STEP_ID_RE.sub("_", raw)[:MAX_STEP_ID_CHARS].strip("_")
    if not cleaned:
        raise TaskProgressError("Milestone step_id must be a non-empty string.")
    return cleaned


@dataclass
class TaskMilestone:
    """A single tracked milestone in a multi-step task."""

    step_id: str
    title: str
    status: str = "pending"
    evidence: str = ""

    def __post_init__(self) -> None:
        self.step_id = _clean_step_id(self.step_id)
        self.title = str(self.title or self.step_id).strip()[:MAX_TITLE_CHARS]
        self.status = _clean_status(self.status)
        self.evidence = str(self.evidence or "").strip()[:MAX_EVIDENCE_CHARS]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "step_id": self.step_id,
            "title": self.title,
            "status": self.status,
            "evidence": self.evidence,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "TaskMilestone":
        if not isinstance(data, dict):
            raise TaskProgressError("Milestone payload must be a dictionary.")
        return cls(
            step_id=data.get("step_id") or "",
            title=data.get("title") or data.get("step_id") or "",
            status=data.get("status") or "pending",
            evidence=data.get("evidence") or "",
        )


@dataclass
class TaskProgressTracker:
    """Thread-safe ordered milestone tracker with deterministic serialization."""

    objective: str = ""
    _milestones: Dict[str, TaskMilestone] = field(default_factory=dict, repr=False)
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)

    def __post_init__(self) -> None:
        if self._lock is None:
            self._lock = threading.RLock()
        self.objective = str(self.objective or "").strip()[:400]

    def set_objective(self, objective: str) -> None:
        with self._lock:
            self.objective = str(objective or "").strip()[:400]

    def upsert_milestone(
        self,
        step_id: str,
        title: str,
        *,
        status: str = "pending",
        evidence: str = "",
    ) -> TaskMilestone:
        """Create or update a milestone, preserving order of first insertion."""
        milestone = TaskMilestone(step_id=step_id, title=title, status=status, evidence=evidence)
        with self._lock:
            if milestone.step_id not in self._milestones and len(self._milestones) >= MAX_MILESTONES:
                raise TaskProgressError(f"Too many milestones (max {MAX_MILESTONES}).")
            self._milestones[milestone.step_id] = milestone
            return milestone

    def update_status(self, step_id: str, status: str, *, evidence: Optional[str] = None) -> TaskMilestone:
        """Update the status (and optional evidence) of an existing milestone."""
        cleaned = _clean_step_id(step_id)
        with self._lock:
            milestone = self._milestones.get(cleaned)
            if milestone is None:
                raise TaskProgressError(f"Unknown milestone step_id '{cleaned}'.")
            milestone.status = _clean_status(status)
            if evidence is not None:
                milestone.evidence = str(evidence or "").strip()[:MAX_EVIDENCE_CHARS]
            return milestone

    def get_milestones(self) -> List[TaskMilestone]:
        with self._lock:
            return list(self._milestones.values())

    def get_milestone(self, step_id: str) -> Optional[TaskMilestone]:
        with self._lock:
            return self._milestones.get(_clean_step_id(step_id))

    def completed_step_ids(self) -> List[str]:
        """Return step_ids already completed, preserving milestone order."""
        with self._lock:
            return [m.step_id for m in self._milestones.values() if m.status == "completed"]

    def remaining_step_ids(self) -> List[str]:
        """Return step_ids that are pending, in_progress, or failed, preserving order."""
        with self._lock:
            return [
                m.step_id
                for m in self._milestones.values()
                if m.status in ("pending", "in_progress", "failed")
            ]

    def next_open_milestone(self) -> Optional[TaskMilestone]:
        """Return the first unfinished milestone (in_progress preferred over pending)."""
        with self._lock:
            milestones = list(self._milestones.values())
        for status in ("in_progress", "failed", "pending"):
            for m in milestones:
                if m.status == status:
                    return m
        return None

    def all_completed(self) -> bool:
        """True when at least one milestone exists and every milestone is completed."""
        with self._lock:
            milestones = list(self._milestones.values())
        return bool(milestones) and all(m.status == "completed" for m in milestones)

    def progress_line(self) -> str:
        """Render a single compact progress line for CLI/status surfaces."""
        counts = self.summary()
        total = int(counts.get("total", 0) or 0)
        done = int(counts.get("completed", 0) or 0)
        if total == 0:
            return "No multi-step progress milestones recorded."
        parts = [f"{done}/{total} completed"]
        for status in ("in_progress", "pending", "failed"):
            if counts.get(status):
                parts.append(f"{counts[status]} {status}")
        return "Milestones: " + ", ".join(parts)

    def is_active(self) -> bool:
        """True when there are multiple milestones and at least one is unfinished."""
        with self._lock:
            milestones = list(self._milestones.values())
        if len(milestones) < 2:
            return False
        return any(m.status in ("pending", "in_progress", "failed") for m in milestones)

    def summary(self) -> Dict[str, int]:
        with self._lock:
            milestones = list(self._milestones.values())
        out = {status: 0 for status in VALID_MILESTONE_STATUSES}
        for m in milestones:
            out[m.status] = out.get(m.status, 0) + 1
        out["total"] = len(milestones)
        return out

    def to_dict(self) -> Dict[str, Any]:
        with self._lock:
            milestones = [m.to_dict() for m in self._milestones.values()]
            objective = self.objective
        return {
            "version": TASK_PROGRESS_VERSION,
            "objective": objective,
            "milestones": milestones,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "TaskProgressTracker":
        if data is None:
            return cls()
        if isinstance(data, cls):
            return data
        if not isinstance(data, dict):
            raise TaskProgressError("Task progress payload must be a dictionary.")
        version = int(data.get("version") or TASK_PROGRESS_VERSION)
        if version != TASK_PROGRESS_VERSION:
            raise TaskProgressError(f"Unsupported task progress version: {version!r}.")
        tracker = cls(objective=data.get("objective") or "")
        for raw in data.get("milestones") or []:
            try:
                milestone = TaskMilestone.from_dict(raw)
            except TaskProgressError:
                continue
            tracker._milestones[milestone.step_id] = milestone
        return tracker

    def format_prompt_block(self) -> str:
        """Render a compact, deterministic ``[TASK PROGRESS]`` context block."""
        with self._lock:
            milestones = list(self._milestones.values())
            objective = self.objective
        if not milestones:
            return ""
        labels = {
            "pending": "[pending]",
            "in_progress": "[in_progress]",
            "completed": "[completed]",
            "failed": "[failed]",
        }
        lines: List[str] = ["[TASK PROGRESS]"]
        if objective:
            lines.append(f"Objective: {objective}")
        counts = self.summary()
        lines.append(
            "Milestones: "
            f"{counts.get('completed', 0)}/{counts.get('total', 0)} completed"
            + (f", {counts['failed']} failed" if counts.get("failed") else "")
        )
        for idx, m in enumerate(milestones, 1):
            suffix = f" — {m.evidence}" if m.evidence else ""
            lines.append(f"{idx}. {labels.get(m.status, '[pending]')} {m.title}{suffix}")
        lines.append(
            "Continue unfinished milestones, preserve completed work, and do not repeat "
            "steps already marked [completed]."
        )
        lines.append("[/TASK PROGRESS]")
        return "\n".join(lines)


def format_task_progress_block(tracker: Optional[TaskProgressTracker]) -> str:
    """Convenience helper returning the prompt block for an optional tracker."""
    if tracker is None:
        return ""
    return tracker.format_prompt_block()


def merge_task_progress_payload(
    milestones: Iterable[Dict[str, Any]],
    *,
    objective: str = "",
) -> Dict[str, Any]:
    """Build a serialized tracker payload from raw milestone dictionaries."""
    tracker = TaskProgressTracker(objective=objective)
    for raw in milestones:
        if not isinstance(raw, dict):
            continue
        tracker.upsert_milestone(
            raw.get("step_id") or "",
            raw.get("title") or "",
            status=raw.get("status") or "pending",
            evidence=raw.get("evidence") or "",
        )
    return tracker.to_dict()
