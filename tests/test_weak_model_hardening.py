"""Focused unit tests for weak/small-model hardening across parser, edge routing, and tool errors."""

from __future__ import annotations

import pytest

from zelyr.agents.fallback_parser import FallbackToolParser, _strip_trailing_commas
from zelyr.engine.edge_profile import build_micro_system_prompt, select_edge_tools
from zelyr.tools.workspace_file import ManageWorkspaceFileTool


class TestLenientToolCallRepair:
    def test_strip_trailing_commas_preserves_quoted_strings(self) -> None:
        raw = '{"name": "execute_command", "arguments": {"command": "echo a, }",},}'
        repaired = _strip_trailing_commas(raw)
        assert '"echo a, }"' in repaired
        assert repaired.endswith("}}")

    def test_markdown_fence_with_trailing_comma_is_repaired(self) -> None:
        text = (
            "I will inspect the directory.\n"
            "```json\n"
            '{"name": "execute_command", "arguments": {"command": "ls -la",},}\n'
            "```\n"
        )
        calls = FallbackToolParser.parse_tool_calls(
            text,
            known_tools={"execute_command", "manage_workspace_file"},
        )
        assert len(calls) == 1
        assert calls[0].name == "execute_command"
        assert calls[0].arguments["command"] == "ls -la"

    def test_xml_tag_with_trailing_comma_is_repaired(self) -> None:
        text = (
            '<tool_call>\n'
            '{"name": "manage_workspace_file", "arguments": {"action": "read", "path": "data.txt",},}\n'
            '</tool_call>'
        )
        calls = FallbackToolParser.parse_tool_calls(
            text,
            known_tools={"execute_command", "manage_workspace_file"},
        )
        assert len(calls) == 1
        assert calls[0].name == "manage_workspace_file"
        assert calls[0].arguments["action"] == "read"
        assert calls[0].arguments["path"] == "data.txt"

    def test_unknown_tool_still_rejected_with_trailing_comma(self) -> None:
        text = '```json\n{"name": "totally_fake_tool", "arguments": {"x": 1,},}\n```'
        calls = FallbackToolParser.parse_tool_calls(
            text,
            known_tools={"execute_command", "manage_workspace_file"},
        )
        assert calls == []


class TestEdgeToolSelectionAndPrompt:
    @pytest.mark.parametrize(
        "query",
        [
            "Create a file named hello.txt containing the exact text zelyr-ok-42",
            "Read the file data.txt and reply with the exact value of SECRET_VALUE",
            "Fix the bug in calc.py so add(a, b) returns a + b",
        ],
    )
    def test_select_edge_tools_prioritizes_real_registered_file_and_shell_tools(self, query: str) -> None:
        schemas = [
            {"function": {"name": "interact_with_browser", "description": "Browser"}},
            {"function": {"name": "manage_desktop_window", "description": "Window"}},
            {"function": {"name": "delegate_subtask", "description": "Subtask"}},
            {"function": {"name": "git_workspace", "description": "Git"}},
            {"function": {"name": "search_code", "description": "Search code"}},
            {"function": {"name": "execute_command", "description": "Run shell command"}},
            {"function": {"name": "manage_workspace_file", "description": "Read/write/patch files"}},
        ]
        selected = select_edge_tools(query, schemas, max_tools=3)
        names = [s["function"]["name"] for s in selected]
        assert names[0] == "manage_workspace_file"
        assert names[1] == "execute_command"
        assert "interact_with_browser" not in names
        assert "manage_desktop_window" not in names

    def test_micro_system_prompt_is_concise_and_actionable(self) -> None:
        schemas = [
            {
                "function": {
                    "name": "manage_workspace_file",
                    "description": "Read, write, or patch files.",
                    "parameters": {"properties": {"action": {}, "path": {}, "content": {}}},
                }
            },
            {
                "function": {
                    "name": "execute_command",
                    "description": "Run a shell command.",
                    "parameters": {"properties": {"command": {}}},
                }
            },
        ]
        prompt = build_micro_system_prompt(schemas, use_native_tools=True, no_think=True, include_tools=True)
        assert prompt.startswith("/no_think\n")
        assert "manage_workspace_file" in prompt
        assert "execute_command" in prompt
        assert "never start an interactive REPL" in prompt


class TestActionableWorkspaceFileErrors:
    @pytest.mark.parametrize(
        ("action", "expected_snippet"),
        [
            ("write", '"action": "write", "path": "<file>"'),
            ("patch", '"action": "patch", "path": "<file>"'),
            ("rollback", '"action": "rollback", "path": "<file>"'),
        ],
    )
    def test_missing_path_returns_example_schema(self, action: str, expected_snippet: str) -> None:
        import asyncio

        tool = ManageWorkspaceFileTool()
        result = asyncio.run(tool.execute(action=action, content="hello"))
        assert result.success is False
        assert "Example:" in str(result.error)
        assert expected_snippet in str(result.error)
