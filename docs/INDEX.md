# Zelyr Documentation Index & AI Navigation Map

Welcome to the technical documentation map for **Zelyr** (v1.6.0a3).
This index serves as the primary navigation hub for software engineers and local coding agents (including smaller models running via OpenCode and Ollama) navigating the repository.

Every statement, code path, and interface in these documents is grounded in verified source code, active configurations, and observed test executions.

---

## 1. Quick Navigation by Objective

| Developer Objective | Recommended Reading | Primary Source Files |
| :--- | :--- | :--- |
| **Run Operational Workflows** | [`WORKFLOWS.md: Operational Workflows`](WORKFLOWS.md) | [`zelyr/cli/main.py`](../zelyr/cli/main.py), [`zelyr/engine/`](../zelyr/engine/) |
| **Trace a User Request** | [`ARCHITECTURE.md: Request Lifecycle`](ARCHITECTURE.md#2-request-lifecycle-execution-flow-verified) | [`zelyr/cli/main.py`](../zelyr/cli/main.py), [`zelyr/agents/native_orchestrator.py`](../zelyr/agents/native_orchestrator.py) |
| **Add or Modify a Tool** | [`TOOLS.md: Tool Creation & Extension`](TOOLS.md) | [`zelyr/core/plugins.py`](../zelyr/core/plugins.py), [`zelyr/tools/base.py`](../zelyr/tools/base.py) |
| **Understand Subsystems** | [`SUBSYSTEMS.md: Subsystem Catalog`](SUBSYSTEMS.md) | [`zelyr/`](../zelyr/) |
| **Inspect Security & SSRF** | [`SECURITY.md: Security Architecture`](SECURITY.md) | [`zelyr/security/network.py`](../zelyr/security/network.py), [`zelyr/tools/__init__.py`](../zelyr/tools/__init__.py) |
| **Manage Context & Tokens** | [`ARCHITECTURE.md: Context Budgeting`](ARCHITECTURE.md#4-context-budgeting-sliding-window-algorithm-verified) | [`zelyr/config.py`](../zelyr/config.py), [`zelyr/engine/edge_profile.py`](../zelyr/engine/edge_profile.py), [`zelyr/engine/active_context.py`](../zelyr/engine/active_context.py), [`zelyr/engine/output_repair.py`](../zelyr/engine/output_repair.py), [`zelyr/agents/native_orchestrator.py`](../zelyr/agents/native_orchestrator.py) |
| **Run Tests & Verify Headless** | [`DEVELOPER_GUIDE.md: Testing`](DEVELOPER_GUIDE.md#2-testing-verification-standards-verified) | [`tests/`](../tests/), [`tests/conftest.py`](../tests/conftest.py), [`pyproject.toml`](../pyproject.toml) |
| **Build Wheels & Bootstrap** | [`DEVELOPER_GUIDE.md: Release & Packaging`](DEVELOPER_GUIDE.md#4-packaging-distribution-bootstrapping-verified) | [`pyproject.toml`](../pyproject.toml), [`tests/test_install_bootstrap.py`](../tests/test_install_bootstrap.py) |
| **Agent Operational Rules** | [`../AGENTS.md`](../AGENTS.md) | [`AGENTS.md`](../AGENTS.md) |

---

## 2. Repository Topology & "Where to Look First"

When tasked with investigating or modifying Zelyr, start at these verified entry points:

```
Zelyr/
├── .env.example               # Documented environment variables (Core, Ollama, Browser, Remote Shell, UI, Legacy)
├── AGENTS.md                  # Behavioral and empirical verification protocol for coding agents
├── README.md                  # Project overview, installation, and user CLI guide
├── pyproject.toml             # Python package manifest, dependencies, entry points, pytest config
├── docs/                      # Central technical documentation repository
│   ├── INDEX.md               # [This file] The central AI and developer navigation map
│   ├── WORKFLOWS.md           # Verified operational workflows, CLI commands, and troubleshooting
│   ├── ARCHITECTURE.md        # Runtime architecture, request lifecycle, context budgeting
│   ├── SUBSYSTEMS.md          # Module-by-module reference of verified subsystems
│   ├── TOOLS.md               # Tool creation guide, dynamic plugin format, capability tiers
│   ├── SECURITY.md            # SSRF protection, prompt injection boundaries, shell auth
│   └── DEVELOPER_GUIDE.md     # Development workflows, test suites, headless requirements
├── zelyr/                     # Core application source code
│   ├── agents/                # Orchestration engines and actuator arbitration
│   │   ├── native_orchestrator.py  # [VERIFIED] Active ReAct & parallel TaskGraph orchestrator
│   │   ├── actuator_arbiter.py     # [VERIFIED] Dynamic 3-tier capability router (IPC/DOM/Vision)
│   │   └── orchestrator_agent.py   # [PARTIALLY VERIFIED] Heavy state-machine agent
│   ├── cli/                   # Console interfaces and user entry points
│   │   ├── main.py            # [VERIFIED] Console script entry point (`zelyr`)
│   │   ├── repl.py            # [VERIFIED] Modern inline streaming CLI (Tokyo Night theme)
│   │   └── tui.py             # [VERIFIED] Fullscreen OpenCode-tier TUI
│   ├── engine/                # Ledger, continuity, TaskGraph, recovery, policy & diagnostics
│   │   ├── execution_ledger.py     # [VERIFIED] Central & turn execution ledgers (SQLite)
│   │   ├── edge_profile.py         # [VERIFIED] Unified budget-8k / standard-32k / auto profile & hardware detection
│   │   ├── active_context.py       # [VERIFIED] Deterministic Active Context Resolver (window, clipboard, recent files, tab)
│   │   ├── output_repair.py        # [VERIFIED] JSON sanitization, extraction, repair, and retry-once helper
│   │   ├── tool_diet.py            # [VERIFIED] Compact tool-subset selection & 1-line missing-arg hints
│   │   ├── task_flow.py            # [VERIFIED] Durable SQLite resumable multi-step TaskFlow store
│   │   ├── profile_presets.py      # [VERIFIED] User profile presets (minimal, balanced, power)
│   │   ├── models_registry.py      # [VERIFIED] Human-editable MODELS.md auto-discovery registry
│   │   ├── task_classifier.py      # [VERIFIED] Fast (<1ms CPU) learned (domain, complexity) classifier
│   │   ├── checkpoint.py           # [VERIFIED] TaskCheckpoint & PendingActionProposal continuity
│   │   ├── task_graph.py           # [VERIFIED] Dependency-aware TaskGraph & conflict reservations
│   │   ├── recovery.py             # [VERIFIED] Evidence-driven node recovery engine
│   │   ├── execution_policy.py     # [VERIFIED] Unified risk policy, confirmations & explainability
│   │   ├── diagnostics.py          # [VERIFIED] Read-only end-to-end execution lifecycle diagnostics
│   │   ├── observability.py        # [VERIFIED] Measured execution/policy counts & monotonic timings
│   │   ├── config_diagnostics.py   # [VERIFIED] Config provenance, unknown-key & validation report
│   │   └── model_compatibility.py  # [VERIFIED] Honest model/provider compatibility checks
│   ├── planning/              # Structured plan parsing, validation, compilation & replanning
│   ├── mcp/                   # MCP stdio/SSE client & gateway server (`zelyr mcp serve`)
│   ├── config.py              # [VERIFIED] Configuration, path resolution, context clamping
│   ├── core/                  # Kernel components, fast-path routing, and plugin loader
│   │   ├── fast_path_router.py# [VERIFIED] Intercepts URL/app launches to bypass LLM
│   │   ├── plugins.py         # [VERIFIED] Dynamic plugin loader (~/.config/zelyr/tools.d/)
│   │   ├── events.py          # [VERIFIED] In-process synchronous/asynchronous EventBus
│   │   └── transaction.py     # [VERIFIED] Workspace transaction and staging rollback
│   ├── db/                    # Persistent storage engines
│   │   └── memory.py          # [VERIFIED] SQLite WAL session history and semantic facts
│   ├── gui/                   # Desktop graphical user interface
│   │   ├── app.py             # [VERIFIED] PySide6 desktop application entry point
│   │   └── bridge.py          # [VERIFIED] Asynchronous GUI bridge connecting Qt to IPC
│   ├── memory/                # Context memory hydration, provenance, and blackboard
│   │   ├── hydration.py       # [VERIFIED] Injects top-k memories into system prompt
│   │   ├── provenance.py      # [VERIFIED] Origin-tagged memory (user_confirmed > observed_source > transcript_imported > model_inferred)
│   │   └── blackboard.py      # [VERIFIED] Multi-agent shared blackboard with namespace isolation
│   ├── security/              # Security and network validation
│   │   └── network.py         # [VERIFIED] SSRF guard, IP subnet validation, safe HTTP client
│   ├── server/                # Headless background service
│   │   └── daemon.py          # [VERIFIED] ZelyrDaemonServer background WebSocket daemon (`zelyrd`)
│   └── tools/                 # Tool implementations and base definitions
│       ├── base.py            # [VERIFIED] BaseTool, ToolParameter, ToolResult definitions
│       ├── core.py            # [VERIFIED] ToolCapability metadata definitions
│       ├── os_system.py       # [VERIFIED] Linux process, clipboard, and journal tools
│       ├── os_desktop.py      # [VERIFIED] Media control and desktop notification tools
│       ├── web_search.py      # [VERIFIED] Native web search and extracted text fetching
│       └── workspace_file.py  # [VERIFIED] Workspace file reading and bounded patching
└── tests/                     # Automated test suites (Strictly offline & headless top-level test_*.py modules)
    ├── conftest.py            # [VERIFIED] Headless fixtures, mock home dir, network blocking
    ├── test_argument_normalizer.py  # [VERIFIED] SafeArgumentNormalizer & schema validation tests
    ├── test_command_output_hardened_boundary.py # [VERIFIED] Hardened command execution boundary tests
    ├── test_budget_8k_profile.py    # [VERIFIED] budget-8k profile, hardware thresholds, 35-tool budget, JSON repair
    ├── test_active_context_and_fast_path.py # [VERIFIED] Active Context Resolver, pre-LLM fast-path, undo precedence
    ├── test_context_budget_fix.py   # [VERIFIED] Context token limits & tier filtering (budget-8k & standard-32k)
    ├── test_custom_executor_isolation.py # [VERIFIED] Custom executor isolation & legacy agent boundary tests
    ├── test_distributed_eval.py     # [VERIFIED] Distributed evaluation worker subprocess & runner tests
    ├── test_execution_ledger.py     # [VERIFIED] TurnExecutionLedger & observation framing tests
    ├── test_fast_path_router.py     # [VERIFIED] URL and app launching fast-path routing
    ├── test_install_bootstrap.py    # [VERIFIED] Portable paths, packaging, directory bootstrap
    ├── test_model_matrix.py         # [VERIFIED] Multi-model evaluation matrix & task runner tests
    ├── test_multi_turn_payload.py   # [VERIFIED] Context precedence and Turn 2 protocol compliance
    ├── test_outcome_verifier.py     # [VERIFIED] OutcomeVerifier predicate verification tests
    ├── test_parity_runtime_guards.py # [VERIFIED] Orchestrator runtime parity & guard tests
    ├── test_remote_ollama_and_concurrency.py # [VERIFIED] Remote Ollama URL/timeout helpers & concurrency tests
    ├── test_shell_authorization.py  # [VERIFIED] Shell execution confirmation and fail-closed security
    ├── test_swarm_blackboard.py     # [VERIFIED] Multi-agent blackboard namespace isolation
    ├── test_tool_permission_parity.py # [VERIFIED] Native/fallback/registry/subagent permission parity tests
    ├── test_web_search.py           # [VERIFIED] Web search, extraction, SSRF, prompt injection tests
    ├── test_checkpointed_task_continuity.py # [VERIFIED] Durable checkpoints & resume safety gates
    ├── test_pending_tool_calls.py   # [VERIFIED] Pending proposal continuity & dependency gates
    ├── test_task_dependency_graphs.py # [VERIFIED] TaskGraph model, edges & observation updates
    ├── test_graph_parallel_execution.py # [VERIFIED] Bounded TaskGraph parallel scheduling & locks
    ├── test_plan_to_graph_compilation.py # [VERIFIED] PlanCompiler DAG compilation & replanning
    ├── test_verification_driven_recovery.py # [VERIFIED] Evidence-driven node recovery & reconciliation
    ├── test_unified_execution_policy.py # [VERIFIED] Policy risk classification & confirmation binding
    ├── test_execution_policy_management.py # [VERIFIED] Policy show/explain/history CLI & explainability
    ├── test_execution_lifecycle_diagnostics.py # [VERIFIED] Read-only end-to-end execution diagnostics
    ├── test_execution_observability.py # [VERIFIED] Monotonic timings & unmeasured telemetry separation
    ├── test_configuration_diagnostics.py # [VERIFIED] Config provenance, unknown keys & validation CLI
    ├── test_model_compatibility_diagnostics.py # [VERIFIED] Offline/probed model & provider checks
    └── test_execution_failure_boundaries.py # [VERIFIED] Cancel, timeout, confirmation & DB error boundaries
```

---

## 3. Empirical Confidence Rating Standards

All technical statements across these documents adhere to explicit confidence classifications:

- `[VERIFIED]`: Directly proven by source code inspection, active configuration, or automated test execution in the active environment.
- `[PARTIALLY VERIFIED]`: Supported by source code structure, but requires live hardware, active desktop sessions, or external daemons not currently running.
- `[INFERRED]`: Plausible architectural intent deduced from naming, design patterns, or partial references.
- `[UNKNOWN]`: Unverified or conflicting information in the current repository.
