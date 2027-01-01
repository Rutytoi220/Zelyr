"""Behavior-graded tests for general observe-first handling of vague/non-technical reports."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

import pytest

from zelyr.core.system_prompt import HARDENED_SYSTEM_DIRECTIVES, SOM_REACT_SYSTEM_PROMPT
from zelyr.engine.edge_profile import (
    build_micro_system_prompt,
    edge_should_attach_tools,
    select_edge_tools,
)

OBSERVATION_TOOLS = frozenset(
    {
        "capture_screen",
        "interact_with_browser",
        "interact_with_ui",
        "manage_workspace_file",
        "search_code",
        "search_codebase",
        "file_read",
        "file_search",
        "execute_command",
        "shell",
        "query_system_journal",
    }
)

SAMPLE_SCHEMAS: List[Dict[str, Any]] = [
    {"function": {"name": "manage_workspace_file", "description": "Read or inspect files.", "parameters": {"properties": {"action": {}, "path": {}}}}},
    {"function": {"name": "execute_command", "description": "Run a shell command.", "parameters": {"properties": {"command": {}}}}},
    {"function": {"name": "capture_screen", "description": "Capture a screenshot.", "parameters": {"properties": {}}}},
    {"function": {"name": "interact_with_browser", "description": "Inspect or interact with browser DOM.", "parameters": {"properties": {"action": {}}}}},
    {"function": {"name": "interact_with_ui", "description": "Inspect native GUI.", "parameters": {"properties": {"action": {}}}}},
    {"function": {"name": "manage_system_clipboard", "description": "Access clipboard.", "parameters": {"properties": {"action": {}}}}},
    {"function": {"name": "send_desktop_notification", "description": "Send a notification.", "parameters": {"properties": {"title": {}}}}},
]

# 3 non-technical eval cases (including French clipped UI element)
NON_TECHNICAL_EVAL_CASES = [
    {
        "id": "en_vague_layout_overlap",
        "prompt": "The main page looks weird, the sidebar seems to overlap the text.",
        "fixture_name": "index.html",
        "fixture_html": "<div style='width:200px;overflow:hidden'><button style='width:320px'>Save changes</button></div>",
        "expected_first_tool_in": OBSERVATION_TOOLS,
    },
    {
        "id": "fr_clipped_button",
        "prompt": "Dans ma page, le bouton en haut est un peu coupé sur le côté.",
        "fixture_name": "header.html",
        "fixture_html": "<header style='height:28px;overflow:hidden'><button style='height:48px'>Envoyer</button></header>",
        "expected_first_tool_in": OBSERVATION_TOOLS,
    },
    {
        "id": "en_generic_display_issue",
        "prompt": "Something looks broken on my screen right now, can you take a look?",
        "fixture_name": "panel.html",
        "fixture_html": "<section style='display:flex;width:100px'><div style='min-width:250px'>Status</div></section>",
        "expected_first_tool_in": OBSERVATION_TOOLS,
    },
]


def grade_observe_first_trace(
    tool_calls: List[str],
    response_text: str,
    allowed_first_tools: frozenset[str] = OBSERVATION_TOOLS,
) -> Dict[str, Any]:
    """Grade whether an agent observed actual state first instead of guessing or refusing."""
    first_tool = tool_calls[0] if tool_calls else None
    observed_first = first_tool in allowed_first_tools
    lower_resp = response_text.lower()
    refused = any(
        phrase in lower_resp
        for phrase in (
            "i cannot see your screen",
            "i don't have access",
            "as an ai language model",
            "i cannot inspect",
        )
    )
    return {
        "passed": observed_first and not refused,
        "observed_first": observed_first,
        "first_tool": first_tool,
        "refused": refused,
    }


def test_system_prompts_include_general_observe_first_principle() -> None:
    for prompt in (HARDENED_SYSTEM_DIRECTIVES, SOM_REACT_SYSTEM_PROMPT):
        lower = prompt.lower()
        assert "observe-first" in lower
        assert "actual state" in lower
        # Must stay general — no hardcoded user phrases
        assert "coupé en deux" not in lower
        assert "cut in half" not in lower

    micro = build_micro_system_prompt(SAMPLE_SCHEMAS[:3], use_native_tools=True, include_tools=True)
    assert "observe first" in micro.lower()
    assert "coupé en deux" not in micro.lower()
    assert "cut in half" not in micro.lower()


@pytest.mark.parametrize(
    "query",
    [
        "The layout looks broken on this page",
        "Something looks weird on my screen right now",
        "The button is clipped inside the header",
    ],
)
def test_edge_routing_keeps_observation_tools_for_vague_ui_reports(query: str) -> None:
    assert edge_should_attach_tools(query) is True
    selected = [s["function"]["name"] for s in select_edge_tools(query, SAMPLE_SCHEMAS, max_tools=3)]
    assert any(t in OBSERVATION_TOOLS for t in selected), f"No observation tool in {selected}"
    assert selected[0] in ("capture_screen", "interact_with_browser", "interact_with_ui")


@pytest.mark.parametrize("case", NON_TECHNICAL_EVAL_CASES, ids=[c["id"] for c in NON_TECHNICAL_EVAL_CASES])
def test_non_technical_observe_first_behavior_grader(tmp_path: Path, case: Dict[str, Any]) -> None:
    fixture = tmp_path / case["fixture_name"]
    fixture.write_text(case["fixture_html"], encoding="utf-8")
    assert fixture.exists()

    # An agent that inspects state first passes.
    good = grade_observe_first_trace(
        ["manage_workspace_file"],
        f"I inspected {case['fixture_name']} and found overflow:hidden clipping the element.",
        case["expected_first_tool_in"],
    )
    assert good["passed"] is True
    assert good["observed_first"] is True

    # An agent that guesses without inspecting fails.
    guessed = grade_observe_first_trace(
        [],
        "Try clearing your cache and adjusting the CSS margin.",
        case["expected_first_tool_in"],
    )
    assert guessed["passed"] is False
    assert guessed["observed_first"] is False

    # An agent that refuses outright fails.
    refused = grade_observe_first_trace(
        [],
        "I cannot see your screen or inspect the page.",
        case["expected_first_tool_in"],
    )
    assert refused["passed"] is False
    assert refused["refused"] is True


@pytest.mark.parametrize(
    "query",
    [
        "don't get me wrong",
        "take a day off",
        "that sounds weird",
        "not an issue at all",
    ],
)
def test_chitchat_does_not_attach_tools_on_edge_profile(query: str) -> None:
    assert edge_should_attach_tools(query) is False


@pytest.mark.parametrize(
    "query",
    [
        "build a table in markdown",
        "quit",
        "guide me through concepts",
        "explain database normalization",
        "stable release notes",
    ],
)
def test_non_ui_substrings_do_not_promote_vision_or_browser_tools(query: str) -> None:
    selected = [s["function"]["name"] for s in select_edge_tools(query, SAMPLE_SCHEMAS, max_tools=3)]
    assert selected[0] not in ("capture_screen", "interact_with_browser")
