"""Regression tests for the workflow engine, triggers, and surgical edit_file tool."""

from __future__ import annotations

import asyncio
import json
import os
import stat
from pathlib import Path

import pytest

from zelyr.engine import workflows as wf
from zelyr.tools.edit_file import EditFileTool


def _write_skill(config_dir: Path, name: str) -> None:
    skill_dir = config_dir / "skills" / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: \"Workflow test skill\"\n---\n\n"
        "## Cached Trajectory\n\n```json\n"
        '[{"action": "open", "command": "echo", "args": ["hi"]}]\n'
        "```\n",
        encoding="utf-8",
    )


def test_workflow_tool_branch_trajectory_and_llm_chain(tmp_path, monkeypatch):
    """A tool -> branch -> trajectory -> llm pipeline executes in order with interpolation."""
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    _write_skill(config_dir, "demo-skill")

    captured = {}

    def fake_replay(skill_name, config_dir=None, dry_run=False, policy_engine=None, pty_manager=None):
        captured["replay_skill"] = skill_name
        return {"status": "ok", "output": "trajectory-ok", "steps_executed": 1}

    monkeypatch.setattr(
        "zelyr.engine.skills_and_memory.replay_cached_trajectory", fake_replay
    )

    store = wf.WorkflowStore(config_dir)
    store.save(
        "chain",
        {
            "name": "chain",
            "start": "echo",
            "nodes": [
                {"id": "echo", "type": "tool", "tool": "echo", "args": {"text": "hello world"}, "next": "check"},
                {
                    "id": "check",
                    "type": "branch",
                    "condition": {
                        "left": "{{steps.echo.output}}",
                        "op": "contains",
                        "value": "hello",
                        "on_true": "replay",
                        "on_false": "fallback",
                    },
                },
                {"id": "replay", "type": "trajectory", "skill": "demo-skill", "next": "summarize"},
                {"id": "fallback", "type": "tool", "tool": "echo", "args": {"text": "wrong-branch"}},
                {"id": "summarize", "type": "llm", "prompt": "Summarize: {{steps.echo.output}}"},
            ],
        },
    )

    async def llm(prompt: str) -> str:
        captured["llm_prompt"] = prompt
        return "summary:" + prompt

    result = asyncio.run(wf.run_workflow("chain", config_dir=config_dir, llm_runner=llm))

    assert result["ok"] is True
    assert result["status"] == "completed"
    assert [step["id"] for step in result["steps"]] == ["echo", "check", "replay", "summarize"]
    assert captured["replay_skill"] == "demo-skill"
    assert "hello world" in captured["llm_prompt"]
    assert result["output"].startswith("summary:")
    # Branch did not fall through into the sequential fallback node.
    assert "wrong-branch" not in json.dumps(result["steps"])

    runs = wf.WorkflowStore(config_dir).history()
    assert runs and runs[-1]["status"] == "completed"
    assert stat.S_IMODE(store.runs_path.stat().st_mode) == 0o600


def test_workflow_policy_blocks_destructive_tool_node(tmp_path, monkeypatch):
    """Every tool node is gated by ExecutionPolicyEngine."""
    monkeypatch.setenv("ZELYR_NO_RUST_FAST", "1")
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    store = wf.WorkflowStore(config_dir)
    store.save(
        "danger",
        {
            "name": "danger",
            "nodes": [
                {
                    "id": "nuke",
                    "type": "tool",
                    "tool": "execute_command",
                    "args": {"command": "rm -rf / --no-preserve-root"},
                }
            ],
        },
    )

    result = asyncio.run(wf.run_workflow("danger", config_dir=config_dir))
    assert result["ok"] is False
    assert result["status"] == "blocked"
    step = result["steps"][0]
    assert step["status"] == "blocked"
    assert "policy" in step["error"].lower()


def test_workflow_file_change_trigger_fires_on_modified_file(tmp_path):
    """file_change triggers baseline the hash, then fire when the watched file changes."""
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    watched = tmp_path / "watched.txt"
    watched.write_text("one", encoding="utf-8")

    store = wf.WorkflowStore(config_dir)
    store.save(
        "watcher",
        {
            "name": "watcher",
            "trigger": {"type": "file_change", "paths": [str(watched)]},
            "nodes": [{"id": "echo", "type": "tool", "tool": "echo", "args": {"text": "fired"}}],
        },
    )

    first = asyncio.run(wf.check_event_triggers(config_dir))
    assert first == []
    watched.write_text("two", encoding="utf-8")
    second = asyncio.run(wf.check_event_triggers(config_dir))
    assert [item["workflow"] for item in second] == ["watcher"]
    assert second[0]["run"]["status"] == "completed"
    # Unchanged file does not fire again.
    assert asyncio.run(wf.check_event_triggers(config_dir)) == []
    assert stat.S_IMODE(store.state_path.stat().st_mode) == 0o600


def test_workflow_webhook_token_authentication(tmp_path):
    """Webhook handlers enforce the 0o600 token and workflow trigger type."""
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    store = wf.WorkflowStore(config_dir)
    store.save(
        "hooky",
        {
            "name": "hooky",
            "trigger": {"type": "webhook"},
            "nodes": [{"id": "echo", "type": "tool", "tool": "echo", "args": {"text": "hooked"}}],
        },
    )
    token = wf.workflow_webhook_token(config_dir)
    assert len(token) > 20
    assert stat.S_IMODE((config_dir / "webhook_token").stat().st_mode) == 0o600

    bad = asyncio.run(wf.handle_webhook("hooky", "wrong", config_dir=config_dir))
    assert bad["ok"] is False and bad["status"] == "unauthorized"

    good = asyncio.run(wf.handle_webhook("hooky", token, config_dir=config_dir))
    assert good["ok"] is True
    assert good["status"] == "completed"


def test_edit_file_surgical_replace_ambiguity_and_rollback(tmp_path):
    """edit_file replaces unique blocks, rejects ambiguity, and rolls back failed verification."""
    target = tmp_path / "module.py"
    target.write_text(
        "def first():\n    return 1\n\ndef second():\n    return 2\n",
        encoding="utf-8",
    )
    tool = EditFileTool()

    ok = tool.execute(
        {"path": str(target), "old_text": "    return 1", "new_text": "    return 10"}
    )
    assert ok.success is True
    assert "return 10" in target.read_text(encoding="utf-8")
    assert (tmp_path / "module.py.bak").is_file()
    assert stat.S_IMODE((tmp_path / "module.py.bak").stat().st_mode) == 0o600

    ambiguous = tool.execute(
        {"path": str(target), "old_text": "    return", "new_text": "    return 0"}
    )
    assert ambiguous.success is False
    assert ambiguous.error_type == "ambiguous_match"
    assert ambiguous.metadata["matches"] == 2
    assert len(ambiguous.metadata["lines"]) == 2

    missing = tool.execute(
        {"path": str(target), "old_text": "does not exist", "new_text": "x"}
    )
    assert missing.success is False
    assert missing.error_type == "not_found"

    before = target.read_text(encoding="utf-8")
    failed = tool.execute(
        {
            "path": str(target),
            "old_text": "return 10",
            "new_text": "return 99",
            "verify_cmd": 'python -c "import sys; sys.exit(1)"',
        }
    )
    assert failed.success is False
    assert failed.error_type == "verification_failed"
    assert failed.metadata["rolled_back"] is True
    assert target.read_text(encoding="utf-8") == before

    passing = tool.execute(
        {
            "path": str(target),
            "old_text": "return 10",
            "new_text": "return 42",
            "verify_cmd": 'python -c "import sys; sys.exit(0)"',
        }
    )
    assert passing.success is True
    assert "return 42" in target.read_text(encoding="utf-8")
