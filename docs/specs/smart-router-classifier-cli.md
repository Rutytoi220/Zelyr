# Spec: SmartRouter Learned Classifier & `MODELS.md` CLI Wiring

- **Status:** Proposed (Queue B / `B-06` + `B-07`)
- **Axis:** Small-Model Reliability & Local Agent UX

## Problem Statement
`zelyr/engine/smart_router.py` now supports a fast (`p95 = 0.21 ms` CPU) pure-NumPy
task-profile classifier (`route_with_classifier()`) and a human-editable `MODELS.md`
auto-registry (`sync_models_registry()`). However, users currently cannot trigger
`MODELS.md` syncing or opt into `classifier` routing from `zelyr router` / `zelyr run`
without calling Python directly.

## Verified Current State
- `zelyr/engine/models_registry.py`: `sync_models_registry()`, `parse_models_md()`,
  `OllamaDiscoveryAdapter`, `OpenAICompatibleDiscoveryAdapter` (implemented & tested).
- `zelyr/engine/task_classifier.py`: `TaskProfileClassifier`, `load_default_classifier()`
  with artifact `zelyr/eval/smart_router_classifier.npz` (`dev` 99.2%, `held_out` 100.0%).
- `zelyr/engine/smart_router.py`: `match_profile_to_model()`, `route_with_classifier()`,
  `route_prompt()` (existing default `mode="auto"` unchanged).
- `zelyr/cli/main.py`: calls `route_prompt()` and `get_router_status()`.
- `zelyr/core/fast_path_router.py`: remains Tier 0 (must execute before LLM routing).

## Minimal Viable Change (<= 1 PR)
1. Add `zelyr router sync` subcommand calling `sync_models_registry()` and printing
   `summary.format_summary()` (`added`, `removed`, `unchanged`, `total`).
2. Add opt-in `--router-mode classifier` (or config `router.mode = "classifier"`) in
   `zelyr/cli/main.py` that delegates to `route_with_classifier()` and falls back to
   `route_prompt()` if `MODELS.md` or the `.npz` artifact is missing.
3. Add a unit test verifying CLI flag parsing and clean fallback when `MODELS.md` is absent.

## Non-Goals
- Do NOT make `classifier` mode the forced default until real users curate `enabled=no`
  on duplicate/test Ollama tags in `MODELS.md`.
- Do NOT bypass `zelyr/core/fast_path_router.py` (Tier 0) or shell fail-closed auth.
- Do NOT auto-download or auto-prune models.

## Acceptance Test
```bash
uv run zelyr router sync
uv run zelyr router --prompt "inspect screenshot.png for clipping"
uv run pytest -v tests/test_smart_router_classifier.py tests/test_smart_router.py
```
