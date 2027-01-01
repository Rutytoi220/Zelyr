"""Everyday general-assistant usability regressions."""

from __future__ import annotations

import asyncio
import ipaddress
from typing import Any, AsyncGenerator, List

import pytest

from zelyr.agents.actuator_arbiter import ActuatorArbiter
from zelyr.agents.native_orchestrator import NativeOrchestrator
from zelyr.engine.execution_policy import (
    ExecutionPolicyConfig,
    ExecutionPolicyEngine,
    PolicyDecisionOutcome,
    RiskClassifier,
    RiskLevel,
)
from zelyr.engine.execution_ledger import has_imperative_action_intent, is_explanatory_prompt
from zelyr.security.network import is_safe_ip


def _balanced_policy() -> ExecutionPolicyEngine:
    return ExecutionPolicyEngine(
        config=ExecutionPolicyConfig(
            policy_mode="balanced",
            confirmation_ttl_seconds=300.0,
            max_confirmation_lifetime_seconds=900.0,
            config_sources={},
        )
    )


def test_balanced_policy_allows_read_only_shell_inspection() -> None:
    policy = _balanced_policy()
    for command in ("uptime", "free -h", "df -h /", "ps aux", "ls -la", "cat README.md", "rg foo", "git status", "git log -n 3", "git diff"):
        risk, rules = RiskClassifier.classify("execute_command", {"command": command})
        assert risk == RiskLevel.READ_ONLY, (command, risk, rules)
        decision = policy.evaluate("execute_command", {"command": command}, normalized_arguments={"command": command})
        assert decision.outcome == PolicyDecisionOutcome.ALLOW, (command, decision.outcome, decision.reason)


def test_balanced_policy_still_gates_mutating_shell_commands() -> None:
    policy = _balanced_policy()
    for command in ("rm important.txt", "git reset --hard HEAD", "echo x > file.txt", "find . -delete", "find . -exec rm {} \\;", "sudo ls", "cat /etc/shadow", "cat .env"):
        risk, rules = RiskClassifier.classify("execute_command", {"command": command})
        assert risk != RiskLevel.READ_ONLY, (command, risk, rules)
        decision = policy.evaluate("execute_command", {"command": command}, normalized_arguments={"command": command})
        assert decision.outcome != PolicyDecisionOutcome.ALLOW, (command, decision.outcome, decision.reason)


def test_conservative_mode_still_requires_confirmation_for_read_only_shell() -> None:
    policy = ExecutionPolicyEngine(
        config=ExecutionPolicyConfig(
            policy_mode="conservative",
            confirmation_ttl_seconds=300.0,
            max_confirmation_lifetime_seconds=900.0,
            config_sources={},
        )
    )
    decision = policy.evaluate(
        "execute_command",
        {"command": "uptime"},
        normalized_arguments={"command": "uptime"},
    )
    assert decision.outcome == PolicyDecisionOutcome.REQUIRE_CONFIRMATION


def _schema(name: str, description: str = "") -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description or name,
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    }


def test_small_model_narrowing_includes_web_lookup_and_memory_tools() -> None:
    schemas = [
        _schema("search_web", "Search the web for current information"),
        _schema("web_search", "Search the web"),
        _schema("fetch_web_page", "Fetch and extract a web page"),
        _schema("interact_with_browser", "Inspect browser tabs"),
        _schema("manage_workspace_file", "Read or modify workspace files"),
        _schema("execute_command", "Run shell commands"),
        _schema("load_skill", "Load a skill playbook"),
        _schema("discover_tools", "Discover tools"),
        _schema("manage_user_memory", "Update durable user memory"),
        _schema("manage_media_playback", "Play music"),
    ]
    web = ActuatorArbiter.narrow_schemas_for_small_model(
        schemas,
        "Look up current external information on the web and fetch the URL",
        None,
        max_tools=6,
        num_ctx=32768,
    )
    web_names = {s["function"]["name"] for s in web}
    assert len(web) <= 6
    assert {"search_web", "fetch_web_page"}.issubset(web_names)
    assert "manage_user_memory" in web_names

    memory = ActuatorArbiter.narrow_schemas_for_small_model(
        schemas,
        "Remember that my preferred Python package runner is uv",
        None,
        max_tools=6,
        num_ctx=32768,
    )
    memory_names = {s["function"]["name"] for s in memory}
    assert "manage_user_memory" in memory_names
    assert len(memory) <= 6


def test_loopback_fetch_requires_explicit_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    loopback = ipaddress.ip_address("127.0.0.1")
    monkeypatch.delenv("ZELYR_ALLOW_LOOPBACK_FETCH", raising=False)
    assert not is_safe_ip(loopback)
    monkeypatch.setenv("ZELYR_ALLOW_LOOPBACK_FETCH", "1")
    assert is_safe_ip(loopback)
    assert not is_safe_ip(ipaddress.ip_address("10.0.0.1"))


def test_explanatory_prompts_do_not_look_like_tool_actuation() -> None:
    prompt = "Explain in 3 concise bullet points when to use SQLite WAL mode vs DELETE journal mode."
    assert is_explanatory_prompt(prompt)
    assert not has_imperative_action_intent(prompt)
    assert not has_imperative_action_intent("Explain how to run pytest in this repository.")
    assert not has_imperative_action_intent("Write an example of a Python generator.")


@pytest.mark.asyncio
async def test_pure_qa_finishes_in_one_model_pass_without_tool_retry() -> None:
    calls = 0
    text_chunks: List[str] = []

    async def stream_provider(payload: dict) -> AsyncGenerator[dict, None]:
        nonlocal calls
        calls += 1
        for chunk in (
            "1. WAL improves concurrent readers and one writer.\n",
            "2. DELETE journal is simpler with lower write amplification.\n",
            "3. Use WAL for busy read/write workloads; use DELETE for simple or read-mostly stores.",
        ):
            text_chunks.append(chunk)
            yield {"choices": [{"delta": {"content": chunk}}]}

    orch = NativeOrchestrator(stream_provider=stream_provider, tool_schemas=[])
    payload = {
        "model": "qwen3.5:4b",
        "messages": [
            {
                "role": "user",
                "content": "Explain in 3 concise bullet points when to use SQLite WAL mode vs DELETE journal mode.",
            }
        ],
    }
    events = []
    async for event in orch.generate_stream(payload):
        events.append(event)

    assert calls == 1
    assert "WAL" in "".join(text_chunks)
    assert not any(
        event.get("name") or event.get("tool_calls")
        for event in events
        if isinstance(event, dict)
    )
