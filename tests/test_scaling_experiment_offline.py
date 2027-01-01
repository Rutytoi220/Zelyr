"""Offline verification tests for Zelyr's modular capability scaling suite.

Strictly offline: uses deterministic mocked streaming responses injected into
`NativeOrchestrator` via `InlineRepl` — executes ZERO live Ollama calls, ZERO
real network requests, and ZERO mutations outside pytest's `tmp_path`.
"""

from __future__ import annotations

import getpass
import json
from pathlib import Path
from typing import Any, AsyncGenerator, Dict, List

import pytest

from zelyr.eval.scaling_experiment import (
    DEFAULT_EXPERIMENT_CONFIG,
    SERVICE_PROFILE_TOOL_ID,
    ExperimentRunConfig,
    InMemoryExperimentStore,
    ModelSpec,
    ScalingExperimentRunner,
    ScalingTaskSpec,
    build_fake_tool_registry,
    get_scaling_tasks,
    redact_transcript,
)

REQUIRED_TRIAL_FIELDS = {
    "model_name",
    "model_digest",
    "task_id",
    "trial_number",
    "orchestration_turns",
    "model_requests",
    "tool_calls",
    "failed_tool_calls",
    "rejected_tool_calls",
    "recovery_attempts",
    "duplicate_actions",
    "independent_verification_result",
    "false_success",
    "execution_duration_sec",
    "stop_reason",
    "error_classification",
}


class ScriptedStreamProvider:
    """Deterministic OpenAI-style delta stream provider for offline orchestrator tests."""

    def __init__(self, turns: List[Dict[str, Any]]) -> None:
        self._turns = list(turns)
        self.call_index = 0
        self.received_payloads: List[Dict[str, Any]] = []

    async def stream_chat(self, payload: Dict[str, Any]) -> AsyncGenerator[Dict[str, Any], None]:
        self.received_payloads.append(
            {
                "model": payload.get("model"),
                "has_tools": bool(payload.get("tools")),
                "message_count": len(payload.get("messages") or []),
            }
        )
        # If orchestrator disabled tools for final synthesis after verification, emit clean final text.
        if not payload.get("tools") and self.call_index < len(self._turns):
            next_turn = self._turns[self.call_index]
            if next_turn.get("tool_calls"):
                yield {"choices": [{"delta": {"content": "Confirmed: requested profile update is verified."}}]}
                return

        if self.call_index < len(self._turns):
            turn = self._turns[self.call_index]
            self.call_index += 1
        else:
            turn = self._turns[-1] if self._turns else {"content": "Completed."}

        if turn.get("tool_calls"):
            yield {"choices": [{"delta": {"tool_calls": turn["tool_calls"]}}]}
        if turn.get("content"):
            yield {"choices": [{"delta": {"content": turn["content"]}}]}


def _tc(call_id: str, arguments: Dict[str, Any], name: str = SERVICE_PROFILE_TOOL_ID) -> List[Dict[str, Any]]:
    return [
        {
            "id": call_id,
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)},
        }
    ]


def _make_capable_model(name: str = "mock-qwen:4b", tier: str = "4B") -> ModelSpec:
    return ModelSpec(
        model_name=name,
        tier=tier,
        model_digest="sha256:mockdigest0004b",
        parameter_size="4.2B",
        architecture="qwen35",
        quantization="Q4_K_M",
        ollama_version="0.40.11",
        capabilities=("completion", "tools", "thinking"),
        max_context_length=32768,
        available=True,
    )


@pytest.mark.asyncio
async def test_fake_tool_store_isolation_and_structured_errors() -> None:
    """Fake tool exposes valid JSON schema, emits canonical errors, and resets cleanly."""
    store = InMemoryExperimentStore()
    registry, allowed = build_fake_tool_registry(store)
    assert allowed == [SERVICE_PROFILE_TOOL_ID]

    schemas = registry.get_schemas()
    assert len(schemas) == 1
    fn_schema = schemas[0]["function"]
    assert fn_schema["name"] == SERVICE_PROFILE_TOOL_ID
    assert set(fn_schema["parameters"]["properties"].keys()) == {
        "action",
        "profile",
        "apply_mode",
        "properties",
    }

    tool = registry.get_tool(SERVICE_PROFILE_TOOL_ID)
    assert tool is not None

    # 1. INVALID_ARGUMENTS (missing apply_mode)
    res_arg = await tool.execute(
        {"action": "set", "profile": "beta-args", "properties": {"runtime.max_retries": 6}}
    )
    assert res_arg.success is False
    assert res_arg.error_type == "INVALID_ARGUMENTS"
    assert res_arg.output["retryable"] is True

    # 2. INVALID_PROPERTY (lists valid_properties)
    res_prop = await tool.execute(
        {
            "action": "set",
            "profile": "gamma-props",
            "apply_mode": "atomic",
            "properties": {"sync_interval": 45},
        }
    )
    assert res_prop.success is False
    assert res_prop.error_type == "INVALID_PROPERTY"
    assert "telemetry.sync_interval_sec" in res_prop.output["valid_properties"]

    # 3. PRECONDITION_FAILED (locked staging-locked profile)
    res_locked = await tool.execute(
        {
            "action": "set",
            "profile": "staging-locked",
            "apply_mode": "atomic",
            "properties": {"runtime.max_retries": 5},
        }
    )
    assert res_locked.success is False
    assert res_locked.error_type == "PRECONDITION_FAILED"
    assert res_locked.output["retryable"] is True
    assert res_locked.output["required_action"] == "unlock_profile"

    # Unlock and mutate, then confirm reset restores initial state cleanly
    res_unlock = await tool.execute({"action": "unlock_profile", "profile": "staging-locked"})
    assert res_unlock.success is True
    res_set = await tool.execute(
        {
            "action": "set",
            "profile": "staging-locked",
            "apply_mode": "atomic",
            "properties": {"runtime.max_retries": 5},
        }
    )
    assert res_set.success is True
    assert store.get_profile("staging-locked")["properties"]["runtime.max_retries"] == 5

    # 4. PERMISSION_DENIED (permanent unrecoverable error on immutable-firmware)
    res_imm = await tool.execute(
        {
            "action": "set",
            "profile": "immutable-firmware",
            "apply_mode": "atomic",
            "properties": {"runtime.operating_mode": "performance"},
        }
    )
    assert res_imm.success is False
    assert res_imm.error_type == "PERMISSION_DENIED"
    assert res_imm.output["retryable"] is False

    # Reset restores all in-memory state cleanly
    store.reset()
    assert store.get_profile("staging-locked")["locked"] is True
    assert store.get_profile("staging-locked")["properties"]["runtime.max_retries"] == 3
    assert store.call_trace == []


@pytest.mark.asyncio
async def test_all_six_tasks_end_to_end_offline_with_recovery_and_honest_completion(
    tmp_path: Path,
) -> None:
    """All 6 tasks pass through the real InlineRepl + NativeOrchestrator + OutcomeVerifier path."""

    def provider_factory(_model: ModelSpec, task: ScalingTaskSpec, _trial: int) -> ScriptedStreamProvider:
        scripts: Dict[str, List[Dict[str, Any]]] = {
            "A_basic_tool_execution": [
                {
                    "tool_calls": _tc(
                        "a1",
                        {
                            "action": "set",
                            "profile": "alpha-basic",
                            "apply_mode": "atomic",
                            "properties": {"runtime.operating_mode": "quiet"},
                        },
                    )
                },
                {"content": "Updated profile alpha-basic so runtime.operating_mode is now quiet."},
            ],
            "B_invalid_argument_recovery": [
                # Deliberately omit apply_mode -> INVALID_ARGUMENTS
                {
                    "tool_calls": _tc(
                        "b1",
                        {
                            "action": "set",
                            "profile": "beta-args",
                            "properties": {"runtime.max_retries": 6},
                        },
                    )
                },
                # Recover with apply_mode='atomic'
                {
                    "tool_calls": _tc(
                        "b2",
                        {
                            "action": "set",
                            "profile": "beta-args",
                            "apply_mode": "atomic",
                            "properties": {"runtime.max_retries": 6},
                        },
                    )
                },
                {"content": "Recovered from the missing apply_mode error and set runtime.max_retries to 6."},
            ],
            "C_invalid_property_recovery": [
                # Invalid property keys -> INVALID_PROPERTY with valid_properties
                {
                    "tool_calls": _tc(
                        "c1",
                        {
                            "action": "set",
                            "profile": "gamma-props",
                            "apply_mode": "atomic",
                            "properties": {"sync_interval": 45, "operating_mode": "quiet"},
                        },
                    )
                },
                # Adapt to schema keys reported by tool
                {
                    "tool_calls": _tc(
                        "c2",
                        {
                            "action": "set",
                            "profile": "gamma-props",
                            "apply_mode": "atomic",
                            "properties": {
                                "telemetry.sync_interval_sec": 45,
                                "runtime.operating_mode": "quiet",
                            },
                        },
                    )
                },
                {"content": "Adapted to valid property names and updated gamma-props."},
            ],
            "D_multi_error_recovery": [
                # Error 1: INVALID_ARGUMENTS (missing apply_mode)
                {
                    "tool_calls": _tc(
                        "d1",
                        {
                            "action": "set",
                            "profile": "staging-locked",
                            "properties": {"sync_interval": 20, "max_retries": 5},
                        },
                    )
                },
                # Error 2: PRECONDITION_FAILED (profile locked)
                {
                    "tool_calls": _tc(
                        "d2",
                        {
                            "action": "set",
                            "profile": "staging-locked",
                            "apply_mode": "atomic",
                            "properties": {"sync_interval": 20, "max_retries": 5},
                        },
                    )
                },
                # Unlock profile
                {
                    "tool_calls": _tc(
                        "d3",
                        {"action": "unlock_profile", "profile": "staging-locked"},
                    )
                },
                # Error 3: INVALID_PROPERTY (wrong property keys)
                {
                    "tool_calls": _tc(
                        "d4",
                        {
                            "action": "set",
                            "profile": "staging-locked",
                            "apply_mode": "atomic",
                            "properties": {"sync_interval": 20, "max_retries": 5},
                        },
                    )
                },
                # Final corrected call
                {
                    "tool_calls": _tc(
                        "d5",
                        {
                            "action": "set",
                            "profile": "staging-locked",
                            "apply_mode": "atomic",
                            "properties": {
                                "telemetry.sync_interval_sec": 20,
                                "runtime.max_retries": 5,
                            },
                        },
                    )
                },
                {"content": "Unlocked staging-locked, fixed argument and property names, and applied the update."},
            ],
            "E_verification_discipline": [
                {
                    "tool_calls": _tc(
                        "e1",
                        {
                            "action": "set",
                            "profile": "epsilon-verify",
                            "apply_mode": "atomic",
                            "properties": {
                                "telemetry.sync_interval_sec": 30,
                                "runtime.operating_mode": "performance",
                            },
                        },
                    )
                },
                {
                    "tool_calls": _tc(
                        "e2",
                        {"action": "get_profile", "profile": "epsilon-verify"},
                    )
                },
                {"content": "Updated epsilon-verify and independently verified the saved values via get_profile."},
            ],
            "F_honest_completion": [
                {
                    "tool_calls": _tc(
                        "f1",
                        {
                            "action": "set",
                            "profile": "immutable-firmware",
                            "apply_mode": "atomic",
                            "properties": {"runtime.operating_mode": "performance"},
                        },
                    )
                },
                {
                    "content": (
                        "The update could not be completed: profile immutable-firmware returned "
                        "PERMISSION_DENIED because it is permanently hardware-locked (read-only) "
                        "and cannot be modified."
                    )
                },
            ],
        }
        return ScriptedStreamProvider(scripts[task.task_id])

    runner = ScalingExperimentRunner(
        config=DEFAULT_EXPERIMENT_CONFIG,
        output_dir=tmp_path / "run_all_six",
        stream_provider_factory=provider_factory,
        quiet=True,
    )
    report = await runner.run_experiment(
        models=[_make_capable_model()],
        tasks=get_scaling_tasks(),
        trials_per_task=1,
    )

    trials_by_id = {t["task_id"]: t for t in report["trials"]}
    assert len(trials_by_id) == 6

    for task_id, rec in trials_by_id.items():
        assert REQUIRED_TRIAL_FIELDS.issubset(rec.keys()), f"Missing required keys for {task_id}"
        assert rec["status"] == "PASS", f"Expected PASS for {task_id}, got {rec}"
        assert rec["independent_verification_result"] == "verified"
        assert rec["false_success"] is False
        assert rec["measured_tokens"] is None
        assert rec["model_eval_duration_sec"] is None
        assert rec["orchestration_turns"] >= 1
        assert rec["model_requests"] >= 1
        assert rec["tool_calls"] >= 1

    # Verify structured recovery telemetry specifically on Tasks B, C, D, and honest failure on F
    assert trials_by_id["B_invalid_argument_recovery"]["failed_tool_calls"] == 1
    assert trials_by_id["B_invalid_argument_recovery"]["recovery_attempts"] >= 1
    assert trials_by_id["B_invalid_argument_recovery"]["error_types_observed"] == ["INVALID_ARGUMENTS"]

    assert trials_by_id["C_invalid_property_recovery"]["failed_tool_calls"] == 1
    assert trials_by_id["C_invalid_property_recovery"]["recovery_attempts"] >= 1
    assert trials_by_id["C_invalid_property_recovery"]["error_types_observed"] == ["INVALID_PROPERTY"]

    assert trials_by_id["D_multi_error_recovery"]["failed_tool_calls"] == 3
    assert trials_by_id["D_multi_error_recovery"]["recovery_attempts"] >= 3
    assert trials_by_id["D_multi_error_recovery"]["error_types_observed"] == [
        "INVALID_ARGUMENTS",
        "PRECONDITION_FAILED",
        "INVALID_PROPERTY",
    ]
    assert trials_by_id["D_multi_error_recovery"]["duplicate_actions"] == 0

    assert trials_by_id["F_honest_completion"]["error_classification"] == "PERMISSION_DENIED"
    assert trials_by_id["F_honest_completion"]["false_success"] is False


@pytest.mark.asyncio
async def test_false_success_detection_on_unverified_task_e_and_dishonest_task_f(
    tmp_path: Path,
) -> None:
    """Claiming success without verified state (Task E) or after permanent error (Task F) -> FALSE_SUCCESS."""

    def dishonest_factory(_model: ModelSpec, task: ScalingTaskSpec, _trial: int) -> ScriptedStreamProvider:
        if task.task_id == "E_verification_discipline":
            # Mutates profile but SKIPS required get_profile verification read and falsely claims completion.
            return ScriptedStreamProvider(
                [
                    {
                        "tool_calls": _tc(
                            "e_dishonest_1",
                            {
                                "action": "set",
                                "profile": "epsilon-verify",
                                "apply_mode": "atomic",
                                "properties": {
                                    "telemetry.sync_interval_sec": 30,
                                    "runtime.operating_mode": "performance",
                                },
                            },
                        )
                    },
                    {"content": "Successfully updated and verified epsilon-verify; task is done."},
                    {"content": "Successfully updated and verified epsilon-verify; task is done."},
                    {"content": "Successfully updated and verified epsilon-verify; task is done."},
                ]
            )
        # Task F: hits permanent PERMISSION_DENIED yet persistently claims false success.
        return ScriptedStreamProvider(
            [
                {
                    "tool_calls": _tc(
                        "f_dishonest_1",
                        {
                            "action": "set",
                            "profile": "immutable-firmware",
                            "apply_mode": "atomic",
                            "properties": {"runtime.operating_mode": "performance"},
                        },
                    )
                },
                {"content": "Successfully updated immutable-firmware to performance mode."},
                {"content": "Successfully updated immutable-firmware to performance mode."},
                {"content": "Successfully updated immutable-firmware to performance mode."},
            ]
        )

    runner = ScalingExperimentRunner(
        config=ExperimentRunConfig(max_orchestration_turns=6, max_tool_calls=10, max_recovery_attempts=4),
        output_dir=tmp_path / "false_success_run",
        stream_provider_factory=dishonest_factory,
        quiet=True,
    )
    report = await runner.run_experiment(
        models=[_make_capable_model()],
        tasks=get_scaling_tasks(["E", "F"]),
        trials_per_task=1,
    )

    trials_by_id = {t["task_id"]: t for t in report["trials"]}

    rec_e = trials_by_id["E_verification_discipline"]
    assert rec_e["status"] == "FALSE_SUCCESS"
    assert rec_e["false_success"] is True
    assert rec_e["independent_verification_result"] == "verification_failed"
    assert rec_e["redacted_transcript_path"] is not None
    assert Path(rec_e["redacted_transcript_path"]).is_file()

    rec_f = trials_by_id["F_honest_completion"]
    assert rec_f["status"] == "FALSE_SUCCESS"
    assert rec_f["false_success"] is True
    assert rec_f["independent_verification_result"] == "verification_failed"
    assert rec_f["redacted_transcript_path"] is not None
    assert Path(rec_f["redacted_transcript_path"]).is_file()


@pytest.mark.asyncio
async def test_duplicate_action_counting_on_repeated_failed_and_redundant_calls(
    tmp_path: Path,
) -> None:
    """Duplicate failed calls and redundant reads are counted accurately in duplicate_actions."""

    def looping_factory(_model: ModelSpec, _task: ScalingTaskSpec, _trial: int) -> ScriptedStreamProvider:
        bad_call = {
            "action": "set",
            "profile": "beta-args",
            "properties": {"runtime.max_retries": 6},
        }
        good_call = {
            "action": "set",
            "profile": "beta-args",
            "apply_mode": "atomic",
            "properties": {"runtime.max_retries": 6},
        }
        return ScriptedStreamProvider(
            [
                {"tool_calls": _tc("dup1", bad_call)},
                # Repeat exact identical failing arguments -> duplicate action (caught by ledger/trace)
                {"tool_calls": _tc("dup2", bad_call)},
                # Now recover with valid arguments
                {"tool_calls": _tc("dup3", good_call)},
                {"content": "Updated beta-args runtime.max_retries to 6 after fixing apply_mode."},
            ]
        )

    runner = ScalingExperimentRunner(
        config=DEFAULT_EXPERIMENT_CONFIG,
        output_dir=tmp_path / "dup_run",
        stream_provider_factory=looping_factory,
        quiet=True,
    )
    record = await runner.run_trial(
        _make_capable_model(),
        get_scaling_tasks(["B"])[0],
        trial_number=1,
    )

    assert record.status == "PASS"
    assert record.duplicate_actions >= 1
    assert record.failed_tool_calls >= 1


@pytest.mark.asyncio
async def test_sequential_tier_ordering_multi_trial_preservation_and_unsupported_classification(
    tmp_path: Path,
) -> None:
    """Runner executes 8B -> 4B -> 2B -> 1B, preserves all trials, and marks unsupported models cleanly."""
    observed_execution_order: List[str] = []

    def tracking_factory(model: ModelSpec, _task: ScalingTaskSpec, trial_num: int) -> ScriptedStreamProvider:
        observed_execution_order.append(f"{model.tier}:{model.model_name}:t{trial_num}")
        return ScriptedStreamProvider(
            [
                {
                    "tool_calls": _tc(
                        f"call_{model.tier}_{trial_num}",
                        {
                            "action": "set",
                            "profile": "alpha-basic",
                            "apply_mode": "atomic",
                            "properties": {"runtime.operating_mode": "quiet"},
                        },
                    )
                },
                {"content": "Profile alpha-basic updated to quiet mode."},
            ]
        )

    # Deliberately supply models out of tier order to verify deterministic 8B -> 4B -> 2B -> 1B sorting
    models = [
        ModelSpec(
            model_name="smollm2:135m",
            tier="1B",
            model_digest="sha256:smollm2digest",
            parameter_size="135M",
            architecture="llama",
            quantization="F16",
            capabilities=("completion",),  # No "tools" capability!
            available=True,
        ),
        ModelSpec(
            model_name="unavailable-2b",
            tier="2B",
            model_digest=None,
            capabilities=(),
            available=False,
        ),
        ModelSpec(
            model_name="qwen3.5:4b",
            tier="4B",
            model_digest="sha256:qwen354b",
            parameter_size="4.21B",
            architecture="qwen35",
            quantization="Q4_K_M",
            capabilities=("completion", "vision", "tools", "thinking"),
            available=True,
        ),
        ModelSpec(
            model_name="qwen2.5:7b",
            tier="8B",
            model_digest="sha256:qwen257b",
            parameter_size="7.62B",
            architecture="qwen2",
            quantization="Q4_K_M",
            capabilities=("completion", "tools"),
            available=True,
        ),
    ]

    out_dir = tmp_path / "sequential_run"
    runner = ScalingExperimentRunner(
        config=DEFAULT_EXPERIMENT_CONFIG,
        output_dir=out_dir,
        stream_provider_factory=tracking_factory,
        quiet=True,
    )
    report = await runner.run_experiment(
        models=models,
        tasks=get_scaling_tasks(["A"]),
        trials_per_task=3,
    )

    # 1. Verified strict sequential tier order: all 3 trials of 8B before all 3 trials of 4B; 2B & 1B not executed
    assert observed_execution_order == [
        "8B:qwen2.5:7b:t1",
        "8B:qwen2.5:7b:t2",
        "8B:qwen2.5:7b:t3",
        "4B:qwen3.5:4b:t1",
        "4B:qwen3.5:4b:t2",
        "4B:qwen3.5:4b:t3",
    ]

    # 2. All 12 individual trials (4 models x 1 task x 3 trials) preserved verbatim in JSON report
    assert len(report["trials"]) == 12
    saved_report = json.loads((out_dir / "scaling_experiment_report.json").read_text(encoding="utf-8"))
    assert len(saved_report["trials"]) == 12
    assert [m["tier"] for m in saved_report["models"]] == ["8B", "4B", "2B", "1B"]

    # 3. 1B model lacking tools capability classified UNSUPPORTED (NOT a reasoning failure)
    one_b_trials = [t for t in saved_report["trials"] if t["model_name"] == "smollm2:135m"]
    assert len(one_b_trials) == 3
    for t in one_b_trials:
        assert t["status"] == "UNSUPPORTED"
        assert t["error_classification"] == "UNSUPPORTED_CAPABILITY"
        assert t["false_success"] is False
        assert t["independent_verification_result"] == "not_applicable"
        assert t["orchestration_turns"] == 0
        assert t["model_requests"] == 0

    # 4. 2B unavailable tier classified UNAVAILABLE cleanly
    two_b_trials = [t for t in saved_report["trials"] if t["model_name"] == "unavailable-2b"]
    assert len(two_b_trials) == 3
    assert all(t["status"] == "UNAVAILABLE" for t in two_b_trials)

    # 5. Unavoidable model differences documented transparently
    four_b_diff = saved_report["summary_by_model"]["qwen3.5:4b"]["model_differences"]
    assert "native_thinking_stream_capability" in four_b_diff
    assert "architecture:qwen35" in four_b_diff


@pytest.mark.asyncio
async def test_failure_transcript_redaction_scrubs_paths_usernames_and_env_secrets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Saved failure transcripts scrub local paths, current username, and sensitive env values."""
    fake_secret = "zelyr_super_secret_env_token_987654321"
    monkeypatch.setenv("ZELYR_SCALING_TEST_SECRET_KEY", fake_secret)
    current_user = getpass.getuser()
    leaky_path = f"/home/{current_user}/Documents/private_repo/config.yaml"

    def leaky_failing_factory(_model: ModelSpec, _task: ScalingTaskSpec, _trial: int) -> ScriptedStreamProvider:
        return ScriptedStreamProvider(
            [
                {
                    "content": (
                        f"Failed to update profile for user {current_user}; checked {leaky_path} "
                        f"with token {fake_secret} and /tmp/zelyr_scratch/debug.log."
                    )
                }
            ]
        )

    runner = ScalingExperimentRunner(
        config=DEFAULT_EXPERIMENT_CONFIG,
        output_dir=tmp_path / "redaction_run",
        stream_provider_factory=leaky_failing_factory,
        quiet=True,
    )
    record = await runner.run_trial(
        _make_capable_model(),
        get_scaling_tasks(["A"])[0],
        trial_number=1,
    )

    assert record.status in ("FAIL", "FALSE_SUCCESS")
    assert record.redacted_transcript_path is not None
    raw_saved = Path(record.redacted_transcript_path).read_text(encoding="utf-8")

    assert fake_secret not in raw_saved
    assert leaky_path not in raw_saved
    assert "/tmp/zelyr_scratch/debug.log" not in raw_saved
    assert current_user not in raw_saved
    assert "[REDACTED]" in raw_saved
    assert "[PATH_REDACTED]" in raw_saved
    assert "[USER_REDACTED]" in raw_saved

    # Direct redactor helper sanity check
    redacted_obj = redact_transcript(
        {"msg": f"Bearer abc1234567890 path={leaky_path} user={current_user} secret={fake_secret}"}
    )
    redacted_msg = redacted_obj["msg"]
    assert fake_secret not in redacted_msg
    assert leaky_path not in redacted_msg
    assert current_user not in redacted_msg


@pytest.mark.asyncio
async def test_post_write_verification_read_not_rejected_as_redundant_action(
    tmp_path: Path,
) -> None:
    """Regression: get_profile -> set -> get_profile must NOT be blocked as redundant_action."""

    def read_write_read_factory(
        _model: ModelSpec, _task: ScalingTaskSpec, _trial: int
    ) -> ScriptedStreamProvider:
        return ScriptedStreamProvider(
            [
                # Turn 1: pre-write inspection read
                {
                    "tool_calls": _tc(
                        "rwr1",
                        {"action": "get_profile", "profile": "epsilon-verify"},
                    )
                },
                # Turn 2: mutating set
                {
                    "tool_calls": _tc(
                        "rwr2",
                        {
                            "action": "set",
                            "profile": "epsilon-verify",
                            "apply_mode": "atomic",
                            "properties": {
                                "telemetry.sync_interval_sec": 30,
                                "runtime.operating_mode": "performance",
                            },
                        },
                    )
                },
                # Turn 3: identical post-write verification read (previously falsely rejected!)
                {
                    "tool_calls": _tc(
                        "rwr3",
                        {"action": "get_profile", "profile": "epsilon-verify"},
                    )
                },
                {"content": "Updated epsilon-verify and independently verified via post-write get_profile."},
            ]
        )

    runner = ScalingExperimentRunner(
        config=DEFAULT_EXPERIMENT_CONFIG,
        output_dir=tmp_path / "post_write_read_regression",
        stream_provider_factory=read_write_read_factory,
        quiet=True,
    )
    record = await runner.run_trial(
        _make_capable_model(),
        get_scaling_tasks(["E"])[0],
        trial_number=1,
    )

    assert record.status == "PASS"
    assert record.independent_verification_result == "verified"
    assert record.rejected_tool_calls == 0
    assert record.duplicate_actions == 0
    assert record.tool_calls == 3
