DESKTOP_ACCESS: OFF (I CANNOT access the user's desktop right now — user is on laptop; skip GUI/Hyprland/screenshot/browser-control tests unless line 1 says ON)

# Zelyr Engineering Queue — `TASKS.md`

## Top Rules Block
1. **Desktop Access Gate:** Check Line 1 before running any GUI, Hyprland, X11, screenshot, or live browser-control test. When `OFF`, skip live desktop tests and mark them blocked/skipped.
2. **Model Download Cap:** **Max 200 GB total** across all downloaded local models (Ollama + Hugging Face caches). Always run `du -sh` before pulling a new model and log the updated total in `MEMORY.md`.
3. **Git Discipline:** Never commit, push, or tag unless explicitly instructed. When authorized, stage specific files only (never `git add -A` or `git add .`) and keep local commits clean.
4. **Protected Paths:** Never touch `~/.config/axiom`, `spotless-arms/` (untracked ~5.6 GB), `.github/workflows/publish.yml`, `.github/workflows/build-all.yml`, or `.github/workflows/release.yml`.
5. **Held-Out Eval Integrity:** Always maintain separate `dev` and `held_out` eval splits. Never tune prompts, normalizers, or routing heuristics on `held_out` test cases.
6. **Memory Hygiene:** After every completed task or context compaction, update `MEMORY.md` (`Active State`, `Current Benchmarks`, `Completed Tasks`, `Next Action`) before starting the next task.
7. **Verification Standard:** Follow `AGENTS.md` — execute changed code and verify real behavior (pytest, `ruff`, CLI exit codes, JSON schemas). Never claim something works without empirical proof.
8. **Fail-Closed Security:** Shell execution must fail closed in non-interactive sessions unless `ZELYR_TESTING=1` or `ZELYR_AUTOPILOT=1` is explicitly set. Never weaken `require_auth=True` on the browser WebSocket bridge.
9. **Anti-Bloat:** Make minimal, surgical changes targeting the exact task scope. Avoid speculative refactors or unrequested abstractions.
10. **No Secret Leakage:** Never print tokens, API keys, `.env` values, or contents of `~/.local/share/zelyr/browser_ws.token`.

---

## Queue A — Finishable Tasks (Target: Reliable 1B–2B Models @ `budget-8k`)

### Phase 1: `budget-8k` Token Footprint & Tool-Output Discipline

#### [x] A-01: Measure Exact `budget-8k` Token Footprint Baseline
- **Goal:** Quantify real token consumption across system prompt, compacted tool schemas, active context, multi-turn tool outputs, and response reserve on `budget-8k`.
- **Files:**
  - `zelyr/engine/edge_profile.py` (`enforce_budget_8k`, `build_micro_system_prompt`, `select_edge_tools`)
  - `zelyr/agents/native_orchestrator.py`
  - `tests/test_budget_8k_profile.py`
- **Steps:**
  1. Add a lightweight diagnostic helper or script printing per-section estimated tokens for: idle greeting, file read/search, shell command, deictic "this file" prompt, and 4-turn tool-output history.
  2. Test against the full registered tool catalog and verify real headroom remains >= 2,000 tokens inside `8,192`.
  3. Record baseline numbers in `MEMORY.md` under `Current Benchmarks`.
- **Verify:**
  ```bash
  uv run pytest -v tests/test_budget_8k_profile.py
  ```
- **Done Criteria:**
  - Baseline table recorded in `MEMORY.md`.
  - System + tools <= 900 tokens, active context <= 300 tokens, history <= 3,000 tokens, response reserve = 768 tokens.

#### [x] A-02: Enforce Hard Head/Tail Truncation on Tool Outputs
- **Goal:** Ensure oversized shell stdout, file reads, search hits, and web text never blow up the 8K history window while preserving both error headers and final summary lines.
- **Files:**
  - `zelyr/engine/edge_profile.py` (`_truncate_to_tokens`, observation compaction)
  - `zelyr/engine/observation_framing.py`
  - `tests/test_budget_8k_profile.py`
- **Steps:**
  1. Audit every tool observation path in `budget-8k` mode for uncompacted payloads (e.g., 50 KB stdout, huge stack traces, long JSON arrays).
  2. Apply deterministic head/tail truncation with an explicit marker showing omitted char/line count.
  3. Preserve exit codes, error types, and final `PASSED`/`FAILED` summary lines in tail.
- **Verify:**
  ```bash
  uv run pytest -v tests/test_budget_8k_profile.py
  uv run ruff check zelyr/engine/edge_profile.py zelyr/engine/observation_framing.py
  ```
- **Done Criteria:**
  - No single tool observation exceeds the `budget-8k` cap.
  - Regression test confirms error header and final tail summary both survive truncation.

#### [x] A-03: Audit Active-User Prompt Anchor Under Long Multi-Turn Runs
- **Goal:** Verify the anchor-preservation fix (`cf81671`) keeps the user's original goal intact across 6+ tool turns in `budget-8k`, even when individual tool outputs are huge.
- **Files:**
  - `zelyr/agents/native_orchestrator.py`
  - `zelyr/engine/edge_profile.py`
  - `tests/test_budget_8k_profile.py`
- **Steps:**
  1. Add a unit test simulating an 8-turn tool loop with oversized tool outputs under `ZELYR_RUNTIME_PROFILE=budget-8k`.
  2. Assert the active `user` message remains present at every turn and total prompt tokens stay strictly `< 8192`.
- **Verify:**
  ```bash
  ZELYR_RUNTIME_PROFILE=budget-8k uv run pytest -v tests/test_budget_8k_profile.py
  ```
- **Done Criteria:**
  - Active `user` prompt survives 8-turn pressure test with strict `< 8192` token ceiling.

---

### Phase 2: Canonical Model-Output "Autocorrect" / Normalizer Layer

#### [x] A-04: Expand Tag & Delimiter Normalization (`<think>`, `#think`, Mixed Fences)
- **Goal:** Ensure small-model thinking leaks and non-standard delimiters are stripped/normalized deterministically before final display or tool parsing.
- **Files:**
  - `zelyr/engine/output_repair.py`
  - `zelyr/llm/protocol_tags.py`
  - `zelyr/llm/thinking_parser.py`
- **Steps:**
  1. Add test fixtures covering `<think>...</think>`, unclosed `<think>`, `#think ...`, `### Thinking:` prefixes, mixed markdown fences (` ```json ` / ` ``` `), and trailing prose after a valid JSON object.
  2. Normalize them cleanly without altering code blocks that legitimately show `<think>` or JSON examples inside user-facing prose.
  3. Keep `FallbackToolParser` disabled whenever tools were intentionally stripped (`_tools_stripped_intentionally`).
- **Verify:**
  ```bash
  uv run pytest -v tests/test_budget_8k_profile.py tests/test_disable_tools_and_think_tag_guard.py
  uv run ruff check zelyr/engine/output_repair.py zelyr/llm/protocol_tags.py zelyr/llm/thinking_parser.py
  ```
- **Done Criteria:**
  - All malformed thinking/delimiter cases parse cleanly into expected text or JSON with zero leaked control tags.

#### [x] A-05: Harden JSON Repair & Constrained-Decoding Retry-Once Loop
- **Goal:** Make JSON-only requests and structured tool-call extraction rock-solid for 1B–2B models.
- **Files:**
  - `zelyr/engine/output_repair.py`
  - `zelyr/agents/native_orchestrator.py`
  - `tests/test_budget_8k_profile.py`
- **Steps:**
  1. Cover trailing commas, single-quoted keys/strings (only when unambiguous), unclosed outer braces, prose before/after JSON, and duplicate trailing braces.
  2. Verify `is_json_only_request()` strips tools and passes Ollama `"format": "json"` (or schema when provided).
  3. Confirm retry-once triggers cleanly on invalid JSON and never loops infinitely.
- **Verify:**
  ```bash
  uv run pytest -v tests/test_budget_8k_profile.py
  ZELYR_TESTING=1 ZELYR_RUNTIME_PROFILE=budget-8k uv run zelyr run -m qwen3:1.7b 'Reply with ONLY valid JSON: {"ok": true, "mode": "budget-8k"}'
  ```
- **Done Criteria:**
  - Unit tests cover all repair cases.
  - Live `qwen3:1.7b` command returns strictly valid, parseable JSON with exit code `0`.

#### [x] A-06: Reject Hallucinated / Alias Tool Calls Deterministically
- **Goal:** Normalize harmless small-model tool-name slips (e.g., `bash` -> `shell` where authorized) while cleanly rejecting unknown/unattached tools without entering recovery loops.
- **Files:**
  - `zelyr/agents/native_orchestrator.py`
  - `zelyr/tool_registry.py`
  - `tests/test_active_context_and_fast_path.py`
- **Steps:**
  1. Audit canonical alias mappings used by `budget-8k` micro-prompts vs `NativeOrchestrator.TOOL_ALIAS_MAP`.
  2. Verify no alias bypasses `authorize_and_validate_tool_call` or fail-closed shell auth.
  3. Add unit tests for stripped-tool turns containing fake JSON tool calls.
- **Verify:**
  ```bash
  uv run pytest -v tests/test_active_context_and_fast_path.py tests/test_tool_diet.py
  ```
- **Done Criteria:**
  - Tool-like text on stripped-tool turns returns as plain text; zero hallucinated recovery loops.

---

### Phase 3: Deterministic Eval Harness (`dev` + `held_out` Splits)

#### [x] A-07: Build Two-Split Small-Model Eval Dataset (`dev` & `held_out`)
- **Goal:** Create a reproducible, offline-safe JSONL/YAML task suite with strict `dev` vs `held_out` separation so improvements generalize instead of overfitting prompts.
- **Files:**
  - `zelyr/eval/` (new dataset files, e.g. `dev_1b_8k.jsonl`, `held_out_1b_8k.jsonl`)
  - `scripts/run_casual_evals.py`
- **Steps:**
  1. Include ~15 `dev` tasks and ~15 `held_out` tasks covering:
     - JSON-only formatting (simple, nested, array)
     - Single-step read-only tool selection (`file_read`, `file_search`, `shell`)
     - Deictic active-context questions ("what is this file about?")
     - Fast-path zero-LLM intents (`zelyr status`)
     - Refusal / honest failure (missing file, disconnected browser bridge)
  2. Document clearly in the dataset header: **do NOT tune prompts on `held_out`**.
- **Verify:**
  ```bash
  uv run python -c "import json; [json.loads(l) for p in ('zelyr/eval/dev_1b_8k.jsonl','zelyr/eval/held_out_1b_8k.jsonl') for l in open(p) if l.strip()]"
  ```
- **Done Criteria:**
  - Both splits parse cleanly, have zero duplicate prompts, and run headless with no GUI/browser dependencies.

#### [x] A-08: Classify Eval Outcomes Into Deterministic Failure Buckets
- **Goal:** Replace vague pass/fail notes with actionable, machine-readable failure taxonomy.
- **Files:**
  - `scripts/run_casual_evals.py` (or `zelyr/eval/matrix.py`)
  - `tests/` (unit test for bucket classifier)
- **Steps:**
  1. Classify every eval task result into one exact bucket:
     - `PASS`
     - `BAD_JSON`
     - `WRONG_TOOL`
     - `LOOP`
     - `FALSE_SUCCESS`
     - `CTX_OVERFLOW`
  2. Emit both concise Markdown summary table and JSONL artifact with latency, token estimate, tool calls, and failure bucket.
- **Verify:**
  ```bash
  uv run pytest -q tests/
  ```
- **Done Criteria:**
  - Unit tests cover each of the 6 failure buckets deterministically.

#### [x] A-09: Run Small-Model Baseline Across Installed Local Models
- **Goal:** Establish an honest, comparable `budget-8k` baseline table before any prompt or fine-tuning changes.
- **Files:**
  - `MEMORY.md` (record results)
  - `scripts/run_casual_evals.py`
- **Target Models (already installed locally — zero new downloads needed):**
  - `qwen3:0.6b` (522 MB)
  - `llama3.2:1b` (1.3 GB)
  - `qwen3.5:0.8B` (1.3 GB)
  - `qwen3:1.7b` (1.4 GB)
  - `qwen3.5:2b` (2.7 GB)
  - `gemma4:e4b` (6.6 GB, reference ceiling)
- **Steps:**
  1. Run `dev` and `held_out` splits under `ZELYR_TESTING=1 ZELYR_RUNTIME_PROFILE=budget-8k`.
  2. Capture pass rate, bucket breakdown, median latency, and peak estimated tokens.
  3. Record full baseline table in `MEMORY.md`.
- **Verify:**
  - Non-empty JSONL output per model; exit code `0` on harness completion.
- **Done Criteria:**
  - Baseline table populated in `MEMORY.md` with exact numbers and dates.

---

### Phase 4: Trajectory Exporter & Fine-Tuning Readiness

#### [x] A-10: Build Trajectory JSONL Exporter for Future LoRA Fine-Tuning
- **Goal:** Convert verified `PASS` runs from evals and `SessionManager` into clean SFT/LoRA training JSONL (`messages` + `tools` + metadata) with secret redaction.
- **Files:**
  - `zelyr/eval/` or `scripts/export_trajectories.py`
  - `zelyr/engine/execution_ledger.py` (reuse `_redact_sensitive_text`)
  - `tests/` (unit test for redaction + format)
- **Steps:**
  1. Export only verified `PASS` trajectories (never `FALSE_SUCCESS`, `LOOP`, or `BAD_JSON`).
  2. Redact API keys, bearer tokens, browser WS tokens, and private keys before writing.
  3. Support `--split dev|held_out` guard so `held_out` cases never leak into training sets.
- **Verify:**
  ```bash
  uv run ruff check scripts/export_trajectories.py
  uv run pytest -q -k trajectory
  ```
- **Done Criteria:**
  - Valid JSONL output verified with secret-redaction and `held_out`-exclusion tests.

#### [x] A-11: Tighten `budget-8k` Micro-Prompt Based on `dev` Failures Only
- **Goal:** Iteratively fix the top failure bucket(s) from A-09 using **only** the `dev` split, then re-measure on `held_out` once.
- **Files:**
  - `zelyr/engine/edge_profile.py`
  - `zelyr/engine/active_context.py`
  - `MEMORY.md`
- **Steps:**
  1. Inspect top `dev` failures (`BAD_JSON`, `WRONG_TOOL`, `LOOP`, `FALSE_SUCCESS`).
  2. Apply the smallest prompt/scaffold fix addressing the root cause.
  3. Re-run `dev` and confirm improvement, then run `held_out` once to confirm no regression/overfitting.
- **Verify:**
  - Before/after comparison recorded in `MEMORY.md` across both splits.
- **Done Criteria:**
  - Measurable improvement on `dev` without regressing `held_out` or exceeding 8K budget.

---

### Phase 5: Session-Sync, Updater & Hygiene Follow-Ups

#### [x] A-12: Verify Desktop Release Updater Prefers Tauri Assets Across Future Releases
- **Goal:** Ensure `update_zelyr_desktop_release.py` on `100.100.33.5` handles future releases cleanly (including `.msi` when numeric-only versions ship, and `linux_deb` once Tauri `.deb` naming matches).
- **Files:**
  - Remote: `/home/rutytoi/.local/bin/update_zelyr_desktop_release.py` (backup before editing)
- **Steps:**
  1. Audit regex precedence for `windows_exe`, `windows_msi`, `macos_dmg`, `linux_appimage`, `linux_deb`, `linux_rpm`.
  2. Verify `notes` deduplication and soft-fail behavior on simulated HTTP 429/500.
- **Verify:**
  ```bash
  curl -sS https://zelyr.org/desktop-latest.json
  ```
- **Done Criteria:**
  - Valid JSON served with `200 OK`, zero duplicate notes, and working direct download URLs (`HTTP 302`/`200`).

#### [x] A-13: Add Regression Test for `SessionManager.import_legacy_memory_sessions` Edge Cases
- **Goal:** Lock down directory-named `memory.db`, truncated 28-byte SQLite file, idempotent re-run, and `limit` pagination behavior in automated pytest coverage.
- **Files:**
  - `tests/test_tui_gui_session_sync.py`
- **Steps:**
  1. Add tests for: empty directory named `memory.db`, truncated 28-byte file, double-import returning `0/0`, and `list_sessions(limit=...)`.
- **Verify:**
  ```bash
  uv run pytest -v tests/test_tui_gui_session_sync.py
  uv run ruff check tests/test_tui_gui_session_sync.py
  ```
- **Done Criteria:**
  - All new edge-case tests pass with zero modifications to real `~/.config/zelyr/memory.db`.

#### [x] A-14: Audit Remaining Intermittent CI Failure in `test_cross_surface_workflow.py`
- **Goal:** If CI ever triggers the `_diag` message added in `b68364d`, diagnose the exact root cause and fix it cleanly without weakening the assertion.
- **Files:**
  - `tests/test_cross_surface_workflow.py`
  - `zelyr/agents/native_orchestrator.py`
  - `zelyr/engine/execution_ledger.py`
- **Verify:**
  ```bash
  uv run pytest -v tests/test_cross_surface_workflow.py
  ```
- **Done Criteria:**
  - Either confirmed resolved with zero occurrences or root-cause fix merged with tests green.

---

## Queue B — Continuous R&D Backlog (Never Truly "Done")

> Run Queue B only after Queue A items (`A-01`–`A-14`) are complete or explicitly deferred. Each B-task is an iterative loop designed to compound reliability, efficiency, and model quality safely without destabilizing `main`.

---

### B-01 — Autonomous Small-Model Eval/Fix Loop
- **Goal:** Continuously push `1B–2B` model pass rates upward on `budget-8k` by fixing systemic scaffolding defects (parser, router, budgeter, active context) — never by hardcoding answers or tuning on `held_out`.
- **Primary Files:**
  - `scripts/run_casual_evals.py`
  - `zelyr/eval/dev_1b_8k.jsonl` (tunable inspection target)
  - `zelyr/eval/held_out_1b_8k.jsonl` (**READ-ONLY for scoring — NEVER inspect individual failures to craft rules**)
  - `zelyr/engine/output_repair.py`, `zelyr/engine/edge_profile.py`, `zelyr/engine/active_context.py`
  - `zelyr/llm/protocol_tags.py`, `zelyr/llm/thinking_parser.py`
- **Loop Procedure:**
  1. Run the `dev` split under `ZELYR_TESTING=1 ZELYR_RUNTIME_PROFILE=budget-8k` for the active target model(s) (e.g., `qwen3:1.7b`, `qwen3.5:0.8B`, `llama3.2:1b`, `qwen3.5:2b`).
  2. Group failures strictly into the 6 buckets: `BAD_JSON`, `WRONG_TOOL`, `LOOP`, `FALSE_SUCCESS`, `CTX_OVERFLOW`, `PASS`.
  3. Select the **single largest failure bucket** on `dev`.
  4. Identify the **general root cause** in Zelyr's scaffolding (tag delimiter mismatch, tool-schema ambiguity, history eviction, retry-once prompt wording, missing fast-path rule).
  5. Reject any fix that hardcodes a prompt string, expected output, or filename from the eval dataset.
  6. Implement the smallest surgical fix + add a targeted unit test in `tests/`.
  7. Run:
     ```bash
     ./scripts/local_ci.sh
     ```
  8. Re-run `dev` and confirm measurable improvement on the targeted bucket.
  9. Run `held_out` **once** strictly for regression checking (compare aggregate score only).
  10. Log `date | model | change | dev before -> after | held_out before -> after | bucket delta` into `MEMORY.md` under `Current Benchmarks`.
  11. If `held_out` regresses, revert the change immediately and note why under `Known Dead Ends / Do Not Retry`.
- **Stop / Pause Condition:** Stop after 3 consecutive iterations with `< 2%` net gain on `dev`, or when disk/thermal limits are hit.

---

### B-02 — Multi-Agent SmartRouter Efficiency & Token Diet
- **Goal:** Minimize average tokens/task, wall-clock latency, and unnecessary tool calls under `8K` context while holding or improving task accuracy.
- **Primary Files:**
  - `zelyr/core/fast_path_router.py`
  - `zelyr/agents/actuator_arbiter.py`
  - `zelyr/engine/schema_compact.py`
  - `zelyr/engine/edge_profile.py`
- **Loop Procedure:**
  1. Benchmark two routing strategies on the same `dev` subset:
     - **Single-specialist (`budget-8k` Top-3 tools)** vs. **multi-step planner/orchestrator**
  2. Measure per-task metrics:
     - Total prompt + completion tokens (estimated & Ollama-reported `prompt_eval_count` / `eval_count`)
     - Number of LLM round-trips (`steps`)
     - Latency (p50 / p95)
     - Accuracy (`PASS` rate) and `WRONG_TOOL` / `LOOP` counts
  3. Identify tool schemas that are frequently attached but never used on a given intent category.
  4. Identify unambiguous, read-only user intents that can safely bypass the LLM via `FastestPathRouter` (`< 10 ms`, zero LLM calls, fail-closed auth preserved).
  5. Test schema pruning (shorter descriptions, removing redundant optional fields) against `tests/test_tool_diet.py` and `tests/test_budget_8k_profile.py`.
  6. Keep a change only if it reduces tokens/task or latency **without** lowering `held_out` accuracy.
  7. Update the efficiency comparison table in `MEMORY.md`.
- **Safety Gate:** Never bypass `ExecutionPolicyEngine` or shell authorization rules in fast-path routing.

---

### B-03 — Custom 1B–2B Zelyr Model Pipeline (Dataset → LoRA → Eval)
- **Goal:** Build a repeatable, local-first pipeline to fine-tune an open `1B–2B` base model specifically on Zelyr's tool-call protocol, JSON reliability, honest failure reporting, and `budget-8k` context discipline.
- **Hard Disk Rule:** **200 GB total model cap.** Before downloading any base model or saving checkpoints, run:
  ```bash
  du -sh ~/.ollama/models ~/.cache/huggingface/hub 2>/dev/null || true
  ```
  Log the exact total in `MEMORY.md`. If total would exceed **200 GB**, prune obsolete checkpoints/blobs first (never delete without listing sizes and confirming).
- **Stage 1 — Trajectory Curation & Quality Filtering:**
  1. Collect verified `PASS` trajectories from `scripts/export_trajectories.py` (never `FALSE_SUCCESS`, `LOOP`, `BAD_JSON`, or `held_out` prompts).
  2. Deduplicate near-identical prompts and balance task classes:
     - JSON-only structured output
     - Single-step read-only tool selection
     - Multi-step tool chaining + honest verification
     - Deictic `[Active Context]` grounding
     - Refusal / honest blocker reporting (disconnected browser, missing file)
  3. Run secret-redaction check over the entire exported JSONL before training (zero API keys, tokens, emails, or `~/.local/share/zelyr/browser_ws.token` values).
  4. Record dataset version, row count, token distribution, and SHA-256 checksum in `MEMORY.md`.
- **Stage 2 — Candidate Base Model Selection (Strictly Under 200 GB Cap):**
  - Prefer compact open-weight bases already present or small enough to fit cleanly in budget:
    - `qwen3:1.7b` / Qwen2.5-1.5B-Instruct / Qwen3-1.7B
    - `llama3.2:1b` / Llama-3.2-1B-Instruct
    - `qwen3.5:0.8B` / `qwen3.5:2b`
  - Document license, context length, parameter count, and disk size before pulling.
- **Stage 3 — SFT / LoRA Training Script:**
  1. Use QLoRA / LoRA (bf16/fp16) with deterministic seed, gradient checkpointing, and VRAM ceiling checks so training runs safely on local GPU hardware.
  2. Save only adapter weights + eval config (much smaller than full fp16 merged weights).
  3. Log loss curve, peak VRAM, GPU temperature/runtime, and final checkpoint size in `MEMORY.md`.
- **Stage 4 — Held-Out Evaluation & Promotion Gate:**
  1. Convert/export candidate adapter or merged GGUF (delete temporary intermediates once verified to respect the 200 GB cap).
  2. Evaluate base model vs. fine-tuned checkpoint side-by-side on the **exact same** `held_out` split under `budget-8k`.
  3. Record bucket-by-bucket delta (`PASS`, `BAD_JSON`, `WRONG_TOOL`, `LOOP`, `FALSE_SUCCESS`, `CTX_OVERFLOW`) in `MEMORY.md`.
  4. Promote only if the fine-tuned model strictly beats its base on `held_out` without regressing honest refusal / safety checks.

---

### B-04 — `spotless-arms` Continuous Training & Testing (Headless Only)
- **Goal:** Maintain and improve `spotless-arms/` (vision/action motor head) strictly through offline/headless work while `DESKTOP_ACCESS: OFF`.
- **Hard Constraints:**
  - **NEVER** delete `spotless-arms/` or its checkpoints, and **NEVER** stage `spotless-arms/` in git.
  - **NEVER** launch live desktop clicks, move the real cursor, or interact with the user's open windows while `DESKTOP_ACCESS: OFF`.
  - Respect GPU VRAM and thermal limits (avoid long unbounded runs; check `nvidia-smi` / `rocm-smi` before launching training).
  - Keep `spotless-arms` strictly opt-in behind `ZELYR_USE_SPOTLESS_ARMS=1` (never force it into core Zelyr installs).
- **Loop Procedure:**
  1. Inspect `spotless-arms/` health using its own isolated `.venv` (not Zelyr's root `.venv`).
  2. Run offline unit tests, synthetic coordinate/dataset validation, and checkpoint integrity checks.
  3. Validate dataset quality (bounding-box sanity, resolution scaling, label distribution, train/val split leakage checks).
  4. Check any remaining hardcoded absolute paths (e.g., `spotless-arms/spotless_arms/models/latent_core.py`) and record a clean env/config migration note before changing them.
  5. When running offline training experiments, use short bounded epochs, log loss/accuracy/VRAM/size into `MEMORY.md`, and keep only the best checkpoint plus baseline.
  6. Only run real isolated `Xvfb` / synthetic window click verification if explicitly authorized (or when `DESKTOP_ACCESS: ON`).

---

### B-05 — Model Compatibility Matrix ("Autocorrect" Fuzzing)
- **Goal:** Ensure Zelyr's output parser, thinking-tag stripper, and tool-call extractor stay resilient across diverse open-weight model dialects and broken/truncated streams.
- **Primary Files:**
  - `zelyr/llm/protocol_tags.py`
  - `zelyr/llm/thinking_parser.py`
  - `zelyr/engine/output_repair.py`
  - `tests/test_budget_8k_profile.py`
  - `tests/test_disable_tools_and_think_tag_guard.py`
- **Fuzz Matrix Categories:**
  1. **Thinking Delimiters:** `<think>...</think>`, unclosed `<think>`, nested tags, `#think`, `### Reasoning`, Qwen/Gemma/DeepSeek/Harmony/Mistral control tokens.
  2. **Tool-Call Dialects:** JSON object in prose, XML `<tool_call>`, `<shell>`, `<web_search>`, Mistral `[TOOL_CALLS]`, Pythonic calls, code-fence-wrapped examples (must **NOT** execute code inside markdown examples!).
  3. **Broken / Truncated Streams:** mid-token JSON cutoff, missing closing quote/brace, trailing commas, single-quoted keys, duplicate closing braces, chunk boundaries splitting `<think>` across SSE/NDJSON deltas.
  4. **False-Positive Guards:** prose mentioning `"I have full access"`, fake tool calls when tools are stripped (`_tools_stripped_intentionally`), refusal responses containing JSON examples.
- **Loop Procedure:**
  1. Add 3–5 new adversarial fuzz fixtures per pass covering real failure shapes seen in eval logs or new model releases.
  2. Run:
     ```bash
     uv run pytest -v tests/test_budget_8k_profile.py tests/test_disable_tools_and_think_tag_guard.py
     uv run ruff check zelyr/llm/ zelyr/engine/output_repair.py
     ```
  3. Fix any parser crash, tag leak, or false-positive tool execution with a minimal patch.
  4. Update the model compatibility notes in `MEMORY.md`.

---

### B-06 — Feature Gap Tracker vs OpenClaw / n8n / Local Agent Peers
- **Goal:** Track real, concrete capability gaps against comparable local-first agent/workflow tools as concise, testable specs in `docs/` — **never** start sprawling half-finished rewrites.
- **Output Location:** `docs/` (small Markdown spec per gap, 40–100 lines each).
- **Comparison Axes:**
  1. **Workflow Automation (vs n8n):** trigger reliability, retry/backoff clarity, webhook security, visual topology readability (`zelyr flow graph`), durable state recovery after crash/restart.
  2. **Local Agent UX (vs OpenClaw / peers):** zero-friction first run, clear capability status (browser bridge, Ollama, disk/RAM profile), actionable error hints, safe undo/rollback UX.
  3. **Small-Model Reliability:** deterministic scaffolding on 1B–2B @ 8K, constrained decoding, active context grounding, honest failure reporting.
  4. **Security & Privacy:** fail-closed execution policy, secret redaction in logs/trajectories, token-authenticated local bridges, strict loopback CSP.
  5. **Packaging & Cross-Platform:** Tauri installer bootstrapper (auto-installing `uv` / `zelyr-core` on clean Windows/macOS/Linux machines), WiX `.msi` on stable releases, code-signing roadmap.
- **Spec Template (per gap):**
  - Problem statement & concrete user scenario
  - Current Zelyr state (verified file paths, not guesses)
  - Minimal viable change (<= 1 PR scope)
  - Explicit non-goals
  - Exact acceptance test / verification command
- **Loop Procedure:** Write at most 1–2 focused specs per cycle, link them from `MEMORY.md`, and wait for user prioritization before implementing large features.

---

### B-07 — SmartRouter Learned Classifier & `MODELS.md` Auto-Registry
- **Goal:** Replace hardcoded model-name heuristics in SmartRouter with a fast (`< 10 ms` CPU) learned task-profile classifier predicting `(domain, complexity)` plus a human-editable `MODELS.md` auto-registry and deterministic profile-to-model matcher.
- **Primary Files:**
  - `zelyr/engine/models_registry.py`
  - `zelyr/engine/task_classifier.py`
  - `zelyr/engine/smart_router.py`
  - `zelyr/eval/smart_router_dev.jsonl`, `zelyr/eval/smart_router_held_out.jsonl` (strictly disjoint)
  - `scripts/train_smart_router.py`
  - `tests/test_smart_router_classifier.py`
- **Core Requirements:**
  1. Auto-discover installed models from Ollama + extensible adapter for Strata/OpenAI-compatible endpoints into a human-editable `MODELS.md` registry preserving manual edits and emitting a new-model detection summary (`added`, `removed`, `unchanged`).
  2. Train a fast (`< 10 ms` CPU) task-profile classifier predicting `domain` (`casual`, `file_lookup`, `sysadmin`, `coding`, `reasoning`, `vision`) and `complexity` (`0.0–1.0`) — never hardcoded model names.
  3. Keep separate `dev` and `held_out` labeled splits; report `held_out` accuracy, confusion matrix, and p50/p95 CPU latency.
  4. Wire a deterministic matcher mapping `(domain, complexity)` to the best currently installed model in `MODELS.md` (leaving `fast_path_router.py` at Tier 0).
- **Verify:**
  ```bash
  uv run python scripts/train_smart_router.py
  uv run pytest -v tests/test_smart_router_classifier.py tests/test_smart_router.py
  uv run ruff check zelyr/engine/models_registry.py zelyr/engine/task_classifier.py zelyr/engine/smart_router.py scripts/train_smart_router.py
  ```

---

## Compaction Recovery Protocol

Whenever conversation context compacts or a fresh session starts, execute these steps **before** editing code or running heavy jobs:

1. **Re-read Gate & Rules:** Read line 1 (`DESKTOP_ACCESS`) and the Top Rules Block of `TASKS.md`. If `DESKTOP_ACCESS: OFF`, do **not** run live GUI, Hyprland, X11, screenshot, or browser-control tests.
2. **Re-read Memory:** Read `MEMORY.md` end-to-end (`Active State`, `Environment & Disk Budget`, `Current Benchmarks`, `Completed Tasks`, `Known Dead Ends / Do Not Retry`, `Next Action`).
3. **Check Repo State:**
   ```bash
   git status -s && git branch --show-current && git log -n 3 --oneline
   ```
   Confirm `spotless-arms/` remains untracked/untouched and no unintended files are modified.
4. **Check Model Disk Budget (200 GB Cap):**
   ```bash
   du -sh ~/.ollama/models ~/.cache/huggingface/hub 2>/dev/null || true
   ```
   Update `Environment & Disk Budget` in `MEMORY.md` if totals changed.
5. **Resume Cleanly:** Pick up the exact `Next Action` recorded in `MEMORY.md` (or the next unfinished task in Queue A, falling back to Queue B only when Queue A is complete). Do not re-do already verified milestones.
6. **Before Stopping / Next Compaction:** Update `MEMORY.md` with what changed, exact test/benchmark results, any new dead ends, and the single next action.

