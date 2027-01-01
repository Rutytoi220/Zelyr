#!/usr/bin/env python3
"""Train and evaluate the fast (<10 ms CPU) SmartRouter task-profile classifier.

Trains strictly on ``zelyr/eval/smart_router_dev.jsonl`` and scores on the
disjoint ``zelyr/eval/smart_router_held_out.jsonl`` split. Outputs accuracy,
complexity MAE, 6x6 confusion matrix, and p50/p95 CPU latency.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from zelyr.engine.task_classifier import (
    DOMAIN_TO_IDX,
    DOMAINS,
    TaskProfileClassifier,
    default_model_artifact_path,
    load_labeled_split,
)


def _evaluate(clf: TaskProfileClassifier, rows: list[dict], *, repeats: int = 5) -> dict:
    correct = 0
    abs_err = 0.0
    n_cls = len(DOMAINS)
    cm = np.zeros((n_cls, n_cls), dtype=int)
    latencies: list[float] = []

    for r in rows:
        pred = clf.predict(r["prompt"])
        latencies.append(pred.latency_ms)
        true_i = DOMAIN_TO_IDX[r["domain"]]
        pred_i = DOMAIN_TO_IDX[pred.domain]
        cm[true_i, pred_i] += 1
        if pred.domain == r["domain"]:
            correct += 1
        abs_err += abs(pred.complexity - float(r["complexity"]))

    # Additional timing passes for stable p50/p95 latency measurements.
    for _ in range(max(0, repeats - 1)):
        for r in rows:
            latencies.append(clf.predict(r["prompt"]).latency_ms)

    arr = np.array(latencies, dtype=np.float64)
    return {
        "n": len(rows),
        "accuracy": correct / max(1, len(rows)),
        "correct": correct,
        "complexity_mae": abs_err / max(1, len(rows)),
        "confusion": cm,
        "p50_ms": float(np.percentile(arr, 50)),
        "p95_ms": float(np.percentile(arr, 95)),
    }


def _print_confusion_matrix(cm: np.ndarray) -> None:
    label_w = 12
    header = " " * label_w + " ".join(f"{d[:6]:>6}" for d in DOMAINS)
    print(header)
    for i, d in enumerate(DOMAINS):
        row = " ".join(f"{int(cm[i, j]):>6}" for j in range(len(DOMAINS)))
        print(f"{d:<{label_w}}{row}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Train SmartRouter task-profile classifier on dev split.")
    parser.add_argument(
        "--dev",
        type=Path,
        default=ROOT / "zelyr" / "eval" / "smart_router_dev.jsonl",
    )
    parser.add_argument(
        "--held-out",
        type=Path,
        default=ROOT / "zelyr" / "eval" / "smart_router_held_out.jsonl",
    )
    parser.add_argument("--out", type=Path, default=default_model_artifact_path())
    args = parser.parse_args()

    dev_rows = load_labeled_split(args.dev)
    ho_rows = load_labeled_split(args.held_out)

    # Guard against accidental prompt leakage between dev and held_out.
    dev_prompts = {r["prompt"].strip().lower() for r in dev_rows}
    ho_prompts = {r["prompt"].strip().lower() for r in ho_rows}
    overlap = dev_prompts & ho_prompts
    if overlap:
        print(f"ERROR: {len(overlap)} overlapping prompt(s) between dev and held_out!", file=sys.stderr)
        return 1

    clf = TaskProfileClassifier()
    clf.fit(
        [r["prompt"] for r in dev_rows],
        [r["domain"] for r in dev_rows],
        [float(r["complexity"]) for r in dev_rows],
    )
    saved = clf.save(args.out)

    dev_res = _evaluate(clf, dev_rows, repeats=3)
    ho_res = _evaluate(clf, ho_rows, repeats=10)

    print(f"Saved artifact: {saved} ({saved.stat().st_size} bytes)")
    print(f"dev      : {dev_res['correct']}/{dev_res['n']} ({dev_res['accuracy']*100:.1f}%) | complexity MAE={dev_res['complexity_mae']:.3f}")
    print(
        f"held_out : {ho_res['correct']}/{ho_res['n']} ({ho_res['accuracy']*100:.1f}%) | "
        f"complexity MAE={ho_res['complexity_mae']:.3f} | "
        f"p50={ho_res['p50_ms']:.3f} ms | p95={ho_res['p95_ms']:.3f} ms"
    )
    print("\nheld_out Confusion Matrix (rows=true, cols=pred):")
    _print_confusion_matrix(ho_res["confusion"])
    return 0 if ho_res["p95_ms"] < 10.0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
