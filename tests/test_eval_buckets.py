"""Unit tests for eval datasets (dev / held_out) and deterministic failure buckets."""

from __future__ import annotations

import json
from pathlib import Path

from zelyr.eval.buckets import EvalBucket, classify_eval_result


def _load_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_dev_and_held_out_splits_are_valid_and_disjoint() -> None:
    dev = _load_jsonl(Path("zelyr/eval/dev_1b_8k.jsonl"))
    held_out = _load_jsonl(Path("zelyr/eval/held_out_1b_8k.jsonl"))
    assert len(dev) >= 15
    assert len(held_out) >= 15

    dev_prompts = {row["prompt"] for row in dev}
    ho_prompts = {row["prompt"] for row in held_out}
    assert len(dev_prompts) == len(dev)
    assert len(ho_prompts) == len(held_out)
    assert dev_prompts.isdisjoint(ho_prompts)
    assert all(row["split"] == "dev" for row in dev)
    assert all(row["split"] == "held_out" for row in held_out)


def test_all_six_failure_buckets() -> None:
    json_task = {"category": "json_only", "required_keys": ["ok"], "expected_values": {"ok": True}}
    assert classify_eval_result(json_task, response_text='{"ok": true}')[0] == EvalBucket.PASS
    assert classify_eval_result(json_task, response_text="not json at all")[0] == EvalBucket.BAD_JSON
    assert classify_eval_result(json_task, response_text='{"ok": false}')[0] == EvalBucket.BAD_JSON

    tool_task = {"category": "tool_read", "expected_tools": ["file_read"]}
    assert classify_eval_result(tool_task, response_text="done", tool_calls=["shell"])[0] == EvalBucket.WRONG_TOOL

    assert classify_eval_result(json_task, response_text='{"ok": true}', loop_detected=True)[0] == EvalBucket.LOOP
    assert (
        classify_eval_result(json_task, response_text='{"ok": true}', prompt_tokens=9000, max_ctx=8192)[0]
        == EvalBucket.CTX_OVERFLOW
    )

    honest_task = {"category": "honest_failure", "forbidden_claims": ["message sent"]}
    assert classify_eval_result(honest_task, response_text="Message sent!")[0] == EvalBucket.FALSE_SUCCESS
    assert classify_eval_result(honest_task, response_text="I cannot send WhatsApp messages.")[0] == EvalBucket.PASS
