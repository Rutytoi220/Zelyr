"""Comprehensive regression tests for stateful PTY sessions and `interact_with_terminal`."""

from __future__ import annotations

import asyncio
import errno
import json
import os
from pathlib import Path
import sys
import time
from typing import Any, Dict, List
import uuid

import pytest

from zelyr.agents.native_orchestrator import NativeOrchestrator
from zelyr.engine.execution_policy import (
    ConfirmationStore,
    ExecutionPolicyConfig,
    ExecutionPolicyEngine,
    PolicyDecisionOutcome,
    RiskLevel,
    is_pty_session_approved,
    revoke_approved_pty_session,
)
from zelyr.engine.pty_sessions import (
    BuiltinVT100Screen,
    PTYSessionLimitError,
    PTYSessionManager,
    encode_key_token,
    encode_terminal_input,
    get_default_pty_manager,
    get_default_pty_session_manager,
)
from zelyr.tool_registry import BUILTIN_TOOLS, ToolRegistry
from zelyr.tools.pty_terminal import InteractWithTerminalTool


@pytest.fixture(autouse=True)
def _isolated_env_and_pty_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolate config/ledger paths to tmp_path and ensure zero PTY sessions survive tests."""
    cfg_dir = tmp_path / "zelyr_cfg"
    data_dir = tmp_path / "zelyr_data"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg_cfg"))
    monkeypatch.setenv("XDG_DATA_HOME", str(data_dir))
    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    yield
    get_default_pty_session_manager().close_all()


def test_builtin_vt100_screen_cursor_clearing_alt_screen_and_ansi_stripping() -> None:
    """BuiltinVT100Screen renders clean 2D rows and tracks cursor/alt-screen without ANSI noise."""
    screen = BuiltinVT100Screen(cols=40, rows=10)
    # Write colored header, reposition cursor, overwrite line with CR + EL, enter alt screen
    screen.feed("\x1b[1;32mPrimary Line\x1b[0m\r\nTemp noise\r\x1b[2KClean Second")
    assert "Primary Line\nClean Second" == screen.render_text()
    assert "\x1b" not in screen.render_text()

    # Enter alternate screen (?1049h) and draw a TUI box using 1-based CUP (\x1b[row;colH)
    screen.feed("\x1b[?1049h\x1b[?1h\x1b[2J\x1b[2;5H\x1b[7m[ Menu Title ]\x1b[0m\x1b[4;7H> Option A")
    assert screen.application_cursor_keys is True
    rendered_alt = screen.render_text()
    assert "Primary Line" not in rendered_alt
    assert "[ Menu Title ]" in rendered_alt
    assert "> Option A" in rendered_alt
    assert screen.cursor_row == 3
    assert screen.cursor_col == 16
    assert "\x1b" not in rendered_alt

    # Exit alternate screen (?1049l) restores primary buffer
    screen.feed("\x1b[?1l\x1b[?1049l")
    assert screen.application_cursor_keys is False
    assert "Primary Line\nClean Second" == screen.render_text()


def test_keystroke_and_text_encoding_matrix() -> None:
    """Verify encoding for special keys, Ctrl combinations, function keys, and DECCKM mode."""
    assert encode_key_token("Enter") == b"\r"
    assert encode_key_token("Tab") == b"\t"
    assert encode_key_token("Esc") == b"\x1b"
    assert encode_key_token("Up", application_cursor_keys=False) == b"\x1b[A"
    assert encode_key_token("Down", application_cursor_keys=False) == b"\x1b[B"
    assert encode_key_token("Right", application_cursor_keys=False) == b"\x1b[C"
    assert encode_key_token("Left", application_cursor_keys=False) == b"\x1b[D"
    assert encode_key_token("Up", application_cursor_keys=True) == b"\x1bOA"
    assert encode_key_token("Down", application_cursor_keys=True) == b"\x1bOB"
    assert encode_key_token("Home") == b"\x1b[H"
    assert encode_key_token("End") == b"\x1b[F"
    assert encode_key_token("PgUp") == b"\x1b[5~"
    assert encode_key_token("PgDn") == b"\x1b[6~"
    assert encode_key_token("Backspace") == b"\x7f"
    assert encode_key_token("Delete") == b"\x1b[3~"
    assert encode_key_token("Ctrl+C") == b"\x03"
    assert encode_key_token("Ctrl+D") == b"\x04"
    assert encode_key_token("Ctrl+Z") == b"\x1a"
    assert encode_key_token("Ctrl+L") == b"\x0c"
    assert encode_key_token("Ctrl+W") == b"\x17"
    assert encode_key_token("F1") == b"\x1bOP"
    assert encode_key_token("F12") == b"\x1b[24~"

    combined = encode_terminal_input(text="vim", keys=["Space", "a.txt", "Enter"] if False else ["Enter"])
    assert combined == b"vim\r"

    with pytest.raises(ValueError):
        encode_key_token("NonExistentKeyName")


@pytest.mark.asyncio
async def test_persistent_multiturn_python_repl_ctrl_c_resize_and_ctrl_d() -> None:
    """Multi-turn interactive Python REPL preserves state, handles resize (TIOCSWINSZ), Ctrl+C, and Ctrl+D."""
    mgr = PTYSessionManager()
    tool = InteractWithTerminalTool(session_manager=mgr)
    try:
        r_open = await tool.execute(
            {
                "action": "open",
                "command": sys.executable,
                "args": ["-i", "-q"],
                "cols": 100,
                "rows": 30,
            }
        )
        assert r_open.success is True
        sid = r_open.output["session_id"]
        pid = r_open.output["pid"]
        assert r_open.output["alive"] is True
        assert r_open.output["cols"] == 100
        assert r_open.output["rows"] == 30
        assert ">>>" in r_open.output["screen_text"]

        # Turn 1: bind state inside the running REPL
        r_t1 = await tool.execute(
            {
                "action": "send",
                "session_id": sid,
                "text": "counter = 41",
                "keys": ["Enter"],
            }
        )
        assert r_t1.success is True
        assert r_t1.output["pid"] == pid
        assert r_t1.output["alive"] is True

        # Turn 2: mutate & query state from Turn 1
        r_t2 = await tool.execute(
            {
                "action": "send",
                "session_id": sid,
                "text": "counter += 1; print(f'TOTAL={counter}')",
                "keys": ["Enter"],
            }
        )
        assert r_t2.success is True
        assert "TOTAL=42" in r_t2.output["screen_text"]
        assert "\x1b" not in r_t2.output["screen_text"]

        # Turn 3: resize via TIOCSWINSZ and verify child kernel TTY sees new geometry
        r_resize = await tool.execute(
            {
                "action": "resize",
                "session_id": sid,
                "cols": 88,
                "rows": 24,
            }
        )
        assert r_resize.success is True
        assert r_resize.output["cols"] == 88
        assert r_resize.output["rows"] == 24

        r_winsz = await tool.execute(
            {
                "action": "send",
                "session_id": sid,
                "text": "import shutil; print('TTY_SIZE=', tuple(shutil.get_terminal_size()))",
                "keys": ["Enter"],
            }
        )
        assert r_winsz.success is True
        assert "TTY_SIZE= (88, 24)" in r_winsz.output["screen_text"]

        # Turn 4: interrupt a blocking command with Ctrl+C while keeping REPL alive
        await tool.execute(
            {
                "action": "send",
                "session_id": sid,
                "text": "import time; time.sleep(20)",
                "keys": ["Enter"],
                "timeout": 0.25,
            }
        )
        r_sigint = await tool.execute(
            {
                "action": "send",
                "session_id": sid,
                "keys": ["Ctrl+C"],
            }
        )
        assert r_sigint.success is True
        assert r_sigint.output["alive"] is True
        assert "KeyboardInterrupt" in r_sigint.output["screen_text"]

        # Turn 5: list & read actions
        r_list = await tool.execute({"action": "list"})
        assert r_list.success is True
        assert r_list.output["count"] == 1
        assert r_list.output["sessions"][0]["session_id"] == sid

        r_read = await tool.execute({"action": "read", "session_id": sid, "timeout": 0.2})
        assert r_read.success is True
        assert "KeyboardInterrupt" in r_read.output["screen_text"]

        # Turn 6: send Ctrl+D to exit cleanly
        r_eof = await tool.execute(
            {
                "action": "send",
                "session_id": sid,
                "keys": ["Ctrl+D"],
            }
        )
        assert r_eof.success is True
        assert r_eof.output["alive"] is False
    finally:
        mgr.close_all()


@pytest.mark.asyncio
async def test_interactive_ansi_tui_menu_navigation_across_turns(tmp_path: Path) -> None:
    """Navigate a full-screen raw-mode ANSI TUI menu with Up/Down/Enter across multiple turns."""
    tui_script = tmp_path / "mini_tui.py"
    tui_script.write_text(
        "import os, sys, termios, tty\n"
        "ITEMS = ['Deploy Staging', 'Inspect Logs', 'Restart Worker']\n"
        "idx = 0\n"
        "fd = sys.stdin.fileno()\n"
        "old = termios.tcgetattr(fd)\n"
        "def draw(chosen=None):\n"
        "    out = ['\\x1b[?1049h\\x1b[2J\\x1b[1;1H\\x1b[1;36m=== Zelyr TUI Menu ===\\x1b[0m']\n"
        "    for i, item in enumerate(ITEMS):\n"
        "        mark = '>>' if i == idx else '  '\n"
        "        style = '\\x1b[7m' if i == idx else ''\n"
        "        out.append(f'\\x1b[{i+3};2H{style}{mark} {item}\\x1b[0m')\n"
        "    if chosen is not None:\n"
        "        out.append(f'\\x1b[7;2HSELECTED: {chosen}')\n"
        "    sys.stdout.write(''.join(out))\n"
        "    sys.stdout.flush()\n"
        "try:\n"
        "    tty.setraw(fd)\n"
        "    draw()\n"
        "    while True:\n"
        "        ch = os.read(fd, 1)\n"
        "        if not ch or ch == b'q':\n"
        "            break\n"
        "        if ch == b'\\x1b':\n"
        "            seq = os.read(fd, 2)\n"
        "            if seq in (b'[B', b'OB'):\n"
        "                idx = (idx + 1) % len(ITEMS)\n"
        "                draw()\n"
        "            elif seq in (b'[A', b'OA'):\n"
        "                idx = (idx - 1) % len(ITEMS)\n"
        "                draw()\n"
        "        elif ch in (b'\\r', b'\\n'):\n"
        "            draw(chosen=ITEMS[idx])\n"
        "finally:\n"
        "    termios.tcsetattr(fd, termios.TCSADRAIN, old)\n",
        encoding="utf-8",
    )

    mgr = PTYSessionManager()
    tool = InteractWithTerminalTool(session_manager=mgr)
    try:
        opened = await tool.execute(
            {
                "action": "open",
                "command": sys.executable,
                "args": [str(tui_script)],
                "cols": 60,
                "rows": 15,
            }
        )
        assert opened.success is True
        sid = opened.output["session_id"]
        screen0 = opened.output["screen_text"]
        assert "=== Zelyr TUI Menu ===" in screen0
        assert ">> Deploy Staging" in screen0
        assert "\x1b" not in screen0

        # Navigate Down twice and press Enter
        step1 = await tool.execute(
            {
                "action": "send",
                "session_id": sid,
                "keys": ["Down", "Down", "Enter"],
            }
        )
        assert step1.success is True
        screen1 = step1.output["screen_text"]
        assert ">> Restart Worker" in screen1
        assert "SELECTED: Restart Worker" in screen1
        assert "\x1b" not in screen1

        # Navigate Up once and press Enter
        step2 = await tool.execute(
            {
                "action": "send",
                "session_id": sid,
                "keys": ["Up", "Enter"],
            }
        )
        assert step2.success is True
        screen2 = step2.output["screen_text"]
        assert ">> Inspect Logs" in screen2
        assert "SELECTED: Inspect Logs" in screen2

        # Quit cleanly with 'q'
        step3 = await tool.execute({"action": "send", "session_id": sid, "keys": ["q"]})
        assert step3.success is True
        assert step3.output["alive"] is False
    finally:
        mgr.close_all()


@pytest.mark.asyncio
async def test_execution_policy_gates_open_and_allows_approved_session_navigation(
    tmp_path: Path,
) -> None:
    """ExecutionPolicyEngine gates `open` and high-risk input, while permitting navigation on approved session_id."""
    assert "interact_with_terminal" in BUILTIN_TOOLS
    store = ConfirmationStore(db_path=tmp_path / "confirmations.db")
    engine = ExecutionPolicyEngine(
        config=ExecutionPolicyConfig(policy_mode="balanced"),
        confirmation_store=store,
    )

    # 1. Read-only list/read do not require confirmation
    d_list = engine.evaluate("interact_with_terminal", {"action": "list"})
    assert d_list.outcome == PolicyDecisionOutcome.ALLOW
    assert d_list.risk_level == RiskLevel.READ_ONLY

    # 2. Opening a new PTY session requires explicit confirmation
    d_open_pending = engine.evaluate(
        "interact_with_terminal",
        {"action": "open", "command": "python3", "args": ["-i"], "session_id": "sess_repl"},
    )
    assert d_open_pending.outcome == PolicyDecisionOutcome.REQUIRE_CONFIRMATION
    assert d_open_pending.risk_level == RiskLevel.PRIVILEGED
    assert is_pty_session_approved("sess_repl") is False

    # 3. Unapproved session_id navigation also requires confirmation
    d_unapproved_nav = engine.evaluate(
        "interact_with_terminal",
        {"action": "send", "session_id": "sess_repl", "keys": ["Down", "Enter"]},
    )
    assert d_unapproved_nav.outcome == PolicyDecisionOutcome.REQUIRE_CONFIRMATION

    # 4. Approving `open` unlocks safe navigation keystrokes on `sess_repl` without nagging
    confirm_prompts = 0

    def _approve_once(_dec: Any) -> bool:
        nonlocal confirm_prompts
        confirm_prompts += 1
        return True

    d_open_approved = engine.evaluate(
        "interact_with_terminal",
        {"action": "open", "command": "python3", "args": ["-i"], "session_id": "sess_repl"},
        confirm_callback=_approve_once,
        consume_confirmation=True,
    )
    assert d_open_approved.outcome == PolicyDecisionOutcome.ALLOW
    assert confirm_prompts == 1
    assert engine.is_pty_session_approved("sess_repl") is True

    # Subsequent arrow/Enter navigation on approved session_id proceeds with zero prompts
    d_nav = engine.evaluate(
        "interact_with_terminal",
        {"action": "send", "session_id": "sess_repl", "keys": ["Down", "Down", "Enter"]},
    )
    assert d_nav.outcome == PolicyDecisionOutcome.ALLOW
    assert "rule5:pty_approved_session_navigation" in d_nav.rule_ids

    # High-risk destructive input inside an approved session STILL requires confirmation
    d_sudo = engine.evaluate(
        "interact_with_terminal",
        {"action": "send", "session_id": "sess_repl", "text": "sudo systemctl stop nginx\n"},
    )
    assert d_sudo.outcome == PolicyDecisionOutcome.REQUIRE_CONFIRMATION
    assert "risk:pty_high_risk_input" in d_sudo.rule_ids

    # Catastrophic irreversible input is denied outright even in autopilot/approved session
    d_irrev = engine.evaluate(
        "interact_with_terminal",
        {"action": "send", "session_id": "sess_repl", "text": "rm -rf /\n"},
    )
    assert d_irrev.outcome == PolicyDecisionOutcome.DENY
    assert d_irrev.risk_level == RiskLevel.IRREVERSIBLE

    # Closing revokes approval on `sess_repl`
    d_close = engine.evaluate(
        "interact_with_terminal",
        {"action": "close", "session_id": "sess_repl"},
    )
    assert d_close.outcome == PolicyDecisionOutcome.ALLOW
    assert engine.is_pty_session_approved("sess_repl") is False
    revoke_approved_pty_session("sess_repl")

    # End-to-end via ToolRegistry with auto-generated session_id
    registry = ToolRegistry()
    reg_prompts = 0

    def _reg_confirm(_dec: Any) -> bool:
        nonlocal reg_prompts
        reg_prompts += 1
        return True

    pol_cfg = ExecutionPolicyConfig(policy_mode="conservative")
    open_res = await registry.execute_async(
        "interact_with_terminal",
        action="open",
        command=sys.executable,
        args=["-i", "-q"],
        policy_config=pol_cfg,
        confirm_callback=_reg_confirm,
    )
    assert open_res.success is True
    assert reg_prompts == 1
    auto_sid = open_res.output["session_id"]
    assert is_pty_session_approved(auto_sid) is True

    # Navigation via ToolRegistry requires no confirm_callback now that auto_sid is approved
    nav_res = await registry.execute_async(
        "interact_with_terminal",
        action="send",
        session_id=auto_sid,
        text="print(7 * 6)",
        keys=["Enter"],
        policy_config=pol_cfg,
    )
    assert nav_res.success is True
    assert "42" in nav_res.output["screen_text"]
    assert reg_prompts == 1

    close_res = await registry.execute_async(
        "interact_with_terminal",
        action="close",
        session_id=auto_sid,
        policy_config=pol_cfg,
    )
    assert close_res.success is True
    assert is_pty_session_approved(auto_sid) is False


@pytest.mark.asyncio
async def test_resource_hygiene_fd_teardown_session_cap_and_orchestrator_cleanup() -> None:
    """Verify FD closure, process-group reaping, max session cap (8), idle TTL, and NativeOrchestrator cleanup."""
    mgr = PTYSessionManager(max_sessions=3, idle_ttl_seconds=60.0)
    marker = f"pty_hygiene_{uuid.uuid4().hex[:8]}"
    s1 = await mgr.open_session(
        sys.executable,
        args=["-c", f"import os, time; os.fork(); time.sleep(60) # {marker}"],
    )
    sid1 = s1["session_id"]
    sess_obj = mgr.get_session(sid1)
    master_fd = sess_obj.master_fd
    child_pid = sess_obj.pid
    # Verify master_fd is currently open
    os.fstat(master_fd)

    # Open 2 more to hit max_sessions=3
    s2 = await mgr.open_session(sys.executable, args=["-i", "-q"])
    s3 = await mgr.open_session(sys.executable, args=["-i", "-q"])
    assert len(mgr.list_sessions()) == 3

    with pytest.raises(PTYSessionLimitError):
        await mgr.open_session(sys.executable, args=["-i", "-q"])

    # Close s1 and verify master_fd is closed (EBADF) and entire process group is reaped
    mgr.close(sid1)
    with pytest.raises(OSError) as exc_info:
        os.fstat(master_fd)
    assert exc_info.value.errno == errno.EBADF

    with pytest.raises(ProcessLookupError):
        os.killpg(child_pid, 0)

    # Idle TTL cleanup evicts expired sessions
    sess2 = mgr.get_session(s2["session_id"])
    sess2.last_active_at -= 120.0
    expired = mgr.cleanup_idle_sessions()
    assert s2["session_id"] in expired
    assert len(mgr.list_sessions()) == 1

    mgr.close_all()
    assert mgr.list_sessions() == []
    _ = s3

    # Verify NativeOrchestrator multi-turn PTY tool execution & automatic cleanup on completion
    default_mgr = get_default_pty_session_manager()
    registry = ToolRegistry()
    created_sids: List[str] = []
    turn_counter = 0

    async def _mock_stream(payload: Dict[str, Any]):
        nonlocal turn_counter
        turn_counter += 1
        if turn_counter == 1:
            yield {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call_pty_open",
                                    "type": "function",
                                    "function": {
                                        "name": "interact_with_terminal",
                                        "arguments": json.dumps(
                                            {
                                                "action": "open",
                                                "command": sys.executable,
                                                "args": ["-i", "-q"],
                                            }
                                        ),
                                    },
                                }
                            ]
                        }
                    }
                ]
            }
        elif turn_counter == 2:
            # Extract session_id from tool observation message
            obs_msgs = [m for m in payload.get("messages", []) if m.get("role") == "tool"]
            assert obs_msgs, "Expected tool observation from Turn 1"
            active_list = default_mgr.list_sessions()
            assert len(active_list) == 1
            live_sid = active_list[0]["session_id"]
            created_sids.append(live_sid)
            yield {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call_pty_send",
                                    "type": "function",
                                    "function": {
                                        "name": "interact_with_terminal",
                                        "arguments": json.dumps(
                                            {
                                                "action": "send",
                                                "session_id": live_sid,
                                                "text": "print('ORCH_OK_' + str(99))",
                                                "keys": ["Enter"],
                                            }
                                        ),
                                    },
                                }
                            ]
                        }
                    }
                ]
            }
        else:
            # Session is still alive during Turn 3 before run finishes, deliberately left open by model
            assert default_mgr.has_active_sessions() is True
            tool_contents = " ".join(
                str(m.get("content", ""))
                for m in payload.get("messages", [])
                if m.get("role") == "tool"
            )
            assert "ORCH_OK_99" in tool_contents
            yield {"choices": [{"delta": {"content": "Interactive session task completed."}}]}

    orch = NativeOrchestrator(
        tool_registry=registry,
        stream_provider=_mock_stream,
    )
    orch.execution_policy_config = ExecutionPolicyConfig(policy_mode="autopilot")

    out_chunks: List[Dict[str, Any]] = []
    async for chunk in orch.generate_stream(
        {"messages": [{"role": "user", "content": "Run an interactive python3 -i TUI session"}]}
    ):
        out_chunks.append(chunk)

    assert len(created_sids) == 1
    # NativeOrchestrator root finally cleanup must have closed all PTY sessions automatically
    assert default_mgr.has_active_sessions() is False
    assert default_mgr.list_sessions() == []

    # Also verify orchestrator.cancel() tears down any active PTY session immediately
    cancel_snap = await default_mgr.open_session(sys.executable, args=["-i", "-q"])
    assert default_mgr.has_active_sessions() is True
    orch.cancel("user_aborted")
    assert default_mgr.has_active_sessions() is False
    _ = cancel_snap
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_get_default_pty_manager_and_isolated_orchestrator_manager() -> None:
    """get_default_pty_manager returns the shared manager while custom-injected managers stay isolated."""
    shared = get_default_pty_manager()
    assert shared is get_default_pty_session_manager()

    isolated = PTYSessionManager()
    orch_shared = NativeOrchestrator()
    assert orch_shared.pty_session_manager is shared

    orch_custom = NativeOrchestrator(pty_session_manager=isolated)
    assert orch_custom.pty_session_manager is isolated

    shared_snap = await shared.open_session(sys.executable, args=["-i", "-q"])
    isolated_snap = await isolated.open_session(sys.executable, args=["-i", "-q"])
    try:
        # Closing custom orchestrator only tears down its injected manager
        orch_custom.close()
        assert isolated.list_sessions() == []
        assert len(shared.list_sessions()) == 1
        assert shared.list_sessions()[0]["session_id"] == shared_snap["session_id"]
        _ = isolated_snap
    finally:
        shared.close_all()
        isolated.close_all()


@pytest.mark.asyncio
async def test_wait_for_delayed_prompt_on_open_and_send() -> None:
    """open/send block until a delayed multi-stage TUI prompt renders."""
    mgr = PTYSessionManager()
    tool = InteractWithTerminalTool(session_manager=mgr)
    try:
        script = (
            "import sys, time\n"
            "print('banner')\n"
            "sys.stdout.flush()\n"
            "time.sleep(0.25)\n"
            "print('READY>')\n"
            "sys.stdout.flush()\n"
            "line = sys.stdin.readline()\n"
            "print('GOT:' + line.strip())\n"
            "sys.stdout.flush()\n"
            "time.sleep(0.25)\n"
            "print('DONE>')\n"
            "sys.stdout.flush()\n"
            "time.sleep(10)\n"
        )
        opened = await tool.execute(
            {
                "action": "open",
                "command": sys.executable,
                "args": ["-u", "-c", script],
                "wait_for": "READY>",
                "timeout": 3.0,
                "cols": 100,
                "rows": 30,
            }
        )
        assert opened.success is True, opened.error
        assert opened.output["matched"] is True
        assert opened.output["wait_for"] == "READY>"
        assert "READY>" in opened.output["screen_text"]
        sid = opened.output["session_id"]

        sent = await tool.execute(
            {
                "action": "send",
                "session_id": sid,
                "text": "hello\n",
                "wait_for": "GOT:hello",
                "timeout": 3.0,
            }
        )
        assert sent.success is True, sent.error
        assert sent.output["matched"] is True
        assert "GOT:hello" in sent.output["screen_text"]
    finally:
        mgr.close_all()


@pytest.mark.asyncio
async def test_wait_for_regex_dynamic_prompt_and_invalid_pattern() -> None:
    """wait_regex matches dynamic prompts and rejects malformed patterns cleanly."""
    mgr = PTYSessionManager()
    tool = InteractWithTerminalTool(session_manager=mgr)
    try:
        opened = await tool.execute(
            {
                "action": "open",
                "command": sys.executable,
                "args": ["-u", "-c", "import time\nprint('step-7>')\ntime.sleep(10)\n"],
                "wait_for": r"step-\d+>",
                "wait_regex": True,
                "timeout": 3.0,
            }
        )
        assert opened.success is True, opened.error
        assert opened.output["matched"] is True
        assert "step-7>" in opened.output["screen_text"]

        invalid = await tool.execute(
            {
                "action": "read",
                "session_id": opened.output["session_id"],
                "wait_for": "[unterminated",
                "wait_regex": True,
                "timeout": 0.5,
            }
        )
        assert invalid.success is False
        assert "Invalid wait_regex" in invalid.error
    finally:
        mgr.close_all()


@pytest.mark.asyncio
async def test_wait_for_timeout_returns_unmatched_without_leaking_fds() -> None:
    """A wait_for timeout returns matched=False promptly and leaves the session usable."""
    mgr = PTYSessionManager()
    tool = InteractWithTerminalTool(session_manager=mgr)
    try:
        t0 = time.perf_counter()
        opened = await tool.execute(
            {
                "action": "open",
                "command": sys.executable,
                "args": ["-u", "-c", "import time\nprint('booted')\ntime.sleep(10)\n"],
                "wait_for": "NEVER-APPEARS>",
                "timeout": 0.35,
            }
        )
        elapsed = time.perf_counter() - t0
        assert opened.success is True, opened.error
        assert opened.output["matched"] is False
        assert opened.output["wait_for"] == "NEVER-APPEARS>"
        assert elapsed < 3.0

        sid = opened.output["session_id"]
        read_back = await tool.execute(
            {"action": "read", "session_id": sid, "timeout": 0.2}
        )
        assert read_back.success is True, read_back.error
        assert "booted" in read_back.output["screen_text"]
        assert "matched" not in read_back.output
    finally:
        mgr.close_all()
    assert mgr.list_sessions() == []


@pytest.mark.asyncio
async def test_pty_transcript_ring_buffer_records_events_and_honors_maxlen() -> None:
    """get_transcript records open/send/resize in order, honors limit & maxlen=200, and raises KeyError when unknown."""
    mgr = PTYSessionManager()
    try:
        opened = await mgr.open_session(
            sys.executable,
            args=["-i", "-q"],
            cols=90,
            rows=25,
        )
        sid = opened["session_id"]
        await mgr.send(sid, text="x = 1", keys=["Enter"])
        await mgr.resize(sid, cols=100, rows=30)
        await mgr.send(sid, text="print('LOG_TEST_' + str(x))", keys=["Enter"])

        transcript = mgr.get_transcript(sid)
        assert [e["event"] for e in transcript] == ["open", "send", "resize", "send"]
        assert "cols" in transcript[0] and transcript[0]["cols"] == 90
        assert "x = 1" in transcript[1]["detail"]
        assert "100x30" in transcript[2]["detail"]
        assert "LOG_TEST_1" in transcript[3]["summary"]
        assert all("timestamp" in e for e in transcript)

        # Verify limit slicing
        last_two = mgr.get_transcript(sid, limit=2)
        assert [e["event"] for e in last_two] == ["resize", "send"]

        # Verify bounded deque(maxlen=200)
        for i in range(210):
            mgr._record_transcript_event(sid, "send", detail=f"ev_{i}", summary=f"sum_{i}")
        bounded = mgr.get_transcript(sid, limit=500)
        assert len(bounded) == 200
        assert bounded[-1]["detail"] == "ev_209"
        assert bounded[0]["detail"] == "ev_10"

        # Unknown session raises KeyError (and PTYSessionNotFoundError)
        with pytest.raises(KeyError):
            mgr.get_transcript("nonexistent_pty")

        mgr.close(sid)
        with pytest.raises(KeyError):
            mgr.get_transcript(sid)
    finally:
        mgr.close_all()


@pytest.mark.asyncio
async def test_pty_export_transcript_writes_markdown_at_0600(tmp_path: Path) -> None:
    """export_transcript creates <config_dir>/pty_transcripts/*.md at 0o600 with events and screen snapshot."""
    import stat

    mgr = PTYSessionManager()
    cfg_dir = tmp_path / "config" / "zelyr"
    try:
        opened = await mgr.open_session(
            sys.executable,
            args=["-i", "-q"],
            cols=88,
            rows=24,
        )
        sid = opened["session_id"]
        await mgr.send(sid, text="print('EXPORT_MARKDOWN_OK')", keys=["Enter"])
        await mgr.resize(sid, cols=96, rows=28)

        out_path = mgr.export_transcript(sid, config_dir=cfg_dir)
        assert out_path.is_file()
        assert out_path.parent == cfg_dir / "pty_transcripts"
        assert stat.S_IMODE(out_path.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(out_path.stat().st_mode) == 0o600

        text = out_path.read_text(encoding="utf-8")
        assert f"# PTY Session Transcript: {sid}" in text
        assert "**open**" in text
        assert "**send**" in text
        assert "**resize**" in text
        assert "96x28" in text
        assert "EXPORT_MARKDOWN_OK" in text
        assert "## Final Screen Snapshot" in text

        custom_path = tmp_path / "custom" / "audit.md"
        saved_custom = mgr.export_transcript(sid, output_path=custom_path)
        assert saved_custom == custom_path
        assert custom_path.is_file()
        assert stat.S_IMODE(custom_path.stat().st_mode) == 0o600

        with pytest.raises(KeyError):
            mgr.export_transcript("missing_session", config_dir=cfg_dir)
    finally:
        mgr.close_all()


@pytest.mark.asyncio
async def test_pty_distill_to_skill_creates_discoverable_skill_md_at_0600(tmp_path: Path) -> None:
    """distill_to_skill creates <config_dir>/skills/<slug>/SKILL.md at 0o600 discoverable by SkillEngine."""
    import stat

    from zelyr.engine.skills_and_memory import SkillEngine

    mgr = PTYSessionManager()
    cfg_dir = tmp_path / "config" / "zelyr"
    try:
        opened = await mgr.open_session(
            sys.executable,
            args=["-i", "-q"],
            cols=84,
            rows=24,
        )
        sid = opened["session_id"]
        await mgr.send(sid, text="print('SKILL_DISTILL_OK')", keys=["Enter"])
        await mgr.resize(sid, cols=100, rows=30)

        skill_path = mgr.distill_to_skill(sid, skill_name="Python Check!", config_dir=cfg_dir)
        assert skill_path == cfg_dir / "skills" / "python-check" / "SKILL.md"
        assert skill_path.is_file()
        assert stat.S_IMODE(skill_path.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(skill_path.stat().st_mode) == 0o600

        text = skill_path.read_text(encoding="utf-8")
        assert "name: python-check" in text
        assert "interact_with_terminal" in text
        assert "SKILL_DISTILL_OK" in text
        assert "100x30" in text

        engine = SkillEngine(config_dir=cfg_dir)
        discovered = {s.name: s for s in engine.discover()}
        assert "python-check" in discovered
        assert "SKILL_DISTILL_OK" in discovered["python-check"].body

        # Default slug when skill_name is omitted
        default_path = mgr.distill_to_skill(sid, config_dir=cfg_dir)
        assert default_path.parent.name.endswith(f"-session-{sid.removeprefix('pty_')[:8]}")
        assert default_path.is_file()

        with pytest.raises(ValueError):
            mgr.distill_to_skill(sid, skill_name="!!!", config_dir=cfg_dir)
    finally:
        mgr.close_all()


@pytest.mark.asyncio
async def test_pty_send_sync_handles_text_and_ctrl_c_when_loop_running() -> None:
    """PTYSessionManager.send_sync works safely even inside a running event loop and handles Ctrl+C."""
    mgr = PTYSessionManager()
    try:
        opened = await mgr.open_session(
            sys.executable,
            args=["-i", "-q"],
            cols=90,
            rows=24,
        )
        sid = opened["session_id"]
        snap1 = mgr.send_sync(sid, text="print('SYNC_OK_' + str(2 + 3))", keys=["Enter"], timeout=2.0)
        assert "SYNC_OK_5" in snap1["screen_text"]

        snap2 = mgr.send_sync(sid, keys=["Ctrl+C"], timeout=1.0)
        assert "KeyboardInterrupt" in snap2["screen_text"]
    finally:
        mgr.close_all()


def test_pty_open_session_sync_across_event_loops() -> None:
    """PTYSessionManager.open_session_sync opens live sessions with or without a running loop."""
    import asyncio
    import sys
    from zelyr.engine.pty_sessions import PTYSessionManager

    mgr = PTYSessionManager()
    try:
        snap1 = mgr.open_session_sync(
            sys.executable,
            args=["-i", "-q"],
            cols=100,
            rows=30,
            wait_for=">>>",
        )
        sid1 = snap1["session_id"]
        assert snap1["alive"] is True
        assert snap1["cols"] == 100
        assert snap1["rows"] == 30
        out1 = mgr.send_sync(
            sid1,
            text="print('SYNC_OPEN_NO_LOOP')",
            keys=["Enter"],
            wait_for="SYNC_OPEN_NO_LOOP",
        )
        assert "SYNC_OPEN_NO_LOOP" in out1["screen_text"]

        async def _open_inside_loop() -> dict[str, object]:
            return mgr.open_session_sync(
                sys.executable,
                args=["-i", "-q"],
                wait_for=">>>",
            )

        snap2 = asyncio.run(_open_inside_loop())
        sid2 = str(snap2["session_id"])
        assert sid2 != sid1
        assert snap2["alive"] is True
        out2 = mgr.send_sync(
            sid2,
            text="print('SYNC_OPEN_RUNNING_LOOP')",
            keys=["Enter"],
            wait_for="SYNC_OPEN_RUNNING_LOOP",
        )
        assert "SYNC_OPEN_RUNNING_LOOP" in out2["screen_text"]
    finally:
        mgr.close_all()


def test_pty_session_alias_validation_operations_and_distill(tmp_path: Path) -> None:
    """Named PTY sessions resolve interchangeably with session_id across all manager operations."""
    import asyncio
    import sys
    import pytest
    from zelyr.engine.pty_sessions import PTYSessionManager, PTYSessionNotFoundError

    mgr = PTYSessionManager()
    try:
        with pytest.raises(ValueError, match="Invalid session name"):
            mgr.open_session_sync(sys.executable, args=["-i", "-q"], name="bad name!")

        snap = mgr.open_session_sync(
            sys.executable,
            args=["-i", "-q"],
            name="worker-shell",
            wait_for=">>>",
        )
        canonical_sid = snap["session_id"]
        assert snap["name"] == "worker-shell"

        listed = mgr.list_sessions()
        assert len(listed) == 1
        assert listed[0]["session_id"] == canonical_sid
        assert listed[0]["name"] == "worker-shell"

        with pytest.raises(ValueError, match="already uses name"):
            mgr.open_session_sync(sys.executable, args=["-i", "-q"], name="worker-shell")

        sent = mgr.send_sync(
            "worker-shell",
            text="print('ALIAS_SYNC_OK')",
            keys=["Enter"],
            wait_for="ALIAS_SYNC_OK",
        )
        assert sent["session_id"] == canonical_sid
        assert sent["name"] == "worker-shell"
        assert "ALIAS_SYNC_OK" in sent["screen_text"]

        read_snap = mgr.read_sync("worker-shell")
        assert read_snap["session_id"] == canonical_sid

        resized = asyncio.run(mgr.resize("worker-shell", cols=90, rows=24))
        assert resized["cols"] == 90
        assert resized["rows"] == 24

        transcript = mgr.get_transcript("worker-shell", limit=20)
        assert any(ev.get("event") == "open" for ev in transcript)
        assert any(ev.get("event") == "resize" for ev in transcript)

        md_path = mgr.export_transcript("worker-shell", config_dir=tmp_path)
        assert md_path.is_file()

        skill_path = mgr.distill_to_skill("worker-shell", config_dir=tmp_path)
        assert skill_path == tmp_path / "skills" / "worker-shell" / "SKILL.md"
        assert skill_path.is_file()
        assert "name: worker-shell" in skill_path.read_text(encoding="utf-8")

        closed = mgr.close("worker-shell")
        assert closed["session_id"] == canonical_sid
        assert mgr.list_sessions() == []

        with pytest.raises(PTYSessionNotFoundError):
            mgr.read_sync("worker-shell")

        # Alias can be reused cleanly after closing the previous session.
        reopened = mgr.open_session_sync(
            sys.executable,
            args=["-i", "-q"],
            name="worker-shell",
            wait_for=">>>",
        )
        assert reopened["name"] == "worker-shell"
        assert reopened["session_id"] != canonical_sid
    finally:
        mgr.close_all()


@pytest.mark.asyncio
async def test_interact_with_terminal_named_session_alias() -> None:
    """interact_with_terminal opens with `name` and accepts alias as `session_id`."""
    import sys
    from zelyr.engine.pty_sessions import PTYSessionManager
    from zelyr.tools.pty_terminal import InteractWithTerminalTool

    mgr = PTYSessionManager()
    tool = InteractWithTerminalTool(session_manager=mgr)
    assert "name" in tool.schema["properties"]
    try:
        opened = await tool.execute(
            {
                "action": "open",
                "command": sys.executable,
                "args": ["-i", "-q"],
                "name": "tui-app",
                "wait_for": ">>>",
            }
        )
        assert opened.success is True, opened.error
        assert opened.output["name"] == "tui-app"

        sent = await tool.execute(
            {
                "action": "send",
                "session_id": "tui-app",
                "text": "print('TOOL_ALIAS_PING')",
                "keys": ["Enter"],
                "wait_for": "TOOL_ALIAS_PING",
            }
        )
        assert sent.success is True, sent.error
        assert "TOOL_ALIAS_PING" in sent.output["screen_text"]

        read_res = await tool.execute({"action": "read", "session_id": "tui-app"})
        assert read_res.success is True

        resize_res = await tool.execute(
            {"action": "resize", "session_id": "tui-app", "cols": 88, "rows": 26}
        )
        assert resize_res.success is True
        assert resize_res.output["cols"] == 88

        close_res = await tool.execute({"action": "close", "session_id": "tui-app"})
        assert close_res.success is True
        assert mgr.list_sessions() == []
    finally:
        mgr.close_all()


def test_pty_session_manager_resize_sync_updates_dimensions_and_rejects_unknown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PTYSessionManager.resize_sync() updates cols/rows synchronously by ID or alias."""
    from zelyr.engine.pty_sessions import PTYSessionError

    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(tmp_path / "config" / "zelyr"))
    mgr = PTYSessionManager()
    try:
        opened = mgr.open_session_sync(
            sys.executable,
            args=["-i", "-q"],
            name="resize-sync-demo",
            cols=80,
            rows=24,
            wait_for=">>>",
        )
        sid = opened["session_id"]
        assert opened["cols"] == 80
        assert opened["rows"] == 24

        resized = mgr.resize_sync("resize-sync-demo", 132, 42)
        assert resized["session_id"] == sid
        assert resized["cols"] == 132
        assert resized["rows"] == 42

        read_after = mgr.read_sync(sid)
        assert read_after["cols"] == 132
        assert read_after["rows"] == 42

        with pytest.raises(PTYSessionError):
            mgr.resize_sync("does-not-exist", 100, 30)
    finally:
        mgr.close_all()


def test_parse_pty_send_command_supports_keys_sequence_and_rejects_malformed() -> None:
    """parse_pty_send_command() supports --keys Key1,Key2,... and rejects empty key tokens."""
    from zelyr.engine.pty_sessions import parse_pty_send_command

    sid, text, keys = parse_pty_send_command("menu-tui --keys Down,Down,Enter")
    assert sid == "menu-tui"
    assert text is None
    assert keys == ["Down", "Down", "Enter"]

    sid2, text2, keys2 = parse_pty_send_command("menu-tui --keys=Tab,Ctrl+L")
    assert sid2 == "menu-tui"
    assert text2 is None
    assert keys2 == ["Tab", "Ctrl+L"]

    sid3, text3, keys3 = parse_pty_send_command("menu-tui --key Up --keys Down,Enter")
    assert sid3 == "menu-tui"
    assert text3 is None
    assert keys3 == ["Up", "Down", "Enter"]

    for bad in (
        "menu-tui --keys Down,,Enter",
        "menu-tui --keys ,Enter",
        "menu-tui --keys= ",
        "menu-tui --keys",
    ):
        with pytest.raises(ValueError):
            parse_pty_send_command(bad)


def test_distill_to_skill_serializes_redacted_cached_trajectory_and_parses_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """distill_to_skill() writes 0o600 SKILL.md with Goal/Steps/Verification and redacted Cached Trajectory."""
    import stat
    from zelyr.engine.skills_and_memory import parse_cached_trajectory

    cfg_dir = tmp_path / "config" / "zelyr"
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(cfg_dir))
    mgr = PTYSessionManager()
    try:
        mgr.open_session_sync(
            sys.executable,
            args=["-i", "-q", "-", "--password", "hunter2-cli", "--token=tok_arg_secret"],
            name="secret-trajectory-demo",
            wait_for=">>>",
        )
        mgr.send_sync(
            "secret-trajectory-demo",
            text="print('TOKEN=topsecret123 API_KEY=ak_live_999 SECRET=xyz --password=inlinepass OK_MARK')",
            keys=["Enter"],
            wait_for="OK_MARK",
        )
        mgr.resize_sync("secret-trajectory-demo", 110, 32)

        skill_path = mgr.distill_to_skill(
            "secret-trajectory-demo",
            skill_name="secure-traj-skill",
            config_dir=cfg_dir,
        )
        assert skill_path.is_file()
        assert stat.S_IMODE(skill_path.stat().st_mode) == 0o600
        raw_md = skill_path.read_text(encoding="utf-8")

        for heading in ("## Goal", "## Steps", "## Verification", "## Cached Trajectory"):
            assert heading in raw_md

        # Secrets must never leak into SKILL.md or trajectory JSON.
        for leak in ("hunter2-cli", "tok_arg_secret", "topsecret123", "ak_live_999", "inlinepass"):
            assert leak not in raw_md
        assert "[REDACTED]" in raw_md

        traj = parse_cached_trajectory(raw_md)
        assert len(traj) >= 3
        actions = [step.get("action") for step in traj]
        assert actions[0] == "open"
        assert "send" in actions
        assert "resize" in actions
        send_steps = [s for s in traj if s.get("action") == "send"]
        assert send_steps[0]["keys"] == ["Enter"]
        assert "TOKEN=[REDACTED]" in send_steps[0]["inputs"]
        assert "API_KEY=[REDACTED]" in send_steps[0]["inputs"]
        assert "--password=[REDACTED]" in send_steps[0]["inputs"]
        assert "OK_MARK" in send_steps[0].get("expected", "")
    finally:
        mgr.close_all()


def test_pty_render_text_delegates_to_native_accel_strip_ansi(monkeypatch):
    from zelyr.engine import native_accel
    from zelyr.engine.pty_sessions import BuiltinVT100Screen, _strip_ansi_clean

    calls = []
    orig = native_accel.strip_ansi_sequences

    def _spy(text: str) -> str:
        calls.append(text)
        return orig(text)

    monkeypatch.setattr(native_accel, "strip_ansi_sequences", _spy)
    assert _strip_ansi_clean("\x1b[32mgreen\x1b[0m \x1b]0;title\x07ok") == "green ok"
    assert len(calls) == 1

    scr = BuiltinVT100Screen(cols=40, rows=5)
    scr.feed("hello world")
    assert "hello world" in scr.render_text()
    assert len(calls) == 2
