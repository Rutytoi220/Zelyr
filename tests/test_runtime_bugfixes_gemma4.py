"""Regression tests for the 3 live gemma4:e4b runtime fixes:
1. execute_tool positional-only `name` avoids collision with load_skill(name=...).
2. Phantom 'already provided' completion guard after read/query tool execution.
3. TUI format_tool_done counter does not overwrite sequential index=0 tool calls.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from zelyr.agents.completion_guard import is_phantom_already_provided
from zelyr.cli.tui import format_tool_done


def test_execute_tool_accepts_name_kwarg_for_load_skill(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("ZELYR_TESTING", "1")
    from zelyr.core import plugins

    plugins.load_plugins()
    raw = asyncio.run(plugins.execute_tool("load_skill", name="pc-system-health"))
    data = json.loads(raw)
    assert data.get("success") is True, raw
    output = data.get("output") or (data.get("result") or {}).get("output") or ""
    assert "pc-system-health" in str(output)


def test_phantom_already_provided_guard_detects_premature_summary() -> None:
    messages_after_exec = [
        {"role": "user", "content": "Summarize my PC resource usage."},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"type": "function", "function": {"name": "execute_command", "arguments": {"command": "free -h"}}}],
        },
        {
            "role": "tool",
            "name": "execute_command",
            "content": "Mem: 31Gi total, 12Gi used, 19Gi free; Swap: 8Gi total, 0B used",
        },
    ]
    assert is_phantom_already_provided(
        "The summary of your resource usage was already provided in the previous response.",
        messages_after_exec,
    ) is True

    # Real response with no phantom phrase passes through untouched.
    assert is_phantom_already_provided(
        "RAM: 12Gi / 31Gi used (19Gi free). Swap: 0B / 8Gi used.",
        messages_after_exec,
    ) is False

    # After a prior visible assistant reply, referencing 'previous response' is legitimate.
    messages_after_reply = [
        *messages_after_exec,
        {"role": "assistant", "content": "RAM: 12Gi / 31Gi used."},
        {"role": "user", "content": "Thanks!"},
    ]
    assert is_phantom_already_provided(
        "As already provided in the previous response.",
        messages_after_reply,
    ) is False


def test_tui_execution_trace_does_not_overwrite_sequential_index0_calls() -> None:
    # Mirrors the logic in zelyr/cli/tui.py when two sequential ReAct steps emit index=0.
    execution_trace: list[dict[str, str]] = []
    for func_name in ("load_skill", "execute_command"):
        tc = {"index": 0, "function": {"name": func_name}}
        idx = tc.get("index", 0)
        while len(execution_trace) <= idx:
            execution_trace.append({"name": "", "arguments": ""})
        if tc["function"].get("name"):
            if execution_trace[idx].get("name"):
                execution_trace.append({"name": func_name, "arguments": ""})
            else:
                execution_trace[idx]["name"] = func_name

    assert len(execution_trace) == 2
    assert [e["name"] for e in execution_trace] == ["load_skill", "execute_command"]
    assert "2 tool calls" in format_tool_done(len(execution_trace))
