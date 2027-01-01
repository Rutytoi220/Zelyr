#!/usr/bin/env bash
# Fast local CI verification for Zelyr (no GitHub runner needed).
set -euo pipefail

export ZELYR_TESTING=1
FULL=0
if [[ "${1:-}" == "--full" ]]; then
  FULL=1
fi

echo "==> ruff check"
uv run ruff check .

PARALLEL_ARGS=()
if uv run python -c "import xdist" >/dev/null 2>&1; then
  PARALLEL_ARGS=(-n auto)
fi

if [[ "$FULL" -eq 1 ]]; then
  echo "==> pytest (full suite)"
  uv run pytest "${PARALLEL_ARGS[@]}" -q -p no:cacheprovider
else
  echo "==> pytest (fast core checks)"
  uv run pytest "${PARALLEL_ARGS[@]}" -q -p no:cacheprovider \
    tests/test_budget_8k_profile.py \
    tests/test_active_context_and_fast_path.py \
    tests/test_1b_edge_runtime.py \
    tests/test_tool_diet.py \
    tests/test_fast_path_router.py \
    tests/test_disable_tools_and_think_tag_guard.py
fi
