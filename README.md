# Zelyr

[![Platform: Linux/Wayland](https://img.shields.io/badge/platform-Linux%20%2F%20Wayland-blue.svg)](https://github.com/Rutytoi220/Zelyr)
[![Python: 3.10-3.11](https://img.shields.io/badge/python-3.10--3.11-blue.svg)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Local Inference: Ollama](https://img.shields.io/badge/inference-Ollama%20127.0.0.1%3A11434-orange.svg)](https://ollama.com/)

Most local desktop agents fall apart in one of three ways: they quietly phone home to cloud APIs, blow up an 8GB GPU with oversized KV caches, or ask a vision model to guess pixel coordinates on a live browser tab.

**Zelyr** is a local-first AI agent for Linux and Wayland (tested on Hyprland). It runs directly against `http://127.0.0.1:11434` (or a remote Ollama host you choose), routes OS actions through native Linux IPC before falling back to browser DOM automation or vision, and sends zero cloud telemetry.

![Zelyr TUI demo](docs/assets/tui-demo.gif)

---

## Quickstart

```bash
# One-line installer
curl -fsSL https://zelyr.org/install.sh | bash

# Or install via pip
pip install zelyr-core

# Or from source with uv
git clone https://github.com/Rutytoi220/Zelyr.git && cd Zelyr && uv sync

# Launch & verify
zelyr          # full-screen TUI on a TTY (inline REPL otherwise)
zelyr ui       # desktop GUI
zelyr doctor   # verify Python, Ollama, browser bridge, and KV-cache readiness
```

Full daily controls, keyboard shortcuts, memory/skills, workflows, remote channels, MCP presets, and the complete CLI reference live in [`docs/WORKFLOWS.md`](docs/WORKFLOWS.md) and [`docs/TOOLS.md`](docs/TOOLS.md).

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

1. **Tier 1 — Deterministic system IPC:** native `hyprctl`, `dbus`, `pactl`, `systemd`, and filesystem tools with structured JSON outputs.
2. **Tier 2 — Semantic browser DOM & web search:** authenticated WebSocket bridge (`ws://127.0.0.1:41144`) plus `web_search` / `fetch_web_page`; prunes Tier 3 vision tools when active.
3. **Tier 3 — Vision fallback:** Set-of-Mark, OCR, and VLM grounding only for legacy widgets, canvas apps, and remote desktops.

---

## Benchmarks

Empirical baseline on RTX 4060 Laptop (8GB VRAM), Fedora Atomic, Ollama v0.40.1 — full results in [`docs/benchmarks/live_baseline_report.md`](docs/benchmarks/live_baseline_report.md):

| Model | Highlight |
| :--- | :--- |
| **qwen3:8b** | Passed multi-turn workspace diagnostic (3 steps, 12,159 tokens, 60.0s) and metric formatting (3 steps, 12,444 tokens, 58.0s). |
| **qwen3:1.7b** | Passed multi-turn workspace diagnostic in **13.8s** (3 steps, 11,133 tokens) under `budget-8k`. |

Zelyr defaults to a `32,768` token context with prompt-prefix KV-cache reuse; lower it with `/context 16k` on tighter hardware.

---

## Security & Isolation

Every tool call passes through `ExecutionPolicyEngine` with fail-closed shell authorization, owner-only `0600` config/token storage, SSRF validation, `<external_web_content>` prompt-injection isolation, and resource-bounded dynamic plugin subprocesses. Inference stays on loopback with zero external telemetry — see [`docs/SECURITY.md`](docs/SECURITY.md) and [`docs/security_model.md`](docs/security_model.md) for the full specification.

---

## Documentation Map

| Guide | Description | Target audience |
| :--- | :--- | :--- |
| **[`docs/INDEX.md`](docs/INDEX.md)** | Central AI & developer navigation map | Coding agents, contributors |
| **[`docs/WORKFLOWS.md`](docs/WORKFLOWS.md)** | Daily controls, autonomy/workflows, remote channels & full CLI reference | Operators, contributors |
| **[`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)** | Runtime architecture, request lifecycle, context budgeting | Architects, developers |
| **[`docs/SUBSYSTEMS.md`](docs/SUBSYSTEMS.md)** | Subsystem catalog, module responsibilities, public APIs | Developers, maintainers |
| **[`docs/TOOLS.md`](docs/TOOLS.md)** | Tool creation, providers, dual-era MCP presets & capability tiers | Tool authors, extenders |
| **[`docs/SECURITY.md`](docs/SECURITY.md)** | SSRF protection, prompt-injection containment, shell auth | Security auditors, engineers |
| **[`AGENTS.md`](AGENTS.md)** | Behavioral & empirical verification standard | Autonomous coding agents |

---

## Contributors

- **Lxeeo2** (nobody)

---

## License

Distributed under the MIT License. See [`LICENSE`](LICENSE) for more information.
