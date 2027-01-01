"""Focused tests for resumable sessions, REPL approval UX, and local model routing."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import httpx
import pytest

from zelyr.agents.native_orchestrator import NativeOrchestrator
from zelyr.cli import repl as repl_mod
from zelyr.cli.repl import InlineRepl, interactive_policy_confirm
from zelyr.config import ZelyrConfig
from zelyr.engine.checkpoint import CheckpointManager
from zelyr.engine.execution_ledger import (
    CentralExecutionLedger,
    ExecutionStatus,
    TurnExecutionLedger,
    VerificationStatus,
)
from zelyr.engine.task_progress import TaskProgressTracker


def _confirmation(tool_id: str = "execute_command") -> Any:
    return SimpleNamespace(
        tool_id=tool_id,
        risk_level=SimpleNamespace(value="privileged"),
        normalized_arguments={"action": "run", "command": "echo smoke-test"},
        rule_ids=["risk:privileged_or_ring0"],
        arg_digest="0123456789abcdef" * 2,
    )


def _write_tool_call(call_id: str, path: Path, content: str) -> Dict[str, Any]:
    return {
        "choices": [{
            "delta": {
                "tool_calls": [{
                    "index": 0,
                    "id": call_id,
                    "type": "function",
                    "function": {
                        "name": "manage_workspace_file",
                        "arguments": json.dumps({"action": "write", "path": str(path), "content": content}),
                    },
                }]
            },
            "finish_reason": "tool_calls",
        }]
    }


@pytest.mark.asyncio
async def test_checkpoint_resume_preserves_progress_and_skips_completed_action(tmp_path: Path) -> None:
    """A fresh orchestrator resumes remaining milestones without replaying verified mutating work."""
    db_path = tmp_path / "resume_progress.db"
    calc_path = tmp_path / "calc.py"
    test_path = tmp_path / "test_calc.py"
    calc_source = (
        "def add(a, b):\n"
        "    return a + b\n"
        "\n"
        "def multiply(a, b):\n"
        "    return a * b\n"
    )
    test_source = (
        "from calc import add, multiply\n\n"
        "def test_add():\n"
        "    assert add(2, 3) == 5\n\n"
        "def test_multiply():\n"
        "    assert multiply(2, 3) == 6\n"
    )
    run1_calls: List[tuple[str, Dict[str, Any]]] = []
    run2_calls: List[tuple[str, Dict[str, Any]]] = []
    exec_id = "exec_resumable_task4"

    async def _phase_a() -> None:
        central = CentralExecutionLedger(db_path=db_path, raise_on_persistence_error=True)
        try:
            central.create_execution("Build calc module then tests", execution_id=exec_id)
            turn = TurnExecutionLedger(execution_id=exec_id, central_ledger=central)
            tracker = turn.get_task_progress()
            tracker.set_objective("Build calc.py then test_calc.py")
            tracker.upsert_milestone("m1", "Create calc.py", status="in_progress")
            tracker.upsert_milestone("m2", "Create test_calc.py", status="pending")

            orch = NativeOrchestrator(max_steps=6, central_ledger=central, caller_ring=0)
            turn_counter = {"n": 0}

            async def exec1(name: str, args: Dict[str, Any]) -> Dict[str, Any]:
                run1_calls.append((name, dict(args)))
                target = Path(args["path"])
                target.write_text(str(args["content"]), encoding="utf-8")
                return {"success": True, "status": "success", "path": str(target)}

            async def prov1(payload: Dict[str, Any]):
                turn_counter["n"] += 1
                if turn_counter["n"] == 1:
                    yield _write_tool_call("call_m1", calc_path, calc_source)
                else:
                    raise httpx.ConnectError("simulated interruption after milestone 1")

            try:
                async for _ in orch.generate_stream(
                    {
                        "model": "qwen3.5:4b",
                        "messages": [{"role": "user", "content": "Create calc.py then test_calc.py"}],
                        "acceptance_criteria": f"file_contains:{calc_path}:def add",
                        "options": {"num_ctx": 8192},
                    },
                    ledger=turn,
                    stream_provider=prov1,
                    tool_executor=exec1,
                ):
                    pass
            except httpx.ConnectError:
                pass

            # Cleanly halt after milestone 1 and persist the checkpoint with milestones.
            tracker.update_status("m1", "completed", evidence="calc.py content verified")
            saved = turn.persist_checkpoint(
                status=ExecutionStatus.INTERRUPTED,
                verification_status=VerificationStatus.INTERRUPTED,
                task_prompt="Create calc.py then test_calc.py",
                planning_state={"depth": 1, "acceptance_criteria": f"file_contains:{calc_path}:def add"},
            )
            assert saved is not None
        finally:
            central.close()

    await _phase_a()
    assert calc_path.exists() and calc_path.read_text(encoding="utf-8") == calc_source
    assert not test_path.exists()

    # Fresh process: load checkpoint, restore progress, and resume.
    central2 = CentralExecutionLedger(db_path=db_path, raise_on_persistence_error=True)
    try:
        assessment = CheckpointManager.assess_resume(
            central2,
            exec_id,
            verify_outcomes=True,
            explicit_resume=True,
        )
        assert assessment.can_resume is True
        assert assessment.completed_verified_ops
        restored_tracker = assessment.turn_ledger.get_task_progress()
        assert restored_tracker.objective == "Build calc.py then test_calc.py"
        assert restored_tracker.get_milestone("m1").status == "completed"
        assert restored_tracker.get_milestone("m2").status == "pending"
        assert restored_tracker.completed_step_ids() == ["m1"]
        assert restored_tracker.remaining_step_ids() == ["m2"]

        orch2 = NativeOrchestrator(max_steps=6, central_ledger=central2, caller_ring=0)
        phase_b = {"n": 0}

        async def exec2(name: str, args: Dict[str, Any]) -> Dict[str, Any]:
            run2_calls.append((name, dict(args)))
            target = Path(args["path"])
            target.write_text(str(args["content"]), encoding="utf-8")
            return {"success": True, "status": "success", "path": str(target)}

        async def prov2(payload: Dict[str, Any]):
            phase_b["n"] += 1
            system_text = str((payload.get("messages") or [{}])[0].get("content") or "")
            if phase_b["n"] == 1:
                assert "[TASK PROGRESS]" in system_text
                assert "[completed] Create calc.py" in system_text
                assert "[pending] Create test_calc.py" in system_text
                # Attempt to replay the already-verified milestone 1 verbatim.
                yield _write_tool_call("call_replay_m1", calc_path, calc_source)
            elif phase_b["n"] == 2:
                yield _write_tool_call("call_m2", test_path, test_source)
            else:
                if orch2.current_ledger is not None:
                    orch2.current_ledger.update_task_milestone(
                        "m2", "completed", evidence="test_calc.py created"
                    )
                yield {"choices": [{"delta": {"content": "Milestone 2 completed."}, "finish_reason": "stop"}]}

        await CheckpointManager.resume_execution(
            orch2,
            central2,
            exec_id,
            explicit_resume=True,
            stream_provider=prov2,
            tool_executor=exec2,
        )

        # Milestone 1 was preserved and never re-executed; only milestone 2 ran.
        run2_paths = [args["path"] for _, args in run2_calls]
        assert run2_paths == [str(test_path)]
        assert calc_path.read_text(encoding="utf-8") == calc_source
        assert test_path.read_text(encoding="utf-8") == test_source

        final_cp = central2.get_latest_checkpoint(exec_id)
        assert final_cp is not None
        final_tracker = TaskProgressTracker.from_dict(final_cp["planning_state"]["task_progress"])
        assert final_tracker.get_milestone("m1").status == "completed"
        assert final_tracker.get_milestone("m2").status == "completed"
        assert final_tracker.all_completed() is True

        record = central2.get_execution(exec_id)
        assert record is not None
        assert record.status in (ExecutionStatus.COMPLETED.value, ExecutionStatus.COMPLETED_UNVERIFIED.value)
        assert record.verification_status == VerificationStatus.VERIFIED.value
    finally:
        central2.close()


def test_interactive_policy_confirm_approve_session_allow_and_deny(monkeypatch) -> None:
    """Approval UX supports approve-once, session allowlist, deny, and non-TTY fail-closed."""
    import io

    from rich.console import Console

    sink = Console(file=io.StringIO())
    decision = _confirmation()

    # Approve once.
    allowlist: set[str] = set()
    prompts: List[str] = []

    def _input_yes(prompt: str) -> str:
        prompts.append(prompt)
        return "y"

    assert interactive_policy_confirm(
        decision,
        session_allowlist=allowlist,
        input_fn=_input_yes,
        isatty_fn=lambda: True,
        console_obj=sink,
    ) is True
    assert allowlist == set()
    assert prompts and "[y/a/N]" in prompts[0]

    # Session-scoped always.
    def _input_always(prompt: str) -> str:
        return "a"

    assert interactive_policy_confirm(
        decision,
        session_allowlist=allowlist,
        input_fn=_input_always,
        isatty_fn=lambda: True,
        console_obj=sink,
    ) is True
    assert "execute_command" in allowlist

    # Already allowlisted: no prompt / no stdin interaction required.
    def _should_not_be_called(prompt: str) -> str:
        raise AssertionError("allowlisted tool must not prompt again")

    assert interactive_policy_confirm(
        decision,
        session_allowlist=allowlist,
        input_fn=_should_not_be_called,
        isatty_fn=lambda: True,
        console_obj=sink,
    ) is True

    # Explicit deny.
    assert interactive_policy_confirm(
        _confirmation("shell"),
        session_allowlist=set(),
        input_fn=lambda prompt: "n",
        isatty_fn=lambda: True,
        console_obj=sink,
    ) is False

    # Non-TTY / headless safe fallback must not hang or call input().
    assert interactive_policy_confirm(
        _confirmation("shell"),
        session_allowlist=set(),
        input_fn=_should_not_be_called,
        isatty_fn=lambda: False,
        console_obj=sink,
    ) is False
    assert "[y/a/N]" not in sink.file.getvalue()

    # Wire the same behavior through InlineRepl.confirm_policy_decision.
    repl = InlineRepl.__new__(InlineRepl)
    repl._session_approved_tools = set()
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt="": "a")
    assert repl.confirm_policy_decision(_confirmation("manage_workspace_file")) is True
    assert "manage_workspace_file" in repl._session_approved_tools


def test_resolve_local_model_opt_in_routing_and_defaults() -> None:
    """Config routing preserves ollama_model by default and maps tiers only when opted in."""
    cfg = ZelyrConfig(ollama_model="custom:7b")
    assert cfg.auto_route_local_models is False
    assert cfg.local_fast_model == "qwen3.5:2b"
    assert cfg.local_balanced_model == "qwen3.5:4b"
    assert cfg.local_heavy_model == "qwen3:8b"
    for tier in ("fast", "tier1_ipc", "balanced", "tier2_browser", "heavy", "tier3_vision", "unknown"):
        assert cfg.resolve_local_model(tier) == "custom:7b"

    cfg.auto_route_local_models = True
    assert cfg.resolve_local_model("fast") == "qwen3.5:2b"
    assert cfg.resolve_local_model("tier1_ipc") == "qwen3.5:2b"
    assert cfg.resolve_local_model("balanced") == "qwen3.5:4b"
    assert cfg.resolve_local_model("tier2_browser") == "qwen3.5:4b"
    assert cfg.resolve_local_model("heavy") == "qwen3:8b"
    assert cfg.resolve_local_model("tier3_vision") == "qwen3:8b"
    assert cfg.resolve_local_model("unknown-tier") == "custom:7b"

    reloaded = ZelyrConfig.from_dict(cfg.to_dict())
    assert reloaded.auto_route_local_models is True
    assert reloaded.local_fast_model == "qwen3.5:2b"
    assert reloaded.local_balanced_model == "qwen3.5:4b"
    assert reloaded.local_heavy_model == "qwen3:8b"
    assert reloaded.resolve_local_model("balanced") == "qwen3.5:4b"
