# Zelyr Developer Workflow & Verification Guide

This guide details the development environment setup, testing standards, linting procedures, and packaging workflows for **Zelyr** (v1.4.1).

---

## 1. Environment Setup & Toolchain `[VERIFIED]`

### Prerequisites:
- **Operating System:** Linux (POSIX compliant; Wayland/Hyprland recommended for runtime compositor features).
- **Python:** Supported version range: `>= 3.10, < 3.12` (Python 3.11.15 is active in the repository `.venv`).
- **Package Manager:** [`uv`](https://docs.astral.sh/uv/) is the designated local toolchain manager.

### Virtual Environment Initialization:
```bash
# Clone the repository
git clone https://github.com/Rutytoi220/Zelyr.git
cd Zelyr

# Sync virtual environment using uv
uv sync

# Activate environment (optional when using 'uv run')
source .venv/bin/activate
```

---

## 2. Testing & Verification Standards `[VERIFIED]`

### A. The Core Verification Command
Every code modification must be verified using the automated test battery:
```bash
uv run pytest -v
```

`pytest-xdist` runs the suite with two workers by default:

```bash
uv run pytest                         # default: -n 2 --dist loadscope
uv run pytest -n 0                    # serial fallback for debugging/exclusive resources
uv run pytest -n 2 --dist loadscope   # explicit default
```

Use the serial fallback when debugging order-dependent failures or when a test
needs exclusive access to the repository, a desktop session, a browser, a
database, or a network service. Do not raise the worker count above two without
revalidating the full suite; `-n 4`/`-n auto` exposed shared repository-root and
global-state failures in the workflow/model-matrix/desktop tests on a 16-core
development machine.

### B. Test Topology & Ignored Subdirectories
Zelyr's test configuration is declared in [`pyproject.toml`](../pyproject.toml):
```toml
[tool.pytest.ini_options]
testpaths = ["tests"]
norecursedirs = [
    "tests/fixtures", "tests/unit", "tests/gui", "tests/e2e",
    "tests/integration", "tests/optional", "tests/simulation",
    "zelyr/tests", "dist", "build", ".venv"
]
addopts = "--ignore=tests/fixtures --ignore=tests/unit --ignore=tests/gui --ignore=tests/e2e --ignore=tests/integration --ignore=tests/optional --ignore=tests/simulation --ignore=zelyr/tests -m 'not e2e and not requires_wayland and not hardware'"
```

The active, consolidated test battery consists of the top-level `tests/test_*.py` modules located directly in `tests/`, covering:
1. **Context Budgeting, Prompt Assembly & Runtime Environment:** `tests/test_context_budget_fix.py`, `tests/test_multi_turn_payload.py`, `tests/test_runtime_environment.py`, `tests/test_environment_manifest_boundaries.py`.
2. **Tool Permission Parity, Executor Isolation & Shell/SSRF Security:** `tests/test_tool_permission_parity.py`, `tests/test_custom_executor_isolation.py`, `tests/test_shell_authorization.py`, `tests/test_web_search.py`, `tests/test_plugin_isolation.py`.
3. **Schema Normalization, Verification & Execution Ledger:** `tests/test_argument_normalizer.py`, `tests/test_outcome_verifier.py`, `tests/test_command_output_hardened_boundary.py`, `tests/test_execution_ledger.py`, `tests/test_observation_framing.py`, `tests/test_parity_runtime_guards.py`.
4. **Remote Ollama, Concurrency & Evaluation Matrix / Distributed Subprocess Runner:** `tests/test_remote_ollama_and_concurrency.py`, `tests/test_model_matrix.py`, `tests/test_distributed_eval.py`, `tests/test_eval_scorecard.py`, `tests/test_eval_cli.py`.
5. **Fast-Path Routing, Packaging, Swarm Blackboard & Desktop/Browser Subsystems:** `tests/test_fast_path_router.py`, `tests/test_install_bootstrap.py`, `tests/test_swarm_blackboard.py`, `tests/test_swarm_consensus.py`, `tests/test_swarm_delegation.py`, and additional top-level `tests/test_*.py` suites.

### C. Test Isolation & Headless Safeguards ([`tests/conftest.py`](../tests/conftest.py))
To prevent side effects on the developer's workstation during automated testing, `tests/conftest.py` enforces three automatic safeguards:
1. **Offscreen Qt Rendering:** Automatically sets `os.environ["QT_QPA_PLATFORM"] = "offscreen"`.
2. **Home Directory Isolation (`mock_home_directory`):**  
   Autouse fixture that points `HOME`, `USERPROFILE`, `XDG_CONFIG_HOME`, and `XDG_DATA_HOME` to a temporary directory (`tempfile.TemporaryDirectory`). Tests never touch or mutate real `~/.config/` or `~/.local/`.
3. **Outbound Network Blocking (`block_external_io`):**  
   Autouse fixture that monkeypatches `httpx.post`, `httpx.get`, `urllib.request.urlopen`, and `litellm.completion` to raise a `RuntimeError` if an unmocked network request is attempted.
4. **Desktop Process Mocking:**  
   Calls to `webbrowser.open`, `webbrowser.open_new_tab`, `xdg-open`, and external subprocess launchers must be mocked in unit tests (as verified in [`tests/test_fast_path_router.py`](../tests/test_fast_path_router.py)).

---

## 3. Static Analysis & Linting `[VERIFIED]`

Code quality is enforced via **Ruff** configured in [`pyproject.toml`](../pyproject.toml):
```toml
[tool.ruff]
target-version = "py310"
line-length = 120

[tool.ruff.lint]
select = [
    "E9",      # Syntax and structural runtime errors
    "F",       # Pyflakes (undefined variables, invalid syntax)
]
ignore = [
    "F401",    # Unused imports (public package re-exports)
    "F841",    # Unused local variables
    "F541",    # F-string without placeholders
    "F811",    # Redefined function or variable
]
```

### Running the Linter:
```bash
uv run ruff check .
```
All code must pass clean with zero errors before considering any task complete.

---

## 4. Packaging, Distribution & Bootstrapping `[VERIFIED]`

### A. Wheel Package Build
Zelyr is packaged as a standard Python wheel distribution via `setuptools`.

Build through the isolated-source wrapper rather than invoking
`uv build --wheel` or `python -m build --wheel` directly. Setuptools reuses
`build/lib` in the project root, so a module deleted after an earlier build
can be silently re-added to the wheel:

```bash
uv run python scripts/build_dist.py --wheel --no-isolation
```
This produces `dist/zelyr_core-1.4.1-py3-none-any.whl`.

The script copies only the build inputs (`pyproject.toml`, metadata files and
the `zelyr` package) into a temporary directory, builds there, and verifies
that every `.py` file in the wheel exists in the current source tree.

### B. Clean Installation Smoke Test
To verify the distribution in an isolated environment without polluting the host:
```bash
# Create ephemeral virtualenv
python3 -m venv /tmp/zelyr_smoke_env
source /tmp/zelyr_smoke_env/bin/activate

# Install the built wheel
pip install dist/zelyr_core-1.4.1-py3-none-any.whl

# Verify executable console entry points
zelyr --help
zelyrd --help

# Teardown
deactivate
rm -rf /tmp/zelyr_smoke_env
```

### C. Automatic First-Run Directory Bootstrapping
When Zelyr is executed on a clean machine where `~/.config/zelyr/` does not exist, [`zelyr.config.initialize_directories()`](../zelyr/config.py#L20-L36) automatically creates the required hierarchy:
- `~/.config/zelyr/tools.d/` (Dynamic tool plugin drop-in directory)
- `~/.config/zelyr/plugins/` (Extension modules)
- `~/.config/zelyr/sessions/` (Saved session databases)
- `~/.config/zelyr/logs/` (System execution logs)
- `~/.config/zelyr/models/` (Local model configuration cache)
