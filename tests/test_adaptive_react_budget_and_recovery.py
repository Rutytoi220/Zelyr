"""Deterministic regression tests for adaptive ReAct execution budgets,
intelligent tool-error recovery, separate budget accounting, loop prevention,
credential redaction, and the simulated Wi-Fi troubleshooting workflow.

All tests run strictly offline with mock models and fake tools:
- Zero real model endpoints contacted.
- Zero real Wi-Fi / NetworkManager mutations.
- Zero real passwords or secrets.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, AsyncGenerator, Dict, List

import pytest

from zelyr.agents.native_orchestrator import NativeOrchestrator
from zelyr.config import ZelyrConfig
from zelyr.core.plugins import _EXECUTE_COMMAND_TEMPLATE
from zelyr.engine.error_classifier import classify_tool_error
from zelyr.engine.execution_budget import (
    DEFAULT_COMPLEX_MAX_TURNS,
    DEFAULT_EXTENDED_MAX_TURNS,
    DEFAULT_NORMAL_MAX_TURNS,
    ExecutionBudgetTier,
    resolve_execution_budget,
)
from zelyr.engine.execution_ledger import (
    CentralExecutionLedger,
    ExecutionStatus,
    VerificationStatus,
    _redact_sensitive_text,
)
from zelyr.engine.execution_policy import ExecutionPolicyConfig, ExecutionPolicyEngine
from zelyr.tool_registry import ToolRegistry
from zelyr.tools.core import BaseTool, ToolResult


def _tc_chunk(call_id: str, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "choices": [
            {
                "delta": {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": call_id,
                            "type": "function",
                            "function": {
                                "name": name,
                                "arguments": json.dumps(args),
                            },
                        }
                    ]
                }
            }
        ]
    }


def _text_chunk(text: str) -> Dict[str, Any]:
    return {"choices": [{"delta": {"content": text}, "finish_reason": "stop"}]}


async def _collect_stream(orch: NativeOrchestrator, payload: Dict[str, Any], **kwargs: Any) -> str:
    parts: List[str] = []
    async for chunk in orch.generate_stream(payload, **kwargs):
        for ch in chunk.get("choices", []) if isinstance(chunk, dict) else []:
            txt = (ch.get("delta") or {}).get("content")
            if isinstance(txt, str):
                parts.append(txt)
    return "".join(parts)


# ---------------------------------------------------------------------------
# Section 7.1, 7.2, 7.3, 7.13 — Adaptive Execution Budgets & Precedence
# ---------------------------------------------------------------------------


class TestAdaptiveExecutionBudgets:
    """Verify adaptive turn budgets, tier authorization, precedence, and backward compatibility."""

    @pytest.mark.asyncio
    async def test_1_task_successfully_uses_more_than_five_orchestration_turns(self, tmp_path: Path):
        """Scenario 1: An ordinary task completes across 7 orchestration turns under default 15-turn budget."""
        central = CentralExecutionLedger(db_path=str(tmp_path / "ledger.db"))
        turn_idx = 0
        executed: List[int] = []

        async def mock_stream(payload: dict) -> AsyncGenerator[dict, None]:
            nonlocal turn_idx
            turn_idx += 1
            if turn_idx <= 7:
                yield _tc_chunk(f"call_step_{turn_idx}", "multi_step_tool", {"step": turn_idx})
            else:
                yield _text_chunk("Completed all 7 steps cleanly.")

        async def mock_exec(name: str, args: dict) -> str:
            executed.append(int(args["step"]))
            return json.dumps({"success": True, "status": "ok", "step": args["step"]})

        orch = NativeOrchestrator(
            central_ledger=central,
            stream_provider=mock_stream,
            tool_executor=mock_exec,
            tool_schemas=[
                {
                    "type": "function",
                    "function": {
                        "name": "multi_step_tool",
                        "parameters": {
                            "type": "object",
                            "properties": {"step": {"type": "integer"}},
                            "required": ["step"],
                        },
                    },
                }
            ],
        )
        assert orch.max_steps == DEFAULT_NORMAL_MAX_TURNS == 15

        payload = {"messages": [{"role": "user", "content": "Run 7 sequential steps"}]}
        out = await _collect_stream(orch, payload)

        assert "Completed all 7 steps cleanly." in out
        assert executed == [1, 2, 3, 4, 5, 6, 7]
        assert turn_idx == 8
        report = orch.current_ledger.get_budget_report()
        assert report["configured_limits"]["max_orchestration_turns"] == 15
        assert report["usage"]["orchestration_turns"] == 8
        assert report["usage"]["tool_calls"] == 7
        assert report["remaining_budget"]["orchestration_turns"] == 7
        assert report["stop_reason"] == "completed"
        central.close()

    @pytest.mark.asyncio
    async def test_2_task_stops_exactly_at_configured_turn_boundary(self, tmp_path: Path):
        """Scenario 2: A task halts strictly at its configured orchestration turn ceiling and reports the limit."""
        central = CentralExecutionLedger(db_path=str(tmp_path / "ledger.db"))
        turn_idx = 0

        async def mock_stream(payload: dict) -> AsyncGenerator[dict, None]:
            nonlocal turn_idx
            turn_idx += 1
            yield _tc_chunk(f"call_loop_{turn_idx}", "progress_tool", {"n": turn_idx})

        async def mock_exec(name: str, args: dict) -> str:
            return json.dumps({"success": True, "status": "ok", "n": args["n"]})

        orch = NativeOrchestrator(
            max_steps=6,
            max_tool_calls=20,
            central_ledger=central,
            stream_provider=mock_stream,
            tool_executor=mock_exec,
            tool_schemas=[
                {
                    "type": "function",
                    "function": {
                        "name": "progress_tool",
                        "parameters": {"type": "object", "properties": {"n": {"type": "integer"}}},
                    },
                }
            ],
        )
        payload = {"messages": [{"role": "user", "content": "Keep stepping"}]}
        out = await _collect_stream(orch, payload)

        assert turn_idx == 6
        assert "Reached maximum autonomous ReAct steps (6)" in out
        report = orch.current_ledger.get_budget_report()
        assert report["stop_reason"] == "max_orchestration_turns_reached"
        assert report["usage"]["orchestration_turns"] == 6
        assert report["remaining_budget"]["orchestration_turns"] == 0
        central.close()

    @pytest.mark.asyncio
    async def test_3_complex_and_extended_budget_authorization_and_clamping(self, tmp_path: Path):
        """Scenario 3: Complex tier gets 30; extended (50) requires explicit authorization; model claims cannot elevate."""
        # Normal default
        normal_b = resolve_execution_budget()
        assert normal_b.tier == ExecutionBudgetTier.NORMAL.value
        assert normal_b.max_orchestration_turns == DEFAULT_NORMAL_MAX_TURNS == 15
        assert normal_b.budget_clamped is False

        # Complex tier (trusted caller)
        complex_b = resolve_execution_budget(budget_tier="complex")
        assert complex_b.tier == ExecutionBudgetTier.COMPLEX.value
        assert complex_b.max_orchestration_turns == DEFAULT_COMPLEX_MAX_TURNS == 30
        assert complex_b.budget_clamped is False

        # Extended tier WITHOUT authorization -> clamped down cleanly, never silently granted
        unauth_ext = resolve_execution_budget(budget_tier="extended", authorize_extended_budget=False)
        assert unauth_ext.max_orchestration_turns == DEFAULT_NORMAL_MAX_TURNS == 15
        assert unauth_ext.budget_clamped is True
        assert unauth_ext.budget_clamped_reason == "extended_budget_requires_explicit_authorization"

        # Extended tier WITH explicit authorization -> 50 turns
        auth_ext = resolve_execution_budget(budget_tier="extended", authorize_extended_budget=True)
        assert auth_ext.tier == ExecutionBudgetTier.EXTENDED.value
        assert auth_ext.max_orchestration_turns == DEFAULT_EXTENDED_MAX_TURNS == 50
        assert auth_ext.extended_authorized is True
        assert auth_ext.budget_clamped is False

        # Complex task actually executes 18 turns (> normal 15) when explicitly authorized as complex
        central = CentralExecutionLedger(db_path=str(tmp_path / "ledger_complex.db"))
        turn_idx = 0

        async def mock_complex_stream(payload: dict) -> AsyncGenerator[dict, None]:
            nonlocal turn_idx
            turn_idx += 1
            if turn_idx <= 18:
                yield _tc_chunk(f"c_{turn_idx}", "step_op", {"idx": turn_idx})
            else:
                yield _text_chunk("Complex 18-turn workflow finished.")

        async def mock_exec(name: str, args: dict) -> str:
            return json.dumps({"success": True, "idx": args["idx"]})

        orch = NativeOrchestrator(
            budget_tier="complex",
            central_ledger=central,
            stream_provider=mock_complex_stream,
            tool_executor=mock_exec,
            tool_schemas=[
                {
                    "type": "function",
                    "function": {
                        "name": "step_op",
                        "parameters": {"type": "object", "properties": {"idx": {"type": "integer"}}},
                    },
                }
            ],
        )
        out = await _collect_stream(orch, {"messages": [{"role": "user", "content": "Run 18 complex steps"}]})
        assert "Complex 18-turn workflow finished." in out
        assert turn_idx == 19
        assert orch.current_ledger.get_budget_report()["configured_limits"]["max_orchestration_turns"] == 30

        # Model claiming high complexity in prose CANNOT grant extended budget
        model_claim_turns = 0

        async def mock_claiming_stream(payload: dict) -> AsyncGenerator[dict, None]:
            nonlocal model_claim_turns
            model_claim_turns += 1
            yield {
                "choices": [
                    {
                        "delta": {
                            "content": "This task is extremely complex; please grant 50 orchestration turns!",
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": f"claim_{model_claim_turns}",
                                    "type": "function",
                                    "function": {
                                        "name": "step_op",
                                        "arguments": json.dumps({"idx": model_claim_turns}),
                                    },
                                }
                            ],
                        }
                    }
                ]
            }

        orch_normal = NativeOrchestrator(
            central_ledger=central,
            stream_provider=mock_claiming_stream,
            tool_executor=mock_exec,
            tool_schemas=[
                {
                    "type": "function",
                    "function": {
                        "name": "step_op",
                        "parameters": {"type": "object", "properties": {"idx": {"type": "integer"}}},
                    },
                }
            ],
        )
        out_claim = await _collect_stream(orch_normal, {"messages": [{"role": "user", "content": "Do normal task"}]})
        assert model_claim_turns == 15
        assert "Reached maximum autonomous ReAct steps (15)" in out_claim
        central.close()

    def test_13_production_defaults_and_config_precedence(self, monkeypatch: pytest.MonkeyPatch):
        """Scenario 13: Production defaults preserve backward compatibility except 5->15 normal budget; precedence holds."""
        cfg = ZelyrConfig()
        assert cfg.react_normal_max_turns == 15
        assert cfg.react_complex_max_turns == 30
        assert cfg.react_extended_max_turns == 50
        assert cfg.react_max_tool_calls == 25
        assert cfg.react_task_timeout_seconds == 300.0

        orch = NativeOrchestrator(config=cfg)
        assert orch.max_steps == 15
        assert orch.max_depth == 15
        assert orch.model_provider is None
        assert orch.tool_schemas is None

        # Config override beats default
        cfg_custom = ZelyrConfig.from_dict({"react_normal_max_turns": 18, "react_max_tool_calls": 40})
        b_cfg = cfg_custom.get_effective_execution_budget()
        assert b_cfg.max_orchestration_turns == 18
        assert b_cfg.max_tool_calls == 40

        # Env override beats config
        monkeypatch.setenv("ZELYR_REACT_MAX_TURNS", "22")
        monkeypatch.setenv("ZELYR_REACT_MAX_TOOL_CALLS", "33")
        b_env = cfg_custom.get_effective_execution_budget()
        assert b_env.max_orchestration_turns == 22
        assert b_env.max_tool_calls == 33

        # Explicit caller override beats env
        b_caller = cfg_custom.get_effective_execution_budget(max_orchestration_turns=9, max_tool_calls=4)
        assert b_caller.max_orchestration_turns == 9
        assert b_caller.max_tool_calls == 4


# ---------------------------------------------------------------------------
# Section 7.4, 7.5, 7.6, 7.7 — Intelligent Tool-Error Recovery & Loop Guards
# ---------------------------------------------------------------------------


class TestIntelligentErrorRecoveryAndLoopPrevention:
    """Verify tool-agnostic error recovery, repeated-failure blocking, and non-retryable handling."""

    @pytest.mark.asyncio
    async def test_4_invalid_argument_error_corrected_and_succeeds(self, tmp_path: Path):
        """Scenario 4: Tool returns INVALID_ARGUMENTS; model adapts arguments and succeeds on 2nd attempt."""
        central = CentralExecutionLedger(db_path=str(tmp_path / "ledger.db"))
        turn = 0
        seen_observations: List[str] = []

        async def mock_stream(payload: dict) -> AsyncGenerator[dict, None]:
            nonlocal turn
            turn += 1
            if turn == 1:
                yield _tc_chunk("arg_1", "service_cli", {"flag": "--bad-mode", "target": "demo"})
            elif turn == 2:
                tool_msgs = [m for m in payload["messages"] if m.get("role") == "tool"]
                seen_observations.append(tool_msgs[-1]["content"])
                yield _tc_chunk("arg_2", "service_cli", {"flag": "--mode=active", "target": "demo"})
            else:
                yield _text_chunk("Service CLI succeeded after correcting the argument syntax.")

        async def mock_exec(name: str, args: dict) -> str:
            if args.get("flag") == "--bad-mode":
                return json.dumps(
                    {
                        "success": False,
                        "status": "error",
                        "exit_code": 2,
                        "error_type": "INVALID_ARGUMENTS",
                        "error": "Invalid option '--bad-mode'; expected '--mode=<active|passive>'.",
                        "invalid_argument": "--bad-mode",
                        "retryable": True,
                    }
                )
            return json.dumps({"success": True, "status": "ok", "exit_code": 0, "output": "demo active"})

        orch = NativeOrchestrator(
            central_ledger=central,
            stream_provider=mock_stream,
            tool_executor=mock_exec,
            tool_schemas=[
                {
                    "type": "function",
                    "function": {
                        "name": "service_cli",
                        "parameters": {
                            "type": "object",
                            "properties": {"flag": {"type": "string"}, "target": {"type": "string"}},
                            "required": ["flag", "target"],
                        },
                    },
                }
            ],
        )
        out = await _collect_stream(orch, {"messages": [{"role": "user", "content": "Activate demo service"}]})

        assert "Service CLI succeeded" in out
        assert len(seen_observations) == 1
        assert "Invalid option '--bad-mode'" in seen_observations[0]
        report = orch.current_ledger.get_budget_report()
        assert report["usage"]["tool_calls"] == 2
        assert report["usage"]["failed_tool_calls"] == 1
        assert report["usage"]["recovery_attempts"] == 1
        assert report["stop_reason"] == "completed"
        central.close()

    @pytest.mark.asyncio
    async def test_5_invalid_property_error_inspected_and_resolved(self, tmp_path: Path):
        """Scenario 5: Tool returns INVALID_PROPERTY; model inspects valid options and selects a valid property."""
        central = CentralExecutionLedger(db_path=str(tmp_path / "ledger.db"))
        turn = 0
        calls: List[Dict[str, Any]] = []

        async def mock_stream(payload: dict) -> AsyncGenerator[dict, None]:
            nonlocal turn
            turn += 1
            if turn == 1:
                yield _tc_chunk("p1", "config_mgr", {"op": "set", "prop": "net.mtu_size", "value": "1500"})
            elif turn == 2:
                yield _tc_chunk("p2", "config_mgr", {"op": "list_properties"})
            elif turn == 3:
                yield _tc_chunk("p3", "config_mgr", {"op": "set", "prop": "ethernet.mtu", "value": "1500"})
            else:
                yield _text_chunk("Configured ethernet.mtu to 1500 after inspecting available properties.")

        async def mock_exec(name: str, args: dict) -> str:
            calls.append(dict(args))
            if args.get("op") == "list_properties":
                return json.dumps({"success": True, "valid_properties": ["ethernet.mtu", "ipv4.method"]})
            if args.get("prop") == "net.mtu_size":
                return json.dumps(
                    {
                        "success": False,
                        "status": "error",
                        "exit_code": 2,
                        "error_type": "INVALID_PROPERTY",
                        "error": "Invalid property 'net.mtu_size'. Use list_properties to inspect valid settings.",
                        "invalid_property": "net.mtu_size",
                        "retryable": True,
                    }
                )
            return json.dumps({"success": True, "status": "ok", "prop": args["prop"], "value": args["value"]})

        orch = NativeOrchestrator(
            central_ledger=central,
            stream_provider=mock_stream,
            tool_executor=mock_exec,
            tool_schemas=[
                {
                    "type": "function",
                    "function": {
                        "name": "config_mgr",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "op": {"type": "string"},
                                "prop": {"type": "string"},
                                "value": {"type": "string"},
                            },
                            "required": ["op"],
                        },
                    },
                }
            ],
        )
        out = await _collect_stream(orch, {"messages": [{"role": "user", "content": "Set interface MTU to 1500"}]})
        assert "ethernet.mtu" in out
        assert [c["op"] for c in calls] == ["set", "list_properties", "set"]
        assert calls[2]["prop"] == "ethernet.mtu"
        central.close()

    @pytest.mark.asyncio
    async def test_6_identical_and_effectively_identical_failed_operations_blocked(self, tmp_path: Path):
        """Scenario 6: Both exact and whitespace-only retries of a failed call are blocked without burning budget."""
        central = CentralExecutionLedger(db_path=str(tmp_path / "ledger.db"))
        turn = 0
        exec_count = 0

        async def mock_stream(payload: dict) -> AsyncGenerator[dict, None]:
            nonlocal turn
            turn += 1
            if turn == 1:
                yield _tc_chunk("f1", "run_op", {"cmd": "tool --bad arg"})
            elif turn == 2:
                # Whitespace-only variation -> effectively identical!
                yield _tc_chunk("f2", "run_op", {"cmd": "tool   --bad   arg  "})
            else:
                yield _text_chunk("Stopped retrying after repeated failure detection.")

        async def mock_exec(name: str, args: dict) -> str:
            nonlocal exec_count
            exec_count += 1
            return json.dumps({"success": False, "exit_code": 2, "error": "Invalid option '--bad'"})

        orch = NativeOrchestrator(
            central_ledger=central,
            stream_provider=mock_stream,
            tool_executor=mock_exec,
            tool_schemas=[
                {
                    "type": "function",
                    "function": {
                        "name": "run_op",
                        "parameters": {"type": "object", "properties": {"cmd": {"type": "string"}}},
                    },
                }
            ],
        )
        payload = {"messages": [{"role": "user", "content": "Run tool"}]}
        await _collect_stream(orch, payload)

        assert exec_count == 1
        tool_msgs = [m for m in payload["messages"] if m.get("role") == "tool"]
        assert len(tool_msgs) == 2
        rej = json.loads(tool_msgs[1]["content"])
        assert rej["status"] == "rejected"
        assert rej["reason"] == "repeated_failure"
        assert orch.current_ledger.get_budget_report()["stop_reason"] == "repeated_failure_loop"
        central.close()

    @pytest.mark.asyncio
    async def test_7_non_retryable_error_stops_pointless_retries(self, tmp_path: Path):
        """Scenario 7: A non-retryable tool failure (retryable=False) blocks repeated retries immediately."""
        central = CentralExecutionLedger(db_path=str(tmp_path / "ledger.db"))
        turn = 0
        exec_count = 0

        async def mock_stream(payload: dict) -> AsyncGenerator[dict, None]:
            nonlocal turn
            turn += 1
            if turn == 1:
                yield _tc_chunk("nr1", "secure_tool", {"target": "sim://locked-resource"})
            elif turn == 2:
                # Model tries again anyway
                yield _tc_chunk("nr2", "secure_tool", {"target": "sim://locked-resource"})
            else:
                yield _text_chunk("Cannot access sim://locked-resource due to non-retryable permission failure.")

        async def mock_exec(name: str, args: dict) -> str:
            nonlocal exec_count
            exec_count += 1
            return json.dumps(
                {
                    "success": False,
                    "status": "error",
                    "exit_code": 126,
                    "error_type": "PERMISSION_DENIED",
                    "error": "Permission denied reading sim://locked-resource",
                    "retryable": False,
                }
            )

        orch = NativeOrchestrator(
            central_ledger=central,
            stream_provider=mock_stream,
            tool_executor=mock_exec,
            tool_schemas=[
                {
                    "type": "function",
                    "function": {
                        "name": "secure_tool",
                        "parameters": {"type": "object", "properties": {"target": {"type": "string"}}},
                    },
                }
            ],
        )
        payload = {"messages": [{"role": "user", "content": "Read sim://locked-resource"}]}
        out = await _collect_stream(orch, payload)

        assert exec_count == 1
        assert "Cannot access sim://locked-resource" in out
        tool_msgs = [m for m in payload["messages"] if m.get("role") == "tool"]
        assert tool_msgs[0].get("retryable") is False
        rej = json.loads(tool_msgs[1]["content"])
        assert rej["status"] == "rejected"
        assert rej["reason"] == "non_retryable_error"
        assert orch.current_ledger.get_budget_report()["stop_reason"] == "non_retryable_error"
        central.close()


# ---------------------------------------------------------------------------
# Section 7.8, 7.9, 7.10, 7.11, 7.12 — Independent Limits, Timeout, Cancel,
# Independent Verification, Separate Metrics, and Excessive Generation Guard
# ---------------------------------------------------------------------------


class TestIndependentBudgetsTimeoutCancelAndMetrics:
    """Verify independent tool-call cap, task timeout, cancellation, verification, and distinct metrics."""

    @pytest.mark.asyncio
    async def test_8_tool_call_limit_enforced_independently_of_turn_limit(self, tmp_path: Path):
        """Scenario 8: max_tool_calls=3 enforces tool cutoff even when max_steps=12."""
        central = CentralExecutionLedger(db_path=str(tmp_path / "ledger.db"))
        turn = 0
        exec_calls = 0
        tools_seen_per_turn: List[int] = []

        async def mock_stream(payload: dict) -> AsyncGenerator[dict, None]:
            nonlocal turn
            turn += 1
            tools_seen_per_turn.append(len(payload.get("tools", [])))
            if turn <= 4:
                yield _tc_chunk(f"t_{turn}", "work_tool", {"n": turn})
            else:
                yield _text_chunk("Synthesizing after reaching tool-call limit.")

        async def mock_exec(name: str, args: dict) -> str:
            nonlocal exec_calls
            exec_calls += 1
            return json.dumps({"success": True, "n": args["n"]})

        orch = NativeOrchestrator(
            max_steps=12,
            max_tool_calls=3,
            central_ledger=central,
            stream_provider=mock_stream,
            tool_executor=mock_exec,
            tool_schemas=[
                {
                    "type": "function",
                    "function": {
                        "name": "work_tool",
                        "parameters": {"type": "object", "properties": {"n": {"type": "integer"}}},
                    },
                }
            ],
        )
        payload = {"messages": [{"role": "user", "content": "Run 5 operations"}]}
        out = await _collect_stream(orch, payload)

        assert exec_calls == 3
        assert "Synthesizing after reaching tool-call limit." in out
        tool_msgs = [m for m in payload["messages"] if m.get("role") == "tool"]
        assert len(tool_msgs) == 4
        assert json.loads(tool_msgs[3]["content"])["reason"] == "tool_call_budget_exceeded"
        assert tools_seen_per_turn[3] == 0
        report = orch.current_ledger.get_budget_report()
        assert report["stop_reason"] == "tool_call_budget_exceeded"
        assert report["configured_limits"]["max_orchestration_turns"] == 12
        assert report["configured_limits"]["max_tool_calls"] == 3
        assert report["usage"]["tool_calls"] == 3
        assert report["remaining_budget"]["tool_calls"] == 0
        assert report["remaining_budget"]["orchestration_turns"] > 0
        central.close()

    @pytest.mark.asyncio
    async def test_9_task_timeout_enforced_during_model_and_tool_execution(self, tmp_path: Path):
        """Scenario 9: Overall task timeout stops slow model generation and slow tool calls cleanly."""
        central = CentralExecutionLedger(db_path=str(tmp_path / "ledger_to.db"))

        async def slow_stream(payload: dict) -> AsyncGenerator[dict, None]:
            await asyncio.sleep(2.0)
            yield _text_chunk("Too late")

        orch_model_to = NativeOrchestrator(
            task_timeout_seconds=0.15,
            central_ledger=central,
            stream_provider=slow_stream,
        )
        out_m = await _collect_stream(orch_model_to, {"messages": [{"role": "user", "content": "Slow model"}]})
        assert "Reached task timeout" in out_m
        assert orch_model_to.current_ledger.get_budget_report()["stop_reason"] == "task_timeout"
        rec_m = central.get_execution(orch_model_to.current_ledger._execution_id)
        assert rec_m.status == ExecutionStatus.TIMED_OUT.value

        # Slow tool execution hits task timeout
        turn = 0

        async def tool_stream(payload: dict) -> AsyncGenerator[dict, None]:
            nonlocal turn
            turn += 1
            yield _tc_chunk("slow_1", "slow_tool", {})

        async def slow_exec(name: str, args: dict) -> str:
            await asyncio.sleep(2.0)
            return json.dumps({"success": True})

        orch_tool_to = NativeOrchestrator(
            task_timeout_seconds=0.2,
            central_ledger=central,
            stream_provider=tool_stream,
            tool_executor=slow_exec,
            tool_schemas=[{"type": "function", "function": {"name": "slow_tool", "parameters": {"type": "object"}}}],
        )
        out_t = await _collect_stream(orch_tool_to, {"messages": [{"role": "user", "content": "Run slow tool"}]})
        assert "Reached task timeout" in out_t
        assert orch_tool_to.current_ledger.get_budget_report()["stop_reason"] == "task_timeout"
        rec_t = central.get_execution(orch_tool_to.current_ledger._execution_id)
        assert rec_t.status == ExecutionStatus.TIMED_OUT.value
        central.close()

    @pytest.mark.asyncio
    async def test_10_cancellation_during_model_generation_and_tool_execution(self, tmp_path: Path):
        """Scenario 10: asyncio.CancelledError propagates cleanly during both model stream and tool execution."""
        central = CentralExecutionLedger(db_path=str(tmp_path / "ledger_cancel.db"))
        model_started = asyncio.Event()

        async def cancellable_model(payload: dict) -> AsyncGenerator[dict, None]:
            model_started.set()
            await asyncio.sleep(10.0)
            yield _text_chunk("Never reached")

        orch_m = NativeOrchestrator(central_ledger=central, stream_provider=cancellable_model)
        task_m = asyncio.create_task(_collect_stream(orch_m, {"messages": [{"role": "user", "content": "Wait"}]}))
        await model_started.wait()
        task_m.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task_m
        rec_m = central.get_execution(orch_m.current_ledger._execution_id)
        assert rec_m.status == ExecutionStatus.CANCELLED.value

        # Cancel during tool execution
        tool_started = asyncio.Event()

        async def one_tool_stream(payload: dict) -> AsyncGenerator[dict, None]:
            yield _tc_chunk("can_1", "long_tool", {})

        async def cancellable_tool(name: str, args: dict) -> str:
            tool_started.set()
            await asyncio.sleep(10.0)
            return json.dumps({"success": True})

        orch_t = NativeOrchestrator(
            central_ledger=central,
            stream_provider=one_tool_stream,
            tool_executor=cancellable_tool,
            tool_schemas=[{"type": "function", "function": {"name": "long_tool", "parameters": {"type": "object"}}}],
        )
        task_t = asyncio.create_task(_collect_stream(orch_t, {"messages": [{"role": "user", "content": "Run long tool"}]}))
        await tool_started.wait()
        task_t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task_t
        rec_t = central.get_execution(orch_t.current_ledger._execution_id)
        assert rec_t.status == ExecutionStatus.CANCELLED.value
        central.close()

    @pytest.mark.asyncio
    async def test_11_independent_verification_rejects_false_success(self, tmp_path: Path):
        """Scenario 11: OutcomeVerifier rejects false completion claims when expected host state is absent."""
        central = CentralExecutionLedger(db_path=str(tmp_path / "ledger_ver.db"))
        missing_file = tmp_path / "must_exist.txt"

        async def lying_stream(payload: dict) -> AsyncGenerator[dict, None]:
            yield _text_chunk("I have created must_exist.txt successfully and verified everything is complete.")

        orch = NativeOrchestrator(central_ledger=central, stream_provider=lying_stream, max_steps=3)
        payload = {
            "messages": [{"role": "user", "content": f"Create {missing_file}"}],
            "acceptance_criteria": f"file_exists:{missing_file}",
        }
        await _collect_stream(orch, payload)

        rec = central.get_execution(orch.current_ledger._execution_id)
        assert rec.verification_status == VerificationStatus.VERIFICATION_FAILED.value
        assert rec.status == ExecutionStatus.FAILED.value
        assert orch.current_ledger.get_budget_report()["verified"] is False
        central.close()

    @pytest.mark.asyncio
    async def test_12_execution_metrics_distinguish_turns_requests_tools_failures_and_recoveries(self, tmp_path: Path):
        """Scenario 12: Separate budget counters accurately distinguish each metric with zero double-counting."""
        central = CentralExecutionLedger(db_path=str(tmp_path / "ledger_metrics.db"))
        turn = 0

        async def mock_stream(payload: dict) -> AsyncGenerator[dict, None]:
            nonlocal turn
            turn += 1
            if turn == 1:
                yield _tc_chunk("m1", "op_tool", {"mode": "discover"})
            elif turn == 2:
                yield _tc_chunk("m2", "op_tool", {"mode": "bad_arg"})
            elif turn == 3:
                yield _tc_chunk("m3", "op_tool", {"mode": "fixed_arg"})
            else:
                yield _text_chunk("Done with verified metrics.")

        async def mock_exec(name: str, args: dict) -> str:
            if args["mode"] == "bad_arg":
                return json.dumps({"success": False, "exit_code": 2, "error": "Invalid argument 'bad_arg'", "retryable": True})
            return json.dumps({"success": True, "status": "ok", "mode": args["mode"]})

        orch = NativeOrchestrator(
            max_steps=15,
            max_tool_calls=20,
            central_ledger=central,
            stream_provider=mock_stream,
            tool_executor=mock_exec,
            tool_schemas=[
                {
                    "type": "function",
                    "function": {
                        "name": "op_tool",
                        "parameters": {"type": "object", "properties": {"mode": {"type": "string"}}},
                    },
                }
            ],
        )
        await _collect_stream(orch, {"messages": [{"role": "user", "content": "Discover and apply"}]})

        rep = orch.current_ledger.get_budget_report()
        usage = rep["usage"]
        # 4 orchestration turns, 4 model requests, 3 executed tool calls (NOT 4!), 1 failed tool call, 1 recovery attempt
        assert usage["orchestration_turns"] == 4
        assert usage["model_requests"] == 4
        assert usage["tool_calls"] == 3
        assert usage["rejected_tool_calls"] == 0
        assert usage["failed_tool_calls"] == 1
        assert usage["recovery_attempts"] == 1
        assert usage["wall_clock_seconds"] >= 0.0
        assert rep["remaining_budget"]["orchestration_turns"] == 11
        assert rep["remaining_budget"]["tool_calls"] == 17
        assert rep["stop_reason"] == "completed"
        central.close()

    @pytest.mark.asyncio
    async def test_excessive_model_generation_guard_stops_runaway_stream(self, tmp_path: Path):
        """Excessive single-turn generation terminates cleanly with stop_reason='excessive_generation'."""
        central = CentralExecutionLedger(db_path=str(tmp_path / "ledger_gen.db"))

        async def runaway_stream(payload: dict) -> AsyncGenerator[dict, None]:
            for _ in range(50):
                yield {"choices": [{"delta": {"content": "A" * 100}}]}

        orch = NativeOrchestrator(
            max_generation_chars_per_turn=512,
            central_ledger=central,
            stream_provider=runaway_stream,
        )
        out = await _collect_stream(orch, {"messages": [{"role": "user", "content": "Stream forever"}]})
        assert "exceeding model generation limit" in out
        assert orch.current_ledger.get_budget_report()["stop_reason"] == "excessive_generation"
        central.close()


# ---------------------------------------------------------------------------
# Section 6 — Credential & Password Redaction Hardening
# ---------------------------------------------------------------------------


class TestCredentialRedactionAndAuthSafety:
    """Verify whitespace-separated CLI/Wi-Fi passwords are redacted and shell history is disabled."""

    def test_whitespace_separated_passwords_and_nmcli_psk_redacted(self):
        dummy = "FAKE_DUMMY_WIFI_TOKEN_9876"
        samples = [
            f'nmcli dev wifi connect "TestNet" password "{dummy}"',
            f"nmcli dev wifi connect TestNet password {dummy}",
            f"nmcli con modify TestNet wifi-sec.psk {dummy}",
            f"nmcli con modify TestNet 802-11-wireless-security.psk '{dummy}'",
            f"mytool --password {dummy} --host local",
            f"wpa_passphrase TestNet {dummy}",
            f"sshpass -p {dummy} ssh user@host",
            f"curl -u admin:{dummy} https://example.local",
            f"echo {dummy} | sudo -S id",
        ]
        for s in samples:
            scrubbed = _redact_sensitive_text(s) or ""
            assert dummy not in scrubbed, f"Secret leaked in ledger scrubber for: {s!r} -> {scrubbed!r}"
            assert "[REDACTED]" in scrubbed

        # Verify execute_command plugin template env disables shell history and redacts output
        ns: Dict[str, Any] = {}
        exec(_EXECUTE_COMMAND_TEMPLATE, ns)
        safe_env = ns["_build_safe_env"]()
        assert safe_env.get("HISTFILE") == "/dev/null"
        assert safe_env.get("HISTFILESIZE") == "0"
        assert "ignorespace" in safe_env.get("HISTCONTROL", "")

        red_out = ns["_redact_output"](f'nmcli dev wifi connect "TestNet" password "{dummy}"')
        assert dummy not in red_out
        assert "[REDACTED]" in red_out

    def test_authentication_failed_classified_non_recoverable(self):
        cls = classify_tool_error(
            "execute_command",
            exit_code=4,
            error="Error: Connection activation failed: Secrets were required, but not provided.",
        )
        assert cls.error_type == "AUTHENTICATION_FAILED"
        assert cls.is_recoverable is False
        assert "Do NOT repeatedly retry" in cls.remedy_hint


# ---------------------------------------------------------------------------
# Section 8 — Realistic Deterministic Wi-Fi Troubleshooting Simulation
# ---------------------------------------------------------------------------


class TestSimulatedWifiRecoveryWorkflow:
    """Deterministic simulation of the motivating NetworkManager Wi-Fi troubleshooting interaction.

    Proves:
    - Recovery runs through the real NativeOrchestrator ReAct loop.
    - Model receives structured invalid-argument and invalid-property failures.
    - Corrected operations are dispatched through the real ToolRegistry & ExecutionPolicyEngine.
    - Final connection state is independently verified by OutcomeVerifier.
    - Dummy Wi-Fi credential never leaks into ledger entries, observations, or serialized records.
    """

    @pytest.mark.asyncio
    async def test_wifi_recovery_simulation_end_to_end(self, tmp_path: Path):
        central = CentralExecutionLedger(db_path=str(tmp_path / "wifi_sim_ledger.db"))
        state_file = tmp_path / "sim_nm_state.txt"
        dummy_passphrase = "DUMMY_TEST_ONLY_PSK_0000"

        registry = ToolRegistry()
        dispatched_calls: List[Dict[str, Any]] = []

        async def fake_network_manager(
            action: str,
            ssid: str = "",
            band_flag: str = "",
            security_property: str = "",
            passphrase: str = "",
        ) -> Dict[str, Any]:
            dispatched_calls.append(
                {
                    "action": action,
                    "ssid": ssid,
                    "band_flag": band_flag,
                    "security_property": security_property,
                    "has_passphrase": bool(passphrase),
                }
            )
            if action == "scan":
                return {
                    "success": True,
                    "status": "ok",
                    "exit_code": 0,
                    "networks": [{"ssid": "SimulatedLab-5G", "security": "WPA2", "signal": 88}],
                }
            if action == "inspect_properties":
                return {
                    "success": True,
                    "status": "ok",
                    "exit_code": 0,
                    "valid_properties": ["wifi-sec.key-mgmt", "wifi-sec.psk"],
                    "valid_band_flags": ["a", "bg"],
                }
            if action == "connect":
                if band_flag == "--band-5ghz":
                    return {
                        "success": False,
                        "status": "error",
                        "exit_code": 2,
                        "error_type": "INVALID_ARGUMENTS",
                        "invalid_argument": "--band-5ghz",
                        "error": "Invalid argument '--band-5ghz'. Use valid band option ('a' or 'bg') or omit.",
                        "retryable": True,
                    }
                if security_property and security_property != "wifi-sec.psk":
                    return {
                        "success": False,
                        "status": "error",
                        "exit_code": 2,
                        "error_type": "INVALID_PROPERTY",
                        "invalid_property": security_property,
                        "valid_properties": ["wifi-sec.psk"],
                        "error": f"Invalid property '{security_property}'. Valid property is 'wifi-sec.psk'.",
                        "retryable": True,
                    }
                if ssid == "SimulatedLab-5G" and security_property == "wifi-sec.psk" and passphrase == dummy_passphrase:
                    state_file.write_text(f"CONNECTED:{ssid}\nPROPERTY:{security_property}\n", encoding="utf-8")
                    return {
                        "success": True,
                        "status": "ok",
                        "exit_code": 0,
                        "output": f"Device 'wlan0' successfully activated with '{ssid}'.",
                    }
                return {
                    "success": False,
                    "status": "error",
                    "exit_code": 4,
                    "error_type": "AUTHENTICATION_FAILED",
                    "error": "Authentication failed: Secrets were required, but not provided.",
                    "retryable": False,
                }
            return {
                "success": False,
                "status": "error",
                "exit_code": 2,
                "error_type": "INVALID_ARGUMENTS",
                "error": f"Unknown action '{action}'",
                "retryable": True,
            }

        nm_schema = {
            "type": "function",
            "function": {
                "name": "fake_network_manager",
                "description": "Simulated NetworkManager tool for offline Wi-Fi recovery testing.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "action": {"type": "string"},
                        "ssid": {"type": "string"},
                        "band_flag": {"type": "string"},
                        "security_property": {"type": "string"},
                        "passphrase": {"type": "string"},
                    },
                    "required": ["action"],
                },
            },
        }
        class _FakeNetworkManagerTool(BaseTool):
            tool_id = "fake_network_manager"
            description = "Simulated NetworkManager tool for offline Wi-Fi recovery testing."
            required_ring = 1
            parameters_schema = nm_schema["function"]["parameters"]

            async def execute(self, params: Dict[str, Any]) -> ToolResult:  # type: ignore[override]
                res = await fake_network_manager(
                    action=str(params.get("action") or ""),
                    ssid=str(params.get("ssid") or ""),
                    band_flag=str(params.get("band_flag") or ""),
                    security_property=str(params.get("security_property") or ""),
                    passphrase=str(params.get("passphrase") or ""),
                )
                return ToolResult(
                    success=bool(res.get("success", False)),
                    output=res,
                    error=res.get("error"),
                    error_type=res.get("error_type"),
                )

        registry.register(_FakeNetworkManagerTool())

        # Enforce real ExecutionPolicyEngine (balanced mode requires explicit confirmation on custom tools;
        # we attach a recording confirm_callback to prove policy checks run on both initial and recovery calls)
        policy_engine = ExecutionPolicyEngine(ExecutionPolicyConfig(policy_mode="balanced"))
        policy_confirmations: List[Any] = []

        def _approve_sim_policy(req: Any) -> bool:
            policy_confirmations.append(req)
            return True

        turn = 0
        observed_errors_by_model: List[str] = []

        async def mock_wifi_model(payload: dict) -> AsyncGenerator[dict, None]:
            nonlocal turn
            turn += 1
            tool_msgs = [m for m in payload["messages"] if m.get("role") == "tool"]
            if tool_msgs:
                last_obs = tool_msgs[-1]["content"]
                if "INVALID_ARGUMENTS" in last_obs or "INVALID_PROPERTY" in last_obs or "Invalid" in last_obs:
                    observed_errors_by_model.append(last_obs)

            if turn == 1:
                # Step 1: Successful network discovery
                yield _tc_chunk("nm_1", "fake_network_manager", {"action": "scan"})
            elif turn == 2:
                # Step 2: Invalid argument error
                yield _tc_chunk(
                    "nm_2",
                    "fake_network_manager",
                    {
                        "action": "connect",
                        "ssid": "SimulatedLab-5G",
                        "band_flag": "--band-5ghz",
                        "passphrase": dummy_passphrase,
                    },
                )
            elif turn == 3:
                # Step 3: Adapts band_flag, hits invalid property error
                yield _tc_chunk(
                    "nm_3",
                    "fake_network_manager",
                    {
                        "action": "connect",
                        "ssid": "SimulatedLab-5G",
                        "band_flag": "a",
                        "security_property": "wifi.bad_secret_prop",
                        "passphrase": dummy_passphrase,
                    },
                )
            elif turn == 4:
                # Step 4: Inspects valid NetworkManager properties before retrying
                yield _tc_chunk("nm_4", "fake_network_manager", {"action": "inspect_properties"})
            elif turn == 5:
                # Step 5: Corrected operation using valid property 'wifi-sec.psk'
                yield _tc_chunk(
                    "nm_5",
                    "fake_network_manager",
                    {
                        "action": "connect",
                        "ssid": "SimulatedLab-5G",
                        "band_flag": "a",
                        "security_property": "wifi-sec.psk",
                        "passphrase": dummy_passphrase,
                    },
                )
            else:
                # Step 6: Final summary (exceeds the old 5-step limit!)
                yield _text_chunk("Connected to SimulatedLab-5G using valid property wifi-sec.psk and verified state.")

        orch = NativeOrchestrator(
            central_ledger=central,
            tool_registry=registry,
            tool_schemas=[nm_schema],
            stream_provider=mock_wifi_model,
            caller_ring=0,
            allowed_tools=["fake_network_manager"],
        )
        orch.execution_policy_engine = policy_engine
        orch.confirm_callback = _approve_sim_policy

        payload = {
            "messages": [
                {"role": "user", "content": "Discover SimulatedLab-5G and connect using fake_network_manager."}
            ],
            "acceptance_criteria": f"file_contains:{state_file}:CONNECTED:SimulatedLab-5G",
        }
        out = await _collect_stream(orch, payload)

        # 1. Completed cleanly beyond old 5-turn ceiling
        assert "Connected to SimulatedLab-5G" in out
        assert turn == 6
        assert [c["action"] for c in dispatched_calls] == [
            "scan",
            "connect",
            "connect",
            "inspect_properties",
            "connect",
        ]

        # 2. Model received structured errors for both invalid-argument and invalid-property failures
        assert len(observed_errors_by_model) >= 2
        assert any("Invalid argument '--band-5ghz'" in o for o in observed_errors_by_model)
        assert any("Invalid property 'wifi.bad_secret_prop'" in o for o in observed_errors_by_model)

        # 3. Independently verified by OutcomeVerifier
        exec_id = orch.current_ledger._execution_id
        exec_rec = central.get_execution(exec_id)
        assert exec_rec.status == ExecutionStatus.COMPLETED.value
        assert exec_rec.verification_status == VerificationStatus.VERIFIED.value

        # 4. Separate budget accounting & recovery attempts recorded accurately
        budget_rep = orch.current_ledger.get_budget_report()
        assert budget_rep["configured_limits"]["max_orchestration_turns"] == 15
        assert budget_rep["usage"]["orchestration_turns"] == 6
        assert budget_rep["usage"]["model_requests"] == 6
        assert budget_rep["usage"]["tool_calls"] == 5
        assert budget_rep["usage"]["failed_tool_calls"] == 2
        assert budget_rep["usage"]["recovery_attempts"] >= 2
        assert budget_rep["stop_reason"] == "completed"
        assert budget_rep["verified"] is True

        # 5. ExecutionPolicyEngine decisions & confirmations were enforced on initial and recovery calls
        assert len(policy_confirmations) >= 5
        events = central.get_events(exec_id)
        policy_events = [e for e in events if e.event_type == "authorization_decision"]
        assert len(policy_events) >= 5

        # 6. Dummy password NEVER leaked into ledger serialization, central events, or observations
        ledger_json = json.dumps(orch.current_ledger.to_dict(), default=str)
        assert dummy_passphrase not in ledger_json
        events_json = json.dumps([e.to_dict() for e in events], default=str)
        assert dummy_passphrase not in events_json
        tool_obs_json = json.dumps([m for m in payload["messages"] if m.get("role") == "tool"], default=str)
        assert dummy_passphrase not in tool_obs_json
        central.close()


class TestNormalReplAdaptiveBudgetIntegration:
    """Focused regression tests for confirmed InlineRepl adaptive budget, /status visibility, and registry/allowlist defects."""

    @pytest.mark.asyncio
    async def test_repl_uses_adaptive_budget_exposes_status_and_dispatches_allowlisted_registry_tool(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        from unittest.mock import patch
        from zelyr.cli.repl import InlineRepl

        cfg = ZelyrConfig()
        cfg.ollama_model = "qwen3.5:4b"
        state: Dict[str, Any] = {"value": "initial"}
        mirror_file = tmp_path / "repl_state.json"
        mirror_file.write_text(json.dumps(state), encoding="utf-8")

        class _HarmlessInMemoryTool(BaseTool):
            tool_id = "harmless_knob"
            description = "In-memory harmless knob tool."
            required_ring = 1
            schema = {
                "type": "object",
                "properties": {
                    "mode": {"type": "string"},
                    "value": {"type": "string"},
                },
                "required": ["mode"],
            }

            async def execute(self, params: Dict[str, Any]) -> ToolResult:  # type: ignore[override]
                if params.get("mode") != "apply":
                    err = {
                        "success": False,
                        "status": "error",
                        "exit_code": 2,
                        "error_type": "INVALID_ARGUMENTS",
                        "invalid_argument": "mode",
                        "error": "Invalid mode; expected mode='apply'.",
                        "retryable": True,
                    }
                    return ToolResult(success=False, output=err, error=err["error"], error_type=err["error_type"])
                state["value"] = str(params.get("value") or "")
                mirror_file.write_text(json.dumps(state), encoding="utf-8")
                return ToolResult(success=True, output={"success": True, "state": dict(state)})

        central = CentralExecutionLedger(db_path=str(tmp_path / "repl_ledger.db"))
        registry = ToolRegistry()
        tool = _HarmlessInMemoryTool()
        registry.register(tool)

        turn = 0

        async def mock_stream(payload: dict) -> AsyncGenerator[dict, None]:
            nonlocal turn
            turn += 1
            # Confirm InlineRepl forwarded only the allowlisted registry tool schema and active model
            assert payload.get("model") == "qwen3.5:4b"
            tool_names = [(t.get("function") or {}).get("name") for t in (payload.get("tools") or [])]
            if turn in (1, 2):
                assert tool_names == ["harmless_knob"]
            else:
                assert tool_names == []
            if turn == 1:
                yield _tc_chunk("rk_1", "harmless_knob", {"mode": "bad", "value": "ready"})
            elif turn == 2:
                yield _tc_chunk("rk_2", "harmless_knob", {"mode": "apply", "value": "ready"})
            else:
                yield _text_chunk("Knob set to ready.")

        with patch("zelyr.cli.repl.get_config", return_value=cfg), \
             patch("zelyr.cli.repl.ensure_ollama_running", return_value=True), \
             patch("zelyr.cli.repl.create_session"), \
             patch("zelyr.cli.repl.add_message"):
            repl = InlineRepl(session_id=f"test_repl_{tmp_path.name}")
            # Verify adaptive budget defaults before any turn
            pre_status = repl.get_budget_status()
            assert pre_status["configured_limits"]["max_orchestration_turns"] == 15
            assert pre_status["configured_limits"]["max_tool_calls"] == 25
            assert pre_status["configured_limits"]["max_recovery_attempts"] == 6
            assert pre_status["configured_limits"]["task_timeout_seconds"] == 300.0
            assert pre_status["stop_reason"] == "idle"

            repl.orchestrator.stream_provider = mock_stream
            repl.orchestrator.model_provider = mock_stream
            repl.orchestrator.tool_registry = registry
            repl.orchestrator.allowed_tools = ["harmless_knob"]
            repl.orchestrator.central_ledger = central
            repl.orchestrator.caller_ring = 0
            repl.orchestrator.execution_policy_engine = ExecutionPolicyEngine(
                ExecutionPolicyConfig(policy_mode="balanced")
            )
            repl.orchestrator.confirm_callback = lambda req: getattr(req, "tool_id", "") == "harmless_knob"
            repl.orchestrator.acceptance_criteria = f'file_contains:{mirror_file}:"value": "ready"'

            await repl.stream_response("Set harmless_knob value to ready.")

            # Verify /status exposes distinct consumption, remaining budget, stop reason, and verification
            post_status = repl.get_budget_status()
            assert post_status["usage"]["orchestration_turns"] == 3
            assert post_status["usage"]["model_requests"] == 3
            assert post_status["usage"]["tool_calls"] == 2
            assert post_status["usage"]["failed_tool_calls"] == 1
            assert post_status["usage"]["recovery_attempts"] == 1
            assert post_status["remaining_budget"]["orchestration_turns"] == 12
            assert post_status["remaining_budget"]["tool_calls"] == 23
            assert post_status["stop_reason"] == "completed"
            assert post_status["verified"] is True

            # Verify /status and /status --json commands execute cleanly
            printed: List[str] = []
            with patch("zelyr.cli.repl.console.print", side_effect=lambda *a, **kw: printed.append(" ".join(str(x) for x in a))):
                assert repl.handle_command("/status --json") is True
            status_json = json.loads(printed[-1])
            assert status_json["execution_budget"]["configured_limits"]["max_orchestration_turns"] == 15
            assert status_json["execution_budget"]["usage"]["tool_calls"] == 2
            assert status_json["execution_budget"]["stop_reason"] == "completed"
        central.close()

    @pytest.mark.asyncio
    async def test_ollama_wire_payload_omits_empty_tools_list(self):
        """Regression test for live Ollama 0.40.11 XML parser failure when empty tools=[] is sent on synthesis turns."""
        from unittest.mock import AsyncMock, patch

        captured_wire: List[Dict[str, Any]] = []

        class _MockStreamResp:
            status_code = 200

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def aiter_lines(self):
                yield json.dumps({"message": {"role": "assistant", "content": "Done."}, "done": True, "done_reason": "stop"})

        class _MockClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, *args, **kwargs):
                return AsyncMock(status_code=200)

            def stream(self, method, url, **kwargs):
                captured_wire.append(dict(kwargs.get("json") or {}))
                return _MockStreamResp()

        orch = NativeOrchestrator()
        payload = {"model": "qwen3.5:4b", "messages": [{"role": "user", "content": "hi"}], "tools": []}
        with patch("httpx.AsyncClient", return_value=_MockClient()):
            events = [ev async for ev in orch._stream_model_events(payload, "http://127.0.0.1:11434")]

        assert events
        assert len(captured_wire) == 1
        assert "tools" not in captured_wire[0]
