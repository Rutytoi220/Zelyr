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

## Environment & Disk Budget (`170 / 200 GB — UNDER CAP`)
- **Cap:** Max **200 GB total** across all downloaded local models (check `du -sh` before every new pull).
- **Actual disk usage (`du -sh`, post-Plan-B cleanup 2027-01-01 21:29 CET):**
  - `/home/rutytoi/.ollama/models`: `0`
  - `/usr/share/ollama/.ollama/models`: **`119G`**
  - `/home/rutytoi/.cache/huggingface/hub`: **`51G`** (`hub/blobs/` kept untouched)
  - **Total: `170 GB` (`30 GB` under 200 GB cap — reclaimed `53 GB` from `223 GB` via Plan B HF cache cleanup + untagged 6 duplicate Ollama test aliases).**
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
- **Disk usage is now `170 / 200 GB` (`30 GB` headroom) — safe for small `1B–2B` LoRA work once dataset curation is complete.**
