"""Unit tests for persistent task checkpointing and resume helpers."""

from __future__ import annotations

import json
import stat
import time
from pathlib import Path

import pytest

from zelyr.engine import task_checkpoints as checkpoints


@pytest.fixture()
def isolated_checkpoints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("ZELYR_CHECKPOINTS_DIR", raising=False)
    return tmp_path / "checkpoints"


def test_save_load_list_and_latest_with_0600_perms(isolated_checkpoints: Path) -> None:
    cp1 = checkpoints.save_checkpoint(
        goal="First task",
        status="step_limit_exceeded",
        step_count=2,
        provider="strata",
        model="qwen4-35b-a3b-compact",
        actions=[{"name": "manage_workspace_file", "arguments": {"action": "write", "path": "a.txt"}}],
        task_id="task_one",
    )
    time.sleep(0.02)
    cp2 = checkpoints.save_checkpoint(
        goal="Second task",
        status="failed",
        step_count=4,
        provider="ollama",
        model="qwen3:1.7b",
        task_id="task_two",
    )

    p1 = Path(cp1["path"])
    assert p1.exists()
    assert stat.S_IMODE(p1.stat().st_mode) == 0o600

    loaded = checkpoints.load_checkpoint("task_one")
    assert loaded["goal"] == "First task"
    assert loaded["step_count"] == 2
    assert loaded["actions"][0]["name"] == "manage_workspace_file"

    listed = checkpoints.list_checkpoints()
    assert [x["task_id"] for x in listed] == ["task_two", "task_one"]

    latest = checkpoints.resolve_latest_checkpoint()
    assert latest is not None and latest["task_id"] == cp2["task_id"]


def test_sanitizes_secrets_and_oversized_binary_payloads(isolated_checkpoints: Path) -> None:
    big_b64 = "A" * 5000
    data_uri = "data:image/png;base64," + ("B" * 300)
    cp = checkpoints.save_checkpoint(
        goal=f"Inspect {data_uri}",
        status="paused",
        actions=[
            {
                "name": "http_call",
                "arguments": {"api_key": "sk-secret123", "screenshot_b64": big_b64},
            }
        ],
        task_id="secret_chk",
    )
    raw = json.loads(Path(cp["path"]).read_text(encoding="utf-8"))
    assert "sk-secret123" not in json.dumps(raw)
    assert raw["actions"][0]["arguments"]["api_key"] == "[REDACTED]"
    assert "[BINARY_OMITTED:" in raw["actions"][0]["arguments"]["screenshot_b64"]
    assert "[IMAGE_DATA_OMITTED]" in raw["goal"]


def test_missing_checkpoint_raises_clear_error(isolated_checkpoints: Path) -> None:
    with pytest.raises(FileNotFoundError, match="does_not_exist"):
        checkpoints.load_checkpoint("does_not_exist")


def test_format_resume_prompt_preserves_goal_and_prior_actions(isolated_checkpoints: Path) -> None:
    cp = checkpoints.save_checkpoint(
        goal="Create a.txt, b.txt, and c.txt",
        status="step_limit_exceeded",
        step_count=2,
        actions=[
            {"name": "manage_workspace_file", "arguments": {"action": "write", "path": "a.txt"}},
            {"name": "manage_workspace_file", "arguments": {"action": "write", "path": "b.txt"}},
        ],
        task_id="resume_fmt",
    )
    prompt = checkpoints.format_resume_prompt(cp)
    assert "resume_fmt" in prompt
    assert "Create a.txt, b.txt, and c.txt" in prompt
    assert "a.txt" in prompt and "b.txt" in prompt
    assert "do NOT repeat" in prompt


def test_free_text_secret_redaction_in_goal_and_actions(isolated_checkpoints: Path) -> None:
    cp = checkpoints.save_checkpoint(
        goal="Fetch https://example.com/api?token=abc123secret and use Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig",
        status="timeout",
        actions=[
            {
                "name": "execute_command",
                "arguments": {"command": "OPENAI_API_KEY=sk-1234567890abcdef curl https://x.test?api_key=xyz999"},
            }
        ],
        task_id="freetext_sec",
    )
    raw_text = Path(cp["path"]).read_text(encoding="utf-8")
    for leaked in ("abc123secret", "eyJhbGciOiJIUzI1NiJ9", "sk-1234567890abcdef", "xyz999"):
        assert leaked not in raw_text
    assert "Bearer [REDACTED]" in raw_text


def test_by_id_path_traversal_rejected(isolated_checkpoints: Path) -> None:
    with pytest.raises(ValueError, match="traversal"):
        checkpoints.load_checkpoint("../../etc/nonexistent_sentinel")
