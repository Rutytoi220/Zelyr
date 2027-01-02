#!/usr/bin/env python3
"""Minimal LoRA/SFT trainer for 1B-2B Zelyr models in ``budget-8k`` format.

Supports ``--dry-run`` using pure stdlib so dataset integrity, split isolation,
secret hygiene, SHA-256 checksum, token distribution, and RTX 4060 (8 GB VRAM)
budget checks can be verified even before installing GPU training packages
(``torch``, ``transformers``, ``peft``, ``datasets``) in an isolated venv.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

BUDGET_8K_MAX_SEQ_LEN = 2048
VRAM_SAFETY_CEILING_GB = 7.2

_SECRET_RE = re.compile(
    r"(?:sk-[a-zA-Z0-9]{20,}|ghp_[a-zA-Z0-9]{20,}|AKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----|browser_ws\.token\s*=\s*\S+)"
)


@dataclass(frozen=True)
class LoRAConfig:
    base_model: str
    dataset_path: str
    output_dir: str
    max_seq_len: int = BUDGET_8K_MAX_SEQ_LEN
    lora_r: int = 16
    lora_alpha: int = 32
    lora_dropout: float = 0.05
    target_modules: tuple[str, ...] = ("q_proj", "k_proj", "v_proj", "o_proj")
    epochs: int = 2
    batch_size: int = 1
    grad_accum: int = 8
    lr: float = 2e-4
    seed: int = 42
    load_in_4bit: bool = True
    bf16: bool = True
    gradient_checkpointing: bool = True


def _estimate_tokens(text: str) -> int:
    return max(1, (len(text) + 3) // 4) if text else 0


def _estimate_vram_gb(param_billions: float, *, load_in_4bit: bool, lora_r: int, max_seq_len: int) -> float:
    """Rough conservative VRAM estimate for QLoRA/LoRA training on consumer GPUs."""
    base_gb = param_billions * (0.65 if load_in_4bit else 2.05)
    adapter_gb = (param_billions * (lora_r / 16.0)) * 0.08
    # Gradient checkpointing keeps activation memory modest for batch_size=1.
    act_gb = (max_seq_len / 2048.0) * 1.15
    overhead_gb = 1.25
    return round(base_gb + adapter_gb + act_gb + overhead_gb, 2)


def _infer_param_billions(model_name: str) -> float:
    m = re.search(r"(\d+(?:\.\d+)?)\s*b\b", model_name or "", re.IGNORECASE)
    return float(m.group(1)) if m else 1.7


def audit_dataset(dataset_path: Path, *, max_seq_len: int = BUDGET_8K_MAX_SEQ_LEN) -> Dict[str, Any]:
    """Validate SFT JSONL schema, held-out exclusion, secret hygiene, duplicates, and token stats."""
    if not dataset_path.is_file():
        raise FileNotFoundError(f"Dataset not found: {dataset_path}")

    raw_bytes = dataset_path.read_bytes()
    sha256 = hashlib.sha256(raw_bytes).hexdigest()

    rows = 0
    bad_rows = 0
    held_out_leaks = 0
    secret_hits = 0
    seen_prompts: set[str] = set()
    duplicate_prompts = 0
    category_counts: Counter[str] = Counter()
    model_counts: Counter[str] = Counter()
    token_lengths: List[int] = []

    for line_no, raw in enumerate(raw_bytes.decode("utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line:
            continue
        rows += 1
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            bad_rows += 1
            continue
        if str(obj.get("split") or "").lower() == "held_out":
            held_out_leaks += 1
        msgs = obj.get("messages")
        if not isinstance(msgs, list) or len(msgs) < 2:
            bad_rows += 1
            continue
        joined = "\n".join(
            str(m.get("content") or "") + (json.dumps(m.get("tool_calls"), ensure_ascii=False) if m.get("tool_calls") else "")
            for m in msgs
            if isinstance(m, dict)
        )
        if _SECRET_RE.search(joined):
            secret_hits += 1
        user_msg = next((str(m.get("content") or "") for m in msgs if isinstance(m, dict) and m.get("role") == "user"), "")
        norm_u = user_msg.strip().lower()
        if norm_u in seen_prompts:
            duplicate_prompts += 1
        else:
            seen_prompts.add(norm_u)
        category_counts[str(obj.get("category") or "unknown")] += 1
        model_counts[str(obj.get("model") or "unknown")] += 1
        token_lengths.append(_estimate_tokens(joined))
        if any(m.get("role") not in ("system", "user", "assistant", "tool") for m in msgs if isinstance(m, dict)):
            bad_rows += 1

    tok_sorted = sorted(token_lengths)
    avg_tok = round(sum(token_lengths) / max(1, len(token_lengths)), 1)
    max_tok = max(token_lengths) if token_lengths else 0
    p95_tok = tok_sorted[int(0.95 * (len(tok_sorted) - 1))] if tok_sorted else 0
    over_seq = sum(1 for t in token_lengths if t > max_seq_len)

    return {
        "path": str(dataset_path),
        "sha256": sha256,
        "rows": rows,
        "bad_rows": bad_rows,
        "held_out_leaks": held_out_leaks,
        "secret_hits": secret_hits,
        "duplicate_prompts": duplicate_prompts,
        "unique_prompts": len(seen_prompts),
        "categories": dict(category_counts),
        "models": dict(model_counts),
        "tokens": {
            "avg": avg_tok,
            "p95": p95_tok,
            "max": max_tok,
            "over_max_seq_len": over_seq,
        },
        "ok": (rows > 0 and bad_rows == 0 and held_out_leaks == 0 and secret_hits == 0 and over_seq == 0),
    }


def _run_dry_run(cfg: LoRAConfig, *, vram_ceiling_gb: float = VRAM_SAFETY_CEILING_GB) -> int:
    audit = audit_dataset(Path(cfg.dataset_path), max_seq_len=cfg.max_seq_len)
    param_b = _infer_param_billions(cfg.base_model)
    est_vram = _estimate_vram_gb(
        param_b,
        load_in_4bit=cfg.load_in_4bit,
        lora_r=cfg.lora_r,
        max_seq_len=cfg.max_seq_len,
    )
    report = {
        "mode": "dry-run",
        "config": asdict(cfg),
        "param_billions": param_b,
        "estimated_vram_gb": est_vram,
        "vram_ceiling_gb": vram_ceiling_gb,
        "fits_vram_ceiling": est_vram <= vram_ceiling_gb,
        "dataset_audit": audit,
    }
    print(json.dumps(report, indent=2))
    if not audit["ok"]:
        return 1
    if est_vram > vram_ceiling_gb:
        return 2
    return 0


def _run_training(cfg: LoRAConfig, *, max_steps: Optional[int] = None) -> int:
    audit = audit_dataset(Path(cfg.dataset_path), max_seq_len=cfg.max_seq_len)
    if not audit["ok"]:
        print(json.dumps({"error": "Dataset failed safety audit", "audit": audit}, indent=2), file=sys.stderr)
        return 1
    try:
        import torch
        from datasets import load_dataset
        from peft import LoraConfig as PeftLoraConfig, get_peft_model, prepare_model_for_kbit_training
        from transformers import (
            AutoModelForCausalLM,
            AutoTokenizer,
            BitsAndBytesConfig,
            DataCollatorForLanguageModeling,
            Trainer,
            TrainingArguments,
        )
    except ImportError as exc:
        print(
            f"Missing GPU training dependency ({exc}). Install torch, transformers, peft, datasets, "
            "and bitsandbytes in an isolated training venv, or run with --dry-run.",
            file=sys.stderr,
        )
        return 3

    torch.manual_seed(cfg.seed)
    tokenizer = AutoTokenizer.from_pretrained(cfg.base_model, trust_remote_code=False)
    if tokenizer.pad_token is None:
        tokenizer.pad_token = tokenizer.eos_token

    bnb_cfg = None
    if cfg.load_in_4bit:
        bnb_cfg = BitsAndBytesConfig(
            load_in_4bit=True,
            bnb_4bit_quant_type="nf4",
            bnb_4bit_use_double_quant=True,
            bnb_4bit_compute_dtype=torch.bfloat16 if cfg.bf16 else torch.float16,
        )

    model = AutoModelForCausalLM.from_pretrained(
        cfg.base_model,
        quantization_config=bnb_cfg,
        device_map="auto",
        torch_dtype=torch.bfloat16 if cfg.bf16 else torch.float16,
        trust_remote_code=False,
    )
    if cfg.load_in_4bit:
        model = prepare_model_for_kbit_training(model)
    if cfg.gradient_checkpointing:
        model.gradient_checkpointing_enable()

    lora = PeftLoraConfig(
        r=cfg.lora_r,
        lora_alpha=cfg.lora_alpha,
        lora_dropout=cfg.lora_dropout,
        target_modules=list(cfg.target_modules),
        bias="none",
        task_type="CAUSAL_LM",
    )
    model = get_peft_model(model, lora)

    raw_ds = load_dataset("json", data_files=cfg.dataset_path, split="train")

    def _tokenize(example: Dict[str, Any]) -> Dict[str, Any]:
        msgs = example["messages"]
        text = tokenizer.apply_chat_template(msgs, tokenize=False, add_generation_prompt=False)
        return tokenizer(text, truncation=True, max_length=cfg.max_seq_len)

    tok_ds = raw_ds.map(_tokenize, remove_columns=raw_ds.column_names)
    out_dir = Path(cfg.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    args = TrainingArguments(
        output_dir=str(out_dir),
        num_train_epochs=cfg.epochs,
        max_steps=max_steps if max_steps is not None else -1,
        per_device_train_batch_size=cfg.batch_size,
        gradient_accumulation_steps=cfg.grad_accum,
        learning_rate=cfg.lr,
        bf16=cfg.bf16 and torch.cuda.is_available(),
        fp16=(not cfg.bf16) and torch.cuda.is_available(),
        logging_steps=1,
        save_strategy="epoch",
        seed=cfg.seed,
        report_to="none",
    )
    trainer = Trainer(
        model=model,
        args=args,
        train_dataset=tok_ds,
        data_collator=DataCollatorForLanguageModeling(tokenizer=tokenizer, mlm=False),
    )
    trainer.train()
    model.save_pretrained(str(out_dir / "adapter"))
    tokenizer.save_pretrained(str(out_dir / "adapter"))
    (out_dir / "dataset_audit.json").write_text(json.dumps(audit, indent=2), encoding="utf-8")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="LoRA/SFT trainer for 1B-2B Zelyr budget-8k models.")
    parser.add_argument("--base-model", type=str, default="Qwen/Qwen3-1.7B")
    parser.add_argument("--dataset", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, default=Path("/tmp/zelyr-lora-out"))
    parser.add_argument("--max-seq-len", type=int, default=BUDGET_8K_MAX_SEQ_LEN)
    parser.add_argument("--lora-r", type=int, default=16)
    parser.add_argument("--epochs", type=int, default=2)
    parser.add_argument("--lr", type=float, default=2e-4)
    parser.add_argument("--max-steps", type=int, default=None)
    parser.add_argument("--no-4bit", action="store_true", default=False)
    parser.add_argument("--dry-run", action="store_true", default=False)
    args = parser.parse_args()

    cfg = LoRAConfig(
        base_model=args.base_model,
        dataset_path=str(args.dataset),
        output_dir=str(args.output_dir),
        max_seq_len=args.max_seq_len,
        lora_r=args.lora_r,
        epochs=args.epochs,
        lr=args.lr,
        load_in_4bit=not args.no_4bit,
    )
    if args.dry_run:
        return _run_dry_run(cfg)
    return _run_training(cfg, max_steps=args.max_steps)


if __name__ == "__main__":
    raise SystemExit(main())
