"""Headless unit tests for doctor/init upgrades, profile presets, KV-cache prefix stability, and anti-FALSE_SUCCESS guardrail."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from zelyr.engine.edge_profile import build_micro_system_prompt
from zelyr.engine.output_repair import needs_tool_retry_guardrail
from zelyr.engine.profile_presets import (
    get_active_profile,
    list_profile_presets,
    set_active_profile,
)

ROOT = Path(__file__).resolve().parents[1]


def _schema(name: str, desc: str = "Demo tool.") -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": desc,
            "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
        },
    }


def test_profile_presets_persist_and_preserve_user_files(tmp_path: Path) -> None:
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    hb = cfg / "HEARTBEAT.md"
    hb.write_text("- custom check\n", encoding="utf-8")

    assert [p.name for p in list_profile_presets()] == ["minimal", "balanced", "power"]
    assert get_active_profile(cfg).name == "balanced"

    chosen = set_active_profile("minimal", cfg)
    assert chosen.runtime_profile == "budget-8k"
    assert chosen.max_tools == 2
    assert get_active_profile(cfg).name == "minimal"
    assert stat.S_IMODE((cfg / "profile.json").stat().st_mode) == 0o600
    assert hb.read_text(encoding="utf-8") == "- custom check\n"

    with pytest.raises(ValueError, match="Unknown profile"):
        set_active_profile("nonexistent", cfg)


def test_kv_cache_prefix_stability_and_sorted_tools() -> None:
    tools_a = [_schema("search_code"), _schema("execute_command"), _schema("manage_workspace_file")]
    tools_b = list(reversed(tools_a))

    p1 = build_micro_system_prompt(tools_a, use_native_tools=True, cwd="/repo/one", memory_snippet="alpha")
    p2 = build_micro_system_prompt(tools_b, use_native_tools=True, cwd="/repo/two", memory_snippet="beta")

    # Everything before the volatile CWD line must be byte-identical.
    static_1 = p1.split("\nCWD:", 1)[0]
    static_2 = p2.split("\nCWD:", 1)[0]
    assert static_1 == static_2
    assert p1.index("execute_command") < p1.index("manage_workspace_file") < p1.index("search_code")


def test_anti_false_success_guardrail() -> None:
    q = "Does tests/test_budget_8k_profile.py exist? Reply yes or no."
    hint = needs_tool_retry_guardrail(q, "Yes, it exists.", executed_tool_count=0, tool_names=["manage_workspace_file"])
    assert hint is not None and "manage_workspace_file" in hint

    # Tool already executed -> no retry.
    assert needs_tool_retry_guardrail(q, "Yes, it exists.", executed_tool_count=1) is None
    # Honest refusal -> no retry.
    assert needs_tool_retry_guardrail(q, "I cannot check that file right now.", executed_tool_count=0) is None
    # Plain chat -> no retry.
    assert needs_tool_retry_guardrail("What is 2 + 2?", "4", executed_tool_count=0) is None


def test_profile_cli_and_doctor_json(tmp_path: Path) -> None:
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    env = {**os.environ, "ZELYR_CONFIG_DIR": str(cfg), "ZELYR_TESTING": "1"}

    p_use = subprocess.run(
        [sys.executable, "-m", "zelyr.cli.main", "profile", "use", "power", "--json"],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert p_use.returncode == 0
    assert json.loads(p_use.stdout)["active_profile"] == "power"

    p_doc = subprocess.run(
        [sys.executable, "-m", "zelyr.cli.main", "doctor", "--json"],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=25,
        check=False,
    )
    assert p_doc.returncode in (0, 1)
    doc = json.loads(p_doc.stdout)
    check_names = {c["check"] for c in doc.get("checks", [])}
    assert {"python", "hardware_profile", "disk_free", "models_registry"}.issubset(check_names)
