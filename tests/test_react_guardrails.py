"""Test Suite: ReAct Protocol Conformance, Cycle Detection, and Subprocess Lifecycle Hardening.

Covers:
1. Wire payload conformance: rejected/blocked tool calls produce valid role: 'tool' envelopes
   with matching tool_call_id, name, and parsed status='rejected'.
2. Cycle detection Rule 1: immediately retrying an identical failed tool call is blocked.
3. Cycle detection Rule 2: 3rd identical invocation is blocked (call ceiling).
4. Cycle detection Rule 3: alternating loop (A -> B -> A -> B) with error outcomes is blocked.
5. Step ceiling enforcement: max_steps enforcement on actual tool executions, forcing a synthesis
   turn with tools=[] (tools disabled).
6. Subprocess lifecycle: execute_command with a process tree surviving timeout is fully reaped
   via process group termination without surviving active or zombie processes.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import uuid
import pytest

from zelyr.agents.native_orchestrator import NativeOrchestrator
from zelyr.core.plugins import execute_tool, load_plugins
from zelyr.engine.observation_framing import ObservationFramingEngine


def _parse_msg(content: str) -> dict:
    try:
        return json.loads(content)
    except Exception:
        return ObservationFramingEngine.parse_observation(content)


class TestWirePayloadConformance:
    """Verifies that rejected/blocked tool calls conform strictly to OpenAI / wire tool response schema."""

    @pytest.mark.asyncio
    async def test_rejected_tool_call_wire_schema(self):
        orch = NativeOrchestrator()
        orch.max_steps = 1

        call_count = 0

        async def mock_stream(payload: dict):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                yield {
                    "choices": [{
                        "delta": {
                            "tool_calls": [{
                                "id": "call_wire_step_1",
                                "type": "function",
                                "function": {"name": "test_echo", "arguments": json.dumps({"msg": "hello"})},
                            }]
                        }
                    }]
                }
            elif call_count == 2:
                # Step limit reached -> this call should be rejected
                yield {
                    "choices": [{
                        "delta": {
                            "tool_calls": [{
                                "id": "call_wire_step_2",
                                "type": "function",
                                "function": {"name": "test_echo", "arguments": json.dumps({"msg": "second"})},
                            }]
                        }
                    }]
                }
            else:
                yield {"choices": [{"delta": {"content": "Final answer without tools."}}]}

        async def mock_exec(name: str, **kwargs):
            return {"status": "ok", "msg": kwargs.get("msg")}

        payload = {"messages": [{"role": "user", "content": "Execute steps"}]}
        async for _ in orch.generate_stream(
            payload,
            stream_provider=mock_stream,
            tool_executor=mock_exec,
            tool_schemas=[{"type": "function", "function": {"name": "test_echo"}}],
        ):
            pass

        # Inspect messages for the rejected tool call envelope
        tool_messages = [m for m in payload["messages"] if m.get("role") == "tool"]
        assert len(tool_messages) >= 2

        rejected_msg = tool_messages[1]
        assert rejected_msg["role"] == "tool"
        assert rejected_msg["tool_call_id"] == "call_wire_step_2"
        assert rejected_msg["name"] == "test_echo"

        parsed_content = json.loads(rejected_msg["content"])
        assert parsed_content["tool"] == "test_echo"
        assert parsed_content["status"] == "rejected"
        assert parsed_content["reason"] == "step_limit_reached"
        assert "detail" in parsed_content


class TestCycleDetectionGuardrails:
    """Verifies turn-scoped cycle detection rules (Rule 1, Rule 2, Rule 3)."""

    @pytest.mark.asyncio
    async def test_rule_1_retry_after_error_blocked(self):
        """Immediately retrying an identical failed tool call is blocked."""
        orch = NativeOrchestrator()
        orch.max_steps = 5

        call_count = 0

        async def mock_stream(payload: dict):
            nonlocal call_count
            call_count += 1
            if call_count <= 2:
                yield {
                    "choices": [{
                        "delta": {
                            "tool_calls": [{
                                "id": f"call_retry_{call_count}",
                                "type": "function",
                                "function": {"name": "flaky_tool", "arguments": json.dumps({"param": "foo"})},
                            }]
                        }
                    }]
                }
            else:
                yield {"choices": [{"delta": {"content": "Handled failure."}}]}

        async def mock_exec(name: str, **kwargs):
            return "Error: destination unreachable"

        payload = {"messages": [{"role": "user", "content": "Try failing tool"}]}
        async for _ in orch.generate_stream(
            payload,
            stream_provider=mock_stream,
            tool_executor=mock_exec,
            tool_schemas=[{"type": "function", "function": {"name": "flaky_tool"}}],
        ):
            pass

        tool_messages = [m for m in payload["messages"] if m.get("role") == "tool"]
        assert len(tool_messages) == 2

        # First call was executed and returned error
        call_1_content = _parse_msg(tool_messages[0]["content"])
        assert call_1_content["status"] == "error"

        # Second call was blocked by cycle detection rule 1
        call_2_content = _parse_msg(tool_messages[1]["content"])
        assert call_2_content["status"] == "rejected"
        assert call_2_content["reason"] == "cycle_detected"
        assert "retry after immediate failure" in call_2_content["detail"]

    @pytest.mark.asyncio
    async def test_rule_2_identical_call_ceiling(self):
        """3rd identical invocation is blocked regardless of success status."""
        orch = NativeOrchestrator()
        orch.max_steps = 5

        call_count = 0

        async def mock_stream(payload: dict):
            nonlocal call_count
            call_count += 1
            if call_count <= 3:
                yield {
                    "choices": [{
                        "delta": {
                            "tool_calls": [{
                                "id": f"call_ceiling_{call_count}",
                                "type": "function",
                                "function": {"name": "repeat_tool", "arguments": json.dumps({"param": "bar"})},
                            }]
                        }
                    }]
                }
            else:
                yield {"choices": [{"delta": {"content": "Ceiling reached, summarizing."}}]}

        async def mock_exec(name: str, **kwargs):
            return {"status": "ok", "param": kwargs.get("param")}

        payload = {"messages": [{"role": "user", "content": "Repeat call"}]}
        async for _ in orch.generate_stream(
            payload,
            stream_provider=mock_stream,
            tool_executor=mock_exec,
            tool_schemas=[{"type": "function", "function": {"name": "repeat_tool"}}],
        ):
            pass

        tool_messages = [m for m in payload["messages"] if m.get("role") == "tool"]
        assert len(tool_messages) == 3

        call_1_content = _parse_msg(tool_messages[0]["content"])
        call_2_content = _parse_msg(tool_messages[1]["content"])
        call_3_content = _parse_msg(tool_messages[2]["content"])

        assert call_1_content["status"] == "success"
        assert call_2_content["status"] == "success"
        assert call_3_content["status"] == "rejected"
        assert call_3_content["reason"] == "cycle_detected"
        assert "ceiling reached" in call_3_content["detail"]

    @pytest.mark.asyncio
    async def test_rule_3_alternating_failure_loop_blocked(self):
        """Alternating failure cycle (A -> B -> A -> B) is blocked on second B."""
        orch = NativeOrchestrator()
        orch.max_steps = 6

        sequence = ["tool_a", "tool_b", "tool_a", "tool_b"]
        call_idx = 0

        async def mock_stream(payload: dict):
            nonlocal call_idx
            if call_idx < len(sequence):
                t_name = sequence[call_idx]
                call_idx += 1
                yield {
                    "choices": [{
                        "delta": {
                            "tool_calls": [{
                                "id": f"call_alt_{call_idx}",
                                "type": "function",
                                "function": {"name": t_name, "arguments": json.dumps({"mode": "test"})},
                            }]
                        }
                    }]
                }
            else:
                yield {"choices": [{"delta": {"content": "Cycle broken, synthesized."}}]}

        async def mock_exec(name: str, **kwargs):
            return "Error: temporary outage"

        payload = {"messages": [{"role": "user", "content": "Alternating test"}]}
        async for _ in orch.generate_stream(
            payload,
            stream_provider=mock_stream,
            tool_executor=mock_exec,
            tool_schemas=[
                {"type": "function", "function": {"name": "tool_a"}},
                {"type": "function", "function": {"name": "tool_b"}},
            ],
        ):
            pass

        tool_messages = [m for m in payload["messages"] if m.get("role") == "tool"]
        assert len(tool_messages) == 4

        # 1st A: error
        assert _parse_msg(tool_messages[0]["content"])["status"] == "error"
        # 1st B: error
        assert _parse_msg(tool_messages[1]["content"])["status"] == "error"
        # 2nd A: error
        assert _parse_msg(tool_messages[2]["content"])["status"] == "error"
        # 2nd B: rejected by Rule 3
        call_4_content = _parse_msg(tool_messages[3]["content"])
        assert call_4_content["status"] == "rejected"
        assert call_4_content["reason"] == "cycle_detected"
        assert "Alternating failure cycle detected" in call_4_content["detail"]

    @pytest.mark.asyncio
    async def test_rule_1_active_at_low_step_limits_max_steps_2(self):
        """Cycle detection Rule 1 triggers even when max_steps <= 3 (no eff_step_limit bypass)."""
        orch = NativeOrchestrator(max_steps=2, enable_cycle_detection=True)

        call_count = 0

        async def mock_stream(payload: dict):
            nonlocal call_count
            call_count += 1
            if call_count <= 2:
                yield {
                    "choices": [{
                        "delta": {
                            "tool_calls": [{
                                "id": f"call_low_{call_count}",
                                "type": "function",
                                "function": {"name": "failing_op", "arguments": json.dumps({"action": "retry"})},
                            }]
                        }
                    }]
                }
            else:
                yield {"choices": [{"delta": {"content": "Terminated cleanly."}}]}

        async def mock_exec(name: str, **kwargs):
            return "Error: low-level driver failure"

        payload = {"messages": [{"role": "user", "content": "Execute failing op"}]}
        async for _ in orch.generate_stream(
            payload,
            stream_provider=mock_stream,
            tool_executor=mock_exec,
            tool_schemas=[{"type": "function", "function": {"name": "failing_op"}}],
        ):
            pass

        tool_messages = [m for m in payload["messages"] if m.get("role") == "tool"]
        assert len(tool_messages) == 2

        # 1st call failed
        assert _parse_msg(tool_messages[0]["content"])["status"] == "error"
        # 2nd call was rejected by Rule 1 (cycle_detected), NOT deferred to step limit
        call_2_content = _parse_msg(tool_messages[1]["content"])
        assert call_2_content["status"] == "rejected"
        assert call_2_content["reason"] == "cycle_detected"
        assert "retry after immediate failure" in call_2_content["detail"]

    @pytest.mark.asyncio
    async def test_rule_2_active_at_max_steps_3(self):
        """Cycle detection Rule 2 (call ceiling) triggers on 3rd identical call with max_steps=3."""
        orch = NativeOrchestrator(max_steps=3, enable_cycle_detection=True)

        call_count = 0

        async def mock_stream(payload: dict):
            nonlocal call_count
            call_count += 1
            if call_count <= 3:
                yield {
                    "choices": [{
                        "delta": {
                            "tool_calls": [{
                                "id": f"call_ceiling3_{call_count}",
                                "type": "function",
                                "function": {"name": "read_state", "arguments": "{}"},
                            }]
                        }
                    }]
                }
            else:
                yield {"choices": [{"delta": {"content": "Summarizing."}}]}

        async def mock_exec(name: str, **kwargs):
            return {"status": "ok", "state": "idle"}

        payload = {"messages": [{"role": "user", "content": "Check idle state"}]}
        async for _ in orch.generate_stream(
            payload,
            stream_provider=mock_stream,
            tool_executor=mock_exec,
            tool_schemas=[{"type": "function", "function": {"name": "read_state"}}],
        ):
            pass

        tool_messages = [m for m in payload["messages"] if m.get("role") == "tool"]
        assert len(tool_messages) == 3

        # First 2 succeeded
        assert _parse_msg(tool_messages[0]["content"])["status"] == "success"
        assert _parse_msg(tool_messages[1]["content"])["status"] == "success"
        # 3rd was rejected by Rule 2 (ceiling reached)
        call_3_content = _parse_msg(tool_messages[2]["content"])
        assert call_3_content["status"] == "rejected"
        assert call_3_content["reason"] == "cycle_detected"
        assert "ceiling reached" in call_3_content["detail"]

    @pytest.mark.asyncio
    async def test_cycle_detection_fingerprint_matches_normalized_floats(self):
        """Cycle detection catches retry when arguments differ only by float formatting or key ordering."""
        orch = NativeOrchestrator(max_steps=5, enable_cycle_detection=True)

        call_count = 0

        async def mock_stream(payload: dict):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                # Call 1: {"count": 1.0, "label": "test"}
                yield {
                    "choices": [{
                        "delta": {
                            "tool_calls": [{
                                "id": "call_norm_1",
                                "type": "function",
                                "function": {"name": "norm_tool", "arguments": '{"count": 1.0, "label": "test"}'},
                            }]
                        }
                    }]
                }
            elif call_count == 2:
                # Call 2: {"label": "test", "count": 1} (reversed key order, integer 1 instead of 1.0)
                yield {
                    "choices": [{
                        "delta": {
                            "tool_calls": [{
                                "id": "call_norm_2",
                                "type": "function",
                                "function": {"name": "norm_tool", "arguments": {"label": "test", "count": 1}},
                            }]
                        }
                    }]
                }
            else:
                yield {"choices": [{"delta": {"content": "Normalized handled."}}]}

        async def mock_exec(name: str, **kwargs):
            return "Error: failed operation"

        payload = {"messages": [{"role": "user", "content": "Test normalization"}]}
        async for _ in orch.generate_stream(
            payload,
            stream_provider=mock_stream,
            tool_executor=mock_exec,
            tool_schemas=[{"type": "function", "function": {"name": "norm_tool"}}],
        ):
            pass

        tool_messages = [m for m in payload["messages"] if m.get("role") == "tool"]
        assert len(tool_messages) == 2

        assert _parse_msg(tool_messages[0]["content"])["status"] == "error"
        # Call 2 matched fingerprint despite 1.0 vs 1 and key reordering -> blocked by Rule 1
        call_2_content = _parse_msg(tool_messages[1]["content"])
        assert call_2_content["status"] == "rejected"
        assert call_2_content["reason"] == "cycle_detected"

    @pytest.mark.asyncio
    async def test_cycle_detection_disabled_allows_identical_retries(self):
        """When enable_cycle_detection=False, identical failing calls proceed until step limit."""
        orch = NativeOrchestrator(enable_cycle_detection=False)
        orch.max_steps = 3

        call_count = 0

        async def mock_stream(payload: dict):
            nonlocal call_count
            call_count += 1
            if call_count <= 4:
                yield {
                    "choices": [{
                        "delta": {
                            "tool_calls": [{
                                "id": f"call_bypass_{call_count}",
                                "type": "function",
                                "function": {"name": "raw_tool", "arguments": "{}"},
                            }]
                        }
                    }]
                }
            else:
                yield {"choices": [{"delta": {"content": "Done."}}]}

        executed_count = 0

        async def mock_exec(name: str, **kwargs):
            nonlocal executed_count
            executed_count += 1
            return "Error: simulated failure"

        payload = {"messages": [{"role": "user", "content": "Execute without cycle detection"}]}
        async for _ in orch.generate_stream(
            payload,
            stream_provider=mock_stream,
            tool_executor=mock_exec,
            tool_schemas=[{"type": "function", "function": {"name": "raw_tool"}}],
        ):
            pass

        # All 3 steps executed the tool despite identical failing retries
        assert executed_count == 3
        tool_messages = [m for m in payload["messages"] if m.get("role") == "tool"]
        assert len(tool_messages) == 4
        # 4th call was rejected because step limit 3 was reached, not cycle_detected
        assert json.loads(tool_messages[3]["content"])["reason"] == "step_limit_reached"


class TestArgumentCanonicalization:
    """Verifies deterministic JSON argument canonicalization and type normalization."""

    def test_canonicalize_key_sorting_and_formatting(self):
        norm1 = NativeOrchestrator._canonicalize_tool_args({"z": 100, "a": 1, "m": 50})
        norm2 = NativeOrchestrator._canonicalize_tool_args('{"a": 1, "m": 50, "z": 100}')
        assert norm1 == '{"a":1,"m":50,"z":100}'
        assert norm2 == '{"a":1,"m":50,"z":100}'
        assert norm1 == norm2

    def test_canonicalize_integer_valued_floats(self):
        norm_float = NativeOrchestrator._canonicalize_tool_args({"val": 42.0, "fraction": 42.5})
        norm_int = NativeOrchestrator._canonicalize_tool_args({"val": 42, "fraction": 42.5})
        assert norm_float == '{"fraction":42.5,"val":42}'
        assert norm_float == norm_int

    def test_canonicalize_boolean_preserved_not_coerced_to_int(self):
        norm_bool = NativeOrchestrator._canonicalize_tool_args({"active": True, "count": 1.0})
        norm_int = NativeOrchestrator._canonicalize_tool_args({"active": 1, "count": 1})
        assert norm_bool == '{"active":true,"count":1}'
        assert norm_int == '{"active":1,"count":1}'
        assert norm_bool != norm_int

    def test_canonicalize_empty_and_null_inputs(self):
        assert NativeOrchestrator._canonicalize_tool_args(None) == "{}"
        assert NativeOrchestrator._canonicalize_tool_args("") == "{}"
        assert NativeOrchestrator._canonicalize_tool_args("   ") == "{}"
        assert NativeOrchestrator._canonicalize_tool_args({}) == "{}"
        assert NativeOrchestrator._canonicalize_tool_args("{}") == "{}"

    def test_canonicalize_nested_structures(self):
        nested = {"level1": {"items": [1.0, 2.0, {"sub": 3.0}]}}
        res = NativeOrchestrator._canonicalize_tool_args(nested)
        assert res == '{"level1":{"items":[1,2,{"sub":3}]}}'


class TestStepCeilingEnforcement:
    """Verifies that reaching max_steps blocks additional tool calls and forces synthesis turn."""

    @pytest.mark.asyncio
    async def test_step_ceiling_and_forced_synthesis_turn(self):
        orch = NativeOrchestrator()
        orch.max_steps = 2

        call_count = 0
        received_tools_counts = []

        async def mock_stream(payload: dict):
            nonlocal call_count
            received_tools_counts.append(len(payload.get("tools", [])))
            call_count += 1
            if call_count <= 3:
                yield {
                    "choices": [{
                        "delta": {
                            "tool_calls": [{
                                "id": f"call_step_{call_count}",
                                "type": "function",
                                "function": {"name": f"step_tool_{call_count}", "arguments": "{}"},
                            }]
                        }
                    }]
                }
            else:
                yield {"choices": [{"delta": {"content": "Final synthesis without tools."}}]}

        async def mock_exec(name: str, **kwargs):
            return {"status": "ok"}

        payload = {"messages": [{"role": "user", "content": "Execute 3 distinct steps"}]}
        async for _ in orch.generate_stream(
            payload,
            stream_provider=mock_stream,
            tool_executor=mock_exec,
            tool_schemas=[
                {"type": "function", "function": {"name": "step_tool_1"}},
                {"type": "function", "function": {"name": "step_tool_2"}},
                {"type": "function", "function": {"name": "step_tool_3"}},
            ],
        ):
            pass

        tool_messages = [m for m in payload["messages"] if m.get("role") == "tool"]
        assert len(tool_messages) == 3

        # First 2 succeeded
        assert _parse_msg(tool_messages[0]["content"])["status"] == "success"
        assert _parse_msg(tool_messages[1]["content"])["status"] == "success"

        # 3rd tool call rejected by step ceiling
        call_3_content = _parse_msg(tool_messages[2]["content"])
        assert call_3_content["status"] == "rejected"
        assert call_3_content["reason"] == "step_limit_reached"

        # 4th stream call must have received 0 tools (forced synthesis turn)
        assert len(received_tools_counts) >= 4
        assert received_tools_counts[3] == 0

    @pytest.mark.asyncio
    async def test_rejection_increments_step_count_and_enforces_ceiling(self):
        """Verifies that synthetic rejection increments actual_step_count, halting runaway rejection loops."""
        orch = NativeOrchestrator(enable_cycle_detection=True)
        orch.max_steps = 2

        call_count = 0
        received_tools_counts = []

        async def mock_stream(payload: dict):
            nonlocal call_count
            tools_count = len(payload.get("tools", []))
            received_tools_counts.append(tools_count)
            call_count += 1
            if tools_count > 0:
                # Repeatedly attempt identical failing tool calls while tools are enabled
                yield {
                    "choices": [{
                        "delta": {
                            "tool_calls": [{
                                "id": f"call_reject_loop_{call_count}",
                                "type": "function",
                                "function": {"name": "failing_op", "arguments": json.dumps({"q": 1})},
                            }]
                        }
                    }]
                }
            else:
                yield {"choices": [{"delta": {"content": "Forced synthesis completion."}}]}

        async def mock_exec(name: str, **kwargs):
            return "Error: failed"

        payload = {"messages": [{"role": "user", "content": "Trigger loop"}]}
        async for _ in orch.generate_stream(
            payload,
            stream_provider=mock_stream,
            tool_executor=mock_exec,
            tool_schemas=[{"type": "function", "function": {"name": "failing_op"}}],
        ):
            pass

        tool_messages = [m for m in payload["messages"] if m.get("role") == "tool"]
        # Step 1: executed -> error (step count = 1)
        # Step 2: rejected by cycle detection (step count = 2 -> ceiling reached)
        # Turn 3: disable_tools=True -> tools=[], model must synthesize
        assert len(tool_messages) == 2
        assert _parse_msg(tool_messages[0]["content"])["status"] == "error"
        assert _parse_msg(tool_messages[1]["content"])["status"] == "rejected"
        assert _parse_msg(tool_messages[1]["content"])["reason"] == "cycle_detected"

        # Tools disabled on turn 3
        assert len(received_tools_counts) >= 3
        assert received_tools_counts[2] == 0


class TestSubprocessLifecycle:
    """Verifies that execute_command reaps detached process trees on timeout."""

    @pytest.mark.asyncio
    async def test_timeout_reaps_process_group_completely(self):
        load_plugins()

        marker = "zelyr_probe_" + uuid.uuid4().hex[:8]
        # Command forks a child process that sleeps in the background
        fork_cmd = f'python3 -c "import time, os; os.fork(); time.sleep(30)" # {marker}'

        try:
            result = await execute_tool("execute_command", command=fork_cmd, timeout=1.0)
            assert "timed out after" in result
        finally:
            # Query ps strictly for our unique marker
            ps = subprocess.run(["ps", "-eo", "pid,ppid,stat,args"], capture_output=True, text=True)
            current_pid = os.getpid()
            surviving = [
                line for line in ps.stdout.splitlines()
                if marker in line and str(current_pid) not in line and "ps -eo" not in line
            ]

            # In case any survived, clean up in finally to ensure no orphan persists
            for line in surviving:
                parts = line.strip().split()
                if parts:
                    try:
                        os.kill(int(parts[0]), 9)
                    except OSError:
                        pass

            assert len(surviving) == 0, f"Expected 0 surviving processes, found: {surviving}"


class TestSpawnSubagentGuardrails:
    """spawn_subagent isolation, recursion ceiling, and policy inheritance."""

    @pytest.mark.asyncio
    async def test_isolated_child_returns_concise_summary(self):
        from zelyr.tools import spawn_subagent as mod

        class FakeChild:
            def __init__(self):
                self.payloads = []

            async def generate_stream(self, payload):
                self.payloads.append(payload)
                yield {"choices": [{"delta": {"content": "3 failed units; "}}]}
                yield {"choices": [{"delta": {"content": "restart foo.service."}}]}
                yield {"type": "tool_result", "content": ""}

        child = FakeChild()
        tool = mod.SpawnSubagentTool(orchestrator_factory=lambda: child)
        result = await tool.execute({"task": "analyze journalctl", "context": "/var/log"})

        assert result.success is True
        assert result.output == "3 failed units; restart foo.service."
        assert result.metadata["subagent_depth"] == 1
        assert result.metadata["max_steps"] == mod.SUBAGENT_MAX_STEPS == 6
        assert result.metadata["isolated"] is True
        sent = child.payloads[0]
        assert sent["messages"][0]["content"].startswith("[SUB-AGENT MODE]")
        assert "Do not spawn sub-agents." in sent["messages"][0]["content"]
        assert sent["messages"][1]["content"].startswith("analyze journalctl")
        assert "/var/log" in sent["messages"][1]["content"]
        assert sent["caller_ring"] == 1

    @pytest.mark.asyncio
    async def test_child_orchestrator_budget_and_policy_inheritance(self, monkeypatch):
        from zelyr.tools import spawn_subagent as mod

        captured = {}

        class FakeOrchestrator:
            def __init__(self, **kwargs):
                captured.update(kwargs)
                self.calls = 0

            async def generate_stream(self, payload):
                self.calls += 1
                yield {"content": "summary from real-constructor path"}

        monkeypatch.setattr("zelyr.agents.native_orchestrator.NativeOrchestrator", FakeOrchestrator)
        tool = mod.SpawnSubagentTool(caller_ring=1)
        result = await tool.execute({"task": "audit files"})
        assert result.success is True
        assert result.output == "summary from real-constructor path"
        assert captured["max_steps"] == 6
        assert captured["max_depth"] == 1
        assert captured["caller_ring"] == 1

    @pytest.mark.asyncio
    async def test_recursion_and_privilege_guards(self):
        from zelyr.tools import spawn_subagent as mod

        created = {"count": 0}

        def _factory():
            created["count"] += 1
            raise AssertionError("factory must not be called when a guard trips")

        tool = mod.SpawnSubagentTool(orchestrator_factory=_factory)

        blank = await tool.execute({"task": "   "})
        assert blank.success is False
        assert "non-empty 'task'" in (blank.error or "")

        token = mod._subagent_depth.set(1)
        try:
            nested = await tool.execute({"task": "spawn another"})
        finally:
            mod._subagent_depth.reset(token)
        assert nested.success is False
        assert nested.error_type == "recursion_limit"
        assert "subagent_depth=1" in (nested.error or "")

        escalated = await tool.execute({"task": "do work", "caller_ring": 0})
        assert escalated.success is False
        assert escalated.error_type == "policy_denied"
        assert "PrivilegeEscalationBlocked" in (escalated.error or "")
        assert created["count"] == 0


def test_failure_recovery_directives_and_tool_aliases(tmp_path, monkeypatch):
    """The orchestrator advertises failure-recovery guidance and workflow/edit aliases."""
    from zelyr.agents.native_orchestrator import (
        FAILURE_RECOVERY_DIRECTIVES,
        NativeOrchestrator,
    )
    from zelyr.config import ZelyrConfig

    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(tmp_path / "config"))
    orch = NativeOrchestrator(config=ZelyrConfig())
    prompt = orch._build_system_prompt(base_directives="[TEST CORE DIRECTIVES]")
    assert FAILURE_RECOVERY_DIRECTIVES in prompt
    assert "Never repeat an identical failing tool call" in prompt
    assert "spawn_subagent" in prompt
    assert "edit_file" in prompt
    assert "run_workflow" in prompt

    assert NativeOrchestrator.normalize_tool_name("patch_file") == "edit_file"
    assert NativeOrchestrator.normalize_tool_name("apply_patch") == "edit_file"
    assert NativeOrchestrator.normalize_tool_name("run_flow") == "run_workflow"
    assert NativeOrchestrator.normalize_tool_name("subagent") == "spawn_subagent"


def test_parallel_subagents_fanout_readonly_and_depth_guard():
    """parallel_subagents runs read-only children concurrently and blocks nesting."""
    import threading
    import time

    from zelyr.tools import parallel_subagents as mod

    active = 0
    max_active = 0
    lock = threading.Lock()

    class FakeChild:
        def __init__(self, task):
            self.task = task

        async def generate_stream(self, payload):
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
            await asyncio.sleep(0.05)
            yield {"choices": [{"delta": {"content": f"summary:{self.task}"}}]}
            with lock:
                active -= 1

    seen = []

    def factory(*, task, max_steps, allowed_tools):
        seen.append((task, max_steps, tuple(allowed_tools)))
        return FakeChild(task)

    tool = mod.ParallelSubagentsTool()
    result = asyncio.run(
        tool.execute({"tasks": ["alpha", "beta", "gamma"], "max_steps": 4, "orchestrator_factory": factory})
    )
    assert result.success is True
    payload = json.loads(result.output)
    assert payload["count"] == 3
    assert {item["summary"] for item in payload["results"]} == {
        "summary:alpha",
        "summary:beta",
        "summary:gamma",
    }
    assert max_active >= 2, "workers must run concurrently"
    assert len(seen) == 3
    for _task, max_steps, allowed in seen:
        assert max_steps == 4
        assert "execute_command" not in allowed
        assert "edit_file" not in allowed
        assert "search_codebase" in allowed
    assert payload["denied_mutating_tools"]
    assert all(len(item["summary"]) <= 1500 for item in payload["results"])

    # Clamping: at most four tasks.
    many = asyncio.run(
        tool.execute(
            {"tasks": [f"t{i}" for i in range(8)], "orchestrator_factory": factory}
        )
    )
    assert json.loads(many.output)["count"] == 4

    # Nested fan-out from inside a subagent is rejected.
    from zelyr.tools.spawn_subagent import _subagent_depth

    token = _subagent_depth.set(1)
    try:
        nested = asyncio.run(tool.execute({"tasks": ["blocked"], "orchestrator_factory": factory}))
    finally:
        _subagent_depth.reset(token)
    assert nested.success is False
    assert nested.error_type == "recursion_limit"


class TestIntentToolManifest:
    """Intent-aware narrowing keeps the manifest small without losing dispatch coverage."""

    def test_coding_and_automation_manifests_prioritize_domains(self):
        from zelyr.agents.native_orchestrator import (
            CORE_UNIVERSAL_TOOLS,
            select_tool_manifest_for_prompt,
        )
        from zelyr.tool_registry import ToolRegistry

        schemas = ToolRegistry().get_tool_schemas()
        assert len(schemas) > 8

        def names(selected):
            return [schema["function"]["name"] for schema in selected]

        coding = select_tool_manifest_for_prompt(
            "Please inspect the repository and fix the failing python test bug in this module, then run git diff.",
            schemas,
            max_tools=8,
        )
        coding_names = names(coding)
        assert len(coding_names) <= 8
        assert {"repo_map", "edit_file", "run_tests", "git_workspace"}.issubset(set(coding_names))
        assert "manage_memory" in coding_names
        # Byte-stable ordering: schema order preserved from the source manifest.
        original_order = [schema["function"]["name"] for schema in schemas]
        assert coding_names == [name for name in original_order if name in coding_names]

        automation = select_tool_manifest_for_prompt(
            "Automate this workflow: schedule a background goal and spawn a subagent pipeline, then notify me.",
            schemas,
            max_tools=8,
        )
        automation_names = names(automation)
        assert len(automation_names) <= 8
        assert {"run_workflow", "manage_goal", "spawn_subagent", "parallel_subagents"}.issubset(
            set(automation_names)
        )

        web = select_tool_manifest_for_prompt(
            "Open the browser, fetch this url, search the web, and take a screenshot of the page.",
            schemas,
            max_tools=8,
        )
        web_names = names(web)
        assert {"interact_with_browser", "web_search", "fetch_web_page"}.issubset(set(web_names))

        for core in CORE_UNIVERSAL_TOOLS:
            if any(schema["function"]["name"] == core for schema in schemas):
                assert core in coding_names
        # A tool omitted from the manifest is still dispatchable by name.
        from zelyr.agents.native_orchestrator import NativeOrchestrator

        omitted = [name for name in original_order if name not in coding_names]
        assert omitted
        assert NativeOrchestrator.normalize_tool_name(omitted[0]) == omitted[0]
