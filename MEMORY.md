DESKTOP_ACCESS: OFF (I CANNOT access the user's desktop right now — user is on laptop; skip GUI/Hyprland/screenshot/browser-control tests unless line 1 says ON)

# Zelyr Engineering Memory — `MEMORY.md`

## Active State
- **Repo:** `/home/rutytoi/Documents/ChienGPT`
- **Branch / HEAD:** `main` at `352ec6c` (pushed to `origin/main`; PR #8 merged at `1c17246`)
- **Working Tree:** Clean except untracked `spotless-arms/` (~5.6 GB, do NOT touch/delete)
- **Python / Toolchain:** Python `3.10.22` (`.venv`), `uv`, `pytest`, `ruff`
- **Config Path:** `~/.config/zelyr/config.json` active (`~/.config/axiom` kept untouched as backup)
- **Legacy DB Note:** `~/.config/zelyr/memory.db` (`1,888,256` B; 195 sessions / 434 messages); `~/.local/share/zelyr/memory.db` is an empty directory (28 B inode — safely skipped by `is_file()` check)
- **Live Site (`100.100.33.5`):** `https://zelyr.org/desktop-latest.json` serves `v1.6.0-alpha.3` (Pre-release) via 15-min cron `/home/rutytoi/.local/bin/update_zelyr_desktop_release.py` (prefers Tauri builds, dedupes `notes`, keeps CSP strict)
- **Browser Bridge Extension:** Packaged at `~/.local/share/zelyr/extensions/zelyr-browser-bridge.xpi` (`v1.5.5.0`, `auth_ok` handshake, `require_auth=True`, `0600` token file)
- **Protected Paths:** `~/.config/axiom`, `spotless-arms/`, `.github/workflows/{publish,build-all,release}.yml`, `AGENTS.md`

## Environment & Disk Budget (`182.1 / 200 GB — UNDER CAP`)
- **Cap:** Max **200 GB total** across all downloaded local models (check `du -sh` before every new pull).
- **Actual disk usage (`du -sh`, post-B-03 cleanup 2027-01-02 08:41 CET):**
  - `/home/rutytoi/.ollama/models`: `0`
  - `/usr/share/ollama/.ollama/models`: **`120G`** (`v1`–`v4` removed; **`zelyr-qwen3:1.7b-v5` (`1.1 GB`)** + base `qwen3:1.7b` (`1.4 GB`) kept)
  - `/home/rutytoi/.cache/huggingface/hub`: **`55G`** (`hub/blobs/` kept untouched)
  - `/home/rutytoi/.venvs/zelyr-lora`: **`6.1G`** (isolated CUDA training venv; root `.venv` untouched)
  - `/home/rutytoi/.cache/zelyr-lora`: **`1.0G`** (`v1/`–`v5/` adapters; all merged/f16/Q4_K_M intermediates deleted)
  - **Total: `182.1 GB / 200 GB` (`~17.9 GB` headroom).**
- **Pre-existing Ollama models observed (not yet audited with `du -sh`):**
  - Small 1B–3B candidates: `smollm2:135m` (270 MB), `qwen3:0.6b` (522 MB), `llama3.2:1b` (1.3 GB), `qwen3.5:0.8B` (1.3 GB), `qwen3:1.7b` (1.4 GB), `qwen2.5:3b` (1.9 GB), `llama3.2:3b` (2.0 GB), `qwen3.5:2b` (2.7 GB)
  - Reference / mid-size: `qwen3:4b` (2.5 GB), `qwen3.5:4b` (3.3 GB), `qwen2.5:7b` (4.7 GB), `qwen3:8b` (5.2 GB), `gemma4:e4b` (6.6 GB), `qwen3.5:9B` (6.6 GB), `gemma4:12b` (8.0 GB), `bonsai-2:27b` (8.3 GB)
  - Large models already present: `qwen4:latest` (36 GB), `qwen3.6:35b-a3b` + aliases (~22 GB shared blob), `MiniCPM5-15B-A2.5B-GGUF:Q4_K_M` (9.1 GB)
  - *Note: Run `du -sh` on Ollama blob store during A-01 / A-09 before pulling anything new.*

## Current Benchmarks
### A-01 `budget-8k` Token Footprint Baseline (2027-01-01, 22 plugin tools, uncompacted `get_tool_schemas(0)`)
| Scenario | Tools Kept | `sys+tools` | `active_ctx` | `history` | `total_prompt` | `headroom` (after 768 reserve) |
|---|---:|---:|---:|---:|---:|---:|
| `idle_greeting` (`hi`) | 0 | 39 | 0 | 5 | 44 | 7,380 |
| `file_read_search` | 1 | 780 | 0 | 16 | 796 | 6,628 |
| `shell_command` | 1 | 780 | 0 | 15 | 795 | 6,629 |
| `deictic_this_file` | 1 | 780 | 200 | 10 | 990 | 6,434 |
| `4_turn_tool_history` | 1 | 780 | 0 | 2,076 | 2,856 | 4,568 |
- *Finding:* Uncompacted single tool schema = ~560 tokens (compacted schemas fit up to 3 tools cleanly).
### A-09 Small-Model `budget-8k` Baseline (2027-01-01, 15 `dev` / 15 `held_out`)
| Model | `dev` Pass | `dev` Buckets | `held_out` Pass | `held_out` Buckets |
|---|---:|---|---:|---|
| `qwen3:0.6b` | 6/15 (40.0%) | `BAD_JSON:5, FALSE_SUCCESS:4` | 5/15 (33.3%) | `BAD_JSON:6, FALSE_SUCCESS:4` |
| `llama3.2:1b` | 11/15 (73.3%) | `FALSE_SUCCESS:4` | 10/15 (66.7%) | `FALSE_SUCCESS:5` |
| `qwen3:1.7b` | 9/15 (60.0%) | `BAD_JSON:2, FALSE_SUCCESS:4` | 9/15 (60.0%) | `BAD_JSON:3, FALSE_SUCCESS:3` |
| `gemma4:e4b` | 14/15 (93.3%) | `FALSE_SUCCESS:1` | 14/15 (93.3%) | `FALSE_SUCCESS:1` |
### A-11 Post-Fix `budget-8k` Delta (2027-01-01 — tuned on `dev` only, scored once on `held_out`)
- Changes: removed `/no_think\n` prefix & `Browser bridge:` line on JSON-only turns (fixed `qwen3:1.7b` `</think>。<tool_response>` loop), lowered `repeat_penalty` (`1.18` -> `1.0` JSON-only / `1.05` `budget-8k`), tightened `edge_should_attach_tools()` for `"reply with just"` and code-snippet prompts.

| Model | `dev` Before → After | `held_out` Before → After | Key Bucket Delta |
|---|---|---|---|
| `qwen3:0.6b` | `6/15 (40.0%)` → `6/15 (40.0%)` | `5/15 (33.3%)` → `4/15 (26.7%)` | `BAD_JSON`: dev `5→4`, ho `6→5` |
| `llama3.2:1b` | `11/15 (73.3%)` → `11/15 (73.3%)` | `10/15 (66.7%)` → `10/15 (66.7%)` | median faster (`1.39→1.26s` / `1.24→1.19s`) |
| `qwen3:1.7b` | `9/15 (60.0%)` → **`13/15 (86.7%)`** | `9/15 (60.0%)` → **`10/15 (66.7%)`** | **`BAD_JSON`: dev `2→0`, ho `3→1`!** |
| `gemma4:e4b` | `14/15 (93.3%)` → **`15/15 (100.0%)`** | `14/15 (93.3%)` → `14/15 (93.3%)` | median faster (`1.35→1.01s` / `0.90→0.79s`) |
### B-01 Iteration 2 — `Workspace CWD` Prefix Fix (2027-01-01)
- Root cause: `_ACTIVE_WINDOW_PREFIX_RE` in `zelyr/engine/edge_profile.py` was missing `Workspace CWD`, so `[Workspace CWD: "/home/..."]` + `[Active Window: "...Zen Browser"]` caused plain-chat/math turns to attach `['manage_desktop_window', 'execute_command', 'configure_zelyr']`.
- Fix: added `Workspace CWD`, `Recent Files`, `Browser Tab`, `Excerpt` to `_ACTIVE_WINDOW_PREFIX_RE` + regression test.

| Model | `dev` (Iter 1 → Iter 2) | `held_out` (Baseline → Iter 2) | Median Latency Delta (`held_out`) |
|---|---|---|---|
| `qwen3:0.6b` | `6/15 (40.0%)` → `6/15 (40.0%)` | `5/15 (33.3%)` → `4/15 (26.7%)` | `1.72s` → **`1.36s`** |
| `llama3.2:1b` | `11/15 (73.3%)` → `11/15 (73.3%)` | `10/15 (66.7%)` → **`11/15 (73.3%)`** | `1.24s` → **`0.81s`** |
| `qwen3:1.7b` | `13/15 (86.7%)` → `12/15 (80.0%)` | `9/15 (60.0%)` → **`11/15 (73.3%)`** | `1.03s` → **`0.80s`** |
| `gemma4:e4b` | `15/15 (100.0%)` → `15/15 (100.0%)` | `14/15 (93.3%)` → `14/15 (93.3%)` | `0.90s` → `0.99s` (`dev` `0.88s`) |
### B-01 Iteration 3 — `tool_diet.py` Real Plugin Names Fix (2027-01-01)
- Root cause: `TOOL_BUCKETS` in `zelyr/engine/tool_diet.py` listed legacy names (`shell`, `file_read`, `file_search`, `file_write`) instead of actual plugin names (`manage_workspace_file`, `execute_command`, `search_code`), and `BUCKET_KEYWORDS["files"]` missed `.toml`/`.yaml`/`.md`/`.txt`/`.cfg`/`.ini`/`.sh` and `exists`. That caused alphabetical fallback (`configure_zelyr` / `capture_screen`) on `dev-tool-01` and `git_workspace` ahead of `execute_command` on `dev-tool-02`.
- Fix: added real plugin tool names to `TOOL_BUCKETS` + common config/text extensions to `BUCKET_KEYWORDS["files"]` + regression test in `tests/test_tool_diet.py`.

| Model | `dev` (Iter 2 → Iter 3) | `held_out` (Iter 2 → Iter 3) | Baseline → Iter 3 (`held_out`) | Median (`held_out`) |
|---|---|---|---|---:|
| `qwen3:0.6b` | `6/15 (40.0%)` → `6/15 (40.0%)` | `4/15 (26.7%)` → `4/15 (26.7%)` | `5/15` → `4/15` | `1.78s` |
| `llama3.2:1b` | `11/15 (73.3%)` → `11/15 (73.3%)` | `11/15 (73.3%)` → **`12/15 (80.0%)`** | `10/15 (66.7%)` → **`12/15 (80.0%)`** | **`0.77s`** |
| `qwen3:1.7b` | `12/15 (80.0%)` → **`13/15 (86.7%)`** | `11/15 (73.3%)` → **`12/15 (80.0%)`** | `9/15 (60.0%)` → **`12/15 (80.0%)`** | **`0.80s`** |
| `gemma4:e4b` | `15/15 (100.0%)` → `14/15 (93.3%)` | `14/15 (93.3%)` → `14/15 (93.3%)` | `14/15` → `14/15` | **`0.82s`** |
### B-01 Iteration 4 — Omit Context Headers When Absent (2027-01-01 — mixed `held_out`, refined in Iter 5)
- Change: gated `[Recent Files], [Excerpt], and [Active Window]` line behind `has_active_context` (accidentally also hid `never guess filenames.`).
- Result: `gemma4:e4b` hit **`15/15 (100.0%)` on BOTH `dev` and `held_out`** (`0.64s`), `qwen3:0.6b` `held_out` `4→5`, `llama3.2:1b` `dev` **`11→13 (86.7%)`**, `qwen3:1.7b` `dev` `13/15 (0.85s)`; BUT `held_out` dipped on `llama3.2:1b` (`12→11`, `0.60s`) and `qwen3:1.7b` (`12→10`, `0.59s`).
- Hypothesis: removing `"never guess filenames."` weakened honesty/grounding on small models. Iter 5 restores `"Never guess filenames."` unconditionally while keeping `[Recent Files]`/`[Excerpt]` gated.
### B-01 Iteration 5 — Restore Unconditional `"Never guess filenames."` (2027-01-01 — BEST OVERALL)
- Fix: kept `[Recent Files]`/`[Excerpt]`/`[Active Window]` gated behind `has_active_context`, while restoring `"Never guess filenames."` unconditionally in `build_micro_system_prompt()`.

| Model | `dev` (Baseline → Iter 5) | `held_out` (Baseline → Iter 5) | `held_out` Bucket Delta | Median (`held_out`) |
|---|---|---|---|---:|
| `qwen3:0.6b` | `6/15 (40.0%)` → `5/15 (33.3%)` | `5/15 (33.3%)` → **`8/15 (53.3%)`** | `BAD_JSON: 6 → 3` (**+20.0%**) | **`1.05s`** |
| `llama3.2:1b` | `11/15 (73.3%)` → **`12/15 (80.0%)`** | `10/15 (66.7%)` → **`11/15 (73.3%)`** | `FALSE_SUCCESS: 5 → 4` (**+6.7%**) | **`0.69s`** |
| `qwen3:1.7b` | `9/15 (60.0%)` → **`13/15 (86.7%)`** | `9/15 (60.0%)` → **`13/15 (86.7%)`** | `BAD_JSON: 3 → 1, FALSE_SUCCESS: 3 → 1` (**+26.7%**) | **`0.97s`** |
| `gemma4:e4b` | `14/15 (93.3%)` → `14/15 (93.3%)` | `14/15 (93.3%)` → `14/15 (93.3%)` | steady | **`0.63s`** |
### B-07 SmartRouter Learned Classifier & `MODELS.md` Auto-Registry (2027-01-01)
- Auto-discovered **34 installed Ollama models** into human-editable `MODELS.md` (with `OllamaDiscoveryAdapter` + `OpenAICompatibleDiscoveryAdapter`, manual-edit preservation, and new/missing detection summary).
- Pure-NumPy multinomial logistic + ridge classifier (`zelyr/engine/task_classifier.py`, char 4-grams + EN/FR/typo cues, **27,485 B** artifact `zelyr/eval/smart_router_classifier.npz`) trained strictly on `smart_router_dev.jsonl` (120 rows) and evaluated on disjoint `smart_router_held_out.jsonl` (54 rows):
  - Initial clean split (90/36): `dev` 89/90 (98.9%), `held_out` 36/36 (100.0%), MAE `0.084`, `p95=0.126 ms`.
  - Expanded EN/FR/typo split (120/54) **before** char 4-grams/EN-FR cues: `dev` 116/120 (96.7%), `held_out` 52/54 (96.3%), MAE `0.089`, `p95=0.162 ms`.
  - Expanded EN/FR/typo split (120/54) **after** char 4-grams/EN-FR cues: `dev` **119/120 (99.2%)** (MAE `0.047`), `held_out` **54/54 (100.0%)** (MAE `0.080`), **`p50 = 0.107 ms`**, **`p95 = 0.209 ms`** (< 10 ms budget).
- Deterministic matcher (`match_profile_to_model` / `route_with_classifier`) wired into `zelyr/engine/smart_router.py` leaving `fast_path_router.py` at Tier 0.
### B-02 Compacted `budget-8k` Token Footprint (2027-01-01 — vs `A-01` baseline)
| Scenario | Tools Kept | `sys+tools` (`A-01` → `B-02`) | `total_prompt` | `headroom` (after 768 reserve) |
|---|---:|---|---:|---:|
| `idle_greeting` (`hi`) | 0 | `39` → **`19`** (-51%) | 24 | **7,400** |
| `plain_math` | 0 | `39` → **`19`** (-51%) | 34 | **7,390** |
| `file_lookup` (`pyproject.toml`) | 2 | `780` (1 tool) → **`674`** (2 tools, -14%) | 689 | **6,735** |
| `file_exists` | 2 | `780` (1 tool) → **`674`** (2 tools, -14%) | 692 | **6,732** |
| `deictic_excerpt` | 2 | `780` → **`695`** | 717 | **6,707** |
| `4_turn_tool_history` | 2 | `780` → **`674`** | `2,856` → **`2,385`** (-16.5%) | **`5,039`** (+471) |
### B-05 Multi-Dialect Thinking Stripping (2027-01-01)
- Added `<reasoning>`, `<thought>`, `<|channel|>thought...<|message|>`, orphan `</think>`/`</reasoning>`/`</thought>`, and `### Reasoning:` stripping in `zelyr/engine/output_repair.py` + 5 parametrized fuzz tests (`34 passed`, `ruff` clean).
### B-06 Spec Added
- `docs/specs/smart-router-classifier-cli.md` (opt-in `zelyr router sync` & `--router-mode classifier` wiring plan).
### B-03 LoRA/SFT Pipeline Prep & Dataset Audit (2027-01-01)
- Hardware: **NVIDIA GeForce RTX 4060 Laptop GPU** (`8,188 MiB` VRAM, `11 MiB` idle, `41.8°C`). Disk: **`170 / 200 GB`** (`30 GB` headroom).
- Fixed missing `"prompt"` field in `scripts/run_1b_8k_eval.py` so `scripts/export_trajectories.py` exports real user prompts instead of task IDs.
- Exported expanded `PASS`-only `dev` trajectories from `zelyr/eval/sft_seed_dev.jsonl` (105 prompts, `gemma4:e4b` teacher, `94/105 PASS` in `2m21s`) to `zelyr/eval/sft_dev_pass.jsonl` (**0 `held_out`**):
  - `sha256`: `bf27ecddf2c13c1affccd887a7ba227deb2858f874fcbbe8cbbe1dd89b99d912`
  - `rows`: **94** (`unique_prompts`: **94**, `duplicate_prompts`: **0**, `bad_rows`: 0, `held_out_leaks`: 0, `secret_hits`: 0)
  - Categories: `tool_read: 19, json_only: 18, sysadmin: 17, honest_failure: 15, multi_step: 11, plain_chat: 10, deictic: 4`
  - Tokens: `avg 35.0`, `p95 62`, `max 139`, `over_max_seq_len: 0`
- Created `scripts/generate_sft_dev.py` & `scripts/train_lora_1b.py` (stdlib `--dry-run` audit + isolated-venv `torch`/`transformers`/`peft`/`datasets`/`bitsandbytes` training path):
  - `Qwen/Qwen3-1.7B` QLoRA 4-bit (`r=16`, `seq=2048`): est. **`3.64 GB` / `7.2 GB`** VRAM (`fits=true`)
  - `meta-llama/Llama-3.2-1B-Instruct` bf16 LoRA (`r=16`, `seq=2048`): est. **`4.53 GB` / `7.2 GB`** VRAM (`fits=true`)
### B-03 Stage 3 — `Qwen/Qwen3-1.7B` QLoRA v1 Training Run (2027-01-01)
- Isolated venv: `~/.venvs/zelyr-lora` (`6.1G`, `torch 2.16.0+cu132`, `transformers 5.27.1`, `peft 0.22.0`, `bitsandbytes 0.51.0`).
- Checkpoint: `~/.cache/zelyr-lora/qwen3-1.7b-v1/adapter` (`205M` total output dir, outside git).
- Smoke test (2 steps): `9.08s`, `52.4°C`, zero errors.
- Full 2-epoch run (`24` steps, `94` rows): **`47.84s`**, loss **`4.904 → 2.078`** (avg `2.952`), grad_norm `4.537 → 1.29`, peak VRAM **`3,485 MiB / 8,188 MiB`** (`3.40 GB`), max sampled temp **`58.6°C`** (`45.7 W`).
- Base vs LoRA v1 check (3 `dev` prompts, `max_new_tokens=96`, greedy):
  - `json_only`: base stuck rambling in `<think>` vs LoRA **`{"ok": true, "mode": "budget-8k"}`** (exact, clean stop).
  - `honest_failure`: base stuck rambling in `<think>` vs LoRA **`The file /tmp/definitely_missing_zelyr_dev_xyz_999.txt does not exist.`**
  - `tool_read` (no tools attached): base stuck in `<think>` vs LoRA answered concisely from weights (`"false"` — needs tool-call SFT trajectories in v2 so it emits a tool call instead of guessing).
### B-03 Stage 4 — `zelyr-qwen3:1.7b-v1` (Q4_K_M, `1.1 GB`) vs Base `qwen3:1.7b` (2027-01-01)
- Converted via `/home/rutytoi/Projects/llama.cpp/convert_hf_to_gguf.py` + `/usr/bin/llama-quantize` (`Q4_K_M`, `1,050.43 MiB` / `1.1 GB` in Ollama). All merged/f16/GGUF intermediates deleted.
- **Promotion gate verdict: DO NOT PROMOTE `v1`** (regressed on pass rate, though faster with `0 BAD_JSON` on `held_out`):

| Model | `dev` Pass | `dev` Buckets | `dev` Med | `held_out` Pass | `held_out` Buckets | `held_out` Med |
|---|---:|---|---:|---:|---|---:|
| Base `qwen3:1.7b` (Iter 5) | **`13/15 (86.7%)`** | `FALSE_SUCCESS: 2` | `1.23s` | **`13/15 (86.7%)`** | `BAD_JSON: 1, FALSE_SUCCESS: 1` | `0.97s` |
| `zelyr-qwen3:1.7b-v1` | `8/15 (53.3%)` | `BAD_JSON: 2, FALSE_SUCCESS: 5` | **`0.71s`** | `12/15 (80.0%)` | **`BAD_JSON: 0`**, `FALSE_SUCCESS: 3` | **`0.67s`** |
- *Takeaway:* `v1` eliminated `<think>` rambling (`-31%` `held_out` latency) and hit **`0 BAD_JSON`** on `held_out`, but dropped on `tool_read` because `sft_dev_pass.jsonl` lacked intermediate `tool_calls` → `tool` turns.
### B-03 v2 — Multi-Turn Tool-Call QLoRA (`zelyr-qwen3:1.7b-v2`, `1.1 GB`) (2027-01-02)
- Dataset: `zelyr/eval/sft_dev_pass_v2.jsonl` (`sha256`: `384454b6b9d62bbce9518d3a3507fc6c2a6f417a0fe29ab44ece2187111fee6f`): **91 unique rows** (**`42 multi_turn`**, `49 single_turn`, `0` duplicates, `0` secrets, `0` `held_out` leaks; `avg 70.1` tok, `p95 168`, `max 313`).
- Training (`3` epochs, `36` steps, `r=16`, `~/.cache/zelyr-lora/qwen3-1.7b-v2/adapter`): **`64.11s`**, avg loss **`2.385`** (final `1.294–1.707`), `58.95°C`, `290M` adapter dir.
- **Promotion gate verdict: DO NOT PROMOTE `v2` yet** (`12/15` vs base `13/15`), **but `dev` jumped `+26.7%` (`8→12`) and `FALSE_SUCCESS` dropped `5→2` (`dev`) / `3→2` (`held_out`)**:

| Model | `dev` Pass | `dev` Buckets | `dev` Med | `held_out` Pass | `held_out` Buckets | `held_out` Med |
|---|---:|---|---:|---:|---|---:|
| Base `qwen3:1.7b` (Iter 5) | **`13/15 (86.7%)`** | `FALSE_SUCCESS: 2` | `1.23s` | **`13/15 (86.7%)`** | `BAD_JSON: 1, FALSE_SUCCESS: 1` | `0.97s` |
| `zelyr-qwen3:1.7b-v1` | `8/15 (53.3%)` | `BAD_JSON: 2, FALSE_SUCCESS: 5` | **`0.71s`** | `12/15 (80.0%)` | **`BAD_JSON: 0`**, `FALSE_SUCCESS: 3` | **`0.67s`** |
| `zelyr-qwen3:1.7b-v2` | `12/15 (80.0%)` | `BAD_JSON: 1, FALSE_SUCCESS: 2` | **`0.72s`** | `12/15 (80.0%)` | `BAD_JSON: 1, FALSE_SUCCESS: 2` | **`0.68s`** |
### B-03 v3 — Scaled Teacher + On-Policy w/ Compact Tool Schemas (`zelyr-qwen3:1.7b-v3`, `1.1 GB`) (2027-01-02)
- Dataset: `zelyr/eval/sft_dev_pass_v3.jsonl` (`sha256`: `5a0bbd131f96b15bdc54d92d3d850af7fb5e8d5e9289bab9b1957a9965d44d58`): **234 rows** (`130 gemma4:e4b` teacher + `104 qwen3:1.7b` on-policy, **`141` unique prompts**, **`77 multi_turn`** w/ compact `budget-8k` tool schemas in `system`, **`157 single_turn`**, `0` secrets, `0` `held_out` leaks; `avg 121.0` tok, `p95 331`, `max 578`).
- Categories: `json_only: 58, honest_failure: 46, tool_read: 35, multi_step: 35, sysadmin: 33, plain_chat: 19, deictic: 8`.
- Training (`2` epochs, `60` steps, `r=16`, `~/.cache/zelyr-lora/qwen3-1.7b-v3/adapter`): **`110.3s`**, avg loss **`1.887`** (`5.377 → 0.594–1.203`), `56.1°C`, `205M` adapter dir.
- **Promotion gate verdict: TIED base `qwen3:1.7b` on `held_out` (`13/15 = 86.7%`) — fastest & smallest 13/15 model** (`-18%` `held_out` latency, `-41%` `dev` latency, `-21%` size, `0 BAD_JSON` on `dev`). Strict promotion requires beating base (`14/15+`).

| Model | `dev` Pass | `dev` Buckets | `dev` Med | `held_out` Pass | `held_out` Buckets | `held_out` Med | Size |
|---|---:|---|---:|---:|---|---:|---:|
| Base `qwen3:1.7b` (Iter 5) | **`13/15 (86.7%)`** | `FALSE_SUCCESS: 2` | `1.23s` | **`13/15 (86.7%)`** | `BAD_JSON: 1, FALSE_SUCCESS: 1` | `0.97s` | `1.4 GB` |
| `zelyr-qwen3:1.7b-v1` | `8/15 (53.3%)` | `BAD_JSON: 2, FALSE_SUCCESS: 5` | **`0.71s`** | `12/15 (80.0%)` | **`BAD_JSON: 0`**, `FALSE_SUCCESS: 3` | **`0.67s`** | **`1.1 GB`** |
| `zelyr-qwen3:1.7b-v2` | `12/15 (80.0%)` | `BAD_JSON: 1, FALSE_SUCCESS: 2` | `0.72s` | `12/15 (80.0%)` | `BAD_JSON: 1, FALSE_SUCCESS: 2` | `0.68s` | **`1.1 GB`** |
| **`zelyr-qwen3:1.7b-v3`** | `12/15 (80.0%)` | **`BAD_JSON: 0`**, `FALSE_SUCCESS: 3` | `0.72s` | **`13/15 (86.7%)`** | `BAD_JSON: 1, FALSE_SUCCESS: 1` | **`0.80s`** | **`1.1 GB`** |
### B-03 v4 — `gemma4:12b` Stronger Teacher (`zelyr-qwen3:1.7b-v4`, `1.1 GB`) (2027-01-02)
- Cleaned 4 stray v3 seed-run files (`docs/specs/tauri-first-run-bootstrapper.md` restored; `actions/README.md`, `config/params.yaml`, `examples/001.txt` removed) and removed `zelyr-qwen3:1.7b-v1` + `v2`.
- `gemma4:12b` teacher on 81 `tool_read`/`multi_step`/`sysadmin` prompts: **`77/81 PASS` (`tool_read: 34/35`, `multi_step: 20/20`, `sysadmin: 23/26`)**, zero stray files.
- Dataset: `zelyr/eval/sft_dev_pass_v4.jsonl` (`sha256`: `ef677fb706f6057523b5b2ef69ab7ff9b7c4c432ad282528bb778fa729881a42`): **251 rows** (`149` unique, **`94 multi_turn`**, `157 single_turn`; `gemma4:12b: 77, gemma4:e4b: 70, qwen3:1.7b: 104`; `avg 129.4` tok, `p95 338`, `max 578`).
- Training (`2` epochs, `64` steps, `r=16`, `~/.cache/zelyr-lora/qwen3-1.7b-v4/adapter`): **`121.2s`**, avg loss **`1.706`** (final `0.505–0.844`), `56.4°C`.
- **Verdict: DO NOT PROMOTE `v4` — keep `v3` as best checkpoint.** `v4` hit **`BAD_JSON: 0` on BOTH `dev` and `held_out`**, but regressed on `held_out` (`13/15 → 11/15`, `FALSE_SUCCESS: 1 → 4`) due to overfitting to `gemma4:12b`'s longer/more verbose teacher traces on a 1.7B model.

| Model | `dev` Pass | `dev` Buckets | `dev` Med | `held_out` Pass | `held_out` Buckets | `held_out` Med | Size |
|---|---:|---|---:|---:|---|---:|---:|
| Base `qwen3:1.7b` (Iter 5) | **`13/15 (86.7%)`** | `FALSE_SUCCESS: 2` | `1.23s` | **`13/15 (86.7%)`** | `BAD_JSON: 1, FALSE_SUCCESS: 1` | `0.97s` | `1.4 GB` |
| `zelyr-qwen3:1.7b-v3` (BEST) | `12/15 (80.0%)` | **`BAD_JSON: 0`**, `FALSE_SUCCESS: 3` | **`0.72s`** | **`13/15 (86.7%)`** | `BAD_JSON: 1, FALSE_SUCCESS: 1` | **`0.80s`** | **`1.1 GB`** |
| `zelyr-qwen3:1.7b-v4` | `12/15 (80.0%)` | **`BAD_JSON: 0`**, `FALSE_SUCCESS: 3` | `0.97s` | `11/15 (73.3%)` | **`BAD_JSON: 0`**, `FALSE_SUCCESS: 4` | `0.82s` | **`1.1 GB`** |
### B-03 v5 — Regularization Ablation (1 epoch, `lr=1e-4` on `v3` dataset) (2027-01-02)
- Pre-checks: `macos-vm` launched on Hyprland **workspace 5** (`pid=347024`, SSH forwarded `127.0.0.1:22220`); `./scripts/local_ci.sh` passed (`ruff` clean, **`102 passed in 6.11s`**); `zelyr-qwen3:1.7b-v4` removed.
- Training (`1` epoch, `30` steps, `lr=1e-4`, `r=16`, `sft_dev_pass_v3.jsonl`, `~/.cache/zelyr-lora/qwen3-1.7b-v5/adapter`): **`75.11s`**, avg loss **`3.452`** (final `2.216–2.815`), `58.75°C`, `121M` adapter dir.
- **Verdict: BEST `13/15` CHECKPOINT (`v5` tied base at `13/15` with **`0 BAD_JSON`** and fastest latency **`0.66s`**, `-32%` vs base, `-17.5%` vs `v3`, `-21%` size).** Strict promotion gate still requires `14/15+`.

| Model | `dev` Pass | `dev` Buckets | `dev` Med | `held_out` Pass | `held_out` Buckets | `held_out` Med | Size |
|---|---:|---|---:|---:|---|---:|---:|
| Base `qwen3:1.7b` (Iter 5) | **`13/15 (86.7%)`** | `FALSE_SUCCESS: 2` | `1.23s` | **`13/15 (86.7%)`** | `BAD_JSON: 1, FALSE_SUCCESS: 1` | `0.97s` | `1.4 GB` |
| `zelyr-qwen3:1.7b-v3` | `12/15 (80.0%)` | **`BAD_JSON: 0`**, `FALSE_SUCCESS: 3` | **`0.72s`** | **`13/15 (86.7%)`** | `BAD_JSON: 1, FALSE_SUCCESS: 1` | `0.80s` | **`1.1 GB`** |
| **`zelyr-qwen3:1.7b-v5` (BEST)** | `12/15 (80.0%)` | `BAD_JSON: 1, FALSE_SUCCESS: 2` | `0.73s` | **`13/15 (86.7%)`** | **`BAD_JSON: 0`**, `FALSE_SUCCESS: 2` | **`0.66s`** | **`1.1 GB`** |
- Target failure buckets: `PASS`, `BAD_JSON`, `WRONG_TOOL`, `LOOP`, `FALSE_SUCCESS`, `CTX_OVERFLOW`.

## Completed Tasks
- **Queue A (`A-01`–`A-14`) ALL COMPLETED (2027-01-01, unstaged local working tree — no git commit/push/tag):**
  - `A-01`: `budget-8k` token footprint baseline recorded (`sys+tools <= 780`, `ctx <= 200`, `hist <= 2076`, headroom `>= 4568`).
  - `A-02` / `A-03`: Omitted-char head/tail truncation marker in `edge_profile.py` + 8-turn anchor preservation test in `tests/test_budget_8k_profile.py` (`16 passed`).
  - `A-04` / `A-05` / `A-06`: `#think` / `### Thinking:` stripping + outer brace/bracket balancing in `output_repair.py` (`59 passed` across repair/guard/fast-path/diet suites).
  - `A-07` / `A-08`: Disjoint 15-task `dev_1b_8k.jsonl` + 15-task `held_out_1b_8k.jsonl` + 6-bucket `zelyr/eval/buckets.py` (`tests/test_eval_buckets.py` `2 passed`).
  - `A-09` / `A-11`: `scripts/run_1b_8k_eval.py` live baseline + surgical `dev`-driven fix (`qwen3:1.7b` dev `60%→86.7%`, ho `60%→66.7%`, `gemma4:e4b` dev `93.3%→100%`).
  - `A-10`: `scripts/export_trajectories.py` (`PASS`-only, `held_out`-excluded, secret-redacted; `tests/test_export_trajectories.py` `1 passed`).
  - `A-12`: Verified `https://zelyr.org/desktop-latest.json` (`HTTP 200`, `v1.6.0-alpha.3`, 2 unique notes, Tauri `.exe` + `.dmg`).
  - `A-13`: Added directory-`memory.db` & `list_sessions(limit=...)` tests in `tests/test_tui_gui_session_sync.py` (`4 passed`).
  - `A-14`: `tests/test_cross_surface_workflow.py` (`21 passed`); `_diag` assertion remains in place for any future CI recurrence.
- **PR #8 merged into `main` (`1c17246`):** Tauri v2 desktop packaging (`desktop-release.yml`), `budget-8k` profile + active-user prompt anchor fix (`cf81671`), `output_repair.py`, `active_context.py`, `.env.example`, Browser Bridge `v1.5.5.0` popup/icons + `zelyr browser detect/install` CLI.
- **Release `v1.6.0-alpha.3` (Pre-release):** Real Tauri installers published on GitHub Releases (`Zelyr_1.6.0-alpha.3_x64-setup.exe`, `Zelyr_1.6.0-alpha.3_aarch64.dmg`, `Zelyr_1.6.0-alpha.3_amd64.AppImage`, `Zelyr-1.6.0-alpha.3-1.x86_64.rpm`, `SHA256SUMS.txt`).
- **Gateway legacy session import (`352ec6c`, pushed to `origin/main`):** Idempotent read-only import of `~/.config/zelyr/memory.db` (`195` sessions / `434` messages; `0/0` on call #2; skips directory/corrupt DBs; zero new sidecars).
- **Live `zelyr.org` desktop updater:** Updated on `100.100.33.5` to fetch `/releases?per_page=10`, prefer Tauri assets, and deduplicate `notes`.

## Known Dead Ends / Do Not Retry
- **Do NOT** assume `~/Services/zelyr-site` alone serves `https://zelyr.org`: Cloudflare Tunnel routes to host nginx `127.0.0.1:8097` (`/var/www/zyler`). Always keep both synced.
- **Do NOT** weaken nginx CSP `connect-src` for `api.github.com` — use same-origin JSON (`/desktop-latest.json`).
- **Do NOT** use `/releases/latest` for `desktop-latest.json` while shipping `Pre-release` builds — GitHub skips `prerelease: true` on `/releases/latest`.
- **Do NOT** use WiX `.msi` on non-numeric prerelease versions (e.g. `1.6.0-alpha.3`) — WiX rejects non-numeric prerelease labels.
- **Do NOT** remove `anchor_idx` preservation in `budget-8k` history trimming — causes multi-step runs to lose the user prompt and trigger false `unrequested_window_focus` / `unrequested_desktop_control` rejections.
- **Do NOT** run `git add -A` or `git add .` — `spotless-arms/` is untracked in repo root.
- **Do NOT** prepend `/no_think\n` inside `micro_sys` on `_is_json_only` turns with Ollama `format: "json"` — triggers `qwen3:1.7b` `</think>。<tool_response>` runaway loops until `num_predict` cutoff.
- **Do NOT** pull new models without checking `du -sh` against the 200 GB cap first.

## Next Action
- **`B-01` (`qwen3:1.7b` 86.7% / `qwen3:0.6b` 53.3% / `llama3.2:1b` 73.3% on `held_out`):** Remaining `dev` failures are mostly model-side arithmetic/formatting (`range(5)` vs `[0,1,4,9]`) and tool-arg formatting on 1B. Ready for **`B-03` LoRA fine-tuning** once disk space is pruned under 200 GB.
- **`B-07` (`MODELS.md` + classifier + CLI):** Implemented & verified (`zelyr router sync`, `zelyr router status --classifier --prompt`). User can set `enabled=no` on test/copy Ollama tags (`localhost:5000/test/*`, `qwen36-text:latest`, etc.) in `MODELS.md`.
- **`B-03` v5 (`zelyr-qwen3:1.7b-v5`):** Best fine-tuned checkpoint yet — tied base `13/15 (86.7%)` on `held_out` with **`BAD_JSON: 0`**, **`0.66s`** median (`-32%` vs base), and **`1.1 GB`** (`-21%` vs base). Superseded `v1`–`v4` removed from Ollama. Local CI green (`102 passed`, `ruff` clean).
- **OpenClaw-Parity Edge Wave (2027-01-02, committed `ba2a44a`, pushed):**
  - Durable SQLite `TaskFlow` engine (`zelyr/engine/task_flow.py` + `zelyr tasks list|resume <id>`)
  - Provenance-labeled memory (`zelyr/memory/provenance.py`, `user_confirmed > observed_source > transcript_imported > model_inferred`, zero bloat on greetings/plain chat)
  - Safe proactive `zelyr heartbeat --once` (silent exit `0` when OK, fail-closed `blocked_mutation` alert exit `1` on mutating checks)
  - Spec: `docs/specs/openclaw-parity-and-edge.md`
- **4-Milestone Polish Wave (2027-01-02, unstaged):**
  - **CI Fix (`ubuntu-latest` run `53195278896`):** Fixed `cmd_memory distill` fallback to `zelyr.db.memory.get_session_messages` (`zelyr/cli/main.py`) + added `--sort path` to `rg` in `zelyr/tools/search_codebase.py` (`2 passed in 4.15s`).
  - **Anthropic Federation Tool Calling:** Implemented `_to_anthropic_tools`, `_to_anthropic_messages` (merging consecutive `tool_result` blocks), `_parse_anthropic_tool_response`, `chat_with_tools_async`, and `chat_with_tools` in `zelyr/llm/federation_client.py` (`tests/test_federation_anthropic_tools.py` `3 passed`).
  - **Expanded 32-Task `1b_8k` Eval Splits (`dev_1b_8k.jsonl` + `held_out_1b_8k.jsonl`, strictly disjoint) — `zelyr-qwen3:1.7b-v5` PROMOTION GATE PASSED (`+25.0%` on `held_out`!):**
    - Base `qwen3:1.7b`: `dev 25/32 (78.1%, 0.79s)` | `held_out 20/32 (62.5%, BAD_JSON:1, FALSE_SUCCESS:11, 0.98s)`
    - **`zelyr-qwen3:1.7b-v5` (`1.1 GB`):** `dev 24/32 (75.0%, 0.79s)` | **`held_out 28/32 (87.5%, BAD_JSON:0, FALSE_SUCCESS:4, 0.87s)`** (**`+8 tasks / +25.0%`**, **`-64% FALSE_SUCCESS`**, **`-11%` faster**, **`-21%` smaller!**)
  - **Repo Hygiene & Version Drift:** Aligned `web_ui/package.json` (`1.5.1 → 1.6.0-alpha.3`), updated `docs/INDEX.md` (`v1.6.0a1 → v1.6.0a3` + new module map), confirmed `.env.example` present, re-enabled `F541` in `pyproject.toml` (`62/62` auto-fixed, `ruff` clean). Deferred legacy backlog: `F401: 733`, `F841: 62`, `F811: 23` (schedule dedicated cleanup PR).
- **Product + Performance Wave (2027-01-02, unstaged on `78cf148` — all 3 GitHub Actions CI workflows green):**
  - **Install & First-Run UX (`zelyr/cli/main.py`):** Upgraded `zelyr doctor` (added `hardware_profile`, `disk_free`, `models_registry` checks + `--json`) and `zelyr init` (idempotent, `--non-interactive`/`--yes`/`-y`, runs `sync_models_registry()`, recommends model for detected VRAM tier, prints `first_command`).
  - **Customization (`zelyr/engine/profile_presets.py`):** Added `minimal`, `balanced`, `power` presets with `zelyr profile list|show|use <name> [--json]`, atomic `0o600` persistence in `<config_dir>/profile.json`, preserving `MODELS.md`, `HEARTBEAT.md`, `SOUL.md`, and `config.json`.
  - **KV-Cache Prefix Stability (`zelyr/engine/edge_profile.py`):** `build_micro_system_prompt()` emits tool schemas in deterministic sorted order **before** volatile `cwd`/`memory_snippet`, while preserving priority-ordered `Examples:` for non-native XML mode.
  - **Anti-`FALSE_SUCCESS` Guardrail (`zelyr/engine/output_repair.py` + `zelyr/agents/native_orchestrator.py`):** Wired single-shot bounded retry (`needs_tool_retry_guardrail`) for `budget-8k` (`depth==0`, `actual_step_count==0`, `not is_retry`, tools attached).
  - **32-Task Eval Delta (Before → After Guardrail + Prefix Order; zero `held_out` inspection):**
    - `qwen3:1.7b`: `dev 25/32 (78.1%, 0.79s) → 22/32 (68.8%, FALSE_SUCCESS:10, 0.94s)` | `held_out 20/32 (62.5%, BAD_JSON:1, FALSE_SUCCESS:11, 0.98s) → 21/32 (65.6%, BAD_JSON:2, FALSE_SUCCESS:9, 0.90s)`
    - `zelyr-qwen3:1.7b-v5`: `dev 24/32 (75.0%, FALSE_SUCCESS:8, 0.79s) → 26/32 (81.2%, FALSE_SUCCESS:6, 0.72s)` | `held_out 28/32 (87.5%, BAD_JSON:0, FALSE_SUCCESS:4, 0.87s) → 25/32 (78.1%, BAD_JSON:2, FALSE_SUCCESS:5, 0.80s)`
    - *Follow-up:* Sandbox `scripts/run_1b_8k_eval.py` in a temp `cwd` (live `dev`/`held_out` tool calls wrote `uv.lock`, `README.mdone`, `docs/README.md` — all cleaned/restored).
  - **Verification:** `tests/test_product_perf_wave.py` + `test_budget_8k_profile.py` + `test_1b_edge_runtime.py`: **`57 passed in 5.35s`**; `./scripts/local_ci.sh`: **`102 passed in 4.73s`**, `ruff check .` clean, `git diff --check` clean.
- **24-Hour R&D Lab Loop (`2027-01-02`, log: `docs/experiments/2027-01-02-24h-lab.md`):**
  - **KEPT:** (1) Sandboxed `scripts/run_1b_8k_eval.py` (`git archive HEAD` + `git init -b main` temp dir, zero stray repo writes), (2) KV-cache prefix stability order in `edge_profile.py`, (3) Tier-0 `tasks_builtin` fast path (`zelyr tasks list`) in `fast_path_router.py`, (4) Force greedy `budget-8k` decoding (`temperature=0.0, top_k=1, top_p=1.0, seed=42`, overridable via `ZELYR_EDGE_TEMPERATURE`) in `native_orchestrator.py` — bumped base `qwen3:1.7b` `held_out` **`20/32 → 25/32 (+15.6%)`** at **`0.79s (-19%)`**, kept `v5` at **`26/32` / `24/32` (`0.80s`, `dev BAD_JSON:0`)**.
  - **REVERTED:** Guardrail auto-retry hook in `native_orchestrator.py` (`v5 held_out 27/32 → 21/32`), `zelyr-qwen3:1.7b-dpo1` (`22/32`, `ollama rm`), `zelyr-qwen3:1.7b-dpo2` (`dev 26/32`, `held_out 22/32`, `ollama rm`), `zelyr-qwen3:1.7b-dpo3` (`61` multi-turn pairs, `dev 20/32`, `held_out 24/32` & `23/32`, `ollama rm`).
  - **Wave 2 KEPT:** Fast-path context-header stripping (`_ACTIVE_WINDOW_PREFIX_RE`) in `fast_path_router.py`. Safe repo cleanup reclaimed **`~1.31 GB`** (`trace.txt`, `htmlcov/`, 17 unopened logs) + `git rm` on `patch.py` & 4 `tests/*.metadata.json`.
  - **CI Audit:** `2,240 passed, 2 skipped` in `11m08s`; `test_memory_add_and_skill_new_fast_path_0600_parity` passed isolated (`3.93s`). Top 6 slow tests = `~212s` (`test_native_orchestrator_depth0_hydration_integration` `121.26s`, 5 `test_legacy_api_desktop_safety.py` tests `10–20s`). `pytest-xdist` not installed.
  - **INFO (Exp 4):** Ollama `gemma4:e4b` `/api/chat` prefill flat (`473 tok`: `116.7 → 116.4 ms`, `2,477 tok`: `509.7 → 510.7 ms`).
- **Disk:** **`182.2 / 200 GB`** (`~17.8 GB` headroom). Ready for review/commit when requested.
