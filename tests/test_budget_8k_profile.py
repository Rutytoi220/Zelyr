"""Tests for unified budget-8k runtime profile, hardware auto-detection, and JSON repair."""

from __future__ import annotations

import json

import pytest

from zelyr.config import ZelyrConfig
from zelyr.engine.edge_profile import (
    BUDGET_8K_MAX_ACTIVE_CONTEXT_TOKENS,
    BUDGET_8K_MAX_CTX,
    BUDGET_8K_MAX_HISTORY_TOKENS,
    BUDGET_8K_MAX_SYSTEM_AND_TOOLS_TOKENS,
    BUDGET_8K_MIN_HEADROOM_TOKENS,
    BUDGET_8K_RESPONSE_RESERVE_TOKENS,
    build_micro_system_prompt,
    enforce_budget_8k,
    resolve_runtime_profile,
    select_edge_tools,
)
from zelyr.engine.output_repair import (
    ollama_format_schema,
    repair_and_validate_json,
    repair_or_retry_once,
)
from zelyr.engine.schema_compact import CompactSchemaGenerator
from zelyr.engine.tool_diet import should_use_compact_mode
from zelyr.tool_registry import ToolRegistry


class TestUnifiedRuntimeProfileAndHardware:
    def test_explicit_env_and_config_precedence(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ZELYR_RUNTIME_PROFILE", raising=False)
        cfg = ZelyrConfig(ollama_model="qwen3:8b", runtime_profile="budget-8k")
        prof = resolve_runtime_profile("qwen3:8b", config=cfg, hardware_info={"vram_gb": 24.0, "ram_gb": 64.0})
        assert prof.profile_name == "budget-8k"
        assert prof.is_edge is True

        # Env overrides config
        monkeypatch.setenv("ZELYR_RUNTIME_PROFILE", "standard-32k")
        prof_env = resolve_runtime_profile("qwen3:8b", config=cfg, hardware_info={"vram_gb": 2.0, "ram_gb": 4.0})
        assert prof_env.profile_name == "standard-32k"
        assert prof_env.is_edge is False

    def test_legacy_edge_mode_alias_preserved(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ZELYR_RUNTIME_PROFILE", raising=False)
        cfg_on = ZelyrConfig(ollama_model="qwen3:8b", edge_mode="on")
        assert resolve_runtime_profile("qwen3:8b", config=cfg_on, hardware_info={"vram_gb": 16.0, "ram_gb": 32.0}).is_edge is True
        cfg_off = ZelyrConfig(ollama_model="llama3.2:1b", edge_mode="off")
        assert resolve_runtime_profile("llama3.2:1b", config=cfg_off, hardware_info={"vram_gb": 2.0, "ram_gb": 4.0}).is_edge is False

    @pytest.mark.parametrize(
        "hw,expected_profile",
        [
            ({"vram_gb": 4.0, "ram_gb": 32.0}, "budget-8k"),   # < 6 GB VRAM
            ({"vram_gb": 8.0, "ram_gb": 8.0}, "budget-8k"),    # < 12 GB RAM
            ({"vram_gb": 5.9, "ram_gb": 16.0}, "budget-8k"),   # just under 6 GB VRAM
            ({"vram_gb": 6.0, "ram_gb": 11.9}, "budget-8k"),   # just under 12 GB RAM
            ({"vram_gb": 6.0, "ram_gb": 12.0}, "standard-32k"),
            ({"vram_gb": 8.0, "ram_gb": 32.0}, "standard-32k"),
        ],
    )
    def test_hardware_auto_detection_thresholds(
        self, monkeypatch: pytest.MonkeyPatch, hw: dict, expected_profile: str
    ) -> None:
        monkeypatch.delenv("ZELYR_RUNTIME_PROFILE", raising=False)
        cfg = ZelyrConfig(ollama_model="qwen3:8b", runtime_profile="auto")
        prof = resolve_runtime_profile("qwen3:8b", config=cfg, hardware_info=hw)
        assert prof.profile_name == expected_profile
        if expected_profile == "budget-8k":
            assert prof.num_ctx == BUDGET_8K_MAX_CTX

    def test_tool_diet_defers_to_runtime_profile(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ZELYR_COMPACT_TOOLS", raising=False)
        monkeypatch.setenv("ZELYR_RUNTIME_PROFILE", "budget-8k")
        assert should_use_compact_mode("qwen3:8b") is True


class TestRealRegistryToolNamesAndBudget8K:
    def test_real_registry_selects_registered_tool_names(self) -> None:
        reg = ToolRegistry()
        full = reg.get_tool_schemas()
        assert len(full) >= 30

        file_tools = [s["function"]["name"] for s in select_edge_tools("fix the bug in server.py", full, max_tools=3)]
        assert "file_read" in file_tools
        assert "shell" in file_tools

        open_tools = [s["function"]["name"] for s in select_edge_tools("open this file", full, max_tools=3)]
        assert "file_read" in open_tools
        assert "file_search" in open_tools

        desktop_tools = [s["function"]["name"] for s in select_edge_tools("focus the browser window", full, max_tools=3)]
        assert "manage_desktop_window" in desktop_tools

        sys_tools = [s["function"]["name"] for s in select_edge_tools("check disk usage and memory", full, max_tools=3)]
        assert "system_info" in sys_tools

        micro = build_micro_system_prompt(
            select_edge_tools("fix the bug in server.py", full, max_tools=3),
            use_native_tools=False,
            no_think=True,
        )
        assert "Shell: shell" in micro
        assert "<file_read>" in micro

        micro_shell = build_micro_system_prompt(
            select_edge_tools("run ls -la", full, max_tools=3),
            use_native_tools=False,
            no_think=True,
        )
        assert "<shell>" in micro_shell

    def test_full_35_tool_registry_stays_strictly_under_8k_with_4_turns(self) -> None:
        reg = ToolRegistry()
        full_tools = CompactSchemaGenerator.compact_schemas(reg.get_tool_schemas())
        sys_prompt = build_micro_system_prompt(full_tools[:3], use_native_tools=True, no_think=True, cwd="/workspace")

        # Simulate 4 heavy multi-turn tool-output rounds + verbose active context.
        huge_obs = "INFO line item payload data 0123456789abcdef\n" * 400
        messages = [{"role": "system", "content": sys_prompt}]
        for i in range(4):
            messages.append({"role": "user", "content": f"Step {i}: inspect files and verify output"})
            messages.append({"role": "tool", "content": huge_obs})
        active_context = (
            "[Active Window: title='server.py - VSCode', class='code', workspace=1]\n"
            + ("selected snippet text " * 150)
        )

        out_msgs, out_tools, report = enforce_budget_8k(
            messages,
            full_tools,
            active_context=active_context,
        )

        assert report["system_and_tools_tokens"] <= BUDGET_8K_MAX_SYSTEM_AND_TOOLS_TOKENS
        assert report["active_context_tokens"] <= BUDGET_8K_MAX_ACTIVE_CONTEXT_TOKENS
        assert report["history_tokens"] <= BUDGET_8K_MAX_HISTORY_TOKENS
        assert report["response_reserve_tokens"] == BUDGET_8K_RESPONSE_RESERVE_TOKENS
        assert report["headroom_tokens"] >= BUDGET_8K_MIN_HEADROOM_TOKENS
        assert report["total_prompt_tokens"] + report["response_reserve_tokens"] <= BUDGET_8K_MAX_CTX
        assert out_msgs[0]["role"] == "system"
        assert len(out_tools) <= len(full_tools)


class TestOutputRepairForSmallModels:
    METRIC_SCHEMA = {
        "type": "function",
        "function": {
            "name": "summary",
            "parameters": {
                "type": "object",
                "properties": {
                    "status": {"type": "string"},
                    "count": {"type": "integer"},
                },
                "required": ["status", "count"],
            },
        },
    }

    def test_qwen3_1_7b_trailing_prose_and_think_block_repaired(self) -> None:
        raw = (
            "<think>Let me format the metrics cleanly.</think>\n"
            '{"status": "ok", "count": 42,}\n'
            "I have formatted the metrics as requested above! Let me know if you need anything else."
        )
        res = repair_and_validate_json(raw, schema=self.METRIC_SCHEMA, label="summary")
        assert res.ok is True
        assert res.repaired is True
        assert res.data == {"status": "ok", "count": 42}

    def test_fenced_json_with_python_literals(self) -> None:
        raw = 'Here is the result:\n```json\n{"ok": True, "err": None,}\n```\nDone!'
        res = repair_and_validate_json(raw)
        assert res.ok is True
        assert res.repaired is True
        assert res.data == {"ok": True, "err": None}

    def test_missing_required_field_triggers_retry_once_with_format_schema(self) -> None:
        bad_raw = '{"status": "ok"} trailing explanation'
        captured: dict = {}

        def _retry(hint: str, fmt: dict | None) -> str:
            captured["hint"] = hint
            captured["fmt"] = fmt
            return json.dumps({"status": "ok", "count": 7})

        res, retried = repair_or_retry_once(bad_raw, _retry, schema=self.METRIC_SCHEMA, label="summary")
        assert retried is True
        assert res.ok is True
        assert res.data == {"status": "ok", "count": 7}
        assert "count" in captured["hint"]
        assert captured["fmt"] == ollama_format_schema(self.METRIC_SCHEMA)
