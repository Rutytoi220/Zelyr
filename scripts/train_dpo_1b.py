#!/usr/bin/env python3
"""Lightweight 4-bit QLoRA DPO trainer for 1B-2B Zelyr models (RTX 4060 8 GB safe).

Run with ``~/.venvs/zelyr-lora/bin/python scripts/train_dpo_1b.py ...``.
Uses ``ref_model=None`` with PEFT so the frozen base weights act as the implicit
DPO reference model with zero extra VRAM overhead.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser(description="Train a QLoRA DPO adapter on dev-only preference pairs.")
    parser.add_argument("--base-model", type=str, default="Qwen/Qwen3-1.7B")
    parser.add_argument("--init-adapter", type=Path, default=None, help="Optional SFT LoRA adapter to start from (merged in bf16 before 4-bit reload or loaded trainable).")
    parser.add_argument("--dataset", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--beta", type=float, default=0.1)
    parser.add_argument("--rpo-alpha", type=float, default=0.0, help="Optional NLL SFT anchor weight to prevent likelihood displacement.")
    parser.add_argument("--lr", type=float, default=2e-5)
    parser.add_argument("--epochs", type=int, default=1)
    parser.add_argument("--batch-size", type=int, default=1)
    parser.add_argument("--grad-accum", type=int, default=4)
    parser.add_argument("--max-length", type=int, default=1024)
    parser.add_argument("--lora-r", type=int, default=16)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()

    import torch
    from datasets import Dataset
    from peft import LoraConfig, PeftModel, prepare_model_for_kbit_training
    from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig
    from trl import DPOConfig, DPOTrainer

    rows = [json.loads(ln) for ln in args.dataset.read_text(encoding="utf-8").splitlines() if ln.strip()]
    # Hard safety guard against held_out leakage.
    for r in rows:
        if str(r.get("split") or "").lower() != "dev":
            raise ValueError(f"Refusing non-dev row in DPO dataset: {r.get('id')} split={r.get('split')}")
    if not rows:
        print("No DPO pairs to train on.", file=sys.stderr)
        return 2

    tokenizer = AutoTokenizer.from_pretrained(args.base_model, trust_remote_code=False)
    if tokenizer.pad_token is None:
        tokenizer.pad_token = tokenizer.eos_token

    def _render_tail(prompt_msgs: list[dict], tail_msgs: list[dict]) -> tuple[str, str]:
        prompt_text = tokenizer.apply_chat_template(
            prompt_msgs,
            tokenize=False,
            add_generation_prompt=True,
            enable_thinking=False,
        )
        full_text = tokenizer.apply_chat_template(
            prompt_msgs + tail_msgs,
            tokenize=False,
            add_generation_prompt=False,
            enable_thinking=False,
        )
        if full_text.startswith(prompt_text):
            return prompt_text, full_text[len(prompt_text):]
        # Fallback: serialize last assistant content cleanly.
        fallback = "".join(
            str(m.get("content") or "") for m in tail_msgs if isinstance(m, dict)
        )
        return prompt_text, fallback + (tokenizer.eos_token or "")

    def _fmt_row(r: dict) -> dict:
        if isinstance(r.get("prompt_messages"), list) and isinstance(r.get("chosen_messages"), list):
            p_msgs = r["prompt_messages"]
            prompt_text, chosen_text = _render_tail(p_msgs, r["chosen_messages"])
            _, rejected_text = _render_tail(p_msgs, r["rejected_messages"])
            return {"prompt": prompt_text, "chosen": chosen_text, "rejected": rejected_text}
        sys_txt = str(r.get("system") or "Local Linux assistant. Be concise.")
        user_txt = str(r.get("raw_prompt") or r.get("prompt") or "")
        msgs = [
            {"role": "system", "content": sys_txt},
            {"role": "user", "content": user_txt},
        ]
        prompt_text = tokenizer.apply_chat_template(
            msgs,
            tokenize=False,
            add_generation_prompt=True,
            enable_thinking=False,
        )
        return {
            "prompt": prompt_text,
            "chosen": str(r["chosen"]) + (tokenizer.eos_token or ""),
            "rejected": str(r["rejected"]) + (tokenizer.eos_token or ""),
        }

    ds = Dataset.from_list([_fmt_row(r) for r in rows])

    bnb_cfg = BitsAndBytesConfig(
        load_in_4bit=True,
        bnb_4bit_quant_type="nf4",
        bnb_4bit_use_double_quant=True,
        bnb_4bit_compute_dtype=torch.bfloat16,
    )
    model = AutoModelForCausalLM.from_pretrained(
        args.base_model,
        quantization_config=bnb_cfg,
        device_map="auto",
        torch_dtype=torch.bfloat16,
        trust_remote_code=False,
    )
    model.config.use_cache = False
    model = prepare_model_for_kbit_training(model)

    peft_config = None
    if args.init_adapter and args.init_adapter.is_dir():
        print(f"Loading trainable initial adapter from {args.init_adapter}")
        model = PeftModel.from_pretrained(model, str(args.init_adapter), is_trainable=True)
    else:
        peft_config = LoraConfig(
            r=args.lora_r,
            lora_alpha=args.lora_r * 2,
            lora_dropout=0.05,
            bias="none",
            task_type="CAUSAL_LM",
            target_modules=["q_proj", "k_proj", "v_proj", "o_proj"],
        )

    args.output_dir.mkdir(parents=True, exist_ok=True)
    dpo_args = DPOConfig(
        output_dir=str(args.output_dir / "checkpoints"),
        per_device_train_batch_size=args.batch_size,
        gradient_accumulation_steps=args.grad_accum,
        num_train_epochs=args.epochs,
        learning_rate=args.lr,
        beta=args.beta,
        bf16=True,
        gradient_checkpointing=True,
        max_length=args.max_length,
        logging_steps=1,
        save_strategy="no",
        report_to="none",
        seed=args.seed,
        remove_unused_columns=False,
    )

    trainer = DPOTrainer(
        model=model,
        ref_model=None,
        args=dpo_args,
        train_dataset=ds,
        processing_class=tokenizer,
        peft_config=peft_config,
    )

    t0 = time.monotonic()
    result = trainer.train()
    dt = round(time.monotonic() - t0, 2)
    adapter_dir = args.output_dir / "adapter"
    trainer.model.save_pretrained(str(adapter_dir))
    tokenizer.save_pretrained(str(adapter_dir))

    peak_vram_mb = round(torch.cuda.max_memory_allocated() / (1024 * 1024), 1) if torch.cuda.is_available() else 0.0
    summary = {
        "rows": len(rows),
        "epochs": args.epochs,
        "beta": args.beta,
        "lr": args.lr,
        "wall_s": dt,
        "train_loss": round(float(result.training_loss), 4),
        "peak_vram_mb": peak_vram_mb,
        "adapter_dir": str(adapter_dir),
    }
    (args.output_dir / "dpo_summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
