#!/usr/bin/env python3
"""Export verified PASS eval trajectories into redacted SFT/LoRA training JSONL.

Safety guarantees:
- Exports ONLY records with ``bucket == "PASS"`` (never ``FALSE_SUCCESS``, ``LOOP``, ``BAD_JSON``).
- Excludes ``held_out`` splits by default (refuses to leak held-out prompts into training data).
- Redacts API keys, bearer tokens, private keys, and browser WS secrets via ``_redact_sensitive_text``.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Iterable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from zelyr.engine.execution_ledger import _redact_sensitive_text


def export_pass_trajectories(
    input_paths: Iterable[Path],
    output_path: Path,
    *,
    allow_held_out: bool = False,
) -> dict[str, int]:
    """Filter, redact, and write verified ``PASS`` trajectories to ``output_path``."""
    exported = 0
    skipped_non_pass = 0
    skipped_held_out = 0
    seen_pairs: set[tuple[str, str]] = set()
    lines: list[str] = []

    for src in input_paths:
        if not src.is_file():
            continue
        for raw in src.read_text(encoding="utf-8").splitlines():
            raw = raw.strip()
            if not raw:
                continue
            row = json.loads(raw)
            split = str(row.get("split") or "")
            if split == "held_out" and not allow_held_out:
                skipped_held_out += 1
                continue
            if str(row.get("bucket") or "") != "PASS":
                skipped_non_pass += 1
                continue
            prompt = str(_redact_sensitive_text(str(row.get("prompt") or row.get("id") or "")) or "")
            response = str(_redact_sensitive_text(str(row.get("response") or "")) or "")
            if not response.strip():
                skipped_non_pass += 1
                continue
            key = (prompt, response)
            if key in seen_pairs:
                continue
            seen_pairs.add(key)
            rec = {
                "id": row.get("id"),
                "split": split or "dev",
                "model": row.get("model"),
                "category": row.get("category"),
                "messages": [
                    {"role": "user", "content": prompt},
                    {"role": "assistant", "content": response},
                ],
            }
            lines.append(json.dumps(rec, ensure_ascii=False))
            exported += 1

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(("\n".join(lines) + "\n") if lines else "", encoding="utf-8")
    return {
        "exported": exported,
        "skipped_non_pass": skipped_non_pass,
        "skipped_held_out": skipped_held_out,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Export verified PASS eval trajectories to redacted JSONL.")
    parser.add_argument("--inputs", nargs="+", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--allow-held-out", action="store_true", default=False)
    args = parser.parse_args()
    stats = export_pass_trajectories(args.inputs, args.output, allow_held_out=args.allow_held_out)
    print(json.dumps(stats, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
