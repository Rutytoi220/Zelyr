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


def test_edit_file_checkpoint_and_undo_restores_exact_bytes(tmp_path, monkeypatch):
    """Every edit_file write records a checkpoint that /undo restores exactly."""
    from zelyr.engine.checkpoints import list_checkpoints, undo_last_checkpoint

    config_dir = tmp_path / "config"
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(config_dir))
    target = tmp_path / "sample.py"
    target.write_text("def f():\n    return 1\n", encoding="utf-8")
    target.chmod(0o640)
    before = target.read_bytes()
    before_mode = stat.S_IMODE(target.stat().st_mode)

    tool = EditFileTool()
    result = tool.execute(
        {"path": str(target), "old_text": "    return 1", "new_text": "    return 2"}
    )
    assert result.success is True
    checkpoint_id = result.metadata["checkpoint_id"]
    assert checkpoint_id and checkpoint_id.startswith("cp_")
    assert target.read_bytes() != before

    checkpoints = list_checkpoints(config_dir=config_dir)
    assert len(checkpoints) == 1
    assert checkpoints[0]["id"] == checkpoint_id
    assert checkpoints[0]["path"] == str(target)
    cp_dir = config_dir / "checkpoints"
    assert stat.S_IMODE(cp_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE((cp_dir / "checkpoints.jsonl").stat().st_mode) == 0o600
    assert stat.S_IMODE((cp_dir / checkpoints[0]["snapshot"]).stat().st_mode) == 0o600

    undone = undo_last_checkpoint(config_dir=config_dir)
    assert undone["ok"] is True
    assert target.read_bytes() == before
    assert stat.S_IMODE(target.stat().st_mode) == before_mode

    # Explicit IDs work too.
    again = tool.execute(
        {"path": str(target), "old_text": "    return 1", "new_text": "    return 3"}
    )
    assert again.success is True
    explicit = undo_last_checkpoint(again.metadata["checkpoint_id"], config_dir=config_dir)
    assert explicit["ok"] is True
    assert target.read_bytes() == before


def test_telegram_bridge_allowlist_and_command_routing(tmp_path, monkeypatch):
    """Unauthorized chats are dropped; authorized commands route offline via mock transport."""
    from zelyr.engine import workflows as wf
    from zelyr.engine.telegram_bridge import TelegramBridge, TelegramConfigStore

    config_dir = tmp_path / "config"
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(config_dir))
    monkeypatch.setenv("ZELYR_DISABLE_NOTIFY", "1")
    store = TelegramConfigStore(config_dir)
    store.setup("123456:test-token", "42")
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
    assert stat.S_IMODE(config_dir.stat().st_mode) == 0o700
    assert json.loads(store.path.read_text(encoding="utf-8"))["allowed_chat_id"] == "42"

    from zelyr.engine.skills_and_memory import init_heartbeat_file

    init_heartbeat_file(config_dir)
    (config_dir / "HEARTBEAT.md").write_text("- [ ] disk-usage-above-100%\n", encoding="utf-8")

    wf.WorkflowStore(config_dir).save(
        "tg-demo",
        {
            "name": "tg-demo",
            "nodes": [{"id": "echo", "type": "tool", "tool": "echo", "args": {"text": "flow-ok"}}],
        },
    )

    updates = [
        {"update_id": 10, "message": {"chat": {"id": 999}, "text": "/status"}},
        {"update_id": 11, "message": {"chat": {"id": 42}, "text": "/status"}},
        {"update_id": 12, "message": {"chat": {"id": 42}, "text": "/heartbeat"}},
        {"update_id": 13, "message": {"chat": {"id": 42}, "text": "/flow run tg-demo"}},
        {"update_id": 14, "message": {"chat": {"id": 42}, "text": "/usage"}},
        {"update_id": 15, "message": {"chat": {"id": 42}, "text": "summarize the host"}},
    ]
    calls = []

    def transport(url, data=None, timeout=30.0):
        calls.append((url, dict(data or {})))
        assert url.startswith("https://api.telegram.org/bot123456:test-token/")
        if "getUpdates" in url:
            return {"ok": True, "result": updates}
        return {"ok": True}

    class _FakeOrchestrator:
        async def generate_stream(self, payload):
            yield {"choices": [{"delta": {"content": "bounded-remote-reply"}}]}

    bridge = TelegramBridge(
        config_dir, transport=transport, orchestrator_factory=lambda: _FakeOrchestrator()
    )
    result = bridge.poll_once()

    assert result["ok"] is True
    assert result["ignored"] == 1
    assert result["processed"] == 5
    sent_texts = [
        data.get("text", "") for url, data in calls if "sendMessage" in url
    ]
    joined = "\n".join(sent_texts)
    assert "Zelyr status" in joined
    assert "HEARTBEAT_OK" in joined
    assert "flow-ok" in joined
    assert "Token Usage" in joined
    assert "bounded-remote-reply" in joined
    assert all(data.get("chat_id") == "42" for url, data in calls if "sendMessage" in url)
    # Only the injected transport was used; getUpdates was called exactly once.
    assert sum(1 for url, _ in calls if "getUpdates" in url) == 1


def test_telegram_setup_persists_last_update_and_chunks_long_messages(tmp_path):
    """Config persists last_update_id and replies chunk under Telegram's limit."""
    from zelyr.engine.telegram_bridge import TelegramBridge, TelegramConfigStore

    config_dir = tmp_path / "config"
    store = TelegramConfigStore(config_dir)
    store.setup("tok", "7")

    sent = []

    def transport(url, data=None, timeout=30.0):
        if "getUpdates" in url:
            return {"ok": True, "result": [{"update_id": 77, "message": {"chat": {"id": 7}, "text": "/flow list"}}]}
        sent.append(dict(data or {}))
        return {"ok": True}

    bridge = TelegramBridge(config_dir, transport=transport)
    assert bridge.handle_message("/flow list").startswith("Workflows:")
    chunks = bridge._chunks("x" * 9000)
    assert len(chunks) >= 3
    assert all(len(chunk) <= 4000 for chunk in chunks)
    result = bridge.poll_once()
    assert result["ok"] is True
    assert store.load()["last_update_id"] == 77


def test_search_codebase_line_matches_and_exclusions(tmp_path, monkeypatch):
    """search_codebase returns bounded line matches and skips noisy directories."""
    from zelyr.tools.search_codebase import SearchCodebaseTool

    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / ".git").mkdir()
    (root / ".venv").mkdir()
    (root / "target").mkdir()
    (root / "node_modules").mkdir()
    (root / "src" / "app.py").write_text("alpha\nneedle here\nomega\n", encoding="utf-8")
    (root / "src" / "other.py").write_text("still needle\n", encoding="utf-8")
    for noisy in (".git", ".venv", "target", "node_modules"):
        (root / noisy / "noisy.py").write_text("needle noisy\n", encoding="utf-8")

    tool = SearchCodebaseTool()
    result = tool.execute(
        {"query": "needle", "path": str(root), "glob": "*.py", "context_lines": 1, "max_matches": 1}
    )
    assert result.success is True
    assert result.metadata["count"] == 1
    assert "app.py:2:" in result.output
    assert "needle here" in result.output
    for noisy in (".git", ".venv", "target", "node_modules"):
        assert noisy not in result.output

    all_result = tool.execute({"query": "needle", "path": str(root), "glob": "*.py", "max_matches": 25})
    assert all_result.metadata["count"] == 2
    assert "other.py:1:" in all_result.output


def test_checkpoint_diff_preview_does_not_revert(tmp_path, monkeypatch):
    """diff_checkpoint returns a unified diff and leaves the file untouched."""
    from zelyr.engine.checkpoints import diff_checkpoint, undo_last_checkpoint

    config_dir = tmp_path / "config"
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(config_dir))
    target = tmp_path / "diff_me.py"
    target.write_text("value = 1\n", encoding="utf-8")
    edited = EditFileTool().execute(
        {"path": str(target), "old_text": "value = 1", "new_text": "value = 2"}
    )
    assert edited.success is True

    diff = diff_checkpoint(config_dir=config_dir)
    assert diff["ok"] is True
    assert diff["changed"] is True
    assert "--- " in diff["diff"] and "+++ " in diff["diff"]
    assert "-value = 1" in diff["diff"] and "+value = 2" in diff["diff"]
    assert target.read_text(encoding="utf-8") == "value = 2\n"

    undone = undo_last_checkpoint(config_dir=config_dir)
    assert undone["ok"] is True
    assert target.read_text(encoding="utf-8") == "value = 1\n"
    clean_diff = diff_checkpoint(config_dir=config_dir)
    assert clean_diff["changed"] is False


def test_goal_store_advances_steps_completes_and_notifies(tmp_path, monkeypatch):
    """Goals persist 0o600, advance bounded steps, complete, and notify remotely."""
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("ZELYR_DISABLE_NOTIFY", "1")
    config_dir = tmp_path / "config"
    from zelyr.engine import goals
    from zelyr.engine.telegram_bridge import TelegramConfigStore

    TelegramConfigStore(config_dir).setup("tg-token", "42")
    sent = []

    def tg_transport(url, data=None, timeout=30.0):
        sent.append(dict(data or {}))
        return {"ok": True}

    created = goals.create_goal("Ship release", ["inspect", "build", "verify"], config_dir=config_dir)
    goal_id = created["goal"]["id"]
    assert goal_id.startswith("goal_")
    assert [s["title"] for s in created["goal"]["steps"]] == ["inspect", "build", "verify"]
    goals_path = config_dir / "goals.json"
    assert stat.S_IMODE(goals_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(config_dir.stat().st_mode) == 0o700

    outputs = iter(["step-one-ok", "step-two-ok", "step-three-ok"])
    runner = lambda title, step: next(outputs)

    first = goals.advance_goal(goal_id, step_runner=runner, config_dir=config_dir)
    assert first["ok"] and first["step"]["status"] == "done"
    assert first["goal"]["status"] == "active"
    second = goals.advance_goal(goal_id, step_runner=runner, config_dir=config_dir)
    assert second["goal"]["status"] == "active"
    third = goals.advance_goal(
        goal_id,
        step_runner=runner,
        config_dir=config_dir,
        notify_transports={"telegram": tg_transport},
    )
    assert third["completed"] is True
    assert third["goal"]["status"] == "completed"
    assert all(step["status"] == "done" for step in third["goal"]["steps"])
    assert sent and "Goal completed" in sent[-1].get("text", "")

    paused = goals.create_goal("Paused goal", config_dir=config_dir)["goal"]
    assert goals.pause_goal(paused["id"], config_dir=config_dir)["ok"] is True
    assert goals.advance_goal(paused["id"], step_runner=runner, config_dir=config_dir)["ok"] is False
    assert goals.remove_goal(paused["id"], config_dir=config_dir)["ok"] is True
    assert goals.get_goal(paused["id"], config_dir=config_dir) is None

    from zelyr.tools.manage_goal import ManageGoalTool

    tool = ManageGoalTool()
    result = tool.execute({"action": "create", "title": "Tool goal", "steps": ["a", "b"]})
    assert result.success is True
    listed = json.loads(tool.execute({"action": "list"}).output)
    assert any(g["title"] == "Tool goal" for g in listed["goals"])


def test_generate_workflow_from_prompt_deterministic_and_llm(tmp_path, monkeypatch):
    """Plain-English prompts compile to validated, executable 0o600 workflows."""
    from zelyr.engine.workflows import generate_workflow_from_prompt, run_workflow

    config_dir = tmp_path / "config"
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(config_dir))

    generated = generate_workflow_from_prompt(
        "run `echo hello` and if output contains hello notify telegram",
        name="hello-alert",
        config_dir=config_dir,
    )
    workflow = generated["workflow"]
    assert generated["ok"] is True
    assert workflow["name"] == "hello-alert"
    assert [n["id"] for n in workflow["nodes"]] == ["check", "condition", "alert"]
    types = [n["type"] for n in workflow["nodes"]]
    assert types == ["tool", "branch", "notify"]
    path = Path(generated["path"])
    assert path == config_dir / "workflows" / "hello-alert.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600

    watch = generate_workflow_from_prompt(
        "when /tmp/watch.txt changes, check disk", name="watch-disk", config_dir=config_dir
    )
    assert watch["workflow"]["triggers"][0]["type"] == "file_change"
    assert watch["workflow"]["triggers"][0]["paths"] == ["/tmp/watch.txt"]
    assert stat.S_IMODE(Path(watch["path"]).stat().st_mode) == 0o600

    # LLM output is schema-validated; invalid JSON falls back deterministically.
    llm_workflow = {
        "name": "llm-flow",
        "description": "LLM generated",
        "triggers": [{"type": "manual"}],
        "entry": "t",
        "nodes": [{"id": "t", "type": "tool", "tool": "echo", "args": {"text": "llm"}}],
    }

    def _llm(_prompt):
        return json.dumps(llm_workflow)

    llm_generated = generate_workflow_from_prompt("anything", llm_generator=_llm, config_dir=config_dir)
    assert llm_generated["generator"] == "llm"
    assert llm_generated["workflow"]["name"] == "llm-flow"

    def _bad_llm(_prompt):
        return json.dumps({"nodes": [{"id": "x", "type": "not-a-type"}], "entry": "x"})

    fallback = generate_workflow_from_prompt(
        "run echo hi", llm_generator=_bad_llm, name="fallback", config_dir=config_dir
    )
    assert fallback["generator"] == "deterministic"
    assert fallback["workflow"]["nodes"][0]["type"] == "tool"

    executed = asyncio.run(run_workflow("hello-alert", config_dir=config_dir))
    assert executed["status"] == "completed"
    assert "hello" in executed["steps"][0]["output"]


def test_briefing_aggregates_goals_approvals_heartbeat_and_git(tmp_path, monkeypatch):
    """build_workstation_briefing reports goals, approvals, heartbeat, runs, and git."""
    import subprocess

    from zelyr.engine import approvals, goals
    from zelyr.engine.briefing import build_workstation_briefing, render_briefing_text
    from zelyr.engine.skills_and_memory import init_heartbeat_file
    from zelyr.engine.workflows import WorkflowStore, run_workflow

    config_dir = tmp_path / "config"
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(config_dir))
    monkeypatch.setenv("ZELYR_DISABLE_NOTIFY", "1")

    goals.create_goal("Briefing goal", ["one"], config_dir=config_dir)
    approvals.create_approval_request(
        "echo", {"text": "brief"}, "confirm", config_dir=config_dir
    )
    heartbeat = init_heartbeat_file(config_dir)
    heartbeat.write_text("- [ ] disk-usage-above-100%\n", encoding="utf-8")
    WorkflowStore(config_dir).save(
        "brief-flow",
        {"name": "brief-flow", "nodes": [{"id": "e", "type": "tool", "tool": "echo", "args": {"text": "ok"}}]},
    )
    asyncio.run(run_workflow("brief-flow", config_dir=config_dir))

    repo = tmp_path / "repo"
    repo.mkdir()
    for argv in (
        ["git", "init", "-b", "main"],
        ["git", "config", "user.email", "test@example.com"],
        ["git", "config", "user.name", "Test"],
    ):
        subprocess.run(argv, cwd=repo, capture_output=True, text=True, check=False)
    (repo / "dirty.txt").write_text("dirty", encoding="utf-8")

    report = build_workstation_briefing(workspace_dir=repo, config_dir=config_dir)
    assert report["goals"]["active"] == 1
    assert report["goals"]["active_titles"] == ["Briefing goal"]
    assert report["approvals"]["count"] == 1
    assert report["heartbeat"]["status"] == "HEARTBEAT_OK"
    assert report["git"]["is_repo"] is True
    assert report["git"]["branch"] == "main"
    assert report["git"]["dirty_files"] >= 1
    assert report["workflow_runs"]

    text = render_briefing_text(report)
    assert "Zelyr workstation briefing" in text
    assert "Briefing goal" in text
    assert "Approvals: 1 pending" in text
    assert "Heartbeat: HEARTBEAT_OK" in text
    assert "Git: branch=main" in text


def test_run_tests_auto_detect_and_compact_failure_summary(tmp_path):
    """run_tests detects runners and compresses noisy output into compact failures."""
    from zelyr.tools.run_tests import RunTestsTool, detect_test_command, execute_test_command

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "pyproject.toml").write_text("[tool.pytest.ini_options]\n", encoding="utf-8")
    assert detect_test_command(repo) == "pytest -q"
    (repo / "Cargo.toml").write_text("[package]\nname='x'\n", encoding="utf-8")
    assert detect_test_command(repo) == "pytest -q"  # pyproject/tests wins
    empty = tmp_path / "cargo"
    empty.mkdir()
    (empty / "Cargo.toml").write_text("[package]\nname='x'\n", encoding="utf-8")
    assert detect_test_command(empty) == "cargo test"

    noise_script = repo / "noisy_pass.py"
    noise_script.write_text(
        "\n".join(["print('passed line')"] * 200 + ["print('10 passed in 0.1s')"]),
        encoding="utf-8",
    )
    passing = execute_test_command(f"python {noise_script}", root=repo)
    assert passing["exit_code"] == 0, passing
    assert passing["passed"] == 10

    failing_script = repo / "noisy_fail.py"
    failing_script.write_text(
        "print('FAILED tests/test_math.py::test_add - assert 1 == 2')\n"
        "print('tests/test_math.py:12: AssertionError')\n"
        "raise SystemExit(1)\n",
        encoding="utf-8",
    )
    failing = execute_test_command(f"python {failing_script}", root=repo)
    assert failing["exit_code"] == 1
    assert any("FAILED tests/test_math.py::test_add" in item for item in failing["failed_tests"])
    assert "tests/test_math.py:12" in failing["excerpt"]
    assert len(failing["excerpt"]) <= 2500

    small_script = repo / "small_pass.py"
    small_script.write_text("print('3 passed')\n", encoding="utf-8")
    tool = RunTestsTool()
    result = tool.execute({"path": str(repo), "command": f"python {small_script}"})
    assert result.success is True
    assert json.loads(result.output)["passed"] == 3


def test_self_repair_loop_runs_bounded_attempts(tmp_path):
    """run_self_repair_loop repairs, re-tests, and succeeds within max_attempts."""
    from zelyr.tools.run_tests import run_self_repair_loop

    marker = tmp_path / "fixed.marker"
    checker = tmp_path / "check_fix.py"
    checker.write_text(
        "import os, sys\n"
        f"sys.exit(0 if os.path.exists({str(marker)!r}) else 1)\n",
        encoding="utf-8",
    )
    test_cmd = f"python {checker}"
    prompts = []

    def runner(prompt):
        prompts.append(prompt)
        marker.write_text("fixed", encoding="utf-8")
        return "Applied fix"

    result = run_self_repair_loop(
        "tests failing",
        test_cmd=test_cmd,
        max_attempts=2,
        orchestrator_runner=runner,
        root=tmp_path,
    )
    assert result["ok"] is True
    assert len(result["attempts"]) == 1
    assert "Latest failure summary" in prompts[0]
    assert result["attempts"][0]["repair_summary"] == "Applied fix"


def test_scheduled_workflow_fires_with_human_schedule(tmp_path):
    """daily-at human schedules fire during check_event_triggers and advance state."""
    from datetime import datetime

    config_dir = tmp_path / "config"
    store = wf.WorkflowStore(config_dir)
    store.save(
        "daily-run",
        {
            "name": "daily-run",
            "trigger": {"type": "schedule", "schedule": "daily at 09:00"},
            "nodes": [{"id": "echo", "type": "tool", "tool": "echo", "args": {"text": "scheduled"}}],
        },
    )
    now_dt = datetime(2026, 12, 12, 10, 0, 0)
    now_ts = now_dt.timestamp()
    state = store.read_state()
    state["daily-run"] = {"last_schedule_run": now_ts - 2 * 86400}
    store.write_state(state)

    fired = asyncio.run(wf.check_event_triggers(config_dir, now=now_ts))
    assert [item["workflow"] for item in fired] == ["daily-run"]
    assert fired[0]["run"]["status"] == "completed"
    new_state = store.read_state()
    assert new_state["daily-run"]["last_schedule_run"] == now_ts
    assert new_state["daily-run"]["schedule_next_run_at"] > now_ts

    # No duplicate firing in the same minute.
    assert asyncio.run(wf.check_event_triggers(config_dir, now=now_ts)) == []


def test_repo_map_python_and_rust_symbols_with_exclusions(tmp_path):
    """repo_map extracts line-numbered symbols and skips noisy directories."""
    from zelyr.tools.repo_map import RepoMapTool

    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    for noise in (".git", ".venv", "target"):
        (root / noise).mkdir()
        (root / noise / "hidden.py").write_text("class Hidden:\n    pass\n", encoding="utf-8")
    (root / "pkg" / "engine.py").write_text(
        "class Engine:\n"
        "    def run(self):\n"
        "        pass\n\n"
        "def helper():\n"
        "    pass\n",
        encoding="utf-8",
    )
    (root / "lib.rs").write_text(
        "pub struct Widget { x: i32 }\n"
        "impl Widget { fn new() {} }\n"
        "pub fn main() {}\n",
        encoding="utf-8",
    )

    tool = RepoMapTool()
    result = tool.execute({"path": str(root), "max_chars": 3000})
    assert result.success is True
    assert "pkg/engine.py: Engine (L1)" in result.output
    assert "run (L2)" in result.output
    assert "helper (L5)" in result.output
    assert "lib.rs" in result.output and "Widget" in result.output and "main" in result.output
    for noise in (".git", ".venv", "target", "Hidden"):
        assert noise not in result.output

    capped = tool.execute({"path": str(root), "max_chars": 60})
    assert capped.success is True
    assert len(capped.output) <= 80
    assert capped.metadata["truncated"] is True


def test_workflow_node_retries_and_on_error_recovery(tmp_path):
    """retries retry transient tool failures; on_error routes to a recovery node."""
    config_dir = tmp_path / "config"
    monkeypatch_env = {"ZELYR_CONFIG_DIR": str(config_dir)}
    import os as _os

    old = _os.environ.get("ZELYR_CONFIG_DIR")
    _os.environ.update(monkeypatch_env)
    try:
        counter = tmp_path / "counter.txt"
        flaky = tmp_path / "flaky.py"
        flaky.write_text(
            "import pathlib, sys\n"
            f"p = pathlib.Path({str(counter)!r})\n"
            "n = int(p.read_text()) if p.exists() else 0\n"
            "p.write_text(str(n + 1))\n"
            "sys.exit(0 if n >= 2 else 1)\n",
            encoding="utf-8",
        )
        store = wf.WorkflowStore(config_dir)
        store.save(
            "flaky-flow",
            {
                "name": "flaky-flow",
                "nodes": [
                    {
                        "id": "check",
                        "type": "tool",
                        "tool": "execute_command",
                        "args": {"command": f"python {flaky}"},
                        "retries": 2,
                        "retry_delay_ms": 0,
                    }
                ],
            },
        )
        result = asyncio.run(wf.run_workflow("flaky-flow", config_dir=config_dir))
        assert result["status"] == "completed"
        assert result["steps"][0]["status"] == "ok"
        assert result["steps"][0]["attempt"] == 3

        always_fail = tmp_path / "always_fail.py"
        always_fail.write_text("raise SystemExit(1)\n", encoding="utf-8")
        store.save(
            "recovery-flow",
            {
                "name": "recovery-flow",
                "entry": "check",
                "nodes": [
                    {
                        "id": "check",
                        "type": "tool",
                        "tool": "execute_command",
                        "args": {"command": f"python {always_fail}"},
                        "max_retries_placeholder": 0,
                        "on_error": "recover",
                    },
                    {
                        "id": "recover",
                        "type": "tool",
                        "tool": "echo",
                        "args": {"text": "recovered"},
                    },
                ],
            },
        )
        recovered = asyncio.run(wf.run_workflow("recovery-flow", config_dir=config_dir))
        assert recovered["status"] == "completed"
        ids = [step["id"] for step in recovered["steps"]]
        assert ids == ["check", "recover"]
        assert recovered["steps"][0]["status"] == "failed"
        assert "recovered" in recovered["steps"][1]["output"]

        templates = wf.list_workflow_templates()
        names = {template["name"] for template in templates}
        assert {
            "service-auto-heal",
            "repo-test-guard",
            "web-page-watcher",
            "daily-workstation-digest",
        }.issubset(names)
        installed = wf.install_workflow_template(
            "daily-workstation-digest", custom_name="my-digest", config_dir=config_dir
        )
        assert installed["installed"] is True
        installed_path = Path(installed["path"])
        assert installed_path == config_dir / "workflows" / "my-digest.json"
        assert stat.S_IMODE(installed_path.stat().st_mode) == 0o600
        payload = json.loads(installed_path.read_text(encoding="utf-8"))
        assert payload["trigger"]["schedule"] == "daily at 09:00"
        again = wf.install_workflow_template(
            "daily-workstation-digest", custom_name="my-digest", config_dir=config_dir
        )
        assert again["installed"] is False and again["existing"] is True
    finally:
        if old is None:
            _os.environ.pop("ZELYR_CONFIG_DIR", None)
        else:
            _os.environ["ZELYR_CONFIG_DIR"] = old


def test_git_workspace_read_only_and_explicit_commit(tmp_path):
    """git_workspace reads status/diff/log and commits only explicit files."""
    import subprocess

    from zelyr.tools.git_workspace import GitWorkspaceTool

    repo = tmp_path / "repo"
    repo.mkdir()
    for argv in (
        ["git", "init", "-b", "main"],
        ["git", "config", "user.email", "test@example.com"],
        ["git", "config", "user.name", "Test"],
    ):
        subprocess.run(argv, cwd=repo, capture_output=True, text=True, check=False)
    first = repo / "first.txt"
    first.write_text("one", encoding="utf-8")
    second = repo / "second.txt"
    second.write_text("two", encoding="utf-8")

    tool = GitWorkspaceTool()
    status = tool.execute({"action": "status", "path": str(repo)})
    assert status.success is True
    assert "first.txt" in status.output and "second.txt" in status.output

    diff = tool.execute({"action": "diff", "path": str(repo)})
    assert diff.success is True

    rejected = tool.execute({"action": "commit", "path": str(repo), "files": [], "message": "empty"})
    assert rejected.success is False
    rejected_dot = tool.execute({"action": "commit", "path": str(repo), "files": ["."], "message": "bad"})
    assert rejected_dot.success is False

    commit = tool.execute(
        {
            "action": "commit",
            "path": str(repo),
            "files": ["first.txt"],
            "message": "Add first file",
            "confirmed": True,
        }
    )
    assert commit.success is True, commit.error
    assert commit.metadata["sha"]
    log = tool.execute({"action": "log", "path": str(repo), "limit": 5})
    assert log.success is True and "Add first file" in log.output
    branch = tool.execute({"action": "branch", "path": str(repo)})
    assert branch.output == "main"

    # second.txt stayed untracked (only explicit files were staged).
    remaining = subprocess.run(
        ["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True
    )
    assert "second.txt" in remaining.stdout
    assert "first.txt" not in remaining.stdout

    forbidden = tool.execute(
        {
            "action": "commit",
            "path": str(repo),
            "files": ["--force"],
            "message": "bad",
            "confirmed": True,
        }
    )
    assert forbidden.success is False


def test_render_workflow_graph_all_edges_cycles_and_mermaid(tmp_path):
    """render_workflow_graph walks next/true/false/error edges and protects cycles."""
    workflow = {
        "name": "graph-demo",
        "entry": "guard",
        "nodes": [
            {
                "id": "guard",
                "type": "branch",
                "condition": {
                    "left": "{{steps.fetch.output}}",
                    "op": "contains",
                    "value": "ok",
                    "on_true": "done",
                    "on_false": "alert",
                },
                "on_error": "recover",
            },
            {"id": "done", "type": "notify", "next": "guard"},
            {"id": "alert", "type": "notify"},
            {"id": "recover", "type": "tool", "tool": "echo", "args": {"text": "recover"}},
            {"id": "orphan", "type": "llm"},
        ],
    }
    graph = wf.render_workflow_graph(workflow)
    assert "[entry] guard (branch)" in graph
    assert "true ─▶ done (notify)" in graph
    assert "false ─▶ alert (notify)" in graph
    assert "error ─▶ recover (tool)" in graph
    assert "guard (branch, cycle)" in graph
    assert "[unlinked] orphan (llm)" in graph
    assert graph.count("guard") >= 2

    mermaid = wf.render_workflow_graph(workflow, mermaid=True)
    assert mermaid.startswith("flowchart TD")
    assert 'guard["guard (branch)"]' in mermaid
    assert "guard -->|true| done" in mermaid
    assert "guard -->|false| alert" in mermaid
    assert "guard -->|error| recover" in mermaid
    assert "done -->|next| guard" in mermaid

    # A pure cycle must terminate and render cleanly.
    cyclic = {
        "entry": "a",
        "nodes": [
            {"id": "a", "type": "tool", "tool": "echo", "next": "b"},
            {"id": "b", "type": "tool", "tool": "echo", "next": "a"},
        ],
    }
    rendered = wf.render_workflow_graph(cyclic)
    assert "a (tool)" in rendered and "b (tool)" in rendered
    assert "cycle" in rendered
