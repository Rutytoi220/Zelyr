"""Unit and integration tests for Zelyr's autonomous repository coding tools and routing."""

from __future__ import annotations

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
