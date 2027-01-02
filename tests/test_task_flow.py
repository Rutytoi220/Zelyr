"""Unit tests for durable resumable SQLite TaskFlow engine and CLI."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from zelyr.engine.task_flow import TaskFlowStore

ROOT = Path(__file__).resolve().parents[1]


def test_task_flow_mid_run_failure_and_resume_with_model_swap(tmp_path: Path) -> None:
    db = tmp_path / "task_flows.db"
    store = TaskFlowStore(db)
    tid = store.create_flow(
        "Read config, run checks, summarize",
        ["read pyproject.toml", "run pytest", "summarize JSON"],
        task_id="flow_test_01",
        model_used="qwen3:1.7b",
    )

    seen_first: list[int] = []

    def fail_on_step_1(step) -> str:
        seen_first.append(step.step_index)
        if step.step_index == 1:
            raise RuntimeError("timeout on step 1")
        return f"done:{step.title}"

    res1 = store.run_or_resume(tid, fail_on_step_1, model_used="qwen3:1.7b")
    assert res1["status"] == "failed"
    assert res1["failed_step"] == 1
    assert res1["executed"] == [0]
    assert seen_first == [0, 1]

    # Resume with a stronger model; step 0 must be skipped.
    reopened = TaskFlowStore(db)
    seen_second: list[int] = []

    def finish_remaining(step) -> str:
        seen_second.append(step.step_index)
        return f"ok:{step.title}"

    res2 = reopened.run_or_resume(tid, finish_remaining, model_used="gemma4:e4b")
    assert res2["status"] == "completed"
    assert res2["skipped"] == [0]
    assert res2["executed"] == [1, 2]
    assert seen_second == [1, 2]

    steps = reopened.get_steps(tid)
    assert [s.status for s in steps] == ["completed", "completed", "completed"]
    assert steps[0].model_used == "qwen3:1.7b"
    assert steps[1].model_used == "gemma4:e4b"
    assert steps[2].model_used == "gemma4:e4b"
    assert steps[0].input_hash and steps[1].error == ""


def test_tasks_cli_list_and_resume(tmp_path: Path) -> None:
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    store = TaskFlowStore(cfg / "task_flows.db")
    store.create_flow("Demo flow", ["step a", "step b"], task_id="flow_cli_1", model_used="qwen3:1.7b")
    store.record_step("flow_cli_1", 0, status="completed", model_used="qwen3:1.7b", output_summary="done")

    env = {**os.environ, "ZELYR_CONFIG_DIR": str(cfg), "ZELYR_TESTING": "1"}
    p_list = subprocess.run(
        [sys.executable, "-m", "zelyr.cli.main", "tasks", "list", "--json"],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert p_list.returncode == 0
    rows = json.loads(p_list.stdout)
    assert len(rows) == 1 and rows[0]["task_id"] == "flow_cli_1"

    p_res = subprocess.run(
        [sys.executable, "-m", "zelyr.cli.main", "tasks", "resume", "flow_cli_1", "--json"],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert p_res.returncode == 0
    payload = json.loads(p_res.stdout)
    assert payload["next_step"]["step_index"] == 1
