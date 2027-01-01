"""Regression tests ensuring intermediate pre-tool prose is not concatenated into final replies."""

from __future__ import annotations

from typing import Any, AsyncIterator, Dict, List

import pytest

from zelyr.agents.native_orchestrator import NativeOrchestrator


def _make_orchestrator() -> NativeOrchestrator:
    orch = NativeOrchestrator()
    orch.allowed_tools = ["execute_command"]
    return orch


@pytest.mark.asyncio
async def test_generate_stream_drops_buffered_intermediate_text_when_tool_call_arrives() -> None:
    """When step 1 emits intermediate text + tool_calls and step 2 emits the final answer,
    only the final answer should be emitted as assistant content."""
    orch = _make_orchestrator()
    call_idx = {"n": 0}

    async def fake_stream_provider(payload: Dict[str, Any]) -> AsyncIterator[Dict[str, Any]]:
        call_idx["n"] += 1
        if call_idx["n"] == 1:
            # Step 1: short buffered prose + tool call in the same step
            yield {"choices": [{"delta": {"content": "Prelim advice."}}]}
            yield {
                "choices": [
                    {
                        "delta": {
                            "content": " Checking now.",
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {
                                        "name": "execute_command",
                                        "arguments": '{"command": "echo ok"}',
                                    },
                                }
                            ],
                        }
                    }
                ],
                "done_reason": "tool_calls",
            }
        else:
            # Step 2: final grounded synthesis
            yield {
                "choices": [{"delta": {"content": "Final summary: command returned ok."}}],
                "done_reason": "stop",
            }

    async def fake_tool_executor(name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        assert name == "execute_command"
        return {"status": "ok", "output": "ok\n"}

    tool_schemas = [
        {
            "type": "function",
            "function": {
                "name": "execute_command",
                "description": "Run a command",
                "parameters": {
                    "type": "object",
                    "properties": {"command": {"type": "string"}},
                    "required": ["command"],
                },
            },
        }
    ]

    payload: Dict[str, Any] = {
        "model": "mock-model",
        "messages": [{"role": "user", "content": "Run echo ok and summarize the result"}],
    }

    collected_content: List[str] = []
    saw_tool_call = False
    async for chunk in orch.generate_stream(
        payload,
        stream_provider=fake_stream_provider,
        tool_schemas=tool_schemas,
        tool_executor=fake_tool_executor,
        max_depth=4,
    ):
        delta = chunk.get("choices", [{}])[0].get("delta", {}) if isinstance(chunk, dict) else {}
        if delta.get("tool_calls"):
            saw_tool_call = True
        if delta.get("content"):
            collected_content.append(delta["content"])

    final_text = "".join(collected_content)
    assert saw_tool_call is True
    assert "Prelim advice." not in final_text
    assert "Checking now." not in final_text
    assert "Final summary: command returned ok." in final_text
    assert call_idx["n"] == 2
