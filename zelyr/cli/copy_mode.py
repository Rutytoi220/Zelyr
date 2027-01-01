"""Shared helpers for the ``Copy Mode`` transcript feature.

A *turn transcript* is a structured record of one completed assistant turn::

    {
        "user": "...",
        "thinking": "...",
        "tools": [
            {"tool_name": "execute_command", "summary": "ls -la", "output": "..."},
        ],
        "response": "...",
    }

``format_turn_transcript`` renders either just the clean assistant response
(``response`` mode) or the complete turn including every tool invocation and
its output (``all`` mode).
"""

from __future__ import annotations

import json
from typing import Any, Iterable

COPY_MODE_RESPONSE = "response"
COPY_MODE_ALL = "all"

COPY_MODE_LABELS = {
    COPY_MODE_RESPONSE: "Response only",
    COPY_MODE_ALL: "Everything (incl. tools)",
}

_ALL_ALIASES = {
    "all",
    "everything",
    "full",
    "tools",
    "everything (incl. tools)",
    "everything (including tools)",
}


def normalize_copy_mode(value: Any) -> str:
    """Normalize a user/config supplied copy mode to ``response`` or ``all``."""
    text = str(value or "").strip().lower()
    if text in _ALL_ALIASES:
        return COPY_MODE_ALL
    return COPY_MODE_RESPONSE


def copy_mode_label(value: Any) -> str:
    """Return the human-facing label for a copy mode value."""
    return COPY_MODE_LABELS[normalize_copy_mode(value)]


def _stringify_output(value: Any, limit: int = 8000) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        try:
            text = json.dumps(value, ensure_ascii=False, indent=2)
        except Exception:
            text = str(value)
    else:
        text = str(value)
    text = text.strip()
    if len(text) > limit:
        text = text[: max(0, limit - 1)].rstrip() + "…"
    return text


def _summary_for_event(event: dict[str, Any]) -> str:
    summary = str(event.get("summary") or "").strip()
    if summary:
        return summary
    arguments = event.get("arguments")
    if isinstance(arguments, (dict, list)):
        try:
            return json.dumps(arguments, ensure_ascii=False, separators=(",", ":"))
        except Exception:
            return str(arguments)
    return str(arguments or "").strip()


def format_tool_event(event: dict[str, Any]) -> str:
    """Render one tool event as ``[Tool] name: summary`` + output."""
    name = str(event.get("tool_name") or event.get("name") or "unknown")
    summary = _summary_for_event(event)
    header = f"[Tool] {name}"
    if summary:
        header += f": {summary}"
    output = _stringify_output(event.get("output"))
    if output:
        return f"{header}\n{output}"
    return header


def format_turn_transcript(turn: dict[str, Any], mode: Any = COPY_MODE_RESPONSE) -> str:
    """Format a structured turn according to the configured copy mode."""
    response_mode = normalize_copy_mode(mode)
    response = str(turn.get("response") or "").strip()
    if response_mode == COPY_MODE_RESPONSE:
        return response

    blocks: list[str] = []
    user = str(turn.get("user") or "").strip()
    if user:
        blocks.append(f"You: {user}")

    thinking = str(turn.get("thinking") or "").strip()
    if thinking:
        blocks.append(f"[Thinking]\n{thinking}")

    tools: Iterable[Any] = turn.get("tools") or []
    for event in tools:
        if isinstance(event, dict):
            blocks.append(format_tool_event(event))
        elif event:
            blocks.append(f"[Tool] {event}")

    if response:
        blocks.append(f"Zelyr: {response}")

    return "\n\n".join(blocks)
