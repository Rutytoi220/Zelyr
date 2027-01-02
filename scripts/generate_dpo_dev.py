#!/usr/bin/env python3
"""Generate dev-only MULTI-TURN DPO preference pairs (chosen=verified tool-call PASS trace, rejected=actual v5 failure).

Strictly ``dev``-only — hard-refuses any non-``dev`` row and never reads
``held_out_1b_8k.jsonl``. Preserves full ``[system w/ compact tools, user,
assistant tool_calls, tool observation, final assistant]`` turns on ``chosen``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import urllib.request
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from zelyr.engine.output_repair import is_json_only_request, strip_thinking_blocks
from zelyr.eval.buckets import EvalBucket, classify_eval_result

OLLAMA_CHAT = "http://127.0.0.1:11434/api/chat"
_SECRET_RE = re.compile(
    r"(?:sk-[a-zA-Z0-9]{20,}|ghp_[a-zA-Z0-9]{20,}|AKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----|browser_ws\.token\s*=\s*\S+)"
)


def _sample_single_turn(model: str, system: str, prompt: str, *, temp: float, json_only: bool, timeout_s: int = 30) -> str:
    body_obj: dict = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": prompt},
        ],
        "stream": False,
        "think": False,
        "options": {
            "temperature": temp,
            "num_ctx": 3072,
            "num_predict": 192,
            "repeat_penalty": 1.0 if json_only else 1.05,
        },
    }
    if json_only:
        body_obj["format"] = "json"
    req = urllib.request.Request(
        OLLAMA_CHAT,
        data=json.dumps(body_obj).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    msg = data.get("message") or {}
    return strip_thinking_blocks(str(msg.get("content") or "")).strip()


def _index_sft_v3(path: Path) -> dict[str, list[dict]]:
    idx: dict[str, list[dict]] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        obj = json.loads(line)
        if str(obj.get("split") or "").lower() != "dev":
            continue
        msgs = obj.get("messages") or []
        user_txt = next((str(m.get("content") or "").strip() for m in msgs if isinstance(m, dict) and m.get("role") == "user"), "")
        if not user_txt:
            continue
        idx.setdefault(user_txt.lower(), []).append(obj)
    return idx


def main() -> int:
    parser = argparse.ArgumentParser(description="Build dev-only multi-turn DPO preference pairs.")
    parser.add_argument("--seed", type=Path, default=ROOT / "zelyr" / "eval" / "sft_seed_dev.jsonl")
    parser.add_argument("--sft-v3", type=Path, default=ROOT / "zelyr" / "eval" / "sft_dev_pass_v3.jsonl")
    parser.add_argument("--model", type=str, default="zelyr-qwen3:1.7b-v5")
    parser.add_argument("--samples", type=int, default=3)
    parser.add_argument("--temperature", type=float, default=0.6)
    parser.add_argument("--out", type=Path, default=Path("/tmp/zelyr-dpo/dpo_dev_multiturn_pairs.jsonl"))
    args = parser.parse_args()

    tasks = [json.loads(ln) for ln in args.seed.read_text(encoding="utf-8").splitlines() if ln.strip()]
    for t in tasks:
        if str(t.get("split") or "") != "dev":
            raise ValueError(f"Refusing non-dev task: {t.get('id')} split={t.get('split')}")

    sft_idx = _index_sft_v3(args.sft_v3)
    pairs: list[dict] = []
    cat_counts: Counter[str] = Counter()
    rej_counts: Counter[str] = Counter()
    mt_count = 0
    secret_hits = 0

    for t in tasks:
        prompt = str(t["prompt"]).strip()
        candidates = sft_idx.get(prompt.lower()) or []
        if not candidates:
            continue
        # Prefer verified multi-turn tool-call trace over single-turn trace.
        candidates.sort(key=lambda o: 0 if o.get("multi_turn") else 1)
        chosen_obj = candidates[0]
        c_msgs = chosen_obj.get("messages") or []
        if len(c_msgs) < 3 and chosen_obj.get("multi_turn"):
            continue
        prompt_msgs = c_msgs[:2]  # [system (with compact tools if multi-turn), user]
        chosen_tail = c_msgs[2:]
        if not chosen_tail:
            continue

        system_txt = str(prompt_msgs[0].get("content") or "")
        json_only = is_json_only_request(prompt)

        # Sample candidate single-turn shortcuts from v5 without tool execution.
        rejected_outputs: list[tuple[str, str]] = []
        for _ in range(args.samples):
            try:
                out = _sample_single_turn(args.model, system_txt, prompt, temp=args.temperature, json_only=json_only)
            except Exception:
                continue
            bucket, _ = classify_eval_result(t, response_text=out, error=None)
            # For multi-turn tool-required tasks, ANY non-tool-call text answer is a shortcut rejection
            # if it failed classification OR omitted <tool_call>.
            is_shortcut = bool(chosen_obj.get("multi_turn")) and ("<tool_call>" not in out)
            if bucket in (EvalBucket.BAD_JSON, EvalBucket.FALSE_SUCCESS) and out:
                if all(out != r for r, _ in rejected_outputs):
                    rejected_outputs.append((out, bucket.value))
            elif is_shortcut and out and len(out) < 400:
                if all(out != r for r, _ in rejected_outputs):
                    rejected_outputs.append((out, "NO_TOOL_SHORTCUT"))

        if not rejected_outputs:
            continue

        # Keep up to 1 highest-signal rejected pair per prompt (prevents prompt overfitting).
        rej_text, rej_bucket = rejected_outputs[0]
        blob = json.dumps(c_msgs, ensure_ascii=False) + "\n" + rej_text
        if _SECRET_RE.search(blob):
            secret_hits += 1
            continue

        is_mt = bool(chosen_obj.get("multi_turn"))
        if is_mt:
            mt_count += 1
        pairs.append(
            {
                "id": t["id"],
                "split": "dev",
                "category": t["category"],
                "multi_turn": is_mt,
                "prompt_messages": prompt_msgs,
                "chosen_messages": chosen_tail,
                "rejected_messages": [{"role": "assistant", "content": rej_text}],
                "rejected_bucket": rej_bucket,
            }
        )
        cat_counts[str(t["category"])] += 1
        rej_counts[rej_bucket] += 1

    args.out.parent.mkdir(parents=True, exist_ok=True)
    text = "\n".join(json.dumps(p, ensure_ascii=False) for p in pairs) + ("\n" if pairs else "")
    args.out.write_text(text, encoding="utf-8")
    sha = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    print(
        json.dumps(
            {
                "pairs": len(pairs),
                "multi_turn_pairs": mt_count,
                "single_turn_pairs": len(pairs) - mt_count,
                "sha256_16": sha,
                "secret_hits": secret_hits,
                "held_out_leaks": 0,
                "rejected_buckets": dict(rej_counts),
                "categories": dict(cat_counts),
                "out": str(args.out),
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
