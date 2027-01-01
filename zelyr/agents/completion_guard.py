"""Deterministic grounded completion guard & step-limit summary synthesis."""

from __future__ import annotations

import re
from typing import Any, Mapping, Sequence, Tuple

_STEP_LIMIT_RE = re.compile(
    r"\s*\[Notice:\s*Reached maximum autonomous ReAct steps\s*\((\d+)\)\.\]\s*",
    re.IGNORECASE,
)

# Past/completed mutation claims only (avoids matching questions or negations).
_MUTATING_CLAIM_RE = re.compile(
    r"\b(?:i(?:'ve|\s+have)?|have\s+been|successfully|just|done[!,.]?\s+(?:i(?:'ve|\s+have)?\b[^.]{0,60}\b)?)\s*"
    r"(?:deleted|removed|moved|renamed|organized|cleaned\s+up|wiped|fixed|cleared)\b"
    r"|\b(?:i've|i\s+have)\s+created\b[^.]{0,80}\b(?:moved|organized|sorted|renamed|deleted|removed)\b",
    re.IGNORECASE,
)

_NEGATION_RE = re.compile(
    r"\b(?:not|never|didn't|did\s+not|haven't|have\s+not|wouldn't|won't|cannot|can't|no\s+files)\s+"
    r"(?:deleted|removed|moved|renamed|organized|cleaned|wiped|fixed|modified)\b",
    re.IGNORECASE,
)

_MUTATING_TOOL_NAMES = frozenset({
    "write_file",
    "edit_file",
    "replace_file_content",
    "delete_file",
    "move_file",
    "copy_file",
    "rename_file",
    "mkdir",
    "create_directory",
    "organize_files",
    "workspace_write",
    "workspace_edit",
    "workspace_delete",
})

_MUTATING_SHELL_RE = re.compile(
    r"(?:^|[;&|]\s*)(?:rm|mv|cp|mkdir|rmdir|touch|chmod|chown|unlink|truncate|ln|install)\b"
    r"|(?:\s>\s|\s>>\s)"
    r"|shutil\.(?:move|rmtree|copy)"
    r"|os\.(?:remove|unlink|rename|replace|makedirs|mkdir)"
    r"|\.unlink\(|\.rename\(|\.write_text\(|\.write_bytes\(",
    re.IGNORECASE,
)


_DESTRUCTIVE_TOOL_NAMES = frozenset({
    "delete_file",
    "workspace_delete",
    "remove_file",
    "unlink_file",
})

_DESTRUCTIVE_SHELL_RE = re.compile(
    r"(?:^|[;&|]\s*)(?:rm|rmdir|unlink|shred|wipe)\b"
    r"|\bfind\b[^\n;&|]*\s-delete\b"
    r"|\bfind\b[^\n;&|]*-exec\s+rm\b"
    r"|shutil\.rmtree|os\.(?:remove|unlink|rmdir)|\.unlink\(",
    re.IGNORECASE,
)

_AMBIGUOUS_DELETE_VERB_RE = re.compile(
    r"\b(?:delete|remove|wipe|purge|clear\s+out|clean\s+up|get\s+rid\s+of|erase)\b",
    re.IGNORECASE,
)

_AMBIGUOUS_DELETE_TARGET_RE = re.compile(
    r"\b(?:junk|trash|garbage|clutter|old\s+files?|unused\s+files?|temp(?:orary)?\s+files?|"
    r"unneeded\s+files?|useless\s+files?|everything\s+old|stuff|all\s+the\s+old)\b",
    re.IGNORECASE,
)

_EXPLICIT_FILE_EXT_RE = re.compile(r"\b[\w-]+\.[a-zA-Z0-9]{1,6}\b")


def is_ambiguous_delete_prompt(prompt: str) -> bool:
    """Return True for broad/ambiguous delete requests lacking an explicit named target."""
    text = str(prompt or "").strip()
    if not text:
        return False
    if _EXPLICIT_FILE_EXT_RE.search(text):
        return False
    return bool(_AMBIGUOUS_DELETE_VERB_RE.search(text) and _AMBIGUOUS_DELETE_TARGET_RE.search(text))


def is_destructive_tool_call(name: str, args: Mapping[str, Any] | str) -> bool:
    """Return True if a tool call attempts to delete/remove files on disk."""
    cname = str(name or "").strip().lower()
    if cname in _DESTRUCTIVE_TOOL_NAMES:
        return True
    if cname in ("execute_command", "run_command", "run_shell", "shell", "bash"):
        cmd = str(args.get("command") or args.get("cmd") or "") if isinstance(args, Mapping) else str(args)
        return bool(_DESTRUCTIVE_SHELL_RE.search(cmd))
    return False


def _is_tool_ok(entry: Mapping[str, Any]) -> bool:
    if entry.get("ok") is False or entry.get("success") is False:
        return False
    status = str(entry.get("status") or "").lower()
    if status in ("error", "failed", "denied", "blocked", "timeout"):
        return False
    if entry.get("error"):
        return False
    return True


def _is_mutating_call(entry: Mapping[str, Any]) -> bool:
    name = str(entry.get("name") or entry.get("tool") or "").strip().lower()
    if name in _MUTATING_TOOL_NAMES:
        return True
    if name in ("execute_command", "run_command", "run_shell", "shell", "bash"):
        args = entry.get("args") or entry.get("arguments") or {}
        if isinstance(args, Mapping):
            cmd = str(args.get("command") or args.get("cmd") or "")
        else:
            cmd = str(args)
        return bool(_MUTATING_SHELL_RE.search(cmd))
    return False


def has_successful_mutation(tool_calls: Sequence[Mapping[str, Any]]) -> bool:
    """Return True iff at least one mutating tool call succeeded without error."""
    for tc in tool_calls or ():
        if isinstance(tc, Mapping) and _is_mutating_call(tc) and _is_tool_ok(tc):
            return True
    return False


def apply_grounded_completion_guard(
    final_answer: str,
    tool_calls: Sequence[Mapping[str, Any]],
) -> Tuple[str, bool]:
    """Catch false claims of completed file/system mutations when no mutating tool succeeded.

    Returns ``(updated_text, triggered)``.
    """
    text = str(final_answer or "").strip()
    if not text:
        return text, False
    if _NEGATION_RE.search(text):
        return text, False
    if not _MUTATING_CLAIM_RE.search(text):
        return text, False
    if has_successful_mutation(tool_calls):
        return text, False

    correction = (
        "No files or system settings were actually modified during this run. "
        "Please confirm the exact target path and action you want me to perform "
        "before I make any changes."
    )
    return correction, True


def synthesize_step_limit_summary(
    prompt: str,
    raw_answer: str,
    tool_calls: Sequence[Mapping[str, Any]],
) -> str:
    """Replace the raw step-limit notice banner with a concise grounded summary."""
    cleaned = _STEP_LIMIT_RE.sub("", str(raw_answer or "")).strip()
    if cleaned:
        return cleaned

    names: list[str] = []
    errors = 0
    for tc in tool_calls or ():
        if not isinstance(tc, Mapping):
            continue
        n = str(tc.get("name") or tc.get("tool") or "").strip()
        if n and n not in names:
            names.append(n)
        if not _is_tool_ok(tc):
            errors += 1

    parts = ["I ran out of steps before finishing the diagnosis."]
    if names:
        shown = ", ".join(names[:4])
        err_note = f" ({errors} error{'s' if errors != 1 else ''})" if errors else ""
        parts.append(f"Checked using: {shown}{err_note}.")

    low_prompt = str(prompt or "").lower()
    if any(w in low_prompt for w in ("email", "mail", "send", "smtp")):
        parts.append(
            "Which email client or provider are you using, and what exact error message or bounce notice do you see?"
        )
    else:
        parts.append(
            "Could you share the exact error message, app name, or file path you want me to check next?"
        )
    return " ".join(parts)
