"""CLI/REPL everyday readiness tests for Task 5."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

REPO = Path(__file__).resolve().parents[1]


def _env(tmp_path: Path) -> Dict[str, str]:
    env = dict(os.environ)
    env.update({
        "HOME": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path / ".config"),
        "XDG_DATA_HOME": str(tmp_path / ".local" / "share"),
        "ZELYR_CONFIG_DIR": str(tmp_path / ".config" / "zelyr"),
        "ZELYR_WORKSPACE_ROOT": str(tmp_path),
        "ZELYR_TESTING": "1",
        "PYTHONWARNINGS": "ignore::SyntaxWarning:anyio",
    })
    return env


def _run_cli(
    args: List[str],
    *,
    tmp_path: Path,
    stdin_text: Optional[str] = None,
    timeout: float = 45.0,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "zelyr.cli.main", *args],
        cwd=str(REPO),
        env=_env(tmp_path),
        input=stdin_text,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def test_top_level_help_lists_everyday_commands(tmp_path: Path) -> None:
    """zelyr --help must list chat/run/resume/doctor/env without traceback."""
    res = _run_cli(["--help"], tmp_path=tmp_path)
    assert res.returncode == 0, res.stderr
    combined = res.stdout + res.stderr
    assert "chat (repl, tui)" in combined
    assert "run" in combined
    assert "resume" in combined
    assert "doctor" in combined
    assert "env (manifest)" in combined

    run_help = _run_cli(["run", "--help"], tmp_path=tmp_path)
    assert run_help.returncode == 0, run_help.stderr
    assert "--verify" in run_help.stdout
    assert "--plan" in run_help.stdout


@pytest.mark.integration
def test_doctor_json_reports_readiness_checks(tmp_path: Path) -> None:
    """zelyr doctor --json performs bounded probes and emits structured checks."""
    res = _run_cli(["doctor", "--json"], tmp_path=tmp_path)
    assert res.returncode == 0, res.stderr
    data = json.loads(res.stdout)
    assert "ready" in data and isinstance(data["ready"], bool)
    checks = data.get("checks") or []
    names = {c.get("check") for c in checks}
    assert {
        "python",
        "ollama_endpoint",
        "ledger_directory",
        "browser_bridge",
        "chromium",
        "tool_registry",
    }.issubset(names)
    assert all(isinstance(c.get("success"), bool) for c in checks)


def test_resume_list_json_runs_against_isolated_home(tmp_path: Path) -> None:
    """zelyr resume --list --json uses the isolated ledger and never touches real config."""
    res = _run_cli(["resume", "--list", "--json"], tmp_path=tmp_path)
    assert res.returncode == 0, res.stderr
    data = json.loads(res.stdout)
    assert data.get("count") == 0
    assert data.get("resumable_tasks") == []
    assert str(tmp_path) in str(data.get("db_path") or "")


def test_chat_exits_cleanly_on_slash_exit(tmp_path: Path) -> None:
    """zelyr chat with piped /exit must terminate without traceback or hanging."""
    res = _run_cli(["chat"], tmp_path=tmp_path, stdin_text="/exit\n", timeout=45.0)
    assert res.returncode == 0, res.stderr
    combined = (res.stdout or "") + (res.stderr or "")
    assert "Traceback" not in combined


def test_repl_help_and_command_registry_cover_required_surfaces() -> None:
    """The REPL command registry exposes every everyday inspection surface."""
    from zelyr.cli.repl import COMMANDS

    required = {
        "/help",
        "/status",
        "/progress",
        "/model",
        "/context",
        "/skills",
        "/policy",
        "/env",
        "/diagnose",
        "/doctor",
        "/undo",
        "/exit",
        "/resume",
    }
    assert required.issubset(set(COMMANDS))
    for cmd in required:
        assert COMMANDS[cmd]
