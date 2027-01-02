"""Headless unit tests for Anthropic tool calling in HybridFederationClient."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from zelyr.llm.federation_client import HybridFederationClient


def _make_client() -> HybridFederationClient:
    client = HybridFederationClient.__new__(HybridFederationClient)
    client.budget_mgr = MagicMock()
    client._client = SimpleNamespace(messages=SimpleNamespace(create=AsyncMock()))
    return client


SAMPLE_SCHEMA = [
    {
        "type": "function",
        "function": {
            "name": "manage_workspace_file",
            "description": "Read a workspace file.",
            "parameters": {
                "type": "object",
                "properties": {"action": {"type": "string"}, "path": {"type": "string"}},
                "required": ["action", "path"],
            },
        },
    }
]


def test_single_tool_call_mapping() -> None:
    client = _make_client()
    fake_resp = SimpleNamespace(
        content=[
            SimpleNamespace(type="text", text="Reading pyproject.toml"),
            SimpleNamespace(
                type="tool_use",
                id="toolu_01",
                name="manage_workspace_file",
                input={"action": "read", "path": "pyproject.toml"},
            ),
        ],
        stop_reason="tool_use",
        usage=SimpleNamespace(input_tokens=42, output_tokens=18),
    )
    client._client.messages.create.return_value = fake_resp

    res = client.chat_with_tools(
        [{"role": "system", "content": "Be concise."}, {"role": "user", "content": "Read pyproject.toml"}],
        SAMPLE_SCHEMA,
    )
    assert res["content"] == "Reading pyproject.toml"
    assert res["stop_reason"] == "tool_use"
    assert len(res["tool_calls"]) == 1
    tc = res["tool_calls"][0]
    assert tc["id"] == "toolu_01"
    assert tc["function"]["name"] == "manage_workspace_file"
    assert json.loads(tc["function"]["arguments"]) == {"action": "read", "path": "pyproject.toml"}
    client.budget_mgr.log_usage.assert_called_once()

    sent = client._client.messages.create.call_args.kwargs
    assert sent["tools"][0]["name"] == "manage_workspace_file"
    assert "input_schema" in sent["tools"][0]
    assert "Be concise." in sent["system"]


def test_multiturn_tool_result_merging() -> None:
    sys_p, msgs = HybridFederationClient._to_anthropic_messages(
        [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "check two files"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "t1", "type": "function", "function": {"name": "read", "arguments": '{"path": "a.py"}'}},
                    {"id": "t2", "type": "function", "function": {"name": "read", "arguments": '{"path": "b.py"}'}},
                ],
            },
            {"role": "tool", "tool_call_id": "t1", "content": "alpha"},
            {"role": "tool", "tool_call_id": "t2", "content": "beta"},
        ]
    )
    assert sys_p.strip() == "sys"
    assert msgs[1]["role"] == "assistant"
    assert [b["type"] for b in msgs[1]["content"]] == ["tool_use", "tool_use"]
    # Consecutive tool results must be merged into one user message.
    assert msgs[2]["role"] == "user"
    assert len(msgs[2]["content"]) == 2
    assert msgs[2]["content"][0]["tool_use_id"] == "t1"
    assert msgs[2]["content"][1]["tool_use_id"] == "t2"


def test_plain_text_and_malformed_responses() -> None:
    client = _make_client()
    client._client.messages.create.return_value = SimpleNamespace(
        content=[SimpleNamespace(type="text", text="All done.")],
        stop_reason="end_turn",
        usage=SimpleNamespace(input_tokens=10, output_tokens=5),
    )
    ok = client.chat_with_tools([{"role": "user", "content": "hi"}], SAMPLE_SCHEMA)
    assert ok == {"content": "All done.", "tool_calls": [], "stop_reason": "end_turn"}

    # Malformed response (missing/non-list content, tool_use without name) never crashes.
    malformed = SimpleNamespace(content=[{"type": "tool_use", "input": "bad"}, {"type": "text", "text": "ok"}], stop_reason=None)
    parsed = HybridFederationClient._parse_anthropic_tool_response(malformed)
    assert parsed["content"] == "ok"
    assert parsed["tool_calls"] == []

    unconfigured = HybridFederationClient.__new__(HybridFederationClient)
    unconfigured._client = None
    unconfigured.budget_mgr = MagicMock()
    with pytest.raises(ValueError, match="not configured"):
        unconfigured.chat_with_tools([{"role": "user", "content": "hi"}], SAMPLE_SCHEMA)
