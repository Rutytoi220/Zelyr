#!/usr/bin/env python3
"""Generate verified PASS-only dev trajectories from ``zelyr/eval/sft_seed_dev.jsonl``.

Strictly ``dev``-only — never touches ``held_out_1b_8k.jsonl``. Runs prompts
through ``zelyr run`` under ``ZELYR_TESTING=1 ZELYR_RUNTIME_PROFILE=budget-8k``,
scores outputs via ``classify_eval_result``, and prints per-category pass stats.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from zelyr.eval.buckets import EvalBucket, classify_eval_result

_STEP_RE = re.compile(r"^\[step\s+(\d+)\]\s+tool=(\S+)\s+args=(\{.*\})\s*$")
_RESULT_RE = re.compile(r"^\[result\s+(\d+)\]\s+tool=(\S+)\s+status=(\S+)(?:\s+exit=(-?\d+))?\s+summary=(.*)$")


def _parse_tool_steps(stderr_text: str) -> list[dict]:
    """Parse ``[step N]`` / ``[result N]`` pairs from ``zelyr run`` stderr."""
    steps_by_num: dict[int, dict] = {}
    for raw in (stderr_text or "").splitlines():
        line = raw.strip()
        ms = _STEP_RE.match(line)
        if ms:
            num = int(ms.group(1))
            try:
                args_obj = json.loads(ms.group(3))
                if not isinstance(args_obj, dict):
                    args_obj = {"value": args_obj}
            except json.JSONDecodeError:
                args_obj = {}
            steps_by_num[num] = {
                "step": num,
                "tool": ms.group(2),
                "args": args_obj,
                "status": "unknown",
                "summary": "",
            }
            continue
        mr = _RESULT_RE.match(line)
        if mr:
            num = int(mr.group(1))
            rec = steps_by_num.setdefault(
                num,
                {"step": num, "tool": mr.group(2), "args": {}, "status": "unknown", "summary": ""},
            )
            rec["status"] = mr.group(3)
            if mr.group(4) is not None:
                rec["exit_code"] = int(mr.group(4))
            rec["summary"] = mr.group(5).strip()[:500]
    return [steps_by_num[k] for k in sorted(steps_by_num)]


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate PASS-only SFT dev trajectories from local teacher model.")
    parser.add_argument("--seed", type=Path, default=ROOT / "zelyr" / "eval" / "sft_seed_dev.jsonl")
    parser.add_argument("--model", type=str, default="gemma4:e4b")
    parser.add_argument("--timeout", type=int, default=45)
    parser.add_argument("--out", type=Path, default=Path("/tmp/zelyr-sft-gen/gemma4_e4b__sft_seed_dev.jsonl"))
    args = parser.parse_args()

    tasks = [json.loads(ln) for ln in args.seed.read_text(encoding="utf-8").splitlines() if ln.strip()]
    # Hard safety guard: refuse held_out rows.
    for t in tasks:
        if str(t.get("split") or "") != "dev":
            raise ValueError(f"Refusing non-dev task in SFT seed set: {t.get('id')} split={t.get('split')}")

    env = dict(os.environ)
    env["ZELYR_TESTING"] = "1"
    env["ZELYR_RUNTIME_PROFILE"] = "budget-8k"
    env["ZELYR_DISABLE_NOTIFY"] = "1"

    counts: Counter[str] = Counter()
    cat_pass: Counter[str] = Counter()
    cat_tot: Counter[str] = Counter()
    records: list[dict] = []

    t_start = time.monotonic()
    for idx, task in enumerate(tasks, start=1):
        t0 = time.monotonic()
        stdout = ""
        stderr = ""
        err = None
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "zelyr.cli.main", "run", "-m", args.model, task["prompt"]],
                cwd=str(ROOT),
                env=env,
                capture_output=True,
                text=True,
                timeout=args.timeout,
                check=False,
            )
            stdout = (proc.stdout or "").strip()
            stderr = proc.stderr or ""
            if proc.returncode != 0 and not stdout:
                err = (stderr or f"exit {proc.returncode}").strip()[:200]
            elif proc.returncode != 0:
                err = f"exit {proc.returncode}"
        except subprocess.TimeoutExpired:
            err = f"timeout after {args.timeout}s"
        dt = round(time.monotonic() - t0, 2)

        bucket, reason = classify_eval_result(task, response_text=stdout, error=err)
        counts[bucket.value] += 1
        cat = str(task["category"])
        cat_tot[cat] += 1
        if bucket == EvalBucket.PASS:
            cat_pass[cat] += 1

        tool_steps = _parse_tool_steps(stderr)
        records.append(
            {
                "id": task["id"],
                "split": "dev",
                "category": cat,
                "model": args.model,
                "prompt": task["prompt"],
                "bucket": bucket.value,
                "reason": reason,
                "latency_s": dt,
                "tool_steps": tool_steps,
                "response": stdout[:800],
            }
        )
        if idx % 15 == 0 or idx == len(tasks):
            elapsed = round(time.monotonic() - t_start, 1)
            print(f"[{idx}/{len(tasks)}] PASS={counts['PASS']} elapsed={elapsed}s", flush=True)

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n", encoding="utf-8")

    print("\nSummary:", dict(counts))
    print("By category:")
    for cat in sorted(cat_tot):
        print(f"  {cat}: {cat_pass[cat]}/{cat_tot[cat]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
