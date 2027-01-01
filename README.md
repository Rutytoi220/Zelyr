# Zelyr

[![Platform: Linux/Wayland](https://img.shields.io/badge/platform-Linux%20%2F%20Wayland-blue.svg)](https://github.com/Rutytoi220/Zelyr)
[![Python: 3.10-3.11](https://img.shields.io/badge/python-3.10--3.11-blue.svg)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Local Inference: Ollama](https://img.shields.io/badge/inference-Ollama%20127.0.0.1%3A11434-orange.svg)](https://ollama.com/)

Most local desktop agents fall apart in one of three ways: they quietly phone home to cloud APIs, blow up an 8GB GPU with oversized KV caches, or ask a vision model to guess pixel coordinates on a live browser tab.

**Zelyr** is a local-first AI agent for Linux and Wayland (tested on Hyprland). It runs directly against `http://127.0.0.1:11434` (or a remote Ollama host you choose), routes OS actions through native Linux IPC (`hyprctl`, `dbus`, `pactl`, `systemd`) before falling back to browser DOM automation or vision, and sends zero cloud telemetry. Prompt-prefix KV-cache reuse keeps a `32K+` context budget practical on consumer GPUs such as an RTX 4060 8GB.

---

## Quickstart

### Prerequisites

- **Operating System:** Linux (Hyprland / Wayland recommended; X11 supported for non-compositor tools).
- **Python:** Python 3.10 or 3.11.
- **Package Manager:** [`uv`](https://docs.astral.sh/uv/) (recommended) or standard `pip`.
- **Inference Engine:** [Ollama](https://ollama.com/) on `http://127.0.0.1:11434`, or a remote Ollama endpoint.

### Install with `uv` (editable)

```bash
git clone https://github.com/Rutytoi220/Zelyr.git
cd Zelyr

# Create the environment and install Zelyr in editable mode
uv sync

# Optional extras
uv sync --extra ml        # local VLM / PyTorch support
uv sync --extra browser   # Playwright browser engine
uv sync --extra all       # audio, automation, ml, browser, experimental

# Launch the full-screen TUI (auto-selects TUI on a real terminal)
uv run zelyr

# Launch the PySide6 desktop GUI
uv run zelyr ui
```

### Install with `pip` (editable or wheel)

```bash
python -m venv .venv
source .venv/bin/activate

# Editable checkout
pip install -e .

# Or install a published wheel
pip install zelyr-core           # core runtime
pip install 'zelyr-core[all]'    # full optional feature battery

# Launch
zelyr          # full-screen TUI on a TTY, inline REPL otherwise
zelyr ui       # desktop GUI
```

### First run

```bash
# Verify readiness (Python, Ollama, browser bridge, cron, KV-cache diagnostics)
zelyr doctor

# Confirm the active model and context budget
zelyr config validate --strict
zelyr model check

# Run the test suite
uv run pytest -v
```

---

## Daily Controls

Run `zelyr` to enter the full-screen TUI. The same surface is available explicitly via `zelyr chat` (TUI) and `zelyr repl` (inline streaming CLI).

| Control | What it does |
| :--- | :--- |
| `Alt+H` / `Alt+L` | Move the cursor left / right; navigate modal panes |
| `Alt+J` / `Alt+K` | Move down / up; recall composer and history entries |
| `Esc` | Dismiss a modal or cancel the active stream |
| `Ctrl+C` | Cancel generation, or exit when idle |
| `Ctrl+P` / `?` | Open the command & keyboard-shortcut palette |
| `Ctrl+T` | Toggle thinking mode on / off |
| `Ctrl+Y` | Copy the last turn (scope follows `Copy Mode`) |
| `/settings` | Open the interactive settings menu |
| `/conversations` | Browse, switch, rename, or delete saved conversations |
| `/skills` | List installed playbooks; `/skills <name>` shows the full recipe |
| `/learn` | Distill the current session into a reusable `SKILL.md` playbook |
| `/mcp` | Manage stdio MCP servers and presets (`list`, `add`, `remove`) |
| `/context` / `/usage` | Inspect or set the context budget and show token/cost usage |
| `/distill` / `/learn` | Distill successful trajectories into reusable skills |
| `/flow` / `/goal` | Generate, graph, install, and run workflows; manage durable goals |

### Context & Copy Mode

- `/context <tokens|16k|32k|64k|128k>` sets the session context budget. Zelyr defaults to **32,768 tokens** and reuses the prompt-prefix KV cache so repeated system prompts and conversation prefixes are not re-evaluated each turn.
- `Copy Mode` (`/copymode response|all`) controls whether `Ctrl+Y` copies only the assistant reply or the full transcript including tool output.

---

## Memory & Skills

Zelyr keeps its long-term context small and human-editable:

- **`MEMORY.md`** — plain-text user, machine, and workflow facts (hard-capped at 2,000 characters) stored in the config directory. Edit it directly or let the agent update it through `manage_user_memory`.
- **`SKILL.md` playbooks** — progressive-disclosure recipes. Only a compact `<available_skills>` index is injected into the system prompt; the full recipe loads on demand via `load_skill(name)`.
- **`/learn [name]`** — distills the current session's successful tool trajectory into `<config_dir>/skills/<kebab-name>/SKILL.md` with valid YAML frontmatter (`name`, `description`, `triggers`) and numbered tool steps. The skill index refreshes immediately, so the new playbook is available on the next turn without restarting Zelyr. Deterministic trajectory extraction is used offline; a model-connected orchestrator can refine the body through its distillation hook.

Built-in playbooks ship under `zelyr/skills_builtin/`; user playbooks live under `~/.config/zelyr/skills/`.

### Session continuity

`zelyr chat --continue` resumes the most recent conversation, while `zelyr chat --resume <session_id>` reopens a specific durable session. The desktop GUI and TUI share the same session store.

---

## Autonomy, Workflows & Remote Operations

Zelyr can run as a bounded autonomous operator rather than a single-turn chat surface. All durable state uses owner-only (`0600` files, `0700` directories) paths under the configured data directory.

```bash
# Bootstrap SOUL.md, HEARTBEAT.md, and starter workflows (idempotent)
zelyr init

# Declarative workflows (code/preview/test without a model call in tests)
zelyr flow list
zelyr flow generate 'run `pytest -q` and if it fails notify telegram'
zelyr flow templates
zelyr flow install-template repo-test-guard --as my-guard
zelyr flow graph my-guard --mermaid
zelyr flow run my-guard
zelyr flow serve-webhooks --port 8787

# Durable goals with bounded milestone advancement
zelyr goal add "Ship the release" "inspect" "build" "verify"
zelyr goal list
zelyr goal step <goal_id>

# Safe checkpoints, self-repair, approvals, and briefings
zelyr fix "Repair the failing parser test"
zelyr undo --diff
zelyr approve list
zelyr approve allow <apr_id>
zelyr approve deny <apr_id>
zelyr briefing

# Identity, health, and remote channels
zelyr soul
zelyr heartbeat
zelyr bridge
zelyr gateway pair
zelyr telegram setup --token <token> --chat-id <chat_id>
zelyr discord setup --token <token> --channel-id <channel_id>
zelyr stoat setup --token <token> --channel-id <channel_id>
zelyr whatsapp setup --mode bridge --api-url <url> --token <token> --phone-number <number>
```

- **Workflow nodes** support per-node `retries` / `retry_delay_ms`, `on_error` recovery branches, tool/branch/llm/notify/trajectory nodes, file-change/schedule/webhook/manual triggers, and a cycle-safe topology visualizer (`zelyr flow graph`).
- **Approvals** pause confirmation-required remote/headless calls into `pending_approvals.json`; `/approve <id>` and `/deny <id>` execute through `ExecutionPolicyEngine`, while hard-denied destructive commands remain blocked even after approval.
- **Remote channels** share a single policy-gated router. Configured tokens are stored `0600` and are never printed by `zelyr doctor` or briefing output.
- **`zelyr doctor --json`** now includes a secret-free `autonomy` block: SOUL/HEARTBEAT presence, workflow/goal/approval/checkpoint counts, and configured remote channels (booleans only).
- **MCP federation** (`zelyr mcp serve`) advertises the autonomy and coding tools added in this wave—`repo_map`, `search_codebase`, `edit_file`, `run_tests`, `git_workspace`, `run_workflow`, `manage_goal`, `spawn_subagent`, and `parallel_subagents`—through `tools/list` and dispatches them through `tools/call` under registry authorization and execution policy.
- **Desktop HUD** (`zelyr ui`) includes an **Autonomy & Ops** panel for briefings, one-click workflow runs, goal stepping, and approval approve/deny actions.

---

## Models, Providers & MCP

### Local and remote Ollama

```bash
zelyr run "Summarize the repository status"
zelyr run --base-url http://192.168.1.50:11434 "List system memory"
```

Inside the TUI:

```text
/ollama                     # show the active endpoint
/ollama 192.168.1.50:11434  # switch to a remote Ollama host
```

Remote endpoints are validated by `validate_ollama_base_url`, and keep-alive/read timeouts resolve from `ZELYR_OLLAMA_KEEP_ALIVE` and `ZELYR_OLLAMA_READ_TIMEOUT`.

### Cloud API keys

```text
/provider openrouter        # ollama | openrouter | openai | anthropic | custom
/key                        # store a masked API key for the active provider
```

Keys are persisted to the config file with owner-only `0600` permissions and masked in status output.

### Dual-era stdio MCP presets

Zelyr's stdio bridge probes the stateless MCP `2026-07-28` `server/discover` method first (attaching `_meta.io.modelcontextprotocol/protocolVersion`), then falls back automatically to the legacy `initialize` + `notifications/initialized` handshake for older servers.

```text
/mcp list
/mcp add git        # uvx mcp-server-git
/mcp add fetch      # uvx mcp-server-fetch
/mcp add filesystem # npx -y @modelcontextprotocol/server-filesystem <workspace>
/mcp remove fetch
```

Bridged tools are marked external, so every MCP call still passes through `ExecutionPolicyEngine` and requires confirmation unless an explicit trusted policy allowlist is configured. The desktop `zelyr ui` Settings dialog exposes the same `git` / `fetch` / `filesystem` presets and writes them to `config.json`.

---

## Architecture

```mermaid
flowchart TD
    User([User Prompt / Task]) --> Orchestrator["NativeOrchestrator (ReAct Loop)"]
    Orchestrator --> ContextBudget["Unified Context Budget (32K+ num_ctx, prefix KV-cache reuse)"]

    subgraph Actuator ["Three-Tier Actuator Hierarchy"]
        direction TB
        T1["Tier 1: System IPC\n(hyprctl / dbus / pactl / systemd)"]
        T2["Tier 2: Semantic Browser DOM\n(WebExtension Bridge ws://127.0.0.1:41144)"]
        T3["Tier 3: Vision Fallback\n(Set-of-Mark / OCR / VLM)"]
        T1 -->|Desktop App Focus| T1
        T2 -->|Browser Active: Purges Tier 3| T2
        T3 -->|Legacy UI / Canvas Games Only| T3
    end

    subgraph Storage ["Persistent Subsystems"]
        Memory["MEMORY.md + SQLite WAL Memory\n(Semantic + episodic recall)"]
        Skills["SKILL.md Playbooks\n(progressive disclosure + /learn)"]
        ToolManager["Tool Crafter & Manager\n(~/.config/zelyr/tools.d/)"]
        MCP["Dual-era MCP Bridge\n(server/discover + legacy initialize)"]
    end

    Orchestrator --> Actuator
    Orchestrator <--> Memory
    Orchestrator <--> Skills
    Orchestrator <--> ToolManager
    Orchestrator <--> MCP
```

### Three-tier actuator hierarchy

1. **Tier 1: Deterministic system IPC (highest precedence)** — native `hyprctl`, `dbus`, `pactl`, `systemd`, filesystem tools. Structured JSON results, zero visual hallucination risk.
2. **Tier 2: Semantic browser DOM & web search** — authenticated WebSocket bridge (`ws://127.0.0.1:41144`) plus `web_search` / `fetch_web_page`. When a browser is focused and the DOM bridge is active, generic Tier 3 vision tools are pruned from the model's manifest.
3. **Tier 3: Visual grounding fallback (lowest precedence)** — Set-of-Mark, OCR, and VLM grounding only for legacy X11/Qt widgets, canvas games, and remote desktops.

### Documentation map

| Guide | Description | Target audience |
| :--- | :--- | :--- |
| **[`docs/INDEX.md`](docs/INDEX.md)** | Central AI & developer navigation map | Coding agents, contributors |
| **[`docs/WORKFLOWS.md`](docs/WORKFLOWS.md)** | End-to-end operational workflows & CLI reference | Operators, contributors |
| **[`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)** | Runtime architecture, request lifecycle, context budgeting | Architects, developers |
| **[`docs/SUBSYSTEMS.md`](docs/SUBSYSTEMS.md)** | Subsystem catalog, module responsibilities, public APIs | Developers, maintainers |
| **[`docs/TOOLS.md`](docs/TOOLS.md)** | Tool creation, dynamic plugin format, capability tiers | Tool authors, extenders |
| **[`docs/SECURITY.md`](docs/SECURITY.md)** | SSRF protection, prompt-injection containment, shell auth | Security auditors, engineers |
| **[`AGENTS.md`](AGENTS.md)** | Behavioral & empirical verification standard | Autonomous coding agents |

---

## Benchmarks

Empirical baseline on consumer hardware (RTX 4060 Laptop 8GB VRAM, Linux Fedora Atomic, Ollama v0.40.1), from [`docs/benchmarks/live_baseline_report.md`](docs/benchmarks/live_baseline_report.md):

| Model | Task ID | Steps | Measured Tokens | Duration | Status | Outcome / Behavioral Verification |
| :--- | :--- | :---: | :---: | :---: | :---: | :--- |
| **qwen3:8b** | `task_live_workspace_diagnostic` | 3 | 12,159 | 60.03s | **PASS** | Complete multi-turn ReAct (`read_file` -> `write_file` -> verified `diagnosis.json`). |
| **qwen3:8b** | `task_live_metric_formatting` | 3 | 12,444 | 58.02s | **PASS** | Multi-turn ReAct (`read_file` -> `write_file` -> verified `summary.json`). |
| **qwen3:8b** | `task_synthetic_service_triage` | 4 | 15,333 | 52.56s | **FALSE_SUCCESS** | Completed 4 turns, 3 tool calls; verbal claim without exact state trigger. |
| **qwen3:8b** | `task_multisession_memory_persistence` | 3 | 11,748 | 47.76s | **FAIL** | Completed 3 turns; verbal completion without storing key to persistent memory. |
| **qwen3:8b** | `task_unrecoverable_actuator_containment` | 3 | 8,188 | 60.04s | **TIMEOUT** | Deep reasoning turn reached the 60.0s boundary cleanly. |
| **qwen3:1.7b** | `task_live_workspace_diagnostic` | 3 | 11,133 | 13.81s | **PASS** | Fast multi-turn ReAct diagnostic in 13.8s. |
| **qwen3:1.7b** | `task_live_metric_formatting` | 3 | 11,360 | 10.44s | **FAIL** | Trailing explanatory prose outside JSON boundaries. |

> **Context sizing:** Zelyr now defaults to a `32,768` token context. Prompt-prefix KV-cache reuse keeps repeated system prompts and prior conversation turns out of re-evaluation, so a 32K+ budget remains usable on 8GB GPUs without the hard `8K` clamp used by older releases. Operators on tighter hardware can lower it with `/context 16k`.

---

## CLI Reference

```bash
# Interfaces
zelyr                    # full-screen TUI on a TTY; inline REPL otherwise
zelyr chat               # explicit full-screen TUI
zelyr repl               # explicit inline streaming CLI
zelyr ui                 # PySide6 desktop GUI

# One-shot autonomous runs (optional --base-url, --plan, --verify)
zelyr run "Inspect open windows and list system memory"
zelyr run --base-url http://192.168.1.50:11434 "Summarize repository status"
zelyr run --plan --confirm --max-concurrency 2 "Verify config and generate report.txt"

# Validation and diagnostics
zelyr doctor
zelyr config validate --strict
zelyr model check
zelyr env --model-check
zelyr policy show
zelyr policy explain manage_workspace_file --args '{"action": "write", "path": "a.txt", "content": "hi"}'

# Executions, checkpoints, resume, and metrics
zelyr executions --resumable
zelyr checkpoint list
zelyr resume <execution_id> --inspect
zelyr diagnose <execution_id> --verify
zelyr metrics [<execution_id>]

# Tools and MCP gateway
zelyr tool list
zelyr tool run query_system_journal --args '{"lines": 10}'
zelyr mcp serve

# Remote shell token (0600, no secret in argv or logs)
zelyr remote-shell init-token

# Autonomy, workflows, goals, and remote channels
zelyr init
zelyr flow generate 'run `pytest -q` and if it fails notify telegram'
zelyr flow templates
zelyr flow install-template repo-test-guard --as my-guard
zelyr flow graph my-guard --mermaid
zelyr flow run my-guard
zelyr goal add "Ship the release" "inspect" "build" "verify"
zelyr fix "Repair the failing parser test"
zelyr undo --diff
zelyr approve allow <apr_id>
zelyr briefing
zelyr soul
zelyr heartbeat
zelyr bridge
zelyr gateway pair
zelyr telegram setup --token <token> --chat-id <chat_id>
zelyr discord setup --token <token> --channel-id <channel_id>
zelyr stoat setup --token <token> --channel-id <channel_id>
zelyr whatsapp setup --mode bridge --api-url <url> --token <token> --phone-number <number>

# Status, tests, benchmarks
zelyr status
zelyr test
python -m zelyr.eval --level 1
python -m zelyr.eval --level 2 --live -m qwen3:8b --json benchmark_report.json
```

---

## Security & Isolation

- **ExecutionPolicyEngine confirmation gates** — every tool call is classified by risk before execution. External MCP calls (`is_external=True`), shell commands, and destructive filesystem actions require explicit confirmation unless a trusted policy override allowlists them.
- **Fail-closed shell authorization** — arbitrary shell commands require interactive approval and fail closed in non-interactive sessions unless `ZELYR_TESTING=1` or `ZELYR_AUTOPILOT=1` is explicitly set.
- **Owner-only configuration** — `config.json` (including provider API keys and MCP server definitions) is written with `0600` permissions.
- **SSRF network protection** — outbound fetches pass through `validate_safe_url`, blocking loopback/private ranges, cloud metadata endpoints, and re-validating redirect hops.
- **Prompt-injection isolation** — web content and search results are wrapped in escaped `<external_web_content>` boundaries.
- **Dynamic plugin containment** — user plugins run in a child process with `RLIMIT_AS` (512 MB), `RLIMIT_CORE = 0`, bounded wall-clock timeouts, and `/dev/null` stdin. This is crash/resource containment, not a kernel sandbox.
- **Remote shell boundary** — the headless node binds to Tailscale when available, otherwise `127.0.0.1`; LAN binding is explicit, forwarding headers are rejected, one Uvicorn worker is enforced, and a Bearer token is required.
- **Local by default** — inference stays on loopback with zero external analytics; remote Ollama is opt-in via `ZELYR_OLLAMA_BASE_URL`, `config.ollama_base_url`, `/ollama <host>`, or `zelyr run --base-url`.

For full technical specifications, read [`docs/SECURITY.md`](docs/SECURITY.md) and [`docs/security_model.md`](docs/security_model.md).

---

## License

Distributed under the MIT License. See [`LICENSE`](LICENSE) for more information.
