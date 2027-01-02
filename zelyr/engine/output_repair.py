"""Deterministic JSON output sanitization, extraction, repair, and retry-hint builder.

Designed for 1B-class local models (e.g., qwen3:1.7b) that frequently emit
``<think>`` blocks, markdown code fences, trailing commas, or explanatory
trailing prose around an otherwise valid JSON object.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from zelyr.agents.fallback_parser import _strip_trailing_commas
from zelyr.engine.tool_diet import format_missing_arg_hint

_THINK_BLOCK_RE = re.compile(
    r"<(?:think|reasoning|thought)>.*?</(?:think|reasoning|thought)>|<\|channel\|>thought.*?<\|message\|>",
    re.IGNORECASE | re.DOTALL,
)
_UNCLOSED_THINK_RE = re.compile(
    r"<(?:think|reasoning|thought)>.*$|<\|channel\|>thought.*$",
    re.IGNORECASE | re.DOTALL,
)
_ORPHAN_CLOSE_THINK_RE = re.compile(r"</(?:think|reasoning|thought)>", re.IGNORECASE)
_HASH_THINK_PREFIX_RE = re.compile(
    r"^\s*(?:#\s*think\b|###\s*(?:thinking|reasoning)\s*:).*?(?=\n\s*\n|\n\s*[\{\[`]|$)",
    re.IGNORECASE | re.DOTALL,
)
_FENCE_RE = re.compile(r"```(?:json|JSON)?\s*\n?(.*?)\n?```", re.DOTALL)
_JSON_ONLY_RE = re.compile(
    r"\b(?:"
    r"(?:reply|respond|answer|return|output|print)\s+(?:with\s+)?(?:only\s+)?(?:valid\s+)?json\b"
    r"|only\s+valid\s+json\b"
    r"|valid\s+json\s+only\b"
    r"|json\s+only\b"
    r")",
    re.IGNORECASE,
)


def is_json_only_request(text: str) -> bool:
    """Return True if the user explicitly asks for JSON-only output."""
    return bool(_JSON_ONLY_RE.search(str(text or "")))

_TYPE_CHECKERS: Dict[str, tuple[type, ...]] = {
    "object": (dict,),
    "array": (list,),
    "string": (str,),
    "number": (int, float),
    "integer": (int,),
    "boolean": (bool,),
}


@dataclass(frozen=True)
class JsonRepairResult:
    """Result of sanitizing, extracting, repairing, and validating a JSON payload."""

    ok: bool
    data: Any = None
    raw_json: Optional[str] = None
    repaired: bool = False
    missing_fields: List[str] = field(default_factory=list)
    type_errors: List[str] = field(default_factory=list)
    error: Optional[str] = None
    retry_hint: Optional[str] = None


def strip_thinking_blocks(text: str) -> str:
    """Remove closed/unclosed thinking blocks, orphan closing tags, and ``#think`` / ``### Reasoning:`` prefixes."""
    cleaned = _THINK_BLOCK_RE.sub("", str(text or ""))
    cleaned = _UNCLOSED_THINK_RE.sub("", cleaned)
    cleaned = _ORPHAN_CLOSE_THINK_RE.sub("", cleaned)
    cleaned = _HASH_THINK_PREFIX_RE.sub("", cleaned)
    return cleaned.strip()


def strip_markdown_fences(text: str) -> str:
    """Extract content inside a markdown code fence if present, else return stripped text."""
    s = str(text or "").strip()
    m = _FENCE_RE.search(s)
    if m:
        inner = m.group(1).strip()
        if inner:
            return inner
    return s


def extract_first_json_object(text: str) -> Tuple[Optional[str], str]:
    """Extract the first balanced ``{...}`` or ``[...]`` JSON substring, ignoring prose.

    Returns ``(json_candidate_or_None, remaining_trailing_or_surrounding_prose)``.
    """
    s = str(text or "")
    n = len(s)
    start = -1
    open_ch = ""
    close_ch = ""
    for i, ch in enumerate(s):
        if ch == "{":
            start, open_ch, close_ch = i, "{", "}"
            break
        if ch == "[":
            start, open_ch, close_ch = i, "[", "]"
            break
    if start < 0:
        return None, s.strip()

    depth = 0
    in_str = False
    escape = False
    for j in range(start, n):
        ch = s[j]
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
            continue
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                candidate = s[start : j + 1]
                prose = (s[:start] + " " + s[j + 1 :]).strip()
                return candidate, prose

    return s[start:].strip(), s[:start].strip()


def _replace_python_literals_outside_strings(raw: str) -> str:
    """Replace bare ``True``/``False``/``None`` tokens outside JSON strings."""
    out: List[str] = []
    in_str = False
    escape = False
    i = 0
    n = len(raw)
    mapping = {"True": "true", "False": "false", "None": "null"}
    while i < n:
        ch = raw[i]
        if in_str:
            out.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        matched = False
        for lit, rep in mapping.items():
            end = i + len(lit)
            if raw.startswith(lit, i):
                prev_ok = i == 0 or not (raw[i - 1].isalnum() or raw[i - 1] == "_")
                next_ok = end == n or not (raw[end].isalnum() or raw[end] == "_")
                if prev_ok and next_ok:
                    out.append(rep)
                    i = end
                    matched = True
                    break
        if not matched:
            out.append(ch)
            i += 1
    return "".join(out)


def _balance_outer_delimiters(s: str) -> str:
    """Trim extra trailing ``}``/``]`` or close missing outer ``}``/``]`` outside strings."""
    in_str = False
    escape = False
    stack: List[str] = []
    match_close = {"{": "}", "[": "]"}
    trim_end: Optional[int] = None
    for i, ch in enumerate(s):
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in ("{", "["):
            stack.append(match_close[ch])
        elif ch in ("}", "]"):
            if stack and stack[-1] == ch:
                stack.pop()
                if not stack:
                    trim_end = i + 1
                    break
            elif not stack:
                return s[:i].rstrip()
    if trim_end is not None and trim_end < len(s):
        return s[:trim_end]
    if stack and not in_str:
        return s + "".join(reversed(stack))
    return s


def repair_json_text(raw: str) -> str:
    """Apply lightweight, deterministic repairs to near-valid JSON text."""
    s = str(raw or "").strip()
    s = s.replace("\u201c", '"').replace("\u201d", '"').replace("\u2018", "'").replace("\u2019", "'")
    s = _strip_trailing_commas(s)
    s = _replace_python_literals_outside_strings(s)
    s = _balance_outer_delimiters(s)
    return s


def validate_json_schema_fields(obj: Any, schema: Optional[Dict[str, Any]]) -> Tuple[List[str], List[str]]:
    """Validate ``required`` fields and primitive types against a JSON Schema / tool schema."""
    if not isinstance(schema, dict):
        return [], []
    fn = schema.get("function") if isinstance(schema.get("function"), dict) else schema
    params = fn.get("parameters") if isinstance(fn.get("parameters"), dict) else fn
    if not isinstance(params, dict):
        return [], []

    missing: List[str] = []
    type_errors: List[str] = []

    if params.get("type") == "object" and not isinstance(obj, dict):
        return list(params.get("required") or []), [f"root: expected object, got {type(obj).__name__}"]

    if not isinstance(obj, dict):
        return missing, type_errors

    for key in params.get("required") or ():
        k = str(key)
        if k not in obj or obj[k] is None:
            missing.append(k)

    props = params.get("properties") if isinstance(params.get("properties"), dict) else {}
    for key, spec in props.items():
        if key not in obj or obj[key] is None or not isinstance(spec, dict):
            continue
        expected = spec.get("type")
        if isinstance(expected, str) and expected in _TYPE_CHECKERS:
            val = obj[key]
            # In Python bool is a subclass of int; reject bool for int/number.
            if expected in ("integer", "number") and isinstance(val, bool):
                type_errors.append(f"{key}: expected {expected}, got bool")
            elif not isinstance(val, _TYPE_CHECKERS[expected]):
                type_errors.append(f"{key}: expected {expected}, got {type(val).__name__}")

    return missing, type_errors


def ollama_format_schema(schema: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Extract a clean JSON Schema dict suitable for Ollama's ``format`` parameter."""
    if not isinstance(schema, dict):
        return None
    fn = schema.get("function") if isinstance(schema.get("function"), dict) else schema
    params = fn.get("parameters") if isinstance(fn.get("parameters"), dict) else fn
    if isinstance(params, dict) and (params.get("type") or params.get("properties")):
        return params
    return None


def build_json_retry_instruction(
    label: str,
    missing_fields: List[str],
    schema: Optional[Dict[str, Any]] = None,
    type_errors: Optional[List[str]] = None,
    error: Optional[str] = None,
) -> str:
    """Build a single-line corrective prompt instruction for a retry-once loop."""
    if missing_fields:
        return format_missing_arg_hint(label, missing_fields, schema) + " Reply with ONLY valid JSON."
    if type_errors:
        return f"Invalid field type(s) for '{label}': {', '.join(type_errors)}. Reply with ONLY valid JSON."
    if error:
        return f"Output was not valid JSON ({error}). Reply with ONLY a single valid JSON object."
    return f"Reply with ONLY a single valid JSON object matching '{label}'."


def repair_and_validate_json(
    raw_text: str,
    schema: Optional[Dict[str, Any]] = None,
    *,
    label: str = "response",
) -> JsonRepairResult:
    """Strip think blocks/fences/trailing prose, repair JSON, and validate required fields."""
    no_think = strip_thinking_blocks(raw_text)
    unfenced = strip_markdown_fences(no_think)
    candidate, prose = extract_first_json_object(unfenced)
    if candidate is None:
        err = "no JSON object found"
        return JsonRepairResult(
            ok=False,
            error=err,
            retry_hint=build_json_retry_instruction(label, [], schema, error=err),
        )

    had_wrapper_noise = bool(prose) or (unfenced != no_think) or (no_think != str(raw_text or "").strip())
    parsed: Any = None
    repaired = had_wrapper_noise
    raw_used = candidate
    try:
        parsed = json.loads(candidate)
    except json.JSONDecodeError as first_err:
        fixed = repair_json_text(candidate)
        try:
            parsed = json.loads(fixed)
            repaired = True
            raw_used = fixed
        except json.JSONDecodeError:
            err = f"{first_err.msg} at pos {first_err.pos}"
            return JsonRepairResult(
                ok=False,
                raw_json=candidate,
                repaired=False,
                error=err,
                retry_hint=build_json_retry_instruction(label, [], schema, error=err),
            )

    missing, type_errors = validate_json_schema_fields(parsed, schema)
    if missing or type_errors:
        return JsonRepairResult(
            ok=False,
            data=parsed,
            raw_json=raw_used,
            repaired=repaired,
            missing_fields=missing,
            type_errors=type_errors,
            error="schema validation failed",
            retry_hint=build_json_retry_instruction(label, missing, schema, type_errors=type_errors),
        )

    return JsonRepairResult(
        ok=True,
        data=parsed,
        raw_json=raw_used,
        repaired=repaired,
    )


def repair_or_retry_once(
    raw_text: str,
    retry_fn: Callable[[str, Optional[Dict[str, Any]]], str],
    schema: Optional[Dict[str, Any]] = None,
    *,
    label: str = "response",
) -> Tuple[JsonRepairResult, bool]:
    """Validate/repair ``raw_text``, calling ``retry_fn(hint, ollama_format)`` at most once."""
    first = repair_and_validate_json(raw_text, schema=schema, label=label)
    if first.ok:
        return first, False
    fmt = ollama_format_schema(schema)
    hint = first.retry_hint or build_json_retry_instruction(label, first.missing_fields, schema, error=first.error)
    retried_text = retry_fn(hint, fmt)
    second = repair_and_validate_json(retried_text, schema=schema, label=label)
    return second, True


_FALSE_SUCCESS_CLAIM_RE = re.compile(
    r"\b(?:yes[,.\s]+(?:it|the file|that file)?\s*exists?|no[,.\s]+(?:it|the file|that file)?\s*(?:does not|doesn't)\s+exist"
    r"|i(?:'ve| have)\s+(?:checked|read|verified|opened|inspected|found|run)"
    r"|the\s+(?:file|output|command|result|version|branch)\s+(?:contains|shows|is|exists?))\b",
    re.IGNORECASE,
)


def needs_tool_retry_guardrail(
    prompt: str,
    response_text: str,
    executed_tool_count: int,
    tool_names: Optional[List[str]] = None,
) -> Optional[str]:
    """Return a single-shot corrective retry hint when a model claims tool results without calling a tool.

    Strictly returns ``None`` if at least one tool already ran, the prompt is
    strictly JSON-only / schema-constrained, does not require a tool, or the
    response is an honest refusal/error.
    """
    if executed_tool_count > 0:
        return None
    if is_json_only_request(prompt):
        return None
    from zelyr.engine.edge_profile import edge_should_attach_tools

    if not edge_should_attach_tools(prompt):
        return None
    text = strip_thinking_blocks(response_text).strip()
    if not text:
        return None
    low = text.lower()
    if any(
        w in low
        for w in ("cannot ", "can't ", "unable to", "not available", "no access", "disconnected", "missing", "does not exist")
    ):
        return None
    if not _FALSE_SUCCESS_CLAIM_RE.search(text):
        return None
    names = ", ".join(tool_names[:3]) if tool_names else "manage_workspace_file, execute_command"
    return (
        f"You answered without running a tool. Call one of [{names}] first to verify actual state, "
        "then reply concisely using the tool output."
    )
