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


def _redact_obj(obj: object) -> object:
    if isinstance(obj, str):
        return str(_redact_sensitive_text(obj) or "")
    if isinstance(obj, dict):
        return {k: _redact_obj(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact_obj(v) for v in obj]
    return obj


def _compact_tool_prompt_block(prompt: str, cached_schemas: list[dict] | None) -> str:
    """Build exact ``budget-8k`` micro system prompt including compact tool definitions."""
    if not cached_schemas:
        return "Local Linux assistant. Be concise. One tool call per step. Never guess filenames."
    from zelyr.engine.edge_profile import build_micro_system_prompt, select_edge_tools
    from zelyr.engine.schema_compact import CompactSchemaGenerator
    from zelyr.engine.tool_diet import select_tools_for_goal

    subset = select_tools_for_goal(prompt, cached_schemas, max_tools=6)
    selected = CompactSchemaGenerator.compact_schemas(select_edge_tools(prompt, subset, max_tools=3))
    return build_micro_system_prompt(
        selected,
        use_native_tools=True,
        no_think=False,
        include_tools=True,
        has_active_context=False,
    )


def _build_messages(
    prompt: str,
    response: str,
    tool_steps: list[dict],
    *,
    compact_schemas: list[dict] | None = None,
) -> list[dict]:
    """Build single-turn or full multi-turn ``tool_calls -> tool -> assistant`` messages."""
    msgs: list[dict] = []
    valid_steps = [
        s for s in (tool_steps or [])
        if isinstance(s, dict) and str(s.get("tool") or "").strip()
    ]
    if valid_steps:
        msgs.append(
            {
                "role": "system",
                "content": _compact_tool_prompt_block(prompt, compact_schemas),
            }
        )
    msgs.append({"role": "user", "content": prompt})
    # Cap duplicate consecutive tool steps to keep trajectories clean and non-loopy.
    prev_sig = None
    for s in valid_steps[:4]:
        tool_name = str(s["tool"]).strip()
        args = _redact_obj(s.get("args") if isinstance(s.get("args"), dict) else {})
        sig = (tool_name, json.dumps(args, sort_keys=True))
        if sig == prev_sig:
            continue
        prev_sig = sig
        summary = str(_redact_sensitive_text(str(s.get("summary") or s.get("status") or "ok")) or "ok")
        msgs.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "type": "function",
                        "function": {
                            "name": tool_name,
                            "arguments": args,
                        },
                    }
                ],
            }
        )
        msgs.append({"role": "tool", "name": tool_name, "content": summary[:500]})
    msgs.append({"role": "assistant", "content": response})
    return msgs


def export_pass_trajectories(
    input_paths: Iterable[Path],
    output_path: Path,
    *,
    allow_held_out: bool = False,
    include_compact_tools: bool = False,
    dedupe_by_model: bool = False,
) -> dict[str, int]:
    """Filter, redact, and write verified ``PASS`` trajectories to ``output_path``."""
    exported = 0
    multi_turn = 0
    single_turn = 0
    skipped_non_pass = 0
    skipped_held_out = 0
    seen_keys: set[tuple[str, str]] = set()
    lines: list[str] = []

    compact_schemas: list[dict] | None = None
    if include_compact_tools:
        try:
            from zelyr.core.plugins import get_tool_schemas

            compact_schemas = get_tool_schemas(0)
        except Exception:
            compact_schemas = None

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
            model_key = str(row.get("model") or "") if dedupe_by_model else ""
            key = (prompt.strip().lower(), model_key)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            tool_steps = row.get("tool_steps") if isinstance(row.get("tool_steps"), list) else []
            messages = _build_messages(prompt, response, tool_steps, compact_schemas=compact_schemas)
            is_mt = any(m.get("role") == "tool" for m in messages)
            if is_mt:
                multi_turn += 1
            else:
                single_turn += 1
            rec = {
                "id": row.get("id"),
                "split": split or "dev",
                "model": row.get("model"),
                "category": row.get("category"),
                "multi_turn": is_mt,
                "messages": messages,
            }
            lines.append(json.dumps(rec, ensure_ascii=False))
            exported += 1

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(("\n".join(lines) + "\n") if lines else "", encoding="utf-8")
    return {
        "exported": exported,
        "multi_turn": multi_turn,
        "single_turn": single_turn,
        "skipped_non_pass": skipped_non_pass,
        "skipped_held_out": skipped_held_out,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Export verified PASS eval trajectories to redacted JSONL.")
    parser.add_argument("--inputs", nargs="+", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--allow-held-out", action="store_true", default=False)
    parser.add_argument("--include-compact-tools", action="store_true", default=False)
    parser.add_argument("--dedupe-by-model", action="store_true", default=False)
    args = parser.parse_args()
    stats = export_pass_trajectories(
        args.inputs,
        args.output,
        allow_held_out=args.allow_held_out,
        include_compact_tools=args.include_compact_tools,
        dedupe_by_model=args.dedupe_by_model,
    )
    print(json.dumps(stats, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
