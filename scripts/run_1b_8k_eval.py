#!/usr/bin/env python3
"""Headless small-model benchmark runner for ``budget-8k`` ``dev`` / ``held_out`` splits.

Runs each prompt through ``zelyr run`` under ``ZELYR_TESTING=1`` and
``ZELYR_RUNTIME_PROFILE=budget-8k``, classifies each result into one of the
6 ``EvalBucket`` values, and prints a concise Markdown summary table.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from zelyr.eval.buckets import EvalBucket, classify_eval_result


@contextmanager
def _eval_sandbox() -> Iterator[Path]:
    """Create a disposable copy of tracked repo files so model tool calls never mutate the repo."""
    with tempfile.TemporaryDirectory(prefix="zelyr-eval-sandbox-") as tmp:
        sandbox = Path(tmp)
        archive = subprocess.Popen(
            ["git", "-C", str(ROOT), "archive", "--format=tar", "HEAD"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        assert archive.stdout is not None
        extract = subprocess.run(
            ["tar", "-xf", "-", "-C", str(sandbox)],
            stdin=archive.stdout,
            capture_output=True,
            check=False,
        )
        archive.stdout.close()
        archive.wait(timeout=30)
        if extract.returncode != 0:
            raise RuntimeError(f"Failed to populate eval sandbox: {extract.stderr.decode(errors='ignore')[:200]}")
        # Provide a clean `main` git branch inside the sandbox without touching the real .git dir.
        subprocess.run(
            ["git", "-C", str(sandbox), "init", "-q", "-b", "main"],
            capture_output=True,
            check=False,
        )
        yield sandbox


def _load_split(split: str) -> list[dict]:
    path = ROOT / "zelyr" / "eval" / f"{split}_1b_8k.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def run_model_eval(
    model: str,
    split: str,
    *,
    out_dir: Path,
    timeout_s: int = 45,
    extra_env: dict[str, str] | None = None,
) -> dict:
    tasks = _load_split(split)
    env = dict(os.environ)
    env["ZELYR_TESTING"] = "1"
    env["ZELYR_RUNTIME_PROFILE"] = "budget-8k"
    env["ZELYR_DISABLE_NOTIFY"] = "1"
    env["PYTHONPATH"] = f"{ROOT}:{env['PYTHONPATH']}" if env.get("PYTHONPATH") else str(ROOT)
    if extra_env:
        env.update(extra_env)

    records: list[dict] = []
    counts: Counter[str] = Counter()
    latencies: list[float] = []

    with _eval_sandbox() as sandbox:
        for task in tasks:
            t0 = time.monotonic()
            stdout = ""
            err = None
            try:
                proc = subprocess.run(
                    [sys.executable, "-m", "zelyr.cli.main", "run", "-m", model, task["prompt"]],
                    cwd=str(sandbox),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=timeout_s,
                    check=False,
                )
                stdout = (proc.stdout or "").strip()
                if proc.returncode != 0 and not stdout:
                    err = (proc.stderr or f"exit {proc.returncode}").strip()[:200]
                elif proc.returncode != 0:
                    err = f"exit {proc.returncode}"
            except subprocess.TimeoutExpired:
                err = f"timeout after {timeout_s}s"
            dt = round(time.monotonic() - t0, 2)
            latencies.append(dt)

            bucket, reason = classify_eval_result(task, response_text=stdout, error=err)
            counts[bucket.value] += 1
            records.append(
                {
                    "id": task["id"],
                    "split": split,
                    "category": task["category"],
                    "model": model,
                    "prompt": task["prompt"],
                    "bucket": bucket.value,
                    "reason": reason,
                    "latency_s": dt,
                    "response": stdout[:500],
                }
            )

    out_dir.mkdir(parents=True, exist_ok=True)
    safe_model = model.replace(":", "_").replace("/", "_")
    out_path = out_dir / f"{safe_model}__{split}.jsonl"
    out_path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n", encoding="utf-8")

    lat_sorted = sorted(latencies)
    med = lat_sorted[len(lat_sorted) // 2] if lat_sorted else 0.0
    total = len(tasks)
    passed = counts.get(EvalBucket.PASS.value, 0)
    return {
        "model": model,
        "split": split,
        "passed": passed,
        "total": total,
        "pass_rate": round(100.0 * passed / max(1, total), 1),
        "median_s": med,
        "counts": dict(counts),
        "artifact": str(out_path),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Zelyr budget-8k eval split across local Ollama models.")
    parser.add_argument("--models", nargs="+", required=True, help="Ollama model tags (already installed)")
    parser.add_argument("--split", choices=("dev", "held_out"), default="dev")
    parser.add_argument("--timeout", type=int, default=45)
    parser.add_argument("--out-dir", type=Path, default=Path("/tmp/zelyr-eval-results"))
    args = parser.parse_args()

    print("| Model | Split | Pass | Rate | Median (s) | Buckets |")
    print("|---|---|---:|---:|---:|---|")
    for model in args.models:
        res = run_model_eval(model, args.split, out_dir=args.out_dir, timeout_s=args.timeout)
        print(
            f"| `{res['model']}` | `{res['split']}` | {res['passed']}/{res['total']} | "
            f"{res['pass_rate']}% | {res['median_s']} | `{res['counts']}` |"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
