#!/usr/bin/env python3
"""Merge a Qwen3-1.7B LoRA adapter, quantize to Q4_K_M GGUF, import to Ollama, and clean up intermediates.

Run with ``~/.venvs/zelyr-lora/bin/python scripts/export_adapter_to_ollama.py ...``.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tempfile
from pathlib import Path

CONVERT_SCRIPT = Path("/home/rutytoi/Projects/llama.cpp/convert_hf_to_gguf.py")
QUANTIZE_BIN = Path("/usr/bin/llama-quantize")


def main() -> int:
    parser = argparse.ArgumentParser(description="Merge LoRA adapter -> Q4_K_M GGUF -> Ollama, cleaning up all temp files.")
    parser.add_argument("--base-model", type=str, default="Qwen/Qwen3-1.7B")
    parser.add_argument("--adapter", type=Path, required=True)
    parser.add_argument("--ollama-tag", type=str, required=True)
    parser.add_argument("--template-from", type=str, default="zelyr-qwen3:1.7b-v5")
    parser.add_argument("--greedy", action="store_true", help="Bake temperature=0.0, top_k=1, top_p=1.0, seed=42 into Modelfile.")
    args = parser.parse_args()

    if not args.adapter.is_dir():
        raise FileNotFoundError(f"Adapter directory not found: {args.adapter}")
    if not CONVERT_SCRIPT.is_file():
        raise FileNotFoundError(f"convert_hf_to_gguf.py not found: {CONVERT_SCRIPT}")
    if not QUANTIZE_BIN.is_file():
        raise FileNotFoundError(f"llama-quantize not found: {QUANTIZE_BIN}")

    # Extract TEMPLATE + PARAMETER lines from existing verified Ollama model.
    mf_proc = subprocess.run(
        ["ollama", "show", "--modelfile", args.template_from],
        capture_output=True,
        text=True,
        check=True,
    )
    raw_mf = mf_proc.stdout
    body = re.sub(r"^FROM\s+.*$", "", raw_mf, flags=re.MULTILINE).strip()
    if args.greedy:
        body = re.sub(r"^PARAMETER\s+(?:temperature|top_k|top_p|seed)\s+.*$", "", body, flags=re.MULTILINE).strip()
        body += "\nPARAMETER temperature 0\nPARAMETER top_k 1\nPARAMETER top_p 1\nPARAMETER seed 42\n"

    import torch
    from peft import PeftModel
    from transformers import AutoModelForCausalLM, AutoTokenizer

    with tempfile.TemporaryDirectory(prefix="zelyr-gguf-export-") as tmp:
        tmp_path = Path(tmp)
        merged_dir = tmp_path / "merged"
        f16_gguf = tmp_path / "model-f16.gguf"
        q4_gguf = tmp_path / "model-q4_k_m.gguf"
        modelfile = tmp_path / "Modelfile"

        print(f"[1/4] Merging {args.adapter} into {args.base_model} ...")
        base = AutoModelForCausalLM.from_pretrained(
            args.base_model,
            torch_dtype=torch.bfloat16,
            device_map="cpu",
            trust_remote_code=False,
        )
        tok = AutoTokenizer.from_pretrained(args.base_model, trust_remote_code=False)
        peft = PeftModel.from_pretrained(base, str(args.adapter))
        merged = peft.merge_and_unload()
        merged.save_pretrained(str(merged_dir), safe_serialization=True)
        tok.save_pretrained(str(merged_dir))
        del merged, peft, base

        print("[2/4] Converting merged HF weights to f16 GGUF ...")
        subprocess.run(
            [sys.executable, str(CONVERT_SCRIPT), str(merged_dir), "--outfile", str(f16_gguf), "--outtype", "f16"],
            check=True,
        )

        print("[3/4] Quantizing f16 GGUF to Q4_K_M ...")
        subprocess.run([str(QUANTIZE_BIN), str(f16_gguf), str(q4_gguf), "Q4_K_M"], check=True)

        print(f"[4/4] Importing {args.ollama_tag} into Ollama ...")
        modelfile.write_text(f"FROM {q4_gguf}\n\n{body}\n", encoding="utf-8")
        subprocess.run(["ollama", "create", args.ollama_tag, "-f", str(modelfile)], check=True)

    print(f"Done: {args.ollama_tag} imported and all temp intermediates deleted.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
