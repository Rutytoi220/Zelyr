"""Deterministic grounded completion guard & step-limit summary synthesis."""

from __future__ import annotations

import re
from typing import Any, Mapping, Optional, Sequence, Tuple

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

_READ_QUERY_TOOLS = frozenset({
    "execute_command",
    "run_command",
    "run_shell",
    "shell",
    "bash",
    "query_system_journal",
    "manage_workspace_file",
    "read_file",
    "file_read",
    "search_code",
    "search_codebase",
    "inspect_network",
})

_PHANTOM_ALREADY_PROVIDED_RE = re.compile(
    r"\b(?:"
    r"already\s+(?:provided|answered|summarized|shown|displayed|given|shared|presented|listed)"
    r"|(?:in|from)\s+the\s+(?:previous|prior|earlier)\s+(?:response|message|turn|answer|output)"
    r"|(?:as\s+)?(?:shown|provided|summarized|listed|displayed)\s+above"
    r"|see\s+(?:the\s+)?(?:previous|above|prior|earlier)"
    r")\b",
    re.IGNORECASE,
)


def is_phantom_already_provided(
    text: str,
    messages: Optional[Sequence[Mapping[str, Any]]] = None,
) -> bool:
    """Return True when the model claims the answer was 'already provided' right after a tool call.

    Only triggers when:
    1. ``text`` matches a phantom prior-output reference (and is concise, < 600 chars, so it
       doesn't falsely reject a real full summary that happens to say 'as shown above').
    2. The most recent ``role: "tool"`` message in ``messages`` (after any prior visible
       assistant text) came from a read/query tool and returned substantial output (>= 20 chars).
    """
    cleaned = str(text or "").strip()
    if not cleaned or len(cleaned) >= 600:
        return False
    if not _PHANTOM_ALREADY_PROVIDED_RE.search(cleaned):
        return False
    if not messages:
        return False
    for msg in reversed(messages):
        if not isinstance(msg, Mapping):
            continue
        role = str(msg.get("role") or "").lower()
        if role == "assistant" and not msg.get("tool_calls"):
            content = str(msg.get("content") or "").strip()
            if content:
                # A prior visible assistant message already existed after the tool call.
                return False
            continue
        if role == "tool":
            t_name = str(msg.get("name") or msg.get("tool_name") or "").strip().lower()
            t_content = str(msg.get("content") or "").strip()
            if t_name in _READ_QUERY_TOOLS and len(t_content) >= 20:
                return True
            if not t_name and len(t_content) >= 20:
                return True
            return False
    return False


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


_EXTERNAL_DELIVERY_RE = re.compile(
    r"\b(?:send|type|post|message|reply|paste|submit|deliver)\b[^.\n]{0,120}\b(?:to|in|on|into)\b"
    r"[^.\n]{0,80}\b(?:window|tab|browser|floorp|firefox|zen|chrome|chromium|gemini|chatgpt|discord|slack|telegram|whatsapp|email|mail|chat|website|site|page)\b",
    re.IGNORECASE,
)

_REAL_DELIVERY_TOOLS = frozenset({
    "interact_with_browser",
    "desktop_control",
    "desktop_automation",
    "keyboard_type",
    "som_type",
})


def is_external_message_delivery_prompt(prompt: str) -> bool:
    """Return True when the prompt asks to send/type/post a message into an external app/tab/site."""
    return bool(_EXTERNAL_DELIVERY_RE.search(str(prompt or "").strip()))


def apply_goal_substitution_guard(
    prompt: str,
    final_answer: str,
    tool_calls: Sequence[Mapping[str, Any]],
) -> Tuple[str, bool]:
    """Block ``send_desktop_notification`` from silently substituting for external message delivery.

    Returns ``(updated_text, triggered)``.
    """
    if not is_external_message_delivery_prompt(prompt):
        return str(final_answer or "").strip(), False

    used_notification = False
    delivered = False
    browser_failed = False

    for tc in tool_calls or ():
        if not isinstance(tc, Mapping):
            continue
        name = str(tc.get("name") or tc.get("tool") or "").strip().lower()
        ok = _is_tool_ok(tc)
        if name == "send_desktop_notification":
            used_notification = True
        elif name in _REAL_DELIVERY_TOOLS and ok:
            delivered = True
        elif name == "interact_with_browser" and not ok:
            browser_failed = True

    if used_notification and not delivered:
        reason = (
            "The browser automation bridge was unavailable (`BROWSER_UNAVAILABLE`), so I could not interact with the target tab/window."
            if browser_failed
            else "No browser or keyboard delivery tool succeeded on the target app/window."
        )
        return (
            f"I could not complete your request: {reason} "
            "Sending a local desktop notification (`send_desktop_notification`) does NOT deliver the message "
            "to the requested target, so the task is incomplete.",
            True,
        )

    return str(final_answer or "").strip(), False


_FALSE_BROWSER_ACCESS_RE = re.compile(
    r"\b(?:i\s+have\s+(?:full|direct|live|active)?\s*access\s+to\s+(?:the|your)\s+browser"
    r"|i\s+can\s+(?:directly\s+)?access\s+(?:the|your)\s+browser"
    r"|browser\s+bridge\s+is\s+connected)\b",
    re.IGNORECASE,
)


def apply_browser_access_contradiction_guard(
    final_answer: str,
    tool_calls: Sequence[Mapping[str, Any]],
    *,
    bridge_connected: Optional[bool] = None,
) -> Tuple[str, bool]:
    """Prevent claiming active browser access when the bridge is disconnected or returned BROWSER_UNAVAILABLE."""
    text = str(final_answer or "").strip()
    if not text or not _FALSE_BROWSER_ACCESS_RE.search(text):
        return text, False

    browser_unavailable = False
    for tc in tool_calls or ():
        if not isinstance(tc, Mapping):
            continue
        name = str(tc.get("name") or tc.get("tool") or "").strip().lower()
        if name == "interact_with_browser" and not _is_tool_ok(tc):
            browser_unavailable = True
            break

    is_disconnected = bridge_connected is False or browser_unavailable
    if not is_disconnected:
        return text, False

    from pathlib import Path

    ext_dir = (Path(__file__).resolve().parents[1] / "tools" / "extension").resolve()
    return (
        "Correction: the Zelyr Browser Bridge is currently DISCONNECTED (ws://127.0.0.1:41144 is not connected), "
        "so I do NOT have live browser access yet. "
        f"Load the local extension from {ext_dir}/manifest.json (Floorp/Firefox/Zen: about:debugging#/runtime/this-firefox; "
        "Chromium: chrome://extensions -> Load unpacked) and verify with `zelyr browser status`.",
        True,
    )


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
