"""Unit tests for tiny-model tool diet, compact schemas, and 1-line error hints."""

from __future__ import annotations

import json

import pytest

from zelyr.engine.tool_diet import (
    compact_tool_schema,
    format_missing_arg_hint,
    select_tools_for_goal,
    should_use_compact_mode,
)


def _fake_schema(name: str, desc: str = "Long verbose description. More details here.") -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": desc,
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["read", "write"], "description": "Action to run. Very long text."},
                    "path": {"type": "string", "description": "Relative path inside workspace."},
                },
                "required": ["action"],
            },
        },
    }


ALL_FAKE = [
    _fake_schema("manage_workspace_file"),
    _fake_schema("shell"),
    _fake_schema("search_code"),
    _fake_schema("interact_with_browser"),
    _fake_schema("web_search"),
    _fake_schema("fetch_web_page"),
    _fake_schema("manage_desktop_window"),
    _fake_schema("desktop_control"),
    _fake_schema("capture_screen"),
    _fake_schema("configure_zelyr"),
    _fake_schema("manage_media_playback"),
    _fake_schema("query_system_journal"),
]


class TestCompactModeDetection:
    @pytest.mark.parametrize("model", ["qwen3:0.6b", "llama3.2:1b", "qwen2.5:1.5b", "qwen3:1.7b", "qwen3.5:2b"])
    def test_tiny_models_auto_enable_compact_mode(self, model: str, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ZELYR_COMPACT_TOOLS", raising=False)
        assert should_use_compact_mode(model) is True

    @pytest.mark.parametrize("model", ["qwen4-35b-a3b-compact", "qwen3:8b", "gpt-4o"])
    def test_larger_models_unaffected_unless_explicit(self, model: str, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ZELYR_COMPACT_TOOLS", raising=False)
        assert should_use_compact_mode(model) is False
        assert should_use_compact_mode(model, explicit=True) is True


class TestSelectToolsForGoal:
    def test_coding_browser_desktop_wiring_subsets_are_bounded(self) -> None:
        c_names = [s["function"]["name"] for s in select_tools_for_goal("Fix bug in server.py and run pytest", ALL_FAKE, max_tools=6)]
        assert len(c_names) <= 6 and "manage_workspace_file" in c_names and "shell" in c_names

        b_names = [s["function"]["name"] for s in select_tools_for_goal("Open http://127.0.0.1:8000 in browser and click submit", ALL_FAKE, max_tools=6)]
        assert len(b_names) <= 6 and "interact_with_browser" in b_names

        d_names = [s["function"]["name"] for s in select_tools_for_goal("Focus window and take a desktop screenshot on DP-1", ALL_FAKE, max_tools=6)]
        assert len(d_names) <= 6 and "manage_desktop_window" in d_names and "desktop_control" in d_names

        w_names = [s["function"]["name"] for s in select_tools_for_goal("Wire ui.send.clicked to play firework sound", ALL_FAKE, max_tools=6)]
        assert len(w_names) <= 6 and "configure_zelyr" in w_names

    def test_cross_domain_goal_includes_both_browser_and_desktop(self) -> None:
        picked = [
            s["function"]["name"]
            for s in select_tools_for_goal(
                "Focus the window on desktop, then open the browser tab and click submit",
                ALL_FAKE,
                max_tools=6,
            )
        ]
        assert len(picked) <= 6
        assert "interact_with_browser" in picked
        assert "manage_desktop_window" in picked

    def test_plugin_catalog_file_lookup_avoids_alphabetical_fallback(self) -> None:
        plugin_like = [
            _fake_schema("capture_screen"),
            _fake_schema("configure_zelyr"),
            _fake_schema("delegate_subtask"),
            _fake_schema("execute_command"),
            _fake_schema("git_workspace"),
            _fake_schema("manage_workspace_file"),
            _fake_schema("search_code"),
        ]
        picked_cfg = [
            s["function"]["name"]
            for s in select_tools_for_goal("Read version from config.toml", plugin_like, max_tools=3)
        ]
        assert "manage_workspace_file" in picked_cfg
        assert "configure_zelyr" not in picked_cfg
        assert "capture_screen" not in picked_cfg

        picked_py = [
            s["function"]["name"]
            for s in select_tools_for_goal("Check if tests/sample.py exists", plugin_like, max_tools=3)
        ]
        assert "manage_workspace_file" in picked_py
        assert "execute_command" in picked_py


class TestCompactionAndHints:
    def test_compact_schema_truncates_descriptions(self) -> None:
        long_desc = "First sentence. " + ("Very verbose filler words. " * 20)
        raw = _fake_schema("demo", desc=long_desc)
        comp = compact_tool_schema(raw)
        assert len(json.dumps(comp)) < len(json.dumps(raw))
        assert comp["function"]["description"] == "First sentence."

    def test_missing_arg_hint_is_one_line_with_example(self) -> None:
        hint = format_missing_arg_hint("manage_workspace_file", ["action", "path"], _fake_schema("manage_workspace_file"))
        assert "\n" not in hint
        assert "action" in hint and "path" in hint
        assert "Example:" in hint
        assert '"read"' in hint
