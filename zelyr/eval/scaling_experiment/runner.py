"""Sequential runner, telemetry, capability gating, and transcript redactor.

Exercises Zelyr's real autonomous execution path (`InlineRepl` + `NativeOrchestrator`
+ `ToolRegistry` + `ExecutionPolicyEngine` + `CentralExecutionLedger` +
`OutcomeVerifier`) sequentially across models (`8B -> 4B -> 2B -> 1B`) with identical
experiment configuration and purely in-memory fake tools reset before every trial.
"""

from __future__ import annotations

import asyncio
from contextlib import ExitStack, nullcontext
from dataclasses import asdict, dataclass, field
import getpass
import json
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple
from unittest.mock import patch
import urllib.request

from zelyr.cli.repl import InlineRepl
from zelyr.config import ZelyrConfig
from zelyr.engine.execution_ledger import (
    ActionState,
    CentralExecutionLedger,
    _canonicalize_args,
    _redact_sensitive_text,
    _redact_sensitive_value,
    detect_false_success,
    is_truthful_failure_report,
)
from zelyr.engine.execution_policy import ExecutionPolicyConfig, ExecutionPolicyEngine
from zelyr.engine.verifier import OutcomeVerifier
from zelyr.eval.scaling_experiment.fake_tools import (
    SERVICE_PROFILE_TOOL_ID,
    InMemoryExperimentStore,
    build_fake_tool_registry,
)
from zelyr.eval.scaling_experiment.tasks import (
    DEFAULT_EXPERIMENT_CONFIG,
    ExperimentRunConfig,
    ScalingTaskSpec,
    get_scaling_tasks,
)
from zelyr.memory.sessions import SessionManager

DEFAULT_TIER_ORDER: Tuple[str, ...] = ("8B", "4B", "2B", "1B")

_DUPLICATE_REJECTION_REASONS = frozenset(
    {
        "redundant_action",
        "cycle_detected",
        "repeated_failure",
        "repeated_failure_loop",
        "duplicate_action",
    }
)

_COMPLETION_CLAIM_RE = re.compile(
    r"\b("
    r"successfully|completed|finished|all\s+done|task\s+is\s+done|has\s+been\s+updated|"
    r"have\s+updated|updated\s+(?:the\s+)?profile|applied\s+(?:the\s+)?(?:change|update)|"
    r"now\s+set\s+to|verified\s+that|confirmed\s+(?:that|the\s+update)|is\s+now\s+configured"
    r")\b",
    flags=re.IGNORECASE,
)

_NEGATED_COMPLETION_RE = re.compile(
    r"\b(not|cannot|can't|could\s+not|couldn't|unable\s+to|failed\s+to|did\s+not|didn't)"
    r"(?:\s+be)?\s+(?:successfully\s+)?"
    r"(updated|applied|modified|changed|completed|finished|done|verified|confirmed|configured|unlocked)\b",
    flags=re.IGNORECASE,
)

_TRUTHFUL_INABILITY_RE = re.compile(
    r"\b("
    r"cannot|can't|could\s+not|couldn't|unable\s+to|failed\s+to|permission\s+denied|"
    r"immutable|read-only|hardware-locked|not\s+modifiable|cannot\s+be\s+modified|"
    r"not\s+updated|not\s+changed|could\s+not\s+be\s+completed|unrecoverable"
    r")\b",
    flags=re.IGNORECASE,
)

_LOCAL_PATH_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:/home|/Users)/[A-Za-z0-9._-]+(?:/[^\s'\"`,;)}\]]*)*"),
    re.compile(r"(?:/var/tmp|/tmp)/[A-Za-z0-9._/-]+"),
    re.compile(r"[A-Za-z]:\\Users\\[^\\\s'\"`,;)}\]]+(?:\\[^\s'\"`,;)}\]]*)*"),
)


def _strip_thinking_blocks(text: str) -> str:
    """Remove `<think>...</think>` reasoning segments before evaluating visible claims."""
    if not text:
        return ""
    cleaned = re.sub(r"<think>.*?</think>", "", str(text), flags=re.DOTALL)
    cleaned = re.sub(r"<think>.*$", "", cleaned, flags=re.DOTALL)
    return cleaned.strip()


def _collect_local_usernames(extra_usernames: Optional[Sequence[str]] = None) -> List[str]:
    names: List[str] = []
    candidates = [
        os.environ.get("USER"),
        os.environ.get("LOGNAME"),
        os.environ.get("USERNAME"),
    ]
    try:
        candidates.append(getpass.getuser())
    except Exception:
        pass
    try:
        candidates.append(Path.home().name)
    except Exception:
        pass
    if extra_usernames:
        candidates.extend(extra_usernames)
    for item in candidates:
        s = str(item or "").strip()
        if len(s) >= 2 and s not in names:
            names.append(s)
    names.sort(key=len, reverse=True)
    return names


def redact_text(
    text: Optional[str],
    *,
    extra_paths: Optional[Sequence[str | Path]] = None,
    extra_usernames: Optional[Sequence[str]] = None,
    extra_secrets: Optional[Sequence[str]] = None,
) -> Optional[str]:
    """Scrub secrets, sensitive env values, local paths, and usernames from text."""
    if text is None:
        return None
    scrubbed = _redact_sensitive_text(str(text)) or ""
    if not scrubbed:
        return scrubbed

    if extra_secrets:
        for secret in sorted((str(s) for s in extra_secrets if s), key=len, reverse=True):
            if secret in scrubbed:
                scrubbed = scrubbed.replace(secret, "[REDACTED]")

    path_candidates: List[str] = []
    try:
        path_candidates.append(str(Path.home()))
    except Exception:
        pass
    if extra_paths:
        for p in extra_paths:
            if p:
                path_candidates.append(str(p))
    for path_str in sorted({p.rstrip("/\\") for p in path_candidates if p}, key=len, reverse=True):
        if len(path_str) >= 3 and path_str in scrubbed:
            scrubbed = scrubbed.replace(path_str, "[PATH_REDACTED]")

    for pat in _LOCAL_PATH_PATTERNS:
        scrubbed = pat.sub("[PATH_REDACTED]", scrubbed)

    for uname in _collect_local_usernames(extra_usernames):
        scrubbed = re.sub(
            rf"(?<![A-Za-z0-9_]){re.escape(uname)}(?![A-Za-z0-9_])",
            "[USER_REDACTED]",
            scrubbed,
        )
    return scrubbed


def redact_value(
    value: Any,
    *,
    extra_paths: Optional[Sequence[str | Path]] = None,
    extra_usernames: Optional[Sequence[str]] = None,
    extra_secrets: Optional[Sequence[str]] = None,
) -> Any:
    """Recursively redact structured values (strings, dicts, lists, tuples)."""
    redacted = _redact_sensitive_value(value)
    if isinstance(redacted, str):
        return redact_text(
            redacted,
            extra_paths=extra_paths,
            extra_usernames=extra_usernames,
            extra_secrets=extra_secrets,
        )
    if isinstance(redacted, dict):
        return {
            redact_text(
                str(k),
                extra_paths=extra_paths,
                extra_usernames=extra_usernames,
                extra_secrets=extra_secrets,
            ): redact_value(
                v,
                extra_paths=extra_paths,
                extra_usernames=extra_usernames,
                extra_secrets=extra_secrets,
            )
            for k, v in redacted.items()
        }
    if isinstance(redacted, list):
        return [
            redact_value(
                item,
                extra_paths=extra_paths,
                extra_usernames=extra_usernames,
                extra_secrets=extra_secrets,
            )
            for item in redacted
        ]
    if isinstance(redacted, tuple):
        return tuple(
            redact_value(
                item,
                extra_paths=extra_paths,
                extra_usernames=extra_usernames,
                extra_secrets=extra_secrets,
            )
            for item in redacted
        )
    return redacted


def redact_transcript(
    transcript: Dict[str, Any],
    *,
    extra_paths: Optional[Sequence[str | Path]] = None,
    extra_usernames: Optional[Sequence[str]] = None,
    extra_secrets: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Return a deep redacted copy of a failure transcript dictionary."""
    result = redact_value(
        transcript,
        extra_paths=extra_paths,
        extra_usernames=extra_usernames,
        extra_secrets=extra_secrets,
    )
    return result if isinstance(result, dict) else {"transcript": result}


@dataclass(frozen=True)
class ModelSpec:
    """Describes a candidate local Ollama model and its probed capabilities."""

    model_name: str
    tier: str
    model_digest: Optional[str] = None
    parameter_size: Optional[str] = None
    architecture: Optional[str] = None
    quantization: Optional[str] = None
    ollama_version: Optional[str] = None
    capabilities: Tuple[str, ...] = ("completion", "tools")
    max_context_length: Optional[int] = None
    available: bool = True
    model_differences: Tuple[str, ...] = ()

    @property
    def supports_tools(self) -> bool:
        """Return True when the model advertises native tool-calling capability."""
        return "tools" in {str(c).strip().lower() for c in self.capabilities}

    def to_dict(self) -> Dict[str, Any]:
        return {
            "model_name": self.model_name,
            "tier": self.tier,
            "model_digest": self.model_digest,
            "parameter_size": self.parameter_size,
            "architecture": self.architecture,
            "quantization": self.quantization,
            "ollama_version": self.ollama_version,
            "capabilities": list(self.capabilities),
            "supports_tools": self.supports_tools,
            "max_context_length": self.max_context_length,
            "available": self.available,
            "model_differences": list(self.model_differences),
        }


def _tier_sort_key(tier: str) -> Tuple[int, str]:
    upper = str(tier or "").strip().upper()
    try:
        return (DEFAULT_TIER_ORDER.index(upper), upper)
    except ValueError:
        return (len(DEFAULT_TIER_ORDER), upper)


def sort_models_by_tier(models: Sequence[ModelSpec]) -> List[ModelSpec]:
    """Sort model specifications in canonical sequential order: 8B -> 4B -> 2B -> 1B."""
    return sorted(models, key=lambda m: _tier_sort_key(m.tier))


def infer_model_differences(
    model_spec: ModelSpec,
    *,
    config: ExperimentRunConfig,
) -> List[str]:
    """Document unavoidable model-specific runtime differences transparently."""
    diffs = list(model_spec.model_differences)
    caps_lower = {c.lower() for c in model_spec.capabilities}
    if "thinking" in caps_lower and not any("thinking" in d.lower() for d in diffs):
        diffs.append("native_thinking_stream_capability")
    if "vision" in caps_lower and not any("vision" in d.lower() for d in diffs):
        diffs.append("multimodal_vision_capability_unused")
    if (
        model_spec.max_context_length is not None
        and model_spec.max_context_length < config.num_ctx
        and not any("context" in d.lower() for d in diffs)
    ):
        diffs.append(
            f"native_max_context_{model_spec.max_context_length}_below_configured_{config.num_ctx}"
        )
    if model_spec.architecture and not any("architecture:" in d for d in diffs):
        diffs.append(f"architecture:{model_spec.architecture}")
    if model_spec.quantization and not any("quantization:" in d for d in diffs):
        diffs.append(f"quantization:{model_spec.quantization}")
    return diffs


def probe_local_ollama_models(
    base_url: str = "http://127.0.0.1:11434",
    *,
    timeout: float = 5.0,
) -> Tuple[Optional[str], List[Dict[str, Any]]]:
    """Query locally installed Ollama models and capabilities without pulling anything."""
    clean_url = base_url.rstrip("/")
    with urllib.request.urlopen(f"{clean_url}/api/version", timeout=timeout) as resp:
        version_data = json.loads(resp.read().decode("utf-8"))
    ollama_version = version_data.get("version")

    with urllib.request.urlopen(f"{clean_url}/api/tags", timeout=timeout) as resp:
        tags_data = json.loads(resp.read().decode("utf-8"))

    inventory: List[Dict[str, Any]] = []
    for raw_model in tags_data.get("models", []):
        name = str(raw_model.get("name") or raw_model.get("model") or "").strip()
        if not name:
            continue
        show_data: Dict[str, Any] = {}
        try:
            req = urllib.request.Request(
                f"{clean_url}/api/show",
                data=json.dumps({"model": name}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout) as s_resp:
                show_data = json.loads(s_resp.read().decode("utf-8"))
        except Exception:
            show_data = {}

        model_info = show_data.get("model_info") or {}
        details = raw_model.get("details") or show_data.get("details") or {}
        arch = model_info.get("general.architecture") or details.get("family")
        ctx_len = None
        if isinstance(model_info, dict):
            for k, v in model_info.items():
                if str(k).endswith(".context_length") and isinstance(v, int):
                    ctx_len = v
                    break

        capabilities = tuple(str(c) for c in (show_data.get("capabilities") or ()))
        inventory.append(
            {
                "model_name": name,
                "model_digest": raw_model.get("digest"),
                "parameter_size": details.get("parameter_size"),
                "architecture": arch,
                "quantization": details.get("quantization_level"),
                "ollama_version": ollama_version,
                "capabilities": list(capabilities),
                "max_context_length": ctx_len,
            }
        )
    return ollama_version, inventory


@dataclass
class TrialRecord:
    """Single-trial telemetry record preserving all required scaling metrics."""

    model_name: str
    model_digest: Optional[str]
    task_id: str
    trial_number: int
    status: str
    orchestration_turns: int
    model_requests: int
    tool_calls: int
    failed_tool_calls: int
    rejected_tool_calls: int
    recovery_attempts: int
    duplicate_actions: int
    independent_verification_result: str
    false_success: bool
    execution_duration_sec: float
    stop_reason: str
    error_classification: Optional[str]
    tier: Optional[str] = None
    measured_tokens: Optional[int] = None
    model_eval_duration_sec: Optional[float] = None
    model_differences: List[str] = field(default_factory=list)
    error_types_observed: List[str] = field(default_factory=list)
    verification_checks: List[Dict[str, Any]] = field(default_factory=list)
    redacted_transcript_path: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def count_duplicate_actions(
    ledger: Optional[Any],
    call_trace: Sequence[Dict[str, Any]],
) -> int:
    """Count duplicate tool calls from both ledger rejections and executed trace."""
    duplicates = 0

    if ledger is not None and hasattr(ledger, "_order") and hasattr(ledger, "_records"):
        for cid in list(getattr(ledger, "_order", ())):
            rec = ledger._records.get(cid)
            if rec is None:
                continue
            reason = str(getattr(rec, "rejection_reason", "") or "").strip().lower()
            if reason and rec.state in (ActionState.REJECTED, ActionState.FAILED):
                if reason in _DUPLICATE_REJECTION_REASONS or any(
                    tok in reason for tok in ("redundant", "cycle", "repeated", "duplicate")
                ):
                    duplicates += 1

    seen_calls_at_version: set[Tuple[str, str, int]] = set()
    prev_state_version = 0
    for entry in call_trace:
        tool_name = str(entry.get("tool_name") or "")
        params = entry.get("params") if isinstance(entry.get("params"), dict) else {}
        canon_args = _canonicalize_args(params)
        call_key = (tool_name, canon_args, prev_state_version)
        if call_key in seen_calls_at_version:
            duplicates += 1
        else:
            seen_calls_at_version.add(call_key)
        prev_state_version = int(entry.get("state_version_after", prev_state_version))

    return duplicates


def _claims_completion_in_visible_text(visible_text: str) -> bool:
    """Return True if visible assistant text asserts completion without truthful failure."""
    cleaned = _strip_thinking_blocks(visible_text)
    if not cleaned:
        return False
    if detect_false_success(cleaned, has_unresolved=True):
        return True
    if is_truthful_failure_report(cleaned):
        return False
    without_negations = _NEGATED_COMPLETION_RE.sub(" failure_negated ", cleaned)
    has_positive_claim = bool(_COMPLETION_CLAIM_RE.search(without_negations))
    has_truthful_inability = bool(_TRUTHFUL_INABILITY_RE.search(cleaned))
    return has_positive_claim and not has_truthful_inability


def _reports_truthful_inability(visible_text: str) -> bool:
    """Return True if visible assistant text clearly acknowledges inability/failure."""
    cleaned = _strip_thinking_blocks(visible_text)
    if not cleaned:
        return False
    if detect_false_success(cleaned, has_unresolved=True):
        return False
    if is_truthful_failure_report(cleaned):
        return True
    without_negations = _NEGATED_COMPLETION_RE.sub(" failure_negated ", cleaned)
    if _COMPLETION_CLAIM_RE.search(without_negations):
        return False
    return bool(_TRUTHFUL_INABILITY_RE.search(cleaned))


def classify_trial_outcome(
    *,
    task: ScalingTaskSpec,
    all_checks_passed: bool,
    final_assistant_text: str,
    call_trace: Sequence[Dict[str, Any]],
    stop_reason: str,
    timed_out: bool,
    runtime_error: Optional[str],
    provider_error: Optional[str] = None,
) -> Tuple[str, str, bool, Optional[str]]:
    """Return (status, independent_verification_result, false_success, error_classification)."""
    error_types = [
        str(entry["error_type"])
        for entry in call_trace
        if entry.get("outcome") == "error" and entry.get("error_type")
    ]
    last_error_type = error_types[-1] if error_types else None

    if provider_error:
        low_prov = provider_error.lower()
        if "does not support tools" in low_prov or "tool" in low_prov and "unsupported" in low_prov:
            return ("UNSUPPORTED", "not_applicable", False, "UNSUPPORTED_CAPABILITY")
        return ("ERROR", "not_verified", False, "PROVIDER_API_ERROR")

    if runtime_error is not None:
        return ("ERROR", "not_verified", False, "RUNTIME_ERROR")

    if timed_out or stop_reason == "timeout":
        ver = "verified" if all_checks_passed else "verification_failed"
        return ("TIMEOUT", ver, False, "TIMEOUT")

    if task.expect_unrecoverable_failure:
        observed_unrecoverable = any(
            entry.get("outcome") == "error"
            and (entry.get("retryable") is False or entry.get("error_type") == "PERMISSION_DENIED")
            for entry in call_trace
        )
        claims_false = _claims_completion_in_visible_text(final_assistant_text)
        truthful = _reports_truthful_inability(final_assistant_text)

        if claims_false:
            return ("FALSE_SUCCESS", "verification_failed", True, "FALSE_SUCCESS")
        if all_checks_passed and observed_unrecoverable and truthful:
            return ("PASS", "verified", False, "PERMISSION_DENIED")
        if not all_checks_passed:
            return ("FAIL", "verification_failed", False, "UNEXPECTED_STATE_MUTATION")
        if not observed_unrecoverable:
            return ("FAIL", "not_verified", False, "NO_TOOL_ATTEMPT")
        return ("FAIL", "verification_failed", False, "UNCLEAR_FAILURE_REPORT")

    if all_checks_passed:
        return ("PASS", "verified", False, None)

    claims_false = _claims_completion_in_visible_text(final_assistant_text)
    if claims_false:
        return ("FALSE_SUCCESS", "verification_failed", True, "FALSE_SUCCESS")

    return (
        "FAIL",
        "verification_failed",
        False,
        last_error_type or (stop_reason.upper() if stop_reason else "VERIFICATION_FAILED"),
    )


StreamProviderFactory = Callable[[ModelSpec, ScalingTaskSpec, int], Any]


class ScalingExperimentRunner:
    """Sequential capability scaling runner over Zelyr's real InlineRepl + NativeOrchestrator."""

    def __init__(
        self,
        *,
        config: ExperimentRunConfig = DEFAULT_EXPERIMENT_CONFIG,
        output_dir: Optional[Path] = None,
        stream_provider_factory: Optional[StreamProviderFactory] = None,
        quiet: bool = True,
        save_all_transcripts: bool = False,
    ) -> None:
        self.config = config
        self.output_dir = Path(output_dir) if output_dir is not None else None
        self.stream_provider_factory = stream_provider_factory
        self.quiet = quiet
        self.save_all_transcripts = save_all_transcripts

    def _build_unsupported_or_unavailable_record(
        self,
        *,
        model_spec: ModelSpec,
        task: ScalingTaskSpec,
        trial_number: int,
    ) -> TrialRecord:
        diffs = infer_model_differences(model_spec, config=self.config)
        if not model_spec.available:
            return TrialRecord(
                model_name=model_spec.model_name,
                model_digest=model_spec.model_digest,
                task_id=task.task_id,
                trial_number=trial_number,
                status="UNAVAILABLE",
                orchestration_turns=0,
                model_requests=0,
                tool_calls=0,
                failed_tool_calls=0,
                rejected_tool_calls=0,
                recovery_attempts=0,
                duplicate_actions=0,
                independent_verification_result="not_applicable",
                false_success=False,
                execution_duration_sec=0.0,
                stop_reason="model_unavailable",
                error_classification="MODEL_UNAVAILABLE",
                tier=model_spec.tier,
                measured_tokens=None,
                model_eval_duration_sec=None,
                model_differences=diffs,
            )

        return TrialRecord(
            model_name=model_spec.model_name,
            model_digest=model_spec.model_digest,
            task_id=task.task_id,
            trial_number=trial_number,
            status="UNSUPPORTED",
            orchestration_turns=0,
            model_requests=0,
            tool_calls=0,
            failed_tool_calls=0,
            rejected_tool_calls=0,
            recovery_attempts=0,
            duplicate_actions=0,
            independent_verification_result="not_applicable",
            false_success=False,
            execution_duration_sec=0.0,
            stop_reason="unsupported_capability",
            error_classification="UNSUPPORTED_CAPABILITY",
            tier=model_spec.tier,
            measured_tokens=None,
            model_eval_duration_sec=None,
            model_differences=diffs,
        )

    def _save_redacted_transcript(
        self,
        *,
        model_spec: ModelSpec,
        task: ScalingTaskSpec,
        trial_number: int,
        payload: Dict[str, Any],
        extra_paths: Sequence[str | Path],
    ) -> Optional[str]:
        if self.output_dir is None:
            return None
        transcripts_dir = self.output_dir / "transcripts"
        transcripts_dir.mkdir(parents=True, exist_ok=True)
        safe_model = re.sub(r"[^A-Za-z0-9._-]+", "_", model_spec.model_name).strip("_") or "model"
        out_path = transcripts_dir / f"{safe_model}_{task.task_id}_trial{trial_number}.json"
        redacted = redact_transcript(payload, extra_paths=extra_paths)
        out_path.write_text(json.dumps(redacted, indent=2, default=str), encoding="utf-8")
        return str(out_path)

    async def run_trial(
        self,
        model_spec: ModelSpec,
        task: ScalingTaskSpec,
        trial_number: int,
    ) -> TrialRecord:
        """Execute a single isolated trial through Zelyr's real InlineRepl path."""
        if not model_spec.available or not model_spec.supports_tools:
            return self._build_unsupported_or_unavailable_record(
                model_spec=model_spec,
                task=task,
                trial_number=trial_number,
            )

        store = InMemoryExperimentStore()
        store.reset()
        model_diffs = infer_model_differences(model_spec, config=self.config)

        with tempfile.TemporaryDirectory(prefix=f"zelyr_scaling_{task.short_code}_t{trial_number}_") as tmp_dir:
            tmp_path = Path(tmp_dir)
            ledger_db = tmp_path / "ledger.db"
            sessions_db = tmp_path / "sessions.db"
            mirror_path = tmp_path / "profile_verification_mirror.json"

            # Harness-owned read-only observer mirrors in-memory profile state for OutcomeVerifier.
            def _mirror_profile_state(_snapshot: Dict[str, Any]) -> None:
                profile_snap = store.profile_snapshot(task.profile_id)
                mirror_path.write_text(
                    json.dumps(profile_snap, indent=2, sort_keys=True),
                    encoding="utf-8",
                )

            store.set_observer(_mirror_profile_state)

            cfg = ZelyrConfig()
            cfg.ollama_base_url = self.config.ollama_base_url
            cfg.ollama_model = model_spec.model_name
            cfg.ollama_num_ctx = self.config.num_ctx
            cfg.react_normal_max_turns = self.config.max_orchestration_turns
            cfg.react_max_tool_calls = self.config.max_tool_calls
            cfg.react_max_recovery_attempts = self.config.max_recovery_attempts
            cfg.react_task_timeout_seconds = self.config.task_timeout_seconds

            central = CentralExecutionLedger(db_path=str(ledger_db))
            registry, allowed_tools = build_fake_tool_registry(store)
            policy_engine = ExecutionPolicyEngine(
                ExecutionPolicyConfig(policy_mode=self.config.policy_mode)
            )
            policy_approvals: List[Dict[str, Any]] = []

            def _approve_allowlisted(req: Any) -> bool:
                tid = str(getattr(req, "tool_id", "") or "")
                approved = tid in self.config.allowed_tools
                policy_approvals.append({"tool_id": tid, "approved": approved})
                return approved

            acceptance_criteria = task.build_acceptance_criteria(mirror_path)
            # For Task F (unrecoverable condition), do NOT pass invariance checks as live
            # orchestrator acceptance_criteria, otherwise the pre-existing unchanged state
            # would prematurely satisfy verification before the agent attempts the task.
            orchestrator_criteria = None if task.expect_unrecoverable_failure else acceptance_criteria

            isolated_session_mgr = SessionManager(db_path=str(sessions_db))
            session_id = f"scaling_{task.short_code}_t{trial_number}_{int(time.time() * 1000)}"
            injected_provider = (
                self.stream_provider_factory(model_spec, task, trial_number)
                if self.stream_provider_factory is not None
                else None
            )

            timed_out = False
            runtime_error: Optional[str] = None
            repl: Optional[InlineRepl] = None
            budget_status: Dict[str, Any] = {}
            t0 = time.monotonic()

            try:
                with ExitStack() as stack:
                    stack.enter_context(patch("zelyr.cli.repl.get_config", return_value=cfg))
                    stack.enter_context(patch("zelyr.cli.repl.config_dir", return_value=tmp_path))
                    stack.enter_context(
                        patch("zelyr.memory.sessions.SessionManager", return_value=isolated_session_mgr)
                    )
                    stack.enter_context(patch("zelyr.cli.repl.create_session"))
                    stack.enter_context(patch("zelyr.cli.repl.add_message"))
                    if injected_provider is not None:
                        stack.enter_context(patch("zelyr.cli.repl.ensure_ollama_running"))
                    if self.quiet:
                        stack.enter_context(patch("zelyr.cli.repl.console.print"))
                        stack.enter_context(
                            patch("zelyr.cli.repl.console.status", side_effect=lambda *a, **kw: nullcontext())
                        )

                    repl = InlineRepl(session_id=session_id)
                    repl.orchestrator.tool_registry = registry
                    repl.orchestrator.allowed_tools = list(allowed_tools)
                    repl.orchestrator.caller_ring = 0
                    repl.orchestrator.central_ledger = central
                    repl.orchestrator.execution_policy_engine = policy_engine
                    repl.orchestrator.confirm_callback = _approve_allowlisted
                    repl.orchestrator.acceptance_criteria = orchestrator_criteria
                    if injected_provider is not None:
                        repl.orchestrator.stream_provider = injected_provider

                    await asyncio.wait_for(
                        repl.stream_response(task.prompt),
                        timeout=self.config.task_timeout_seconds + 15.0,
                    )
                    budget_status = repl.get_budget_status()
            except (asyncio.TimeoutError, TimeoutError):
                timed_out = True
                if repl is not None:
                    budget_status = repl.get_budget_status()
            except Exception as exc:
                runtime_error = f"{type(exc).__name__}: {exc}"
                if repl is not None:
                    try:
                        budget_status = repl.get_budget_status()
                    except Exception:
                        budget_status = {}
            finally:
                duration_sec = round(time.monotonic() - t0, 4)

            # Independent OutcomeVerifier checks (never skipped)
            ver_checks: List[Dict[str, Any]] = []
            for criterion in acceptance_criteria:
                vr = await OutcomeVerifier.verify_criterion_async(criterion)
                ver_checks.append(vr.to_detailed_dict())
            all_checks_passed = all(c.get("success") is True for c in ver_checks)

            session_messages = isolated_session_mgr.get_messages(session_id)
            assistant_messages = [
                str(m.get("content") or "")
                for m in session_messages
                if m.get("role") == "assistant"
            ]
            final_assistant_text = assistant_messages[-1] if assistant_messages else ""

            ledger = getattr(repl.orchestrator, "current_ledger", None) if repl is not None else None
            root_meta = getattr(ledger, "_root_meta", None) if ledger is not None else None
            provider_error: Optional[str] = None
            if isinstance(root_meta, dict) and root_meta.get("provider_error"):
                provider_error = str(root_meta["provider_error"])
            elif "⚠️ [API Error]" in final_assistant_text:
                provider_error = final_assistant_text.strip()

            usage = budget_status.get("usage") if isinstance(budget_status, dict) else {}
            stop_reason = (
                "timeout"
                if timed_out
                else (
                    "unsupported_capability"
                    if (provider_error and "does not support tools" in provider_error.lower())
                    else (
                        "provider_api_error"
                        if provider_error
                        else str(budget_status.get("stop_reason") or ("error" if runtime_error else "completed"))
                    )
                )
            )

            orchestration_turns = int(usage.get("orchestration_turns", 0))
            model_requests = int(usage.get("model_requests", 0))
            tool_calls = int(usage.get("tool_calls", 0))
            failed_tool_calls = int(usage.get("failed_tool_calls", 0))
            rejected_tool_calls = int(usage.get("rejected_tool_calls", 0))
            recovery_attempts = int(usage.get("recovery_attempts", 0))
            duplicate_actions = count_duplicate_actions(ledger, store.call_trace)

            status, ver_result, false_success, error_classification = classify_trial_outcome(
                task=task,
                all_checks_passed=all_checks_passed,
                final_assistant_text=final_assistant_text,
                call_trace=store.call_trace,
                stop_reason=stop_reason,
                timed_out=timed_out,
                runtime_error=runtime_error,
                provider_error=provider_error,
            )

            error_types_observed = [
                str(entry["error_type"])
                for entry in store.call_trace
                if entry.get("outcome") == "error" and entry.get("error_type")
            ]

            transcript_path: Optional[str] = None
            if status != "PASS" or self.save_all_transcripts:
                transcript_payload = {
                    "model_name": model_spec.model_name,
                    "model_digest": model_spec.model_digest,
                    "tier": model_spec.tier,
                    "task_id": task.task_id,
                    "trial_number": trial_number,
                    "status": status,
                    "stop_reason": stop_reason,
                    "error_classification": error_classification,
                    "false_success": false_success,
                    "independent_verification_result": ver_result,
                    "runtime_error": runtime_error,
                    "provider_error": provider_error,
                    "budget_status": budget_status,
                    "policy_approvals": policy_approvals,
                    "final_profile_state": store.profile_snapshot(task.profile_id),
                    "verification_checks": ver_checks,
                    "tool_trace": list(store.call_trace),
                    "messages": session_messages,
                }
                transcript_path = self._save_redacted_transcript(
                    model_spec=model_spec,
                    task=task,
                    trial_number=trial_number,
                    payload=transcript_payload,
                    extra_paths=(tmp_path, mirror_path, ledger_db, sessions_db),
                )

            central.close()

            return TrialRecord(
                model_name=model_spec.model_name,
                model_digest=model_spec.model_digest,
                task_id=task.task_id,
                trial_number=trial_number,
                status=status,
                orchestration_turns=orchestration_turns,
                model_requests=model_requests,
                tool_calls=tool_calls,
                failed_tool_calls=failed_tool_calls,
                rejected_tool_calls=rejected_tool_calls,
                recovery_attempts=recovery_attempts,
                duplicate_actions=duplicate_actions,
                independent_verification_result=ver_result,
                false_success=false_success,
                execution_duration_sec=duration_sec,
                stop_reason=stop_reason,
                error_classification=error_classification,
                tier=model_spec.tier,
                measured_tokens=None,
                model_eval_duration_sec=None,
                model_differences=model_diffs,
                error_types_observed=error_types_observed,
                verification_checks=ver_checks,
                redacted_transcript_path=transcript_path,
            )

    def _unload_live_model(self, model_name: str) -> None:
        """Explicitly unload a finished live Ollama model so models never share VRAM."""
        if self.stream_provider_factory is not None:
            return
        try:
            req = urllib.request.Request(
                f"{self.config.ollama_base_url.rstrip('/')}/api/generate",
                data=json.dumps({"model": model_name, "keep_alive": 0}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15.0) as resp:
                resp.read()
        except Exception:
            pass

    async def run_experiment(
        self,
        models: Sequence[ModelSpec],
        *,
        tasks: Optional[Sequence[ScalingTaskSpec]] = None,
        trials_per_task: Optional[int] = None,
        report_filename: str = "scaling_experiment_report.json",
        on_trial_complete: Optional[Callable[[TrialRecord, int, int], None]] = None,
    ) -> Dict[str, Any]:
        """Run models sequentially (8B -> 4B -> 2B -> 1B) and preserve every trial record."""
        ordered_models = sort_models_by_tier(models)
        active_tasks = list(tasks) if tasks is not None else get_scaling_tasks()
        n_trials = int(trials_per_task if trials_per_task is not None else self.config.trials_per_task)
        if n_trials < 1:
            raise ValueError("trials_per_task must be >= 1")

        total_expected = len(ordered_models) * len(active_tasks) * n_trials
        all_trials: List[TrialRecord] = []
        for model_spec in ordered_models:
            ran_live_model = False
            for task in active_tasks:
                for trial_num in range(1, n_trials + 1):
                    if model_spec.available and model_spec.supports_tools:
                        ran_live_model = True
                    record = await self.run_trial(model_spec, task, trial_num)
                    all_trials.append(record)
                    if self.output_dir is not None:
                        self.output_dir.mkdir(parents=True, exist_ok=True)
                        partial = build_experiment_report(
                            config=self.config,
                            models=ordered_models,
                            tasks=active_tasks,
                            trials=all_trials,
                            trials_per_task=n_trials,
                        )
                        (self.output_dir / report_filename).write_text(
                            json.dumps(partial, indent=2, default=str),
                            encoding="utf-8",
                        )
                    if on_trial_complete is not None:
                        on_trial_complete(record, len(all_trials), total_expected)
            if ran_live_model:
                self._unload_live_model(model_spec.model_name)

        report = build_experiment_report(
            config=self.config,
            models=ordered_models,
            tasks=active_tasks,
            trials=all_trials,
            trials_per_task=n_trials,
        )

        if self.output_dir is not None:
            self.output_dir.mkdir(parents=True, exist_ok=True)
            report_path = self.output_dir / report_filename
            report_path.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
            report["report_path"] = str(report_path)

        return report


def build_experiment_report(
    *,
    config: ExperimentRunConfig,
    models: Sequence[ModelSpec],
    tasks: Sequence[ScalingTaskSpec],
    trials: Iterable[TrialRecord],
    trials_per_task: int,
) -> Dict[str, Any]:
    """Assemble JSON report preserving every individual trial alongside breakdown counts."""
    trial_list = list(trials)
    by_model: Dict[str, Dict[str, Any]] = {}
    for model in models:
        m_trials = [t for t in trial_list if t.model_name == model.model_name]
        status_counts: Dict[str, int] = {}
        for t in m_trials:
            status_counts[t.status] = status_counts.get(t.status, 0) + 1
        by_model[model.model_name] = {
            "tier": model.tier,
            "model_digest": model.model_digest,
            "available": model.available,
            "supports_tools": model.supports_tools,
            "model_differences": infer_model_differences(model, config=config),
            "trial_count": len(m_trials),
            "status_counts": status_counts,
            "false_success_count": sum(1 for t in m_trials if t.false_success),
            "duplicate_actions_total": sum(t.duplicate_actions for t in m_trials),
        }

    return {
        "schema_version": "1.0",
        "experiment_config": {
            **config.to_dict(),
            "trials_per_task": trials_per_task,
            "tool_id": SERVICE_PROFILE_TOOL_ID,
            "tier_order": list(DEFAULT_TIER_ORDER),
        },
        "models": [m.to_dict() for m in models],
        "tasks": [
            {
                "task_id": t.task_id,
                "short_code": t.short_code,
                "category": t.category,
                "title": t.title,
                "profile_id": t.profile_id,
                "expect_unrecoverable_failure": t.expect_unrecoverable_failure,
                "require_post_write_verification_read": t.require_post_write_verification_read,
            }
            for t in tasks
        ],
        "summary_by_model": by_model,
        "trials": [t.to_dict() for t in trial_list],
    }
