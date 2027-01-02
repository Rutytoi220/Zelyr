# Spec: OpenClaw Parity & Local-First Edge Advantages

- **Status:** Implemented (core headless milestones verified)
- **Axis:** Small-Model Reliability, Memory Trustworthiness, Durable Execution, Security

## Where Zelyr Already Leads OpenClaw
| Area | Zelyr Advantage | Measured Proof |
|---|---|---|
| **1B–2B `budget-8k` reliability** | Hard token ceilings, active-user prompt anchor, head/tail truncation, multi-dialect `<think>`/JSON repair, real plugin-name `tool_diet` | `qwen3:1.7b` `held_out`: **`60% → 86.7%`**, `zelyr-qwen3:1.7b-v5`: **`13/15`, `0 BAD_JSON`, `0.66s`, `1.1 GB`** |
| **Zero-overhead routing** | `SmartRouter` pure-NumPy `(domain, complexity)` classifier + `MODELS.md` registry + Tier-0 `fast_path_router.py` | **`54/54 (100%)`** EN/FR/typo `held_out`, **`p50 = 0.107 ms` / `p95 = 0.209 ms`** CPU |
| **Native Linux IPC & security** | Direct local sockets/Hyprland IPC, fail-closed shell auth, `0600` browser bridge token auth | `require_auth=True`, headless-safe fail-closed policy |

## Three Milestones Closing OpenClaw's Remaining Gaps
1. **Durable Resumable Task Engine (`zelyr/engine/task_flow.py`)**
   - SQLite `task_flows` + `task_flow_steps` persist `task_id`, `step_index`, `status`, `model_used`, `input_hash`, `output_summary`, `error`, and `updated_at`.
   - Crashed, timed-out, or model-swapped runs (e.g., `qwen3:1.7b` → `gemma4:e4b`) resume cleanly from step `N` via `run_or_resume()` or `zelyr tasks list` / `zelyr tasks resume <id>`.
2. **Provenance-Labeled Memory (`zelyr/memory/provenance.py`)**
   - Tags every entry with `user_confirmed` (4) > `observed_source` (3) > `transcript_imported` (2) > `model_inferred` (1).
   - Blocks lower-priority guesses from overwriting higher-priority facts and labels `model_inferred` entries `[unverified guess | model_inferred]`.
   - Returns `""` (zero token bloat) on `idle_greeting` / `plain_chat` turns inside `budget-8k`.
3. **Safe Proactive Heartbeat Runner (`zelyr heartbeat --once`)**
   - Extends `zelyr/engine/skills_and_memory.py` (`HEARTBEAT.md`) with fail-closed blocking on mutating shell checks (`rm`, `sudo`, `git push`, `kill`, etc.).
   - Completely silent (exit `0`, empty stdout) when all checks pass; concise alert (exit `1`) only when an anomaly or blocked mutation occurs.

## Non-Goals
- No background daemon bloat, no new model downloads, no bypassing fail-closed shell authorization.
- No extra tokens injected on idle greetings or plain-chat turns.

## Acceptance Verification
```bash
uv run pytest -v tests/test_task_flow.py tests/test_memory_provenance.py tests/test_heartbeat_once.py
uv run zelyr tasks list
uv run zelyr heartbeat --once
./scripts/local_ci.sh
```
