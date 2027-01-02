"""Unit tests for trajectory JSONL exporter (secret redaction + held_out exclusion)."""

from __future__ import annotations

import json
from pathlib import Path

from scripts.export_trajectories import export_pass_trajectories


def test_export_trajectories_filters_non_pass_held_out_and_redacts_secrets(tmp_path: Path) -> None:
    src = tmp_path / "results.jsonl"
    out = tmp_path / "train.jsonl"
    rows = [
        {"id": "d1", "split": "dev", "model": "qwen3:1.7b", "category": "json_only", "bucket": "PASS", "prompt": "p1", "response": '{"ok": true}'},
        {"id": "d2", "split": "dev", "model": "qwen3:1.7b", "category": "json_only", "bucket": "BAD_JSON", "prompt": "p2", "response": "bad"},
        {"id": "d3", "split": "dev", "model": "qwen3:1.7b", "category": "plain_chat", "bucket": "PASS", "prompt": "p3", "response": "Token is sk-1234567890abcdefghijklmnop done"},
        {"id": "h1", "split": "held_out", "model": "qwen3:1.7b", "category": "json_only", "bucket": "PASS", "prompt": "h1", "response": '{"secret": 1}'},
    ]
    src.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    stats = export_pass_trajectories([src], out)
    assert stats == {
        "exported": 2,
        "multi_turn": 0,
        "single_turn": 2,
        "skipped_non_pass": 1,
        "skipped_held_out": 1,
    }

    text = out.read_text(encoding="utf-8")
    assert "sk-1234567890abcdefghijklmnop" not in text
    assert "h1" not in text
    exported = [json.loads(line) for line in text.splitlines() if line.strip()]
    assert len(exported) == 2
    assert exported[0]["messages"][1]["content"] == '{"ok": true}'
