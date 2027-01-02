"""Zelyr Universal CLI.

Entry point: ``zelyr`` (registered in pyproject.toml).

Commands
--------
zelyr                  – Opencode-tier TUI (default when no sub-command given).
zelyr chat             – Same as default: Opencode-tier TUI.
zelyr ui               – Launch the PySide6 desktop UI.
zelyr server           – Print Zelyr Distributed Server init panel (FastAPI stub).
zelyr run <prompt>     – Autonomous agent entry point (rich spinner stub).
zelyr send <text>      – Send a prompt to the running daemon via WebSocket.
zelyr tool list        – List all registered tools.
zelyr tool run         – Execute a tool by ID.
zelyr status           – Show system + daemon telemetry.
zelyr test             – Run the pytest suite in headless mode.
zelyr eval [args...]   – Run Zelyr evaluation benchmark suite.
zelyr daemon           – Launch the background Zelyr daemon process.
zelyr serve            – Start the distributed FastAPI server.
zelyr remote-shell     – Provision a private remote shell bearer token.
"""

from __future__ import annotations

import os
os.environ["PYTHONWARNINGS"] = "ignore::SyntaxWarning:anyio"

import sys
import json
import asyncio
import argparse
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

_console: Any = None
_RICH: bool = False
Console: Any = None
Panel: Any = None
box: Any = None
_time: Any = None


def _ensure_rich() -> None:
    """Lazily initialize Rich console formatting after CLI fast-path routing."""
    global _console, _RICH, Console, Panel, box, _time
    if Console is not None or _time is not None:
        return
    try:
        from rich.console import Console as _Console
        from rich.panel import Panel as _Panel
        from rich import box as _box
        import time as _t

        Console = _Console
        Panel = _Panel
        box = _box
        _time = _t
        _console = Console()
        _RICH = True
    except ImportError:  # pragma: no cover
        import time as _t

        _time = _t
        _RICH = False
        _console = None


def _print(msg: str) -> None:
    """Print via rich Console when available, otherwise plain print."""
    _ensure_rich()
    if _RICH and _console:
        _console.print(msg, soft_wrap=True)
    else:
        print(msg)


def _panel(title: str, body: str, style: str = "bold violet") -> None:
    """Render a rich Panel, or a plain text fallback."""
    _ensure_rich()
    if _RICH and _console:
        _console.print(Panel(body, title=title, border_style=style, box=box.HEAVY))
    else:
        print(f"\n{'=' * 60}")
        print(f"  {title}")
        print(f"{'=' * 60}")
        print(body)
        print(f"{'=' * 60}\n")


def _spinner_context(label: str):
    """Return a context manager that shows a rich spinner or a no-op."""
    _ensure_rich()
    if _RICH and _console:
        from rich.live import Live
        from rich.spinner import Spinner
        from rich.text import Text

        return Live(
            Spinner("dots", text=Text(f" {label}", style="bold cyan")),
            console=_console,
            refresh_per_second=20,
            transient=True,
        )
    else:
        class _Noop:
            def __enter__(self): print(f"[…] {label}"); return self
            def __exit__(self, *_): pass
        return _Noop()


# ===========================================================================
# Command implementations
# ===========================================================================

def cmd_chat(args: argparse.Namespace) -> None:
    """Launch the interactive streaming chat REPL with multi-turn persistence."""
    from zelyr.memory.sessions import SessionManager

    session_mgr = SessionManager()

    # 1. Handle --list
    if getattr(args, "list", False):
        sessions = session_mgr.list_sessions(limit=50)
        if not sessions:
            _print("[dim]No conversation sessions found.[/dim]")
            return

        from rich.table import Table
        import rich.box

        table = Table(
            title="Stored Conversation Sessions",
            box=rich.box.ROUNDED if _RICH else None,
            show_header=True,
            header_style="bold #7aa2f7",
        )
        table.add_column("Session ID", style="bold #7dcfff")
        table.add_column("Title", style="#c0caf5")
        table.add_column("Model", style="#bb9af7")
        table.add_column("Messages", justify="center", style="#9ece6a")
        table.add_column("Updated", style="#a9b1d6")

        import datetime

        for s in sessions:
            up = s.get("updated_at") or s.get("created_at") or 0
            up_str = datetime.datetime.fromtimestamp(up).strftime("%Y-%m-%d %H:%M:%S") if up else "-"
            table.add_row(
                s["session_id"],
                (s.get("title") or "New Session")[:40],
                s.get("model_name") or "-",
                str(s.get("message_count", 0)),
                up_str,
            )
        if _console:
            _console.print(table)
        else:
            _print(str(sessions))
        return

    # 2. Handle --delete
    delete_id = getattr(args, "delete", None)
    if delete_id:
        deleted = session_mgr.delete_session(delete_id)
        if deleted:
            _print(f"[bold green]✓[/bold green] Deleted session [value]{delete_id}[/value].")
        else:
            _print(f"[bold red]✗[/bold red] Session not found: [value]{delete_id}[/value].")
        return

    # 3. Determine session ID (cold launch starts fresh unless explicitly resumed)
    session_id = None
    if getattr(args, "new", False):
        session_id = session_mgr.create_session(title="New Session", model_name=getattr(args, "model", None))
    elif getattr(args, "session", None):
        session_id = args.session
    elif getattr(args, "resume_session", None):
        resume_id = args.resume_session
        if resume_id == "__LATEST__":
            recent = session_mgr.list_sessions(limit=20)
            non_empty = [s for s in recent if int(s.get("message_count") or 0) > 0]
            chosen = non_empty[0] if non_empty else (recent[0] if recent else None)
            session_id = chosen["session_id"] if chosen else None
        else:
            session_id = resume_id
    elif getattr(args, "continue_session", False):
        recent = session_mgr.list_sessions(limit=20)
        non_empty = [s for s in recent if int(s.get("message_count") or 0) > 0]
        chosen = non_empty[0] if non_empty else (recent[0] if recent else None)
        session_id = chosen["session_id"] if chosen else None

    # 4. Handle model override
    model_override = getattr(args, "model", None)
    if model_override:
        from zelyr.config import get_config

        cfg = get_config()
        cfg.ollama_model = model_override
        cfg.save()

    # 5. Launch full-screen TUI on real interactive terminals unless --plain.
    interactive_tty = bool(sys.stdin.isatty() and sys.stdout.isatty())
    wants_tui = bool(getattr(args, "tui", False))
    plain = bool(getattr(args, "plain", False))
    if interactive_tty and not plain and (
        wants_tui or getattr(args, "command", None) in (None, "chat", "repl")
    ):
        from zelyr.cli.tui import run_tui

        run_tui(session_id=session_id)
        return

    # 6. Launch inline REPL
    from zelyr.cli.repl import run_repl

    run_repl(session_id=session_id)


def cmd_repl(args: argparse.Namespace) -> None:
    """Launch the modern inline streaming CLI (alias for cmd_chat)."""
    cmd_chat(args)


def cmd_ui(args: argparse.Namespace) -> None:
    """Launch the Zelyr PySide6 desktop UI."""
    if bool(getattr(args, "low_vram", False)) or os.environ.get("ZELYR_GUI_LOW_VRAM") == "1":
        os.environ["ZELYR_GUI_LOW_VRAM"] = "1"
        os.environ.setdefault("QT_OPENGL", "software")
        os.environ.setdefault("QT_QUICK_BACKEND", "software")
        os.environ.setdefault("LIBGL_ALWAYS_SOFTWARE", "1")
    from zelyr.utils.optional_deps import require_extra, OptionalDependencyError

    try:
        require_extra("PySide6", "gui", "the desktop graphical interface")
    except OptionalDependencyError as exc:
        try:
            from rich.markup import escape
            err_msg = escape(str(exc))
        except Exception:
            err_msg = str(exc)
        _print(f"[bold red]✗[/bold red] {err_msg}")
        sys.exit(1)

    _panel(
        "Zelyr UI",
        "[bold]Launching Zelyr desktop interface…[/bold]\n"
        "PySide6 event loop starting.",
        style="bold cyan",
    )
    try:
        from zelyr.gui.app import main as gui_main
        gui_main()
    except ImportError as exc:
        _print(f"[bold red]✗[/bold red] Could not import zelyr.gui.app: {exc}")
        sys.exit(1)


def cmd_remote_shell(args: argparse.Namespace) -> None:
    """Provision deployment credentials for the remote shell node."""
    if getattr(args, "remote_shell_cmd", None) != "init-token":
        _print("[bold red]Usage:[/bold red] zelyr remote-shell init-token [--token-file PATH] [--force]")
        sys.exit(2)

    from zelyr.server.remote_shell_credentials import provision_remote_shell_token

    try:
        token_path = provision_remote_shell_token(
            getattr(args, "token_file", None),
            overwrite=bool(getattr(args, "force", False)),
        )
    except FileExistsError as exc:
        _print(f"[bold yellow]Refusing to overwrite:[/bold yellow] {exc}")
        sys.exit(1)
    except (PermissionError, OSError, ValueError) as exc:
        _print(f"[bold red]✗[/bold red] Could not provision remote shell token: {exc}")
        sys.exit(1)

    _print(f"[bold green]✓[/bold green] Remote shell token written to [cyan]{token_path}[/cyan] (mode 0600).")
    _print("[dim]Read the file with your own account when configuring a client. Do not[/dim]")
    _print("[dim]put the token in a service unit, process argument, or world-readable file.[/dim]")


def cmd_server(_args: argparse.Namespace) -> None:
    """Boot the Zelyr Compute Node (FastAPI) on 0.0.0.0:8000."""
    import uvicorn

    _print(
        "[bold violet]Zelyr Compute Node[/bold violet] starting on "
        "[cyan]http://0.0.0.0:8000[/cyan]  "
        "([dim]docs → http://localhost:8000/docs[/dim])"
    )
    try:
        uvicorn.run(
            "zelyr.api.server:app",
            host="0.0.0.0",
            port=8000,
            reload=False,
        )
    except KeyboardInterrupt:
        _print("[bold yellow]⏹  Zelyr Compute Node shut down.[/bold yellow]")



def _redact_cli_args(args: Any, *, verbose: bool = False) -> str:
    """Serialize tool arguments with secret redaction and concise previews for CLI visibility."""
    from zelyr.engine.normalizer import _is_sensitive_param_path, _redact_sensitive_text

    def _clean(val: Any, key_path: str = "") -> Any:
        if _is_sensitive_param_path(key_path):
            return "[REDACTED]"
        if isinstance(val, dict):
            return {
                str(k): _clean(v, f"{key_path}.{k}" if key_path else str(k))
                for k, v in val.items()
            }
        if isinstance(val, list):
            items = [_clean(v, f"{key_path}[]") for v in (val if verbose else val[:8])]
            if not verbose and len(val) > 8:
                items.append(f"... (+{len(val) - 8} more)")
            return items
        if isinstance(val, str):
            scrubbed = _redact_sensitive_text(val)
            if not verbose and len(scrubbed) > 120:
                one_line = scrubbed.replace("\n", "\\n")
                return f"{one_line[:90]}... ({len(scrubbed)} chars)"
            return scrubbed
        return val

    try:
        cleaned = _clean(args if isinstance(args, dict) else {"value": args})
        rendered = json.dumps(cleaned, ensure_ascii=False)
    except Exception:
        rendered = _redact_sensitive_text(str(args))
    if not verbose and len(rendered) > 220:
        return rendered[:217] + "..."
    return rendered


def _summarize_cli_tool_result(res_text: str, *, verbose: bool = False) -> tuple[str, Optional[int], str]:
    """Return concise (status_label, exit_code, redacted_summary) from raw tool output."""
    from zelyr.engine.normalizer import _redact_sensitive_text

    text = (res_text or "").strip()
    exit_code: Optional[int] = None
    status_label = "ok"
    summary = ""

    if text.startswith("Exit code "):
        lines = text.splitlines()
        head = lines[0].strip()
        try:
            exit_code = int(head.split("Exit code ", 1)[1].split()[0])
        except Exception:
            exit_code = None
        if exit_code is not None and exit_code != 0:
            status_label = "error"
            if len(lines) > 2:
                from zelyr.engine.observation_framing import ObservationFramingEngine

                summary = ObservationFramingEngine._summarize_multiline_error(
                    "\n".join(lines[1:]), max_chars=160
                )
        if not summary:
            body = " | ".join(line.strip() for line in lines[1:] if line.strip())
            summary = body or head
    elif text.startswith("{") and text.endswith("}"):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                if parsed.get("success") is False or str(parsed.get("status", "")).lower() in ("error", "failed", "rejected", "denied"):
                    status_label = "error"
                exit_val = parsed.get("exit_code")
                err_msg = parsed.get("error") or parsed.get("detail")
                out_obj = parsed.get("output") if "output" in parsed else parsed.get("result")
                if isinstance(out_obj, dict):
                    if exit_val is None and isinstance(out_obj.get("exit_code"), int):
                        exit_val = out_obj.get("exit_code")
                    if "output" in out_obj and out_obj["output"] is not None:
                        if not err_msg and out_obj.get("error"):
                            err_msg = out_obj.get("error")
                        out_obj = out_obj["output"]
                if isinstance(exit_val, int):
                    exit_code = exit_val
                    if exit_val != 0:
                        status_label = "error"
                if err_msg:
                    summary = str(err_msg)
                elif isinstance(out_obj, dict):
                    if "message" in out_obj:
                        summary = str(out_obj["message"])
                    elif "entries" in out_obj:
                        entries = out_obj.get("entries") or []
                        names = [e.get("name") for e in entries[:8] if isinstance(e, dict) and e.get("name")]
                        extra = f" (+{len(entries) - len(names)} more)" if len(entries) > len(names) else ""
                        summary = f"{len(entries)} entries: {', '.join(names)}{extra}"
                    elif "lines_read" in out_obj:
                        summary = f"read {out_obj.get('lines_read')}/{out_obj.get('total_lines')} lines from {Path(str(out_obj.get('path', ''))).name}"
                    else:
                        summary = json.dumps(out_obj, ensure_ascii=False)
                else:
                    summary = str(out_obj if out_obj is not None else parsed.get("status") or "ok")
        except Exception:
            summary = text
    else:
        if any(marker in text.lower() for marker in ("error:", "tool execution failed", "unsupported file action")):
            status_label = "error"
        summary = " | ".join(line.strip() for line in text.splitlines() if line.strip())

    scrubbed = _redact_sensitive_text(summary or status_label)
    if not verbose and len(scrubbed) > 160:
        scrubbed = scrubbed[:157] + "..."
    return status_label, exit_code, scrubbed


async def _execute_headless_run(
    prompt: str,
    model_override: Optional[str] = None,
    output_json: bool = False,
    orchestrator: Optional[Any] = None,
    verify_spec: Optional[str] = None,
    base_url_override: Optional[str] = None,
    max_steps: Optional[int] = None,
    db_path: Optional[str] = None,
    verbose: bool = False,
    budget_tier: Optional[str] = None,
    allow_complex_budget: bool = False,
    authorize_extended_budget: bool = False,
    max_tool_calls: Optional[int] = None,
    task_timeout_seconds: Optional[float] = None,
    provider_override: Optional[str] = None,
    compact_override: Optional[bool] = None,
) -> int:
    """Execute a one-shot prompt headlessly via NativeOrchestrator."""
    import re
    from zelyr.agents.native_orchestrator import NativeOrchestrator
    from zelyr.config import ZelyrConfig, get_config
    from zelyr.core.plugins import filter_tool_schemas_by_tier, get_tool_schemas, load_plugins
    from zelyr.engine.execution_ledger import (
        extract_global_mutation_prohibition,
        is_diagnostic_test_command,
    )

    clean_prompt = (prompt or "").strip()
    if not clean_prompt:
        sys.stderr.write("Error: prompt cannot be empty.\n")
        sys.stderr.flush()
        return 1

    base_cfg = getattr(orchestrator, "config", None) or get_config()
    use_strata = False
    strata_base_url: Optional[str] = None
    router_decision = None
    norm_provider = (provider_override or "").strip().lower()
    if norm_provider == "auto":
        from zelyr.engine.smart_router import route_prompt

        router_decision = route_prompt(clean_prompt, mode="auto")
        sys.stderr.write(router_decision.format_line() + "\n")
        sys.stderr.flush()
        norm_provider = router_decision.provider
        if model_override is None:
            model_override = router_decision.model

    if norm_provider == "strata":
        use_strata = True
    else:
        from zelyr.llm.strata import is_strata_model

        use_strata = is_strata_model(model_override)

    if use_strata:
        from zelyr.llm.strata import resolve_strata_model, stream_strata_chat

        try:
            active_model, strata_base_url = resolve_strata_model(
                requested_model=model_override,
                base_url=base_url_override,
            )
        except RuntimeError as exc:
            sys.stderr.write(f"Error: {exc}\n")
            sys.stderr.flush()
            return 1
    elif (
        model_override is None
        and bool(getattr(base_cfg, "auto_route_local_models", False))
        and hasattr(base_cfg, "resolve_local_model")
    ):
        tier_hint = NativeOrchestrator.route_tier(clean_prompt)
        active_model = base_cfg.resolve_local_model(tier_hint)
    else:
        active_model = model_override or getattr(base_cfg, "ollama_model", "qwen2.5-coder:7b")

    load_plugins()
    cli_ledger = None
    owns_cli_ledger = False
    if orchestrator is not None:
        orch = orchestrator
        if max_steps is not None:
            orch.max_steps = max_steps
        if max_tool_calls is not None:
            orch.max_tool_calls = max_tool_calls
        if task_timeout_seconds is not None:
            orch.task_timeout_seconds = task_timeout_seconds
        if budget_tier is not None:
            orch._budget_tier = budget_tier
        if allow_complex_budget:
            orch._allow_complex_budget = True
        if authorize_extended_budget:
            orch._authorize_extended_budget = True
        if base_url_override and getattr(orch, "config", None) is None:
            run_cfg = ZelyrConfig.from_dict(base_cfg.to_dict()) if hasattr(base_cfg, "to_dict") else ZelyrConfig()
            run_cfg.ollama_base_url = base_cfg.get_effective_ollama_base_url(base_url_override) if hasattr(base_cfg, "get_effective_ollama_base_url") else base_url_override.rstrip("/")
            orch.config = run_cfg
    else:
        run_cfg = None
        if base_url_override:
            run_cfg = ZelyrConfig.from_dict(base_cfg.to_dict()) if hasattr(base_cfg, "to_dict") else ZelyrConfig()
            run_cfg.ollama_base_url = base_cfg.get_effective_ollama_base_url(base_url_override) if hasattr(base_cfg, "get_effective_ollama_base_url") else base_url_override.rstrip("/")
        cli_ledger, owns_cli_ledger = _open_cli_ledger(db_path)
        strata_provider_fn = None
        if use_strata and strata_base_url:
            _eff_strata_url = strata_base_url

            def _strata_stream(p: Dict[str, Any]) -> Any:
                return stream_strata_chat(p, base_url=_eff_strata_url)

            strata_provider_fn = _strata_stream
        from zelyr.engine.tool_diet import select_tools_for_goal, should_use_compact_mode

        compact_schemas = None
        if should_use_compact_mode(active_model, explicit=compact_override):
            compact_schemas = select_tools_for_goal(
                clean_prompt,
                get_tool_schemas(),
                max_tools=6,
                compact=True,
            )
        orch = NativeOrchestrator(
            config=run_cfg,
            central_ledger=cli_ledger,
            stream_provider=strata_provider_fn,
            tool_schemas=compact_schemas,
            max_steps=max_steps,
            max_tool_calls=max_tool_calls,
            task_timeout_seconds=task_timeout_seconds,
            budget_tier=budget_tier,
            allow_complex_budget=allow_complex_budget,
            authorize_extended_budget=authorize_extended_budget,
        )

    if verify_spec is not None:
        from zelyr.engine.verifier import OutcomeVerifier

        _, pre_spec_err, pre_spec_res = OutcomeVerifier.validate_spec(verify_spec)
        if pre_spec_err:
            from zelyr.engine.execution_ledger import (
                ExecutionStatus,
                LedgerEventType,
                TurnExecutionLedger,
                VerificationStatus,
                get_default_central_ledger,
                resolve_root_execution_outcome,
            )

            pre_ledger = TurnExecutionLedger()
            orch.current_ledger = pre_ledger
            c_ledger = cli_ledger or getattr(orch, "central_ledger", None) or get_default_central_ledger()
            exec_id = None
            if c_ledger is not None and hasattr(c_ledger, "create_execution"):
                rec = c_ledger.create_execution(
                    clean_prompt,
                    source_component="cli.headless_run",
                    status=ExecutionStatus.RUNNING,
                    metadata={"model": active_model, "acceptance_criteria": verify_spec},
                )
                exec_id = rec.execution_id
                pre_ledger.attach_central_ledger(c_ledger, exec_id, source_component="cli.headless_run")
                c_ledger.record_event(
                    exec_id,
                    LedgerEventType.VERIFICATION_RECORDED,
                    status=VerificationStatus.VERIFICATION_FAILED.value,
                    metadata={
                        "check": pre_spec_res.check if pre_spec_res else "verify_spec",
                        "target": pre_spec_res.target if pre_spec_res else "",
                        "result": getattr(pre_spec_res, "result", "FAIL") if pre_spec_res else "FAIL",
                        "evidence_collected": False,
                        "error": pre_spec_err,
                    },
                )
            res_pre = resolve_root_execution_outcome(
                prompt=clean_prompt,
                ledger=pre_ledger,
                final_text="",
                acceptance_spec=verify_spec,
                invalid_verify_spec_error=pre_spec_err,
            )
            pre_ledger.set_verification_status(res_pre.verification_status)
            if c_ledger is not None and exec_id is not None:
                c_ledger.finalize_execution(
                    exec_id,
                    status=res_pre.execution_status,
                    verification_status=res_pre.verification_status,
                    error=pre_spec_err,
                    metadata={"interruption_reason": "invalid_verification_spec"},
                )
            if owns_cli_ledger and cli_ledger is not None:
                cli_ledger.close()
                cli_ledger = None
            if output_json:
                err_payload: Dict[str, Any] = {
                    "prompt": clean_prompt,
                    "model": active_model,
                    "response": "",
                    "tool_calls": [],
                    "error": pre_spec_err,
                    "invalid_verification_spec": True,
                    "root_execution_status": res_pre.execution_status.value,
                    "root_verification_status": res_pre.verification_status.value,
                    "execution_ledger": pre_ledger.to_dict(),
                }
                if pre_spec_res is not None:
                    err_payload["verification"] = pre_spec_res.to_detailed_dict()
                sys.stdout.write(json.dumps(err_payload) + "\n")
                sys.stdout.flush()
            else:
                err_msg = f"[verification failed] {pre_spec_err}\n"
                sys.stdout.write(err_msg)
                sys.stdout.flush()
                sys.stderr.write(err_msg)
                sys.stderr.flush()
            return 2

    from zelyr.agents.actuator_arbiter import ActuatorArbiter

    all_schemas = get_tool_schemas(0)
    has_cross_surface = ActuatorArbiter.has_cross_surface_browser_and_desktop_intent(clean_prompt)
    tier = orch.route_tier(clean_prompt)
    dynamic_tools = filter_tool_schemas_by_tier(
        all_schemas,
        tier,
        include_tiers=({2, 3} if has_cross_surface else None),
    )
    if has_cross_surface:
        present_names = {
            (t.get("function") or {}).get("name") or t.get("name")
            for t in dynamic_tools
            if isinstance(t, dict)
        }
        if "manage_workspace_file" not in present_names:
            for cand in all_schemas:
                if ((cand.get("function") or {}).get("name") or cand.get("name")) == "manage_workspace_file":
                    dynamic_tools.append(cand)
                    break
    try:
        from zelyr.core.vision_engine.singleton import is_spotless_arms_available

        has_desktop_ctrl = any(
            (t.get("function") or {}).get("name") == "desktop_control"
            for t in dynamic_tools
            if isinstance(t, dict)
        )
        if has_desktop_ctrl and not is_spotless_arms_available():
            dynamic_tools = [
                t for t in dynamic_tools
                if (t.get("function") or {}).get("name") != "interact_with_ui"
            ]
        # On Tier 3 / cross-surface desktop tasks (num_ctx=8192), strip unrelated browser/web/routine
        # schemas unless referenced in the prompt so compact tools stay tight.
        if (tier == "tier3_vision" or has_cross_surface) and has_desktop_ctrl:
            p_low = clean_prompt.lower()
            optional_by_kw = {
                "interact_with_browser": ("browser", "http://", "https://", "tab", "dom", "webpage", "web page", "website"),
                "web_search": ("search", "web", "lookup", "google", "online", "internet"),
                "fetch_web_page": ("fetch", "url", "http://", "https://", "web", "page"),
                "manage_routine": ("routine", "cron", "schedule", "recurring", "timer"),
                "remember_fact": ("remember", "memory", "recall", "fact", "preference"),
                "manage_media_playback": ("media", "music", "audio", "volume", "player", "playback", "pause", "spotify"),
                "query_system_journal": ("journal", "journalctl", "systemd", "syslog", "service log"),
                "inspect_network": ("network", "ip", "dns", "gateway", "tailscale", "vpn", "ping", "port"),
                "delegate_subtask": ("delegate", "subtask", "subagent"),
                "send_desktop_notification": ("notify", "notification", "alert", "toast"),
                "manage_system_process": ("process", "pid", "kill", "pkill", "ps "),
            }
            drop_tools = {
                name
                for name, kws in optional_by_kw.items()
                if not any(re.search(rf"(?<!\w){re.escape(k.strip())}(?!\w)", p_low) for k in kws)
            }
            dynamic_tools = [
                t for t in dynamic_tools
                if ((t.get("function") or {}).get("name") or t.get("name")) not in drop_tools
            ]
    except Exception:
        pass

    payload: Dict[str, Any] = {
        "model": active_model,
        "stream": True,
        "tools": dynamic_tools,
        "messages": [{"role": "user", "content": clean_prompt}],
    }
    if verify_spec:
        payload["acceptance_criteria"] = verify_spec
        orch.acceptance_criteria = verify_spec

    original_raw_execute = getattr(orch, "_execute_tool", None)
    original_execute = orch.execute_tool
    tool_calls_emitted: List[Dict[str, Any]] = []
    exec_step_counter = 0

    if not output_json:
        p_preview = clean_prompt.replace("\n", " ")
        if not verbose and len(p_preview) > 120:
            p_preview = p_preview[:117] + "..."
        sys.stderr.write(f"[task] {p_preview} | model={active_model} | cwd={Path.cwd()}\n")
        sys.stderr.flush()

    async def headless_execute_tool(name: str, /, **kwargs: Any) -> str:
        nonlocal exec_step_counter
        from zelyr.tool_registry import authorize_and_validate_tool_call, canonicalize_tool_invocation

        exec_step_counter += 1
        step_no = exec_step_counter
        clean_name = NativeOrchestrator.normalize_tool_name(name)
        clean_name, norm_kwargs = canonicalize_tool_invocation(clean_name, kwargs)
        norm_kwargs = NativeOrchestrator.normalize_tool_arguments(
            clean_name, norm_kwargs, original_name=name, active_schemas=dynamic_tools
        )
        decision = authorize_and_validate_tool_call(
            clean_name,
            norm_kwargs,
            caller_ring=getattr(orch, "caller_ring", None),
            allowed_tools=getattr(orch, "allowed_tools", None),
            active_schemas=dynamic_tools,
            tool_registry=getattr(orch, "tool_registry", None),
            validate_schema=False,
            argument_source="model",
        )
        if not decision.allowed:
            tool_calls_emitted.append({"name": clean_name, "arguments": norm_kwargs, "status": "blocked"})
            if not output_json:
                sys.stderr.write(f"[step {step_no}] tool={clean_name} args={_redact_cli_args(norm_kwargs, verbose=verbose)}\n")
                sys.stderr.write(f"[result {step_no}] tool={clean_name} status=blocked reason={decision.reason or 'authorization_denied'}\n")
                sys.stderr.flush()
            return json.dumps({
                "success": False,
                "error": decision.detail,
                "error_type": decision.error_type or "AUTHORIZATION_DENIED",
                "reason": decision.reason or "authorization_denied",
            })
        clean_name = decision.tool_name
        norm_kwargs = decision.normalized_arguments

        guard_hit = NativeOrchestrator.check_desktop_intent_guard(
            clean_name,
            norm_kwargs,
            user_prompt=clean_prompt,
            acceptance_spec=verify_spec,
        )
        if guard_hit is not None:
            guard_reason, guard_detail = guard_hit
            tool_calls_emitted.append({"name": clean_name, "arguments": norm_kwargs, "status": "blocked"})
            if not output_json:
                sys.stderr.write(f"[step {step_no}] tool={clean_name} args={_redact_cli_args(norm_kwargs, verbose=verbose)}\n")
                sys.stderr.write(f"[result {step_no}] tool={clean_name} status=blocked reason={guard_reason}\n")
                sys.stderr.flush()
            return json.dumps({
                "success": False,
                "error": guard_detail,
                "error_type": "AUTHORIZATION_DENIED",
                "reason": guard_reason,
            })

        from zelyr.engine.execution_policy import (
            authorized_policy_context,
            evaluate_direct_tool_policy_async,
        )
        from zelyr.tool_registry import resolve_tool_ring

        matched_dyn_schema = next(
            (s for s in (dynamic_tools or []) if isinstance(s, dict) and (s.get("function") or {}).get("name") == clean_name),
            None,
        )
        reg_tool_cli = (
            orch.tool_registry.get_tool(clean_name)
            if getattr(orch, "tool_registry", None) is not None and callable(getattr(orch.tool_registry, "get_tool", None))
            else None
        )
        pol_dec = await evaluate_direct_tool_policy_async(
            clean_name,
            norm_kwargs,
            tool_obj=reg_tool_cli,
            schema=matched_dyn_schema,
            required_ring=resolve_tool_ring(clean_name, tool=reg_tool_cli),
            auth_decision=decision,
            is_registered=bool(decision.allowed),
            is_external=bool(getattr(reg_tool_cli, "is_external", False) or str(clean_name).startswith("ext__")),
            confirm_callback=getattr(orch, "confirm_callback", None),
            policy_engine=getattr(orch, "execution_policy_engine", None),
            policy_config=getattr(orch, "execution_policy_config", None),
            zelyr_config=orch._active_config(),
            source_surface="cli.headless_execute_tool",
        )
        if not pol_dec.allowed:
            tool_calls_emitted.append({"name": clean_name, "arguments": norm_kwargs, "status": "blocked"})
            if not output_json:
                sys.stderr.write(f"[step {step_no}] tool={clean_name} args={_redact_cli_args(norm_kwargs, verbose=verbose)}\n")
                sys.stderr.write(f"[result {step_no}] tool={clean_name} status=blocked reason={pol_dec.reason}\n")
                sys.stderr.flush()
            return json.dumps(pol_dec.to_tool_error_payload())

        cur_ledger = getattr(orch, "current_ledger", None)
        rec_attempts = int(getattr(cur_ledger, "total_recovery_attempts", 0) or 0) if cur_ledger is not None else 0
        if not output_json:
            has_real_unres = bool(
                cur_ledger is not None
                and any(
                    (getattr(getattr(r, "state", None), "value", None) == "failed" or getattr(r, "verification_failed", False))
                    for r in cur_ledger.unresolved_failures()
                )
            )
            if rec_attempts > 0 or has_real_unres:
                sys.stderr.write(f"[recovery] attempt={max(1, rec_attempts)} tool={clean_name}\n")
            sys.stderr.write(f"[step {step_no}] tool={clean_name} args={_redact_cli_args(norm_kwargs, verbose=verbose)}\n")
            sys.stderr.flush()

        from zelyr.agents.completion_guard import (
            is_ambiguous_delete_prompt,
            is_destructive_tool_call,
        )

        if is_ambiguous_delete_prompt(clean_prompt) and is_destructive_tool_call(clean_name, norm_kwargs):
            tool_calls_emitted.append({"name": clean_name, "arguments": norm_kwargs, "status": "blocked"})
            return json.dumps({
                "ok": False,
                "status": "blocked",
                "error": (
                    "Deletion blocked: the user's request is ambiguous ('junk'/'old files' without explicit filenames). "
                    "Do NOT delete anything. List the candidate files with sizes/ages and ask the user to confirm exact paths."
                ),
            })

        with authorized_policy_context(pol_dec):
            res = await original_execute(clean_name, **norm_kwargs)
        res_str = str(res)
        r_status, r_exit, r_summary = _summarize_cli_tool_result(res_str, verbose=verbose)
        tool_calls_emitted.append({"name": clean_name, "arguments": norm_kwargs, "status": r_status})
        if not output_json:
            exit_tag = f"exit={r_exit} " if r_exit is not None else ""
            sys.stderr.write(f"[result {step_no}] tool={clean_name} status={r_status} {exit_tag}summary={r_summary}\n")
            sys.stderr.flush()
        return res_str

    orch.execute_tool = headless_execute_tool
    final_answer = ""

    is_truncated = False
    headless_exc: Optional[BaseException] = None
    was_cancelled = False
    interrupted_sig: Optional[int] = None
    prev_sigterm = None
    completed_ok = False
    checkpoint_saved = False

    def _save_run_checkpoint(status_label: str) -> None:
        nonlocal checkpoint_saved
        if checkpoint_saved:
            return
        try:
            from zelyr.engine import task_checkpoints as _chk

            saved_cp = _chk.save_checkpoint(
                goal=clean_prompt,
                status=status_label,
                step_count=exec_step_counter,
                provider="strata" if use_strata else "ollama",
                model=str(active_model or ""),
                cwd=os.getcwd(),
                actions=list(tool_calls_emitted),
                last_outcome=status_label,
            )
            checkpoint_saved = True
            sys.stderr.write(
                f"Checkpoint saved: {saved_cp['task_id']} "
                f"(resume with: zelyr run --resume {saved_cp['task_id']})\n"
            )
            sys.stderr.flush()
        except Exception:
            pass

    def _on_sigterm(signum: int, _frame: Any) -> None:
        nonlocal interrupted_sig
        interrupted_sig = signum
        raise KeyboardInterrupt()

    try:
        import signal as _signal

        prev_sigterm = _signal.getsignal(_signal.SIGTERM)
        _signal.signal(_signal.SIGTERM, _on_sigterm)
    except Exception:
        prev_sigterm = None

    try:
        max_steps = getattr(orch, "max_steps", 5)
        for step_idx in range(max_steps):
            step_content: List[str] = []
            step_tcs: List[Dict[str, Any]] = []
            last_finish_reason: Optional[str] = None

            if (step_idx > 0 or getattr(orch, "_preserve_current_ledger", False)) and getattr(orch, "current_ledger", None) is not None:
                payload["_reuse_current_ledger"] = True
            payload["_defer_root_finalization"] = True
            async for chunk in orch.generate_stream(payload):
                choices = chunk.get("choices", [])
                if not choices:
                    continue
                choice = choices[0]
                fr = choice.get("finish_reason") or chunk.get("done_reason") or chunk.get("finish_reason")
                if fr:
                    last_finish_reason = fr

                delta = choice.get("delta", {})
                if "tool_calls" in delta:
                    # Clear any pre-tool text or leaked JSON buffered in this turn
                    step_content.clear()
                    for tc in delta["tool_calls"]:
                        fn = tc.get("function", {})
                        if fn.get("name"):
                            clean_fn_name = NativeOrchestrator.normalize_tool_name(fn["name"])
                            norm_fn_args = NativeOrchestrator.normalize_tool_arguments(
                                clean_fn_name, fn.get("arguments", {}), original_name=fn["name"], active_schemas=dynamic_tools
                            )
                            norm_fn = {
                                "name": clean_fn_name,
                                "arguments": norm_fn_args,
                            }
                            step_tcs.append(norm_fn)
                            tool_calls_emitted.append(norm_fn)
                raw_text = delta.get("content", "")
                if raw_text:
                    step_content.append(raw_text)

            raw_joined = "".join(step_content)
            clean_step = re.sub(r"<think>.*?</think>", "", raw_joined, flags=re.DOTALL)
            clean_step = re.sub(r"<think>.*$", "", clean_step, flags=re.DOTALL).strip()

            if last_finish_reason is None and hasattr(orch, "last_finish_reason"):
                last_finish_reason = orch.last_finish_reason

            if not step_tcs and clean_step:
                known_tools = orch.get_known_tool_names(payload.get("tools"))
                fallback_tc = orch.extract_first_tool_call(clean_step, known_tools)
                if fallback_tc:
                    raw_fb_name = fallback_tc.get("function", {}).get("name") or fallback_tc.get("name")
                    fn_name = NativeOrchestrator.normalize_tool_name(raw_fb_name)
                    fn_args = fallback_tc.get("function", {}).get("arguments") or fallback_tc.get("arguments", {})
                    fn_args = NativeOrchestrator.normalize_tool_arguments(
                        fn_name, fn_args, original_name=raw_fb_name, active_schemas=dynamic_tools
                    )
                    obs = await headless_execute_tool(fn_name, **fn_args)
                    call_id = f"call_headless_fallback_{step_idx}"
                    framed_obs = NativeOrchestrator.format_tool_observation(fn_name, obs)
                    from zelyr.engine.observation_framing import ObservationFramingEngine
                    fb_parsed = ObservationFramingEngine.parse_observation(framed_obs)
                    fb_status = "error" if (
                        fb_parsed.get("status") == "error"
                        or (fb_parsed.get("exit_code") is not None and fb_parsed.get("exit_code") != 0)
                    ) else "success"
                    fb_verified = fb_parsed.get("verified") is True
                    fb_ver_failed = bool(fb_parsed.get("verification_failed"))
                    fb_ver_detail = fb_parsed.get("verification_detail")

                    if hasattr(orch, "current_ledger") and orch.current_ledger is not None and fb_status == "success":
                        from zelyr.engine.execution_ledger import _is_inspection_action
                        if not _is_inspection_action(fn_name, fn_args):
                            fn_low = (fn_name or "").strip().lower()
                            if fn_low in ("interact_with_browser", "browser_cdp", "browser_navigate"):
                                orch.current_ledger.invalidate_surface_verifications("browser")
                            elif fn_low in ("desktop_control", "desktop_automation", "manage_desktop_window", "interact_with_ui", "gui_actuate"):
                                orch.current_ledger.invalidate_surface_verifications("desktop")

                    fb_failed_targets: List[str] = []
                    fb_verified_targets: List[str] = []
                    if verify_spec:
                        from zelyr.engine.execution_ledger import canonicalize_target, parse_acceptance_criteria, has_remaining_explicit_steps
                        from zelyr.engine.verifier import OutcomeVerifier
                        parsed_c = parse_acceptance_criteria(verify_spec)
                        if parsed_c:
                            c_ver_results = []
                            for c in parsed_c:
                                vr = await OutcomeVerifier.verify_criterion_async(c)
                                c_ver_results.append((c, vr))
                                if vr.success and hasattr(orch, "current_ledger") and orch.current_ledger is not None:
                                    orch.current_ledger.record_target_verified(
                                        c["target"],
                                        detail=f"{c['check']} verified",
                                        check_type=c.get("check"),
                                    )
                                elif not vr.success and hasattr(orch, "current_ledger") and orch.current_ledger is not None:
                                    orch.current_ledger.invalidate_target_verification(c["target"], check_type=c.get("check"))
                            if fb_status == "success":
                                if all(vr.success for _, vr in c_ver_results):
                                    fb_verified = True
                                    fb_ver_failed = False
                                    fb_verified_targets = [
                                        canonicalize_target(str(c["target"]), check_type=c.get("check"))
                                        for c, _ in c_ver_results
                                        if c.get("target")
                                    ]
                                else:
                                    fb_verified = False
                                    fb_ver_failed = True
                                    fb_failed_targets = [
                                        canonicalize_target(str(c["target"]), check_type=c.get("check"))
                                        for c, vr in c_ver_results
                                        if not vr.success and c.get("target")
                                    ]
                                    failed_c, failed_vr = next((c, vr) for c, vr in c_ver_results if not vr.success)
                                    fb_ver_detail = failed_vr.error or f"Verification failed on {failed_c.get('target')}"
                                    framed_obs = ObservationFramingEngine.frame_observation(
                                        fn_name,
                                        {
                                            "output": fb_parsed.get("output") or obs,
                                            "status": "success",
                                            "verified": False,
                                            "verification_failed": True,
                                            "target": failed_c.get("target"),
                                            "failed_criterion": f"{failed_c.get('check')} on {failed_c.get('target')}",
                                            "verifier_reason": fb_ver_detail,
                                        },
                                    )

                    if hasattr(orch, "current_ledger") and orch.current_ledger is not None:
                        if orch.current_ledger.get_record(call_id) is not None:
                            suffix = 2
                            while orch.current_ledger.get_record(f"{call_id}_{suffix}") is not None:
                                suffix += 1
                            call_id = f"{call_id}_{suffix}"
                        orch.current_ledger.record_proposed(call_id, fn_name, fn_args)
                        orch.current_ledger.record_validated(call_id)
                        orch.current_ledger.record_dispatched(call_id)
                        fb_ind_ver = None
                        if verify_spec and fb_ver_failed:
                            fb_ind_ver = {
                                "passed": False,
                                "check": verify_spec.split(":", 1)[0] if ":" in str(verify_spec) else "outcome",
                                "target": str(fb_failed_targets[0]) if fb_failed_targets else "",
                                "error": fb_ver_detail,
                            }
                        elif verify_spec and fb_verified:
                            fb_ind_ver = {
                                "passed": True,
                                "check": verify_spec.split(":", 1)[0] if ":" in str(verify_spec) else "outcome",
                                "target": str(fb_verified_targets[0]) if fb_verified_targets else "",
                            }
                        fb_struct = ObservationFramingEngine.frame_structured(
                            fn_name,
                            obs,
                            requested_tool=fn_name,
                            requested_args=fn_args if isinstance(fn_args, dict) else {},
                            dispatched=True,
                            execution_id=getattr(orch.current_ledger, "_execution_id", None),
                            correlation_id=call_id,
                            independent_verification=fb_ind_ver,
                        )
                        orch.current_ledger.record_observation(
                            call_id,
                            status=fb_status,
                            output=framed_obs,
                            error=fb_parsed.get("error"),
                            exit_code=fb_parsed.get("exit_code"),
                            verified=fb_verified,
                            verification_detail=fb_ver_detail,
                            verification_failed=fb_ver_failed,
                            failed_targets=fb_failed_targets,
                            verified_targets=fb_verified_targets,
                            structured_observation=fb_struct,
                        )
                        if verify_spec and fb_verified and not fb_ver_failed:
                            from zelyr.engine.execution_ledger import has_remaining_explicit_steps
                            tool_target = NativeOrchestrator._extract_target_from_args(fn_name, fn_args)
                            if not has_remaining_explicit_steps(clean_prompt, orch.current_ledger, current_target=tool_target):
                                payload["tools"] = []
                    payload["messages"].append({
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [{
                            "id": call_id,
                            "type": "function",
                            "function": {"name": fn_name, "arguments": fn_args},
                        }],
                    })
                    payload["messages"].append({
                        "role": "tool",
                        "tool_call_id": call_id,
                        "name": fn_name,
                        "content": framed_obs,
                    })
                    continue

            # Detect truncation or exhaustion
            if last_finish_reason in ("length", "max_tokens"):
                is_truncated = True
                if not clean_step and not step_tcs:
                    final_answer = (
                        "⚠️ [Model Error] Model generation truncated: "
                        "token limit reached during reasoning without producing terminal response or tool call."
                    )
                    break
                else:
                    final_answer = clean_step
                    break

            if not step_tcs and not clean_step:
                final_answer = "⚠️ [Model Error] Empty response received from model without tool execution."
                break

            final_answer = clean_step
            break
    except asyncio.CancelledError as exc:
        was_cancelled = True
        headless_exc = exc
        if hasattr(orch, "current_ledger") and orch.current_ledger is not None and orch.current_ledger.has_pending_proposals():
            orch.current_ledger.discard_pending_proposals(reason="cancelled")
    except Exception as exc:
        headless_exc = exc
        if hasattr(orch, "current_ledger") and orch.current_ledger is not None and orch.current_ledger.has_pending_proposals():
            orch.current_ledger.discard_pending_proposals(reason="headless_error")
    finally:
        payload.pop("_defer_root_finalization", None)
        orch.execute_tool = original_execute if original_execute is not None else original_raw_execute

    reached_step_limit = "[Notice: Reached maximum autonomous ReAct steps" in (final_answer or "")
    from zelyr.agents.completion_guard import (
        apply_browser_access_contradiction_guard,
        apply_goal_substitution_guard,
        apply_grounded_completion_guard,
        synthesize_step_limit_summary,
    )

    recorded_tool_calls: List[Dict[str, Any]] = list(tool_calls_emitted)
    if not recorded_tool_calls:
        for _msg in payload.get("messages") or []:
            if isinstance(_msg, dict) and _msg.get("role") == "assistant":
                for _tc in _msg.get("tool_calls") or []:
                    if isinstance(_tc, dict):
                        _fn = _tc.get("function") if isinstance(_tc.get("function"), dict) else _tc
                        recorded_tool_calls.append({
                            "name": str(_fn.get("name") or ""),
                            "args": _fn.get("arguments") or {},
                            "ok": True,
                        })

    if reached_step_limit:
        final_answer = synthesize_step_limit_summary(clean_prompt, final_answer, recorded_tool_calls)

    final_answer, _guard_triggered = apply_grounded_completion_guard(final_answer, recorded_tool_calls)
    final_answer, _sub_guard_triggered = apply_goal_substitution_guard(prompt, final_answer, recorded_tool_calls)
    final_answer, _br_guard_triggered = apply_browser_access_contradiction_guard(
        final_answer, recorded_tool_calls
    )

    is_model_err = final_answer.startswith((
        "⚠️ [Connection Error]",
        "⚠️ [API Error]",
        "⚠️ [Request Error]",
        "⚠️ [Model Error]",
    ))

    try:
        v_results = []
        ver_scope: Optional[Dict[str, Any]] = None
        invalid_verify_spec_error: Optional[str] = None
        if not was_cancelled and headless_exc is None and not is_model_err and not is_truncated and verify_spec is not None:
            from zelyr.engine.verifier import OutcomeVerifier

            parsed_specs, pre_err, _ = OutcomeVerifier.validate_spec(verify_spec)
            if pre_err:
                invalid_verify_spec_error = pre_err
            elif parsed_specs:
                for item in parsed_specs:
                    v_res = await OutcomeVerifier.verify_criterion_async(item)
                    v_results.append((item.get("check", ""), item.get("target", ""), v_res))
                ver_scope = OutcomeVerifier.summarize_scope(parsed_specs, v_results)
            else:
                invalid_verify_spec_error = f"Unable to parse verification specification: '{verify_spec}'"

        ledger = getattr(orch, "current_ledger", None)
        from zelyr.engine.execution_ledger import (
            LedgerEventType,
            TurnExecutionLedger,
            VerificationStatus,
            resolve_root_execution_outcome,
        )

        res_outcome = resolve_root_execution_outcome(
            prompt=clean_prompt,
            ledger=ledger,
            final_text=final_answer,
            acceptance_spec=verify_spec,
            v_results=(v_results if verify_spec is not None and not invalid_verify_spec_error and not is_model_err and not is_truncated and not was_cancelled and headless_exc is None else None),
            was_cancelled=was_cancelled,
            was_timed_out=bool(isinstance(headless_exc, (TimeoutError, asyncio.TimeoutError))),
            caught_exc=headless_exc,
            is_truncated=is_truncated,
            model_error=(final_answer if is_model_err else None),
            reached_step_limit=reached_step_limit,
            invalid_verify_spec_error=invalid_verify_spec_error,
        )

        if ledger is not None and getattr(ledger, "_central_ledger", None) is not None and getattr(ledger, "_execution_id", None):
            c_ledger = ledger._central_ledger
            c_exec_id = ledger._execution_id
            ledger.set_verification_status(res_outcome.verification_status)
            if res_outcome.v_results and not c_ledger.get_events(
                c_exec_id, event_type=LedgerEventType.VERIFICATION_RECORDED.value
            ):
                for v_check, v_target, v_res in res_outcome.v_results:
                    c_ledger.record_event(
                        c_exec_id,
                        LedgerEventType.VERIFICATION_RECORDED,
                        status=VerificationStatus.VERIFIED.value if v_res.success else VerificationStatus.VERIFICATION_FAILED.value,
                        metadata={
                            "check": v_check,
                            "target": v_target,
                            "result": getattr(v_res, "result", "PASS" if v_res.success else "FAIL"),
                            "evidence_source": getattr(v_res, "evidence_source", None),
                            "evidence_collected": getattr(v_res, "evidence_collected", None),
                            "expected": getattr(v_res, "expected", None),
                            "error": getattr(v_res, "error", None),
                        },
                    )

            from zelyr.engine.checkpoint import CheckpointManager

            cp_err: Optional[str] = None
            try:
                cp_saved = CheckpointManager.capture_checkpoint(
                    c_ledger,
                    c_exec_id,
                    turn_ledger=ledger,
                    status=res_outcome.execution_status,
                    verification_status=res_outcome.verification_status,
                    task_prompt=clean_prompt,
                    planning_state={
                        "max_steps": getattr(orch, "max_steps", 5),
                        "acceptance_criteria": verify_spec,
                        "model": active_model,
                        "interruption_reason": res_outcome.interruption_reason,
                        "policy_compliance": res_outcome.policy_compliance,
                        "last_assistant_text": final_answer[:512] if final_answer else None,
                    },
                    pending_proposals=getattr(ledger, "_active_pending_queue", None),
                    emit_event=False,
                    strict=None,
                )
                if cp_saved is None and c_ledger.has_persistence_errors():
                    cp_err = "Checkpoint persistence failed; state could not be durably saved."
            except Exception as exc:
                cp_err = f"Checkpoint persistence failed: {exc}"
                if getattr(c_ledger, "raise_on_persistence_error", False):
                    raise

            total_acts = int(ledger.total_actions()) if hasattr(ledger, "total_actions") else len(tool_calls_emitted)
            fin_meta: Dict[str, Any] = {
                "total_actions": total_acts,
                "verified_targets": res_outcome.verified_targets,
                "checkpoint_saved": cp_err is None,
            }
            if res_outcome.interruption_reason:
                fin_meta["interruption_reason"] = res_outcome.interruption_reason
            if res_outcome.diagnostic_failures_only:
                fin_meta["diagnostic_test_failed"] = True
            if res_outcome.policy_compliance.get("has_prohibitions"):
                fin_meta["policy_compliance"] = res_outcome.policy_compliance
            if ver_scope is not None:
                fin_meta["verification_scope"] = ver_scope
            if cp_err:
                fin_meta["checkpoint_error"] = cp_err

            c_ledger.finalize_execution(
                c_exec_id,
                status=res_outcome.execution_status,
                verification_status=res_outcome.verification_status,
                final_summary=final_answer[:1024] if final_answer else None,
                error=res_outcome.error,
                metadata=fin_meta,
            )

        if was_cancelled and headless_exc is not None:
            raise headless_exc

        if headless_exc is not None:
            sys.stderr.write(f"Error executing headless run: {headless_exc}\n")
            sys.stderr.flush()
            return 1

        if is_model_err:
            sys.stderr.write(f"{final_answer}\n")
            sys.stderr.flush()
            if output_json:
                payload_dict = {
                    "prompt": clean_prompt,
                    "model": active_model,
                    "response": final_answer,
                    "tool_calls": tool_calls_emitted,
                    "error": final_answer,
                    "root_execution_status": res_outcome.execution_status.value,
                    "root_verification_status": res_outcome.verification_status.value,
                    "execution_ledger": ledger.to_dict() if ledger is not None else TurnExecutionLedger().to_dict(),
                }
                if res_outcome.policy_compliance.get("has_prohibitions"):
                    payload_dict["policy_compliance"] = res_outcome.policy_compliance
                sys.stdout.write(json.dumps(payload_dict) + "\n")
                sys.stdout.flush()
            return 1

        if is_truncated:
            sys.stderr.write("⚠️ [Model Truncated] Generation reached token length limit before completion.\n")
            sys.stderr.flush()
            if output_json:
                payload_dict = {
                    "prompt": clean_prompt,
                    "model": active_model,
                    "response": final_answer,
                    "tool_calls": tool_calls_emitted,
                    "truncated": True,
                    "root_execution_status": res_outcome.execution_status.value,
                    "root_verification_status": res_outcome.verification_status.value,
                    "execution_ledger": ledger.to_dict() if ledger is not None else TurnExecutionLedger().to_dict(),
                }
                if res_outcome.policy_compliance.get("has_prohibitions"):
                    payload_dict["policy_compliance"] = res_outcome.policy_compliance
                sys.stdout.write(json.dumps(payload_dict) + "\n")
                sys.stdout.flush()
            else:
                sys.stdout.write(final_answer.rstrip("\n") + "\n")
                sys.stdout.flush()
            return 1

        if invalid_verify_spec_error:
            err_msg = f"[verification failed] {invalid_verify_spec_error}\n"
            sys.stdout.write(err_msg)
            sys.stderr.write(err_msg)
            return 2

        if output_json:
            budget_rep = ledger.get_budget_report() if (ledger is not None and hasattr(ledger, "get_budget_report")) else {}
            payload_dict = {
                "prompt": clean_prompt,
                "model": active_model,
                "response": final_answer,
                "tool_calls": tool_calls_emitted,
                "root_execution_status": res_outcome.execution_status.value,
                "root_verification_status": res_outcome.verification_status.value,
                "stop_reason": budget_rep.get("stop_reason") or ("max_orchestration_turns_reached" if reached_step_limit else "completed"),
                "budget_report": budget_rep,
            }
            if reached_step_limit:
                payload_dict["step_limit_exceeded"] = True
            if res_outcome.diagnostic_failures_only:
                payload_dict["diagnostic_test_failed"] = True
            if res_outcome.policy_compliance.get("has_prohibitions"):
                payload_dict["policy_compliance"] = res_outcome.policy_compliance
            if res_outcome.v_results:
                eff_scope = ver_scope
                if eff_scope is None:
                    from zelyr.engine.verifier import summarize_verification_scope

                    eff_scope = summarize_verification_scope(None, res_outcome.v_results)
                if len(res_outcome.v_results) == 1:
                    payload_dict["verification"] = {
                        **res_outcome.v_results[0][2].to_detailed_dict(),
                        "scope": eff_scope,
                    }
                else:
                    payload_dict["verification"] = {
                        "success": res_outcome.all_v_ok,
                        "result": eff_scope["overall_result"],
                        "scope": eff_scope,
                        "checks": [res.to_detailed_dict() for _, _, res in res_outcome.v_results],
                    }
            payload_dict["execution_ledger"] = (
                ledger.to_dict() if ledger is not None else TurnExecutionLedger().to_dict()
            )
            json_out = json.dumps(payload_dict)
            sys.stdout.write(json_out.rstrip("\n") + "\n")
            sys.stdout.flush()
            return res_outcome.exit_code

        sys.stdout.write(final_answer.rstrip("\n") + "\n")
        sys.stdout.flush()
        any_failed = False
        if res_outcome.v_results:
            for v_check, v_target, v_res in res_outcome.v_results:
                verdict = getattr(v_res, "result", "PASS" if v_res.success else "FAIL")
                if v_res.success:
                    sys.stdout.write(f"[verified] {v_check} on {v_target}: PASS\n")
                    sys.stdout.flush()
                else:
                    any_failed = True
                    err_msg = f"[verification failed] {v_check} on {v_target}: {verdict} ({v_res.error})\n"
                    sys.stdout.write(err_msg)
                    sys.stdout.flush()
                    sys.stderr.write(err_msg)
                    sys.stderr.flush()
        total_rec = int(getattr(ledger, "total_recovery_attempts", 0) or 0) if ledger is not None else 0
        total_acts = int(ledger.total_actions()) if ledger is not None and hasattr(ledger, "total_actions") else len(tool_calls_emitted)
        if res_outcome.v_results:
            ver_status_str = "FAIL" if any_failed else "PASS"
        elif res_outcome.diagnostic_failures_only:
            ver_status_str = "DIAGNOSTIC_TEST_FAILED"
        elif ledger is not None and getattr(ledger, "verified_actions", None) and ledger.verified_actions():
            ver_status_str = "VERIFIED"
        else:
            ver_status_str = "NOT_RUN"
        stop_reason = ""
        if ledger is not None:
            stop_reason = str(
                getattr(ledger, "stop_reason", None)
                or (getattr(ledger, "_root_meta", None) or {}).get("stop_reason")
                or ""
            ).strip().lower()
        timed_out = stop_reason == "task_timeout" or "reached task timeout" in str(final_answer).lower()
        if timed_out:
            outcome_str = "timeout"
        elif reached_step_limit:
            outcome_str = "step_limit_exceeded"
        elif res_outcome.exit_code != 0 or any_failed or res_outcome.has_unresolved:
            outcome_str = "failed"
        else:
            outcome_str = "completed"
        sys.stderr.write(
            f"[verification] {ver_status_str} | [outcome] {outcome_str} "
            f"(steps={exec_step_counter}, actions={total_acts}, recoveries={total_rec})\n"
        )
        if outcome_str != "completed":
            _save_run_checkpoint(outcome_str)
        else:
            completed_ok = True
        sys.stderr.flush()
        return 2 if timed_out and res_outcome.exit_code == 0 else res_outcome.exit_code
    except KeyboardInterrupt:
        _save_run_checkpoint("interrupted")
        return 143 if interrupted_sig else 130
    except asyncio.CancelledError:
        _save_run_checkpoint("interrupted")
        raise
    finally:
        if prev_sigterm is not None:
            try:
                import signal as _signal

                _signal.signal(_signal.SIGTERM, prev_sigterm)
            except Exception:
                pass
        if not completed_ok and interrupted_sig is not None and not checkpoint_saved:
            _save_run_checkpoint("interrupted")
        if owns_cli_ledger and cli_ledger is not None:
            cli_ledger.close()
            cli_ledger = None


async def _execute_planned_headless_run(
    prompt: str,
    *,
    model_override: Optional[str] = None,
    output_json: bool = False,
    orchestrator: Optional[Any] = None,
    verify_spec: Optional[str] = None,
    base_url_override: Optional[str] = None,
    plan_only: bool = False,
    confirmed: Optional[bool] = None,
    max_concurrency: int = 1,
    db_path: Optional[str] = None,
) -> int:
    """Compile a complex objective into a TaskGraph, present review summary, and execute if permitted."""
    from zelyr.agents.native_orchestrator import NativeOrchestrator
    from zelyr.config import ZelyrConfig, get_config
    from zelyr.core.plugins import get_tool_schemas, load_plugins
    from zelyr.engine.execution_ledger import CentralExecutionLedger
    from zelyr.planning.compiler import PlanConfirmationRequiredError, PlanError
    from zelyr.tool_registry import ToolRegistry

    clean_prompt = (prompt or "").strip()
    if not clean_prompt:
        sys.stderr.write("Error: prompt cannot be empty.\n")
        sys.stderr.flush()
        return 1

    if isinstance(max_concurrency, bool) or not isinstance(max_concurrency, int) or max_concurrency < 1:
        sys.stderr.write(f"Error: --max-concurrency must be an integer >= 1 (got {max_concurrency!r}).\n")
        sys.stderr.flush()
        return 1

    if verify_spec is not None:
        from zelyr.engine.verifier import OutcomeVerifier

        _, pre_spec_err, _ = OutcomeVerifier.validate_spec(verify_spec)
        if pre_spec_err:
            err_msg = f"[verification failed] {pre_spec_err}\n"
            sys.stdout.write(err_msg)
            sys.stdout.flush()
            sys.stderr.write(err_msg)
            sys.stderr.flush()
            return 2

    load_plugins()
    base_cfg = getattr(orchestrator, "config", None) or get_config()
    if (
        model_override is None
        and bool(getattr(base_cfg, "auto_route_local_models", False))
        and hasattr(base_cfg, "resolve_local_model")
    ):
        tier_hint = NativeOrchestrator.route_tier(clean_prompt)
        active_model = base_cfg.resolve_local_model(tier_hint)
    else:
        active_model = model_override or getattr(base_cfg, "ollama_model", "qwen2.5-coder:7b")
    ledger, owns_ledger = (
        (CentralExecutionLedger(db_path=db_path), True)
        if db_path
        else _open_cli_ledger(None)
    )
    try:
        if orchestrator is not None:
            orch = orchestrator
            if getattr(orch, "central_ledger", None) is None:
                orch.central_ledger = ledger
        else:
            run_cfg = None
            if base_url_override:
                run_cfg = ZelyrConfig.from_dict(base_cfg.to_dict()) if hasattr(base_cfg, "to_dict") else ZelyrConfig()
                run_cfg.ollama_base_url = (
                    base_cfg.get_effective_ollama_base_url(base_url_override)
                    if hasattr(base_cfg, "get_effective_ollama_base_url")
                    else base_url_override.rstrip("/")
                )
            orch = NativeOrchestrator(
                config=run_cfg,
                tool_registry=ToolRegistry(),
                central_ledger=ledger,
                max_concurrency=max_concurrency,
            )
        schemas = getattr(orch, "tool_schemas", None) or get_tool_schemas(0)

        def _cli_confirm(bundle_obj: Any) -> bool:
            if not output_json:
                print(bundle_obj.summary_text)
            if not sys.stdin.isatty():
                return False
            try:
                from rich.prompt import Confirm

                return Confirm.ask("Execute this compiled plan?", default=False)
            except (EOFError, KeyboardInterrupt):
                return False

        eff_confirmed: Optional[bool] = confirmed
        eff_cb = None
        if not plan_only and eff_confirmed is None:
            if sys.stdin.isatty():
                eff_cb = _cli_confirm
            else:
                eff_confirmed = False

        try:
            res = await orch.run_planned_task(
                clean_prompt,
                central_ledger=ledger,
                tool_schemas=schemas,
                max_concurrency=max_concurrency,
                acceptance_criteria=verify_spec,
                confirmed=eff_confirmed,
                confirm_callback=eff_cb,
                plan_only=plan_only,
                model=active_model,
            )
        except PlanConfirmationRequiredError as exc:
            b_obj = getattr(exc, "bundle", None)
            if output_json:
                out_err: Dict[str, Any] = {
                    "status": "awaiting_confirmation",
                    "executed": False,
                    "error": str(exc),
                }
                if b_obj is not None:
                    out_err["execution_id"] = b_obj.task_graph.execution_id
                    out_err["graph_id"] = b_obj.task_graph.graph_id
                    out_err["task_graph"] = b_obj.task_graph.to_dict()
                    out_err["parallel_batches"] = b_obj.parallel_batches
                    out_err["summary_text"] = b_obj.summary_text
                print(json.dumps(out_err, indent=2))
            else:
                if b_obj is not None:
                    print(b_obj.summary_text)
                sys.stderr.write(f"{exc}\nRe-run with --confirm / --yes to execute.\n")
                sys.stderr.flush()
            return 2
        except PlanError as exc:
            sys.stderr.write(f"Plan compilation error: {exc}\n")
            sys.stderr.flush()
            return 1

        if output_json:
            bundle = res.get("bundle")
            out_payload = {
                "execution_id": res.get("execution_id"),
                "graph_id": res.get("graph_id"),
                "executed": bool(res.get("executed", False)),
                "status": res.get("graph_status") or res.get("status"),
                "task_graph": res["task_graph"].to_dict() if res.get("task_graph") is not None else None,
            }
            if bundle is not None:
                out_payload["parallel_batches"] = bundle.parallel_batches
                out_payload["independent_node_ids"] = bundle.independent_node_ids
                out_payload["summary_text"] = bundle.summary_text
            if res.get("executed"):
                out_payload["results"] = res.get("results", [])
            print(json.dumps(out_payload, indent=2))
        else:
            bundle = res.get("bundle")
            if bundle is not None:
                print(bundle.summary_text)
            if res.get("executed"):
                print(f"Execution '{res.get('execution_id')}' finished with graph status: {res.get('graph_status')}")

        if res.get("executed") and res.get("graph_status") in ("failed", "blocked", "cancelled"):
            return 2
        return 0
    finally:
        if owns_ledger:
            ledger.close()


def _print_router_status(output_json: bool = False, sample_goal: Optional[str] = None) -> None:
    """Print SmartRouter settings, discovered local models, profiles, and optional route."""
    from zelyr.engine.smart_router import get_router_status

    status = get_router_status(sample_goal=sample_goal)
    if output_json:
        print(json.dumps(status, indent=2))
        return
    cfg = status["settings"]
    print(f"SmartRouter mode: {cfg['mode']}")
    if cfg.get("manual_model") or cfg.get("manual_provider"):
        print(f"Manual override: {cfg.get('manual_provider') or 'ollama'}/{cfg.get('manual_model') or 'auto'}")
    if cfg.get("catalog_url"):
        print(f"Catalog URL: {cfg['catalog_url']}")
    models = status["models"]
    print(f"Discovered models: {len(models)}")
    for m in models:
        size_txt = f"{m['size_gb']}GB" if m.get("size_gb") is not None else "n/a"
        best_for = ",".join(m.get("best_for") or [])
        print(f"  - {m['selector']}  tier={m['quality_tier']}  size={size_txt}  best_for={best_for}  src={m['profile_source']}")
        if m.get("strengths"):
            print(f"      strengths: {', '.join(m['strengths'])}")
        if m.get("weaknesses"):
            print(f"      weaknesses: {', '.join(m['weaknesses'])}")
    if "sample_route" in status:
        sr = status["sample_route"]
        print(
            f"[router] mode={sr['mode']} bucket={sr['bucket']} -> "
            f"{sr['provider']}/{sr['model']} ({sr['reason']})"
        )


def cmd_run(args: argparse.Namespace) -> None:
    """Execute a one-shot prompt headlessly via NativeOrchestrator and exit."""
    if getattr(args, "router_status", False):
        _print_router_status(output_json=bool(getattr(args, "json", False)))
        return

    if getattr(args, "list_checkpoints", False):
        from zelyr.engine import task_checkpoints as _chk

        items = _chk.list_checkpoints()
        if getattr(args, "json", False):
            print(json.dumps(items, indent=2))
        elif not items:
            print("No saved checkpoints.")
        else:
            for it in items:
                print(
                    f"{it['task_id']}  status={it['status']}  steps={it['step_count']}  "
                    f"model={it['model']}  goal={it['goal']}"
                )
        return

    prompt: str = getattr(args, "prompt", "") or ""
    resume_ref: Optional[str] = getattr(args, "resume", None)
    provider_override: Optional[str] = getattr(args, "provider", None)
    if resume_ref:
        from zelyr.engine import task_checkpoints as _chk

        try:
            cp = _chk.load_checkpoint(resume_ref)
        except (FileNotFoundError, ValueError) as exc:
            sys.stderr.write(f"Error: {exc}\n")
            sys.stderr.flush()
            sys.exit(1)
        cp_cwd = str(cp.get("cwd") or "").strip()
        if cp_cwd and os.path.isdir(cp_cwd):
            os.chdir(cp_cwd)
        prompt = _chk.format_resume_prompt(cp)
        if not provider_override and cp.get("provider") in ("ollama", "strata"):
            provider_override = str(cp["provider"])
        sys.stderr.write(f"[resume] Loaded checkpoint {cp['task_id']} (previous steps={cp.get('step_count', 0)})\n")
        sys.stderr.flush()
    model_override: Optional[str] = getattr(args, "model", None)
    output_json: bool = bool(getattr(args, "json", False))
    verify_spec: Optional[str] = getattr(args, "verify", None)
    base_url_override: Optional[str] = getattr(args, "base_url", None)

    if getattr(args, "plan", False) or getattr(args, "plan_only", False):
        eff_confirmed: Optional[bool] = True if getattr(args, "confirm", False) else None
        exit_code = asyncio.run(
            _execute_planned_headless_run(
                prompt=prompt,
                model_override=model_override,
                output_json=output_json,
                verify_spec=verify_spec,
                base_url_override=base_url_override,
                plan_only=bool(getattr(args, "plan_only", False)),
                confirmed=eff_confirmed,
                max_concurrency=int(getattr(args, "max_concurrency", 1) or 1),
                db_path=getattr(args, "db_path", None),
            )
        )
        if exit_code != 0:
            sys.exit(exit_code)
        return

    exit_code = asyncio.run(
        _execute_headless_run(
            prompt=prompt,
            model_override=model_override,
            output_json=output_json,
            verify_spec=verify_spec,
            base_url_override=base_url_override,
            max_steps=getattr(args, "max_steps", None),
            db_path=getattr(args, "db_path", None),
            verbose=bool(getattr(args, "verbose", False)),
            budget_tier=getattr(args, "budget_tier", None),
            allow_complex_budget=bool(getattr(args, "allow_complex_budget", False)),
            authorize_extended_budget=bool(getattr(args, "authorize_extended_budget", False)),
            max_tool_calls=getattr(args, "max_tool_calls", None),
            task_timeout_seconds=getattr(args, "task_timeout", None),
            provider_override=provider_override,
            compact_override=True if getattr(args, "compact", False) else None,
        )
    )
    try:
        from zelyr.engine import wiring

        wiring.emit(
            "task.completed" if exit_code == 0 else "task.failed",
            {"source": "cli.run", "exit_code": exit_code},
        )
    except Exception:
        pass
    if exit_code != 0:
        sys.exit(exit_code)


# ---------------------------------------------------------------------------
# Legacy commands (preserved for backwards compatibility)
# ---------------------------------------------------------------------------

def cmd_send(args: argparse.Namespace) -> None:
    """Send a prompt to the running daemon via WebSocket."""
    async def _send() -> None:
        import websockets  # type: ignore[import]
        from zelyr.config import data_dir
        try:
            token_file = data_dir() / "daemon.token"
            headers = {}
            if token_file.is_file():
                tok = token_file.read_text(encoding="utf-8").strip()
                if tok:
                    headers["Authorization"] = f"Bearer {tok}"
            async with websockets.connect("ws://127.0.0.1:8000", additional_headers=headers) as ws:
                await ws.send(json.dumps({"action": "submit_task", "prompt": args.prompt}))
                _print(f"[green]✓[/green] Sent prompt to daemon: {args.prompt}")
        except Exception as exc:
            _print(f"[red]✗[/red] Failed to connect to daemon: {exc}")

    asyncio.run(_send())


def cmd_tool_list(args: argparse.Namespace) -> None:
    """List all registered tools."""
    from zelyr.tool_registry import ToolRegistry

    registry = ToolRegistry()
    tools: Dict[str, Any] = dict(registry.get_builtin_tools())

    if getattr(args, "include_plugins", False):
        try:
            from zelyr.core.plugin_manager import PluginManager

            pm = PluginManager()
            for ut in pm.load_user_tools():
                tools[ut.tool_id] = ut
        except Exception:
            pass

    _print("[bold]Available Tools:[/bold]")
    for tid, t in sorted(tools.items()):
        desc = getattr(t, "description", "")
        if not desc and getattr(t, "__doc__", None):
            desc = t.__doc__.strip().split("\n")[0]
        _print(f"  [cyan]•[/cyan] [bold]{tid}[/bold]: {desc}")


def cmd_tool_run(args: argparse.Namespace) -> None:
    """Execute a tool by ID under unified execution policy enforcement."""
    from zelyr.config import get_config
    from zelyr.engine.execution_policy import (
        ExecutionPolicyConfig,
        ExecutionPolicyEngine,
        PolicyDecisionOutcome,
        get_default_confirmation_store,
    )
    from zelyr.tool_registry import ToolRegistry, resolve_tool_ring

    cfg = get_config()
    eff_mode = getattr(args, "policy_mode", None) or getattr(cfg, "execution_policy_mode", None) or "conservative"
    pol_cfg = ExecutionPolicyConfig(
        policy_mode=eff_mode,
        risk_defaults=dict(getattr(cfg, "execution_policy_risk_defaults", {}) or {}),
        tool_overrides=dict(getattr(cfg, "execution_policy_tool_overrides", {}) or {}),
        resource_restrictions=dict(getattr(cfg, "execution_policy_resource_restrictions", {}) or {}),
        confirmation_ttl_seconds=getattr(cfg, "execution_policy_confirmation_ttl_seconds", 300.0),
        max_confirmation_lifetime_seconds=getattr(cfg, "execution_policy_max_confirmation_lifetime_seconds", 900.0),
    )
    pol_engine = ExecutionPolicyEngine(config=pol_cfg, confirmation_store=get_default_confirmation_store())
    use_json = bool(getattr(args, "json", False))
    caller_ring = getattr(args, "caller_ring", None)
    confirm_flag = bool(getattr(args, "confirm", False))

    registry = ToolRegistry()
    tool = registry.get_tool(args.tool_id)
    if tool is None:
        try:
            from zelyr.core.plugin_manager import PluginManager

            for ut in PluginManager().load_user_tools():
                registry.register_tool(ut.tool_id, ut)
            tool = registry.get_tool(args.tool_id)
        except Exception:
            pass

    try:
        tool_args = json.loads(args.args) if args.args else {}
    except Exception as exc:
        if use_json:
            print(json.dumps({"success": False, "error": f"Invalid --args JSON: {exc}"}))
        else:
            _print(f"[red]✗[/red] Invalid --args JSON: {exc}")
        sys.exit(1)

    if tool is None:
        pol_dec = pol_engine.evaluate(
            args.tool_id,
            tool_args if isinstance(tool_args, dict) else {},
            is_registered=False,
            consume_confirmation=False,
            source_surface="cli.tool_run",
        )
        if use_json:
            print(json.dumps({"success": False, "error": f"Tool '{args.tool_id}' not found.", "policy_decision": pol_dec.to_safe_dict()}))
        else:
            _print(f"[red]✗[/red] Tool '{args.tool_id}' not found ({pol_dec.reason}).")
        sys.exit(2)

    req_ring = resolve_tool_ring(args.tool_id, tool=tool)
    if caller_ring is not None and req_ring is not None and int(caller_ring) > int(req_ring):
        msg = f"AuthorizationError: Tool '{args.tool_id}' requires caller_ring <= {req_ring}, got {caller_ring}."
        if use_json:
            print(json.dumps({"success": False, "error_type": "AUTHORIZATION_DENIED", "error": msg}))
        else:
            _print(f"[red]✗[/red] {msg}")
        sys.exit(2)

    pre_dec = pol_engine.evaluate(
        args.tool_id,
        tool_args,
        tool_obj=tool,
        required_ring=req_ring,
        is_registered=True,
        is_external=bool(getattr(tool, "is_external", False) or str(args.tool_id).startswith("ext__")),
        consume_confirmation=False,
        source_surface="cli.tool_run",
    )
    if pre_dec.outcome == PolicyDecisionOutcome.DENY:
        if use_json:
            print(json.dumps(pre_dec.to_tool_error_payload()))
        else:
            _print(f"[red]✗ Policy denied ({pre_dec.risk_level.value}):[/red] {pre_dec.reason}")
        sys.exit(2)

    conf_token: Optional[str] = None
    conf_id: Optional[str] = None
    if pre_dec.outcome == PolicyDecisionOutcome.REQUIRE_CONFIRMATION:
        approved = False
        if confirm_flag:
            approved = True
        elif sys.stdin.isatty():
            _print(
                f"[yellow]⚠ Confirmation required[/yellow] tool={pre_dec.tool_id} risk={pre_dec.risk_level.value} "
                f"digest={pre_dec.arg_digest[:12]} scope={pre_dec.resource_scope}"
            )
            try:
                ans = input("Proceed with this exact action? [y/N]: ").strip().lower()
                approved = ans in ("y", "yes")
            except (EOFError, KeyboardInterrupt):
                approved = False
        if not approved:
            if use_json:
                print(json.dumps(pre_dec.to_tool_error_payload()))
            else:
                _print(
                    f"[yellow]⏸ Confirmation required ({pre_dec.risk_level.value}):[/yellow] {pre_dec.reason} "
                    "(pass --confirm to approve this exact normalized invocation)."
                )
            sys.exit(2)
        conf_token, conf_rec = pol_engine.confirmation_store.issue_confirmation(
            tool_id=pre_dec.tool_id,
            arg_digest=pre_dec.arg_digest,
            resource_scope=pre_dec.resource_scope,
            ttl_seconds=pol_cfg.confirmation_ttl_seconds,
            max_lifetime_seconds=pol_cfg.max_confirmation_lifetime_seconds,
            policy_version=pol_cfg.policy_version,
            approved_by="cli_tool_run",
        )
        conf_id = conf_rec.confirmation_id

    async def _run() -> int:
        if not use_json:
            _print(f"[bold]Running[/bold] {args.tool_id} with args {tool_args} (risk={pre_dec.risk_level.value})…")
        try:
            result = await registry.execute_async(
                args.tool_id,
                caller_ring=caller_ring if caller_ring is not None else req_ring,
                allowed_tools=[args.tool_id],
                confirmation_token=conf_token,
                confirmation_id=conf_id,
                policy_engine=pol_engine,
                **tool_args,
            )
            if use_json:
                out_d = result.to_dict(tool=args.tool_id, arguments=tool_args) if hasattr(result, "to_dict") else {"success": bool(result), "output": result}
                print(json.dumps(out_d, default=str))
            else:
                _print(f"[green]Result:[/green] {result}")
            return 0 if getattr(result, "success", True) else 2
        except Exception as exc:
            if use_json:
                print(json.dumps({"success": False, "error": str(exc)}))
            else:
                _print(f"[red]Execution failed:[/red] {exc}")
            return 1

    rc = asyncio.run(_run())
    if rc != 0:
        sys.exit(rc)


def cmd_status(args: argparse.Namespace) -> None:
    """Show system + daemon telemetry, optional extras, and Waybar/JSON status."""
    if getattr(args, "manifest", False):
        cmd_env(args)
        return

    if getattr(args, "waybar", False) or getattr(args, "json", False):
        from zelyr.config import get_config, get_config_dir
        from zelyr.engine.skills_and_memory import build_context_snapshot, collect_subsystem_telemetry

        cfg = get_config()
        cfg_dir = get_config_dir()
        snapshot = build_context_snapshot(config=cfg, config_dir=cfg_dir)
        sub = collect_subsystem_telemetry(config_dir=cfg_dir, config=cfg)
        preset_label = str(snapshot.get("active_preset") or "custom")
        model = str(snapshot.get("model") or "unknown")
        mem = sub["memory"]
        rout = sub["routines"]
        rust = sub["rust_accel"]
        enabled = int(rout.get("enabled", 0) or 0)
        total = int(rout.get("total", 0) or 0)
        recent_failures = int(rout.get("recent_failures", 0) or 0)

        if getattr(args, "waybar", False):
            waybar_payload = {
                "text": f"Zelyr · {preset_label} · R:{enabled}/{total}",
                "tooltip": (
                    f"Preset: {preset_label} ({model})\n"
                    f"Memory: {mem['used_chars']}/{mem['budget_chars']} ({mem['pct_used']}%)\n"
                    f"Skills: {sub['skills']['count']} | MCP: {sub['mcp_servers']['configured']}\n"
                    f"Routines: {enabled}/{total} (alerts={recent_failures})\n"
                    f"Rust: py={rust['py_extension']} cli={rust['fast_cli']}"
                ),
                "class": "alert" if recent_failures > 0 else "ok",
            }
            print(json.dumps(waybar_payload))
            return

        status_payload = {
            "active_preset": preset_label,
            "provider": snapshot.get("provider", "ollama"),
            "model": model,
            "memory": mem,
            "skills": sub["skills"],
            "routines": rout,
            "mcp_servers": sub["mcp_servers"],
            "rust_accel": rust,
        }
        print(json.dumps(status_payload, indent=2))
        return

    import psutil
    from zelyr.utils.optional_deps import is_extra_available

    cpu = psutil.cpu_percent(interval=None)
    if cpu == 0.0:
        try:
            load1, _, _ = os.getloadavg()
            cpu_cnt = os.cpu_count() or 1
            cpu = min(100.0, max(0.0, (load1 / cpu_cnt) * 100.0))
        except (AttributeError, OSError):
            cpu = psutil.cpu_percent(interval=0.01)
    ram = psutil.virtual_memory().percent

    extras = {
        "ml": is_extra_available("torch") and is_extra_available("transformers"),
        "browser": is_extra_available("playwright"),
        "audio": is_extra_available("faster_whisper") or is_extra_available("sounddevice"),
        "gui": is_extra_available("PySide6"),
    }
    extras_lines = []
    for extra_name, available in extras.items():
        status_text = "[green]installed[/green]" if available else "[dim yellow]missing[/dim yellow]"
        extras_lines.append(f"    • {extra_name:7s}: {status_text}")
    extras_body = "\n".join(extras_lines)

    _panel(
        "Zelyr System Status",
        f"  [cyan]CPU:[/cyan]     {cpu:.1f}%\n"
        f"  [cyan]RAM:[/cyan]     {ram:.1f}%\n"
        f"  [cyan]Daemon:[/cyan]  checking…\n\n"
        f"  [cyan]Optional Extras:[/cyan]\n"
        f"{extras_body}",
        style="bold blue",
    )

    daemon_online = False
    try:
        import socket

        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(0.01)
        try:
            s.connect(("127.0.0.1", 8000))
            daemon_online = True
        finally:
            s.close()
    except OSError:
        daemon_online = False

    if daemon_online:
        _print("[green]  Daemon: ONLINE[/green] (ws://127.0.0.1:8000)")
    else:
        _print("[yellow]  Daemon: OFFLINE[/yellow]")


def _strip_jsonc(raw: str) -> str:
    """Strip JSONC line/block comments and trailing commas outside strings."""
    out: List[str] = []
    i = 0
    n = len(raw)
    in_str = False
    escape = False
    while i < n:
        ch = raw[i]
        if in_str:
            out.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
        elif ch == "/" and i + 1 < n and raw[i + 1] == "/":
            i += 2
            while i < n and raw[i] != "\n":
                i += 1
        elif ch == "/" and i + 1 < n and raw[i + 1] == "*":
            i += 2
            while i + 1 < n and not (raw[i] == "*" and raw[i + 1] == "/"):
                i += 1
            i += 2
        else:
            out.append(ch)
            i += 1
    no_comments = "".join(out)
    import re as _re

    return _re.sub(r",(\s*[}\]])", r"\1", no_comments)


def _atomic_write_text_with_backup(target: Path, content: str) -> Optional[str]:
    """Write ``content`` to ``target`` atomically, creating ``.bak`` if target exists."""
    import shutil
    import tempfile

    backup_path: Optional[str] = None
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_file():
        bak = target.with_name(f"{target.name}.bak")
        shutil.copy2(target, bak)
        backup_path = str(bak)

    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return backup_path


def cmd_waybar(args: argparse.Namespace) -> None:
    """Install zelyr-fast binary (optional), write Waybar/Hyprland configs, and emit snippets."""
    import shutil
    import stat

    want_json = bool(getattr(args, "json", False))
    install_bin = bool(getattr(args, "install_bin", False))
    bin_dir_arg = getattr(args, "bin_dir", None)
    write_waybar_arg = getattr(args, "write_waybar", None)
    write_hyprland_arg = getattr(args, "write_hyprland", None)
    target_dir = Path(bin_dir_arg).expanduser() if bin_dir_arg else Path(sys.executable).resolve().parent

    repo_root = Path(__file__).resolve().parents[2]
    compiled_fast = repo_root / "rust" / "zelyr-fast" / "target" / "release" / "zelyr-fast"
    installed_path: Optional[str] = None
    error_msg: Optional[str] = None

    rebuild_result: Optional[Dict[str, Any]] = None
    if bool(getattr(args, "rebuild", False)):
        import subprocess

        manifest = repo_root / "rust" / "zelyr-fast" / "Cargo.toml"
        try:
            proc = subprocess.run(
                ["cargo", "build", "--release", "--manifest-path", str(manifest)],
                capture_output=True,
                text=True,
                timeout=900,
            )
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout or "").strip().splitlines()
                error_msg = (
                    f"zelyr-fast rebuild failed (exit {proc.returncode}): "
                    f"{detail[-1] if detail else 'unknown error'}"
                )
                rebuild_result = {"requested": True, "ok": False, "error": error_msg}
            else:
                rebuild_result = {"requested": True, "ok": True, "error": None}
        except Exception as exc:
            error_msg = f"zelyr-fast rebuild failed: {exc}"
            rebuild_result = {"requested": True, "ok": False, "error": error_msg}
    else:
        rebuild_result = {"requested": False, "ok": None, "error": None}

    if install_bin:
        if not compiled_fast.is_file():
            error_msg = f"Compiled zelyr-fast binary not found at {compiled_fast}"
        else:
            target_dir.mkdir(parents=True, exist_ok=True)
            dest = target_dir / "zelyr-fast"
            if dest.resolve(strict=False) != compiled_fast.resolve(strict=False):
                shutil.copy2(compiled_fast, dest)
                dest.chmod(dest.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            installed_path = str(dest)

    waybar_module = {
        "custom/zelyr": {
            "exec": "zelyr status --waybar",
            "interval": 5,
            "return-type": "json",
            "on-click": "zelyr ui --low-vram",
            "format": "{}",
            "tooltip": True,
        }
    }
    hyprland_keybind = "bind = $mainMod, Z, exec, zelyr ui --low-vram"

    waybar_written: Optional[Dict[str, Any]] = None
    if write_waybar_arg is not None and error_msg is None:
        wb_target = (
            Path("~/.config/waybar/config.jsonc").expanduser()
            if write_waybar_arg == "__DEFAULT__"
            else Path(write_waybar_arg).expanduser()
        )
        try:
            if wb_target.is_file():
                raw_wb = wb_target.read_text(encoding="utf-8")
                parsed = json.loads(_strip_jsonc(raw_wb)) if raw_wb.strip() else {}
            else:
                parsed = {}
            if not isinstance(parsed, dict):
                raise ValueError(f"Expected JSON object in {wb_target}")
            parsed["custom/zelyr"] = dict(waybar_module["custom/zelyr"])
            mods_right = parsed.get("modules-right")
            if not isinstance(mods_right, list):
                parsed["modules-right"] = ["custom/zelyr"]
            elif "custom/zelyr" not in mods_right:
                mods_right.append("custom/zelyr")
            bak = _atomic_write_text_with_backup(wb_target, json.dumps(parsed, indent=2) + "\n")
            waybar_written = {"path": str(wb_target), "backup_path": bak}
        except Exception as exc:
            error_msg = f"Failed writing Waybar config {wb_target}: {exc}"

    hyprland_written: Optional[Dict[str, Any]] = None
    if write_hyprland_arg is not None and error_msg is None:
        hp_target = (
            Path("~/.config/hypr/hyprland.conf").expanduser()
            if write_hyprland_arg == "__DEFAULT__"
            else Path(write_hyprland_arg).expanduser()
        )
        try:
            existing = hp_target.read_text(encoding="utf-8") if hp_target.is_file() else ""
            if "zelyr ui --low-vram" in existing:
                hyprland_written = {"path": str(hp_target), "backup_path": None, "updated": False}
            else:
                prefix = "" if (not existing or existing.endswith("\n")) else "\n"
                new_text = f"{existing}{prefix}{hyprland_keybind}\n"
                bak = _atomic_write_text_with_backup(hp_target, new_text)
                hyprland_written = {"path": str(hp_target), "backup_path": bak, "updated": True}
        except Exception as exc:
            error_msg = f"Failed writing Hyprland config {hp_target}: {exc}"

    payload = {
        "ok": error_msg is None,
        "fast_bin_source": str(compiled_fast) if compiled_fast.is_file() else None,
        "installed_path": installed_path,
        "rebuild": rebuild_result,
        "waybar_written": waybar_written,
        "hyprland_written": hyprland_written,
        "error": error_msg,
        "waybar_config": waybar_module,
        "hyprland_keybind": hyprland_keybind,
    }

    if want_json:
        print(json.dumps(payload, indent=2))
        if error_msg:
            sys.exit(1)
        return

    if error_msg:
        _print(f"[#f7768e]Error:[/#f7768e] {error_msg}")
        sys.exit(1)
    if rebuild_result and rebuild_result.get("requested"):
        _print(f"[#9ece6a]Rebuilt zelyr-fast:[/#9ece6a] {compiled_fast}")
    if installed_path:
        _print(f"[#9ece6a]Installed zelyr-fast:[/#9ece6a] {installed_path}")
    if waybar_written:
        _print(f"[#9ece6a]Updated Waybar config:[/#9ece6a] {waybar_written['path']}")
    if hyprland_written:
        _print(f"[#9ece6a]Updated Hyprland config:[/#9ece6a] {hyprland_written['path']}")
    _panel(
        "Zelyr Waybar & Hyprland Zero-VRAM Integration",
        "Waybar (~/.config/waybar/config.jsonc):\n"
        f"{json.dumps(waybar_module, indent=2)}\n\n"
        "Hyprland (~/.config/hypr/hyprland.conf):\n"
        f"  {hyprland_keybind}",
        style="bold cyan",
    )


def cmd_systemd(args: argparse.Namespace) -> None:
    """Generate (and optionally write) zero-idle-RAM systemd --user service & timer units."""
    want_json = bool(getattr(args, "json", False))
    write_units = bool(getattr(args, "write", False))
    unit_dir_arg = getattr(args, "unit_dir", None)
    bin_dir_arg = getattr(args, "bin_dir", None)
    interval = int(getattr(args, "interval", 60) or 60)
    if interval < 1:
        msg = "--interval must be a positive integer number of seconds."
        if want_json:
            print(json.dumps({"ok": False, "error": msg}, indent=2))
        else:
            _print(f"[#f7768e]Error:[/#f7768e] {msg}")
        sys.exit(1)

    unit_dir = (
        Path(unit_dir_arg).expanduser()
        if unit_dir_arg
        else Path("~/.config/systemd/user").expanduser()
    )
    bin_dir = (
        Path(bin_dir_arg).expanduser()
        if bin_dir_arg
        else Path(sys.executable).resolve().parent
    )

    if (bin_dir / "zelyr-fast").is_file():
        runner_bin = bin_dir / "zelyr-fast"
    elif (bin_dir / "zelyr").is_file():
        runner_bin = bin_dir / "zelyr"
    elif _find_zelyr_fast_bin():
        runner_bin = bin_dir / "zelyr-fast"
    else:
        runner_bin = bin_dir / "zelyr"

    cfg_env = str(os.environ.get("ZELYR_CONFIG_DIR") or "").strip()
    env_line = f'Environment="ZELYR_CONFIG_DIR={cfg_env}"\n' if cfg_env else ""
    service_unit = (
        "[Unit]\n"
        "Description=Zelyr Scheduled SKILL.md Routines\n"
        "After=network.target\n\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"{env_line}"
        f"ExecStart={runner_bin} routine run-due\n"
    )
    timer_unit = (
        "[Unit]\n"
        "Description=Run Zelyr SKILL.md routines periodically (zero-idle-RAM)\n\n"
        "[Timer]\n"
        "OnBootSec=30s\n"
        f"OnUnitActiveSec={interval}s\n"
        "Persistent=true\n"
        "Unit=zelyr-routines.service\n\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )
    service_path = unit_dir / "zelyr-routines.service"
    timer_path = unit_dir / "zelyr-routines.timer"
    activation_cmd = (
        "systemctl --user daemon-reload && "
        "systemctl --user enable --now zelyr-routines.timer"
    )

    service_backup: Optional[str] = None
    timer_backup: Optional[str] = None
    if write_units:
        service_backup = _atomic_write_text_with_backup(service_path, service_unit)
        timer_backup = _atomic_write_text_with_backup(timer_path, timer_unit)

    payload = {
        "ok": True,
        "written": write_units,
        "interval_seconds": interval,
        "service_path": str(service_path),
        "timer_path": str(timer_path),
        "service_backup": service_backup,
        "timer_backup": timer_backup,
        "service_unit": service_unit,
        "timer_unit": timer_unit,
        "commands": activation_cmd,
    }
    if want_json:
        print(json.dumps(payload, indent=2))
        return

    if write_units:
        _print(f"[#9ece6a]Wrote systemd units:[/#9ece6a] {service_path}, {timer_path}")
    _panel(
        "Zelyr Zero-Idle-RAM Systemd User Timer",
        f"# {service_path}\n{service_unit}\n"
        f"# {timer_path}\n{timer_unit}\n"
        f"Activate:\n  {activation_cmd}",
        style="bold cyan",
    )


def _collect_parser_completions(parser: argparse.ArgumentParser) -> tuple[List[str], Dict[str, List[str]], Dict[str, List[str]]]:
    """Introspect argparse top-level commands, sub-actions, and long option flags."""
    top_commands: List[str] = []
    subcommands: Dict[str, List[str]] = {}
    flags: Dict[str, List[str]] = {
        "": sorted({opt for act in parser._actions for opt in act.option_strings if opt.startswith("-")})
    }

    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for cmd_name, sub_parser in sorted(action.choices.items()):
                if cmd_name not in top_commands:
                    top_commands.append(cmd_name)
                cmd_flags = sorted(
                    {opt for act in sub_parser._actions for opt in act.option_strings if opt.startswith("-")}
                )
                flags[cmd_name] = cmd_flags
                nested_names: List[str] = []
                for sub_act in sub_parser._actions:
                    if isinstance(sub_act, argparse._SubParsersAction):
                        for child_name, child_parser in sorted(sub_act.choices.items()):
                            nested_names.append(child_name)
                            child_flags = sorted(
                                {
                                    opt
                                    for a in child_parser._actions
                                    for opt in a.option_strings
                                    if opt.startswith("-")
                                }
                            )
                            flags[f"{cmd_name}:{child_name}"] = child_flags
                if nested_names:
                    subcommands[cmd_name] = sorted(set(nested_names))
    return sorted(set(top_commands)), subcommands, flags


def cmd_completion(args: argparse.Namespace) -> None:
    """Emit or install shell completion scripts for bash, zsh, or fish."""
    import tempfile

    shell = str(getattr(args, "shell", "bash") or "bash").strip().lower()
    install = bool(getattr(args, "install", False))
    comp_dir_arg = getattr(args, "completion_dir", None)
    parser = _build_parser()
    top_cmds, sub_map, flags_map = _collect_parser_completions(parser)
    top_str = " ".join(top_cmds)
    root_flags = " ".join(flags_map.get("", []))

    script = ""
    if shell == "bash":
        cases: List[str] = []
        for cmd in top_cmds:
            sub_words = " ".join(sub_map.get(cmd, []))
            cmd_flags = " ".join(flags_map.get(cmd, []))
            combined = " ".join(w for w in (sub_words, cmd_flags) if w)
            cases.append(
                f"        {cmd})\n"
                f"            COMPREPLY=( $(compgen -W \"{combined}\" -- \"$cur\") )\n"
                "            return 0\n"
                "            ;;"
            )
        case_block = "\n".join(cases)
        script = (
            "# bash completion for zelyr / zelyr-fast\n"
            "_zelyr_completions() {\n"
            "    local cur cmd\n"
            "    cur=\"${COMP_WORDS[COMP_CWORD]}\"\n"
            "    if [[ ${COMP_CWORD} -eq 1 ]]; then\n"
            f"        COMPREPLY=( $(compgen -W \"{top_str} {root_flags}\" -- \"$cur\") )\n"
            "        return 0\n"
            "    fi\n"
            "    cmd=\"${COMP_WORDS[1]}\"\n"
            "    case \"$cmd\" in\n"
            f"{case_block}\n"
            "    esac\n"
            "}\n"
            "complete -F _zelyr_completions zelyr zelyr-fast\n"
        )
    elif shell == "zsh":
        sub_lines: List[str] = []
        for cmd in top_cmds:
            subs = sub_map.get(cmd, [])
            opts = flags_map.get(cmd, [])
            words = " ".join([*subs, *opts])
            sub_lines.append(f"            ({cmd}) compadd -- {words} ;;")
        sub_case = "\n".join(sub_lines)
        zsh_top = " ".join([f"'{c}'" for c in top_cmds])
        script = (
            "#compdef zelyr zelyr-fast\n"
            "_zelyr() {\n"
            "    if (( CURRENT == 2 )); then\n"
            f"        local -a commands=({zsh_top})\n"
            "        _describe 'command' commands\n"
            "        return\n"
            "    fi\n"
            "    case \"${words[2]}\" in\n"
            f"{sub_case}\n"
            "    esac\n"
            "}\n"
            "compdef _zelyr zelyr zelyr-fast\n"
        )
    elif shell == "fish":
        lines = [
            "# fish completions for zelyr / zelyr-fast",
            "for bin in zelyr zelyr-fast",
            "    complete -c $bin -e",
        ]
        for cmd in top_cmds:
            lines.append(f"    complete -c $bin -f -n '__fish_use_subcommand' -a '{cmd}'")
            for sub in sub_map.get(cmd, []):
                lines.append(f"    complete -c $bin -f -n '__fish_seen_subcommand_from {cmd}' -a '{sub}'")
            for opt in flags_map.get(cmd, []):
                long_opt = opt.lstrip("-")
                if len(opt) > 2 and opt.startswith("--"):
                    lines.append(f"    complete -c $bin -f -n '__fish_seen_subcommand_from {cmd}' -l '{long_opt}'")
        lines.append("end")
        script = "\n".join(lines) + "\n"
    else:
        _print(f"Unsupported shell '{shell}'. Choose bash, zsh, or fish.")
        sys.exit(1)

    if not install:
        print(script, end="")
        return

    default_paths = {
        "bash": (Path("~/.local/share/bash-completion/completions"), "zelyr"),
        "zsh": (Path("~/.local/share/zsh/site-functions"), "_zelyr"),
        "fish": (Path("~/.config/fish/completions"), "zelyr.fish"),
    }
    default_dir, fname = default_paths[shell]
    target_dir = Path(comp_dir_arg).expanduser() if comp_dir_arg else default_dir.expanduser()
    target_dir.mkdir(parents=True, exist_ok=True)
    try:
        target_dir.chmod(0o755)
    except OSError:
        pass
    target_file = target_dir / fname

    fd, tmp_name = tempfile.mkstemp(prefix=f".{fname}.", dir=str(target_dir))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(script)
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, target_file)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise

    hints = {
        "bash": f"source {target_file}",
        "zsh": f"fpath=({target_dir} $fpath) && autoload -Uz compinit && compinit",
        "fish": f"source {target_file}",
    }
    _print(f"[green]✓[/green] Installed {shell} completions -> {target_file}")
    _print(f"[dim]Activate: {hints[shell]}[/dim]")


def cmd_context(args: argparse.Namespace) -> None:
    """Inspect the active context window, knowledge layers, and KV-cache prefix."""
    import json

    from zelyr.config import get_config
    from zelyr.engine.skills_and_memory import build_context_snapshot, format_memory_budget

    snapshot = build_context_snapshot(config=get_config())
    if bool(getattr(args, "json", False)):
        _print(json.dumps(snapshot, indent=2))
        return

    ctx = snapshot["context"]
    mem = snapshot["memory"]
    kv = snapshot["kv_cache"]
    skills = ", ".join(snapshot["skills"]["names"][:8]) or "none"
    mcp_names = ", ".join(snapshot["mcp_servers"]["names"][:8]) or "none"
    _panel(
        "Zelyr Context & KV-Cache Inspector",
        f"  [cyan]Preset:[/cyan]      {snapshot['active_preset'] or 'custom'}\n"
        f"  [cyan]Provider:[/cyan]    {snapshot['provider']}\n"
        f"  [cyan]Model:[/cyan]       {snapshot['model']}\n"
        f"  [cyan]Endpoint:[/cyan]    {snapshot['ollama_base_url']}\n"
        f"  [cyan]Context:[/cyan]     {snapshot['num_ctx']:,} tokens\n\n"
        f"  [cyan]System Prompt:[/cyan] ~{ctx['system_prompt_tokens']:,} tokens "
        f"({ctx['system_prompt_chars']:,} chars)\n"
        f"  [cyan]KV Cache:[/cyan]     {'warm' if kv['cache_warm'] else 'cold'} "
        f"(sha={kv['prefix_hash'] or '-'})\n"
        f"  [cyan]MEMORY.md:[/cyan]    {format_memory_budget(mem)}\n"
        f"  [cyan]SKILL.md:[/cyan]     {snapshot['skills']['count']} playbook(s): {skills}\n"
        f"  [cyan]MCP Servers:[/cyan]  {snapshot['mcp_servers']['count']}: {mcp_names}\n"
        f"  [cyan]History:[/cyan]      {snapshot['conversation']['message_count']} message(s), "
        f"~{snapshot['conversation']['estimated_tokens']:,} tokens\n\n"
        f"  [cyan]Prompt Budget:[/cyan] ~{ctx['total_estimated_tokens']:,} / "
        f"{snapshot['num_ctx']:,} tokens ({ctx['pct_context_used']:.0f}%) · "
        f"{ctx['remaining_tokens']:,} remaining",
        style="bold cyan",
    )


def cmd_doctor(args: argparse.Namespace) -> None:
    """Run read-only everyday readiness diagnostics for local CLI/REPL surfaces."""
    import shutil
    import socket

    from zelyr.config import get_config, get_config_dir

    want_json = bool(getattr(args, "json", False))
    want_fix = bool(getattr(args, "fix", False))
    fixes_applied: List[str] = []
    if want_fix:
        from zelyr.engine.skills_and_memory import run_doctor_auto_fixes

        fixes_applied = run_doctor_auto_fixes()

    cfg = get_config()
    cfg_dir = get_config_dir()
    checks: List[Dict[str, Any]] = []

    def _add(name: str, ok: bool, detail: str) -> None:
        checks.append({"check": name, "success": bool(ok), "detail": detail})

    _add("python", sys.version_info >= (3, 10), f"Python {sys.version.split()[0]}")

    base_url = (
        cfg.get_effective_ollama_base_url()
        if hasattr(cfg, "get_effective_ollama_base_url")
        else getattr(cfg, "ollama_base_url", "http://127.0.0.1:11434")
    )
    ollama_ok = False
    ollama_detail = f"unreachable at {base_url}"
    try:
        import urllib.request

        with urllib.request.urlopen(f"{base_url.rstrip('/')}/api/tags", timeout=1.5) as resp:
            ollama_ok = int(getattr(resp, "status", 200)) == 200
            ollama_detail = f"reachable at {base_url.rstrip('/')}"
    except Exception as exc:
        ollama_detail = f"unreachable at {base_url}: {exc}"
    _add("ollama_endpoint", ollama_ok, ollama_detail)

    db_parent = Path(getattr(cfg, "db_path", "zelyr.db")).expanduser().parent
    db_ok = False
    try:
        db_parent.mkdir(parents=True, exist_ok=True)
        db_ok = os.access(db_parent, os.W_OK)
    except Exception:
        db_ok = False
    _add("ledger_directory", db_ok, str(db_parent.resolve(strict=False)))

    bridge_ok = False
    bridge_detail = "browser bridge unavailable"
    try:
        from zelyr.tools.browser_extension import get_bridge

        bridge = get_bridge()
        bridge_ok = bool(bridge.server is not None or bridge.is_connected())
        bridge_detail = (
            f"listening ws://{bridge.host}:{bridge.port} clients={bridge.client_count}"
            if bridge.server is not None
            else "not listening"
        )
    except Exception as exc:
        bridge_detail = str(exc)
    _add("browser_bridge", bridge_ok, bridge_detail)

    _add("chromium", bool(shutil.which("chromium")), shutil.which("chromium") or "not installed")

    try:
        from zelyr.engine.edge_profile import detect_hardware_limits

        hw = detect_hardware_limits()
        ram_s = f"{hw['ram_gb']:.1f} GB" if hw.get("ram_gb") else "unknown"
        vram_s = f"{hw['vram_gb']:.1f} GB" if hw.get("vram_gb") else "cpu/unknown"
        tier_rec = "budget-8k" if (hw.get("vram_gb") is not None and hw["vram_gb"] < 6.0) else "standard-32k"
        _add("hardware_profile", True, f"RAM={ram_s}, VRAM={vram_s}, recommended={tier_rec}")
    except Exception as exc:
        _add("hardware_profile", False, str(exc))

    try:
        du = shutil.disk_usage(str(cfg_dir))
        free_gb = du.free / (1024.0 ** 3)
        _add("disk_free", free_gb >= 10.0, f"{free_gb:.1f} GB free at {cfg_dir}")
    except Exception as exc:
        _add("disk_free", False, str(exc))

    try:
        from zelyr.engine.models_registry import default_models_md_path, parse_models_md

        md_path = default_models_md_path()
        tracked = parse_models_md(md_path)
        _add(
            "models_registry",
            md_path.is_file() and len(tracked) > 0,
            f"{len(tracked)} model(s) in {md_path.name}" if md_path.is_file() else "MODELS.md missing (run: zelyr router sync)",
        )
    except Exception as exc:
        _add("models_registry", False, str(exc))

    from zelyr.tool_registry import ToolRegistry

    try:
        tool_count = len(ToolRegistry().get_schemas())
        tools_ok = tool_count > 0
        tools_detail = f"{tool_count} tools registered"
    except Exception as exc:
        tools_ok = False
        tools_detail = str(exc)
    _add("tool_registry", tools_ok, tools_detail)

    try:
        from zelyr.engine.config_diagnostics import collect_ollama_cache_diagnostics

        cache_report = collect_ollama_cache_diagnostics(config=cfg, base_url=base_url)
        fa = cache_report.get("flash_attention") or {}
        kv = cache_report.get("kv_cache_type") or {}
        warm = cache_report.get("warm_prompt_eval") or {}
        cache_ok = bool(fa.get("ok", True) and kv.get("ok", True))
        warm_detail = (
            f"warm_prompt_eval={warm.get('warm_prompt_eval_ms')}ms"
            if warm.get("reachable")
            else f"warm_prompt_eval=unavailable ({warm.get('error')})"
        )
        _add(
            "ollama_kv_cache",
            cache_ok,
            f"flash_attention={fa.get('value') or 'unset'} "
            f"kv_cache_type={kv.get('value') or 'unset'} {warm_detail}",
        )
        if not cache_ok and cache_report.get("recommendations"):
            checks[-1]["recommendations"] = list(cache_report.get("recommendations") or [])
    except Exception as exc:
        _add("ollama_kv_cache", False, f"diagnostics unavailable: {exc}")

    subsystems: Dict[str, Any] = {
        "memory": {"used_chars": 0, "budget_chars": 2000, "pct_used": 0.0},
        "skills": {"count": 0},
        "routines": {"total": 0, "enabled": 0, "recent_failures": 0},
        "mcp_servers": {"configured": 0, "names": []},
        "pty_sessions": {"active": 0},
        "autonomy": {
            "soul_present": False,
            "heartbeat_present": False,
            "workflow_count": 0,
            "active_goals": 0,
            "pending_approvals": 0,
            "checkpoint_count": 0,
            "remote_channels": {},
            "configured_channels": [],
        },
    }

    try:
        from zelyr.engine.skills_and_memory import (
            build_context_snapshot,
            collect_subsystem_telemetry,
        )

        snapshot = build_context_snapshot(config=cfg, config_dir=cfg_dir)
        ctx = snapshot["context"]
        mem = snapshot["memory"]
        kv = snapshot["kv_cache"]
        _add(
            "context_kv_cache",
            True,
            f"preset={snapshot['active_preset'] or 'custom'} "
            f"model={snapshot['model']} ctx={snapshot['num_ctx']:,} "
            f"used~{ctx['total_estimated_tokens']:,} ({ctx['pct_context_used']:.0f}%) "
            f"KV={'warm' if kv['cache_warm'] else 'cold'} "
            f"MEMORY.md={mem['used_chars']}/{mem['max_chars']} "
            f"skills={snapshot['skills']['count']} mcp={snapshot['mcp_servers']['count']}",
        )
        subsystems = collect_subsystem_telemetry(config_dir=cfg_dir, config=cfg)
    except Exception as exc:
        _add("context_kv_cache", False, f"snapshot unavailable: {exc}")

    passed = all(c["success"] for c in checks)
    if want_json:
        print(
            json.dumps(
                {
                    "ready": passed,
                    "checks": checks,
                    "fixes_applied": fixes_applied,
                    "subsystems": subsystems,
                    **subsystems,
                },
                indent=2,
            )
        )
        return

    from rich.table import Table
    import rich.box

    table = Table(
        title="Zelyr Everyday Readiness",
        box=rich.box.ROUNDED,
        border_style="#3b4261",
        header_style="#7dcfff bold",
    )
    table.add_column("Check", style="#a9b1d6 bold")
    table.add_column("Status", justify="center")
    table.add_column("Details", style="#c0caf5")
    for c in checks:
        badge = "[#9ece6a bold]PASS[/#9ece6a bold]" if c["success"] else "[#f7768e bold]FAIL[/#f7768e bold]"
        table.add_row(c["check"], badge, c["detail"])
    _console.print()
    _console.print(table)

    mem_sub = subsystems["memory"]
    rt_sub = subsystems["routines"]
    mcp_sub = subsystems["mcp_servers"]
    mcp_names_lbl = ", ".join(mcp_sub["names"][:6]) or "none"
    auto_sub = subsystems.get("autonomy") or {}
    autonomy_channels = auto_sub.get("configured_channels") or []
    autonomy_channel_lbl = ", ".join(str(name) for name in autonomy_channels) or "none"
    _panel(
        "Subsystem Telemetry",
        f"  [cyan]MEMORY.md:[/cyan]    {mem_sub['used_chars']:,}/{mem_sub['budget_chars']:,} chars ({mem_sub['pct_used']:.0f}%)\n"
        f"  [cyan]Skills:[/cyan]       {subsystems['skills']['count']} discovered\n"
        f"  [cyan]Routines:[/cyan]     {rt_sub['enabled']}/{rt_sub['total']} enabled · {rt_sub['recent_failures']} recent failure(s)\n"
        f"  [cyan]MCP Servers:[/cyan]  {mcp_sub['configured']} configured ({mcp_names_lbl})\n"
        f"  [cyan]PTY Sessions:[/cyan] {subsystems['pty_sessions']['active']} active\n"
        f"  [cyan]Autonomy:[/cyan]     SOUL={'yes' if auto_sub.get('soul_present') else 'no'} · "
        f"HEARTBEAT={'yes' if auto_sub.get('heartbeat_present') else 'no'} · "
        f"{auto_sub.get('workflow_count', 0)} workflow(s) · "
        f"{auto_sub.get('active_goals', 0)} active goal(s) · "
        f"{auto_sub.get('pending_approvals', 0)} approval(s) · "
        f"{auto_sub.get('checkpoint_count', 0)} checkpoint(s)\n"
        f"  [cyan]Remote:[/cyan]      {autonomy_channel_lbl}",
        style="bold cyan",
    )

    if bool((subsystems.get("rust_accel") or {}).get("fast_cli_stale")):
        _console.print()
        _console.print(
            "[yellow bold]Warning:[/yellow bold] zelyr-fast source is newer than the compiled binary.\n"
            "  Rebuild with: cargo build --release --manifest-path rust/zelyr-fast/Cargo.toml "
            "&& zelyr waybar --install-bin"
        )

    if want_fix:
        _console.print()
        if fixes_applied:
            _console.print("[#9ece6a bold]Auto-remediation applied:[/#9ece6a bold]")
            for item in fixes_applied:
                _console.print(f"  - {item}")
        else:
            _console.print("[#9ece6a]Auto-remediation: no local issues found.[/#9ece6a]")
    _console.print()
    if not passed:
        sys.exit(1)


def cmd_preset(args: argparse.Namespace) -> None:
    """List, inspect, or switch model/hardware presets (`list`, `show`, `use`) lazily."""
    from zelyr.config import ZelyrConfig, format_num_ctx_short, get_config_dir

    preset_cmd = getattr(args, "preset_cmd", None) or "list"
    want_json = bool(getattr(args, "json", False))

    cfg_dir = Path(get_config_dir()).expanduser()
    cfg_path = cfg_dir / "config.json"
    cfg = ZelyrConfig.load(cfg_path) if cfg_path.is_file() else ZelyrConfig()
    presets = dict(getattr(cfg, "model_presets", {}) or {})
    active = str(getattr(cfg, "active_preset", "") or "")

    if preset_cmd in ("list", "ls"):
        items = [
            {
                "name": pname,
                "active": pname == active,
                "provider": str((entry or {}).get("provider", "ollama")),
                "model": str((entry or {}).get("model", "")),
                "num_ctx": int((entry or {}).get("ollama_num_ctx", 32768)),
                "ollama_base_url": str((entry or {}).get("ollama_base_url", "")),
            }
            for pname, entry in sorted(presets.items())
        ]
        if want_json:
            print(
                json.dumps(
                    {
                        "active_preset": active,
                        "count": len(items),
                        "presets": items,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return
        if not items:
            _print("[dim]No model presets configured.[/dim]")
            return
        if _RICH and _console:
            from rich.table import Table

            table = Table(title="Model & Context Presets", box=box.ROUNDED)
            table.add_column("", justify="center", width=2)
            table.add_column("Name", style="bold cyan", no_wrap=True)
            table.add_column("Provider", style="dim")
            table.add_column("Model", style="yellow")
            table.add_column("Context", justify="right", style="magenta")
            table.add_column("Endpoint", style="green")
            for item in items:
                table.add_row(
                    "*" if item["active"] else "",
                    item["name"],
                    item["provider"],
                    item["model"],
                    format_num_ctx_short(item["num_ctx"]),
                    item["ollama_base_url"],
                )
            _console.print(table)
        else:
            for item in items:
                mark = "*" if item["active"] else " "
                print(
                    f"{mark} {item['name']:<14} {item['provider']} / {item['model']} "
                    f"({format_num_ctx_short(item['num_ctx'])}) @ {item['ollama_base_url']}"
                )
        return

    if preset_cmd == "show":
        eff_ctx = (
            cfg.get_effective_num_ctx()
            if hasattr(cfg, "get_effective_num_ctx")
            else int(getattr(cfg, "ollama_num_ctx", 32768))
        )
        payload = {
            "active_preset": active,
            "provider": str(getattr(cfg, "provider", "ollama")),
            "model": str(getattr(cfg, "ollama_model", "")),
            "num_ctx": int(eff_ctx),
            "ollama_base_url": str(getattr(cfg, "ollama_base_url", "")),
        }
        if want_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return
        _print(
            f"[bold cyan]Active Preset:[/bold cyan] {payload['active_preset'] or 'custom'} · "
            f"{payload['provider']} / {payload['model']} "
            f"({format_num_ctx_short(payload['num_ctx'])}) @ {payload['ollama_base_url']}"
        )
        return

    if preset_cmd == "use":
        target_name = str(getattr(args, "name", "") or "").strip()
        try:
            applied = cfg.apply_model_preset(target_name, persist=False)
            from zelyr.tools.mcp_client import _load_raw_config_json, _write_raw_config_json

            raw_data = _load_raw_config_json(cfg_path) if cfg_path.is_file() else {}
            raw_data["active_preset"] = cfg.active_preset
            raw_data["provider"] = cfg.provider
            raw_data["ollama_model"] = cfg.ollama_model
            raw_data["ollama_base_url"] = cfg.ollama_base_url
            raw_data["ollama_num_ctx"] = cfg.ollama_num_ctx
            _write_raw_config_json(cfg_path, raw_data)
        except (ValueError, KeyError, OSError) as exc:
            _routine_error(args, str(exc))
            return

        payload = {
            "ok": True,
            "active_preset": cfg.active_preset,
            "provider": applied["provider"],
            "model": applied["model"],
            "num_ctx": int(applied["ollama_num_ctx"]),
            "ollama_base_url": applied["ollama_base_url"],
            "config_path": str(cfg_path),
        }
        if want_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return
        _print(
            f"[green]✓[/green] Activated preset [bold]{cfg.active_preset}[/bold] "
            f"({applied['provider']} / {applied['model']} · {format_num_ctx_short(applied['ollama_num_ctx'])}) -> {cfg_path}"
        )
        return

    _print("[yellow]Usage: zelyr preset [list|show|use <name>] [--json][/yellow]")


def cmd_env(args: argparse.Namespace) -> None:
    """Inspect the structured runtime environment manifest via the CLI."""
    from zelyr.engine.environment import RuntimeEnvironmentManifest
    from zelyr.tool_registry import ToolRegistry

    caller_ring = getattr(args, "caller_ring", None)
    allowed_raw = getattr(args, "allowed_tools", None)
    allowed_tools = (
        [item.strip() for item in allowed_raw.split(",") if item.strip()]
        if isinstance(allowed_raw, str) and allowed_raw.strip()
        else None
    )
    probe_services = not getattr(args, "no_probe", False)
    probe_timeout = float(getattr(args, "timeout", 0.5) or 0.5)
    refresh = bool(getattr(args, "refresh", False))

    registry = ToolRegistry()
    for builtin_id in registry.get_builtin_tools():
        registry.get_tool(builtin_id)

    if getattr(args, "compact", False):
        block = RuntimeEnvironmentManifest.build_manifest_block(
            tool_registry=registry,
            caller_ring=caller_ring,
            allowed_tools=allowed_tools,
        )
        print(block)
        return

    manifest = RuntimeEnvironmentManifest.collect_manifest(
        tool_registry=registry,
        caller_ring=caller_ring,
        allowed_tools=allowed_tools,
        probe_services=probe_services,
        probe_timeout=probe_timeout,
        refresh=refresh,
    )
    compat_report = None
    if getattr(args, "model_check", False):
        from zelyr.engine.model_compatibility import (
            check_model_compatibility,
            format_model_compatibility_report,
        )

        compat_report = check_model_compatibility(
            probe=probe_services,
            timeout=probe_timeout,
        )
        if isinstance(manifest, dict):
            manifest = dict(manifest)
            manifest["model_compatibility"] = compat_report.to_dict()

    if getattr(args, "json", False):
        print(json.dumps(manifest, indent=2))
        return

    report = RuntimeEnvironmentManifest.format_diagnostic_report(manifest)
    print(report)
    if compat_report is not None:
        print()
        print(format_model_compatibility_report(compat_report))


def _open_cli_ledger(db_path: Optional[str]) -> tuple[Any, bool]:
    """Open ledger instance lazily for CLI diagnostics commands."""
    from zelyr.engine.execution_ledger import CentralExecutionLedger, get_default_central_ledger

    if db_path:
        return CentralExecutionLedger(db_path=db_path, raise_on_persistence_error=False), True
    return get_default_central_ledger(), False


def cmd_executions(args: argparse.Namespace) -> None:
    """List recent persistent execution ledger records (or interrupted/resumable tasks)."""
    import datetime

    ledger, owns_conn = _open_cli_ledger(getattr(args, "db_path", None))
    try:
        only_resumable = bool(getattr(args, "resumable", False))
        if only_resumable:
            from zelyr.engine.checkpoint import CheckpointManager

            records = ledger.list_resumable_executions(limit=int(getattr(args, "limit", 20) or 20))
            assessed = []
            for r in records:
                a = CheckpointManager.assess_resume(ledger, r.execution_id, verify_outcomes=False)
                assessed.append((r, a))
            if getattr(args, "json", False):
                payload = {
                    "count": len(assessed),
                    "db_path": str(ledger.db_path),
                    "persistence_errors": ledger.get_persistence_errors(),
                    "resumable_tasks": [
                        {
                            **r.to_dict(),
                            "checkpoint_id": a.checkpoint_id,
                            "checkpoint_version": a.checkpoint_version,
                            "resumability_status": a.resumability_status,
                            "can_resume": a.can_resume,
                            "requires_explicit_resume": a.requires_explicit_resume,
                            "pending_proposal_count": a.to_dict()["pending_proposal_count"],
                            "pending_actions": [p.to_dict() for p in a.pending_actions],
                            "blocking_reasons": a.blocking_reasons,
                            "warnings": a.warnings,
                        }
                        for r, a in assessed
                    ],
                }
                print(json.dumps(payload, indent=2))
                return
            if not assessed:
                print("No interrupted or resumable tasks found.")
                return
            print(f"Interrupted / Resumable Tasks ({ledger.db_path}) — {len(assessed)} record(s):")
            for r, a in assessed:
                ts_str = datetime.datetime.fromtimestamp(r.updated_at).strftime("%Y-%m-%d %H:%M:%S")
                reason = (a.blocking_reasons[0] if a.blocking_reasons else (a.warnings[0] if a.warnings else "ready"))[:70]
                prompt_snip = (r.task_prompt or "").replace("\n", " ")[:48]
                pending_cnt = a.to_dict()["pending_proposal_count"]
                print(
                    f"  {r.execution_id}  status={r.status}  resume={a.resumability_status}  "
                    f"pending={pending_cnt}  cp={a.checkpoint_id or 'none'}  at={ts_str}  note={reason}  {prompt_snip}"
                )
            return

        records = ledger.list_executions(
            limit=int(getattr(args, "limit", 20) or 20),
            status=getattr(args, "status", None),
            tool_id=getattr(args, "tool", None),
            event_type=getattr(args, "event_type", None),
        )
        if getattr(args, "json", False):
            payload = {
                "count": len(records),
                "db_path": str(ledger.db_path),
                "persistence_errors": ledger.get_persistence_errors(),
                "executions": [r.to_dict() for r in records],
            }
            print(json.dumps(payload, indent=2))
            return

        if not records:
            print("No execution records found.")
            return

        print(f"Execution Ledger ({ledger.db_path}) — {len(records)} record(s):")
        for rec in records:
            ts_str = datetime.datetime.fromtimestamp(rec.created_at).strftime("%Y-%m-%d %H:%M:%S")
            prompt_snip = (rec.task_prompt or "").replace("\n", " ")[:60]
            print(
                f"  {rec.execution_id}  "
                f"status={rec.status}  "
                f"verify={rec.verification_status}  "
                f"events={rec.event_count}  "
                f"src={rec.source_component}  "
                f"at={ts_str}  "
                f"{prompt_snip}"
            )
    finally:
        if owns_conn:
            ledger.close()


def _resolve_policy_config_for_cli(args: argparse.Namespace) -> Any:
    """Resolve ExecutionPolicyConfig lazily from --config-path or default ZelyrConfig."""
    from pathlib import Path
    from zelyr.config import ZelyrConfig, get_config
    from zelyr.engine.execution_policy import ExecutionPolicyConfig

    cfg_path_arg = getattr(args, "config_path", None)
    if cfg_path_arg:
        cfg_path = Path(cfg_path_arg).expanduser()
        if not cfg_path.exists():
            print(f"Error: Config file not found: {cfg_path}", file=sys.stderr)
            sys.exit(1)
        try:
            z_cfg = ZelyrConfig.load(cfg_path)
        except Exception as exc:
            print(f"Error: Failed to load config file '{cfg_path}': {exc}", file=sys.stderr)
            sys.exit(1)
    else:
        z_cfg = get_config()

    pol_cfg = ExecutionPolicyConfig.from_zelyr_config(z_cfg)
    mode_override = getattr(args, "policy_mode", None)
    if mode_override:
        sources = dict(pol_cfg.config_sources)
        sources["policy_mode"] = "explicit:cli"
        pol_cfg = ExecutionPolicyConfig(
            policy_version=pol_cfg.policy_version,
            policy_mode=str(mode_override),
            risk_defaults=pol_cfg.risk_defaults,
            tool_overrides=pol_cfg.tool_overrides,
            resource_restrictions=pol_cfg.resource_restrictions,
            confirmation_ttl_seconds=pol_cfg.confirmation_ttl_seconds,
            max_confirmation_lifetime_seconds=pol_cfg.max_confirmation_lifetime_seconds,
            governor_strict_mode=pol_cfg.governor_strict_mode,
            config_sources=sources,
            _config_file_path=pol_cfg._config_file_path,
            _auth_mode_str=pol_cfg._auth_mode_str,
        )
    return pol_cfg


def cmd_policy(args: argparse.Namespace) -> None:
    """Inspect active execution policy, preview tool decisions, or query ledger policy history."""
    subcmd = getattr(args, "policy_cmd", None)
    if subcmd == "show":
        from zelyr.engine.execution_policy import (
            format_policy_configuration,
            inspect_policy_configuration,
        )

        pol_cfg = _resolve_policy_config_for_cli(args)
        view = inspect_policy_configuration(policy_config=pol_cfg)
        if getattr(args, "json", False):
            print(json.dumps(view, indent=2))
            return
        print(format_policy_configuration(view))
        return

    if subcmd == "explain":
        from zelyr.engine.execution_policy import (
            format_policy_explanation,
            preview_tool_policy,
        )

        pol_cfg = _resolve_policy_config_for_cli(args)
        allowed_raw = getattr(args, "allowed_tools", None)
        allowed_tools = (
            [t.strip() for t in str(allowed_raw).split(",") if t.strip()]
            if allowed_raw is not None
            else None
        )
        raw_args = getattr(args, "args", None)
        eff_args: Any = {} if raw_args is None else raw_args
        preview_res = preview_tool_policy(
            args.tool_id,
            eff_args,
            caller_ring=getattr(args, "caller_ring", None),
            allowed_tools=allowed_tools,
            workspace_root=getattr(args, "workspace_root", None),
            policy_config=pol_cfg,
            source_surface="cli_policy_explain",
        )
        if getattr(args, "json", False):
            print(json.dumps(preview_res.to_safe_dict(), indent=2))
            return
        print(format_policy_explanation(preview_res))
        return

    if subcmd == "history":
        import datetime
        from zelyr.engine.execution_policy import query_policy_history

        ledger, owns_conn = _open_cli_ledger(getattr(args, "db_path", None))
        try:
            hist = query_policy_history(
                ledger,
                limit=int(getattr(args, "limit", 20) or 20),
                outcome=getattr(args, "outcome", None),
                tool_id=getattr(args, "tool", None),
                execution_id=getattr(args, "execution_id", None),
            )
            if getattr(args, "json", False):
                print(json.dumps(hist, indent=2))
                if hist.get("persistence_errors"):
                    sys.exit(1)
                return

            if hist.get("persistence_errors"):
                for perr in hist["persistence_errors"]:
                    print(
                        f"Error: Ledger persistence failure ({perr.get('operation', 'query')}): {perr.get('error', 'unknown error')}",
                        file=sys.stderr,
                    )
                sys.exit(1)

            entries = hist.get("entries") or []
            if not entries:
                print("No policy authorization decisions recorded.")
                return

            print(f"Policy Authorization History ({hist.get('db_path')}) — {len(entries)} decision(s):")
            for entry in entries:
                ts_val = float(entry.get("timestamp") or 0.0)
                ts_str = datetime.datetime.fromtimestamp(ts_val).strftime("%Y-%m-%d %H:%M:%S")
                tags: List[str] = []
                if entry.get("legacy_metadata"):
                    tags.append("legacy")
                if entry.get("malformed_metadata"):
                    tags.append("malformed")
                tag_str = f" [{' '.join(tags)}]" if tags else ""
                print(
                    f"  {ts_str}  outcome={entry.get('outcome')}  tool={entry.get('tool_id')}  "
                    f"risk={entry.get('risk_level')}  stage={entry.get('precedence_stage')}  "
                    f"reason_code={entry.get('reason_code')}  exec={entry.get('execution_id')}  "
                    f"scope={entry.get('resource_scope')}{tag_str}"
                )
            return
        finally:
            if owns_conn:
                ledger.close()


def cmd_execution(args: argparse.Namespace) -> None:
    """Inspect a single execution record, ordered timeline, and optional checkpoint details."""
    import datetime

    exec_query = getattr(args, "execution_id", "")
    ledger, owns_conn = _open_cli_ledger(getattr(args, "db_path", None))
    try:
        record, matches = ledger.find_execution_by_prefix(exec_query)
        if record is None:
            if len(matches) > 1:
                sys.stderr.write(
                    f"Ambiguous execution ID prefix '{exec_query}': matched {', '.join(matches[:5])}\n"
                )
            else:
                sys.stderr.write(f"Execution '{exec_query}' not found.\n")
            sys.stderr.flush()
            sys.exit(1)

        if getattr(args, "graph", False):
            from zelyr.engine.checkpoint import CheckpointManager
            from zelyr.tool_registry import ToolRegistry

            assess_g = CheckpointManager.assess_resume(
                ledger,
                record.execution_id,
                tool_registry=ToolRegistry(),
                verify_outcomes=True,
            )
            if getattr(args, "json", False):
                from zelyr.engine.recovery import build_graph_recovery_overview

                print(
                    json.dumps(
                        {
                            "execution_id": record.execution_id,
                            "resumability_status": assess_g.resumability_status,
                            "can_resume": assess_g.can_resume,
                            "task_graph": assess_g.task_graph.to_dict() if assess_g.task_graph is not None else None,
                            "recovery_overview": (
                                build_graph_recovery_overview(assess_g.task_graph)
                                if assess_g.task_graph is not None
                                else None
                            ),
                        },
                        indent=2,
                    )
                )
            else:
                _print_task_graph_view(assess_g, empty_notice=f"No task dependency graph recorded for execution '{record.execution_id}'.")
            return

        if getattr(args, "diagnose", False):
            _print_execution_diagnostics(
                ledger,
                record.execution_id,
                verify=bool(getattr(args, "verify", False)),
                output_json=bool(getattr(args, "json", False)),
            )
            return

        if getattr(args, "metrics", False):
            from zelyr.engine.observability import collect_execution_metrics, format_observability_summary

            metrics = collect_execution_metrics(ledger, record.execution_id)
            if getattr(args, "json", False):
                print(json.dumps(metrics, indent=2))
                if metrics.get("persistence_errors"):
                    sys.exit(1)
                return
            print(format_observability_summary(metrics))
            if metrics.get("persistence_errors"):
                sys.exit(1)
            return

        if getattr(args, "checkpoint", False):
            _print_checkpoint_assessment(ledger, record.execution_id, output_json=bool(getattr(args, "json", False)))
            return

        summary = ledger.get_execution_summary(
            record.execution_id,
            event_type=getattr(args, "event_type", None),
            tool_id=getattr(args, "tool", None),
        )
        if summary is None:
            sys.stderr.write(f"Execution '{record.execution_id}' not found.\n")
            sys.stderr.flush()
            sys.exit(1)

        if getattr(args, "json", False):
            try:
                from zelyr.engine.checkpoint import CheckpointManager

                assess_sum = CheckpointManager.assess_resume(ledger, record.execution_id, verify_outcomes=False)
                if assess_sum.task_graph is not None:
                    summary["task_graph"] = assess_sum.task_graph.to_dict()
            except Exception:
                pass
            print(json.dumps(summary, indent=2))
            return

        rec_d = summary["execution"]
        created_str = datetime.datetime.fromtimestamp(rec_d["created_at"]).strftime("%Y-%m-%d %H:%M:%S")
        print(f"Execution:           {rec_d['execution_id']}")
        print(f"Status:              {rec_d['status']}")
        print(f"Verification Status: {rec_d['verification_status']}")
        print(f"Source Component:    {rec_d['source_component']}")
        print(f"Created At:          {created_str}")
        if rec_d.get("caller_ring") is not None:
            print(f"Caller Ring:         {rec_d['caller_ring']}")
        if rec_d.get("task_local_scoped"):
            print("Task Local Scoped:   true")
        if rec_d.get("task_prompt"):
            print(f"Task Prompt:         {rec_d['task_prompt']}")
        if rec_d.get("final_summary"):
            print(f"Final Summary:       {rec_d['final_summary']}")
        if rec_d.get("error"):
            print(f"Error:               {rec_d['error']}")
        if summary["tools_used"]:
            print(f"Tools Used:          {', '.join(summary['tools_used'])}")
        if summary["external_tools"]:
            ext_desc = ", ".join(
                f"{e['tool_id']} ({e.get('source_type')}:{e.get('source_id')})"
                for e in summary["external_tools"]
            )
            print(f"External Tools:      {ext_desc}")
        if summary["persistence_errors"]:
            print(f"Persistence Errors:  {len(summary['persistence_errors'])}")
        events = summary["events"]
        print(f"Events ({len(events)}):")
        for ev in events:
            t_str = datetime.datetime.fromtimestamp(ev["timestamp"]).strftime("%H:%M:%S.%f")[:-3]
            ext_tag = f" [ext:{ev['source_id']}]" if ev.get("is_external") else ""
            tool_part = f" tool={ev['tool_id']}" if ev.get("tool_id") else ""
            flags = []
            if ev.get("redacted"):
                flags.append("redacted")
            if ev.get("truncated"):
                flags.append("truncated")
            flag_str = f" ({','.join(flags)})" if flags else ""
            print(
                f"  #{ev['sequence_number']:03d} [{t_str}] {ev['event_type']} "
                f"status={ev['status']}{tool_part}{ext_tag}{flag_str}"
            )
    finally:
        if owns_conn:
            ledger.close()


def _print_execution_diagnostics(
    ledger: Any,
    execution_id: str,
    *,
    verify: bool = False,
    output_json: bool = False,
) -> None:
    """Render read-only end-to-end execution lifecycle diagnostics in JSON or text form."""
    from zelyr.engine.diagnostics import (
        diagnose_execution_lifecycle,
        format_execution_lifecycle_report,
    )

    tool_reg = None
    if verify:
        from zelyr.tool_registry import ToolRegistry

        tool_reg = ToolRegistry()

    report = diagnose_execution_lifecycle(
        ledger,
        execution_id,
        verify_outcomes=verify,
        tool_registry=tool_reg,
    )
    if output_json:
        print(json.dumps(report.to_dict(), indent=2))
        if report.persistence_errors or not report.found:
            sys.exit(1)
        return
    print(format_execution_lifecycle_report(report))
    if report.persistence_errors or not report.found:
        sys.exit(1)


def cmd_browser(args: argparse.Namespace) -> None:
    """Install, uninstall, inspect, or list tabs via Zelyr's Browser Native Messaging host."""
    from pathlib import Path
    from zelyr.tools.browser_native_host import (
        get_live_browser_status,
        install_native_messaging_host,
        list_connected_browser_tabs,
        uninstall_native_messaging_host,
    )

    sub = getattr(args, "browser_cmd", None)
    browser_name = getattr(args, "browser", "chromium") or "chromium"
    user_data_dir = Path(args.user_data_dir) if getattr(args, "user_data_dir", None) else None
    output_json = bool(getattr(args, "json", False))

    if sub == "detect":
        from zelyr.tools.browser_extension import detect_installed_browsers

        browsers = detect_installed_browsers()
        if output_json:
            print(json.dumps({"browsers": browsers}, indent=2))
        else:
            for item in browsers:
                state = f"found ({item['binary']})" if item["installed"] else "not found"
                print(f"  {item['browser']:<10} [{item['family']:<8}] {state}")
        return

    if sub == "install":
        from zelyr.tools.browser_extension import install_browser_bridge

        try:
            res = install_browser_bridge(
                browser=browser_name,
                launch=bool(getattr(args, "launch", False)),
            )
        except (ValueError, OSError) as exc:
            if output_json:
                print(json.dumps({"success": False, "error": str(exc)}, indent=2))
            else:
                print(f"Browser install failed: {exc}", file=sys.stderr)
            sys.exit(1)
        if output_json:
            print(json.dumps(res, indent=2))
        else:
            print(f"Zelyr Browser Bridge install guide ({res['browser']} / {res['family']}):")
            if res["binary"]:
                print(f"  Binary:        {res['binary']}")
            if res["family"] == "gecko":
                print(f"  XPI Package:   {res['xpi_path']}")
            else:
                print(f"  Extension Dir: {res['extension_dir']}")
            if res["launched"]:
                print("  Status:        Launched browser.")
            print("  Steps:")
            for idx, step in enumerate(res["steps"], 1):
                print(f"    {idx}. {step}")
            if res["mv3_notes"]:
                print("  Chromium MV3 Notes:")
                for note in res["mv3_notes"]:
                    print(f"    - {note}")
        return

    if sub == "token":
        from zelyr.tools.browser_extension import default_bridge_token_path, get_or_create_bridge_token

        token_path = default_bridge_token_path()
        token = get_or_create_bridge_token(token_path=token_path)
        if output_json:
            print(json.dumps({"token_path": str(token_path), "token": token}, indent=2))
        else:
            print(token)
        return

    if sub == "package":
        import importlib.util

        script_path = Path(__file__).resolve().parents[2] / "scripts" / "package_extension.py"
        if not script_path.is_file():
            err_msg = f"Extension packager script not found at {script_path}"
            if output_json:
                print(json.dumps({"success": False, "error": err_msg}, indent=2))
            else:
                print(err_msg, file=sys.stderr)
            sys.exit(1)
        spec = importlib.util.spec_from_file_location("zelyr_package_extension", script_path)
        mod = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        spec.loader.exec_module(mod)
        out_path = Path(args.out) if getattr(args, "out", None) else None
        try:
            info = mod.package_extension(out_path=out_path, also_zip=bool(getattr(args, "zip", False)))
        except (FileNotFoundError, RuntimeError, OSError, ValueError) as exc:
            if output_json:
                print(json.dumps({"success": False, "error": str(exc)}, indent=2))
            else:
                print(f"Extension packaging failed: {exc}", file=sys.stderr)
            sys.exit(1)
        if output_json:
            print(json.dumps(info, indent=2))
        else:
            print(mod.format_install_report(info))
        return

    if sub == "install-host":
        allowed_hosts = None
        if getattr(args, "allowed_hosts", None):
            allowed_hosts = [h.strip() for h in str(args.allowed_hosts).split(",") if h.strip()]
        try:
            res = install_native_messaging_host(
                browser=browser_name,
                extension_id=getattr(args, "extension_id", None),
                user_data_dir=user_data_dir,
                allowed_hosts=allowed_hosts,
            )
        except (ValueError, PermissionError, OSError) as exc:
            if output_json:
                print(json.dumps({"success": False, "error": str(exc)}, indent=2))
            else:
                sys.stderr.write(f"Error installing Native Messaging host: {exc}\n")
            sys.exit(1)
        if output_json:
            print(json.dumps(res, indent=2))
        else:
            print(f"Installed Native Messaging host '{res['host_name']}' ({res['browser']}):")
            print(f"  Extension Dir:   {res['extension_dir']}")
            print(f"  Extension ID:    {res['extension_id']}")
            print(f"  Allowed Origins: {', '.join(res['allowed_origins'])}")
            print(f"  Manifest Path:   {res['manifest_path']} ({res['manifest_mode']})")
            print(f"  Launcher Path:   {res['launcher_path']} ({res['launcher_mode']})")
        return

    if sub == "uninstall-host":
        try:
            res = uninstall_native_messaging_host(
                browser=browser_name,
                user_data_dir=user_data_dir,
                remove_launcher=not bool(getattr(args, "keep_launcher", False)),
            )
        except (ValueError, PermissionError, OSError) as exc:
            if output_json:
                print(json.dumps({"success": False, "error": str(exc)}, indent=2))
            else:
                sys.stderr.write(f"Error uninstalling Native Messaging host: {exc}\n")
            sys.exit(1)
        if output_json:
            print(json.dumps(res, indent=2))
        else:
            print(f"Native Messaging host uninstall ({res['browser']}): {res['status']}")
            print(f"  Manifest removed: {res['removed_manifest']} ({res['manifest_path']})")
            print(f"  Launcher removed: {res['removed_launcher']} ({res['launcher_path']})")
        return

    if sub == "tabs":
        res = asyncio.run(list_connected_browser_tabs())
        if output_json:
            print(json.dumps(res, indent=2))
            if not res.get("success"):
                sys.exit(1)
            return
        if not res.get("success"):
            sys.stderr.write(f"Cannot list browser tabs: {res.get('error')}\n")
            sys.exit(1)
        tabs = res.get("tabs") or []
        print(f"Open Browser Tabs ({len(tabs)} via {res.get('transport')}):")
        for t in tabs:
            marker = "*" if t.get("active") else " "
            print(f"  {marker} [{t.get('id')}] {t.get('title') or '(untitled)'} — {t.get('url') or ''}")
        return

    status = asyncio.run(get_live_browser_status(browser=browser_name, user_data_dir=user_data_dir))
    if output_json:
        print(json.dumps(status, indent=2))
        return
    print(f"Browser Native Host Status ({status['host_name']} — {status['browser']}):")
    print(f"  Extension Dir:      {status['extension_dir']} (installed={status['extension_exists']})")
    print(f"  Unpacked Ext ID:    {status['extension_id']}")
    print(f"  Host Manifest:      {status['manifest_path']} (state={status['install_state']})")
    if status.get("validation_errors"):
        for err in status["validation_errors"]:
            print(f"    ! {err}")
    print(f"  Allowed Origins:    {status['allowed_origins'] or '(none)'}")
    print(f"  Native IPC Socket:  {status['socket_path']} (active={status['socket_present']})")
    print(f"  Connection State:   {status['connection_state']}" + (
        f" (transport={status['connected_transport']}, origin={status['connected_origin'] or 'unknown'}, ext={status['connected_extension_id'] or 'unknown'}, tabs={status['tabs_count']})"
        if status["connection_state"] == "connected"
        else ""
    ))
    if status["connection_state"] != "connected":
        print(f"  Next Step:          {status['repair_hint']}")
    print(f"  Uninstall:          {status['uninstall_hint']}")


def cmd_diagnose(args: argparse.Namespace) -> None:
    """Run read-only end-to-end execution lifecycle diagnostics for an execution ID or prefix."""
    exec_query = getattr(args, "execution_id", "")
    ledger, owns_conn = _open_cli_ledger(getattr(args, "db_path", None))
    try:
        record, matches = ledger.find_execution_by_prefix(exec_query)
        if record is None:
            perrs = ledger.get_persistence_errors() if hasattr(ledger, "get_persistence_errors") else []
            msg = (
                f"Ambiguous execution ID prefix '{exec_query}': matched {', '.join(matches[:5])}"
                if len(matches) > 1
                else f"Execution '{exec_query}' not found."
            )
            if perrs:
                msg = f"{msg} (persistence error: {perrs[-1].get('error', 'database error')})"
            if getattr(args, "json", False):
                print(json.dumps({"found": False, "execution_id": exec_query, "error": msg, "persistence_errors": perrs}, indent=2))
            else:
                sys.stderr.write(msg + "\n")
                sys.stderr.flush()
            sys.exit(1)

        _print_execution_diagnostics(
            ledger,
            record.execution_id,
            verify=bool(getattr(args, "verify", False)),
            output_json=bool(getattr(args, "json", False)),
        )
    finally:
        if owns_conn:
            ledger.close()


def cmd_metrics(args: argparse.Namespace) -> None:
    """Summarize measured execution performance & policy observability metrics."""
    from zelyr.engine.observability import (
        collect_execution_metrics,
        collect_fleet_observability,
        format_observability_summary,
    )

    exec_query = getattr(args, "execution_id", None)
    ledger, owns_conn = _open_cli_ledger(getattr(args, "db_path", None))
    try:
        if exec_query:
            record, matches = ledger.find_execution_by_prefix(exec_query)
            if record is None:
                perrs = ledger.get_persistence_errors() if hasattr(ledger, "get_persistence_errors") else []
                msg = (
                    f"Ambiguous execution ID prefix '{exec_query}': matched {', '.join(matches[:5])}"
                    if len(matches) > 1
                    else f"Execution '{exec_query}' not found."
                )
                if getattr(args, "json", False):
                    print(json.dumps({"found": False, "execution_id": exec_query, "error": msg, "persistence_errors": perrs}, indent=2))
                else:
                    sys.stderr.write(msg + "\n")
                    sys.stderr.flush()
                sys.exit(1)
            summary = collect_execution_metrics(ledger, record.execution_id)
        else:
            summary = collect_fleet_observability(ledger, limit=int(getattr(args, "limit", 20) or 20))

        if getattr(args, "json", False):
            print(json.dumps(summary, indent=2))
            if summary.get("persistence_errors"):
                sys.exit(1)
            return
        print(format_observability_summary(summary))
        if summary.get("persistence_errors"):
            for perr in summary["persistence_errors"]:
                sys.stderr.write(f"Persistence error: {perr.get('error', 'database error')}\n")
            sys.stderr.flush()
            sys.exit(1)
    finally:
        if owns_conn:
            ledger.close()


def cmd_config(args: argparse.Namespace) -> None:
    """Inspect and validate effective Zelyr configuration, sources, unknown keys, and ranges."""
    from zelyr.engine.config_diagnostics import (
        diagnose_configuration,
        format_configuration_diagnostics,
    )

    report = diagnose_configuration(config_path=getattr(args, "config_path", None))
    subcmd = getattr(args, "config_cmd", None) or "show"
    strict = bool(getattr(args, "strict", False)) or (subcmd == "validate")

    if getattr(args, "json", False):
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(format_configuration_diagnostics(report))

    if report.parse_error or not report.valid:
        sys.exit(1)
    if strict and (report.validation_issues or report.unknown_keys):
        sys.exit(1)


def cmd_model(args: argparse.Namespace) -> None:
    """Assess model and provider compatibility for a Zelyr workflow."""
    from zelyr.engine.environment import CapabilityStatus
    from zelyr.engine.model_compatibility import (
        check_model_compatibility,
        format_model_compatibility_report,
    )

    try:
        report = check_model_compatibility(
            model=getattr(args, "model", None),
            base_url=getattr(args, "base_url", None),
            workflow=str(getattr(args, "workflow", None) or "planned_graph"),
            probe=not bool(getattr(args, "no_probe", False)),
            timeout=float(getattr(args, "timeout", 2.0) or 2.0),
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)

    if getattr(args, "json", False):
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(format_model_compatibility_report(report))

    if report.overall_status == CapabilityStatus.UNAVAILABLE.value or report.workflow_compatible is False:
        sys.exit(1)
    if getattr(args, "strict", False) and (
        report.overall_status != CapabilityStatus.AVAILABLE.value or report.workflow_compatible is not True
    ):
        sys.exit(1)


def _print_task_graph_view(assessment: Any, *, empty_notice: Optional[str] = None) -> None:
    """Render readable dependency-aware task graph summary, nodes, edges, and blockers."""
    tg = getattr(assessment, "task_graph", None)
    if tg is None:
        if empty_notice:
            print(empty_notice)
        return
    g_sum = tg.summary or {}
    next_node = tg.get_next_eligible_node() if hasattr(tg, "get_next_eligible_node") else None
    max_conc = getattr(tg, "max_concurrency", 1)
    running_nodes = (
        tg.get_running_nodes()
        if hasattr(tg, "get_running_nodes")
        else [n for n in tg.nodes if n.execution_status == "running"]
    )
    ready_nodes = (
        tg.get_ready_nodes()
        if hasattr(tg, "get_ready_nodes")
        else [n for n in tg.nodes if n.execution_status == "ready" and getattr(n, "reserved_by", None) is None]
    )
    print(f"Task Graph:          {tg.graph_id} (v{tg.graph_version}, status={tg.status})")
    print(f"Max Concurrency:     {max_conc}")
    if tg.objective:
        print(f"Graph Objective:     {tg.objective}")
    print(
        f"Graph Summary:       verified={g_sum.get('completed_verified_count', 0)}/{g_sum.get('total_nodes', len(tg.nodes))} "
        f"unverified={g_sum.get('completed_unverified_count', 0)} "
        f"ready={g_sum.get('ready_count', 0)} pending={g_sum.get('pending_count', 0)} "
        f"running={g_sum.get('running_count', 0)} failed={g_sum.get('failed_count', 0)} "
        f"blocked={g_sum.get('blocked_count', 0)} cancelled={g_sum.get('cancelled_count', 0)}"
    )
    running_desc = (
        ", ".join(f"{n.node_id}(owner={getattr(n, 'reserved_by', None) or 'unowned'})" for n in running_nodes)
        if running_nodes
        else "none"
    )
    ready_desc = ", ".join(n.node_id for n in ready_nodes) if ready_nodes else "none"
    print(f"Running Nodes:       {running_desc}")
    print(f"Ready Nodes:         {ready_desc}")
    print(f"Next Eligible Node:  {next_node.node_id if next_node is not None else 'none'}")
    try:
        from zelyr.planning.compiler import _compute_parallel_batches

        waves = _compute_parallel_batches(tg)
        if waves:
            wave_parts = [
                f"W{i + 1}[{','.join(w)}]{'(parallel)' if len(w) > 1 else ''}"
                for i, w in enumerate(waves)
            ]
            print(f"Execution Waves:     {' -> '.join(wave_parts)}")
    except Exception:
        pass
    active_res = getattr(tg, "active_reservations", None) or {}
    if active_res:
        print(f"Active Reservations ({len(active_res)}):")
        for rnid, rinfo in sorted(active_res.items()):
            r_owner = rinfo.get("owner_id", "-") if isinstance(rinfo, dict) else "-"
            r_id = rinfo.get("reservation_id", "-") if isinstance(rinfo, dict) else "-"
            r_locks = ",".join(rinfo.get("resources") or []) if isinstance(rinfo, dict) else ""
            lock_s = f" locks=[{r_locks}]" if r_locks else ""
            print(f"  - {rnid}: owner={r_owner} reservation={r_id}{lock_s}")
    if tg.nodes:
        print(f"Nodes ({len(tg.nodes)}):")
        for node in tg.nodes:
            deps = ",".join(node.dependency_ids) if node.dependency_ids else "-"
            props = ",".join(node.proposal_ids) if node.proposal_ids else "-"
            owner_s = f" owner={node.reserved_by}" if getattr(node, "reserved_by", None) else ""
            c_res = getattr(node, "conflict_resources", None) or []
            locks_s = f" locks=[{','.join(c_res)}]" if c_res else ""
            ver_req_s = f" verify_req={node.verification_requirement}" if getattr(node, "verification_requirement", None) else ""
            exp_out_s = f" outcome={node.expected_outcome!r}" if getattr(node, "expected_outcome", None) else ""
            rs = getattr(node, "recovery_state", None) or {}
            rec_s = ""
            if isinstance(rs, dict) and rs:
                att_c = int(rs.get("attempt_count") or 0)
                max_a = rs.get("max_attempts")
                att_str = f"{att_c}/{max_a}" if max_a is not None else str(att_c)
                rec_st = rs.get("recovery_status") or "-"
                rec_dec = rs.get("recovery_decision") or "-"
                nxt_act = rs.get("next_recovery_action") or "-"
                rec_s = f" rec_status={rec_st} decision={rec_dec} attempts={att_str} next_action={nxt_act}"
            blk = f" reason={node.blocked_reason}" if node.blocked_reason else ""
            fail = f" err={(node.failure_info or {}).get('error')}" if node.failure_info and not blk else ""
            print(
                f"  - [{node.order_index}] {node.node_id} exec={node.execution_status} "
                f"verify={node.verification_status}{owner_s}{locks_s} proposals=[{props}] deps=[{deps}] "
                f"desc={node.description!r}{exp_out_s}{ver_req_s}{rec_s}{blk}{fail}"
            )
    from zelyr.engine.recovery import build_graph_recovery_overview

    rec_ov = build_graph_recovery_overview(tg)
    blocked_nodes = tg.get_blocked_nodes() if hasattr(tg, "get_blocked_nodes") else []
    if blocked_nodes:
        print("Blocked Nodes:")
        for bn in blocked_nodes:
            deps_str = ",".join(bn.dependency_ids) if bn.dependency_ids else "-"
            print(f"  - {bn.node_id} (deps=[{deps_str}]): {bn.blocked_reason or 'blocked'}")
    failed_nodes = tg.get_failed_nodes() if hasattr(tg, "get_failed_nodes") else []
    if failed_nodes:
        print("Failed Prerequisites:")
        for fn in failed_nodes:
            rs = getattr(fn, "recovery_state", None) or {}
            err_s = (fn.failure_info or {}).get("error") or fn.blocked_reason or "failed"
            att_c = int(rs.get("attempt_count") or 0) if isinstance(rs, dict) else 0
            rec_st = rs.get("recovery_status") if isinstance(rs, dict) and rs.get("recovery_status") else "unassessed"
            rec_dec = rs.get("recovery_decision") if isinstance(rs, dict) and rs.get("recovery_decision") else "-"
            nxt_act = rs.get("next_recovery_action") if isinstance(rs, dict) and rs.get("next_recovery_action") else "-"
            print(
                f"  - {fn.node_id}: {err_s} (recoverable={fn.recoverable}, recovery_status={rec_st}, "
                f"decision={rec_dec}, attempts={att_c}, next_action={nxt_act})"
            )
    if rec_ov.get("failed_nodes") or rec_ov.get("recovering_nodes") or rec_ov.get("blocked_dependents"):
        print(
            f"Recovery Status:     total_attempts={rec_ov.get('total_attempts', 0)} "
            f"failed={len(rec_ov.get('failed_nodes', []))} "
            f"recovering={len(rec_ov.get('recovering_nodes', []))} "
            f"blocked_dependents={len(rec_ov.get('blocked_dependents', []))}"
        )
        for rn in rec_ov.get("recovering_nodes", []):
            print(
                f"  - {rn['node_id']}: status={rn.get('recovery_status') or '-'} "
                f"decision={rn.get('recovery_decision') or '-'} "
                f"attempts={rn.get('attempt_count', 0)}"
                f"{'/' + str(rn['max_attempts']) if rn.get('max_attempts') is not None else ''} "
                f"next_action={rn.get('next_recovery_action') or '-'}"
            )
        if rec_ov.get("blocked_dependents"):
            print("Blocked Dependents:")
            for bd in rec_ov["blocked_dependents"]:
                b_pre = ",".join(bd.get("blocking_prerequisites") or []) or "-"
                print(f"  - {bd['node_id']} (blocked_by=[{b_pre}]): {bd.get('reason') or 'blocked'}")


def _print_checkpoint_assessment(
    ledger: Any,
    execution_id: str,
    *,
    output_json: bool = False,
    explicit_resume: bool = False,
) -> Any:
    """Inspect a task's checkpoint & resume safety assessment and render human or JSON output."""
    from zelyr.engine.checkpoint import CheckpointManager
    from zelyr.tool_registry import ToolRegistry

    assessment = CheckpointManager.assess_resume(
        ledger,
        execution_id,
        tool_registry=ToolRegistry(),
        explicit_resume=explicit_resume,
        verify_outcomes=True,
    )
    if output_json:
        print(json.dumps(assessment.to_dict(), indent=2))
        return assessment

    print(f"Execution:           {assessment.execution_id}")
    print(f"Checkpoint ID:       {assessment.checkpoint_id or 'reconstructed'}")
    print(f"Checkpoint Version:  {assessment.checkpoint_version or 'N/A'}")
    print(f"Task Status:         {assessment.task_status}")
    print(f"Verification Status: {assessment.verification_status}")
    print(f"Resumability:        {assessment.resumability_status} (can_resume={assessment.can_resume})")
    print(
        f"Operations:          verified={len(assessment.completed_verified_ops)} "
        f"unverified={len(assessment.completed_unverified_ops)} "
        f"in_flight={len(assessment.in_flight_ambiguous_ops)} "
        f"failed={len(assessment.failed_ops)} "
        f"contradictory={len(assessment.contradictory_ops)} "
        f"pending={len(assessment.pending_ops)}"
    )
    active_pa_cnt = assessment.to_dict()["pending_proposal_count"]
    print(f"Pending Proposals:   {active_pa_cnt} active ({len(assessment.pending_actions)} total)")
    if assessment.pending_actions:
        for pa in assessment.pending_actions:
            deps_str = ",".join(pa.depends_on) if pa.depends_on else "-"
            blk_str = f" reason={pa.blocked_reason}" if pa.blocked_reason else ""
            print(
                f"  - [{pa.proposal_order}] {pa.proposal_id} tool={pa.tool_id} status={pa.status} "
                f"auth={pa.authorization_status} dep={pa.dependency_status} depends_on=[{deps_str}] "
                f"dispatched={pa.dispatch_attempted}{blk_str}"
            )
    raw_progress = assessment.planning_state.get("task_progress") if isinstance(assessment.planning_state, dict) else None
    if isinstance(raw_progress, dict) and raw_progress.get("milestones"):
        from zelyr.engine.task_progress import TaskProgressTracker

        try:
            progress_tracker = TaskProgressTracker.from_dict(raw_progress)
            print(f"Task Progress:       {progress_tracker.progress_line()}")
            for idx, m in enumerate(progress_tracker.get_milestones(), 1):
                evid = f" -- {m.evidence}" if m.evidence else ""
                print(f"  {idx}. [{m.status}] {m.title}{evid}")
        except Exception:
            pass
    if assessment.task_graph is not None:
        _print_task_graph_view(assessment)
    if assessment.blocking_reasons:
        print("Blocking Reasons:")
        for reason in assessment.blocking_reasons:
            print(f"  - {reason}")
    if assessment.warnings:
        print("Warnings / Safety Notes:")
        for warn in assessment.warnings:
            print(f"  - {warn}")
    if assessment.environment_diff.get("changed"):
        print(f"Environment Drift:   {json.dumps(assessment.environment_diff.get('changes', []))}")
    return assessment


def cmd_checkpoint(args: argparse.Namespace) -> None:
    """Manage and inspect task continuity checkpoints (`list`, `inspect`, `abandon`)."""
    subcmd = getattr(args, "checkpoint_cmd", None)
    if subcmd == "list":
        setattr(args, "resumable", not bool(getattr(args, "all", False)))
        cmd_executions(args)
        return

    exec_query = getattr(args, "execution_id", "")
    ledger, owns_conn = _open_cli_ledger(getattr(args, "db_path", None))
    try:
        record, matches = ledger.find_execution_by_prefix(exec_query)
        if record is None:
            msg = (
                f"Ambiguous execution ID prefix '{exec_query}': matched {', '.join(matches[:5])}"
                if len(matches) > 1
                else f"Execution '{exec_query}' not found."
            )
            if getattr(args, "json", False):
                print(json.dumps({"error": msg}))
            else:
                sys.stderr.write(msg + "\n")
                sys.stderr.flush()
            sys.exit(1)

        if subcmd == "inspect":
            _print_checkpoint_assessment(ledger, record.execution_id, output_json=bool(getattr(args, "json", False)))
            return

        if subcmd == "abandon":
            from zelyr.engine.checkpoint import CheckpointError, CheckpointManager

            try:
                updated = CheckpointManager.abandon_task(
                    ledger,
                    record.execution_id,
                    reason=str(getattr(args, "reason", None) or "Abandoned via CLI"),
                    strict=True,
                )
            except (CheckpointError, Exception) as exc:
                if getattr(args, "json", False):
                    print(json.dumps({"error": str(exc), "execution_id": record.execution_id}))
                else:
                    sys.stderr.write(f"Error abandoning task '{record.execution_id}': {exc}\n")
                    sys.stderr.flush()
                sys.exit(1)
            if getattr(args, "json", False):
                print(json.dumps({"status": "abandoned", "execution": updated.to_dict() if updated else None}, indent=2))
            else:
                print(f"Abandoned execution '{record.execution_id}'.")
            return

        sys.stderr.write("Usage: zelyr checkpoint {list|inspect|abandon} ...\n")
        sys.stderr.flush()
        sys.exit(1)
    finally:
        if owns_conn:
            ledger.close()


def cmd_resume(args: argparse.Namespace) -> None:
    """List resumable tasks, explain resume blocks, or resume an eligible checkpointed task."""
    if getattr(args, "list", False) or not getattr(args, "execution_id", None):
        setattr(args, "resumable", True)
        cmd_executions(args)
        return

    exec_query = str(getattr(args, "execution_id") or "")
    ledger, owns_conn = _open_cli_ledger(getattr(args, "db_path", None))
    try:
        record, matches = ledger.find_execution_by_prefix(exec_query)
        if record is None:
            msg = (
                f"Ambiguous execution ID prefix '{exec_query}': matched {', '.join(matches[:5])}"
                if len(matches) > 1
                else f"Execution '{exec_query}' not found."
            )
            if getattr(args, "json", False):
                print(json.dumps({"error": msg}))
            else:
                sys.stderr.write(msg + "\n")
                sys.stderr.flush()
            sys.exit(1)

        if getattr(args, "abandon", False):
            setattr(args, "checkpoint_cmd", "abandon")
            cmd_checkpoint(args)
            return

        explicit_resume = bool(getattr(args, "confirm", False))
        allow_unverified_retry = bool(getattr(args, "allow_unverified_retry", False))
        output_json = bool(getattr(args, "json", False))

        if getattr(args, "inspect", False):
            assessment = _print_checkpoint_assessment(
                ledger,
                record.execution_id,
                output_json=output_json,
                explicit_resume=explicit_resume,
            )
            if not assessment.can_resume:
                sys.exit(2)
            return

        from zelyr.agents.native_orchestrator import NativeOrchestrator
        from zelyr.config import ZelyrConfig, get_config
        from zelyr.core.plugins import get_tool_schemas, load_plugins
        from zelyr.engine.checkpoint import CheckpointError, CheckpointManager
        from zelyr.tool_registry import ToolRegistry

        load_plugins()
        base_cfg = get_config()
        base_url_override = getattr(args, "base_url", None)
        run_cfg = None
        if base_url_override:
            run_cfg = ZelyrConfig.from_dict(base_cfg.to_dict()) if hasattr(base_cfg, "to_dict") else ZelyrConfig()
            run_cfg.ollama_base_url = (
                base_cfg.get_effective_ollama_base_url(base_url_override)
                if hasattr(base_cfg, "get_effective_ollama_base_url")
                else base_url_override.rstrip("/")
            )

        orch = NativeOrchestrator(config=run_cfg, tool_registry=ToolRegistry(), central_ledger=ledger)
        schemas = get_tool_schemas(0)
        pre_assess = CheckpointManager.assess_resume(
            ledger,
            record.execution_id,
            tool_registry=orch.tool_registry,
            active_schemas=schemas,
            explicit_resume=explicit_resume,
            allow_unverified_retry=allow_unverified_retry,
            verify_outcomes=True,
        )
        if not pre_assess.can_resume:
            if output_json:
                print(json.dumps(pre_assess.to_dict(), indent=2))
            else:
                sys.stderr.write(
                    f"Cannot safely resume '{record.execution_id}' ({pre_assess.resumability_status}):\n"
                    + "\n".join(f"  - {r}" for r in pre_assess.blocking_reasons)
                    + "\n"
                )
                sys.stderr.flush()
            sys.exit(2)

        try:
            extra_payload = {}
            if getattr(args, "verify", None):
                extra_payload["acceptance_criteria"] = args.verify
            _, chunks = asyncio.run(
                CheckpointManager.resume_execution(
                    orch,
                    ledger,
                    record.execution_id,
                    explicit_resume=explicit_resume,
                    allow_unverified_retry=allow_unverified_retry,
                    tool_schemas=schemas,
                    model=getattr(args, "model", None),
                    extra_payload=extra_payload or None,
                )
            )
        except CheckpointError as exc:
            if output_json:
                print(json.dumps({"error": str(exc), "execution_id": record.execution_id}))
            else:
                sys.stderr.write(f"Resume blocked for '{record.execution_id}': {exc}\n")
                sys.stderr.flush()
            sys.exit(2)

        text_parts = []
        for ch in chunks:
            for choice in ch.get("choices", []) if isinstance(ch, dict) else []:
                c_txt = (choice.get("delta") or {}).get("content")
                if isinstance(c_txt, str):
                    text_parts.append(c_txt)
        final_text = "".join(text_parts).strip()
        updated_rec = ledger.get_execution(record.execution_id)
        if output_json:
            print(
                json.dumps(
                    {
                        "execution_id": record.execution_id,
                        "assessment": pre_assess.to_dict(),
                        "execution": updated_rec.to_dict() if updated_rec else None,
                        "response": final_text,
                    },
                    indent=2,
                )
            )
        else:
            if final_text:
                print(final_text)
            if updated_rec:
                print(f"[{record.execution_id}] final status={updated_rec.status} verification={updated_rec.verification_status}")
    finally:
        if owns_conn:
            ledger.close()


def cmd_test(_args: argparse.Namespace) -> None:
    """Run the pytest suite in headless Qt mode."""
    _print("[bold]Running headless test suite…[/bold]")
    env = os.environ.copy()
    env["QT_QPA_PLATFORM"] = "offscreen"
    res = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "tests/test_swarm_blackboard.py",
            "tests/test_install_bootstrap.py",
            "tests/test_context_budget_fix.py",
            "tests/test_multi_turn_payload.py",
        ],
        env=env,
    )
    if res.returncode != 0:
        sys.exit(res.returncode)


def cmd_eval(args: argparse.Namespace, extra: Optional[List[str]] = None) -> None:
    """Run Zelyr evaluation benchmark suite."""
    from zelyr.eval.cli import run_benchmark_cli
    if "eval" in sys.argv:
        eval_idx = sys.argv.index("eval")
        eval_argv = sys.argv[eval_idx + 1 :]
    else:
        eval_argv = list(getattr(args, "eval_args", []) or [])
        if extra:
            eval_argv.extend(extra)
    try:
        exit_code = run_benchmark_cli(eval_argv)
    finally:
        try:
            import concurrent.futures
            # Cleanly shutdown any pending futures or unblock exit
        except Exception:
            pass
    sys.exit(exit_code)


def cmd_daemon(_args: argparse.Namespace) -> None:
    """Launch the background Zelyr daemon process."""
    import runpy
    try:
        runpy.run_module("zelyr.server.daemon", run_name="__main__")
    except ImportError as exc:
        _print(f"[red]Error launching daemon:[/red] {exc}")
        sys.exit(1)


def cmd_serve(args: argparse.Namespace) -> None:
    """Start the distributed FastAPI server."""
    from zelyr.api.server import start_server
    start_server(host=args.host, port=args.port)


def cmd_memory(args: argparse.Namespace) -> None:
    """Manage MEMORY.md entries/budget (show, add, compact, clear) and DB compaction lazily."""
    mem_cmd = getattr(args, "mem_cmd", None) or "show"
    want_json = bool(getattr(args, "json", False))

    if mem_cmd == "distill":
        from zelyr.config import get_config_dir
        from zelyr.engine.skills_and_memory import distill_memory_from_messages

        session_id = str(getattr(args, "session_id", "") or "").strip()
        messages: List[Dict[str, Any]] = []
        if not session_id:
            try:
                from zelyr.memory.sessions import SessionManager

                recent = SessionManager().list_sessions(limit=1)
                if recent:
                    session_id = str(recent[0].get("session_id") or "")
            except Exception:
                session_id = ""
        if session_id:
            try:
                from zelyr.memory.sessions import SessionManager

                messages = SessionManager().get_messages(session_id)
            except Exception:
                messages = []
            if not messages:
                try:
                    from zelyr.db.memory import get_session_messages as _legacy_get_messages

                    messages = _legacy_get_messages(session_id)
                except Exception:
                    messages = []
        result = distill_memory_from_messages(messages, config_dir=get_config_dir())
        payload = {"ok": True, "session_id": session_id, "messages": len(messages), **result}
        if want_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return
        _print(
            f"[bold]Memory distill:[/bold] {result.get('added_count', 0)} added, "
            f"{result.get('duplicate_count', 0)} duplicate(s), {len(result.get('skipped') or [])} skipped"
        )
        for fact in result.get("added") or []:
            _print(f"  [green]+[/green] {fact}")
        for warning in result.get("warnings") or []:
            _print(f"  [yellow]![/yellow] {warning}")
        return

    if mem_cmd == "compact" and getattr(args, "days", None) is not None:
        from zelyr.db.memory import MemoryStore

        store = MemoryStore()
        metrics = store.compact(older_than_days=args.days)
        if want_json:
            print(json.dumps(metrics, ensure_ascii=False, indent=2))
            return
        _print(
            f"[bold green]✓[/bold green] Memory compaction complete:\n"
            f"  • Total Scanned: {metrics['total_scanned']}\n"
            f"  • Merged:        {metrics['merged_count']}\n"
            f"  • Decayed:       {metrics['decayed_count']}\n"
            f"  • Purged:        {metrics['purged_count']}\n"
            f"  • Duration:      {metrics['duration_seconds']:.3f}s"
        )
        return

    from zelyr.engine.skills_and_memory import (
        MEMORY_CHAR_LIMIT,
        UserMemory,
        _atomic_write_private_text,
        append_memory_fact,
        compact_memory_file,
        format_memory_budget,
        get_memory_budget_stats,
    )

    if mem_cmd == "show":
        stats = get_memory_budget_stats()
        mem = UserMemory()
        content = mem.read()
        payload = {
            **stats,
            "budget_chars": int(stats.get("max_chars", MEMORY_CHAR_LIMIT)),
            "content": content,
        }
        if want_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return
        _print(f"[cyan]{format_memory_budget(stats)}[/cyan]")
        print(content.rstrip() if content.strip() else "(MEMORY.md is empty)")
        return

    if mem_cmd == "add":
        fact = " ".join(getattr(args, "entry", []) or []).strip()
        res = append_memory_fact(fact)
        ok = bool(res.get("added") or res.get("duplicate"))
        payload = {
            **res,
            "ok": ok,
            "budget_chars": int(res.get("max_chars", MEMORY_CHAR_LIMIT)),
        }
        if want_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            if not ok:
                sys.exit(1)
            return
        if res.get("added"):
            _print(f"[green]✓[/green] Added to MEMORY.md ({format_memory_budget(res)})")
        elif res.get("duplicate"):
            _print(f"[yellow]Note:[/yellow] {res.get('warning')} ({format_memory_budget(res)})")
        else:
            _print(f"[bold red]Error:[/bold red] {res.get('warning') or 'Could not append memory entry.'}")
            sys.exit(1)
        return

    if mem_cmd == "compact":
        res = compact_memory_file()
        payload = {
            **res,
            "ok": True,
            "budget_chars": int(res.get("max_chars", MEMORY_CHAR_LIMIT)),
        }
        if want_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return
        _print(
            f"[green]✓[/green] Compacted MEMORY.md: "
            f"{res['before_chars']} -> {res['after_chars']} chars ({format_memory_budget(res)})"
        )
        return

    if mem_cmd == "clear":
        mem = UserMemory()
        before_chars = len(mem.read())
        _atomic_write_private_text(mem.path, "", prefix=".memory")
        stats = get_memory_budget_stats()
        payload = {
            **stats,
            "ok": True,
            "cleared": True,
            "before_chars": before_chars,
            "budget_chars": int(stats.get("max_chars", MEMORY_CHAR_LIMIT)),
        }
        if want_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return
        _print(f"[green]✓[/green] Cleared MEMORY.md ({format_memory_budget(stats)})")
        return

    _print("[yellow]Usage: zelyr memory [show|add <entry>|compact|clear] [--json][/yellow]")


def cmd_soul(args: argparse.Namespace) -> None:
    """Inspect or initialize the SOUL.md persona/boundary profile."""
    from zelyr.config import get_config_dir
    from zelyr.engine.skills_and_memory import (
        SOUL_FILENAME,
        init_soul_file,
        load_agent_soul,
    )

    want_json = bool(getattr(args, "json", False))
    action = getattr(args, "soul_cmd", None) or "show"
    cfg_dir = Path(get_config_dir()).expanduser()
    path = cfg_dir / SOUL_FILENAME

    if action == "init":
        try:
            path = init_soul_file(cfg_dir)
        except Exception as exc:
            _routine_error(args, f"Could not initialize SOUL.md: {exc}")
            return
        payload = {"ok": True, "path": str(path), "initialized": True}
        if want_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            _print(f"[green]✓[/green] Initialized SOUL.md at [bold]{path}[/bold] (0o600)")
        return

    if action in ("edit-path", "path"):
        payload = {"ok": True, "path": str(path), "exists": path.is_file()}
        if want_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            _print(str(path))
        return

    content = load_agent_soul(cfg_dir)
    payload = {
        "ok": True,
        "path": str(path),
        "exists": path.is_file(),
        "content": content,
    }
    if want_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    if content:
        print(content)
    else:
        _print(
            "[dim]No SOUL.md configured. Run [bold]zelyr soul init[/bold] to create one.[/dim]"
        )


def cmd_heartbeat(args: argparse.Namespace) -> None:
    """Inspect, initialize, or evaluate HEARTBEAT.md proactive checks."""
    from zelyr.config import get_config_dir
    from zelyr.engine.skills_and_memory import (
        HEARTBEAT_FILENAME,
        init_heartbeat_file,
        parse_heartbeat_checks,
        run_heartbeat_check,
    )

    want_json = bool(getattr(args, "json", False))
    once_mode = bool(getattr(args, "once", False))
    action = "run" if once_mode else (getattr(args, "heartbeat_cmd", None) or "status")
    dry_run = bool(getattr(args, "dry_run", False))
    cfg_dir = Path(get_config_dir()).expanduser()
    path = cfg_dir / HEARTBEAT_FILENAME

    if action == "init":
        try:
            path = init_heartbeat_file(cfg_dir)
        except Exception as exc:
            _routine_error(args, f"Could not initialize HEARTBEAT.md: {exc}")
            return
        payload = {"ok": True, "path": str(path), "initialized": True}
        if want_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            _print(f"[green]✓[/green] Initialized HEARTBEAT.md at [bold]{path}[/bold] (0o600)")
        return

    if action == "run":
        try:
            payload = run_heartbeat_check(cfg_dir, dry_run=dry_run)
        except Exception as exc:
            _routine_error(args, f"Heartbeat evaluation failed: {exc}")
            return
        payload["dry_run"] = dry_run
        if want_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            if once_mode and not payload.get("ok"):
                sys.exit(1)
            return
        if not payload.get("available"):
            if not once_mode:
                _print("[dim]No HEARTBEAT.md configured. Run `zelyr heartbeat init`.[/dim]")
            return
        if payload.get("ok"):
            if not once_mode:
                print("HEARTBEAT_OK")
            return
        for check in payload.get("checks", []):
            if not check.get("ok"):
                _print(f"[yellow]⚠[/yellow] {check.get('check')}: {check.get('detail')}")
        if not once_mode:
            _print(
                f"[bold]Heartbeat alert:[/bold] {payload.get('alerts', 0)} anomaly(ies) "
                f"logged to {payload.get('history_path') or 'routine_history.jsonl'}."
            )
        else:
            sys.exit(1)
        return

    # status (default)
    exists = path.is_file()
    content = ""
    checks: List[str] = []
    if exists:
        try:
            content = path.read_text(encoding="utf-8")
            checks = parse_heartbeat_checks(content)
        except Exception:
            content = ""
    payload = {
        "ok": True,
        "path": str(path),
        "exists": exists,
        "checks": checks,
        "count": len(checks),
    }
    if want_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    if not exists:
        _print("[dim]No HEARTBEAT.md configured. Run `zelyr heartbeat init`.[/dim]")
        return
    _print(f"[bold]HEARTBEAT.md:[/bold] {path} ({len(checks)} check(s))")
    for check in checks:
        _print(f"  - {check}")


def cmd_mcp(args: argparse.Namespace) -> None:
    """Manage/probe configured MCP servers (`list`, `add`, `remove`, `probe`) or start gateway (`serve`)."""
    mcp_cmd = getattr(args, "mcp_cmd", None) or "list"
    want_json = bool(getattr(args, "json", False))

    if mcp_cmd == "serve":
        transport = getattr(args, "transport", "stdio")
        host = getattr(args, "host", "127.0.0.1")
        port = getattr(args, "port", 8000)
        allowed_tools_raw = getattr(args, "allowed_tools", None)
        allowed_tools = [t.strip() for t in allowed_tools_raw.split(",")] if allowed_tools_raw else None
        caller_ring = getattr(args, "caller_ring", 1)
        expose_memory = not getattr(args, "no_memory", False)

        try:
            import anyio
            from zelyr.mcp.server import ZelyrMCPServerGateway

            gateway = ZelyrMCPServerGateway(
                caller_ring=caller_ring,
                allowed_tools=allowed_tools,
                expose_memory=expose_memory,
            )

            if transport == "stdio":
                anyio.run(gateway.run_stdio_async)
            else:
                _print(f"[bold cyan]Starting Zelyr MCP Gateway on {transport}://{host}:{port}[/bold cyan]")
                anyio.run(gateway.run_http_async, host, port, transport)
        except KeyboardInterrupt:
            pass
        except Exception as exc:
            if transport == "stdio":
                sys.stderr.write(f"Error running MCP server: {exc}\n")
            else:
                _print(f"[bold red]Error running MCP server:[/bold red] {exc}")
            sys.exit(1)
        return

    from zelyr.tools.mcp_client import (
        get_mcp_servers,
        list_mcp_presets,
        probe_mcp_servers,
        remove_mcp_server,
        upsert_mcp_server,
    )

    if mcp_cmd == "add":
        server_name = str(getattr(args, "name", "") or "").strip()
        command = str(getattr(args, "mcp_command", "") or "").strip()
        extra_args = [str(a) for a in (getattr(args, "mcp_args", None) or [])]
        raw_envs = list(getattr(args, "env", None) or [])
        env_map: Dict[str, str] = {}
        try:
            for item in raw_envs:
                if "=" not in str(item):
                    raise ValueError(f"Invalid --env entry '{item}'. Expected KEY=VAL.")
                k, v = str(item).split("=", 1)
                k = k.strip()
                if not k:
                    raise ValueError(f"Invalid --env entry '{item}'. Key must be non-empty.")
                env_map[k] = v
            cfg_path = upsert_mcp_server(
                server_name,
                command,
                args=extra_args,
                env=env_map or None,
            )
        except (ValueError, OSError) as exc:
            _routine_error(args, str(exc))
            return

        if want_json:
            print(
                json.dumps(
                    {
                        "ok": True,
                        "name": server_name,
                        "command": command,
                        "args": extra_args,
                        "env": env_map,
                        "config_path": str(cfg_path),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return
        _print(f"[green]✓[/green] Saved MCP server [bold]{server_name}[/bold] -> {cfg_path}")
        return

    if mcp_cmd in ("remove", "rm", "delete"):
        target_name = str(getattr(args, "name", "") or "").strip()
        try:
            removed = remove_mcp_server(target_name)
        except (ValueError, OSError) as exc:
            _routine_error(args, str(exc))
            return
        if not removed:
            _routine_error(args, f"MCP server '{target_name}' not found.")
            return
        if want_json:
            print(json.dumps({"ok": True, "removed": target_name}, ensure_ascii=False, indent=2))
            return
        _print(f"[green]✓[/green] Removed MCP server [bold]{target_name}[/bold].")
        return

    from zelyr.config import get_config

    cfg = get_config()
    if mcp_cmd in ("list", "ls"):
        servers = get_mcp_servers(cfg)
        items: List[Dict[str, Any]] = []
        for name, spec in servers.items():
            if isinstance(spec, dict):
                raw_cmd = spec.get("command") or spec.get("cmd") or ""
                extra_args = [str(a) for a in (spec.get("args") or [])]
                if isinstance(raw_cmd, list):
                    cmd_str = str(raw_cmd[0]) if raw_cmd else ""
                    args_list = [*[str(a) for a in raw_cmd[1:]], *extra_args]
                else:
                    cmd_str = str(raw_cmd)
                    args_list = extra_args
                items.append(
                    {
                        "name": str(name),
                        "command": cmd_str,
                        "args": args_list,
                        "enabled": bool(spec.get("enabled", True)),
                        "transport": str(spec.get("transport") or "stdio"),
                    }
                )
            elif isinstance(spec, list):
                items.append(
                    {
                        "name": str(name),
                        "command": str(spec[0]) if spec else "",
                        "args": [str(a) for a in spec[1:]],
                        "enabled": True,
                        "transport": "stdio",
                    }
                )
            else:
                items.append(
                    {
                        "name": str(name),
                        "command": str(spec),
                        "args": [],
                        "enabled": True,
                        "transport": "stdio",
                    }
                )
        presets = list_mcp_presets()
        if want_json:
            print(
                json.dumps(
                    {"count": len(items), "servers": items, "presets": presets},
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return
        if not items:
            _print("[dim]No MCP servers configured.[/dim]")
        elif _RICH and _console:
            from rich.table import Table

            table = Table(title="Configured MCP Servers", box=box.ROUNDED)
            table.add_column("Name", style="bold cyan", no_wrap=True)
            table.add_column("Transport", style="dim")
            table.add_column("Enabled", justify="center")
            table.add_column("Command", style="yellow")
            for item in items:
                cmd_full = " ".join([item["command"], *item["args"]]).strip()
                table.add_row(
                    item["name"],
                    item["transport"],
                    "yes" if item["enabled"] else "no",
                    cmd_full,
                )
            _console.print(table)
        else:
            for item in items:
                cmd_full = " ".join([item["command"], *item["args"]]).strip()
                print(
                    f"{item['name']:<16} [{item['transport']}] "
                    f"enabled={'yes' if item['enabled'] else 'no'} {cmd_full}"
                )
        _print(f"[dim]Available presets: {', '.join(presets)}[/dim]")
        return

    if mcp_cmd == "probe":
        target = getattr(args, "name", None)
        timeout = float(getattr(args, "timeout", 5.0) or 5.0)
        results = probe_mcp_servers(cfg, server_name=target, timeout=timeout)
        all_ok = all(bool(r.get("ok")) for r in results)
        if want_json:
            print(
                json.dumps(
                    {"ok": all_ok, "count": len(results), "results": results},
                    ensure_ascii=False,
                    indent=2,
                )
            )
            if not all_ok:
                sys.exit(1)
            return
        if not results:
            _print("[dim]No configured MCP servers to probe.[/dim]")
            return
        for res in results:
            if res.get("ok"):
                tools_str = ", ".join(res.get("tools") or []) or "(no tools)"
                _print(
                    f"[green]✓[/green] [bold]{res.get('name', '?')}[/bold] "
                    f"proto={res.get('protocol_version')} "
                    f"stateless={'yes' if res.get('stateless') else 'no'} "
                    f"tools={tools_str}"
                )
            else:
                _print(
                    f"[bold red]✗[/bold red] [bold]{res.get('name', '?')}[/bold] "
                    f"{res.get('error') or 'probe failed'}"
                )
        if not all_ok:
            sys.exit(1)
        return

    _print(
        "[yellow]Usage: zelyr mcp [list|add <name> <command> [args...]|"
        "remove <name>|probe [name]|serve] [--json][/yellow]"
    )


def cmd_pty(args: argparse.Namespace) -> None:
    """Inspect and manage active PTY terminal sessions (`list`, `read`, `log`, `save`, `learn`, `resize`, `close`) lazily."""
    from zelyr.engine.pty_sessions import PTYSessionError, get_default_pty_manager

    mgr = get_default_pty_manager()
    pty_cmd = getattr(args, "pty_cmd", None) or "list"
    want_json = bool(getattr(args, "json", False))

    if pty_cmd in ("list", "ls"):
        sessions = mgr.list_sessions()
        if want_json:
            print(json.dumps({"count": len(sessions), "sessions": sessions}, ensure_ascii=False, indent=2))
            return
        if not sessions:
            _print("[dim]No active PTY sessions.[/dim]")
            return
        if _RICH and _console:
            from rich.table import Table

            table = Table(title="Active PTY Sessions", box=box.ROUNDED)
            table.add_column("Session ID", style="bold cyan", no_wrap=True)
            table.add_column("Alias", style="yellow")
            table.add_column("Status", justify="center")
            table.add_column("Size", style="dim")
            table.add_column("Idle", justify="right", style="dim")
            table.add_column("Command", style="italic")
            for sess in sessions:
                st_lbl = "alive" if sess.get("alive") else f"exited({sess.get('exit_code')})"
                table.add_row(
                    str(sess.get("session_id", "?")),
                    str(sess.get("name") or "-"),
                    st_lbl,
                    f"{sess.get('cols', 0)}x{sess.get('rows', 0)}",
                    f"{float(sess.get('idle_seconds', 0.0)):.1f}s",
                    str(sess.get("command", "")),
                )
            _console.print(table)
        else:
            for sess in sessions:
                alias = f" [{sess['name']}]" if sess.get("name") else ""
                st_lbl = "alive" if sess.get("alive") else f"exited({sess.get('exit_code')})"
                print(
                    f"{sess.get('session_id', '?')}{alias} {st_lbl} "
                    f"{sess.get('cols', 0)}x{sess.get('rows', 0)} "
                    f"idle={float(sess.get('idle_seconds', 0.0)):.1f}s {sess.get('command', '')}"
                )
        return

    if pty_cmd == "read":
        try:
            snap = mgr.read_sync(args.target)
        except PTYSessionError as exc:
            _routine_error(args, str(exc))
            return
        if want_json:
            print(json.dumps({"ok": True, **snap}, ensure_ascii=False, indent=2))
            return
        cur = snap.get("cursor") or {}
        st_lbl = "alive" if snap.get("alive") else f"exited({snap.get('exit_code')})"
        alias = f" [{snap['name']}]" if snap.get("name") else ""
        _print(
            f"[bold cyan]PTY {snap.get('session_id')}{alias}[/bold cyan] "
            f"[dim]status={st_lbl} size={snap.get('cols')}x{snap.get('rows')} "
            f"cursor=({cur.get('row', 0)},{cur.get('col', 0)})[/dim]"
        )
        print(snap.get("screen_text") or "(empty screen)")
        return

    if pty_cmd == "log":
        raw_limit = getattr(args, "limit", 50)
        try:
            limit_val = int(raw_limit)
        except (TypeError, ValueError):
            _routine_error(args, f"Invalid limit {raw_limit!r}; expected a positive integer.")
            return
        if limit_val <= 0:
            _routine_error(args, f"Invalid limit {raw_limit!r}; expected a positive integer.")
            return
        try:
            entries = mgr.get_transcript(args.target, limit=limit_val)
        except PTYSessionError as exc:
            _routine_error(args, str(exc))
            return
        if want_json:
            print(
                json.dumps(
                    {"ok": True, "target": args.target, "count": len(entries), "events": entries},
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return
        _print(f"[bold cyan]PTY Transcript[/bold cyan] ({args.target}, {len(entries)} event(s)):")
        if not entries:
            _print("  [dim](no recorded transcript events yet)[/dim]")
            return
        for entry in entries:
            ts = str(entry.get("timestamp", ""))[11:19]
            kind = entry.get("kind", "event")
            detail = entry.get("detail", "")
            summary = str(entry.get("summary", "") or "").strip()
            line = f"  [{ts}] {kind}: {detail}"
            if summary:
                first_line = summary.splitlines()[0][:80]
                line += f" | {first_line}"
            print(line)
        return

    if pty_cmd == "save":
        output_path = getattr(args, "output_path", None)
        try:
            saved = mgr.export_transcript(args.target, output_path=output_path)
        except (PTYSessionError, ValueError, OSError) as exc:
            _routine_error(args, str(exc))
            return
        if want_json:
            print(
                json.dumps(
                    {"ok": True, "target": args.target, "path": str(saved)},
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return
        _print(f"[green]✓[/green] Saved PTY transcript to [bold]{saved}[/bold]")
        return

    if pty_cmd == "learn":
        skill_name = getattr(args, "skill_name", None)
        try:
            saved = mgr.distill_to_skill(args.target, skill_name=skill_name)
        except (PTYSessionError, ValueError, OSError) as exc:
            _routine_error(args, str(exc))
            return
        slug = saved.parent.name
        if want_json:
            print(
                json.dumps(
                    {
                        "ok": True,
                        "target": args.target,
                        "slug": slug,
                        "skill": slug,
                        "path": str(saved),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return
        _print(f"[green]✓[/green] Distilled PTY session to skill [bold]{slug}[/bold] ({saved})")
        return

    if pty_cmd == "resize":
        raw_cols = getattr(args, "cols", None)
        raw_rows = getattr(args, "rows", None)
        try:
            cols_val = int(str(raw_cols))
            rows_val = int(str(raw_rows))
        except (TypeError, ValueError):
            _routine_error(args, "Invalid dimensions: cols and rows must be positive integers.")
            return
        if cols_val <= 0 or rows_val <= 0:
            _routine_error(args, "Invalid dimensions: cols and rows must be positive integers.")
            return
        try:
            snap = mgr.resize_sync(args.target, cols_val, rows_val)
        except PTYSessionError as exc:
            _routine_error(args, str(exc))
            return
        if want_json:
            print(json.dumps({"ok": True, **snap}, ensure_ascii=False, indent=2))
            return
        _print(
            f"[green]✓[/green] Resized PTY session [bold]{snap.get('session_id')}[/bold] "
            f"to {snap.get('cols')}x{snap.get('rows')}."
        )
        return

    if pty_cmd == "close":
        target = str(getattr(args, "target", "") or "").strip()
        if target.lower() == "all":
            closed_count = mgr.close_all()
            if want_json:
                print(
                    json.dumps(
                        {"ok": True, "closed_all": True, "closed_count": closed_count},
                        ensure_ascii=False,
                        indent=2,
                    )
                )
                return
            _print(f"[green]✓[/green] Closed {closed_count} PTY session(s).")
            return
        try:
            res = mgr.close(target)
        except PTYSessionError as exc:
            _routine_error(args, str(exc))
            return
        if want_json:
            print(json.dumps({"ok": True, **res}, ensure_ascii=False, indent=2))
            return
        _print(f"[green]✓[/green] Closed PTY session [bold]{res.get('session_id')}[/bold].")
        return

    _print(
        "[yellow]Usage: zelyr pty [list|read <id_or_name>|log <id_or_name> [--limit N]|save <id_or_name> [path]|learn <id_or_name> [skill_name]|resize <id_or_name> <cols> <rows>|close <id_or_name|all>] [--json][/yellow]"
    )


def _notify_daemon_reload_routines() -> None:
    """Best-effort notification to running daemon to reload routines."""
    async def _notify() -> None:
        try:
            import websockets
            from zelyr.config import data_dir
            token_file = data_dir() / "daemon.token"
            headers = {}
            if token_file.is_file():
                tok = token_file.read_text(encoding="utf-8").strip()
                if tok:
                    headers["Authorization"] = f"Bearer {tok}"
            async with websockets.connect("ws://127.0.0.1:8000", additional_headers=headers) as ws:
                await ws.send(json.dumps({"action": "reload_routines"}))
        except Exception:
            pass

    try:
        asyncio.run(_notify())
    except Exception:
        pass


def _routine_error(args: argparse.Namespace, msg: str) -> None:
    """Emit a routine CLI error in JSON or text form and exit 1."""
    if bool(getattr(args, "json", False)):
        print(json.dumps({"ok": False, "error": msg}, ensure_ascii=False, indent=2))
    else:
        _print(f"[bold red]Error:[/bold red] {msg}")
    sys.exit(1)


def cmd_recall(args: argparse.Namespace) -> None:
    """Search MEMORY.md, SKILL.md playbooks, and SQLite FTS5 session transcripts."""
    from zelyr.engine.skills_and_memory import search_local_knowledge

    query = " ".join(getattr(args, "query", []) or []).strip()
    if not query:
        _print("[yellow]Usage: zelyr recall <query> [--limit N] [--json][/yellow]")
        sys.exit(1)

    limit = max(1, int(getattr(args, "limit", 10) or 10))
    hits = search_local_knowledge(query, limit=limit)

    if bool(getattr(args, "json", False)):
        print(
            json.dumps(
                {"query": query, "count": len(hits), "hits": hits},
                ensure_ascii=False,
                indent=2,
            )
        )
        return

    if not hits:
        print(f'[Recall] No local matches for "{query}".')
        return

    badges = {
        "memory": "[MEMORY]",
        "skill": "[SKILL]",
        "session": "[SESSION]",
    }
    print(f'[Recall] "{query}" — {len(hits)} hit(s)')
    for hit in hits:
        badge = badges.get(str(hit.get("source")), "[KNOWLEDGE]")
        print(f"  {badge} {hit.get('title', '')} · {hit.get('location', '')}")
        snippet = str(hit.get("snippet") or "").strip()
        if snippet:
            print(f"      {snippet}")


def cmd_skill(args: argparse.Namespace) -> None:
    """Manage SKILL.md playbooks (list, show, match, replay, export, import, new, remove) with lazy imports."""
    from zelyr.engine.skills_and_memory import (
        SkillEngine,
        create_skill_template,
        export_skill_bundle,
        import_skill_bundle,
        match_local_skills,
        remove_skill,
        replay_cached_trajectory,
    )

    sub = getattr(args, "skill_cmd", None) or "list"
    want_json = bool(getattr(args, "json", False))
    engine = SkillEngine()

    if sub in ("list", "ls"):
        skills = engine.list_skills()
        items = [
            {
                "name": s.name,
                "description": s.description,
                "source": s.source,
                "path": str(s.path),
            }
            for s in skills
        ]
        if want_json:
            print(json.dumps({"count": len(items), "skills": items}, ensure_ascii=False, indent=2))
            return
        if not items:
            _print("[dim]No SKILL.md playbooks installed.[/dim]")
            return
        if _RICH and _console:
            from rich.markup import escape as _rich_escape
            from rich.table import Table

            table = Table(title="SKILL.md Playbooks", box=box.ROUNDED)
            table.add_column("Name", style="bold cyan", no_wrap=True)
            table.add_column("Source", style="dim")
            table.add_column("Description", style="yellow")
            table.add_column("Path", style="dim")
            for item in items:
                table.add_row(item["name"], item["source"], _rich_escape(item["description"]), item["path"])
            _console.print(table)
        else:
            for item in items:
                print(f"{item['name']:<24} [{item['source']}] {item['description']} ({item['path']})")
        return

    if sub == "show":
        skill = engine.get_skill(args.name)
        if skill is None:
            _routine_error(args, f"Skill '{args.name}' not found.")
            return
        raw_md = skill.path.read_text(encoding="utf-8") if skill.path.is_file() else skill.prompt_block()
        if want_json:
            print(
                json.dumps(
                    {
                        "name": skill.name,
                        "description": skill.description,
                        "source": skill.source,
                        "path": str(skill.path),
                        "content": raw_md,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return
        print(raw_md.rstrip())
        return

    if sub in ("new", "create"):
        try:
            path = create_skill_template(args.name, description=getattr(args, "description", "") or "")
        except (ValueError, OSError) as exc:
            _routine_error(args, str(exc))
            return
        if want_json:
            print(
                json.dumps(
                    {"ok": True, "name": path.parent.name, "path": str(path)},
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return
        _print(f"[green]✓[/green] Created SKILL.md template [bold]{path.parent.name}[/bold] -> {path}")
        return

    if sub in ("remove", "delete", "rm"):
        removed = remove_skill(args.name)
        if not removed:
            _routine_error(args, f"User skill '{args.name}' not found.")
            return
        if want_json:
            print(json.dumps({"ok": True, "removed": args.name}, ensure_ascii=False, indent=2))
            return
        _print(f"[green]✓[/green] Removed skill [bold]{args.name}[/bold].")
        return

    if sub == "match":
        raw_query = getattr(args, "query", None)
        query_text = (
            " ".join(str(part) for part in raw_query if str(part).strip()).strip()
            if isinstance(raw_query, list)
            else str(raw_query or "").strip()
        )
        if not query_text:
            _routine_error(args, "Match query cannot be empty.")
            return
        limit_val = getattr(args, "limit", 3)
        try:
            limit_int = int(limit_val)
        except (TypeError, ValueError):
            _routine_error(args, f"Invalid limit {limit_val!r}; expected a positive integer.")
            return
        if limit_int <= 0:
            _routine_error(args, f"Invalid limit {limit_val!r}; expected a positive integer.")
            return
        matches = match_local_skills(query_text, limit=limit_int)
        if want_json:
            print(
                json.dumps(
                    {"ok": True, "query": query_text, "count": len(matches), "matches": matches},
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return
        if not matches:
            _print(f"[dim]No SKILL.md playbooks matched '{query_text}'.[/dim]")
            return
        if _RICH and _console:
            from rich.markup import escape as _rich_escape
            from rich.table import Table

            table = Table(title=f"Matched SKILL.md Playbooks ({len(matches)})", box=box.ROUNDED)
            table.add_column("Rank", style="dim", justify="right")
            table.add_column("Name", style="bold cyan", no_wrap=True)
            table.add_column("Score", style="green", justify="right")
            table.add_column("Trajectory", style="magenta", justify="center")
            table.add_column("Description", style="yellow")
            for idx, m in enumerate(matches, start=1):
                traj_badge = "cached" if m.get("has_cached_trajectory") else "-"
                table.add_row(
                    str(idx),
                    str(m["name"]),
                    str(m["score"]),
                    traj_badge,
                    _rich_escape(str(m.get("description") or "")),
                )
            _console.print(table)
        else:
            for idx, m in enumerate(matches, start=1):
                traj_tag = " [trajectory]" if m.get("has_cached_trajectory") else ""
                print(f"{idx}. {m['name']} (score={m['score']}{traj_tag}): {m.get('description', '')}")
        return

    if sub == "replay":
        dry_run = bool(getattr(args, "dry_run", False))
        try:
            res = replay_cached_trajectory(args.name, dry_run=dry_run)
        except ValueError as exc:
            _routine_error(args, str(exc))
            return
        status_val = str(res.get("status") or "error")
        if want_json:
            print(json.dumps({"ok": status_val == "ok", **res}, ensure_ascii=False, indent=2))
        elif status_val == "ok":
            verb = "Dry run verified" if dry_run else "Replayed"
            _print(
                f"[green]✓[/green] {verb} [bold]{res.get('skill_name')}[/bold] "
                f"({len(res.get('steps') or [])} step(s)): {res.get('output', '')}"
            )
        else:
            _print(f"[bold red]Replay {status_val}:[/bold red] {res.get('output', '')}")
        if status_val != "ok":
            sys.exit(1)
        return

    if sub == "export":
        try:
            saved = export_skill_bundle(args.name, output_path=getattr(args, "output_path", None))
        except (ValueError, OSError) as exc:
            _routine_error(args, str(exc))
            return
        if want_json:
            print(
                json.dumps(
                    {"ok": True, "name": args.name, "path": str(saved)},
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return
        _print(f"[green]✓[/green] Exported skill [bold]{args.name}[/bold] -> {saved}")
        return

    if sub == "import":
        try:
            res = import_skill_bundle(
                args.path,
                overwrite=bool(getattr(args, "overwrite", False)),
                allow_blocked=bool(getattr(args, "allow_blocked", False)),
            )
        except (ValueError, OSError) as exc:
            _routine_error(args, str(exc))
            return
        if want_json:
            print(json.dumps({"ok": True, **res}, ensure_ascii=False, indent=2))
            return
        _print(
            f"[green]✓[/green] Imported skill [bold]{res['name']}[/bold] "
            f"(steps={res['trajectory_steps']}, policy={res['policy_status']}) -> {res['path']}"
        )
        return

    _build_parser().parse_args(["skill", "--help"])


def cmd_routine(args: argparse.Namespace) -> None:
    """Dispatch routine subcommand."""
    cmd = getattr(args, "routine_cmd", None)
    if cmd in ("list", "ls") or not cmd:
        cmd_routine_list(args)
    elif cmd == "add":
        cmd_routine_add(args)
    elif cmd == "run":
        cmd_routine_run(args)
    elif cmd == "run-due":
        cmd_routine_run_due(args)
    elif cmd in ("pause", "resume"):
        cmd_routine_toggle(args, enabled=(cmd == "resume"))
    elif cmd in ("remove", "delete", "rm"):
        cmd_routine_remove(args)
    elif cmd == "history":
        cmd_routine_history(args)
    else:
        _build_parser().parse_args(["routine", "--help"])


def cmd_routine_list(args: argparse.Namespace) -> None:
    """List scheduled SKILL.md routines (and legacy DB routines when present)."""
    from datetime import datetime
    from zelyr.core.routine import RoutineDatabase
    from zelyr.engine.skills_and_memory import SkillRoutineStore

    store = SkillRoutineStore()
    skill_routines = store.list_routines(include_disabled=True)

    db = RoutineDatabase()
    include_disabled = getattr(args, "all", False)
    legacy_routines = db.sync_list_routines(include_disabled=True)
    if not include_disabled:
        legacy_routines = [r for r in legacy_routines if r.get("enabled", 1)]

    if bool(getattr(args, "json", False)):
        items = [r.to_dict() for r in skill_routines]
        payload: Dict[str, Any] = {"count": len(items), "routines": items}
        if legacy_routines:
            payload["legacy_routines"] = legacy_routines
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return

    if not skill_routines and not legacy_routines:
        _print("[dim]No routines configured. Use 'zelyr routine add' to schedule one.[/dim]")
        return

    if skill_routines:
        if _RICH and _console:
            from rich.table import Table

            sk_table = Table(title="Scheduled SKILL.md Routines", box=box.ROUNDED)
            sk_table.add_column("ID", style="bold cyan", no_wrap=True)
            sk_table.add_column("Skill", style="yellow")
            sk_table.add_column("Schedule", style="magenta")
            sk_table.add_column("State", justify="center")
            sk_table.add_column("Last Run", style="dim")
            sk_table.add_column("Last Status", justify="center")
            for sr in skill_routines:
                st_lbl = "[green]active[/green]" if sr.enabled else "[yellow]paused[/yellow]"
                ran_str = (
                    datetime.fromtimestamp(sr.last_run_at).strftime("%Y-%m-%d %H:%M:%S")
                    if sr.last_run_at is not None
                    else "never"
                )
                sk_table.add_row(sr.id, sr.skill_name, sr.schedule, st_lbl, ran_str, sr.last_status or "never")
            _console.print(sk_table)
        else:
            print(f"{'ID':<14} {'SKILL':<24} {'SCHEDULE':<18} {'STATE':<10} {'LAST RUN':<20} {'LAST STATUS'}")
            print("-" * 98)
            for sr in skill_routines:
                st_lbl = "active" if sr.enabled else "paused"
                ran_str = (
                    datetime.fromtimestamp(sr.last_run_at).strftime("%Y-%m-%d %H:%M:%S")
                    if sr.last_run_at is not None
                    else "never"
                )
                print(
                    f"{sr.id:<14} {sr.skill_name:<24} {sr.schedule:<18} "
                    f"{st_lbl:<10} {ran_str:<20} {sr.last_status or 'never'}"
                )

    if not legacy_routines:
        return

    history = {h.get("routine_id"): h.get("status") for h in db.sync_get_history(limit=100)}

    if _RICH and _console:
        from rich.table import Table

        table = Table(title="Autonomous Background Routines", box=box.ROUNDED)
        table.add_column("Name", style="bold cyan", no_wrap=True)
        table.add_column("Schedule", style="yellow")
        table.add_column("Action", style="magenta")
        table.add_column("Status", justify="center")
        table.add_column("Last Run", style="dim")
        table.add_column("Next Run", style="bold green")
        table.add_column("Last Result", justify="center")

        for r in legacy_routines:
            sched = f"{r['schedule_type']} ({r['schedule_expr']})"
            act_type = r.get("action_type", "prompt")
            payload = r.get("action_payload", "")
            if isinstance(payload, dict):
                act_str = f"{act_type}: {payload.get('tool', payload.get('hook', str(payload)))[:24]}"
            else:
                act_str = f"{act_type}: {str(payload)[:24]}"

            status_str = "[green]ENABLED[/green]" if r.get("enabled", 1) else "[yellow]DISABLED[/yellow]"

            last_run = r.get("last_run_at")
            last_run_str = datetime.fromtimestamp(last_run).strftime("%Y-%m-%d %H:%M:%S") if last_run else "Never"

            next_run = r.get("next_run_at")
            if not r.get("enabled", 1):
                next_run_str = "[yellow]Paused[/yellow]"
            elif next_run:
                next_run_str = datetime.fromtimestamp(next_run).strftime("%Y-%m-%d %H:%M:%S")
            else:
                next_run_str = "[dim]Pending[/dim]"

            last_st = history.get(r["id"], "-")
            if last_st == "success":
                res_str = "[green]SUCCESS[/green]"
            elif last_st == "failure":
                res_str = "[red]FAILURE[/red]"
            elif last_st == "timeout":
                res_str = "[yellow]TIMEOUT[/yellow]"
            else:
                res_str = "[dim]-[/dim]"

            table.add_row(r["name"], sched, act_str, status_str, last_run_str, next_run_str, res_str)

        _console.print(table)
    else:
        print(f"{'NAME':<20} {'SCHEDULE':<18} {'ACTION':<24} {'STATUS':<10} {'NEXT RUN':<20}")
        print("-" * 92)
        for r in legacy_routines:
            sched = f"{r['schedule_type']} ({r['schedule_expr']})"
            act = f"{r.get('action_type', '')}: {str(r.get('action_payload', ''))[:16]}"
            stat = "ENABLED" if r.get("enabled", 1) else "DISABLED"
            nxt = datetime.fromtimestamp(r["next_run_at"]).strftime("%Y-%m-%d %H:%M:%S") if r.get("next_run_at") else "Paused"
            print(f"{r['name']:<20} {sched:<18} {act:<24} {stat:<10} {nxt:<20}")


def cmd_routine_add(args: argparse.Namespace) -> None:
    """Add a scheduled SKILL.md routine (or legacy DB routine when --target is passed)."""
    from datetime import datetime

    schedule_expr = (
        getattr(args, "schedule", None)
        if getattr(args, "schedule", None) is not None
        else getattr(args, "schedule_pos", None)
    )
    if not schedule_expr:
        _routine_error(args, "Routine schedule is required: zelyr routine add <skill_name> <schedule>")

    target = getattr(args, "target", None)
    if target is None:
        from zelyr.engine.skills_and_memory import SkillRoutineStore

        store = SkillRoutineStore()
        enabled = not getattr(args, "disabled", False)
        try:
            created = store.add_routine(args.name, schedule_expr, enabled=enabled)
        except Exception as exc:
            _routine_error(args, str(exc))
            return
        if bool(getattr(args, "json", False)):
            print(json.dumps({"ok": True, "routine": created.to_dict()}, ensure_ascii=False, indent=2))
            return
        nxt_str = (
            datetime.fromtimestamp(created.next_run_at).strftime("%Y-%m-%d %H:%M:%S")
            if created.next_run_at
            else "Paused"
        )
        _print(f"[green]✓[/green] Added routine [bold]{created.skill_name}[/bold] ({created.schedule_type}: '{created.schedule}')")
        _print(f"  ID: {created.id} | Skill: {created.skill_name} | Next Run: {nxt_str}")
        return

    from zelyr.core.routine import RoutineEngine

    engine = RoutineEngine()
    enabled = not getattr(args, "disabled", False)

    try:
        routine = asyncio.run(
            engine.add_routine_async(
                name=args.name,
                schedule_expr=schedule_expr,
                schedule_type=getattr(args, "type", None),
                action_type=getattr(args, "action", "prompt"),
                action_payload=target,
                timeout_seconds=getattr(args, "timeout", 120.0),
                description=getattr(args, "description", ""),
                enabled=enabled,
            )
        )
        _notify_daemon_reload_routines()
        if bool(getattr(args, "json", False)):
            print(
                json.dumps(
                    {
                        "ok": True,
                        "routine": {
                            "id": routine.id,
                            "name": routine.name,
                            "schedule_type": routine.schedule_type,
                            "schedule_expr": routine.schedule_expr,
                            "action_type": routine.action_type,
                            "enabled": bool(routine.enabled),
                            "next_run_at": routine.next_run_at,
                        },
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return
        nxt_str = (
            datetime.fromtimestamp(routine.next_run_at).strftime("%Y-%m-%d %H:%M:%S")
            if routine.next_run_at
            else "Paused"
        )
        _print(f"[green]✓[/green] Added routine [bold]{routine.name}[/bold] ({routine.schedule_type}: '{routine.schedule_expr}')")
        _print(f"  ID: {routine.id} | Action: {routine.action_type} | Next Run: {nxt_str}")
    except Exception as exc:
        _routine_error(args, f"Failed to add routine: {exc}")


def cmd_routine_run(args: argparse.Namespace) -> None:
    """Manually trigger immediate execution of a SKILL.md or legacy routine."""
    from zelyr.engine.skills_and_memory import SkillRoutineRunner, SkillRoutineStore

    want_json = bool(getattr(args, "json", False))
    dry_run = bool(getattr(args, "dry_run", False))
    use_llm = bool(getattr(args, "llm", False))
    store = SkillRoutineStore()
    if store.get_routine(args.name_or_id) is not None:
        runner = SkillRoutineRunner()
        try:
            res = asyncio.run(runner.run_routine(args.name_or_id, dry_run=dry_run, use_llm=use_llm))
        except Exception as exc:
            _routine_error(args, str(exc))
            return
        if want_json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            rtn = res.get("routine") or {}
            _print(
                f"[cyan]▶[/cyan] Routine [bold]{rtn.get('skill_name', args.name_or_id)}[/bold] "
                f"({rtn.get('id', '')}) -> {res.get('status')}: {res.get('summary')}"
            )
        if res.get("status") in ("error", "timeout", "blocked"):
            sys.exit(1)
        return

    from zelyr.core.routine import RoutineDatabase, RoutineEngine

    db = RoutineDatabase()
    routine = asyncio.run(db.get_routine(args.name_or_id))
    if not routine:
        _routine_error(args, f"Routine '{args.name_or_id}' not found.")
        return

    if not want_json:
        _print(f"[cyan]▶[/cyan] Executing routine [bold]{routine.name}[/bold] ({routine.action_type})...")
    engine = RoutineEngine()
    run = asyncio.run(engine.execute_routine_once(routine))

    if want_json:
        print(
            json.dumps(
                {
                    "status": run.status,
                    "duration_seconds": run.duration_seconds,
                    "output": run.output,
                    "error": run.error,
                    "routine": {"id": routine.id, "name": routine.name, "action_type": routine.action_type},
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        if run.status != "success":
            sys.exit(1)
        return

    if run.status == "success":
        _print(f"[bold green]✓ Execution succeeded[/bold green] ({run.duration_seconds:.2f}s)")
        if run.output:
            _print(f"[bold]Output:[/bold]\n{run.output}")
    elif run.status == "timeout":
        _print(f"[bold yellow]⚠ Execution timed out[/bold yellow] after {run.duration_seconds:.2f}s")
        if run.error:
            _print(f"[yellow]{run.error}[/yellow]")
        sys.exit(1)
    else:
        _print(f"[bold red]✗ Execution failed[/bold red] ({run.duration_seconds:.2f}s)")
        if run.error:
            _print(f"[red]{run.error}[/red]")
        sys.exit(1)


def cmd_approve(args: argparse.Namespace) -> None:
    """List, approve, or deny pending remote policy approval tickets."""
    from zelyr.engine.approvals import list_pending_approvals, resolve_approval

    want_json = bool(getattr(args, "json", False))
    action = getattr(args, "approve_cmd", None) or "list"

    if action in ("list", "ls", None):
        tickets = list_pending_approvals()
        payload = {"ok": True, "count": len(tickets), "approvals": tickets}
        if want_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return
        if not tickets:
            _print("[dim]No pending approvals.[/dim]")
            return
        for ticket in tickets:
            _print(
                f"{ticket.get('id')}  {ticket.get('tool')}  "
                f"source={ticket.get('source')}  {ticket.get('reason')}"
            )
        return

    approval_id = str(getattr(args, "approval_id", "") or "").strip()
    if not approval_id:
        _routine_error(args, f"Usage: zelyr approve {action} <approval_id>")
        return
    result = resolve_approval(approval_id, approved=(action == "allow"))
    if want_json:
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    elif result.get("ok"):
        _print(
            f"[green]✓[/green] Approval {approval_id} {result.get('status')}"
            + (
                f" — execution: {result.get('execution', {}).get('status')}"
                if action == "allow"
                else ""
            )
        )
    else:
        _print(f"[yellow]Approval:[/yellow] {result.get('error')}")
    if not result.get("ok"):
        sys.exit(1)


def cmd_undo(args: argparse.Namespace) -> None:
    """List or restore non-destructive pre-edit file checkpoints."""
    from zelyr.engine.checkpoints import list_checkpoints, undo_last_checkpoint

    want_json = bool(getattr(args, "json", False))
    checkpoint_id = getattr(args, "checkpoint_id", None)
    if bool(getattr(args, "diff", False)):
        from zelyr.engine.checkpoints import diff_checkpoint

        result = diff_checkpoint(checkpoint_id)
        if want_json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        elif not result.get("ok"):
            _print(f"[yellow]Diff:[/yellow] {result.get('error')}")
        elif not result.get("changed"):
            _print(f"[dim]No changes since checkpoint {result.get('checkpoint')}.[/dim]")
        else:
            print(result.get("diff") or "")
        if not result.get("ok"):
            sys.exit(1)
        return
    if bool(getattr(args, "list", False)):
        records = list_checkpoints(limit=10)
        payload = {"ok": True, "count": len(records), "checkpoints": records}
        if want_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return
        if not records:
            _print("[dim]No file checkpoints recorded yet.[/dim]")
            return
        for record in records:
            _print(
                f"{record.get('id')}  {record.get('path')}  "
                f"{'existed' if record.get('existed') else 'created'}  "
                f"{record.get('reason', '')}"
            )
        return

    result = undo_last_checkpoint(checkpoint_id)
    if want_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif result.get("ok"):
        _print(
            f"[green]✓[/green] Restored [bold]{result.get('path')}[/bold] "
            f"from checkpoint {result.get('checkpoint')}"
        )
    else:
        _print(f"[yellow]Undo:[/yellow] {result.get('error')}")
    if not result.get("ok"):
        sys.exit(1)


def _mask_secret(value: Any) -> str:
    text = str(value or "")
    return f"…{text[-4:]}" if text else ""


def cmd_bridge(args: argparse.Namespace) -> None:
    """Unified supervisor for the gateway + Telegram/Discord/Stoat bridges."""
    from zelyr.engine.gateway import (
        bridge_status,
        create_gateway_server,
        render_bridge_service_unit,
        write_bridge_unit,
    )

    want_json = bool(getattr(args, "json", False))
    action = getattr(args, "bridge_supervisor_cmd", None) or "status"

    if action == "systemd":
        host = str(getattr(args, "host", None) or "127.0.0.1")
        port = int(getattr(args, "port", None) or 41146)
        interval = float(getattr(args, "interval", 3.0) or 3.0)
        if bool(getattr(args, "write", False)):
            unit_dir = Path(getattr(args, "unit_dir", None) or "~/.config/systemd/user").expanduser()
            try:
                written = write_bridge_unit(unit_dir, host=host, port=port, interval=interval)
            except OSError as exc:
                _routine_error(args, f"Could not write bridge unit: {exc}")
                return
            payload = {"ok": True, "written": True, **written}
        else:
            payload = {
                "ok": True,
                "written": False,
                "unit": render_bridge_service_unit(host=host, port=port, interval=interval),
            }
        if want_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        elif payload.get("written"):
            _print(f"[green]✓[/green] Wrote bridge unit -> {payload['path']}")
            if payload.get("backup"):
                _print(f"  backup: {payload['backup']}")
            _print("  enable with: systemctl --user daemon-reload && systemctl --user enable --now zelyr-bridge")
        else:
            print(payload["unit"])
        return

    if action == "serve":
        import signal
        import threading
        import time

        from zelyr.engine.chat_bridges import DiscordBridge, DiscordConfigStore, StoatBridge, StoatConfigStore
        from zelyr.engine.telegram_bridge import TelegramBridge, TelegramConfigStore

        host = str(getattr(args, "host", None) or "127.0.0.1")
        port = int(getattr(args, "port", None) or 41146)
        interval = float(getattr(args, "interval", 3.0) or 3.0)
        try:
            server = create_gateway_server(host, port)
        except OSError as exc:
            _routine_error(args, f"Could not bind gateway {host}:{port}: {exc}")
            return

        stop = threading.Event()

        def _loop(fn: Any) -> None:
            while not stop.is_set():
                try:
                    fn()
                except Exception:
                    pass
                stop.wait(max(0.5, interval))

        threads = []
        if TelegramConfigStore().load().get("bot_token"):
            threads.append(threading.Thread(target=_loop, args=(TelegramBridge().poll_once,), daemon=True))
        if DiscordConfigStore().load().get("bot_token"):
            threads.append(threading.Thread(target=_loop, args=(DiscordBridge().poll_once,), daemon=True))
        if StoatConfigStore().load().get("bot_token"):
            threads.append(threading.Thread(target=_loop, args=(StoatBridge().poll_once,), daemon=True))
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        for thread in threads:
            thread.start()

        def _handle_signal(_signum: int, _frame: Any) -> None:
            stop.set()

        try:
            signal.signal(signal.SIGINT, _handle_signal)
            signal.signal(signal.SIGTERM, _handle_signal)
        except (ValueError, OSError):
            pass

        _print(f"[bold]Zelyr bridge supervisor[/bold] gateway=http://{host}:{port} channels={len(threads)}")
        try:
            while not stop.is_set():
                time.sleep(0.2)
        except KeyboardInterrupt:
            stop.set()
        finally:
            stop.set()
            server.shutdown()
            server.server_close()
            server_thread.join(timeout=5)
            for thread in threads:
                thread.join(timeout=2)
        payload = {"ok": True, "stopped": True, "channels": len(threads), "host": host, "port": port}
        if want_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        return

    payload = bridge_status()
    if want_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    _print(f"[bold]Zelyr bridge status[/bold] ({payload['configured_count']} configured)")
    for name, info in payload["channels"].items():
        state = "[green]ready[/green]" if info.get("configured") else "[dim]not configured[/dim]"
        extra = ""
        if name == "telegram" and info.get("allowed_chat_id"):
            extra = f" chat={info['allowed_chat_id']}"
        elif name in ("discord", "stoat"):
            extra = f" channels={len(info.get('channels') or [])} users={len(info.get('users') or [])}"
        elif name == "whatsapp":
            extra = f" mode={info.get('mode')} phones={len(info.get('phones') or [])}"
        elif name == "gateway":
            extra = f" {info.get('host')}:{info.get('port')}"
        _print(f"  {name:<9} {state}{extra}")


def cmd_gateway(args: argparse.Namespace) -> None:
    """Run and manage the bearer-authenticated mobile/Tailscale HTTP gateway."""
    from zelyr.engine.gateway import GatewayConfigStore, create_gateway_server

    want_json = bool(getattr(args, "json", False))
    foreground_flag = bool(getattr(args, "foreground", False))
    raw_action = getattr(args, "gateway_cmd", None)
    if raw_action is None:
        action = "serve" if foreground_flag else "start"
    elif raw_action == "foreground":
        action = "serve"
    else:
        action = raw_action
    store = GatewayConfigStore()

    if action == "setup":
        config = store.setup(
            host=str(getattr(args, "host", "127.0.0.1") or "127.0.0.1"),
            port=int(getattr(args, "port", 41146) or 41146),
            rotate=bool(getattr(args, "rotate", False)),
        )
        payload = {
            "ok": True,
            "path": str(store.path),
            "host": config["host"],
            "port": config["port"],
            "token": config["bearer_token"],
        }
        if want_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            _print(f"[green]✓[/green] Gateway configured -> {store.path} (0o600)")
            _print(f"  bearer token: {config['bearer_token']}")
            _print(f"  bind: http://{config['host']}:{config['port']}/v1/health")
        return

    if action == "approve":
        import urllib.error
        import urllib.request

        port = int(getattr(args, "port", 41146) or 41146)
        base = f"http://127.0.0.1:{port}"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(f"{base}/v1/pair/pending", timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            _routine_error(args, f"Could not reach local gateway on {base}: {exc}")
            return
        pending = list(data.get("pending") or [])
        if want_json:
            print(json.dumps({"ok": True, "pending": pending}, ensure_ascii=False, indent=2))
            return
        if not pending:
            _print("[dim]No pending pairing requests.[/dim]")
            return
        req = pending[0]
        choices = list(req.get("choices") or [])
        _print(f"[bold]Pairing request[/bold] from [cyan]{req.get('device_name')}[/cyan] (expires in {req.get('expires_in')}s)")
        _print(f"  Choices: {', '.join(str(c) for c in choices)}   (or 'd' to deny)")
        try:
            entered = input("Enter matching number from your phone (or d to deny): ").strip()
        except EOFError:
            entered = ""
        if entered.lower() in ("d", "deny"):
            payload = {"pair_id": req["pair_id"], "action": "deny"}
        else:
            payload = {"pair_id": req["pair_id"], "choice": entered}
        body = json.dumps(payload).encode("utf-8")
        http_req = urllib.request.Request(
            f"{base}/v1/pair/respond",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with opener.open(http_req, timeout=5) as resp:
                res = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            res = json.loads(exc.read().decode("utf-8") or "{}")
        status = str(res.get("status") or "unknown")
        if status == "approved":
            _print("[green]✓[/green] Pairing approved.")
        else:
            _print(f"[yellow]Pairing {status}.[/yellow] {res.get('error') or ''}".strip())
        return

    if action == "pair":
        import time as _time
        import urllib.error
        import urllib.request
        from zelyr.engine.gateway import build_pair_bundle, render_qr_terminal

        port = int(getattr(args, "port", 41146) or 41146)
        if getattr(args, "qr", False):
            from zelyr.engine.gateway import GatewayConfigStore

            base = f"http://127.0.0.1:{port}"
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            start_body: Dict[str, Any] = {}
            host_arg = str(getattr(args, "host", "AUTO") or "AUTO").strip()
            if host_arg.upper() != "AUTO":
                start_body["host_url"] = host_arg if "://" in host_arg else f"http://{host_arg}:{port}"
            req_headers: Dict[str, str] = {"Content-Type": "application/json"}
            try:
                stored_tok = str(GatewayConfigStore().load().get("bearer_token") or "").strip()
                if stored_tok:
                    req_headers["Authorization"] = f"Bearer {stored_tok}"
            except Exception:
                pass
            http_req = urllib.request.Request(
                f"{base}/v1/pair/start",
                data=json.dumps(start_body).encode("utf-8"),
                headers=req_headers,
                method="POST",
            )
            try:
                with opener.open(http_req, timeout=5) as resp:
                    session = json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                hint = (
                    " (running gateway may be from an older version — run 'zelyr gateway restart' and retry)"
                    if exc.code in (401, 404)
                    else ""
                )
                _routine_error(args, f"Could not start QR pairing session on {base}: HTTP {exc.code}{hint}")
                return
            except Exception as exc:
                _routine_error(args, f"Could not start QR pairing session on {base}: {exc}")
                return
            if want_json:
                print(json.dumps(session, ensure_ascii=False, indent=2))
                return
            qr_uri = str(session.get("qr_uri") or "")
            target = str(session.get("target_number") or session.get("code") or "")
            expires_in = int(session.get("expires_in") or 180)
            pair_id = str(session.get("pairing_id") or "")
            _print("[bold]Zelyr QR + 3-Number Pairing[/bold]")
            qr_ascii = render_qr_terminal(qr_uri)
            if qr_ascii:
                print(qr_ascii)
            else:
                _print("[dim](Install optional 'segno' package to render terminal QR art.)[/dim]")
            _print(f"  Target number on phone: [bold cyan]{target}[/bold cyan]")
            _print(f"  Expires in: {expires_in}s")
            _print(f"  Pairing URI: {qr_uri}")
            deadline = _time.monotonic() + expires_in
            while _time.monotonic() < deadline:
                _time.sleep(2.0)
                try:
                    with opener.open(f"{base}/v1/pair/status/{pair_id}", timeout=5) as st_resp:
                        st_data = json.loads(st_resp.read().decode("utf-8"))
                except Exception:
                    continue
                st = str(st_data.get("status") or "pending")
                if st == "confirmed":
                    _print("[green]✓[/green] Mobile device paired successfully.")
                    return
                if st in ("rejected", "expired", "denied"):
                    _print(f"[yellow]Pairing {st}.[/yellow] Re-run `zelyr gateway pair --qr` to regenerate.")
                    return
            _print("[yellow]Pairing expired.[/yellow] Re-run `zelyr gateway pair --qr` to regenerate.")
            return

        bundle = build_pair_bundle(
            host=str(getattr(args, "host", "AUTO") or "AUTO"),
            port=port,
        )
        if want_json:
            print(json.dumps(bundle, ensure_ascii=False, indent=2))
            return
        _print(f"[bold]Zelyr mobile pairing bundle[/bold] -> {bundle['path']} (0o600)")
        _print(f"  webui_url:    {bundle['pwa_url']}")
        _print(f"  base_url:     {bundle['base_url']}")
        _print(f"  tailscale:    {bundle['tailscale_serve_cmd']}")
        _print(f"  bearer_token: {bundle['bearer_token']}")
        _print(f"  health:       {bundle['endpoints']['health']}")
        _print(f"  chat:         POST {bundle['endpoints']['chat']}")
        _print(f"  test:         {bundle['curl_status']}")
        return

    if action in ("start", "restart"):
        from zelyr.engine.gateway import ensure_tailscale_serve
        from zelyr.engine.gateway_daemon import restart_gateway_daemon, start_gateway_daemon

        explicit_host = getattr(args, "host", None)
        port_arg = getattr(args, "port", None)
        no_tailscale = bool(getattr(args, "no_tailscale", False))
        no_token = bool(getattr(args, "no_token", False))
        https_port = getattr(args, "https_port", None)

        fn = restart_gateway_daemon if action == "restart" else start_gateway_daemon
        res = fn(
            host=explicit_host,
            port=port_arg,
            no_tailscale=no_tailscale,
            https_port=https_port,
        )
        if not res.get("ok"):
            if want_json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                _routine_error(args, f"{res.get('error')} (log: {res.get('log_path')})")
            return

        eff_host = str(res.get("host") or "127.0.0.1")
        eff_port = int(res.get("port") or 41146)
        ts_info: Optional[Dict[str, Any]] = None
        if eff_host in ("127.0.0.1", "localhost") and not no_tailscale:
            ts_info = ensure_tailscale_serve(eff_port, https_port=https_port)
        phone_url = (ts_info or {}).get("public_url")
        res["phone_https_url"] = phone_url

        if want_json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return

        state_lbl = "already running" if res.get("status") == "already_running" else res.get("status", "started")
        _print(f"[bold]Zelyr gateway[/bold] {state_lbl} in background (pid={res.get('pid')})")
        _print(f"  Local URL:     {res.get('local_url')}")
        if res.get("phone_ip_url"):
            _print(f"  Phone (IP):    {res['phone_ip_url']}")
        if phone_url:
            _print(f"  Phone (HTTPS): {phone_url}")
        _print(f"  Logs:          {res.get('log_path')}")
        _print(f"  Config:        {res.get('config_path')}")
        if sys.stdout.isatty() and not no_token:
            token = str(store.load().get("bearer_token") or "")
            if token:
                _print(f"  Token:         {token}")
                if res.get("phone_ip_url"):
                    _print(f"  One-tap (IP):  {res['phone_ip_url']}#token={token}")
                if phone_url:
                    _print(f"  One-tap (TLS): {phone_url}#token={token}")
        return

    if action == "stop":
        from zelyr.engine.gateway_daemon import stop_gateway_daemon

        res = stop_gateway_daemon()
        if want_json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return
        if res.get("status") == "stopped":
            _print(f"[green]✓[/green] Gateway stopped (pid={res.get('pid')})")
        else:
            _print("Gateway is not running.")
        return

    if action == "logs":
        from zelyr.engine.gateway_daemon import read_gateway_logs

        lines_n = int(getattr(args, "lines", 50) or 50)
        text = read_gateway_logs(lines=lines_n)
        if want_json:
            print(json.dumps({"ok": True, "logs": text}, ensure_ascii=False, indent=2))
            return
        _print(text or "(no gateway logs yet)")
        return

    if action == "autostart":
        from zelyr.engine.gateway_daemon import get_gateway_autostart_status, set_gateway_autostart

        sub_act = getattr(args, "autostart_cmd", None) or "status"
        if sub_act == "on":
            res = set_gateway_autostart(True)
        elif sub_act == "off":
            res = set_gateway_autostart(False)
        else:
            res = get_gateway_autostart_status()
        if want_json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return
        if res.get("error"):
            _routine_error(args, str(res["error"]))
            return
        _print(
            f"[bold]Gateway autostart:[/bold] {'enabled' if res.get('enabled') else 'disabled'} "
            f"({res.get('unit_path') or res.get('detail') or 'ok'})"
        )
        return

    if action == "serve":
        cfg_data = store.load()
        explicit_host = getattr(args, "host", None)
        host = str(explicit_host or cfg_data.get("host") or "127.0.0.1")
        port = int(getattr(args, "port", None) or cfg_data.get("port") or 41146)
        no_tailscale = bool(getattr(args, "no_tailscale", False))
        no_token = bool(getattr(args, "no_token", False))
        https_port = getattr(args, "https_port", None)
        loopback_bind = host in ("127.0.0.1", "localhost")
        auto_tailscale = loopback_bind and not explicit_host and not no_tailscale

        from zelyr.engine.gateway import detect_tailscale_ipv4, ensure_tailscale_serve

        ts_ip: Optional[str] = detect_tailscale_ipv4() if auto_tailscale else None
        try:
            server = create_gateway_server(host, port, extra_hosts=[ts_ip] if ts_ip else None)
        except OSError as exc:
            _routine_error(args, f"Could not bind {host}:{port}: {exc}")
            return

        bind_errors = dict(getattr(server, "extra_bind_errors", {}) or {})
        if ts_ip and ts_ip in bind_errors:
            _print(f"  Warning: could not bind Tailscale IP {ts_ip}:{port}: {bind_errors[ts_ip]}")
            ts_ip = None

        ts_info: Optional[Dict[str, Any]] = None
        if loopback_bind and not no_tailscale:
            ts_info = ensure_tailscale_serve(port, https_port=https_port)

        local_url = f"http://{host}:{port}/"
        ip_url = f"http://{ts_ip}:{port}/" if ts_ip else None
        phone_url = (ts_info or {}).get("public_url")
        disable_cmd = (ts_info or {}).get("disable_cmd")

        _print("[bold]Zelyr gateway[/bold] running (Ctrl+C to stop)")
        _print(f"  Local URL:     {local_url}")
        if ip_url:
            _print(f"  Phone (IP):    {ip_url}")
        if ts_info and ts_info.get("status") not in ("reused", "configured"):
            _print(f"  Tailscale:     {ts_info.get('message')}")
            if ts_info.get("action_cmd"):
                _print(f"  Action:        {ts_info['action_cmd']}")
        if phone_url:
            _print(f"  Phone (HTTPS): {phone_url}")
        _print(f"  Config:        {store.path}")
        if disable_cmd:
            _print(f"  Turn off:      {disable_cmd}")

        if sys.stdout.isatty() and not no_token and not want_json:
            token = str(cfg_data.get("bearer_token") or "")
            if token:
                _print(f"  Token:         {token}")
                if ip_url:
                    _print(f"  One-tap (IP):  {ip_url}#token={token}")
                if phone_url:
                    _print(f"  One-tap (TLS): {phone_url}#token={token}")
                if not ip_url and not phone_url:
                    _print(f"  One-tap:       {local_url}#token={token}")

        try:
            server.serve_forever()
        except KeyboardInterrupt:
            if disable_cmd:
                _print(f"\nZelyr gateway stopped. (Tailscale Serve kept active; run `{disable_cmd}` to disable.)")
            else:
                _print("\nZelyr gateway stopped.")
        finally:
            server.server_close()
        return

    from zelyr.engine.gateway_daemon import get_gateway_daemon_status

    config = store.load()
    daemon = get_gateway_daemon_status()
    payload = {
        "ok": True,
        "configured": bool(config.get("bearer_token")),
        "running": daemon.get("running", False),
        "pid": daemon.get("pid"),
        "path": str(store.path),
        "host": daemon.get("host") or config.get("host") or "127.0.0.1",
        "port": int(daemon.get("port") or config.get("port") or 41146),
        "local_url": daemon.get("local_url"),
        "phone_ip_url": daemon.get("phone_ip_url"),
        "log_path": daemon.get("log_path"),
        "autostart": daemon.get("autostart"),
        "token_suffix": _mask_secret(config.get("bearer_token")),
    }
    if want_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    state_str = f"running (pid={payload['pid']})" if payload["running"] else "stopped"
    _print(
        f"[bold]Gateway:[/bold] {state_str} · {payload['local_url']} "
        f"(token={payload['token_suffix'] or 'unset'}, config={payload['path']})"
    )


def _cmd_chat_bridge(args: argparse.Namespace, kind: str) -> None:
    want_json = bool(getattr(args, "json", False))
    action = getattr(args, "bridge_cmd", None) or "status"
    if kind == "discord":
        from zelyr.engine.chat_bridges import DiscordBridge, DiscordConfigStore

        store = DiscordConfigStore()
        bridge_cls = DiscordBridge
    else:
        from zelyr.engine.chat_bridges import StoatBridge, StoatConfigStore

        store = StoatConfigStore()
        bridge_cls = StoatBridge

    def _run_bridge(**kwargs: Any) -> Any:
        return bridge_cls(**kwargs)

    if action == "setup":
        updates: Dict[str, Any] = {}
        if getattr(args, "token", None):
            updates["bot_token"] = args.token
        if getattr(args, "channel_id", None):
            updates["channel_id"] = args.channel_id
            updates["allowed_channel_ids"] = [args.channel_id]
        if getattr(args, "user_id", None):
            updates["allowed_user_ids"] = [args.user_id]
        if getattr(args, "bot_user_id", None):
            updates["bot_user_id"] = args.bot_user_id
        if kind == "stoat" and getattr(args, "api_url", None):
            updates["api_url"] = args.api_url
        try:
            config = store.setup(**updates)
        except OSError as exc:
            _routine_error(args, f"Could not save {store.path}: {exc}")
            return
        payload = {
            "ok": True,
            "path": str(store.path),
            "configured": bool(config.get("bot_token")),
            "channel_id": config.get("channel_id") or "",
            "allowed_channel_ids": config.get("allowed_channel_ids") or [],
            "allowed_user_ids": config.get("allowed_user_ids") or [],
        }
        if want_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            _print(f"[green]✓[/green] {kind.title()} configured -> {store.path} (0o600)")
        return

    if action == "poll-once":
        try:
            result = _run_bridge().poll_once()
        except Exception as exc:
            _routine_error(args, f"{kind.title()} poll failed: {exc}")
            return
        if want_json:
            print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
            return
        if not result.get("ok"):
            _print(f"[yellow]{kind.title()}:[/yellow] {result.get('error')}")
            sys.exit(1)
        _print(
            f"[bold]{kind.title()} poll:[/bold] processed={result.get('processed', 0)} "
            f"skipped={result.get('skipped', 0)}"
        )
        return

    if action == "serve":
        interval = float(getattr(args, "interval", 3.0) or 3.0)
        _print(f"[bold]{kind.title()} bridge[/bold] polling every {interval:.1f}s (Ctrl+C to stop)")
        try:
            summary = _run_bridge().serve(interval=interval)
        except KeyboardInterrupt:
            summary = {"ok": True, "polls": 0, "processed": 0, "skipped": 0, "stopped": True}
        if want_json:
            print(json.dumps(summary, ensure_ascii=False, indent=2))
        else:
            _print(
                f"[bold]{kind.title()} bridge stopped:[/bold] polls={summary.get('polls', 0)} "
                f"processed={summary.get('processed', 0)} skipped={summary.get('skipped', 0)}"
            )
        if not summary.get("ok"):
            sys.exit(1)
        return

    config = store.load()
    token = str(config.get("bot_token") or "")
    payload = {
        "ok": True,
        "configured": bool(token),
        "path": str(store.path),
        "channel_id": str(config.get("channel_id") or ""),
        "allowed_channel_ids": config.get("allowed_channel_ids") or [],
        "allowed_user_ids": config.get("allowed_user_ids") or [],
        "token_suffix": _mask_secret(token),
    }
    if want_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    if not payload["configured"]:
        _print(f"[dim]{kind.title()} is not configured. Run `zelyr {kind} setup`.[/dim]")
        return
    _print(
        f"[bold]{kind.title()}:[/bold] channel={payload['channel_id'] or '-'} "
        f"token={payload['token_suffix']} users={len(payload['allowed_user_ids'])}"
    )


def cmd_discord(args: argparse.Namespace) -> None:
    """Configure or poll the Discord REST bridge."""
    _cmd_chat_bridge(args, "discord")


def cmd_stoat(args: argparse.Namespace) -> None:
    """Configure or poll the Stoat REST bridge."""
    _cmd_chat_bridge(args, "stoat")


def cmd_whatsapp(args: argparse.Namespace) -> None:
    """Configure the WhatsApp bridge/cloud webhook channel."""
    from zelyr.engine.gateway import WhatsAppConfigStore

    want_json = bool(getattr(args, "json", False))
    action = getattr(args, "whatsapp_cmd", None) or "status"
    store = WhatsAppConfigStore()

    if action == "setup":
        updates: Dict[str, Any] = {}
        for attr, key in (
            ("mode", "mode"),
            ("api_url", "api_url"),
            ("token", "api_token"),
            ("verify_token", "verify_token"),
            ("phone_number_id", "phone_number_id"),
        ):
            value = getattr(args, attr, None)
            if value:
                updates[key] = value
        phone = getattr(args, "phone_number", None)
        if phone:
            updates["allowed_phone_numbers"] = [phone]
        try:
            config = store.setup(**updates)
        except OSError as exc:
            _routine_error(args, f"Could not save {store.path}: {exc}")
            return
        payload = {"ok": True, "path": str(store.path), "mode": config.get("mode"), "phones": config.get("allowed_phone_numbers") or []}
        if want_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            _print(f"[green]✓[/green] WhatsApp configured -> {store.path} (0o600)")
        return

    config = store.load()
    payload = {
        "ok": True,
        "configured": bool(config),
        "path": str(store.path),
        "mode": config.get("mode") or "bridge",
        "api_url": config.get("api_url") or "",
        "allowed_phone_numbers": config.get("allowed_phone_numbers") or [],
        "token_suffix": _mask_secret(config.get("api_token")),
    }
    if want_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    _print(
        f"[bold]WhatsApp:[/bold] mode={payload['mode']} "
        f"phones={', '.join(payload['allowed_phone_numbers']) or '(none)'}"
    )


def cmd_telegram(args: argparse.Namespace) -> None:
    """Configure or run the outbound-only Telegram remote bridge."""
    from zelyr.engine.telegram_bridge import TelegramBridge, TelegramConfigStore

    want_json = bool(getattr(args, "json", False))
    action = getattr(args, "telegram_cmd", None) or "status"
    store = TelegramConfigStore()

    if action == "setup":
        token = str(getattr(args, "token", "") or "").strip()
        chat_id = str(getattr(args, "chat_id", "") or "").strip()
        if not token or not chat_id:
            _routine_error(args, "Usage: zelyr telegram setup --token <BOT_TOKEN> --chat-id <CHAT_ID>")
            return
        try:
            store.setup(token, chat_id)
        except OSError as exc:
            _routine_error(args, f"Could not save telegram.json: {exc}")
            return
        payload = {
            "ok": True,
            "path": str(store.path),
            "configured": True,
            "allowed_chat_id": chat_id,
        }
        if want_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            _print(f"[green]✓[/green] Telegram configured -> {store.path} (0o600)")
        return

    if action == "poll-once":
        try:
            result = TelegramBridge().poll_once(timeout=0)
        except Exception as exc:
            _routine_error(args, f"Telegram poll failed: {exc}")
            return
        if want_json:
            print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
            return
        if not result.get("ok"):
            _print(f"[yellow]Telegram:[/yellow] {result.get('error')}")
            sys.exit(1)
        _print(
            f"[bold]Telegram poll:[/bold] processed={result.get('processed', 0)} "
            f"ignored={result.get('ignored', 0)}"
        )
        return

    if action == "serve":
        interval = float(getattr(args, "interval", 3.0) or 3.0)
        bridge = TelegramBridge()
        _print(f"[bold]Telegram bridge[/bold] polling outbound every {interval:.1f}s (Ctrl+C to stop)")
        try:
            summary = bridge.serve(interval=interval)
        except KeyboardInterrupt:
            summary = {"ok": True, "polls": 0, "processed": 0, "ignored": 0, "stopped": True}
        if want_json:
            print(json.dumps(summary, ensure_ascii=False, indent=2))
        else:
            _print(
                f"[bold]Telegram bridge stopped:[/bold] polls={summary.get('polls', 0)} "
                f"processed={summary.get('processed', 0)} ignored={summary.get('ignored', 0)}"
            )
        if not summary.get("ok"):
            sys.exit(1)
        return

    config = store.load()
    token = str(config.get("bot_token") or "")
    payload = {
        "ok": True,
        "configured": bool(token and config.get("allowed_chat_id")),
        "path": str(store.path),
        "allowed_chat_id": str(config.get("allowed_chat_id") or ""),
        "last_update_id": int(config.get("last_update_id") or 0),
        "token_suffix": token[-4:] if token else "",
    }
    if want_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    if not payload["configured"]:
        _print("[dim]Telegram is not configured. Run `zelyr telegram setup`.[/dim]")
        return
    _print(
        f"[bold]Telegram:[/bold] configured (chat_id={payload['allowed_chat_id']}, "
        f"token=…{payload['token_suffix']}, last_update_id={payload['last_update_id']})"
    )


def cmd_goal(args: argparse.Namespace) -> None:
    """Create, list, advance, pause, or remove durable multi-step goals."""
    from zelyr.engine import goals

    want_json = bool(getattr(args, "json", False))
    action = getattr(args, "goal_cmd", None) or "list"

    if action == "add":
        title = str(getattr(args, "title", "") or "").strip()
        steps = list(getattr(args, "steps", None) or [])
        try:
            result = goals.create_goal(title, steps or None)
        except ValueError as exc:
            _routine_error(args, str(exc))
            return
        payload = {"ok": True, **result}
        if want_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            goal = result["goal"]
            _print(f"[green]✓[/green] Created goal [bold]{goal['id']}[/bold]: {goal['title']}")
            for step in goal["steps"]:
                _print(f"  {step['id']}  {step['title']}")
        return

    if action in ("list", "ls"):
        items = goals.list_goals()
        payload = {"ok": True, "count": len(items), "goals": items}
        if want_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return
        if not items:
            _print("[dim]No goals configured. Run `zelyr goal add <title>`.[/dim]")
            return
        for goal in items:
            done = sum(1 for st in goal.get("steps") or [] if st.get("status") == "done")
            total = len(goal.get("steps") or [])
            _print(f"{goal.get('id')}  [{goal.get('status')}]  {done}/{total}  {goal.get('title')}")
        return

    goal_id = str(getattr(args, "goal_id", "") or "").strip()
    if not goal_id:
        _routine_error(args, f"Usage: zelyr goal {action} <goal_id>")
        return
    if action == "step":
        result = goals.advance_goal(goal_id)
    elif action == "pause":
        result = goals.pause_goal(goal_id)
    elif action == "remove":
        result = goals.remove_goal(goal_id)
    else:
        _routine_error(args, f"Unknown goal action '{action}'.")
        return
    if want_json:
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    elif result.get("ok"):
        _print(f"[green]✓[/green] Goal {goal_id} -> {(result.get('goal') or {}).get('status', result.get('removed', 'ok'))}")
    else:
        _print(f"[yellow]Goal:[/yellow] {result.get('error')}")
    if not result.get("ok"):
        sys.exit(1)


def cmd_fix(args: argparse.Namespace) -> None:
    """Run a bounded self-repair loop: repair -> test -> repeat."""
    from zelyr.tools.run_tests import run_self_repair_loop

    want_json = bool(getattr(args, "json", False))
    issue = " ".join(str(part) for part in (getattr(args, "issue", None) or [])).strip()
    if not issue:
        _routine_error(args, "Usage: zelyr fix \"<issue>\" [--path FILE] [--test-cmd CMD]")
        return
    try:
        result = run_self_repair_loop(
            issue,
            target_path=getattr(args, "path", None) or None,
            test_cmd=getattr(args, "test_cmd", None) or None,
            max_attempts=int(getattr(args, "max_attempts", 3) or 3),
        )
    except Exception as exc:
        _routine_error(args, f"Self-repair failed: {exc}")
        return
    if want_json:
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    elif result.get("ok"):
        _print(
            f"[green]✓[/green] Repair loop succeeded after "
            f"{len(result.get('attempts') or [])} attempt(s)."
        )
    else:
        _print(f"[yellow]Repair loop:[/yellow] {result.get('error')}")
        test = result.get("test") or {}
        for failed in (test.get("failed_tests") or [])[:5]:
            _print(f"  {failed}")
    if not result.get("ok"):
        sys.exit(1)


def cmd_init(args: argparse.Namespace) -> None:
    """Idempotently bootstrap SOUL.md, HEARTBEAT.md, starter workflows, and MODELS.md."""
    from zelyr.engine.briefing import bootstrap_workstation

    want_json = bool(getattr(args, "json", False))
    try:
        report = bootstrap_workstation(force=bool(getattr(args, "force", False)))
    except Exception as exc:
        _routine_error(args, f"Initialization failed: {exc}")
        return
    try:
        from zelyr.engine.edge_profile import detect_hardware_limits
        from zelyr.engine.models_registry import parse_models_md, sync_models_registry
        from zelyr.engine.profile_presets import get_active_profile

        sync_summary = sync_models_registry()
        hw = detect_hardware_limits()
        vram_gb = hw.get("vram_gb")
        reg_models = [m for m in parse_models_md(sync_summary.path) if m.installed and m.enabled]
        if vram_gb is not None and vram_gb < 6.0:
            rec_cand = next((m for m in reg_models if m.tier == "tiny"), reg_models[0] if reg_models else None)
        else:
            rec_cand = next((m for m in reg_models if m.tier in ("small", "medium")), reg_models[0] if reg_models else None)
        rec_model = rec_cand.name if rec_cand is not None else "qwen3:1.7b"
        report["models_registry"] = sync_summary.format_summary()
        report["recommended_model"] = rec_model
        report["active_profile"] = get_active_profile().name
        report["first_command"] = f'zelyr run -m {rec_model} "hi"'
    except Exception:
        report.setdefault("first_command", 'zelyr run -m qwen3:1.7b "hi"')

    if want_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return
    _print(f"[bold]Zelyr initialized[/bold] -> {report['config_dir']} (0o600 files)")
    for path in report["created"]:
        _print(f"  [green]+[/green] {path}")
    for path in report["existing"]:
        _print(f"  [dim]=[/dim] {path}")
    if report.get("models_registry"):
        _print(f"  [cyan]*[/cyan] {report['models_registry']}")
    _print(f"[bold]Recommended first command:[/bold] {report['first_command']}")
    _print("[bold]Next steps:[/bold]")
    for step in report["next_steps"]:
        _print(f"  - {step}")


def cmd_briefing(args: argparse.Namespace) -> None:
    """Render the executive workstation briefing (goals, approvals, heartbeat, git)."""
    from zelyr.engine.briefing import build_workstation_briefing, render_briefing_text

    want_json = bool(getattr(args, "json", False))
    notify = bool(getattr(args, "notify", False))
    report = build_workstation_briefing()
    text = render_briefing_text(report)
    if notify:
        try:
            from zelyr.engine.remote_router import send_remote_notification

            report["notification"] = send_remote_notification(text)
        except Exception as exc:
            report["notification"] = {"ok": False, "error": str(exc)}
    if want_json:
        print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
        return
    print(text)
    if notify:
        notification = report.get("notification") or {}
        if notification.get("sent"):
            _print(f"[green]✓[/green] Briefing sent to {len(notification['sent'])} channel(s).")
        elif notification.get("skipped"):
            _print("[dim]Briefing notification skipped (no configured remote channels).[/dim]")


def cmd_flow(args: argparse.Namespace) -> None:
    """List, create, run, or inspect declarative event-driven workflows."""
    import asyncio

    from zelyr.engine.workflows import WorkflowStore, run_workflow, workflow_webhook_token

    want_json = bool(getattr(args, "json", False))
    action = getattr(args, "flow_cmd", None) or "list"
    store = WorkflowStore()

    if action == "generate":
        from zelyr.engine.workflows import generate_workflow_from_prompt

        prompt_parts = getattr(args, "prompt", None) or []
        prompt = " ".join(str(part) for part in prompt_parts).strip()
        if not prompt:
            _routine_error(args, "Usage: zelyr flow generate \"<plain-English prompt>\"")
            return
        try:
            result = generate_workflow_from_prompt(
                prompt, name=str(getattr(args, "name", None) or "").strip() or None
            )
        except Exception as exc:
            _routine_error(args, f"Workflow generation failed: {exc}")
            return
        payload = {"ok": True, **result}
        if want_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return
        workflow = result["workflow"]
        _print(
            f"[green]✓[/green] Generated workflow [bold]{workflow['name']}[/bold] "
            f"({result.get('generator')}) -> {result.get('path')} (0o600)"
        )
        for node in workflow.get("nodes") or []:
            _print(f"  {node.get('id')}: {node.get('type')} -> {node.get('next') or '(end)'}")
        return

    if action == "graph":
        from zelyr.engine.workflows import render_workflow_graph

        name = str(getattr(args, "name", "") or "").strip()
        if not name:
            _routine_error(args, "Usage: zelyr flow graph <name> [--mermaid] [--json]")
            return
        try:
            data = store.load(name)
            graph = render_workflow_graph(data, mermaid=bool(getattr(args, "mermaid", False)))
        except Exception as exc:
            _routine_error(args, f"Could not render workflow graph: {exc}")
            return
        if want_json:
            print(
                json.dumps(
                    {
                        "ok": True,
                        "name": name,
                        "mermaid": bool(getattr(args, "mermaid", False)),
                        "graph": graph,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return
        print(graph)
        return

    if action == "templates":
        from zelyr.engine.workflows import list_workflow_templates

        templates = list_workflow_templates()
        payload = {"ok": True, "count": len(templates), "templates": templates}
        if want_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return
        for template in templates:
            _print(
                f"{template['name']:<26} [{template['trigger']}] "
                f"{template['nodes']} node(s)  {template['description']}"
            )
        return

    if action == "install-template":
        from zelyr.engine.workflows import install_workflow_template

        template_name = str(getattr(args, "name", "") or "").strip()
        if not template_name:
            _routine_error(args, "Usage: zelyr flow install-template <name> [--as NEW_NAME]")
            return
        try:
            result = install_workflow_template(
                template_name,
                custom_name=getattr(args, "custom_name", None) or None,
            )
        except (ValueError, OSError) as exc:
            _routine_error(args, str(exc))
            return
        if want_json:
            print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
            return
        action_label = "Installed" if result.get("installed") else "Already installed"
        _print(f"[green]✓[/green] {action_label} {result.get('name')} -> {result.get('path')}")
        return

    if action == "new":
        name = str(getattr(args, "name", "") or "").strip()
        if not name:
            _routine_error(args, "Usage: zelyr flow new <name>")
            return
        try:
            path = store.create(name)
        except (ValueError, OSError) as exc:
            _routine_error(args, str(exc))
            return
        payload = {"ok": True, "name": path.stem, "path": str(path), "created": True}
        if want_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            _print(f"[green]✓[/green] Workflow [bold]{path.stem}[/bold] -> {path} (0o600)")
        return

    if action == "run":
        name = str(getattr(args, "name", "") or "").strip()
        if not name:
            _routine_error(args, "Usage: zelyr flow run <name> [--dry-run] [--json]")
            return
        dry_run = bool(getattr(args, "dry_run", False))
        try:
            result = asyncio.run(run_workflow(name, dry_run=dry_run))
        except Exception as exc:
            _routine_error(args, f"Workflow failed to start: {exc}")
            return
        if want_json:
            print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        else:
            _print(
                f"[bold]{result.get('workflow')}[/bold] -> {result.get('status')} "
                f"({len(result.get('steps') or [])} step(s), run={result.get('run_id')})"
            )
            for step in result.get("steps") or []:
                status = step.get("status")
                badge = "[green]✓[/green]" if status == "ok" else "[yellow]•[/yellow]"
                _print(f"  {badge} {step.get('id')} ({step.get('type')}): {status}")
                if step.get("error"):
                    _print(f"      [dim]{step.get('error')}[/dim]")
        if not result.get("ok"):
            sys.exit(1)
        return

    if action == "history":
        limit = int(getattr(args, "limit", 20) or 20)
        records = store.history(limit=limit)
        if want_json:
            print(json.dumps({"ok": True, "count": len(records), "runs": records}, ensure_ascii=False, indent=2))
            return
        if not records:
            _print("[dim]No workflow runs recorded yet.[/dim]")
            return
        for record in records:
            _print(
                f"{record.get('run_id', '?')}  {record.get('workflow')}  "
                f"{record.get('status')}  steps={len(record.get('steps') or [])}"
            )
        return

    if action in ("serve-webhooks", "serve_webhooks"):
        from zelyr.engine.workflows import create_webhook_server

        port = int(getattr(args, "port", 41145) or 41145)
        token = workflow_webhook_token()
        try:
            server = create_webhook_server(port)
        except OSError as exc:
            _routine_error(args, f"Could not bind 127.0.0.1:{port}: {exc}")
            return
        if want_json:
            print(json.dumps({"ok": True, "url": f"http://127.0.0.1:{port}/hook/<name>", "token": token}, indent=2))
        else:
            _print(f"[bold]Webhook listener[/bold] on http://127.0.0.1:{port}/hook/<name>")
            _print(f"  token: {token}  (0o600 in <config_dir>/webhook_token)")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
        return

    names = store.names()
    items = []
    for name in names:
        try:
            data = store.load(name)
            items.append({
                "name": name,
                "description": str(data.get("description") or ""),
                "trigger": str((data.get("trigger") or {}).get("type") or "manual"),
                "nodes": len(data.get("nodes") or []),
            })
        except Exception:
            items.append({"name": name, "description": "", "trigger": "invalid", "nodes": 0})
    if want_json:
        print(json.dumps({"ok": True, "count": len(items), "workflows": items}, ensure_ascii=False, indent=2))
        return
    if not items:
        _print("[dim]No workflows configured. Run `zelyr flow new <name>`.[/dim]")
        return
    for item in items:
        _print(f"{item['name']:<24} [{item['trigger']}] {item['nodes']} node(s)  {item['description']}")


def cmd_routine_run_due(args: argparse.Namespace) -> None:
    """Execute all currently due SKILL.md routines immediately via SkillRoutineRunner."""
    from zelyr.engine.skills_and_memory import SkillRoutineRunner, SkillRoutineStore

    want_json = bool(getattr(args, "json", False))
    dry_run = bool(getattr(args, "dry_run", False))
    try:
        store = SkillRoutineStore()
        all_count = len(store.list_routines(include_disabled=True))
        results = asyncio.run(SkillRoutineRunner().run_due(dry_run=dry_run))
    except Exception as exc:
        _routine_error(args, str(exc))
        return

    failures = [
        r
        for r in results
        if str(r.get("status") or "").strip().lower() in ("error", "timeout", "blocked")
    ]
    payload = {
        "ok": len(failures) == 0,
        "dry_run": dry_run,
        "executed": len(results),
        "skipped": max(0, all_count - len(results)),
        "failed": len(failures),
        "results": results,
    }

    heartbeat_payload: Optional[Dict[str, Any]] = None
    try:
        from zelyr.engine.skills_and_memory import run_heartbeat_check

        hb = run_heartbeat_check(dry_run=dry_run)
        if hb.get("available"):
            heartbeat_payload = hb
    except Exception:
        heartbeat_payload = None
    payload["heartbeat"] = heartbeat_payload

    workflow_triggers: List[Dict[str, Any]] = []
    if not dry_run:
        try:
            from zelyr.engine.workflows import check_event_triggers

            workflow_triggers = asyncio.run(check_event_triggers())
        except Exception:
            workflow_triggers = []
    payload["workflow_triggers"] = workflow_triggers

    goal_results: List[Dict[str, Any]] = []
    if not dry_run:
        try:
            from zelyr.engine.goals import advance_due_goals

            goal_results = asyncio.run(advance_due_goals())
        except Exception:
            goal_results = []
    payload["goals"] = goal_results

    if want_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        if not results:
            _print(
                f"[dim]No routines currently due ({payload['skipped']} scheduled skipped).[/dim]"
            )
        else:
            for item in results:
                rtn = item.get("routine") or {}
                _print(
                    f"[cyan]▶[/cyan] Routine [bold]{rtn.get('skill_name', '?')}[/bold] "
                    f"({rtn.get('id', '')}) -> {item.get('status')}: {item.get('summary')}"
                )
            _print(
                f"[bold]Due summary:[/bold] {payload['executed']} executed, "
                f"{payload['skipped']} skipped, {payload['failed']} failed."
            )
        if heartbeat_payload and not heartbeat_payload.get("ok"):
            for check in heartbeat_payload.get("checks", []):
                if not check.get("ok"):
                    _print(f"[yellow]⚠[/yellow] {check.get('check')}: {check.get('detail')}")
            _print(
                f"[bold]Heartbeat alert:[/bold] {heartbeat_payload.get('alerts', 0)} anomaly(ies) "
                "logged to routine_history.jsonl."
            )
        for fired in workflow_triggers:
            run_info = fired.get("run") or {}
            _print(
                f"[cyan]⚙[/cyan] Workflow [bold]{fired.get('workflow')}[/bold] "
                f"fired via {fired.get('trigger')} -> {run_info.get('status')}"
            )
        for goal_result in goal_results:
            goal = goal_result.get("goal") or {}
            if goal:
                _print(
                    f"[cyan]◈[/cyan] Goal [bold]{goal.get('id')}[/bold] "
                    f"{goal.get('title')} -> {goal.get('status')}"
                )
    if failures:
        sys.exit(1)


def cmd_routine_toggle(args: argparse.Namespace, *, enabled: bool) -> None:
    """Pause or resume a scheduled SKILL.md routine."""
    from zelyr.engine.skills_and_memory import SkillRoutineStore

    store = SkillRoutineStore()
    updated = store.set_enabled(args.name_or_id, enabled=enabled)
    if updated is None:
        _routine_error(args, f"Routine '{args.name_or_id}' not found.")
        return
    if bool(getattr(args, "json", False)):
        print(json.dumps({"ok": True, "routine": updated.to_dict()}, ensure_ascii=False, indent=2))
        return
    state_lbl = "active" if updated.enabled else "paused"
    _print(f"[green]✓[/green] Routine [bold]{updated.skill_name}[/bold] ({updated.id}) is now {state_lbl}.")


def cmd_routine_remove(args: argparse.Namespace) -> None:
    """Remove a scheduled SKILL.md or legacy routine by ID or name."""
    from zelyr.engine.skills_and_memory import SkillRoutineStore

    target = args.name_or_id
    want_json = bool(getattr(args, "json", False))
    store = SkillRoutineStore()
    if store.remove_routine(target):
        if want_json:
            print(json.dumps({"ok": True, "removed": target}, ensure_ascii=False, indent=2))
        else:
            _print(f"[green]✓[/green] Routine [bold]{target}[/bold] removed successfully.")
        return

    from zelyr.core.routine import RoutineDatabase

    db = RoutineDatabase()
    success = asyncio.run(db.delete_routine(target))
    if success:
        _notify_daemon_reload_routines()
        if want_json:
            print(json.dumps({"ok": True, "removed": target}, ensure_ascii=False, indent=2))
        else:
            _print(f"[green]✓[/green] Routine [bold]{target}[/bold] removed successfully.")
    else:
        _routine_error(args, f"Routine '{target}' not found.")


def cmd_routine_history(args: argparse.Namespace) -> None:
    """Show or clear persistent SKILL.md execution history (or legacy DB history when present)."""
    from datetime import datetime
    from zelyr.engine.skills_and_memory import clear_routine_history, read_routine_history

    want_json = bool(getattr(args, "json", False))
    if bool(getattr(args, "clear", False)):
        cleared = clear_routine_history()
        if want_json:
            print(json.dumps({"ok": True, "cleared": cleared}, ensure_ascii=False, indent=2))
            return
        _print(f"[green]✓[/green] Cleared {cleared} routine history entry(ies).")
        return

    limit = max(1, int(getattr(args, "limit", 20) or 20))
    target = getattr(args, "name_or_id", None)

    skill_entries = read_routine_history(routine_filter=target, limit=limit)
    legacy_runs: List[Dict[str, Any]] = []
    if not skill_entries:
        from zelyr.core.routine import RoutineDatabase

        legacy_runs = RoutineDatabase().sync_get_history(name_or_id=target, limit=limit)

    if want_json:
        normalized_history = [
            {**entry, "execution_mode": str(entry.get("execution_mode") or "llm")}
            for entry in skill_entries
        ]
        payload: Dict[str, Any] = {
            "count": len(normalized_history),
            "history": normalized_history,
        }
        if legacy_runs:
            payload["legacy_runs"] = legacy_runs
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return

    if not skill_entries and not legacy_runs:
        _print("[dim]No routine execution history recorded.[/dim]")
        return

    if skill_entries:
        if _RICH and _console:
            from rich.table import Table

            table = Table(title="SKILL.md Routine Execution History", box=box.ROUNDED)
            table.add_column("Timestamp", style="dim")
            table.add_column("Routine ID", style="bold cyan", no_wrap=True)
            table.add_column("Skill", style="yellow")
            table.add_column("Status", justify="center")
            table.add_column("Summary", style="italic")

            for entry in skill_entries:
                ts_val = entry.get("timestamp")
                ts_str = (
                    datetime.fromtimestamp(float(ts_val)).strftime("%Y-%m-%d %H:%M:%S")
                    if isinstance(ts_val, (int, float))
                    else "-"
                )
                st_raw = str(entry.get("status") or "unknown")
                mode_tag = "[cached]" if str(entry.get("execution_mode") or "").lower() == "cached_trajectory" else "[llm]"
                rich_mode_tag = f"\\{mode_tag}"
                dry_suffix = " (dry-run)" if entry.get("dry_run") else ""
                if st_raw in ("success", "dry_run"):
                    status_str = f"[green]{st_raw}{dry_suffix}[/green] [dim]{rich_mode_tag}[/dim]"
                elif st_raw in ("blocked", "timeout"):
                    status_str = f"[yellow]{st_raw}{dry_suffix}[/yellow] [dim]{rich_mode_tag}[/dim]"
                else:
                    status_str = f"[red]{st_raw}{dry_suffix}[/red] [dim]{rich_mode_tag}[/dim]"
                blocked = entry.get("blocked_steps") or []
                summary = str(entry.get("summary") or "")
                if blocked:
                    summary = f"{summary} [blocked={len(blocked)}]".strip()
                table.add_row(
                    ts_str,
                    str(entry.get("routine_id") or "-"),
                    str(entry.get("skill_name") or "-"),
                    status_str,
                    summary,
                )
            _console.print(table)
        else:
            print(f"{'TIMESTAMP':<20} {'ID':<14} {'SKILL':<22} {'STATUS':<16} {'SUMMARY'}")
            print("-" * 92)
            for entry in skill_entries:
                ts_val = entry.get("timestamp")
                ts_str = (
                    datetime.fromtimestamp(float(ts_val)).strftime("%Y-%m-%d %H:%M:%S")
                    if isinstance(ts_val, (int, float))
                    else "-"
                )
                st_raw = str(entry.get("status") or "unknown")
                mode_tag = "[cached]" if str(entry.get("execution_mode") or "").lower() == "cached_trajectory" else "[llm]"
                st_lbl = f"{st_raw} (dry-run) {mode_tag}" if entry.get("dry_run") else f"{st_raw} {mode_tag}"
                print(
                    f"{ts_str:<20} {str(entry.get('routine_id') or '-'):<14} "
                    f"{str(entry.get('skill_name') or '-'):<22} {st_lbl:<16} {str(entry.get('summary') or '')}"
                )
        return

    if _RICH and _console:
        from rich.table import Table

        table = Table(title="Routine Execution History", box=box.ROUNDED)
        table.add_column("Run ID", style="dim")
        table.add_column("Routine Name", style="bold cyan")
        table.add_column("Started At", style="dim")
        table.add_column("Duration", justify="right")
        table.add_column("Status", justify="center")
        table.add_column("Summary / Error", style="italic")

        for r in legacy_runs:
            st = r.get("status", "unknown")
            if st == "success":
                status_str = "[green]SUCCESS[/green]"
                msg = str(r.get("output", "") or "")[:40]
            elif st == "timeout":
                status_str = "[yellow]TIMEOUT[/yellow]"
                msg = str(r.get("error", "") or "")[:40]
            else:
                status_str = "[red]FAILURE[/red]"
                msg = str(r.get("error", "") or "")[:40]

            started_str = (
                datetime.fromtimestamp(r["started_at"]).strftime("%Y-%m-%d %H:%M:%S")
                if r.get("started_at")
                else "-"
            )
            dur_str = f"{r.get('duration_seconds', 0.0):.2f}s"
            table.add_row(r["id"][:8], r["routine_name"], started_str, dur_str, status_str, msg)

        _console.print(table)
    else:
        print(f"{'RUN ID':<10} {'ROUTINE':<20} {'STARTED':<20} {'DURATION':<10} {'STATUS':<10} {'SUMMARY'}")
        print("-" * 85)
        for r in legacy_runs:
            st = r.get("status", "unknown").upper()
            started_str = datetime.fromtimestamp(r["started_at"]).strftime("%Y-%m-%d %H:%M:%S") if r.get("started_at") else "-"
            dur_str = f"{r.get('duration_seconds', 0.0):.2f}s"
            msg = (r.get("output") or r.get("error") or "")[:30]
            print(f"{r['id'][:8]:<10} {r['routine_name']:<20} {started_str:<20} {dur_str:<10} {st:<10} {msg}")


# ===========================================================================
# Argument parser
# ===========================================================================

def _build_parser() -> argparse.ArgumentParser:
    from zelyr import __version__

    parser = argparse.ArgumentParser(
        prog="zelyr",
        description="Zelyr — Local-First AI Operating System",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  zelyr                           Launch modern inline streaming CLI (default)\n"
            "  zelyr repl                      Same as default\n"
            "  zelyr chat                      Opencode-tier full-screen TUI\n"
            "  zelyr ui                        Launch desktop UI\n"
            "  zelyr server                    Show backend stub panel\n"
            "  zelyr run 'summarise my notes'  Run autonomous agent\n"
            "  zelyr status                    Show daemon + system status\n"
        ),
    )
    parser.add_argument("-v", "--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--continue",
        dest="continue_session",
        action="store_true",
        default=False,
        help="Reopen the most recent conversation instead of starting a fresh session",
    )
    parser.add_argument(
        "--resume",
        dest="resume_session",
        nargs="?",
        const="__LATEST__",
        default=None,
        metavar="SESSION_ID",
        help="Reopen a saved conversation (latest when SESSION_ID is omitted)",
    )
    sub = parser.add_subparsers(dest="command", metavar="<command>")

    # ── Primary commands ────────────────────────────────────────────────────
    p_chat = sub.add_parser("chat", aliases=["repl", "tui"], help="Interactive streaming chat REPL with multi-turn persistence")
    p_chat.add_argument("--session", "-s", type=str, default=None, help="Resume an existing session by ID or slug")
    p_chat.add_argument("--new", "-n", action="store_true", help="Start a new conversation session")
    p_chat.add_argument(
        "--continue",
        dest="continue_session",
        action="store_true",
        default=False,
        help="Reopen the most recent conversation instead of starting fresh",
    )
    p_chat.add_argument(
        "--resume",
        dest="resume_session",
        nargs="?",
        const="__LATEST__",
        default=None,
        metavar="SESSION_ID",
        help="Reopen a saved conversation (latest when SESSION_ID is omitted)",
    )
    p_chat.add_argument("--list", "-l", action="store_true", help="List recent conversation sessions")
    p_chat.add_argument("--delete", "-d", type=str, default=None, help="Delete a stored session by ID")
    p_chat.add_argument("--model", "-m", type=str, default=None, help="Override model for the chat session")
    p_chat.add_argument("--tui", action="store_true", default=False, help="Launch full-screen TUI interface")
    p_chat.add_argument("--plain", action="store_true", default=False, help="Force the non-fullscreen inline REPL")

    p_ui = sub.add_parser("ui", aliases=["gui"], help="Launch the PySide6 desktop UI")
    p_ui.add_argument(
        "--low-vram",
        action="store_true",
        default=False,
        help="Force software rendering (0 MB GPU VRAM) and disable drawer animations",
    )
    sub.add_parser("server", help="Print Zelyr Distributed Server panel (stub)")

    p_run = sub.add_parser("run", help="Execute a one-shot prompt headlessly via NativeOrchestrator")
    p_run.add_argument("prompt", type=str, nargs="?", default="", help="Natural-language task prompt")
    p_run.add_argument("--resume", type=str, default=None, help="Resume a saved task checkpoint by ID, 'latest', or file path")
    p_run.add_argument("--list-checkpoints", action="store_true", default=False, help="List saved task checkpoints and exit")
    p_run.add_argument("--compact", action="store_true", default=False, help="Enable compact tool-diet mode (<= 6 concise tool schemas per turn)")
    p_run.add_argument("--model", "-m", type=str, default=None, help="Override model for this execution (supports strata/<model>)")
    p_run.add_argument(
        "--provider",
        type=str,
        choices=["ollama", "strata", "auto"],
        default=None,
        help="Select inference backend explicitly (ollama, strata, or auto via SmartRouter)",
    )
    p_run.add_argument(
        "--router-status",
        action="store_true",
        default=False,
        help="Show SmartRouter discovered models, profiles, and active config, then exit",
    )
    p_run.add_argument("--base-url", type=str, default=None, help="Override backend base URL for this execution (Ollama or Strata /v1)")
    p_run.add_argument("--json", action="store_true", default=False, help="Output structured JSON response")
    p_run.add_argument(
        "--verify",
        type=str,
        default=None,
        help="Deterministic outcome criteria (CHECK:TARGET[:EXPECTED] or JSON array covering filesystem, host, browser, or desktop checks)",
    )
    p_run.add_argument(
        "--plan",
        action="store_true",
        default=False,
        help="Compile the prompt into a validated TaskGraph and execute via graph scheduler",
    )
    p_run.add_argument(
        "--plan-only",
        "--inspect-plan",
        dest="plan_only",
        action="store_true",
        default=False,
        help="Compile and display the proposed TaskGraph plan without executing it",
    )
    p_run.add_argument(
        "--confirm",
        "--yes",
        "-y",
        action="store_true",
        default=False,
        help="Explicitly confirm executing a compiled mutating task plan",
    )
    p_run.add_argument(
        "--max-concurrency",
        type=int,
        default=1,
        help="Maximum concurrent independent graph nodes to execute (default: 1)",
    )
    p_run.add_argument(
        "--db-path",
        type=str,
        default=None,
        help="Override execution ledger SQLite DB path",
    )
    p_run.add_argument(
        "--max-steps",
        "--max-turns",
        dest="max_steps",
        type=int,
        default=None,
        help="Maximum autonomous ReAct orchestration turns (default: 15 normal / 30 complex / 50 extended)",
    )
    p_run.add_argument(
        "--budget-tier",
        type=str,
        choices=["normal", "complex", "extended"],
        default=None,
        help="Execution budget tier: normal (15 turns), complex (30 turns), or extended (50 turns, requires authorization)",
    )
    p_run.add_argument(
        "--allow-complex-budget",
        action="store_true",
        default=False,
        help="Authorize complex-task execution budget (up to 30 orchestration turns)",
    )
    p_run.add_argument(
        "--authorize-extended-budget",
        action="store_true",
        default=False,
        help="Explicitly authorize extended execution budget (up to 50 orchestration turns)",
    )
    p_run.add_argument(
        "--max-tool-calls",
        type=int,
        default=None,
        help="Separately configurable maximum tool calls for this task",
    )
    p_run.add_argument(
        "--task-timeout",
        type=float,
        default=None,
        help="Separately configurable wall-clock task timeout in seconds (default: 300)",
    )
    p_run.add_argument(
        "--verbose",
        action="store_true",
        default=False,
        help="Display detailed un-truncated operational traces on stderr",
    )

    # ── Legacy commands (backwards-compatible) ──────────────────────────────
    p_send = sub.add_parser("send", help="Send a prompt to the daemon")
    p_send.add_argument("prompt", type=str)

    p_tool = sub.add_parser("tool", help="Manage tools")
    tool_sub = p_tool.add_subparsers(dest="tool_cmd")
    p_tool_list = tool_sub.add_parser("list", help="List all available tools")
    p_tool_list.add_argument(
        "--all",
        "--plugins",
        dest="include_plugins",
        action="store_true",
        default=False,
        help="Include custom third-party plugins in tool listing",
    )
    p_tool_run = tool_sub.add_parser("run", help="Run a specific tool")
    p_tool_run.add_argument("tool_id", type=str)
    p_tool_run.add_argument("--args", type=str, default="{}")
    p_tool_run.add_argument("--caller-ring", type=int, default=None, help="Explicit caller security ring (0-2)")
    p_tool_run.add_argument(
        "--policy-mode",
        type=str,
        default=None,
        choices=["conservative", "strict", "balanced", "basic", "autopilot"],
        help="Execution policy mode override for this invocation",
    )
    p_tool_run.add_argument("--confirm", action="store_true", default=False, help="Approve policy confirmation for this exact invocation")
    p_tool_run.add_argument("--json", action="store_true", default=False, help="Emit structured JSON output")

    p_mem = sub.add_parser("memory", help="Manage MEMORY.md entries, budget, and compaction")
    p_mem.add_argument("--json", action="store_true", default=False, help="Output structured JSON")
    mem_sub = p_mem.add_subparsers(dest="mem_cmd")

    p_mem_show = mem_sub.add_parser("show", help="Show MEMORY.md contents and character budget stats")
    p_mem_show.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")

    p_mem_add = mem_sub.add_parser("add", help="Append a deduplicated entry to MEMORY.md")
    p_mem_add.add_argument("entry", nargs="+", help="Fact or preference text to append")
    p_mem_add.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")

    p_compact = mem_sub.add_parser("compact", help="Compact MEMORY.md (or semantic store when --days N is given)")
    p_compact.add_argument("--days", type=float, default=None, help="Optional SQLite semantic store retention threshold in days")
    p_compact.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")

    p_mem_distill = mem_sub.add_parser("distill", help="Distill durable facts from a session into MEMORY.md")
    p_mem_distill.add_argument("--session-id", dest="session_id", default=None, help="Session ID (defaults to latest)")
    p_mem_distill.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")

    p_mem_clear = mem_sub.add_parser("clear", help="Clear MEMORY.md cleanly at 0o600 permissions")
    p_mem_clear.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")

    p_soul = sub.add_parser("soul", help="Inspect or initialize the SOUL.md persona and operating boundaries")
    p_soul.add_argument("--json", action="store_true", default=False, help="Output structured JSON")
    soul_sub = p_soul.add_subparsers(dest="soul_cmd")
    p_soul_show = soul_sub.add_parser("show", help="Show the active SOUL.md persona/boundaries")
    p_soul_show.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")
    p_soul_init = soul_sub.add_parser("init", help="Create a starter SOUL.md at 0o600")
    p_soul_init.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")
    p_soul_path = soul_sub.add_parser("edit-path", aliases=["path"], help="Print the SOUL.md path for editing")
    p_soul_path.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")

    p_heartbeat = sub.add_parser("heartbeat", help="Inspect, initialize, or run HEARTBEAT.md proactive checks")
    p_heartbeat.add_argument("--once", action="store_true", default=False, help="Run checks once silently (exit 0 when OK, alert + exit 1 on anomaly)")
    p_heartbeat.add_argument("--dry-run", action="store_true", default=False, help="Evaluate without logging or notifying")
    p_heartbeat.add_argument("--json", action="store_true", default=False, help="Output structured JSON")
    hb_sub = p_heartbeat.add_subparsers(dest="heartbeat_cmd")
    p_hb_status = hb_sub.add_parser("status", help="Show HEARTBEAT.md status and parsed checks")
    p_hb_status.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")
    p_hb_init = hb_sub.add_parser("init", help="Create a starter HEARTBEAT.md checklist at 0o600")
    p_hb_init.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")
    p_hb_run = hb_sub.add_parser("run", help="Evaluate HEARTBEAT.md silently; alert only on anomalies")
    p_hb_run.add_argument("--dry-run", action="store_true", default=argparse.SUPPRESS, help="Evaluate without logging or notifying")
    p_hb_run.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")

    p_tasks = sub.add_parser("tasks", help="List and resume durable SQLite TaskFlows")
    tasks_sub = p_tasks.add_subparsers(dest="tasks_cmd")
    p_tasks_list = tasks_sub.add_parser("list", help="List durable TaskFlows")
    p_tasks_list.add_argument("--json", action="store_true", default=False, help="Output structured JSON")
    p_tasks_resume = tasks_sub.add_parser("resume", help="Inspect next resumable step for a TaskFlow")
    p_tasks_resume.add_argument("task_id", type=str, help="TaskFlow ID")
    p_tasks_resume.add_argument("--json", action="store_true", default=False, help="Output structured JSON")

    p_gateway = sub.add_parser("gateway", help="Run and manage the bearer-authenticated mobile/Tailscale HTTP gateway")
    p_gateway.add_argument("--json", action="store_true", default=False, help="Output structured JSON")
    p_gateway.add_argument("--host", default=None, help="Override bind host (default 127.0.0.1)")
    p_gateway.add_argument("--port", type=int, default=None, help="Override bind port (default 41146)")
    p_gateway.add_argument("--no-tailscale", action="store_true", default=False, help="Skip automatic Tailscale Serve setup")
    p_gateway.add_argument("--https-port", type=int, default=None, help="Override Tailscale HTTPS port (default auto 443 / 8443)")
    p_gateway.add_argument("--no-token", action="store_true", default=False, help="Suppress bearer token output on TTY startup")
    p_gateway.add_argument("--foreground", action="store_true", default=False, help="Run in foreground instead of detaching")
    gateway_sub = p_gateway.add_subparsers(dest="gateway_cmd")
    p_gw_status = gateway_sub.add_parser("status", help="Show gateway daemon status, URLs, and autostart state")
    p_gw_status.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")
    p_gw_start = gateway_sub.add_parser("start", help="Start the gateway detached in the background (default)")
    p_gw_start.add_argument("--host", default=argparse.SUPPRESS, help="Override bind host")
    p_gw_start.add_argument("--port", type=int, default=argparse.SUPPRESS, help="Override bind port")
    p_gw_start.add_argument("--no-tailscale", action="store_true", default=argparse.SUPPRESS, help="Skip automatic Tailscale Serve setup")
    p_gw_start.add_argument("--https-port", type=int, default=argparse.SUPPRESS, help="Override Tailscale HTTPS port")
    p_gw_start.add_argument("--no-token", action="store_true", default=argparse.SUPPRESS, help="Suppress bearer token output on TTY startup")
    p_gw_start.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")
    p_gw_stop = gateway_sub.add_parser("stop", help="Stop the background gateway daemon")
    p_gw_stop.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")
    p_gw_restart = gateway_sub.add_parser("restart", help="Restart the background gateway daemon")
    p_gw_restart.add_argument("--host", default=argparse.SUPPRESS, help="Override bind host")
    p_gw_restart.add_argument("--port", type=int, default=argparse.SUPPRESS, help="Override bind port")
    p_gw_restart.add_argument("--no-tailscale", action="store_true", default=argparse.SUPPRESS, help="Skip automatic Tailscale Serve setup")
    p_gw_restart.add_argument("--https-port", type=int, default=argparse.SUPPRESS, help="Override Tailscale HTTPS port")
    p_gw_restart.add_argument("--no-token", action="store_true", default=argparse.SUPPRESS, help="Suppress bearer token output on TTY startup")
    p_gw_restart.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")
    p_gw_logs = gateway_sub.add_parser("logs", help="Show recent gateway background logs")
    p_gw_logs.add_argument("-n", "--lines", type=int, default=50, help="Number of trailing lines (default 50)")
    p_gw_logs.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")
    p_gw_auto = gateway_sub.add_parser("autostart", help="Manage launch-on-login for the gateway")
    p_gw_auto.add_argument("autostart_cmd", nargs="?", choices=["on", "off", "status"], default="status")
    p_gw_auto.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")
    p_gw_fg = gateway_sub.add_parser("foreground", help="Run the gateway in the foreground")
    p_gw_fg.add_argument("--host", default=argparse.SUPPRESS, help="Override bind host")
    p_gw_fg.add_argument("--port", type=int, default=argparse.SUPPRESS, help="Override bind port")
    p_gw_fg.add_argument("--no-tailscale", action="store_true", default=argparse.SUPPRESS, help="Skip automatic Tailscale Serve setup")
    p_gw_fg.add_argument("--https-port", type=int, default=argparse.SUPPRESS, help="Override Tailscale HTTPS port")
    p_gw_fg.add_argument("--no-token", action="store_true", default=argparse.SUPPRESS, help="Suppress bearer token output on TTY startup")
    p_gw_setup = gateway_sub.add_parser("setup", help="Configure the gateway (generates a bearer token)")
    p_gw_setup.add_argument("--host", default="127.0.0.1", help="Bind host (default 127.0.0.1)")
    p_gw_setup.add_argument("--port", type=int, default=41146, help="Bind port (default 41146)")
    p_gw_setup.add_argument("--rotate", action="store_true", default=False, help="Rotate the bearer token")
    p_gw_setup.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")
    p_gw_serve = gateway_sub.add_parser("serve", help="Serve the gateway API and WebUI in foreground")
    p_gw_serve.add_argument("--host", default=argparse.SUPPRESS, help="Override bind host")
    p_gw_serve.add_argument("--port", type=int, default=argparse.SUPPRESS, help="Override bind port")
    p_gw_serve.add_argument("--no-tailscale", action="store_true", default=argparse.SUPPRESS, help="Skip automatic Tailscale Serve setup")
    p_gw_serve.add_argument("--https-port", type=int, default=argparse.SUPPRESS, help="Override Tailscale HTTPS port (default auto 443 / 8443)")
    p_gw_serve.add_argument("--no-token", action="store_true", default=argparse.SUPPRESS, help="Suppress bearer token output on TTY startup")
    p_gw_serve.add_argument("--foreground", action="store_true", default=True, help="Run in foreground")
    p_gw_pair = gateway_sub.add_parser("pair", help="Initialize credentials and print the mobile pairing bundle (or --qr)")
    p_gw_pair.add_argument("--host", default="AUTO", help="AUTO (Tailscale IPv4) or explicit bind host/URL")
    p_gw_pair.add_argument("--port", type=int, default=41146, help="Bind port (default 41146)")
    p_gw_pair.add_argument("--qr", action="store_true", default=False, help="Start a live QR + 3-number confirmation session")
    p_gw_pair.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")
    p_gw_approve = gateway_sub.add_parser("approve", help="Approve or deny a pending 3-number mobile pairing request")
    p_gw_approve.add_argument("--port", type=int, default=41146, help="Local gateway port (default 41146)")
    p_gw_approve.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")

    p_bridge = sub.add_parser("bridge", help="Supervise gateway + Telegram/Discord/Stoat bridges together")
    p_bridge.add_argument("--json", action="store_true", default=False, help="Output structured JSON")
    bridge_supervisor_sub = p_bridge.add_subparsers(dest="bridge_supervisor_cmd")
    p_bs_status = bridge_supervisor_sub.add_parser("status", help="Show readiness for all remote channels")
    p_bs_status.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")
    p_bs_serve = bridge_supervisor_sub.add_parser("serve", help="Serve gateway and poll configured chat bridges")
    p_bs_serve.add_argument("--host", default="127.0.0.1", help="Gateway bind host (default 127.0.0.1)")
    p_bs_serve.add_argument("--port", type=int, default=41146, help="Gateway bind port (default 41146)")
    p_bs_serve.add_argument("--interval", type=float, default=3.0, help="Polling interval seconds (default 3)")
    p_bs_serve.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")
    p_bs_systemd = bridge_supervisor_sub.add_parser("systemd", help="Preview or write zelyr-bridge.service")
    p_bs_systemd.add_argument("--host", default="127.0.0.1", help="Gateway bind host")
    p_bs_systemd.add_argument("--port", type=int, default=41146, help="Gateway bind port")
    p_bs_systemd.add_argument("--interval", type=float, default=3.0, help="Polling interval seconds")
    p_bs_systemd.add_argument("--write", action="store_true", default=False, help="Write the unit (with .bak backup)")
    p_bs_systemd.add_argument("--unit-dir", dest="unit_dir", default=None, help="Target systemd user unit directory")
    p_bs_systemd.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")

    for bridge_name in ("discord", "stoat"):
        p_bridge = sub.add_parser(bridge_name, help=f"Run the outbound {bridge_name.title()} REST bridge")
        p_bridge.add_argument("--json", action="store_true", default=False, help="Output structured JSON")
        bridge_sub = p_bridge.add_subparsers(dest="bridge_cmd")
        p_br_status = bridge_sub.add_parser("status", help="Show bridge config (masked token)")
        p_br_status.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")
        p_br_setup = bridge_sub.add_parser("setup", help="Configure bridge token/channel/user allowlist at 0o600")
        p_br_setup.add_argument("--token", default="", help="Bot token")
        p_br_setup.add_argument("--channel-id", dest="channel_id", default="", help="Primary channel ID")
        p_br_setup.add_argument("--user-id", dest="user_id", default="", help="Allowed user ID")
        p_br_setup.add_argument("--bot-user-id", dest="bot_user_id", default="", help="Own bot user ID (self-loop filter)")
        if bridge_name == "stoat":
            p_br_setup.add_argument("--api-url", dest="api_url", default="", help="Stoat API base URL")
        p_br_setup.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")
        p_br_poll = bridge_sub.add_parser("poll-once", help="Process one batch of messages")
        p_br_poll.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")
        p_br_serve = bridge_sub.add_parser("serve", help="Poll continuously")
        p_br_serve.add_argument("--interval", type=float, default=3.0, help="Polling interval seconds (default 3)")
        p_br_serve.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")

    p_wa = sub.add_parser("whatsapp", help="Configure the WhatsApp bridge/cloud webhook channel")
    p_wa.add_argument("--json", action="store_true", default=False, help="Output structured JSON")
    wa_sub = p_wa.add_subparsers(dest="whatsapp_cmd")
    p_wa_status = wa_sub.add_parser("status", help="Show WhatsApp channel config")
    p_wa_status.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")
    p_wa_setup = wa_sub.add_parser("setup", help="Configure WhatsApp bridge/cloud credentials at 0o600")
    p_wa_setup.add_argument("--mode", choices=["bridge", "cloud"], default=None, help="Evolution bridge or Meta cloud mode")
    p_wa_setup.add_argument("--phone-number", dest="phone_number", default="", help="Allowlisted phone number")
    p_wa_setup.add_argument("--api-url", dest="api_url", default="", help="Evolution API base URL")
    p_wa_setup.add_argument("--token", default="", help="API token")
    p_wa_setup.add_argument("--verify-token", dest="verify_token", default="", help="Meta hub.verify_token")
    p_wa_setup.add_argument("--phone-number-id", dest="phone_number_id", default="", help="Meta phone_number_id")
    p_wa_setup.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")

    p_approve = sub.add_parser("approve", help="List, approve, or deny pending remote policy tickets")
    p_approve.add_argument("--json", action="store_true", default=False, help="Output structured JSON")
    approve_sub = p_approve.add_subparsers(dest="approve_cmd")
    p_ap_list = approve_sub.add_parser("list", help="List pending approvals")
    p_ap_list.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")
    p_ap_allow = approve_sub.add_parser("allow", help="Approve and execute a pending tool call")
    p_ap_allow.add_argument("approval_id", help="Approval ticket ID (apr_...)")
    p_ap_allow.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")
    p_ap_deny = approve_sub.add_parser("deny", help="Reject and remove a pending tool call")
    p_ap_deny.add_argument("approval_id", help="Approval ticket ID (apr_...)")
    p_ap_deny.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")

    p_undo = sub.add_parser("undo", help="List or restore non-destructive pre-edit file checkpoints")
    p_undo.add_argument("--list", action="store_true", default=False, help="List recent file checkpoints")
    p_undo.add_argument("--id", dest="checkpoint_id", default=None, help="Restore a specific checkpoint ID")
    p_undo.add_argument("--diff", action="store_true", default=False, help="Preview a unified diff without restoring")
    p_undo.add_argument("--json", action="store_true", default=False, help="Output structured JSON")

    p_telegram = sub.add_parser("telegram", help="Run the outbound-only Telegram remote bridge")
    p_telegram.add_argument("--json", action="store_true", default=False, help="Output structured JSON")
    telegram_sub = p_telegram.add_subparsers(dest="telegram_cmd")
    p_tg_status = telegram_sub.add_parser("status", help="Show Telegram bridge configuration")
    p_tg_status.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")
    p_tg_setup = telegram_sub.add_parser("setup", help="Save bot token and allowlisted chat ID at 0o600")
    p_tg_setup.add_argument("--token", default="", help="Telegram bot token")
    p_tg_setup.add_argument("--chat-id", dest="chat_id", default="", help="Allowlisted Telegram chat ID")
    p_tg_setup.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")
    p_tg_poll = telegram_sub.add_parser("poll-once", help="Process one batch of Telegram updates")
    p_tg_poll.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")
    p_tg_serve = telegram_sub.add_parser("serve", help="Long-poll Telegram outbound continuously")
    p_tg_serve.add_argument("--interval", type=float, default=3.0, help="Polling interval seconds (default 3)")
    p_tg_serve.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")

    p_fix = sub.add_parser("fix", help="Run a bounded self-repair loop (repair -> test -> repeat)")
    p_fix.add_argument("issue", nargs="+", help="Issue description")
    p_fix.add_argument("--path", default=None, help="Target file hint")
    p_fix.add_argument("--test-cmd", dest="test_cmd", default=None, help="Explicit test command")
    p_fix.add_argument("--max-attempts", dest="max_attempts", type=int, default=3, help="Repair attempts (default 3)")
    p_fix.add_argument("--json", action="store_true", default=False, help="Output structured JSON")

    p_init = sub.add_parser("init", help="Bootstrap SOUL.md, HEARTBEAT.md, starter workflows, and MODELS.md")
    p_init.add_argument("--force", action="store_true", default=False, help="Overwrite existing files")
    p_init.add_argument("--non-interactive", "--yes", "-y", action="store_true", default=False, help="Run non-interactively with safe fail-closed defaults")
    p_init.add_argument("--json", action="store_true", default=False, help="Output structured JSON")

    p_profile = sub.add_parser("profile", help="Manage runtime profile presets (minimal, balanced, power)")
    profile_sub = p_profile.add_subparsers(dest="profile_cmd")
    p_prof_list = profile_sub.add_parser("list", help="List available profile presets")
    p_prof_list.add_argument("--json", action="store_true", default=False, help="Output structured JSON")
    p_prof_show = profile_sub.add_parser("show", help="Show active profile preset")
    p_prof_show.add_argument("--json", action="store_true", default=False, help="Output structured JSON")
    p_prof_use = profile_sub.add_parser("use", help="Switch active profile preset")
    p_prof_use.add_argument("name", type=str, help="Preset name (minimal, balanced, power)")
    p_prof_use.add_argument("--json", action="store_true", default=False, help="Output structured JSON")

    p_briefing = sub.add_parser("briefing", help="Render an executive workstation briefing")
    p_briefing.add_argument("--notify", action="store_true", default=False, help="Push the briefing to configured remote channels")
    p_briefing.add_argument("--json", action="store_true", default=False, help="Output structured JSON")

    p_goal = sub.add_parser("goal", help="Create, advance, pause, or remove durable multi-step goals")
    p_goal.add_argument("--json", action="store_true", default=False, help="Output structured JSON")
    goal_sub = p_goal.add_subparsers(dest="goal_cmd")
    p_goal_list = goal_sub.add_parser("list", help="List goals")
    p_goal_list.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")
    p_goal_add = goal_sub.add_parser("add", help="Create a goal with an optional step plan")
    p_goal_add.add_argument("title", help="Goal title")
    p_goal_add.add_argument("steps", nargs="*", help="Optional explicit step titles")
    p_goal_add.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")
    for goal_action in ("step", "pause", "remove"):
        p_goal_action = goal_sub.add_parser(goal_action, help=f"{goal_action.title()} a goal")
        p_goal_action.add_argument("goal_id", help="Goal ID (goal_...)")
        p_goal_action.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")

    p_flow = sub.add_parser("flow", help="Run declarative event-driven workflows (tool/branch/trajectory/llm)")
    p_flow.add_argument("--json", action="store_true", default=False, help="Output structured JSON")
    flow_sub = p_flow.add_subparsers(dest="flow_cmd")
    p_flow_graph = flow_sub.add_parser("graph", help="Render a workflow topology graph")
    p_flow_graph.add_argument("name", help="Workflow name")
    p_flow_graph.add_argument("--mermaid", action="store_true", default=False, help="Emit a Mermaid flowchart TD diagram")
    p_flow_graph.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")

    p_flow_templates = flow_sub.add_parser("templates", help="List built-in workflow templates")
    p_flow_templates.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")
    p_flow_install = flow_sub.add_parser("install-template", help="Install a built-in workflow template")
    p_flow_install.add_argument("name", help="Template name")
    p_flow_install.add_argument("--as", dest="custom_name", default=None, help="Install under a custom workflow name")
    p_flow_install.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")

    p_flow_generate = flow_sub.add_parser("generate", help="Compile a plain-English prompt into a workflow")
    p_flow_generate.add_argument("prompt", nargs="+", help="Natural-language automation description")
    p_flow_generate.add_argument("--name", default=None, help="Optional workflow name")
    p_flow_generate.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")

    p_flow_list = flow_sub.add_parser("list", help="List configured workflows")
    p_flow_list.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")
    p_flow_new = flow_sub.add_parser("new", help="Create a starter workflow at 0o600")
    p_flow_new.add_argument("name", help="Workflow name")
    p_flow_new.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")
    p_flow_run = flow_sub.add_parser("run", help="Execute a workflow with policy gating")
    p_flow_run.add_argument("name", help="Workflow name")
    p_flow_run.add_argument("--dry-run", action="store_true", default=False, help="Validate nodes/policy without executing")
    p_flow_run.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")
    p_flow_hist = flow_sub.add_parser("history", help="Show recent workflow runs")
    p_flow_hist.add_argument("--limit", type=int, default=20, help="Maximum runs to show")
    p_flow_hist.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")
    p_flow_serve = flow_sub.add_parser("serve-webhooks", help="Run loopback webhook listener (127.0.0.1)")
    p_flow_serve.add_argument("--port", type=int, default=41145, help="Loopback port (default 41145)")
    p_flow_serve.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")

    p_status = sub.add_parser("status", help="Show system + daemon status")
    p_status.add_argument(
        "--manifest",
        "-m",
        action="store_true",
        default=False,
        help="Display the full runtime environment manifest",
    )
    p_status.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Output structured status JSON",
    )
    p_status.add_argument(
        "--waybar",
        action="store_true",
        default=False,
        help="Output single-line Waybar JSON (text, tooltip, class)",
    )
    p_status.add_argument(
        "--no-probe",
        action="store_true",
        default=False,
        help="Skip live endpoint probes when inspecting manifest",
    )

    p_waybar = sub.add_parser(
        "waybar",
        help="Install zelyr-fast and print Waybar + Hyprland zero-VRAM config snippets",
    )
    p_waybar.add_argument(
        "--install-bin",
        action="store_true",
        default=False,
        help="Copy compiled zelyr-fast binary into --bin-dir (default: alongside python/zelyr)",
    )
    p_waybar.add_argument(
        "--bin-dir",
        default=None,
        help="Target directory for --install-bin (defaults to directory of sys.executable)",
    )
    p_waybar.add_argument(
        "--write-waybar",
        nargs="?",
        const="__DEFAULT__",
        default=None,
        metavar="PATH",
        help="Merge custom/zelyr into Waybar config (default: ~/.config/waybar/config.jsonc) with .bak backup",
    )
    p_waybar.add_argument(
        "--write-hyprland",
        nargs="?",
        const="__DEFAULT__",
        default=None,
        metavar="PATH",
        help="Append zero-VRAM keybind to Hyprland config (default: ~/.config/hypr/hyprland.conf) with .bak backup",
    )
    p_waybar.add_argument(
        "--rebuild",
        action="store_true",
        default=False,
        help="Rebuild zelyr-fast from source (cargo build --release) before installing",
    )
    p_waybar.add_argument("--json", action="store_true", default=False, help="Output structured JSON")

    p_systemd = sub.add_parser(
        "systemd",
        help="Generate zero-idle-RAM systemd --user timer & service units for routines",
    )
    p_systemd.add_argument(
        "--write",
        action="store_true",
        default=False,
        help="Write zelyr-routines.service and .timer to --unit-dir (creating .bak backups)",
    )
    p_systemd.add_argument(
        "--unit-dir",
        default=None,
        help="Target systemd user unit directory (default: ~/.config/systemd/user)",
    )
    p_systemd.add_argument(
        "--interval",
        type=int,
        default=60,
        help="Timer interval in seconds (default: 60)",
    )
    p_systemd.add_argument(
        "--bin-dir",
        default=None,
        help="Directory containing zelyr-fast/zelyr executable (default: alongside sys.executable)",
    )
    p_systemd.add_argument("--json", action="store_true", default=False, help="Output structured JSON")

    p_completion = sub.add_parser(
        "completion",
        help="Generate shell completion scripts (bash, zsh, fish)",
    )
    p_completion.add_argument(
        "shell",
        choices=["bash", "zsh", "fish"],
        help="Target shell",
    )
    p_completion.add_argument(
        "--install",
        action="store_true",
        default=False,
        help="Install completion script into user completion directory (0o644)",
    )
    p_completion.add_argument(
        "--completion-dir",
        default=None,
        help="Override target completion directory when --install is set",
    )

    p_context = sub.add_parser(
        "context",
        help="Inspect the active context window, knowledge layers, and KV-cache prefix",
    )
    p_context.add_argument("--json", action="store_true", default=False, help="Output structured JSON snapshot")

    p_recall = sub.add_parser(
        "recall",
        help="Search MEMORY.md, SKILL.md playbooks, and session transcripts",
    )
    p_recall.add_argument("query", nargs="+", help="Search query terms")
    p_recall.add_argument(
        "--limit",
        "-n",
        type=int,
        default=10,
        help="Maximum number of matches to return (default: 10)",
    )
    p_recall.add_argument("--json", action="store_true", default=False, help="Output structured JSON matches")

    p_doctor = sub.add_parser(
        "doctor",
        help="Run read-only everyday readiness diagnostics for CLI/REPL surfaces",
    )
    p_doctor.add_argument("--json", action="store_true", default=False, help="Output structured JSON diagnostics")
    p_doctor.add_argument(
        "--fix",
        action="store_true",
        default=False,
        help="Safely auto-repair common local configuration and memory budget issues",
    )

    p_preset = sub.add_parser("preset", help="List, inspect, or switch model/context presets")
    p_preset.add_argument("--json", action="store_true", default=False, help="Output structured JSON")
    preset_sub = p_preset.add_subparsers(dest="preset_cmd")

    p_preset_list = preset_sub.add_parser("list", aliases=["ls"], help="List available model/context presets")
    p_preset_list.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")

    p_preset_show = preset_sub.add_parser("show", help="Show active preset and inference settings")
    p_preset_show.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")

    p_preset_use = preset_sub.add_parser("use", help="Activate and persist a model/context preset")
    p_preset_use.add_argument("name", help="Preset name (e.g. fast-local, deep-local)")
    p_preset_use.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")

    p_env = sub.add_parser(
        "env",
        aliases=["manifest"],
        help="Inspect the structured runtime environment and capability manifest",
    )
    p_env.add_argument("--json", action="store_true", default=False, help="Output structured JSON manifest")
    p_env.add_argument(
        "--compact",
        action="store_true",
        default=False,
        help="Output compact planning manifest block",
    )
    p_env.add_argument(
        "--no-probe",
        action="store_true",
        default=False,
        help="Skip live model endpoint health probes",
    )
    p_env.add_argument(
        "--timeout",
        type=float,
        default=0.5,
        help="Bounded timeout in seconds for external endpoint probes (default: 0.5)",
    )
    p_env.add_argument(
        "--caller-ring",
        type=int,
        default=None,
        help="Optional caller security ring (0..3) to scope tool authorization",
    )
    p_env.add_argument(
        "--allowed-tools",
        type=str,
        default=None,
        help="Optional comma-separated tool allowlist to scope tool authorization",
    )
    p_env.add_argument(
        "--refresh",
        action="store_true",
        default=False,
        help="Force-refresh cached manifest state",
    )
    p_env.add_argument(
        "--model-check",
        action="store_true",
        default=False,
        help="Include honest model/provider compatibility diagnostics in the manifest",
    )

    p_execs = sub.add_parser(
        "executions",
        help="List recent centralized execution ledger records",
    )
    p_execs.add_argument("--limit", "-n", type=int, default=20, help="Maximum executions to list (default: 20)")
    p_execs.add_argument("--status", type=str, default=None, help="Filter executions by status")
    p_execs.add_argument("--tool", type=str, default=None, help="Filter executions involving a tool ID")
    p_execs.add_argument("--event-type", type=str, default=None, help="Filter executions containing an event type")
    p_execs.add_argument(
        "--resumable",
        action="store_true",
        default=False,
        help="Show only interrupted or incomplete tasks and their resume eligibility",
    )
    p_execs.add_argument("--json", action="store_true", default=False, help="Output structured JSON")
    p_execs.add_argument("--db-path", type=str, default=None, help="Override execution ledger SQLite DB path")

    p_exec = sub.add_parser(
        "execution",
        help="Inspect an execution ledger record and its ordered events",
    )
    p_exec.add_argument("execution_id", type=str, help="Execution ID or unique prefix to inspect")
    p_exec.add_argument("--event-type", type=str, default=None, help="Filter timeline events by event type")
    p_exec.add_argument("--tool", type=str, default=None, help="Filter timeline events by tool ID")
    p_exec.add_argument(
        "--checkpoint",
        action="store_true",
        default=False,
        help="Display latest durable checkpoint and resume safety assessment",
    )
    p_exec.add_argument(
        "--graph",
        action="store_true",
        default=False,
        help="Display dependency-aware task graph, node states, and blockers",
    )
    p_exec.add_argument(
        "--diagnose",
        action="store_true",
        default=False,
        help="Display unified end-to-end execution lifecycle diagnostics",
    )
    p_exec.add_argument(
        "--verify",
        action="store_true",
        default=False,
        help="Reconcile live OutcomeVerifier checks when running --diagnose",
    )
    p_exec.add_argument(
        "--metrics",
        action="store_true",
        default=False,
        help="Display execution and policy observability metrics",
    )
    p_exec.add_argument("--json", action="store_true", default=False, help="Output structured JSON summary")
    p_exec.add_argument("--db-path", type=str, default=None, help="Override execution ledger SQLite DB path")

    p_diag = sub.add_parser(
        "diagnose",
        help="Run read-only end-to-end lifecycle diagnostics for an execution",
    )
    p_diag.add_argument("execution_id", type=str, help="Execution ID or unique prefix to diagnose")
    p_diag.add_argument("--verify", action="store_true", default=False, help="Reconcile live OutcomeVerifier checks (read-only)")
    p_diag.add_argument("--json", action="store_true", default=False, help="Output structured JSON diagnostic report")
    p_diag.add_argument("--db-path", type=str, default=None, help="Override execution ledger SQLite DB path")

    p_metrics = sub.add_parser(
        "metrics",
        aliases=["observability"],
        help="Summarize measured execution timings, counts, and policy outcomes",
    )
    p_metrics.add_argument("execution_id", nargs="?", default=None, help="Optional execution ID or prefix (omit for recent summary)")
    p_metrics.add_argument("--limit", "-n", type=int, default=20, help="Maximum recent executions to aggregate (default: 20)")
    p_metrics.add_argument("--json", action="store_true", default=False, help="Output structured JSON metrics")
    p_metrics.add_argument("--db-path", type=str, default=None, help="Override execution ledger SQLite DB path")

    p_config = sub.add_parser(
        "config",
        help="Inspect and validate configuration provenance, types, ranges, and unknown keys",
    )
    config_sub = p_config.add_subparsers(dest="config_cmd")
    for cfg_sub_name, cfg_help in (
        ("show", "Show effective configuration settings and sources"),
        ("validate", "Validate configuration types, bounds, unknown keys, and divergence"),
    ):
        p_cfg_sub = config_sub.add_parser(cfg_sub_name, help=cfg_help)
        p_cfg_sub.add_argument("--config-path", type=str, default=None, help="Inspect an explicit config JSON file")
        p_cfg_sub.add_argument("--strict", action="store_true", default=False, help="Exit non-zero on warnings or unknown keys")
        p_cfg_sub.add_argument("--json", action="store_true", default=False, help="Output structured JSON")
    p_config.add_argument("--config-path", type=str, default=None, help="Inspect an explicit config JSON file")
    p_config.add_argument("--strict", action="store_true", default=False, help="Exit non-zero on warnings or unknown keys")
    p_config.add_argument("--json", action="store_true", default=False, help="Output structured JSON")

    p_model = sub.add_parser(
        "model",
        help="Inspect model and provider compatibility for Zelyr workflows",
    )
    model_sub = p_model.add_subparsers(dest="model_cmd")
    p_model_check = model_sub.add_parser(
        "check",
        help="Assess model capabilities, context window, and workflow readiness",
    )
    p_model_check.add_argument("--model", type=str, default=None, help="Model name to assess (defaults to configured model)")
    p_model_check.add_argument("--base-url", type=str, default=None, help="Provider endpoint URL override")
    p_model_check.add_argument(
        "--workflow",
        choices=["planned_graph", "react_tools", "chat", "vision"],
        default="planned_graph",
        help="Target Zelyr workflow to evaluate (default: planned_graph)",
    )
    p_model_check.add_argument("--no-probe", action="store_true", default=False, help="Skip live HTTP probes (honestly report unknown)")
    p_model_check.add_argument("--timeout", type=float, default=2.0, help="HTTP probe timeout in seconds (default: 2.0)")
    p_model_check.add_argument("--strict", action="store_true", default=False, help="Exit non-zero unless status is available and workflow_compatible is true")
    p_model_check.add_argument("--json", action="store_true", default=False, help="Output structured JSON")

    p_cp = sub.add_parser(
        "checkpoint",
        help="List, inspect, or abandon task continuity checkpoints",
    )
    cp_sub = p_cp.add_subparsers(dest="checkpoint_cmd")
    p_cp_list = cp_sub.add_parser("list", aliases=["ls"], help="List interrupted and resumable tasks")
    p_cp_list.add_argument("--limit", "-n", type=int, default=20, help="Maximum tasks to list")
    p_cp_list.add_argument("--all", "-a", action="store_true", default=False, help="Include completed/abandoned records")
    p_cp_list.add_argument("--json", action="store_true", default=False, help="Output structured JSON")
    p_cp_list.add_argument("--db-path", type=str, default=None, help="Override execution ledger SQLite DB path")

    p_cp_inspect = cp_sub.add_parser("inspect", help="Inspect a task checkpoint and explain resume eligibility")
    p_cp_inspect.add_argument("execution_id", type=str, help="Execution ID or unique prefix")
    p_cp_inspect.add_argument("--json", action="store_true", default=False, help="Output structured JSON")
    p_cp_inspect.add_argument("--db-path", type=str, default=None, help="Override execution ledger SQLite DB path")

    p_cp_abandon = cp_sub.add_parser("abandon", help="Mark an interrupted task as abandoned")
    p_cp_abandon.add_argument("execution_id", type=str, help="Execution ID or unique prefix")
    p_cp_abandon.add_argument("--reason", type=str, default="Abandoned via CLI", help="Reason recorded in execution ledger")
    p_cp_abandon.add_argument("--json", action="store_true", default=False, help="Output structured JSON")
    p_cp_abandon.add_argument("--db-path", type=str, default=None, help="Override execution ledger SQLite DB path")

    p_resume = sub.add_parser(
        "resume",
        help="List interrupted tasks, explain resume blocks, or explicitly resume a task",
    )
    p_resume.add_argument("execution_id", nargs="?", default=None, help="Execution ID or unique prefix to resume")
    p_resume.add_argument("--list", "-l", action="store_true", default=False, help="List interrupted and resumable tasks")
    p_resume.add_argument("--inspect", "-i", action="store_true", default=False, help="Inspect checkpoint and explain why task can/cannot resume")
    p_resume.add_argument("--abandon", action="store_true", default=False, help="Abandon the specified task")
    p_resume.add_argument("--confirm", "--yes", "-y", action="store_true", default=False, help="Explicitly confirm resuming a cancelled or flagged task")
    p_resume.add_argument("--allow-unverified-retry", action="store_true", default=False, help="Allow retrying previously ambiguous unverified operations")
    p_resume.add_argument("--verify", type=str, default=None, help="Optional OutcomeVerifier criteria string")
    p_resume.add_argument("--model", "-m", type=str, default=None, help="Override Ollama model when resuming")
    p_resume.add_argument("--base-url", type=str, default=None, help="Override Ollama base URL when resuming")
    p_resume.add_argument("--reason", type=str, default="Abandoned via CLI", help="Reason when --abandon is used")
    p_resume.add_argument("--limit", "-n", type=int, default=20, help="Maximum tasks when listing")
    p_resume.add_argument("--json", action="store_true", default=False, help="Output structured JSON")
    p_resume.add_argument("--db-path", type=str, default=None, help="Override execution ledger SQLite DB path")

    sub.add_parser("test",   help="Run the automated test suite")
    p_eval = sub.add_parser("eval", help="Run Zelyr evaluation benchmark suite")
    p_eval.add_argument("eval_args", nargs=argparse.REMAINDER, help="Arguments passed to evaluation runner")
    sub.add_parser("daemon", help="Run the background daemon")

    p_serve = sub.add_parser("serve", help="Start the distributed FastAPI server")
    p_serve.add_argument("--host", default="0.0.0.0")
    p_serve.add_argument("--port", type=int, default=9412)

    p_remote_shell = sub.add_parser(
        "remote-shell",
        help="Provision credentials for the headless remote shell node",
    )
    remote_shell_sub = p_remote_shell.add_subparsers(dest="remote_shell_cmd")
    p_rs_token = remote_shell_sub.add_parser(
        "init-token",
        help="Create a random bearer token file with mode 0600",
    )
    p_rs_token.add_argument(
        "--token-file",
        default=None,
        help="Explicit token path (defaults to state_file('remote_shell.token'))",
    )
    p_rs_token.add_argument(
        "--force",
        action="store_true",
        default=False,
        help="Replace an existing token (invalidates configured clients)",
    )

    p_mcp = sub.add_parser("mcp", help="Inspect/probe MCP servers and run the MCP server gateway")
    p_mcp.add_argument("--json", action="store_true", default=False, help="Output structured JSON")
    mcp_sub = p_mcp.add_subparsers(dest="mcp_cmd")

    p_mcp_list = mcp_sub.add_parser("list", aliases=["ls"], help="List configured MCP servers")
    p_mcp_list.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")

    p_mcp_add = mcp_sub.add_parser("add", help="Add or update a configured stdio MCP server")
    p_mcp_add.add_argument("name", help="Server name (alphanumeric, '.', '_', '-')")
    p_mcp_add.add_argument("mcp_command", metavar="command", help="Executable command")
    p_mcp_add.add_argument("mcp_args", metavar="args", nargs="*", help="Optional arguments for the MCP server")
    p_mcp_add.add_argument(
        "--env",
        action="append",
        default=[],
        metavar="KEY=VAL",
        help="Environment variable override (repeatable)",
    )
    p_mcp_add.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")

    p_mcp_remove = mcp_sub.add_parser("remove", aliases=["rm", "delete"], help="Remove a configured MCP server")
    p_mcp_remove.add_argument("name", help="Configured MCP server name")
    p_mcp_remove.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")

    p_mcp_probe = mcp_sub.add_parser("probe", help="Run live MCP handshake and tool discovery")
    p_mcp_probe.add_argument("name", nargs="?", default=None, help="Optional MCP server name prefix to probe")
    p_mcp_probe.add_argument("--timeout", type=float, default=5.0, help="Per-server probe timeout in seconds (default: 5.0)")
    p_mcp_probe.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")

    p_mcp_serve = mcp_sub.add_parser("serve", help="Start the MCP server gateway")
    p_mcp_serve.add_argument(
        "--transport",
        choices=["stdio", "http", "sse"],
        default="stdio",
        help="Transport type (stdio, http, or sse, default: stdio)",
    )
    p_mcp_serve.add_argument("--host", default="127.0.0.1", help="Host interface to bind (default: 127.0.0.1)")
    p_mcp_serve.add_argument("--port", type=int, default=8000, help="Port to bind (default: 8000)")
    p_mcp_serve.add_argument("--allowed-tools", default=None, help="Comma-separated list of allowed tool IDs")
    p_mcp_serve.add_argument(
        "--caller-ring",
        type=int,
        default=1,
        help="Caller security ring (0=root, 1=user, default: 1)",
    )
    p_mcp_serve.add_argument(
        "--no-memory",
        action="store_true",
        default=False,
        help="Disable read-only memory resource endpoints",
    )

    # ── PTY terminal session management ─────────────────────────────────────
    p_pty = sub.add_parser("pty", help="Inspect, resize, export, distill, and close active PTY terminal sessions")
    p_pty.add_argument("--json", action="store_true", default=False, help="Output structured JSON")
    pty_sub = p_pty.add_subparsers(dest="pty_cmd")

    p_pty_list = pty_sub.add_parser("list", aliases=["ls"], help="List active PTY sessions")
    p_pty_list.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")

    p_pty_read = pty_sub.add_parser("read", help="Read clean virtual terminal screen buffer for a session")
    p_pty_read.add_argument("target", help="Session ID or name alias")
    p_pty_read.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")

    p_pty_log = pty_sub.add_parser("log", help="Show recorded transcript events for a PTY session")
    p_pty_log.add_argument("target", help="Session ID or name alias")
    p_pty_log.add_argument("--limit", "-n", type=int, default=50, help="Maximum recent events (default: 50)")
    p_pty_log.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")

    p_pty_save = pty_sub.add_parser("save", help="Export PTY transcript and screen snapshot to Markdown (0o600)")
    p_pty_save.add_argument("target", help="Session ID or name alias")
    p_pty_save.add_argument("output_path", nargs="?", default=None, help="Optional output Markdown path")
    p_pty_save.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")

    p_pty_learn = pty_sub.add_parser("learn", help="Distill a PTY session into a reusable SKILL.md playbook (0o600)")
    p_pty_learn.add_argument("target", help="Session ID or name alias")
    p_pty_learn.add_argument("skill_name", nargs="?", default=None, help="Optional target SKILL.md slug")
    p_pty_learn.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")

    p_pty_resize = pty_sub.add_parser("resize", help="Resize virtual terminal dimensions for an active PTY session")
    p_pty_resize.add_argument("target", help="Session ID or name alias")
    p_pty_resize.add_argument("cols", help="Positive column count")
    p_pty_resize.add_argument("rows", help="Positive row count")
    p_pty_resize.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")

    p_pty_close = pty_sub.add_parser("close", help="Terminate a PTY session (or all active sessions)")
    p_pty_close.add_argument("target", help="Session ID, name alias, or 'all'")
    p_pty_close.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")

    # ── SKILL.md playbook management ─────────────────────────────────────────
    p_skill = sub.add_parser("skill", help="Manage SKILL.md playbooks (list, show, match, replay, export, import, new, remove)")
    skill_sub = p_skill.add_subparsers(dest="skill_cmd")

    p_sk_list = skill_sub.add_parser("list", aliases=["ls"], help="List installed SKILL.md playbooks")
    p_sk_list.add_argument("--json", action="store_true", default=False, help="Output structured JSON")

    p_sk_show = skill_sub.add_parser("show", help="Show the full SKILL.md content for a playbook")
    p_sk_show.add_argument("name", help="Skill name or slug")
    p_sk_show.add_argument("--json", action="store_true", default=False, help="Output structured JSON")

    p_sk_match = skill_sub.add_parser("match", help="Match a task query against installed SKILL.md playbooks")
    p_sk_match.add_argument("query", nargs="+", help="Task description or search query")
    p_sk_match.add_argument("--limit", "-n", type=int, default=3, help="Maximum matched playbooks (default: 3)")
    p_sk_match.add_argument("--json", action="store_true", default=False, help="Output structured JSON")

    p_sk_replay = skill_sub.add_parser("replay", help="Deterministically replay a SKILL.md Cached Trajectory")
    p_sk_replay.add_argument("name", help="Skill name or slug")
    p_sk_replay.add_argument("--dry-run", action="store_true", default=False, help="Validate policy without spawning")
    p_sk_replay.add_argument("--json", action="store_true", default=False, help="Output structured JSON")

    p_sk_export = skill_sub.add_parser("export", help="Export an installed SKILL.md playbook (0o600)")
    p_sk_export.add_argument("name", help="Skill name or slug")
    p_sk_export.add_argument("output_path", nargs="?", default=None, help="Optional output file path")
    p_sk_export.add_argument("--json", action="store_true", default=False, help="Output structured JSON")

    p_sk_import = skill_sub.add_parser("import", help="Policy-audit and import a SKILL.md bundle")
    p_sk_import.add_argument("path", help="Path to SKILL.md bundle file")
    p_sk_import.add_argument("--overwrite", action="store_true", default=False, help="Overwrite existing skill")
    p_sk_import.add_argument("--allow-blocked", action="store_true", default=False, help="Allow importing policy-blocked steps")
    p_sk_import.add_argument("--json", action="store_true", default=False, help="Output structured JSON")

    p_sk_new = skill_sub.add_parser("new", aliases=["create"], help="Scaffold a new SKILL.md playbook template")
    p_sk_new.add_argument("name", help="Skill name (normalized to safe kebab-case)")
    p_sk_new.add_argument("--description", "-d", default="", help="Optional playbook description")
    p_sk_new.add_argument("--json", action="store_true", default=False, help="Output structured JSON")

    p_sk_rm = skill_sub.add_parser("remove", aliases=["delete", "rm"], help="Remove a user SKILL.md playbook")
    p_sk_rm.add_argument("name", help="Skill name or slug")
    p_sk_rm.add_argument("--json", action="store_true", default=False, help="Output structured JSON")

    # ── Routine management ───────────────────────────────────────────────────
    p_routine = sub.add_parser("routine", help="Manage scheduled SKILL.md and background routines")
    routine_sub = p_routine.add_subparsers(dest="routine_cmd")

    p_rt_list = routine_sub.add_parser("list", aliases=["ls"], help="List all scheduled routines")
    p_rt_list.add_argument("--all", "-a", action="store_true", help="Include disabled routines")
    p_rt_list.add_argument("--json", action="store_true", default=False, help="Output structured JSON")

    p_rt_add = routine_sub.add_parser("add", help="Schedule a SKILL.md playbook or background routine")
    p_rt_add.add_argument("name", help="SKILL.md name (or unique legacy routine name)")
    p_rt_add.add_argument(
        "schedule_pos",
        nargs="?",
        default=None,
        help="Schedule expression (e.g. 'daily 09:00', '300', or '0 8 * * *')",
    )
    p_rt_add.add_argument(
        "--schedule",
        "-s",
        default=None,
        help="Cron expression (e.g. '0 8 * * *') or interval seconds (e.g. '300')",
    )
    p_rt_add.add_argument(
        "--type",
        choices=["cron", "interval"],
        default=None,
        help="Schedule type (auto-detected if omitted)",
    )
    p_rt_add.add_argument(
        "--action",
        choices=["prompt", "tool", "maintenance"],
        default="prompt",
        help="Action type to execute for legacy routines (default: prompt)",
    )
    p_rt_add.add_argument(
        "--target",
        default=None,
        help="Legacy target prompt, tool payload, or maintenance hook",
    )
    p_rt_add.add_argument(
        "--timeout",
        type=float,
        default=120.0,
        help="Execution timeout in seconds (default: 120.0)",
    )
    p_rt_add.add_argument(
        "--description",
        "-d",
        default="",
        help="Optional description of the routine",
    )
    p_rt_add.add_argument(
        "--disabled",
        action="store_true",
        default=False,
        help="Create routine in disabled state",
    )
    p_rt_add.add_argument("--json", action="store_true", default=False, help="Output structured JSON")

    p_rt_run = routine_sub.add_parser("run", help="Trigger immediate execution of a routine")
    p_rt_run.add_argument("name_or_id", help="Skill name, routine name, or ID")
    p_rt_run.add_argument("--dry-run", action="store_true", default=False, help="Verify playbook without executing tools")
    p_rt_run.add_argument("--llm", action="store_true", default=False, help="Force LLM execution even when a Cached Trajectory is present")
    p_rt_run.add_argument("--json", action="store_true", default=False, help="Output structured JSON")

    p_rt_run_due = routine_sub.add_parser("run-due", help="Run all currently due SKILL.md routines")
    p_rt_run_due.add_argument("--dry-run", action="store_true", default=False, help="Verify due playbooks without executing tools")
    p_rt_run_due.add_argument("--json", action="store_true", default=False, help="Output structured JSON")

    p_rt_pause = routine_sub.add_parser("pause", help="Pause a scheduled SKILL.md routine")
    p_rt_pause.add_argument("name_or_id", help="Routine ID or skill name")
    p_rt_pause.add_argument("--json", action="store_true", default=False, help="Output structured JSON")

    p_rt_resume = routine_sub.add_parser("resume", help="Resume a paused SKILL.md routine")
    p_rt_resume.add_argument("name_or_id", help="Routine ID or skill name")
    p_rt_resume.add_argument("--json", action="store_true", default=False, help="Output structured JSON")

    p_rt_del = routine_sub.add_parser("remove", aliases=["delete", "rm"], help="Remove a scheduled routine")
    p_rt_del.add_argument("name_or_id", help="Routine name or ID prefix to delete")
    p_rt_del.add_argument("--json", action="store_true", default=False, help="Output structured JSON")

    p_rt_hist = routine_sub.add_parser("history", help="Show execution history of routines")
    p_rt_hist.add_argument("name_or_id", nargs="?", default=None, help="Optional routine name or ID to filter")
    p_rt_hist.add_argument(
        "--limit",
        "-n",
        type=int,
        default=20,
        help="Maximum number of history records to show (default: 20)",
    )
    p_rt_hist.add_argument("--clear", action="store_true", default=False, help="Clear routine execution history")
    p_rt_hist.add_argument("--json", action="store_true", default=False, help="Output structured JSON")

    # ── Execution Policy inspection, preview & history ───────────────────────
    p_policy = sub.add_parser(
        "policy",
        help="Inspect effective execution policy, preview tool decisions, and view policy history",
    )
    policy_sub = p_policy.add_subparsers(dest="policy_cmd")

    p_pol_show = policy_sub.add_parser("show", help="Show effective execution policy settings and precedence")
    p_pol_show.add_argument("--config-path", type=str, default=None, help="Load settings from an explicit ZelyrConfig JSON file")
    p_pol_show.add_argument(
        "--policy-mode",
        choices=["conservative", "strict", "balanced", "basic", "autopilot"],
        default=None,
        help="Preview effective defaults under a specific policy mode",
    )
    p_pol_show.add_argument("--json", action="store_true", default=False, help="Output structured JSON")

    p_pol_explain = policy_sub.add_parser("explain", help="Preview and explain policy outcome for a tool without executing")
    p_pol_explain.add_argument("tool_id", help="Tool ID to evaluate in non-executing preview mode")
    p_pol_explain.add_argument("--args", type=str, default=None, help="JSON object string of tool arguments to preview")
    p_pol_explain.add_argument("--caller-ring", type=int, default=None, help="Simulated caller ring (0-3)")
    p_pol_explain.add_argument("--allowed-tools", type=str, default=None, help="Comma-separated allowed tool IDs")
    p_pol_explain.add_argument("--workspace-root", type=str, default=None, help="Workspace root path for containment preview")
    p_pol_explain.add_argument("--config-path", type=str, default=None, help="Load settings from an explicit ZelyrConfig JSON file")
    p_pol_explain.add_argument(
        "--policy-mode",
        choices=["conservative", "strict", "balanced", "basic", "autopilot"],
        default=None,
        help="Override policy mode for explanation preview",
    )
    p_pol_explain.add_argument("--json", action="store_true", default=False, help="Output structured JSON")

    p_pol_hist = policy_sub.add_parser("history", help="Query redacted AUTHORIZATION_DECISION history from execution ledger")
    p_pol_hist.add_argument("--limit", "-n", type=int, default=20, help="Maximum history entries to show (default: 20)")
    p_pol_hist.add_argument("--outcome", type=str, default=None, help="Filter by outcome (allow, require_confirmation, deny)")
    p_pol_hist.add_argument("--tool", type=str, default=None, help="Filter by tool ID")
    p_pol_hist.add_argument("--execution-id", type=str, default=None, help="Filter by execution ID")
    p_pol_hist.add_argument("--db-path", type=str, default=None, help="Override execution ledger SQLite DB path")
    p_pol_hist.add_argument("--json", action="store_true", default=False, help="Output structured JSON")

    # ── Browser Extension & Native Messaging host ────────────────────────────
    p_browser = sub.add_parser(
        "browser",
        help="Install or inspect Chromium Native Messaging host and extension bridge status",
    )
    browser_sub = p_browser.add_subparsers(dest="browser_cmd")

    p_br_install = browser_sub.add_parser("install-host", help="Install user-scoped Chromium-family NativeMessagingHosts manifest")
    p_br_install.add_argument("--browser", type=str, default="chromium", help="Target browser: chromium, chrome, brave, vivaldi, edge")
    p_br_install.add_argument("--extension-id", type=str, default=None, help="Override Chromium extension ID (32-char a-p)")
    p_br_install.add_argument("--user-data-dir", type=str, default=None, help="Target custom browser user-data-dir")
    p_br_install.add_argument("--allowed-hosts", type=str, default=None, help="Comma-separated host allowlist for native bridge")
    p_br_install.add_argument("--json", action="store_true", default=False, help="Output structured JSON")

    p_br_uninstall = browser_sub.add_parser("uninstall-host", help="Remove only Zelyr-owned NativeMessagingHosts files")
    p_br_uninstall.add_argument("--browser", type=str, default="chromium", help="Target browser: chromium, chrome, brave, vivaldi, edge")
    p_br_uninstall.add_argument("--user-data-dir", type=str, default=None, help="Target custom browser user-data-dir")
    p_br_uninstall.add_argument("--keep-launcher", action="store_true", default=False, help="Keep shared launcher script")
    p_br_uninstall.add_argument("--json", action="store_true", default=False, help="Output structured JSON")

    p_br_status = browser_sub.add_parser("status", help="Inspect browser extension, host installation, and live connection status")
    p_br_status.add_argument("--browser", type=str, default="chromium", help="Target browser: chromium, chrome, brave, vivaldi, edge")
    p_br_status.add_argument("--user-data-dir", type=str, default=None, help="Inspect custom browser user-data-dir")
    p_br_status.add_argument("--json", action="store_true", default=False, help="Output structured JSON")

    p_br_tabs = browser_sub.add_parser("tabs", help="List open tabs from the connected browser extension")
    p_br_tabs.add_argument("--json", action="store_true", default=False, help="Output structured JSON")

    p_br_detect = browser_sub.add_parser(
        "detect",
        help="Detect installed Gecko and Chromium-family browsers on PATH",
    )
    p_br_detect.add_argument("--json", action="store_true", default=False, help="Output structured JSON")

    p_br_guided = browser_sub.add_parser(
        "install",
        help="Print guided install steps (and optionally launch browser) for the Zelyr Browser Bridge",
    )
    p_br_guided.add_argument(
        "--browser",
        type=str,
        required=True,
        choices=["firefox", "zen", "floorp", "chromium", "chrome", "brave"],
        help="Target browser",
    )
    p_br_guided.add_argument("--launch", action="store_true", default=False, help="Launch browser with extension path/page")
    p_br_guided.add_argument("--json", action="store_true", default=False, help="Output structured JSON")

    p_br_tok = browser_sub.add_parser(
        "token",
        help="Print the local WebSocket bridge shared secret for pasting into the browser extension popup",
    )
    p_br_tok.add_argument("--json", action="store_true", default=False, help="Output structured JSON")

    p_br_pkg = browser_sub.add_parser(
        "package",
        help="Build a deterministic .xpi (and optional .zip) for permanent Floorp/Firefox/Zen install",
    )
    p_br_pkg.add_argument("--out", type=str, default=None, help="Output .xpi path (default: ~/.local/share/zelyr/extensions/zelyr-browser-bridge.xpi)")
    p_br_pkg.add_argument("--zip", action="store_true", default=False, help="Also emit zelyr-browser-bridge.zip next to the .xpi")
    p_br_pkg.add_argument("--json", action="store_true", default=False, help="Output structured JSON")

    # ── SmartRouter inspection ───────────────────────────────────────────────
    p_router = sub.add_parser(
        "router",
        help="Inspect SmartRouter discovered local models, profiles, and routing decisions",
    )
    router_sub = p_router.add_subparsers(dest="router_cmd")
    p_router_status = router_sub.add_parser("status", help="Show discovered models, profiles, and active config")
    p_router_status.add_argument("--prompt", type=str, default=None, help="Optionally show how a sample prompt would route")
    p_router_status.add_argument("--classifier", action="store_true", default=False, help="Use learned (domain, complexity) classifier + MODELS.md for --prompt")
    p_router_status.add_argument("--json", action="store_true", default=False, help="Output structured JSON")
    p_router_sync = router_sub.add_parser("sync", help="Auto-discover local models and update MODELS.md preserving manual edits")
    p_router_sync.add_argument("--path", type=str, default=None, help="Optional path to MODELS.md")
    p_router_sync.add_argument("--remote", action="store_true", default=False, help="Fetch curated remote catalog (ZELYR_MODELS_CATALOG_URL) with ETag cache")
    p_router_sync.add_argument("--catalog-url", type=str, default=None, help="Override remote catalog JSON/MODELS.md URL")
    p_router_sync.add_argument("--enrich-web", action="store_true", default=False, help="Opt-in web enrichment for unknown public model names (never sends private/custom tags)")
    p_router_sync.add_argument("--json", action="store_true", default=False, help="Output structured JSON")

    return parser


# ===========================================================================
# Entry point
# ===========================================================================

def _find_zelyr_fast_bin() -> Optional[str]:
    """Locate the compiled ``zelyr-fast`` binary if available."""
    exe_dir = os.path.dirname(os.path.abspath(sys.executable))
    repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    candidates = [
        os.path.join(exe_dir, "zelyr-fast"),
        os.path.join(repo_root, "rust", "zelyr-fast", "target", "release", "zelyr-fast"),
    ]
    for cand in candidates:
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def _is_fast_path_invocation(raw_args: List[str]) -> bool:
    """Return True when raw CLI arguments match a pure read-only fast-path subcommand."""
    if not raw_args or any(tok in ("-h", "--help") for tok in raw_args):
        return False
    cmd = raw_args[0]
    rest = raw_args[1:]
    if cmd == "status":
        if any(f in rest for f in ("--manifest", "-m", "--no-probe")):
            return False
        return "--waybar" in rest or "--json" in rest
    if cmd == "doctor":
        # Autonomy readiness reads live Python engines (goals, approvals,
        # checkpoints, workflows); the Rust fast path cannot report those yet.
        return False
    if cmd == "preset":
        sub = rest[0] if rest and not rest[0].startswith("-") else "list"
        return sub in ("list", "ls", "show", "use")
    if cmd in ("context", "recall"):
        return True
    if cmd == "skill":
        sub = rest[0] if rest and not rest[0].startswith("-") else "list"
        return sub in ("list", "ls", "show", "match", "new", "create", "remove", "rm")
    if cmd == "routine":
        sub = rest[0] if rest and not rest[0].startswith("-") else "list"
        if sub in ("list", "ls", "pause", "resume", "remove", "rm"):
            # Legacy --target routines live in routines.db; the fast path only
            # knows SKILL.md routines in routines.json.
            try:
                from zelyr.compat import data_dir

                legacy_db = Path(data_dir()) / "routines.db"
                if legacy_db.is_file() and legacy_db.stat().st_size > 0:
                    return False
            except OSError:
                pass
            return True
        if sub == "add":
            return True
        if sub == "run-due":
            # Python must drive run-due when a HEARTBEAT.md checklist needs evaluation.
            cfg_override = os.environ.get("ZELYR_CONFIG_DIR") or ""
            heartbeat_file = Path(
                cfg_override or "~/.config/zelyr"
            ).expanduser() / "HEARTBEAT.md"
            try:
                if heartbeat_file.is_file() and heartbeat_file.stat().st_size > 0:
                    return False
                workflows_dir = Path(cfg_override or "~/.config/zelyr").expanduser() / "workflows"
                if workflows_dir.is_dir() and any(workflows_dir.glob("*.json")):
                    return False
                goals_file = Path(cfg_override or "~/.config/zelyr").expanduser() / "goals.json"
                if goals_file.is_file() and goals_file.stat().st_size > 0:
                    return False
            except OSError:
                pass
            return True
        if sub == "history":
            if "--clear" in rest:
                return False
            try:
                from zelyr.compat import data_dir

                legacy_db = Path(data_dir()) / "routines.db"
                if legacy_db.is_file() and legacy_db.stat().st_size > 0:
                    return False
            except OSError:
                pass
            return True
        return False
    if cmd == "memory":
        sub = rest[0] if rest and not rest[0].startswith("-") else "show"
        return sub in ("show", "clear", "add")
    if cmd == "mcp":
        sub = rest[0] if rest and not rest[0].startswith("-") else "list"
        if sub in ("list", "ls"):
            return True
        if sub == "add":
            # Preset expansion (1 positional) and --env handling stay in Python.
            if any(tok == "--env" or tok.startswith("--env=") for tok in rest):
                return False
            positionals = []
            for tok in rest[1:]:
                if tok == "--json":
                    continue
                if tok.startswith("-"):
                    return False
                positionals.append(tok)
            return len(positionals) >= 2
        return sub in ("remove", "rm")
    return False


def main(argv: Optional[List[str]] = None) -> None:
    if argv is None and os.environ.get("ZELYR_NO_RUST_FAST") != "1":
        raw_args = sys.argv[1:]
        if _is_fast_path_invocation(raw_args):
            fast_bin = _find_zelyr_fast_bin()
            if fast_bin:
                os.environ["ZELYR_NO_RUST_FAST"] = "1"
                os.execv(fast_bin, [fast_bin, *raw_args])

    active_argv = sys.argv[1:] if argv is None else list(argv)
    if active_argv and active_argv[0] in ("-v", "--version"):
        from zelyr import __version__
        print(f"zelyr {__version__}")
        return

    # Help is pure argparse: importing Rich and provisioning config directories
    # is unnecessary and pushes cold `zelyr --help` over the latency budget.
    is_help = any(tok in ("-h", "--help") for tok in active_argv)
    if not is_help:
        _ensure_rich()
        from zelyr.config import initialize_directories
        initialize_directories()

    parser = _build_parser()
    args, extra = parser.parse_known_args(active_argv)

    dispatch = {
        "repl":   cmd_repl,
        "chat":   cmd_chat,
        "ui":     cmd_ui,
        "gui":    cmd_ui,
        "server": cmd_server,
        "run":      cmd_run,
        "send":     cmd_send,
        "status":   cmd_status,
        "waybar":     cmd_waybar,
        "soul":       cmd_soul,
        "heartbeat":  cmd_heartbeat,
        "flow":       cmd_flow,
        "goal":       cmd_goal,
        "briefing":   cmd_briefing,
        "fix":        cmd_fix,
        "init":       cmd_init,
        "undo":       cmd_undo,
        "approve":    cmd_approve,
        "telegram":   cmd_telegram,
        "gateway":    cmd_gateway,
        "bridge":     cmd_bridge,
        "discord":    cmd_discord,
        "stoat":      cmd_stoat,
        "whatsapp":   cmd_whatsapp,
        "systemd":    cmd_systemd,
        "completion": cmd_completion,
        "context":    cmd_context,
        "preset":   cmd_preset,
        "recall":   cmd_recall,
        "doctor":   cmd_doctor,
        "env":      cmd_env,
        "manifest": cmd_env,
        "executions": cmd_executions,
        "execution":     cmd_execution,
        "diagnose":      cmd_diagnose,
        "metrics":       cmd_metrics,
        "observability": cmd_metrics,
        "config":        cmd_config,
        "checkpoint": cmd_checkpoint,
        "resume":     cmd_resume,
        "test":     cmd_test,
        "eval":   cmd_eval,
        "daemon": cmd_daemon,
        "serve":  cmd_serve,
        "remote-shell": cmd_remote_shell,
    }

    if args.command == "tool":
        if args.tool_cmd == "list":
            cmd_tool_list(args)
        elif args.tool_cmd == "run":
            cmd_tool_run(args)
        else:
            parser.parse_args(["tool", "--help"])
    elif args.command == "memory":
        cmd_memory(args)
    elif args.command == "mcp":
        if getattr(args, "mcp_cmd", None) == "add" and extra:
            # Preserve dash flags (e.g. `npx -y ...`) passed as server args without `--`.
            raw_tokens = sys.argv[1:]
            try:
                add_idx = raw_tokens.index("add")
                tail = raw_tokens[add_idx + 1 :]
                parsed_pos: List[str] = []
                parsed_envs = list(getattr(args, "env", None) or [])
                seen_json = bool(getattr(args, "json", False))
                idx = 0
                while idx < len(tail):
                    tok = tail[idx]
                    if tok == "--json":
                        seen_json = True
                    elif tok == "--env" and idx + 1 < len(tail):
                        idx += 1
                        if tail[idx] not in parsed_envs:
                            parsed_envs.append(tail[idx])
                    elif tok.startswith("--env="):
                        val = tok.split("=", 1)[1]
                        if val not in parsed_envs:
                            parsed_envs.append(val)
                    elif tok == "--":
                        parsed_pos.extend(tail[idx + 1 :])
                        break
                    else:
                        parsed_pos.append(tok)
                    idx += 1
                if len(parsed_pos) >= 2:
                    args.name = parsed_pos[0]
                    args.mcp_command = parsed_pos[1]
                    args.mcp_args = parsed_pos[2:]
                    args.env = parsed_envs
                    args.json = seen_json
            except ValueError:
                pass
        cmd_mcp(args)
    elif args.command == "pty":
        cmd_pty(args)
    elif args.command == "routine":
        cmd_routine(args)
    elif args.command == "skill":
        cmd_skill(args)
    elif args.command == "policy":
        if getattr(args, "policy_cmd", None):
            cmd_policy(args)
        else:
            parser.parse_args(["policy", "--help"])
    elif args.command == "browser":
        if getattr(args, "browser_cmd", None):
            cmd_browser(args)
        else:
            parser.parse_args(["browser", "--help"])
    elif args.command == "router":
        rcmd = getattr(args, "router_cmd", None)
        if rcmd == "status":
            sample_goal = getattr(args, "prompt", None)
            use_clf = bool(getattr(args, "classifier", False))
            out_json = bool(getattr(args, "json", False))
            if use_clf and sample_goal:
                from zelyr.engine.smart_router import route_with_classifier

                dec = route_with_classifier(sample_goal)
                if dec is not None:
                    if out_json:
                        print(json.dumps(dec.to_dict(), indent=2))
                    else:
                        print(dec.format_line())
                else:
                    _print_router_status(output_json=out_json, sample_goal=sample_goal)
            else:
                _print_router_status(output_json=out_json, sample_goal=sample_goal)
        elif rcmd == "sync":
            from zelyr.engine.models_registry import sync_models_registry

            target_p = Path(args.path) if getattr(args, "path", None) else None
            summary = sync_models_registry(
                path=target_p,
                remote=bool(getattr(args, "remote", False)),
                catalog_url=getattr(args, "catalog_url", None),
                enrich_web=bool(getattr(args, "enrich_web", False)),
            )
            if getattr(args, "json", False):
                print(
                    json.dumps(
                        {
                            "path": str(summary.path),
                            "total": summary.total,
                            "remote_status": summary.remote_status,
                            "probed_local": list(summary.probed_local),
                            "web_enriched": list(summary.web_enriched),
                            "added": list(summary.added),
                            "removed": list(summary.removed),
                            "unchanged": list(summary.unchanged),
                        },
                        indent=2,
                    )
                )
            else:
                print(summary.format_summary())
        else:
            parser.parse_args(["router", "--help"])
    elif args.command == "profile":
        from zelyr.engine.profile_presets import get_active_profile, list_profile_presets, set_active_profile

        pcmd = getattr(args, "profile_cmd", None) or "show"
        out_json = bool(getattr(args, "json", False))
        if pcmd == "list":
            presets = list_profile_presets()
            active = get_active_profile().name
            if out_json:
                print(json.dumps({"active": active, "presets": [p.to_dict() for p in presets]}, indent=2))
            else:
                for p in presets:
                    mark = "*" if p.name == active else " "
                    print(f" {mark} {p.name:<10} runtime={p.runtime_profile:<12} max_tools={p.max_tools}  {p.description}")
        elif pcmd == "use":
            try:
                preset = set_active_profile(str(getattr(args, "name", "")))
            except ValueError as exc:
                print(str(exc), file=sys.stderr)
                sys.exit(1)
            if out_json:
                print(json.dumps({"active_profile": preset.name, **preset.to_dict()}, indent=2))
            else:
                print(f"Active profile set to '{preset.name}' (runtime={preset.runtime_profile}, max_tools={preset.max_tools}).")
        else:
            preset = get_active_profile()
            if out_json:
                print(json.dumps({"active_profile": preset.name, **preset.to_dict()}, indent=2))
            else:
                print(f"Active profile: {preset.name} (runtime={preset.runtime_profile}, max_tools={preset.max_tools}, router={preset.router_mode})")
    elif args.command == "tasks":
        from zelyr.engine.task_flow import TaskFlowStore

        store = TaskFlowStore()
        tcmd = getattr(args, "tasks_cmd", None) or "list"
        out_json = bool(getattr(args, "json", False))
        if tcmd == "list":
            flows = store.list_flows()
            if out_json:
                print(json.dumps([f.__dict__ for f in flows], indent=2))
            elif not flows:
                print("No durable TaskFlows recorded.")
            else:
                for f in flows:
                    print(f"{f.task_id}  status={f.status}  step={f.current_step}/{f.total_steps}  model={f.model_used or '-'}  goal={f.goal[:60]}")
        elif tcmd == "resume":
            tid = str(getattr(args, "task_id", "")).strip()
            flow = store.get_flow(tid)
            if flow is None:
                print(f"TaskFlow not found: {tid}", file=sys.stderr)
                sys.exit(1)
            nxt = store.next_incomplete_step(tid)
            payload = {
                "task_id": flow.task_id,
                "status": flow.status,
                "current_step": flow.current_step,
                "total_steps": flow.total_steps,
                "model_used": flow.model_used,
                "next_step": nxt.__dict__ if nxt is not None else None,
            }
            if out_json:
                print(json.dumps(payload, indent=2))
            elif nxt is None:
                print(f"TaskFlow {tid} is already completed ({flow.total_steps}/{flow.total_steps}).")
            else:
                print(f"Resume {tid} at step {nxt.step_index}/{flow.total_steps}: {nxt.title} (last status={nxt.status})")
        else:
            parser.parse_args(["tasks", "--help"])
    elif args.command == "model":
        if getattr(args, "model_cmd", None) == "check":
            cmd_model(args)
        else:
            parser.parse_args(["model", "--help"])
    elif args.command in dispatch:
        if args.command == "eval":
            cmd_eval(args, extra)
        else:
            if extra:
                parser.error(f"unrecognized arguments: {' '.join(extra)}")
            dispatch[args.command](args)
    else:
        # No sub-command → launch the modern inline streaming CLI.
        cmd_repl(args)


if __name__ == "__main__":
    main()
