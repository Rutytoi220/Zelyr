"""Tests for automatic 1B / edge runtime profile (zelyr.engine.edge_profile)."""

from __future__ import annotations

import json

import pytest

from zelyr.agents.fallback_parser import FallbackToolParser
from zelyr.config import ZelyrConfig
from zelyr.engine.edge_profile import (
    build_micro_system_prompt,
    compact_edge_observation,
    edge_should_attach_tools,
    resolve_edge_profile,
    select_edge_tools,
)


@pytest.mark.parametrize(
    "model_name,expected_edge",
    [
        ("llama3.2:1b", True),
        ("qwen3:0.6b", True),
        ("gemma3:1b", True),
        ("smollm2:135m", True),
        ("qwen3.5:4b", False),
        ("gemma4:e4b", False),
    ],
)
def test_edge_profile_auto_detection(model_name: str, expected_edge: bool) -> None:
    cfg = ZelyrConfig(ollama_model=model_name, edge_mode="auto")
    prof = resolve_edge_profile(model_name, config=cfg)
    assert prof.is_edge is expected_edge

    cfg_on = ZelyrConfig(ollama_model=model_name, edge_mode="on")
    assert resolve_edge_profile(model_name, config=cfg_on).is_edge is True

    cfg_off = ZelyrConfig(ollama_model=model_name, edge_mode="off")
    assert resolve_edge_profile(model_name, config=cfg_off).is_edge is False


def test_edge_profile_num_ctx_and_token_budget_ceiling() -> None:
    cfg = ZelyrConfig(ollama_model="llama3.2:1b", edge_mode="auto")
    assert cfg.get_effective_num_ctx() == 3072

    all_schemas = [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": f"Tool {name} for workspace and system operations.",
                "parameters": {
                    "type": "object",
                    "properties": {"query": {"type": "string"}, "command": {"type": "string"}},
                },
            },
        }
        for name in (
            ["execute_command", "read_file", "search_codebase", "web_search", "fetch_web_page"]
            + [f"extra_tool_{i}" for i in range(30)]
        )
    ]

    selected = select_edge_tools("check disk usage", all_schemas, max_tools=3)
    assert len(selected) == 3

    micro_prompt = build_micro_system_prompt(selected, use_native_tools=False, no_think=True)
    assert micro_prompt.startswith("/no_think\n")
    total_chars = len(micro_prompt) + len(json.dumps(selected))
    assert len(micro_prompt) < 1100
    assert total_chars < 3000  # < 750 estimated tokens

    meta_tools = {"details": {"parameter_size": "751.63M"}, "capabilities": ["completion", "tools"]}
    prof_tools = resolve_edge_profile("qwen3:0.6b", metadata=meta_tools, config=cfg)
    assert prof_tools.is_edge is True
    assert prof_tools.use_native_tools is True


def test_completion_only_1b_tag_extraction_and_observation_compaction() -> None:
    meta = {"details": {"parameter_size": "1.2B"}, "capabilities": ["completion"]}
    cfg = ZelyrConfig(ollama_model="custom-1b", edge_mode="auto")
    prof = resolve_edge_profile("custom-1b", metadata=meta, config=cfg)
    assert prof.is_edge is True
    assert prof.use_native_tools is False

    calls = FallbackToolParser.parse_tool_calls(
        "<shell>echo hello_1b</shell>",
        known_tools={"execute_command", "read_file", "web_search"},
    )
    assert len(calls) == 1
    assert calls[0].name == "execute_command"
    assert calls[0].arguments == {"command": "echo hello_1b"}

    long_out = "\n".join(f"line {i} " + ("x" * 30) for i in range(40))
    compacted = compact_edge_observation("execute_command", long_out, max_chars=600)
    assert len(compacted) <= 600
    assert "truncated" in compacted


def test_edge_error_observation_is_single_actionable_line() -> None:
    err = compact_edge_observation("read_file", "FileNotFoundError: missing.txt", is_error=True)
    assert err.startswith("[error] read_file:")
    assert "Fix:" in err
    assert len(err) <= 600


@pytest.mark.parametrize(
    "query,expected",
    [
        ("Reply with only the word PONG", False),
        ('[Active Window: title="agy", class="kitty", workspace=11]\nReply with only the word PONG', False),
        ("hi", False),
        ("yo", False),
        ("What is 2 + 2?", False),
        ("Explain what a closure is in 2 sentences", False),
        ("Write hi to hello.txt", True),
        ("List the files in this directory and summarize README.md in 2 short bullets", True),
        ("Check network DNS", True),
        ("Run pytest", True),
        ("Search the web for Python 3.12", True),
        ("Read notes.txt", True),
    ],
)
def test_edge_should_attach_tools_gating(query: str, expected: bool) -> None:
    assert edge_should_attach_tools(query) is expected


def test_micro_system_prompt_without_tools_is_minimal() -> None:
    prompt = build_micro_system_prompt([], use_native_tools=False, no_think=True, include_tools=False)
    assert prompt.startswith("/no_think\n")
    assert len(prompt) < 300
    assert "<shell>" not in prompt
    assert "execute_command" not in prompt
