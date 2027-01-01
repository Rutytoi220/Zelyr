# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [1.5.1] - 2026-12-17

### Added
- **1B / Edge Runtime Profile (`zelyr.engine.edge_profile`, `[edge]` config)**: Automatic detection for `<= 2.2B` and completion-only models (`3072` `num_ctx`, Top-3 intent-routed tools, `< 1,100`-char micro system prompt with `/no_think`, `600`-char observation compaction, history turn capping, edge-safe decoding options, `/status` edge telemetry, and loopback/live `zelyr run` E2E coverage).
- **Multi-Dialect Protocol & Tag Adapter (`zelyr.llm.protocol_tags`, `zelyr.llm.thinking_parser`)**: Unified streaming-safe thinking, control-token, and multi-dialect tool-call extraction across Qwen3/Coder XML, Gemma 4, Mistral `[TOOL_CALLS]`, DeepSeek V3/DSML, OpenAI Harmony, Liquid Pythonic calls, and direct `<shell>` / `<web_search>` tags with code-fence isolation and custom tag/alias config support.
- **Declarative `[tui]` Customization & Kitty TUI Polish (`TuiConfig`, `/settings`)**: Zero-config defaults with `config.toml` and live `/settings` overrides (`spinner`, `accent`, `prompt`, `thinking_default`, `composer_max_height`), `get_cwidth == wcwidth` glyph drift protection, full-height Braille spinner frames, 1-row auto-growing multi-line composer with `Shift+Enter` / `Ctrl+Enter` / CSI-u `Ctrl+<key>` support inside the alternate screen, word-wrapped thought blocks with persistent `│` rail, hanging indents on multi-line user turns, and `/resume` picker/replay fixes.

### Fixed
- **CI Reliability Hardening**: Added `concurrency` cancellation, explicit job/step timeouts, and `ZELYR_DISABLE_NOTIFY=1` in `.github/workflows/ci.yml`; fixed `CognitiveLexer` test reference, `SYSTEM_BUS` cross-loop teardown in `zelyr/cli/tui.py`, and deterministic `Shift+Enter` pipe-input test isolation.

## [1.5.0] - 2026-12-12

### Added
- **Workflow Engine & Templates (`zelyr flow`)**: Declarative `tool` / `branch` / `llm` / `notify` / `trajectory` pipelines with manual, schedule, file-change, and webhook triggers; per-node `retries`, `retry_delay_ms`, and `on_error` recovery branches; plain-English `flow generate`; four built-in starter templates with idempotent `flow install-template`; cycle-safe Unicode and Mermaid topology rendering via `flow graph`; and loopback `flow serve-webhooks`.
- **Durable Goals, Approvals & Briefings**: durably persisted milestone goals (`zelyr goal`), a `pending_approvals.json` queue for headless/remote confirmation-required calls with `/approve` and `/deny` execution through `ExecutionPolicyEngine`, and workstation briefings aggregating goals, approvals, routines, heartbeat, and git state.
- **Workstation Identity & Health**: `zelyr init` bootstraps owner-only `SOUL.md`, `HEARTBEAT.md`, and starter workflows; `zelyr soul` and `zelyr heartbeat` inspect identity and health checks.
- **Remote Channel Federation**: Shared policy-gated routing for Telegram, Discord, Stoat, WhatsApp, and the HTTP gateway, including `zelyr gateway pair`, channel setup commands, and mock-transport-safe notification delivery.
- **Coding & Autonomy Tools**: Compact AST `repo_map`, bounded `search_codebase`, surgical `edit_file` with checkpoint/undo, `run_tests` with compact summaries and a bounded self-repair loop (`zelyr fix`), policy-gated explicit-file `git_workspace`, read-only `parallel_subagents`, and durable `manage_goal`.
- **Intent-Aware Tool Manifest & MCP Federation**: Deterministic per-turn tool narrowing by coding/automation/web-desktop intent while preserving full dispatch; the MCP server gateway advertises and dispatches the new autonomy/coding tools under registry authorization and execution policy.
- **Doctor Autonomy Readiness**: `zelyr doctor --json` now reports a secret-free `autonomy` block (SOUL/HEARTBEAT presence, workflow/goal/approval/checkpoint counts, and configured remote channels) while preserving existing keys. `zelyr doctor` stays on the Python diagnostics surface so live agent state is accurate.
- **Desktop Autonomy Panel**: The PySide6 HUD gained an **Autonomy & Ops** panel for briefings, workflow runs, goal stepping, and approval approve/deny actions without blocking the Qt thread.
- **TUI/REPL Continuity & Slash Commands**: `--continue` / `--resume` session continuity plus `/context`, `/usage`, `/distill`, `/flow`, `/goal`, `/fix`, `/init`, and `/briefing`.
- **Regression & Integration Coverage**: Deterministic offline test suites for workflows, goals, approvals, checkpoints, coding tools, remote channels, GUI panels, MCP round-trips, CLI performance/lazy imports, and a cross-module autonomy integration audit.

### Fixed
- **Browser Bridge Coroutine Cleanup**: `BrowserExtensionBridge.stop_server()` now closes only on the owning live event loop, drops servers owned by a closed loop, and schedules cross-loop shutdown safely instead of leaking an unawaited `Server._close` coroutine.
- **Legacy Routine Fast-Path Parity**: `routine list`, `history`, `pause`, `resume`, and `remove` defer to the Python implementation when a legacy `routines.db` exists, so `routine add --target` entries remain visible and manageable.
- **Private Memory Writes**: `MEMORY.md` creation and updates now use the atomic `0o600` writer instead of umask-dependent `0o644` writes.
- **Faster CLI Help**: `zelyr --help` skips unnecessary Rich initialization and config-directory provisioning, restoring cold-start latency below the 100 ms local budget.

## [1.4.1] - 2026-11-19

Patch release fixing PyPI package metadata so `zelyr-core` passes PyPI Core Metadata validation. The `v1.4.0` tag was pushed but that version was never published to PyPI (or as a GitHub Release) because PyPI rejected its distribution metadata.

### Fixed
- **PyPI Author Metadata (`pyproject.toml`)**: Removed the reserved `.local` author email (`admin@zelyr.local`) that PyPI rejected with HTTP 400 during `v1.4.0` publication, retaining `Zelyr Contributors` as the package author.
- **Linux Package Metadata (`zelyr/build/build_linux.py`)**: Removed personal email contact information from generated nFPM `.deb`/`.rpm` package metadata, setting `maintainer: Zelyr Contributors`.
- **Distribution Metadata Regression Coverage (`tests/test_release_workflows.py`, `tests/test_build_identity.py`)**: Added validation rejecting reserved and special-use email domains (`.local`, `.invalid`, `.test`, `.localhost`, `.example`) and personal contact leaks in generated package metadata.

## [1.4.0] - 2026-11-17

Release v1.4.0 of Zelyr, delivering runtime parity across local and remote Ollama deployments, grounded environment capability manifests, authoritative tool permission parity and custom executor isolation, multi-criterion outcome verification hardening, turn execution ledgers with observation framing, and the distributed evaluation matrix harness.

### Added
- **Remote Ollama Configuration & Timeout Helpers (`zelyr.config`)**:
  - Added `validate_ollama_base_url`, `get_effective_ollama_base_url`, `get_effective_keep_alive`, and `get_effective_read_timeout` with environment variable overrides (`ZELYR_OLLAMA_BASE_URL`, `ZELYR_OLLAMA_KEEP_ALIVE`, `ZELYR_OLLAMA_READ_TIMEOUT`) and CLI `--base-url` support.
- **Runtime Environment Introspection & Capability Manifest (`zelyr.engine.environment`, `zelyr.core.instructions`)**:
  - Implemented `RuntimeEnvironmentManifest` distinguishing local vs. remote inference endpoints, registered vs. available vs. caller-authorized tools, and headless/Wayland desktop state without leaking credentials into prompts.
- **Schema Normalization & Registry Validation (`zelyr.engine.normalizer`, `zelyr.tool_registry`)**:
  - Unified unambiguous argument coercion (`SafeArgumentNormalizer`) and schema validation (`validate_arguments`) while preserving whitespace-sensitive payload fields.
- **Execution Ledger, Observation Framing & Goal-Aware Replanning (`zelyr.engine.execution_ledger`, `zelyr.engine.observation_framing`)**:
  - Added `TurnExecutionLedger` tracking action lifecycles (`PROPOSED`, `VALIDATED`, `DISPATCHED`, `SUCCEEDED`, `FAILED`, `REJECTED`), pending multi-tool proposal reconciliation, prohibition and repetition guards, and structured `ObservationFramingEngine` envelopes.
- **Evaluation Matrix & Distributed Worker Harness (`zelyr.eval.matrix`, `zelyr.eval.distributed`, `zelyr.eval.distributed_worker`)**:
  - Added reproducible multi-model evaluation matrix runner, local worker subprocess (`zelyr.eval.distributed_worker`) spawned by `DistributedEvalRunner` on the coordinator host that sends HTTP inference requests to configured Ollama endpoints (`worker.endpoint`) with fail-closed endpoint validation while executing tools and workspace verification locally, and structured Markdown/JSON reporting.
- **Authoritative Tool Permission Boundary & Custom Executor Isolation (`zelyr.tool_registry`, `zelyr.agents.native_orchestrator`)**:
  - Added `authorize_and_validate_tool_call`, `canonicalize_tool_invocation`, `resolve_tool_ring`, `TaskLocalToolScope`, and `bind_task_local_executor` enforcing `allowed_tools`, fail-closed `caller_ring` checks, canonical alias rewriting prior to authorization, and strict isolation between task-local test executors and production tool registries.

## [1.3.0] - 2026-11-06

Production release v1.3.0 of Zelyr, delivering end-to-end autonomous systems integration: deterministic outcome verification, closed-loop error classification and recovery, direct Hyprland Wayland IPC and standalone Chrome DevTools Protocol (CDP) browser automation, token-budgeted proactive FTS5 memory hydration, hardened runtime tool crafting and hotloading, background routine actuators, and grounded multi-step developer self-repair workflows.

### Added
- **Deterministic State Outcome Verifier (`verify_outcome`)**:
  - Implemented `OutcomeVerifier` in `zelyr.engine.verifier` and canonical `VerifyOutcomeTool` in `zelyr.tools.verify_outcome`.
  - Supports deterministic verification across 7 operational predicates: file existence, literal/regex content matching, SHA256 checksums, JSON schema key validation, process lifecycle states, TCP port binding, and command output evaluation.
  - Added CLI verification mode: `zelyr run --verify "<goal>"` with exit code 0 on verified success, exit code 2 on verification failure.
- **Closed-Loop Error Classification & Recovery (`ErrorClassifier`)**:
  - Built unified error taxonomy in `zelyr.engine.error_classifier` categorizing runtime errors into `command_not_found`, `permission_denied`, `timeout`, `path_not_found`, `port_in_use`, `schema_mismatch`, `syntax_error`, and unrecoverable hardware/display limits.
  - Injected actionable recovery hints into orchestrator ReAct feedback loops with anti-consultant gates to prevent premature surrender.
- **Direct Hyprland UNIX Domain Socket IPC Actuator (`manage_desktop_window`)**:
  - Standalone asynchronous `HyprlandIPCClient` communicating directly over `$XDG_RUNTIME_DIR/hypr/$HYPRLAND_INSTANCE_SIGNATURE/.socket.sock` with graceful degradation in non-Wayland/headless environments.
  - Deterministic post-dispatch state verification inspecting active window addresses, workspace IDs, and focus changes.
- **Standalone Chrome DevTools Protocol (CDP) Browser Engine (`interact_with_browser`)**:
  - Direct WebSocket client (`CDPBrowserClient`) automating Chromium instances over remote debugging ports with zero unpacked extension requirements.
  - Interactive accessibility DOM extraction generating indexed semantic element trees with tab switching, navigation, and input execution.
- **Proactive FTS5 Memory Retrieval & Actuator (`manage_memory`)**:
  - Token-budgeted composite retrieval engine (`MemoryHydrator`) with BM25 SQLite FTS5 search, recency decay, and access frequency ranking adhering to strict <=350 token injection ceilings.
  - Canonical `manage_memory` tool supporting `store`, `retrieve`, `search`, and `delete` actions.
- **Hardened Autonomous Tool Crafter Pipeline (`craft_tool`)**:
  - Static Ring-0 AST analyzer (`validator.py`) strictly rejecting reflection escapes (`__subclasses__`, `__globals__`, `__code__`), unsafe imports, and privilege escalation.
  - Dynamic companion test execution inside sterile POSIX sandboxes (`SandboxedPluginRunner`) with atomic userland promotion to `tools.d/` and session hotloading into `ToolRegistry`.
- **Autonomous Routine Actuator (`manage_routine`)**:
  - Canonical tool managing cron and interval schedules, routine lifecycles, and asynchronous temporal task execution supervised by `RoutineEngine`.
- **Grounded Multi-Step Developer Workflows**:
  - Comprehensive integration test battery (`tests/workflows/test_developer_workflows.py`) validating autonomous merge conflict resolution, test failure diagnostics with self-repair, and atomic patch rollback in `ManageWorkspaceFileTool`.
- **Centralized SQLite Connection Hygiene**:
  - Centralized connection factory in `zelyr.db.connection` enforcing WAL mode, busy timeouts, foreign key checks, and eliminating root repository database leaks.

## [1.2.0-rc.1] - 2026-10-29

Release Candidate 1 for Zelyr v1.2.0, establishing production-grade Model Context Protocol (MCP) server federation, autonomous background routine scheduling, interactive streaming terminal chat with durable SQLite session persistence, adaptive context window budgeting and historical tool compaction, hierarchical multi-agent subagent delegation with transactional blackboard rollback, autonomous runtime tool crafting with AST and sandbox gatekeepers, and the full 30-task Level 5 evaluation benchmark suite.

### Architecture Pillars & Landmark Capabilities

- **Outbound MCP Server Gateway (`zelyr mcp serve`)**:
  - Exposes Zelyr's native tool registry and read-only memory resources (`zelyr://memory/active`, `zelyr://memory/recent`, `zelyr://memory/category/{category}`) via Model Context Protocol standard over stdio with strict stdout purity and HTTP/SSE transports.
- **Autonomous Routine Scheduling & Daemon Persistence (`zelyr routine`)**:
  - Built SQLite WAL-backed `RoutineEngine` supporting cron expressions and interval schedules with execution timeout isolation, concurrency guards, and execution history tracking.
- **Interactive Streaming REPL & Multi-Turn Chat Sessions (`zelyr chat` / `zelyr repl`)**:
  - Full-featured interactive terminal chat interface connected to `NativeOrchestrator` with live token streaming, thought-trace collapsible blocks, durable SQLite session persistence (`SessionManager`), turn interruption safety, and inline slash commands (`/tools`, `/memory`, `/routine`, `/session`).
- **Adaptive Context Window Budgeting & Historical Tool Compaction**:
  - Hierarchical context management in `ContextBudgetEngine` with Model Context Catalog (`MODEL_CONTEXT_CATALOG`), two-stage compaction condensing historical tool results (>250 tokens) older than 2 turns, sliding-window turn pruning with semantic digest anchors, and inviolate system/user prompt preservation.
- **Hierarchical Multi-Agent Subagent Delegation (`delegate_subtask`)**:
  - First-class subagent delegation dispatching specialized worker profiles (`coder`, `tester`, `researcher`, `reviewer`, `general`) into isolated context bubbles, coordinating via transactional `SwarmBlackboard` with point-in-time rollback upon failure and capability ring inheritance.
- **Autonomous Tool Crafting & Runtime Skill Compilation (`craft_tool`)**:
  - On-demand tool synthesis with two-phase gatekeeper: static Ring-0 AST validation and dynamic `SandboxedPluginRunner` companion test execution under POSIX memory ceilings (512MB) and bounded timeouts, hot-loading newly synthesized tools into `ToolRegistry`.
- **Level 5 Autonomous Evaluation Benchmark Suite (30 Tasks)**:
  - Expanded deterministic offline evaluation harness (`zelyr/eval/`) from 24 to 30 tasks with Level 5: federation, routines, context budgeting, swarm delegation, tool crafting, and session continuity (100% pass rate in ~1.40s).

### Distribution Artifacts

| Artifact Name | Platform / Type | SHA256 Checksum | Size |
| :--- | :--- | :--- | :--- |
| `zelyr_core-1.2.0rc1-py3-none-any.whl` | Python Wheel (`any`) | `353ba1c1a2fb770b576b313deece1281548bc76fddd11797a22f71e10dd5f7fb` | 2.14 MiB (2,248,495 bytes) |
| `zelyr_core-1.2.0rc1.tar.gz` | Source Distribution (`sdist`) | `5aea17bb5d080be597ac4b729e54034a37163ec97da936b810f4601e7e2d6084` | 2.00 MiB (2,093,715 bytes) |

### Added
- **Level 5 Autonomous Federation, Tool Synthesis & Multi-Agent Swarm Evaluation Benchmark**:
  - Expanded Zelyr's deterministic offline evaluation harness (`zelyr/eval/`) from 24 tasks (Levels 1–4) to 30 tasks with Level 5:
    - `task_mcp_server_gateway_federation`: Handshake negotiation, tool discovery, tool invocation, and memory resource query via Model Context Protocol gateway.
    - `task_autonomous_routine_lifecycle`: Autonomous background routine scheduling, interval evaluation, execution triggering, and SQLite history persistence.
    - `task_adaptive_context_budget_compaction`: Adaptive context window budgeting and historical tool compaction under pressure while preserving inviolate anchors.
    - `task_hierarchical_subagent_delegation`: Multi-agent delegation via `SubagentDelegationTool` and `SwarmBlackboard` with context bubble isolation.
    - `task_autonomous_tool_crafting_and_hotload`: Autonomous tool crafting via `craft_tool`: AST security gate, `SandboxedPluginRunner` test gate, dynamic registry hotload, and invocation.
    - `task_multi_turn_session_continuity`: Multi-turn chat session persistence via `SessionManager`: durable SQLite storage, tool-call tracking, and restart continuity.
  - Added `LEVEL_5 = "level_5"` to `EvalLevel` enum in `zelyr.eval.types`.
  - Updated CLI runner in `zelyr.eval.cli` to support `--level 5`, task listing, and filtering.
  - Updated scorecard generator and markdown renderer in `zelyr.eval.scorecard` with Level 5 tier categorization.
  - Authored dedicated unit test suite in `tests/test_eval_level5.py` (11/11 passed).
- **Autonomous Tool Crafting & Runtime Skill Compilation (`craft_tool`)**:
  - Implemented `ToolCrafterEngine`, `DynamicSynthesizedTool`, and `ToolCrafterTool` in `zelyr.engine.tool_crafter` and unified `craft_tool` in `zelyr.tools.tool_crafter`.
  - Added two-phase gatekeeper architecture:
    - **Static Gate**: Ring-0 AST analysis enforcing strict prohibition of dangerous module imports (`os`, `subprocess`, `sys`, `shutil`, `ctypes`, `socket`, `importlib`), reflection escapes (`__subclasses__`, `__globals__`, `__code__`, `__class__`), and Ring 0 privilege escalation before dynamic execution.
    - **Dynamic Gate**: Companion test code and candidate logic execute inside an isolated child worker process via `SandboxedPluginRunner` under POSIX virtual memory ceilings (512 MB default) and bounded timeouts, containing crashes, assertions, and infinite loops.
  - Implemented `DynamicSynthesizedTool` conforming to `BaseTool` and `ZelyrTool` protocols, providing both synchronous and non-blocking asynchronous execution via process-isolated workers.
  - Added session hot-loading: newly crafted tools are dynamically registered into `ToolRegistry` and exposed via `get_tool_schemas()` for immediate discovery and invocation within the active session.
  - Supported ephemeral in-memory lifecycles (`persist=False`) as well as atomic disk persistence (`persist=True`) to `tools.d/` with synthesized `TOOL_SCHEMA` headers and automatic rollback containment.
  - Integrated `craft_tool` into `SWARM_TOOLS` in `ToolRegistry`, exposed to `CoderAgent` in `SUBAGENT_PROFILES`, and updated Tier 1 system prompt directives.
  - Added `get_tool_schemas()` alias on `ToolRegistry` and `validate_code` alias on `SecurityASTValidator` / `ASTValidator`.
  - Authored comprehensive test suite in `tests/test_tool_crafter.py` (18/18 passed).
- **Hierarchical Multi-Agent Subagent Delegation & Transactional Blackboard Coordination (`delegate_subtask`)**:
  - Implemented `SubagentDelegationTool` and `DelegatedSubagent` in `zelyr.agents.swarm.delegation` and facade `zelyr.tools.subagent_tool`.
  - Added specialized worker role profiles (`coder`, `tester`, `researcher`, `reviewer`, `general`) with curated allowed tool allocations, system prompt rails, and capability ring gating.
  - Implemented isolated context execution bubbles: subagents execute their own multi-turn ReAct loops in private message histories, preventing intermediate scratchpad traces, raw command outputs, or failed attempts from bloating the parent orchestrator's conversation window.
  - Enforced transactional blackboard integrity on `SwarmBlackboard`: wrapped subtask execution in point-in-time snapshot boundaries, committing artifacts on success and executing automatic rollback upon error, timeout, or failure with zero orphaned artifacts.
  - Implemented recursion depth ceiling (`max_depth = 2` by default) tracked via context variables, preventing runaway recursive agent trees.
  - Enforced execution timeouts (`asyncio.wait_for`, default 60s, max 300s) and capability ring invariance (subagents cannot escalate permissions beyond caller ring).
  - Registered `delegate_subtask` as a standard Tier 1 built-in tool in `ToolRegistry.BUILTIN_TOOLS`, `zelyr.core.plugins`, and hardened system directives.
- **Adaptive Context Window Budgeting & Historical Tool Compaction**:
  - Implemented `ContextBudgetEngine` (and facade `AdaptiveContextBudgeter`) in `zelyr.engine.budget_manager` and `zelyr.agents.context_budgeter`.
  - Added comprehensive Model Context Catalog (`MODEL_CONTEXT_CATALOG`) discovering effective token capacities across model families (Qwen, Llama, Mistral, DeepSeek, GPT-4o, Claude 3.5, Gemini) with safe configurable defaults.
  - Implemented Stage 1 Historical Tool Compaction: automatically detects verbose tool execution results (>250 tokens) older than recent interaction turns, condensing them into structured excerpts while strictly preserving tool status, output headers, and recent window context.
  - Implemented Stage 2 Sliding-Window Turn Pruning with Semantic Summarization: when token limits are reached, evicts oldest non-system turns, generating an ephemeral context anchor digest (`[Previous conversation summary: ...]`) placed immediately after the root system directives.
  - Enforced inviolate anchors: root system instructions and immediate user queries are guaranteed never to be pruned or truncated.
  - Added zero-overhead fast-path: conversations below 50% capacity return instantly with zero memory allocations or serialization overhead (<0.1ms).
  - Wired directly into `NativeOrchestrator` before dispatching prompt payloads to `UniversalLLMClient` and LiteLLM/Ollama streaming endpoints.
- **Interactive Streaming REPL & Persistent Multi-Turn Chat Sessions (`zelyr chat` / `zelyr repl`)**:
  - Implemented `SessionManager` in `zelyr.memory.sessions` providing thread-safe SQLite persistence for multi-turn conversations, tracking sessions, timestamps, model metadata, and turn-by-turn messages with tool call metadata.
  - Added CLI session discovery commands: `zelyr chat --list`, `zelyr chat --session <id>`, `zelyr chat --new`, and `zelyr chat --delete <id>`.
  - Built interactive inline streaming chat REPL (`zelyr.cli.repl.InlineRepl`) connected directly to `NativeOrchestrator`, with dynamic token streaming, collapsible thinking traces, and live tool execution telemetry.
  - Added inline slash commands: `/help`, `/tools` (built-in + dynamic tools), `/memory [query]` (FTS5 search), `/routine` (scheduled background routines), `/session` (active session telemetry and switching), `/clear` (context reset), and `/exit`.
  - Implemented graceful interruption handling: pressing `Ctrl+C` cancels an in-flight model or tool turn safely without terminating the REPL or corrupting conversational history.
  - Added structured provider and network error containment for graceful diagnostic reporting without unhandled raw tracebacks.
  - Preserved pure sub-100ms CLI startup latency invariance across `zelyr --version` and `zelyr --help`.
- **Autonomous Routine Scheduler & Proactive Daemon Execution**:
  - Implemented persistent SQLite-backed routine engine in `zelyr.core.routine` supporting both cron expressions (`0 8 * * *`, `*/15 * * * *`) and interval schedules (`300s`, `60s`).
  - Added clean routine data models (`Routine`, `RoutineRun`) and `RoutineDatabase` with WAL journaling, schema migrations, and full execution history tracking.
  - Implemented asynchronous execution supervisor with execution timeout containment, exception isolation, and concurrency guards preventing duplicate concurrent executions.
  - Re-implemented `BackgroundSchedulerService` in `zelyr.services.scheduler_service` wrapping `RoutineEngine`, eliminating the missing `apscheduler` dependency and restoring healthy daemon lifecycle readiness.
  - Integrated dynamic routine reloading and IPC synchronization into `zelyr.server.daemon`.
  - Added comprehensive CLI interface `zelyr routine` with subcommands `list`, `add`, `run`, `remove` (alias `delete`), and `history`, maintaining pure lazy-loading startup invariance (<100ms startup).
  - Authored isolated test battery in `tests/test_routine_scheduler.py` (16/16 passed).
- **Model Context Protocol (MCP) Server Gateway**:
  - Implemented `ZelyrMCPServerGateway` in `zelyr.mcp.server`, exposing Zelyr's native tool registry and read-only memory resources to external AI harnesses and agents.
  - Implemented full MCP protocol lifecycle support: `initialize` (with capability negotiation), `notifications/initialized`, `ping`, `tools/list`, `tools/call`, `resources/list`, and `resources/read`.
  - Added schema conversion mapping Zelyr `BaseTool` instances to MCP-compliant JSON Schemas with strict argument and required-field validation.
  - Enforced capability rings and tool authorization whitelisting within `tools/call` dispatch, preventing permission bypasses.
  - Exposed safe read-only memory resources (`zelyr://memory/active`, `zelyr://memory/recent`, `zelyr://memory/search?q={query}`, `zelyr://memory/category/{category}`, `zelyr://memory/{id}`) with strict scheme and path validation, preventing access to raw database files or credentials.
  - Added standard `MCPServer` alias and exported in `zelyr.mcp` and `zelyr.server.mcp_server`.
  - Supported stdio transport with guaranteed stdout purity (reconfiguring logging exclusively to stderr) and HTTP/SSE transport via Starlette ASGI mounting `/sse` and `/messages/`.
  - Added CLI interface `zelyr mcp serve` supporting `--transport stdio|http|sse`, `--host`, `--port`, `--allowed-tools`, `--caller-ring`, and `--no-memory`.
  - Authored comprehensive test suite in `tests/test_mcp_server_gateway.py` with 15 isolated integration and end-to-end tests verifying protocol negotiation, tool execution, sandboxed plugin crash containment, and side-effects.
- **Isolated Process Execution & Resource Sandboxing for Plugins**:
  - Implemented `SandboxedPluginRunner` in `zelyr.core.plugin_sandbox` executing plugin tools in dedicated, isolated child processes using IPC pipes.
  - Enforced POSIX virtual memory limits via `resource.setrlimit(RLIMIT_AS)` with a 512MB default RAM ceiling.
  - Added supervised crash containment intercepting abnormal exits (SIGSEGV, SIGABRT, non-zero exits) and returning structured `ToolResult` failure envelopes.
  - Implemented bounded execution timeouts with graceful SIGTERM escalation to SIGKILL, preventing rogue plugin hangs.
  - Integrated sandboxed runner into `zelyr.core.plugin_manager` and `zelyr.core.plugins.execute_tool`, preserving native built-in fast paths while sandboxing external dynamic plugins.
- **Remote Model Context Protocol (MCP) Server-Sent Events (SSE) Client Transport**:
  - Implemented asynchronous `MCPSSEClient` in `zelyr.mcp.sse_client` using `httpx.AsyncClient` with streaming response ingestion for remote tool federation.
  - Added protocol handshake and dynamic endpoint negotiation listening for initial SSE `endpoint` events to resolve HTTP POST target URLs.
  - Implemented robust request-response correlation over HTTP POST and incoming SSE `message` events using JSON-RPC 2.0 message IDs and `asyncio.Future`s.
  - Integrated resilient background read loop with exponential reconnection backoff (1s up to 15s max) and keepalive ping handling.
  - Implemented tool federation via `tools/list` schema extraction, prefix namespacing `mcp__<server_name>__<tool_name>`, and integration into `ToolRegistry`.
  - Added dynamic SSE configuration support in `MCPManager` (`transport: "sse"`, `url: ...`, `headers: ...`) and re-exported client in `zelyr.server.mcp_sse`.

### Changed

### Fixed

## [1.1.0] - 2026-10-29

General Availability (GA) official production release of Zelyr v1.1.0, delivering comprehensive execution security hardening, sub-100ms CLI startup latency, modular optional dependency boundaries, resilient atomic OTA updates, authenticated WebSocket IPC, Swarm consensus quorum resilience, REM sleep memory consolidation, and full 24/24 autonomous multi-turn evaluation benchmarks.

### Highlights & Architecture Pillars

- **Pillar 1: Sub-100ms CLI Startup & Non-Blocking Telemetry**
  - Implemented PEP 562 package-level lazy exports across `zelyr/__init__.py`, `axiom/__init__.py`, and `zelyr/main.py`, reducing root import module count from 4,322 to 77 and cutting cold-start latency from ~2.7s to ~67ms (32x faster).
  - Converted `zelyr status` to non-blocking kernel load sampling and a 20ms bounded socket probe (~83ms runtime).
  - Deferred `PluginManager` initialization and filesystem discovery in `zelyr tool list` behind `--all`/`--plugins` flags.
- **Pillar 2: Modular Dependency Boundaries & Structured Degradation**
  - Standardized `OptionalDependencyError`, zero-import `is_extra_available`, and `require_extra` helpers in `zelyr.utils.optional_deps` for robust degradation when optional extras are missing.
  - Decoupled optional extras (`gui`, `server`, `vision`, `audio`, `dev`) with actionable remediation instructions (`pip install 'zelyr-core[gui]'`).
  - Integrated structured `ToolResult` failure envelopment into `ToolRegistry` to safely report missing optional dependencies and prevent agent ReAct loops from crashing.
- **Pillar 3: Ring-0 AST Validation & Transport-Level SSRF Defense**
  - Integrated `SecurityASTValidator` inspecting dynamic Python code for dangerous AST nodes, forbidden imports (`os`, `subprocess`, `sys`), and dynamic code execution (`eval`, `exec`).
  - Added strict Ring-0 authorization enforcement in `ToolRegistry` preventing dynamic tools from claiming Ring 0 or mutating core tools.
  - Implemented transport-level SSRF defense with strict IP pinning, defeating DNS rebinding attacks and validating against loopback, private, link-local, multicast, and cloud metadata endpoints.
- **Pillar 4: Resilient Atomic OTA Updates & Daemon Worker Circuit Breaking**
  - Implemented atomic staging pipeline (`staging_<version>`) with SHA256 verification, pre-flight dry-run health checks, and automated directory rollback on failure.
  - Built `DaemonWorkerSupervisor` featuring exponential backoff (1s -> 30s) and a 5-crash circuit breaker to contain repeated process or task crashes.
  - Hardened daemon shutdown sequence with SIGTERM, bounded 5s wait, and SIGKILL escalation.
- **Pillar 5: Authenticated WebSocket IPC with Pydantic Contracts and Rate Limiting**
  - Enforced POSIX 0600 cryptographic token authentication (`daemon.token`) across WebSocket connections via bearer headers or query tokens.
  - Established strict JSON-RPC 2.0 Pydantic schema validation with standard error codes (-32700, -32600, -32601, -32029).
  - Implemented 1MB payload ceilings (`PayloadTooLargeError`, code 4409) and sliding window rate limiting (50 req/s).
- **Pillar 6: Swarm Quorum Hardening & Ephemeral Blackboard Rollback**
  - Hardened $\ge 2/3$ quorum evaluation against voter timeouts and exceptions with fail-safe diagnostic logging for split-decision ties.
  - Added automatic ephemeral Blackboard point-in-time snapshot rollback upon rejected proposals.
- **Pillar 7: REM Sleep Memory Compaction, Temporal Decay & FTS5 Concurrency**
  - Verified and hardened SQLite WAL concurrency under simultaneous read/write multi-agent operations.
  - Integrated exponential temporal decay scoring and semantic deduplication during sleep cycles.
  - Enforced FTS5 full-text index synchronization and consistency during memory pruning and archival.
- **Pillar 8: Autonomous Multi-Turn Benchmark Expansion (24/24 Tasks, Levels 1-4)**
  - Expanded benchmark evaluation suite from 18 to 24 deterministic offline tasks covering Levels 1 through 4.
  - Validated Level 4 self-repair, Swarm coordination, atomic state rollback, ETL pipelines, tool sandboxing, and memory decay with 100.0% pass rate in ~1.18s.

### Distribution Release Assets

| Artifact Name | Platform / Type | SHA256 Checksum | Size |
| :--- | :--- | :--- | :--- |
| `zelyr_core-1.1.0-py3-none-any.whl` | Python Wheel (`any`) | `adf27e0648d9d7d9ab1a99d93b88293d993ce14932812efd07e37871ffe5de33` | 2.1 MiB |
| `zelyr_core-1.1.0.tar.gz` | Source Distribution (`sdist`) | `cfc7ee71e5582dc3344a88738e728a94e4c8b362093abb2f0f9b528faedde5a6` | 2.0 MiB |

### Added
- **Deterministic Offline Evaluation Benchmarks:** Full 24/24 offline benchmark execution via deterministic ReAct mock queues for Levels 1, 2, 3, and 4.
- **Standardized Optional Dependency Boundary Guards:** Added `OptionalDependencyError`, zero-import `is_extra_available`, and `require_extra` helpers in `zelyr.utils.optional_deps` for robust degradation when optional extras are missing.
- **Structured Tool Failure Envelopment:** Integrated structured `ToolResult` failure envelopment into `ToolRegistry` to safely report missing optional dependencies and prevent agent ReAct loops from crashing.
- **Hardened Swarm Multi-Agent Consensus Quorum & Rollback:** Hardened $\ge 2/3$ quorum evaluation against voter timeouts and exceptions, added automatic ephemeral Blackboard point-in-time snapshot rollback upon rejected proposals, and implemented fail-safe diagnostic logging for split-decision ties.

### Performance
- **PEP 562 Lazy Module Exports:** Implemented PEP 562 package-level lazy exports across `zelyr/__init__.py`, `axiom/__init__.py`, and `zelyr/main.py`, reducing root import module count from 4,322 to 77 and cutting CLI cold-start latency from ~2.7s to <90ms (32x faster).
- **Non-Blocking Telemetry & Bounded Probing:** Converted `zelyr status` to non-blocking kernel load sampling and a 20ms bounded socket probe, cutting execution latency to ~83ms (~2.7x faster).
- **Deferred Plugin Discovery:** Deferred `PluginManager` initialization and filesystem discovery in `zelyr tool list` behind the `--all`/`--plugins` flag, reducing tool listing latency to ~133ms (~2.3x faster).

## [1.0.0] - 2026-10-28

Landmark official release of Zelyr, establishing a unified, secure, and resilient local-first autonomous AI agent ecosystem.

### Highlights & Architecture

- **Namespace Transition:** Full migration from legacy AXIOM to Zelyr across core modules, CLI entry points (`zelyr`), and standard system directories (`~/.config/zelyr`, `~/.local/share/zelyr`), complete with backward-compatibility runtime shims and entrypoint aliases.
- **Modular Dependencies:** Decoupling of heavy machine learning (`torch`, `transformers`) and browser automation (`playwright`) dependencies into optional extras (`[ml]`, `[browser]`), streamlining the base installation footprint.
- **Memory Subsystem:** High-performance SQLite WAL storage engine featuring FTS5 full-text search indexing, semantic deduplication, and automated background REM sleep memory compaction and fact promotion.
- **Security Perimeter:** Hardened defense-in-depth architecture featuring a Ring-0 AST validator for command and script inspection, strict SSRF input normalization and private IP containment, and protected core tool registries.
- **Swarm Triad:** Autonomous multi-agent consensus engine pairing Supervisor, Coder, and TestRunner agents with $\ge 2/3$ quorum voting, blackboard shared memory, and transactional state rollbacks.

### Published Distribution Artifacts

The official v1.0.0 release includes 7 multi-platform distribution assets attached to GitHub Release [v1.0.0](https://github.com/Rutytoi220/Zelyr/releases/tag/v1.0.0):

| Artifact Name | Platform / Type | SHA256 Checksum | Size |
| :--- | :--- | :--- | :--- |
| `zelyr_core-1.0.0-py3-none-any.whl` | Python Wheel (`any`) | `bf65138e9bf4c3b775ba0457771b29044bf0aee27e1ab0ffc1b9c38b168387a7` | 2.05 MiB |
| `zelyr_core-1.0.0.tar.gz` | Source Distribution (`sdist`) | `62273d608803d2c7aa8375eb12400c526808b8431bbb8e99948b6cc5a5d08a00` | 1.91 MiB |
| `zelyr_1.0.0_amd64.deb` | Debian / Ubuntu Package (`amd64`) | `fe45d4823fa5c7293b2410a59881911b36f512e0e941f0b7db7a815bf5dd5134` | 452.36 MiB |
| `zelyr-1.0.0-1.x86_64.rpm` | Fedora / RHEL Package (`x86_64`) | `0944b4f2d4b660fa21f57e74fed30095f7f307497ca7b7e3c35cfd404e878385` | 452.56 MiB |
| `Zelyr-v1.0.0-x86_64.AppImage` | Standalone Linux AppImage (`x86_64`) | `31cb89f9dddd4874bd516c4091ca0702bd94826e84072876c7bdfe88bc829a11` | 400.13 MiB |
| `zelyr_latest.dmg` | macOS Disk Image (`dmg`) | `46bea3ad2868ac3f5ae920e6cb4e81f4dda26a89b17062d724b86d849ab452ab` | 815.88 MiB |
| `Zelyr.exe` | Windows Standalone Executable (`x86_64`) | `c5a783b9df6afb48d31da83876208e14359d22043080491192bd6018ed99a892` | 48.52 MiB |

## [v11.3.0] - Production Hardening & CI/CD
This release hardens the build system, wires in OTA capabilities, and eliminates UI teardown aborts for a pristine out-of-the-box experience.

### Added
- **Declarative Theme Engine:** Dynamic JSON-based theme registry loaded effortlessly into PySide6 `QSS` layouts without hardcoded hex colors.
- **OTA Updater:** Implemented GitHub Release polling in `axiom/network/updater.py` to prompt users when a newer `AppImage` tag drops.
- **OOBE Wizard:** Full Out-Of-Box Experience (`axiom/gui/widgets/oobe_wizard.py`) providing a guided setup for Local LLMs on first boot.
- **Automated CI/CD:** GitHub Actions `release.yml` now runs headless PySide6 test suites (`QT_QPA_PLATFORM=offscreen`) and automatically builds/attaches the AppImage for tagged releases.

### Fixed
- **Headless PySide6 Test Architecture:** Resolved fatal C++ `SIGABRT` crashes on PyInstaller teardown by systematically yielding and `quit()`ing `QThread` instances within `AxiomHubDialog`.
- **AppImage Build Resilience:** Fortified `scripts/build_appimage.sh` with correct `usr/share/applications` AppDir directory structure and explicit `set -e` failure trapping.
- **Circuit Breakers:** `SystemHealthWatchdog` now survives nested permission errors silently rather than stalling the central EventBus.

[Unreleased]: https://github.com/Rutytoi220/Zelyr/compare/v1.5.1...HEAD
[1.5.1]: https://github.com/Rutytoi220/Zelyr/compare/v1.5.0...v1.5.1
[1.5.0]: https://github.com/Rutytoi220/Zelyr/compare/v1.4.1...v1.5.0
[1.4.1]: https://github.com/Rutytoi220/Zelyr/compare/v1.4.0...v1.4.1
[1.4.0]: https://github.com/Rutytoi220/Zelyr/compare/v1.2.0-rc1...v1.4.0
[1.3.0]: https://github.com/Rutytoi220/Zelyr/compare/v1.2.0-rc1...addcb1d
[1.2.0-rc.1]: https://github.com/Rutytoi220/Zelyr/releases/tag/v1.2.0-rc1
[1.1.0]: https://github.com/Rutytoi220/Zelyr/releases/tag/v1.1.0
[1.0.0]: https://github.com/Rutytoi220/Zelyr/releases/tag/v1.0.0
[v11.3.0]: https://github.com/Rutytoi220/Zelyr/releases/tag/v11.3.0
