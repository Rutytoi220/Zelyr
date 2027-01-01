"""Unit and integration tests for Zelyr's autonomous repository coding tools and routing."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List

import pytest

from zelyr.agents.actuator_arbiter import ActuatorArbiter
from zelyr.agents.native_orchestrator import NativeOrchestrator
from zelyr.tool_registry import BUILTIN_TOOLS, ToolRegistry
from zelyr.tools.search_code import SearchCodeTool
from zelyr.tools.workspace_file import ManageWorkspaceFileTool


def _make_sample_repo(root: Path) -> None:
    (root / "pkg").mkdir(parents=True)
    (root / "tests").mkdir(parents=True)
    (root / ".git").mkdir()
    (root / ".venv").mkdir()
    (root / "__pycache__").mkdir()
    (root / "node_modules").mkdir()

    (root / ".git" / "config").write_text("calculate_total secret_git_line\n", encoding="utf-8")
    (root / ".venv" / "junk.py").write_text("calculate_total venv_noise\n", encoding="utf-8")
    (root / "__pycache__" / "junk.pyc").write_text("calculate_total pycache_noise\n", encoding="utf-8")
    (root / "node_modules" / "lib.js").write_text("calculate_total node_noise\n", encoding="utf-8")

    (root / "pkg" / "pricing.py").write_text(
        "\n".join(
            [
                "def calculate_subtotal(items):",
                "    return sum(i['price'] for i in items)",
                "",
                "def calculate_total(items, tax_rate=0.1):",
                "    subtotal = calculate_subtotal(items)",
                "    return round(subtotal * (1 + tax_rate), 2)",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (root / "pkg" / "formatter.py").write_text(
        "def format_total(amount):\n    return f'Total: ${amount:.2f}'\n",
        encoding="utf-8",
    )
    (root / "tests" / "test_pricing.py").write_text(
        "from pkg.pricing import calculate_total\n\ndef test_basic():\n    assert calculate_total([{'price': 10}]) == 11.0\n",
        encoding="utf-8",
    )


@pytest.mark.asyncio
async def test_search_code_content_glob_truncation_and_python_fallback(tmp_path: Path) -> None:
    """search_code finds file:line matches, ignores noise dirs, filters globs, and caps results."""
    _make_sample_repo(tmp_path)
    tool = SearchCodeTool()

    # 1. Default search (rg or python) ignores .git/.venv/__pycache__/node_modules
    res = await tool.execute({"query": "calculate_total", "cwd": str(tmp_path)})
    assert res.success is True
    matches = res.output["matches"]
    assert any("pkg/pricing.py:4:" in m for m in matches)
    assert any("tests/test_pricing.py:1:" in m for m in matches)
    assert not any(".git" in m or ".venv" in m or "__pycache__" in m or "node_modules" in m for m in matches)

    # 2. Pure Python fallback returns identical bounded semantics
    res_py = await tool.execute(
        {"query": "calculate_total", "cwd": str(tmp_path), "_force_python_fallback": True}
    )
    assert res_py.success is True
    assert res_py.output["engine"] == "python"
    assert any("pkg/pricing.py:4:" in m for m in res_py.output["matches"])

    # 3. File glob filtering scopes to tests only
    res_glob = await tool.execute(
        {"query": "calculate_total", "file_glob": "tests/*.py", "cwd": str(tmp_path)}
    )
    assert res_glob.success is True
    assert res_glob.output["match_count"] >= 1
    assert all(m.startswith("tests/") for m in res_glob.output["matches"])

    # 4. File discovery mode='files'
    res_files = await tool.execute({"mode": "files", "file_glob": "*.py", "cwd": str(tmp_path)})
    assert res_files.success is True
    assert set(res_files.output["files"]) == {"pkg/formatter.py", "pkg/pricing.py", "tests/test_pricing.py"}

    # 5. Truncation ceiling caps output cleanly
    (tmp_path / "pkg" / "many_lines.py").write_text(
        "\n".join(f"needle_hit_{i} = {i}" for i in range(60)) + "\n",
        encoding="utf-8",
    )
    res_trunc = await tool.execute({"query": "needle_hit_", "max_results": 5, "cwd": str(tmp_path)})
    assert res_trunc.success is True
    assert res_trunc.output["match_count"] == 5
    assert res_trunc.output["truncated"] is True


@pytest.mark.asyncio
async def test_search_code_workspace_boundary_and_structured_errors(tmp_path: Path) -> None:
    """search_code blocks path traversal outside workspace root and surfaces actionable errors."""
    _make_sample_repo(tmp_path)
    tool = SearchCodeTool()

    # Path traversal blocked
    res_escape = await tool.execute({"query": "root", "path": "../..", "cwd": str(tmp_path)})
    assert res_escape.success is False
    assert res_escape.error_type == "INVALID_ARGUMENTS"
    assert "outside workspace root" in (res_escape.error or "")

    # Missing subdirectory returns PATH_NOT_FOUND
    res_missing = await tool.execute({"query": "foo", "path": "nonexistent_dir", "cwd": str(tmp_path)})
    assert res_missing.success is False
    assert res_missing.error_type == "PATH_NOT_FOUND"

    # Empty query in content mode returns INVALID_ARGUMENTS
    res_empty = await tool.execute({"query": "", "mode": "content", "cwd": str(tmp_path)})
    assert res_empty.success is False
    assert res_empty.error_type == "INVALID_ARGUMENTS"

    # Invalid regex syntax returns INVALID_ARGUMENTS
    res_bad_re = await tool.execute({"query": "[unclosed(", "regex": True, "cwd": str(tmp_path)})
    assert res_bad_re.success is False
    assert res_bad_re.error_type == "INVALID_ARGUMENTS"


@pytest.mark.asyncio
async def test_manage_workspace_file_line_numbered_slice_and_surgical_patch(tmp_path: Path) -> None:
    """manage_workspace_file supports start_line/end_line reads, unique patch, structured errors, and rollback."""
    tool = ManageWorkspaceFileTool()
    target = tmp_path / "calc.py"
    original = (
        "def add(a, b):\n"
        "    return a + b\n"
        "\n"
        "def mul(a, b):\n"
        "    result = a * b\n"
        "    return result\n"
        "\n"
        "def sub(a, b):\n"
        "    return a - b\n"
    )
    target.write_text(original, encoding="utf-8")

    # 1. Line-numbered slice read
    res_slice = await tool.execute(
        {"action": "read", "path": "calc.py", "start_line": 4, "end_line": 6, "cwd": str(tmp_path)}
    )
    assert res_slice.success is True
    assert res_slice.output["start_line"] == 4
    assert res_slice.output["end_line"] == 6
    assert res_slice.output["lines_read"] == 3
    assert res_slice.output["total_lines"] == 9
    assert "4: def mul(a, b):" in res_slice.output["numbered_content"]
    assert "6:     return result" in res_slice.output["numbered_content"]

    # 2. Invalid line range returns structured INVALID_ARGUMENTS
    res_bad_range = await tool.execute(
        {"action": "read", "path": "calc.py", "start_line": 8, "end_line": 4, "cwd": str(tmp_path)}
    )
    assert res_bad_range.success is False
    assert res_bad_range.error_type == "INVALID_ARGUMENTS"

    # 3. Missing patch target returns PATCH_TARGET_NOT_FOUND with nearby_lines context
    res_miss = await tool.execute(
        {
            "action": "patch",
            "path": "calc.py",
            "search_text": "def mul(a, b):\n    return a * b * 999",
            "replace_text": "def mul(a, b):\n    return a * b",
            "cwd": str(tmp_path),
        }
    )
    assert res_miss.success is False
    assert res_miss.error_type == "PATCH_TARGET_NOT_FOUND"
    assert isinstance(res_miss.output, dict)
    assert any("def mul(a, b):" in ln for ln in res_miss.output["nearby_lines"])
    assert target.read_text(encoding="utf-8") == original

    # 4. Ambiguous patch target returns INVALID_ARGUMENTS with exact match_lines
    res_ambig = await tool.execute(
        {
            "action": "replace",
            "path": "calc.py",
            "search_text": "return ",
            "replace_text": "return 0 # ",
            "cwd": str(tmp_path),
        }
    )
    assert res_ambig.success is False
    assert res_ambig.error_type == "INVALID_ARGUMENTS"
    assert res_ambig.output["match_lines"] == [2, 6, 9]
    assert target.read_text(encoding="utf-8") == original

    # 5. Unique surgical patch succeeds with backup and rollback restores original
    res_patch = await tool.execute(
        {
            "action": "patch",
            "path": "calc.py",
            "search_text": "    result = a * b\n    return result",
            "replace_text": "    result = a * b\n    return int(result)",
            "cwd": str(tmp_path),
        }
    )
    assert res_patch.success is True
    assert "return int(result)" in target.read_text(encoding="utf-8")
    assert Path(res_patch.output["backup"]).is_file()

    res_rb = await tool.execute({"action": "rollback", "path": "calc.py", "cwd": str(tmp_path)})
    assert res_rb.success is True
    assert target.read_text(encoding="utf-8") == original


@pytest.mark.asyncio
async def test_coding_task_tool_schema_selection_in_orchestrator() -> None:
    """Pure repo coding tasks expose compact coding tools without desktop/browser distractors."""
    assert "search_code" in BUILTIN_TOOLS
    assert "manage_workspace_file" in BUILTIN_TOOLS

    reg = ToolRegistry()
    reg.register(SearchCodeTool())
    reg.register(ManageWorkspaceFileTool())
    reg_names = {(s["function"]["name"]) for s in reg.get_schemas()}
    assert {"search_code", "manage_workspace_file"}.issubset(reg_names)

    def _schema(name: str) -> Dict[str, Any]:
        return {
            "type": "function",
            "function": {"name": name, "description": f"{name} tool", "parameters": {"type": "object", "properties": {}}},
        }

    mixed_schemas: List[Dict[str, Any]] = [
        _schema("manage_workspace_file"),
        _schema("search_code"),
        _schema("execute_command"),
        _schema("verify_outcome"),
        _schema("manage_desktop_window"),
        _schema("manage_media_playback"),
        _schema("send_desktop_notification"),
        _schema("inspect_network"),
        _schema("interact_with_browser"),
        _schema("desktop_control"),
        _schema("capture_screen"),
    ]

    coding_prompt = (
        "Inspect this repository, add support for per-item tax exemption in pricing.py, "
        "add unit tests, and run pytest to verify."
    )
    assert ActuatorArbiter.has_pure_repo_coding_intent(coding_prompt) is True

    # Direct ActuatorArbiter intent filtering check
    intent_filtered = ActuatorArbiter.filter_tool_schemas_for_intent(mixed_schemas, coding_prompt)
    intent_names = {s["function"]["name"] for s in intent_filtered}
    assert intent_names == {"manage_workspace_file", "search_code", "execute_command", "verify_outcome"}

    captured_tool_names: List[str] = []

    async def mock_stream(payload: Dict[str, Any]):
        captured_tool_names.extend(
            (t.get("function", {}).get("name") or t.get("name"))
            for t in (payload.get("tools") or [])
            if isinstance(t, dict)
        )
        yield {"choices": [{"delta": {"content": "Inspected schema surface."}}]}

    orch = NativeOrchestrator(
        stream_provider=mock_stream,
        tool_registry=reg,
        caller_ring=0,
    )
    payload = {
        "model": "mock-coder:4b",
        "messages": [{"role": "user", "content": coding_prompt}],
        "tools": list(mixed_schemas),
    }
    async for _ in orch.generate_stream(payload):
        pass

    assert {"manage_workspace_file", "search_code", "execute_command", "verify_outcome"} == set(captured_tool_names)
    assert "manage_desktop_window" not in captured_tool_names
    assert "interact_with_browser" not in captured_tool_names
    assert "desktop_control" not in captured_tool_names
    assert "manage_media_playback" not in captured_tool_names


@pytest.mark.asyncio
async def test_checkpoint_handles_many_proposals_without_corrupted_proposal_error(tmp_path: Path) -> None:
    """Multi-step coding runs (>24 proposals) must serialize valid checkpoints without CorruptedProposalError."""
    from zelyr.engine.checkpoint import CheckpointManager
    from zelyr.engine.execution_ledger import CentralExecutionLedger, ExecutionStatus, TurnExecutionLedger

    central = CentralExecutionLedger(db_path=str(tmp_path / "ledger.db"))
    try:
        exec_id = "exec_coding_many_proposals"
        central.create_execution(task_prompt="Multi-file coding task", execution_id=exec_id)
        turn_ledger = TurnExecutionLedger()
        turn_ledger.attach_central_ledger(central, exec_id)

        for idx in range(30):
            cid = f"call_{idx}"
            turn_ledger.record_proposed(
                cid,
                "manage_workspace_file",
                {"action": "write", "path": f"file_{idx}.py", "content": "x = 1\n" * 120},
                turn=idx,
            )
            turn_ledger.record_dispatched(cid)
            turn_ledger.record_executed(cid)

        cp = CheckpointManager.capture_checkpoint(
            central,
            exec_id,
            turn_ledger=turn_ledger,
            status=ExecutionStatus.RUNNING,
            verification_status="not_verified",
            planning_state={"depth": 30},
            pending_proposals=[],
            emit_event=False,
            strict=None,
        )
        assert cp is not None
        assert len(cp.pending_actions) <= 24
        assert all(isinstance(p, dict) and p.get("proposal_id") for p in cp.pending_actions)
    finally:
        central.close()


@pytest.mark.asyncio
async def test_manage_workspace_file_patch_trailing_whitespace_tolerance_stays_strict(tmp_path: Path) -> None:
    """Multiline patch tolerates trailing spaces on blank lines while keeping leading indentation and uniqueness strict."""
    target = tmp_path / "item.py"
    target.write_text(
        "class Item:\n"
        "    name: str\n"
        "    qty: int = 1\n"
        "\n"
        "    def total(self) -> int:\n"
        "        return self.qty\n",
        encoding="utf-8",
    )
    tool = ManageWorkspaceFileTool()

    # Wrong leading indentation must still fail closed
    bad_indent = await tool.execute(
        {
            "action": "patch",
            "path": "item.py",
            "search_text": "name: str\nqty: int = 1\n",
            "replace_text": "name: str\nqty: int = 2\n",
            "cwd": str(tmp_path),
        }
    )
    assert bad_indent.success is False
    assert bad_indent.error_type == "PATCH_TARGET_NOT_FOUND"

    # Trailing spaces on blank line ("    \n") match uniquely while leading indentation is exact
    good_blank_ws = await tool.execute(
        {
            "action": "patch",
            "path": "item.py",
            "search_text": "    name: str\n    qty: int = 1\n    \n    def total(self) -> int:",
            "replace_text": "    name: str\n    qty: int = 1\n    exempt: bool = False\n\n    def total(self) -> int:",
            "cwd": str(tmp_path),
        }
    )
    assert good_blank_ws.success is True
    assert "exempt: bool = False" in target.read_text(encoding="utf-8")


def test_git_workspace_cwd_fallback_and_destructive_guard(tmp_path: Path) -> None:
    """GitWorkspaceTool supports cwd fallback for status/diff and blocks destructive commit flags."""
    import subprocess
    from zelyr.tools.git_workspace import GitWorkspaceTool

    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=tmp_path, check=True)
    f = tmp_path / "app.py"
    f.write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=tmp_path, check=True)
    f.write_text("x = 2\n", encoding="utf-8")

    tool = GitWorkspaceTool()
    st = tool.execute({"action": "status", "cwd": str(tmp_path)})
    assert st.success is True
    assert "app.py" in str(st.output)

    df = tool.execute({"action": "diff", "cwd": str(tmp_path)})
    assert df.success is True
    assert "+x = 2" in str(df.output)

    bad = tool.execute({"action": "commit", "cwd": str(tmp_path), "files": ["."], "message": "all"})
    assert bad.success is False
    assert bad.error_type == "invalid_argument"


def test_small_model_coding_narrowing_reserves_coding_core_and_prunes_distractors() -> None:
    """Small-model narrowing prioritizes core coding tools and drops routine/memory/browser distractors."""
    from zelyr.engine.edge_profile import edge_should_attach_tools

    def _schema(name: str) -> Dict[str, Any]:
        return {
            "type": "function",
            "function": {"name": name, "description": f"{name} tool", "parameters": {"type": "object", "properties": {}}},
        }

    coding_prompt = (
        '[Workspace CWD: "/tmp/demo"]\n'
        "Inspect this repository, add unit tests, run pytest, and check git status."
    )
    schemas = [
        _schema("load_skill"),
        _schema("discover_tools"),
        _schema("manage_user_memory"),
        _schema("manage_routine"),
        _schema("remember_fact"),
        _schema("interact_with_browser"),
        _schema("manage_workspace_file"),
        _schema("search_code"),
        _schema("git_workspace"),
        _schema("execute_command"),
    ]
    filtered = ActuatorArbiter.filter_tool_schemas_for_intent(schemas, coding_prompt)
    filtered_names = {s["function"]["name"] for s in filtered}
    assert "manage_routine" not in filtered_names
    assert "remember_fact" not in filtered_names
    assert "interact_with_browser" not in filtered_names

    narrowed = ActuatorArbiter.narrow_schemas_for_small_model(
        filtered,
        coding_prompt,
        active_window={"class": "firefox", "title": "Docs"},
        max_tools=6,
        num_ctx=8192,
        model_name="qwen3.5:4b",
    )
    narrowed_names = {s["function"]["name"] for s in narrowed}
    assert len(narrowed) <= 6
    assert {"manage_workspace_file", "search_code", "git_workspace", "execute_command"}.issubset(narrowed_names)
    # Confirm 1B text-only gating remains untouched
    assert edge_should_attach_tools("Reply with only the word PONG") is False


@pytest.mark.asyncio
async def test_pure_coding_prompt_injects_workspace_cwd_instead_of_active_window(monkeypatch, tmp_path: Path) -> None:
    """Pure repo coding turns inject [Workspace CWD: ...] rather than Hyprland active-window metadata."""
    captured_messages: List[Dict[str, Any]] = []

    async def fake_stream(payload: Dict[str, Any]):
        captured_messages.extend(payload.get("messages") or [])
        yield {"choices": [{"delta": {"content": "done"}}]}

    orch = NativeOrchestrator(stream_provider=fake_stream, caller_ring=0)
    monkeypatch.chdir(tmp_path)

    async def _never_window() -> str:
        return '[Active Window: title="agy", class="kitty", workspace=11]'

    monkeypatch.setattr(orch, "get_active_window_context", _never_window)
    # Exercise the depth=0 context-injection branch by wrapping _stream_model_events
    orch.stream_provider = None
    orch.model_provider = None

    async def _fake_stream_model_events(payload: Dict[str, Any], _base_url: str = "", **_kw):
        captured_messages.extend(payload.get("messages") or [])
        yield {"choices": [{"delta": {"content": "done"}}]}

    monkeypatch.setattr(orch, "_stream_model_events", _fake_stream_model_events)
    monkeypatch.setenv("ZELYR_BROWSER_NATIVE_SOCKET", "/tmp/unused_native_sock")

    payload = {
        "model": "qwen3.5:4b",
        "messages": [{"role": "user", "content": "Inspect this repository and run pytest."}],
    }
    async for _ in orch.generate_stream(payload):
        pass

    user_msgs = [m.get("content", "") for m in captured_messages if m.get("role") == "user"]
    assert user_msgs
    assert f'[Workspace CWD: "{tmp_path}"]' in user_msgs[0]
    assert all("[Active Window:" not in m for m in user_msgs)


@pytest.mark.asyncio
async def test_repeated_failure_loop_is_scoped_by_action_and_path(tmp_path: Path) -> None:
    """Two PATCH_TARGET_NOT_FOUND errors on one file block a 3rd patch on that file (incl. ./path),
    but do NOT block switching to action='write' on that file or patching a different file."""
    turn = 0
    executed_calls: List[tuple[str, Dict[str, Any]]] = []

    def _tc(cid: str, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": cid,
                                "type": "function",
                                "function": {"name": name, "arguments": json.dumps(args)},
                            }
                        ]
                    }
                }
            ]
        }

    async def mock_stream(_payload: Dict[str, Any]):
        nonlocal turn
        turn += 1
        if turn == 1:
            yield _tc("c1", "manage_workspace_file", {"action": "patch", "path": "ledger/formatter.py", "search_text": "bad1", "replace_text": "r1"})
        elif turn == 2:
            yield _tc("c2", "manage_workspace_file", {"action": "patch", "path": "ledger/formatter.py", "search_text": "bad2", "replace_text": "r2"})
        elif turn == 3:
            # 3rd patch on same file using ./ prefix -> must be blocked by repeated_failure_loop
            yield _tc("c3", "manage_workspace_file", {"action": "patch", "path": "./ledger/formatter.py", "search_text": "bad3", "replace_text": "r3"})
        elif turn == 4:
            # Switching to a different file must NOT be blocked
            yield _tc("c4", "manage_workspace_file", {"action": "patch", "path": "ledger/models.py", "search_text": "old", "replace_text": "new"})
        elif turn == 5:
            # Fail twice on pricing.py, then immediately fall back from patch -> write on pricing.py
            yield _tc("c5", "manage_workspace_file", {"action": "patch", "path": "ledger/pricing.py", "search_text": "bad4", "replace_text": "r4"})
        elif turn == 6:
            yield _tc("c6", "manage_workspace_file", {"action": "patch", "path": "ledger/pricing.py", "search_text": "bad5", "replace_text": "r5"})
        elif turn == 7:
            # Switching action patch -> write on same file must NOT be blocked
            yield _tc("c7", "manage_workspace_file", {"action": "write", "path": "ledger/pricing.py", "content": "x = 1\n"})
        else:
            yield {"choices": [{"delta": {"content": "Recovered cleanly."}}]}

    async def mock_exec(name: str, args: Dict[str, Any]) -> str:
        executed_calls.append((name, dict(args)))
        if args.get("action") == "patch" and any(p in str(args.get("path", "")) for p in ("formatter.py", "pricing.py")):
            return json.dumps({
                "success": False,
                "status": "error",
                "error_type": "PATCH_TARGET_NOT_FOUND",
                "error": f"Patch aborted: search_text appeared 0 times in {args.get('path')}.",
                "retryable": True,
            })
        return json.dumps({"success": True, "status": "ok", "output": {"message": "ok"}})

    orch = NativeOrchestrator(
        stream_provider=mock_stream,
        tool_executor=mock_exec,
        tool_schemas=[{
            "type": "function",
            "function": {
                "name": "manage_workspace_file",
                "parameters": {"type": "object", "properties": {"action": {"type": "string"}, "path": {"type": "string"}}},
            },
        }],
        max_steps=15,
    )
    payload = {"messages": [{"role": "user", "content": "Update formatter, models, and pricing"}]}
    async for _ in orch.generate_stream(payload):
        pass

    # c3 was rejected, c4 (different file) and c7 (write fallback) both executed!
    executed_actions = [(a.get("action"), a.get("path")) for _, a in executed_calls]
    assert ("patch", "./ledger/formatter.py") not in executed_actions
    assert ("patch", "ledger/models.py") in executed_actions
    assert ("write", "ledger/pricing.py") in executed_actions

    tool_msgs = [m for m in payload["messages"] if m.get("role") == "tool"]
    rej_c3 = json.loads(tool_msgs[2]["content"])
    assert rej_c3["status"] == "rejected"
    assert rej_c3["reason"] == "repeated_failure_loop"


@pytest.mark.asyncio
async def test_same_file_ping_pong_backstop_trips_after_four_failures() -> None:
    """Persistent failures alternating actions on the exact same file trip the same-file backstop."""
    turn = 0
    executed = 0

    def _tc(cid: str, action: str, idx: int) -> Dict[str, Any]:
        return {
            "choices": [{
                "delta": {
                    "tool_calls": [{
                        "index": 0,
                        "id": cid,
                        "type": "function",
                        "function": {
                            "name": "manage_workspace_file",
                            "arguments": json.dumps({"action": action, "path": "pkg/a.py", "content": f"v{idx}"}),
                        },
                    }]
                }
            }]
        }

    async def mock_stream(_payload: Dict[str, Any]):
        nonlocal turn
        turn += 1
        if turn <= 5:
            yield _tc(f"p{turn}", "patch" if turn % 2 == 1 else "write", turn)
        else:
            yield {"choices": [{"delta": {"content": "Stopped ping-pong."}}]}

    async def mock_exec(_name: str, _args: Dict[str, Any]) -> str:
        nonlocal executed
        executed += 1
        return json.dumps({
            "success": False,
            "status": "error",
            "error_type": "SYNTAX_ERROR",
            "error": "Syntax error in a.py",
            "retryable": True,
        })

    orch = NativeOrchestrator(
        stream_provider=mock_stream,
        tool_executor=mock_exec,
        tool_schemas=[{"type": "function", "function": {"name": "manage_workspace_file", "parameters": {"type": "object", "properties": {}}}}],
        max_steps=10,
    )
    payload = {"messages": [{"role": "user", "content": "Fix pkg/a.py"}]}
    async for _ in orch.generate_stream(payload):
        pass

    assert executed == 4
    tool_msgs = [m for m in payload["messages"] if m.get("role") == "tool"]
    rej = json.loads(tool_msgs[4]["content"])
    assert rej["status"] == "rejected"
    assert rej["reason"] == "repeated_failure_loop"


@pytest.mark.asyncio
async def test_manage_workspace_file_patch_double_escaped_quotes_and_safety(tmp_path: Path) -> None:
    """Patch decodes double-escaped quotes on single-line and multiline targets while keeping uniqueness & AST checks strict."""
    target = tmp_path / "fmt.py"
    original = (
        "def render(val: float) -> str:\n"
        "    head = f\"Total: {val:.2f}\"\n"
        "    return \"ok\"\n"
    )
    target.write_text(original, encoding="utf-8")
    tool = ManageWorkspaceFileTool()

    # 1. Single-line double-escaped quote fallback succeeds + creates .bak
    res1 = await tool.execute({
        "action": "patch",
        "path": "fmt.py",
        "search_text": '    head = f\\"Total: {val:.2f}\\"',
        "replace_text": '    head = f\\"Grand Total: {val:.2f}\\"',
        "cwd": str(tmp_path),
    })
    assert res1.success is True
    assert Path(res1.output["backup"]).is_file()
    assert 'head = f"Grand Total: {val:.2f}"' in target.read_text(encoding="utf-8")

    # 2. Multiline double-escaped quote + newline fallback succeeds
    res2 = await tool.execute({
        "action": "patch",
        "path": "fmt.py",
        "search_text": '    head = f\\"Grand Total: {val:.2f}\\"\\n    return \\"ok\\"',
        "replace_text": '    head = f\\"Grand Total: {val:.2f}\\"\\n    return head',
        "cwd": str(tmp_path),
    })
    assert res2.success is True
    assert "return head" in target.read_text(encoding="utf-8")

    # 3. Ambiguous 2-match target via escaped quotes is strictly rejected without mutating
    dup = tmp_path / "dup.py"
    dup_src = 'a = "same"\nb = "same"\n'
    dup.write_text(dup_src, encoding="utf-8")
    res_dup = await tool.execute({
        "action": "patch",
        "path": "dup.py",
        "search_text": '\\"same\\"',
        "replace_text": '\\"diff\\"',
        "cwd": str(tmp_path),
    })
    assert res_dup.success is False
    assert res_dup.output["occurrences"] == 2
    assert dup.read_text(encoding="utf-8") == dup_src

    # 4. Syntax-breaking replacement via escaped quotes is rejected without mutating
    before_bad = target.read_text(encoding="utf-8")
    res_syn = await tool.execute({
        "action": "patch",
        "path": "fmt.py",
        "search_text": '    head = f\\"Grand Total: {val:.2f}\\"',
        "replace_text": '    head = f\\"broken(',
        "cwd": str(tmp_path),
    })
    assert res_syn.success is False
    assert "SyntaxError" in (res_syn.error or "")
    assert target.read_text(encoding="utf-8") == before_bad
