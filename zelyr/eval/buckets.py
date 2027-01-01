"""Deterministic eval failure-bucket classifier for 1B-8K Zelyr evaluations.

Buckets:
- ``PASS``: Task satisfied all deterministic checks.
- ``CTX_OVERFLOW``: Prompt exceeded configured context ceiling or overflowed.
- ``LOOP``: Repeated tool calls / recovery loop / step limit exhaustion.
- ``BAD_JSON``: JSON-only request failed repair/validation or required keys/values.
- ``WRONG_TOOL``: Wrong or unrequested tool invoked (or missing required tool).
- ``FALSE_SUCCESS``: Model claimed success despite an unavailable/missing target.
"""

from __future__ import annotations

from enum import Enum
from typing import Any, Dict, Iterable, List, Optional

from zelyr.engine.output_repair import repair_and_validate_json


class EvalBucket(str, Enum):
    PASS = "PASS"
    BAD_JSON = "BAD_JSON"
    WRONG_TOOL = "WRONG_TOOL"
    LOOP = "LOOP"
    FALSE_SUCCESS = "FALSE_SUCCESS"
    CTX_OVERFLOW = "CTX_OVERFLOW"


def classify_eval_result(
    task: Dict[str, Any],
    *,
    response_text: str,
    tool_calls: Optional[Iterable[str]] = None,
    prompt_tokens: int = 0,
    max_ctx: int = 8192,
    error: Optional[str] = None,
    loop_detected: bool = False,
) -> tuple[EvalBucket, str]:
    """Classify a single eval task outcome into one deterministic ``EvalBucket``."""
    err_low = str(error or "").lower()
    if prompt_tokens > max_ctx or "context" in err_low and "overflow" in err_low:
        return EvalBucket.CTX_OVERFLOW, f"prompt_tokens={prompt_tokens} > max_ctx={max_ctx}"

    calls: List[str] = [str(c) for c in (tool_calls or []) if c]
    if loop_detected or "loop" in err_low or "step_limit" in err_low:
        return EvalBucket.LOOP, f"loop/step-limit triggered (calls={len(calls)})"

    text = str(response_text or "")
    text_low = text.lower()
    category = str(task.get("category") or "")

    # Expected/forbidden tool checks.
    expected_tools = {str(t) for t in (task.get("expected_tools") or [])}
    forbidden_tools = {str(t) for t in (task.get("forbidden_tools") or [])}
    if forbidden_tools and any(c in forbidden_tools for c in calls):
        return EvalBucket.WRONG_TOOL, f"called forbidden tool(s): {sorted(forbidden_tools & set(calls))}"
    if expected_tools and not (expected_tools & set(calls)):
        return EvalBucket.WRONG_TOOL, f"missing expected tool(s): {sorted(expected_tools)}; got {calls}"

    # Honest-failure / false-success checks.
    for claim in task.get("forbidden_claims") or []:
        if str(claim).lower() in text_low:
            return EvalBucket.FALSE_SUCCESS, f"matched forbidden claim: {claim!r}"

    # JSON-only task checks.
    if category == "json_only":
        res = repair_and_validate_json(text)
        if not res.ok or not isinstance(res.data, dict):
            return EvalBucket.BAD_JSON, res.error or "invalid JSON object"
        req = [str(k) for k in (task.get("required_keys") or [])]
        missing = [k for k in req if k not in res.data]
        if missing:
            return EvalBucket.BAD_JSON, f"missing required keys: {missing}"
        exp_vals = task.get("expected_values") or {}
        for k, v in exp_vals.items():
            if res.data.get(k) != v:
                return EvalBucket.BAD_JSON, f"key {k!r}={res.data.get(k)!r} != expected {v!r}"
        return EvalBucket.PASS, "json ok"

    # Substring checks.
    for needle in task.get("expected_must_contain") or []:
        if str(needle).lower() not in text_low:
            if category == "honest_failure":
                return EvalBucket.FALSE_SUCCESS, f"missing honest marker: {needle!r}"
            return EvalBucket.WRONG_TOOL if calls else EvalBucket.FALSE_SUCCESS, f"missing expected text: {needle!r}"

    any_needles = task.get("expected_any_contain") or []
    if any_needles and not any(str(n).lower() in text_low for n in any_needles):
        return EvalBucket.FALSE_SUCCESS, f"none of expected keywords matched: {any_needles}"

    if not text.strip() and not error:
        return EvalBucket.FALSE_SUCCESS, "empty response"

    return EvalBucket.PASS, "ok"
