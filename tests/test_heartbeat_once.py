"""Unit tests for safe proactive HEARTBEAT.md --once runner and fail-closed mutation blocking."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from zelyr.engine.skills_and_memory import run_heartbeat_check

ROOT = Path(__file__).resolve().parents[1]


def test_heartbeat_blocks_mutations_fail_closed(tmp_path: Path) -> None:
    hb = tmp_path / "HEARTBEAT.md"
    hb.write_text(
        "- shell: rm -rf /tmp/fake\n"
        "- sudo apt upgrade\n"
        "- git push origin main\n",
        encoding="utf-8",
    )
    res = run_heartbeat_check(tmp_path, dry_run=True)
    assert res["ok"] is False
    assert res["status"] == "HEARTBEAT_ALERT"
    assert res["alerts"] == 3
    assert all(c["status"] == "blocked_mutation" for c in res["checks"])


def test_heartbeat_once_cli_silent_when_ok_and_alerts_on_blocked(tmp_path: Path) -> None:
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    hb = cfg / "HEARTBEAT.md"
    # Unsupported/harmless informational check stays OK and silent in --once mode.
    hb.write_text("- All routine notes look nominal\n", encoding="utf-8")

    env = {**os.environ, "ZELYR_CONFIG_DIR": str(cfg), "ZELYR_TESTING": "1", "ZELYR_DISABLE_NOTIFY": "1"}
    p_ok = subprocess.run(
        [sys.executable, "-m", "zelyr.cli.main", "heartbeat", "--once", "--dry-run"],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert p_ok.returncode == 0
    assert p_ok.stdout.strip() == ""

    # Mutating check must alert and exit non-zero (fail-closed).
    hb.write_text("- shell: rm -rf /tmp/never\n", encoding="utf-8")
    p_fail = subprocess.run(
        [sys.executable, "-m", "zelyr.cli.main", "heartbeat", "--once", "--dry-run"],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert p_fail.returncode == 1
    assert "blocked" in p_fail.stdout.lower()
