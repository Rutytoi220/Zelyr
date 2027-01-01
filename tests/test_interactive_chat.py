"""Comprehensive test suite for Interactive Streaming REPL and Session Persistence (zelyr chat).

Covers:
1. Multi-turn session persistence and lifecycle (SessionManager CRUD, schema migration, tokens).
2. Session resumption parity with orchestrator conversational payload reconstruction.
3. Slash command parsing and dispatching (/help, /effort, /session, /tools, /routine, /memory, /clear, /exit).
4. In-flight turn interruption containment (Ctrl+C preserves context and keeps REPL alive).
5. Provider and network error containment (Ollama unreachable, inference timeouts).
6. CLI subcommand interface (zelyr chat --list, --delete, --new, --model).
7. Startup latency invariance and lazy import boundaries (<100ms for --version / --help).
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from zelyr.cli.main import cmd_chat
from zelyr.memory.sessions import SessionDatabase, SessionManager


class TestSessionPersistence:
    """Tests for multi-turn session persistence and lifecycle in SessionManager."""

    def test_session_manager_create_and_get(self, tmp_path: Path):
        """Create a new session, verify retrieval of metadata and default turn count."""
        db_file = tmp_path / "test_sessions.db"
        mgr = SessionManager(db_file)

        sid = mgr.create_session(title="Unit Test Session", model_name="qwen2.5-coder:7b")
        assert sid is not None

        sess = mgr.get_session(sid)
        assert sess is not None
        assert sess["session_id"] == sid
        assert sess["title"] == "Unit Test Session"
        assert sess["model_name"] == "qwen2.5-coder:7b"
        assert sess["message_count"] == 0
        assert isinstance(sess["created_at"], float)
        assert isinstance(sess["updated_at"], float)

    def test_session_manager_append_and_retrieve_messages(self, tmp_path: Path):
        """Append user, assistant (with tool calls), and tool turns and retrieve chronological history."""
        db_file = tmp_path / "test_sessions.db"
        mgr = SessionManager(db_file)

        sid = mgr.create_session(title="Chat Flow")

        # Turn 1: User
        mgr.append_message(sid, "user", "What is the system uptime?")
        # Turn 2: Assistant with tool call
        tool_call_payload = [{"name": "system_info", "arguments": {"metric": "uptime"}}]
        mgr.append_message(sid, "assistant", "Checking uptime...", tool_calls=tool_call_payload)
        # Turn 3: Assistant final answer
        mgr.append_message(sid, "assistant", "System uptime is 42 hours.")

        sess = mgr.get_session(sid)
        assert sess["message_count"] == 3

        msgs = mgr.get_messages(sid)
        assert len(msgs) == 3
        assert msgs[0]["role"] == "user"
        assert msgs[0]["content"] == "What is the system uptime?"
        assert msgs[0]["tool_calls"] is None

        assert msgs[1]["role"] == "assistant"
        assert msgs[1]["content"] == "Checking uptime..."
        assert msgs[1]["tool_calls"] == tool_call_payload

        assert msgs[2]["role"] == "assistant"
        assert msgs[2]["content"] == "System uptime is 42 hours."

    def test_session_manager_list_ordering(self, tmp_path: Path):
        """List sessions ordered by updated_at descending."""
        db_file = tmp_path / "test_sessions.db"
        mgr = SessionManager(db_file)

        s1 = mgr.create_session(title="Session One")
        time.sleep(0.01)
        s2 = mgr.create_session(title="Session Two")
        time.sleep(0.01)

        # Update s1 by adding a message so its updated_at becomes newer than s2
        mgr.append_message(s1, "user", "Activity in session one")

        sessions = mgr.list_sessions(limit=10)
        assert len(sessions) >= 2
        # s1 should be first because it was updated most recently
        assert sessions[0]["session_id"] == s1
        assert sessions[1]["session_id"] == s2
        assert sessions[0]["message_count"] == 1
        assert sessions[1]["message_count"] == 0

    def test_session_manager_clear_and_delete(self, tmp_path: Path):
        """Test clearing messages while preserving container, and full deletion."""
        db_file = tmp_path / "test_sessions.db"
        mgr = SessionManager(db_file)

        sid = mgr.create_session(title="Temporary Session")
        mgr.append_message(sid, "user", "Hello")
        mgr.append_message(sid, "assistant", "Hi there")

        assert len(mgr.get_messages(sid)) == 2

        # Clear session
        cleared = mgr.clear_session(sid)
        assert cleared is True
        assert len(mgr.get_messages(sid)) == 0

        # Session record still exists
        sess = mgr.get_session(sid)
        assert sess is not None
        assert sess["message_count"] == 0

        # Delete session
        deleted = mgr.delete_session(sid)
        assert deleted is True
        assert mgr.get_session(sid) is None
        assert len(mgr.get_messages(sid)) == 0

        # Deleting nonexistent session returns False
        assert mgr.delete_session("nonexistent-sid") is False

    def test_session_manager_token_counting(self):
        """Verify token estimation calculation."""
        mgr = SessionManager(":memory:")
        messages = [
            {"role": "user", "content": "hello world test"},  # 3 words -> ~3.9 -> 3
            {"role": "assistant", "content": "this is a response from the model"},  # 7 words
        ]
        # Total words: 10 * 1.3 = 13 tokens
        tokens = mgr.count_tokens(messages)
        assert tokens == 13

    def test_session_manager_schema_migration(self, tmp_path: Path):
        """Verify schema migration gracefully handles older table schemas missing columns."""
        db_file = tmp_path / "legacy.db"
        # Create legacy table schema without updated_at and model_name
        conn = sqlite3.connect(db_file)
        conn.execute(
            """
            CREATE TABLE sessions (
                session_id TEXT PRIMARY KEY,
                title TEXT,
                created_at REAL,
                message_history TEXT
            )
            """
        )
        conn.execute(
            "INSERT INTO sessions VALUES (?, ?, ?, ?)",
            ("legacy_1", "Legacy Chat", 1000.0, '[{"role":"user","content":"legacy hello"}]'),
        )
        conn.commit()
        conn.close()

        # Initialize SessionManager on legacy DB - should perform ALTER TABLE
        mgr = SessionManager(db_file)
        sess = mgr.get_session("legacy_1")
        assert sess is not None
        assert sess["title"] == "Legacy Chat"
        assert sess["message_count"] == 1

        # Appending message to migrated DB works cleanly
        mgr.append_message("legacy_1", "assistant", "Legacy reply")
        msgs = mgr.get_messages("legacy_1")
        assert len(msgs) == 2


class TestInteractiveReplCommands:
    """Tests for REPL slash command dispatching and user interactions."""

    @pytest.fixture
    def mock_repl(self, tmp_path: Path, monkeypatch):
        """Create a headless InlineRepl instance with mocked dependencies."""
        monkeypatch.setattr("zelyr.cli.repl.ensure_ollama_running", lambda *args, **kwargs: True)
        from zelyr.cli.repl import InlineRepl

        db_file = tmp_path / "repl_test.db"
        with patch("zelyr.memory.sessions._zelyr_data_dir", return_value=tmp_path):
            repl = InlineRepl(session_id="test-repl-session")
            repl.session_mgr = SessionManager(db_file)
            repl.session_id = repl.session_mgr.create_session("test-repl-session", title="Test Repl")
            yield repl

    def test_command_exit_and_quit(self, mock_repl):
        """Slash commands /exit and /quit should signal loop termination."""
        assert mock_repl.is_running is True
        res = mock_repl.handle_command("/exit")
        assert res is True
        assert mock_repl.is_running is False

        mock_repl.is_running = True
        res = mock_repl.handle_command("/quit")
        assert res is True
        assert mock_repl.is_running is False

    def test_command_help(self, mock_repl):
        """Slash command /help should display reference table and return True."""
        res = mock_repl.handle_command("/help")
        assert res is True

    def test_command_effort(self, mock_repl):
        """Slash command /effort should update active reasoning effort tier."""
        res = mock_repl.handle_command("/effort ultra")
        assert res is True
        assert getattr(mock_repl.config, "effort_tier", None) == "ultra"

        # Querying current effort
        res = mock_repl.handle_command("/effort")
        assert res is True

    def test_command_session_management(self, mock_repl):
        """Slash command /session should inspect, switch, and create sessions."""
        # Query active session info
        res = mock_repl.handle_command("/session")
        assert res is True

        # Create new session via /session new
        old_sid = mock_repl.session_id
        res = mock_repl.handle_command("/session new")
        assert res is True
        assert mock_repl.session_id != old_sid

        # Switch to custom session ID
        res = mock_repl.handle_command("/session dev-work")
        assert res is True
        assert mock_repl.session_id == "dev-work"
        assert mock_repl.session_mgr.get_session("dev-work") is not None

    def test_command_tools_listing(self, mock_repl):
        """Slash command /tools should enumerate built-in and dynamic tools."""
        res = mock_repl.handle_command("/tools")
        assert res is True

    def test_command_routine_inspection(self, mock_repl):
        """Slash command /routine should query scheduled background tasks without error."""
        res = mock_repl.handle_command("/routine")
        assert res is True

    def test_command_memory_subcommands(self, mock_repl, monkeypatch):
        """Slash command /memory should support list, add, and query."""
        mock_add = MagicMock(return_value=True)
        mock_list = MagicMock(return_value=[{"id": 1, "fact": "Antigravity active", "created_at": time.time()}])
        monkeypatch.setattr("zelyr.memory.semantic.add_memory", mock_add)
        monkeypatch.setattr("zelyr.memory.semantic.get_all_memories", mock_list)

        assert mock_repl.handle_command("/memory list") is True
        assert mock_repl.handle_command("/memory add User prefers Python 3.11") is True
        mock_add.assert_called_with("User prefers Python 3.11")

    def test_command_clear(self, mock_repl):
        """Slash command /clear resets conversational context window with a fresh session."""
        mock_repl.session_mgr.append_message(mock_repl.session_id, "user", "Previous context")
        old_sid = mock_repl.session_id

        res = mock_repl.handle_command("/clear")
        assert res is True
        assert mock_repl.session_id != old_sid


class TestReplBannerBranding:
    """The inline REPL banner must carry canonical Zelyr branding."""

    def test_banner_constant_is_zelyr_not_axiom(self):
        from zelyr.cli.repl import BANNER

        assert "AXIOM" not in BANNER.upper()
        assert "Local-First AI Orchestrator" not in BANNER
        assert "Zelyr" in BANNER
        # Exact ZELYR ASCII-art rows.
        for row in (
            ' _____  _____  _     __   __ ____',
            '|__  / | ____|| |    \\ \\ / /|  _ \\',
            '  / /  |  _|  | |     \\ V / | |_) |',
            ' / /_  | |___ | |___   | |  |  _ <',
            '/____| |_____||_____|  |_|  |_| \\_\\',
        ):
            assert row in BANNER

    def test_print_banner_output_has_no_axiom(self, tmp_path: Path, monkeypatch):
        monkeypatch.setattr("zelyr.cli.repl.ensure_ollama_running", lambda *a, **k: True)
        from zelyr.cli.repl import InlineRepl, console

        with patch("zelyr.memory.sessions._zelyr_data_dir", return_value=tmp_path):
            repl = InlineRepl(session_id="banner-session")
        with console.capture() as cap:
            repl.print_banner()
        out = cap.get()
        assert "Zelyr" in out
        assert "AXIOM" not in out.upper()


class TestModelSelection:
    """/model direct switching and arrow-key picker behavior."""

    @pytest.fixture
    def repl(self, tmp_path: Path, monkeypatch):
        monkeypatch.setattr("zelyr.cli.repl.ensure_ollama_running", lambda *a, **k: True)
        from zelyr.cli.repl import InlineRepl

        with patch("zelyr.memory.sessions._zelyr_data_dir", return_value=tmp_path):
            r = InlineRepl(session_id="model-session")
            r.session_mgr = SessionManager(tmp_path / "model_test.db")
            r.session_id = r.session_mgr.create_session(
                "model-session", title="Model", model_name="old-model:1b"
            )
            # Never write the real user config from tests.
            monkeypatch.setattr(r.config, "ollama_model", "old-model:1b")
            monkeypatch.setattr(r.config, "save", MagicMock())
            yield r

    @staticmethod
    def _pty_pick(monkeypatch, keys: bytes, models, active):
        """Run select_model_interactive against a real pty fed with ``keys``."""
        import pty

        from zelyr.cli import repl as repl_mod

        master, slave = pty.openpty()
        import termios, tty
        tty.setraw(slave, termios.TCSANOW)
        stdin = os.fdopen(slave, "r", closefd=True)
        monkeypatch.setattr(sys, "stdin", stdin)
        monkeypatch.setattr(sys, "stdout", open(os.devnull, "w"))
        try:
            # Whole sequence arrives in a single write, like a real terminal.
            os.write(master, keys)
            return repl_mod.select_model_interactive(models, active)
        finally:
            stdin.close()
            os.close(master)

    def test_arrow_down_then_enter_selects_next_model(self, monkeypatch):
        models = ["a:1b", "b:3b", "c:7b"]
        assert self._pty_pick(monkeypatch, b"\x1b[B\r", models, "a:1b") == "b:3b"

    def test_arrow_up_wraps_and_application_mode_arrows(self, monkeypatch):
        models = ["a:1b", "b:3b", "c:7b"]
        assert self._pty_pick(monkeypatch, b"\x1b[A\r", models, "a:1b") == "c:7b"
        assert self._pty_pick(monkeypatch, b"\x1bOB\x1bOB\r", models, "a:1b") == "c:7b"

    def test_modified_arrow_sequence_is_not_cancel(self, monkeypatch):
        models = ["a:1b", "b:3b"]
        assert self._pty_pick(monkeypatch, b"\x1b[1;5B\r", models, "a:1b") == "b:3b"

    def test_standalone_escape_cancel(self, monkeypatch):
        models = ["a:1b", "b:3b"]
        assert self._pty_pick(monkeypatch, b"\x1b", models, "a:1b") is None

    def test_ctrl_c_cancel(self, monkeypatch):
        models = ["a:1b", "b:3b"]
        assert self._pty_pick(monkeypatch, b"\x03", models, "a:1b") is None

    def test_non_tty_fallback_numbered_prompt(self, monkeypatch):
        from zelyr.cli import repl as repl_mod

        models = ["a:1b", "b:3b"]
        monkeypatch.setattr(repl_mod.sys, "stdin", MagicMock(isatty=lambda: False))
        monkeypatch.setattr(repl_mod.sys, "stdout", open(os.devnull, "w"))
        with patch("builtins.input", return_value="2"):
            assert repl_mod.select_model_interactive(models, "a:1b") == "b:3b"
        with patch("builtins.input", return_value="custom:9b"):
            assert repl_mod.select_model_interactive(models, "a:1b") == "custom:9b"
        with patch("builtins.input", return_value=""):
            assert repl_mod.select_model_interactive(models, "a:1b") is None

    def test_model_direct_argument_updates_config_and_session(self, repl):
        assert repl.handle_command("/model qwen2.5-coder:7b") is True
        assert repl.config.ollama_model == "qwen2.5-coder:7b"
        assert repl.session_mgr.get_session(repl.session_id)["model_name"] == "qwen2.5-coder:7b"
        repl.config.save.assert_called()

    def test_model_picker_selection_updates_session(self, repl):
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"models": [{"name": "old-model:1b"}, {"name": "new-model:3b"}]}
        client = MagicMock()
        client.__enter__.return_value.get.return_value = resp
        with patch("httpx.Client", return_value=client), patch(
            "zelyr.cli.repl.select_model_interactive", return_value="new-model:3b"
        ) as picker:
            assert repl.handle_command("/model") is True
        picker.assert_called_once_with(["old-model:1b", "new-model:3b"], "old-model:1b")
        assert repl.config.ollama_model == "new-model:3b"
        assert repl.session_mgr.get_session(repl.session_id)["model_name"] == "new-model:3b"

    def test_model_picker_cancel_leaves_model_unchanged(self, repl):
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"models": [{"name": "old-model:1b"}, {"name": "new-model:3b"}]}
        client = MagicMock()
        client.__enter__.return_value.get.return_value = resp
        with patch("httpx.Client", return_value=client), patch(
            "zelyr.cli.repl.select_model_interactive", return_value=None
        ):
            assert repl.handle_command("/model") is True
        assert repl.config.ollama_model == "old-model:1b"
        assert repl.session_mgr.get_session(repl.session_id)["model_name"] == "old-model:1b"


class TestChatStreamingAndInterruption:
    """Tests for streaming token generation, interruption handling, and error containment."""

    @pytest.mark.asyncio
    async def test_session_resumption_orchestrator_payload(self, tmp_path: Path, monkeypatch):
        """Ensure stream_response reconstructs prior multi-turn context into orchestrator payload."""
        monkeypatch.setattr("zelyr.cli.repl.ensure_ollama_running", lambda *args, **kwargs: True)
        from zelyr.cli.repl import InlineRepl

        db_file = tmp_path / "resume_test.db"
        repl = InlineRepl(session_id="resume-sid")
        repl.session_mgr = SessionManager(db_file)
        repl.session_id = repl.session_mgr.create_session("resume-sid", title="Resumed")

        # Seed prior messages
        repl.session_mgr.append_message("resume-sid", "user", "First question")
        repl.session_mgr.append_message("resume-sid", "assistant", "First answer")

        captured_payload = {}

        async def mock_generate_stream(payload):
            nonlocal captured_payload
            captured_payload = payload
            yield {"choices": [{"delta": {"content": "Second answer"}}]}

        repl.orchestrator.generate_stream = mock_generate_stream

        await repl.stream_response("Second question")

        assert captured_payload.get("session_id") == "resume-sid"
        messages = captured_payload.get("messages", [])
        assert len(messages) == 3
        assert messages[0] == {"role": "user", "content": "First question"}
        assert messages[1] == {"role": "assistant", "content": "First answer"}
        assert messages[2] == {"role": "user", "content": "Second question"}

        # Verify assistant response was saved
        history = repl.session_mgr.get_messages("resume-sid")
        assert len(history) == 4
        assert history[3]["content"] == "Second answer"

    @pytest.mark.asyncio
    async def test_turn_interruption_preserves_context(self, tmp_path: Path, monkeypatch):
        """Interruption during generation (Ctrl+C / CancelledError) preserves prior turns and leaves loop intact."""
        monkeypatch.setattr("zelyr.cli.repl.ensure_ollama_running", lambda *args, **kwargs: True)
        from zelyr.cli.repl import InlineRepl

        db_file = tmp_path / "interrupt_test.db"
        repl = InlineRepl(session_id="interrupt-sid")
        repl.session_mgr = SessionManager(db_file)
        repl.session_id = repl.session_mgr.create_session("interrupt-sid", title="Interrupt")

        # Prior turn
        repl.session_mgr.append_message("interrupt-sid", "user", "Turn 1: Stable question")
        repl.session_mgr.append_message("interrupt-sid", "assistant", "Turn 1: Stable answer")

        async def slow_stream(payload):
            await asyncio.sleep(5.0)
            yield {"choices": [{"delta": {"content": "Should not reach"}}]}

        repl.orchestrator.generate_stream = slow_stream

        # Launch stream_response and cancel it after 0.05s
        task = asyncio.create_task(repl.stream_response("Turn 2: Interrupted question"))
        await asyncio.sleep(0.05)
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

        # Prior conversation turns are 100% intact
        history = repl.session_mgr.get_messages("interrupt-sid")
        assert len(history) >= 2
        assert history[0]["content"] == "Turn 1: Stable question"
        assert history[1]["content"] == "Turn 1: Stable answer"

    @pytest.mark.asyncio
    async def test_llm_connection_error_containment(self, tmp_path: Path, monkeypatch):
        """Ensure connection failure to LLM provider emits clear diagnostic without crashing."""
        monkeypatch.setattr("zelyr.cli.repl.ensure_ollama_running", lambda *args, **kwargs: True)
        from zelyr.cli.repl import InlineRepl

        db_file = tmp_path / "err_test.db"
        repl = InlineRepl(session_id="err-sid")
        repl.session_mgr = SessionManager(db_file)
        repl.session_id = repl.session_mgr.create_session("err-sid", title="Err")

        async def fail_stream(payload):
            raise ConnectionRefusedError("[Errno 111] Connection refused: http://127.0.0.1:11434")
            yield {}

        repl.orchestrator.generate_stream = fail_stream

        # Should handle cleanly and not raise unhandled exception
        await repl.stream_response("Hello")

    @pytest.mark.asyncio
    async def test_llm_inference_timeout_containment(self, tmp_path: Path, monkeypatch):
        """Ensure inference timeout emits actionable diagnostic without crashing."""
        monkeypatch.setattr("zelyr.cli.repl.ensure_ollama_running", lambda *args, **kwargs: True)
        from zelyr.cli.repl import InlineRepl

        db_file = tmp_path / "timeout_test.db"
        repl = InlineRepl(session_id="timeout-sid")
        repl.session_mgr = SessionManager(db_file)
        repl.session_id = repl.session_mgr.create_session("timeout-sid", title="Timeout")

        async def timeout_stream(payload):
            raise TimeoutError("Model inference timeout after 60s")
            yield {}

        repl.orchestrator.generate_stream = timeout_stream

        # Should handle cleanly
        await repl.stream_response("Hello")


class TestChatCLICommands:
    """Tests for zelyr chat CLI subcommands."""

    def test_cmd_chat_list(self, tmp_path: Path, monkeypatch):
        """zelyr chat --list outputs stored conversation sessions cleanly."""
        db_file = tmp_path / "cli_list_test.db"
        mgr = SessionManager(db_file)
        mgr.create_session("sess_alpha", title="Alpha Project", model_name="qwen2.5-coder")
        mgr.create_session("sess_beta", title="Beta Project", model_name="qwen2.5-coder")

        monkeypatch.setattr("zelyr.memory.sessions._zelyr_data_dir", lambda: tmp_path)

        args = argparse.Namespace(
            list=True,
            delete=None,
            new=False,
            session=None,
            model=None,
            tui=False,
        )

        with patch("zelyr.memory.sessions.SessionManager", return_value=mgr):
            # Should format and print table without exception
            cmd_chat(args)

    def test_cmd_chat_delete(self, tmp_path: Path, monkeypatch):
        """zelyr chat --delete removes the target session record."""
        db_file = tmp_path / "cli_del_test.db"
        mgr = SessionManager(db_file)
        sid = mgr.create_session("to_delete", title="To Delete")

        args = argparse.Namespace(
            list=False,
            delete=sid,
            new=False,
            session=None,
            model=None,
            tui=False,
        )

        with patch("zelyr.memory.sessions.SessionManager", return_value=mgr):
            cmd_chat(args)

        assert mgr.get_session(sid) is None

    def test_cmd_chat_model_override(self, tmp_path: Path, monkeypatch):
        """zelyr chat --model overrides active ollama model in config."""
        mock_cfg = MagicMock()
        monkeypatch.setattr("zelyr.config.get_config", lambda: mock_cfg)

        args = argparse.Namespace(
            list=False,
            delete=None,
            new=False,
            session=None,
            model="llama3.1:8b",
            tui=False,
        )

        with patch("zelyr.cli.repl.run_repl") as mock_repl_run:
            cmd_chat(args)
            assert mock_cfg.ollama_model == "llama3.1:8b"
            mock_cfg.save.assert_called_once()
            mock_repl_run.assert_called_once()


class TestStartupInvarianceAndPerformance:
    """Verify latency and zero premature imports on fast-path CLI operations."""

    def test_startup_latency_invariance(self):
        """zelyr --version and zelyr --help must execute under 100ms."""
        env = os.environ.copy()
        env["QT_QPA_PLATFORM"] = "offscreen"
        env.pop("COV_CORE_SOURCE", None)
        env.pop("COVERAGE_PROCESS_START", None)

        cmd_version = [sys.executable, "-m", "zelyr.cli.main", "--version"]
        cmd_help = [sys.executable, "-m", "zelyr.cli.main", "--help"]

        # Warm-up run
        subprocess.run(cmd_version, capture_output=True, env=env, check=True)

        latencies = []
        for _ in range(5):
            t0 = time.perf_counter()
            res = subprocess.run(cmd_version, capture_output=True, text=True, env=env)
            latencies.append(time.perf_counter() - t0)
            assert res.returncode == 0

        min_version = min(latencies)
        target = 0.150 if (os.environ.get("CI") or os.environ.get("GITHUB_ACTIONS")) else 0.100
        assert min_version < target, f"zelyr --version took {min_version*1000:.1f}ms (target < {target*1000:.1f}ms)"

        latencies_help = []
        for _ in range(5):
            t0 = time.perf_counter()
            res = subprocess.run(cmd_help, capture_output=True, text=True, env=env)
            latencies_help.append(time.perf_counter() - t0)
            assert res.returncode == 0

        min_help = min(latencies_help)
        assert min_help < target, f"zelyr --help took {min_help*1000:.1f}ms (target < {target*1000:.1f}ms)"

    def test_zero_premature_imports_on_help(self):
        """Loading zelyr parser should never eagerly import repl or session modules."""
        code = (
            "import sys\n"
            "from zelyr.cli.main import _build_parser\n"
            "p = _build_parser()\n"
            "loaded = list(sys.modules.keys())\n"
            "assert 'zelyr.cli.repl' not in loaded, 'zelyr.cli.repl prematurely imported'\n"
            "assert 'zelyr.memory.sessions' not in loaded, 'zelyr.memory.sessions prematurely imported'\n"
        )
        res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        assert res.returncode == 0, f"Premature import detected: {res.stderr}"


class TestHeadlessRunAndToolInterception:
    """Tests for headless `zelyr run "<prompt>"` and text-leaked JSON tool call fallback interception."""

    def test_zelyr_run_ping_headless(self, capsys, monkeypatch):
        """zelyr run 'ping' executes headlessly, prints assistant answer to stdout, and exits with code 0."""
        from zelyr.cli.main import cmd_run

        async def mock_generate_stream(self, payload, **kwargs):
            assert payload["messages"][-1] == {"role": "user", "content": "ping"}
            yield {"choices": [{"delta": {"content": "pong"}}]}

        monkeypatch.setattr(
            "zelyr.agents.native_orchestrator.NativeOrchestrator.generate_stream",
            mock_generate_stream,
        )

        args = argparse.Namespace(prompt="ping", model="qwen2.5:7b", json=False)
        cmd_run(args)

        captured = capsys.readouterr()
        assert captured.out.strip() == "pong"
        assert "_____  _____" not in captured.out

    def test_zelyr_run_json_output(self, capsys, monkeypatch):
        """zelyr run --json 'ping' outputs valid JSON structure to stdout."""
        import json as _json
        from zelyr.cli.main import cmd_run

        async def mock_generate_stream(self, payload, **kwargs):
            yield {"choices": [{"delta": {"content": "pong"}}]}

        monkeypatch.setattr(
            "zelyr.agents.native_orchestrator.NativeOrchestrator.generate_stream",
            mock_generate_stream,
        )

        args = argparse.Namespace(prompt="ping", model="qwen2.5:7b", json=True)
        cmd_run(args)

        captured = capsys.readouterr()
        data = _json.loads(captured.out.strip())
        assert data["prompt"] == "ping"
        assert data["model"] == "qwen2.5:7b"
        assert data["response"] == "pong"

    def test_extract_first_tool_call_strips_tool_and_functions_prefixes(self):
        """extract_first_tool_call strips 'tool.' and 'functions.' prefixes and validates tool registry."""
        from zelyr.agents.native_orchestrator import NativeOrchestrator

        raw_tool_prefix = '{"name": "tool.execute_command", "arguments": {"command": "uptime"}}'
        parsed = NativeOrchestrator.extract_first_tool_call(raw_tool_prefix)
        assert parsed is not None
        assert parsed["name"] == "execute_command"
        assert parsed["function"]["name"] == "execute_command"
        assert parsed["arguments"] == {"command": "uptime"}

        fenced_func_prefix = '```json\n{"name": "functions.execute_command", "arguments": {"command": "whoami"}}\n```'
        parsed_fn = NativeOrchestrator.extract_first_tool_call(fenced_func_prefix)
        assert parsed_fn is not None
        assert parsed_fn["name"] == "execute_command"
        assert parsed_fn["arguments"] == {"command": "whoami"}

        unknown_tool = '{"name": "tool.nonexistent_fake_tool_xyz", "arguments": {}}'
        assert NativeOrchestrator.extract_first_tool_call(unknown_tool) is None

    @pytest.mark.asyncio
    async def test_native_orchestrator_fallback_tool_interception(self, monkeypatch):
        """NativeOrchestrator intercepts raw JSON 'tool.execute_command' in content, strips prefix, executes tool, and returns final response."""
        from zelyr.agents.native_orchestrator import NativeOrchestrator

        turn = 0
        executed_calls = []

        async def fake_stream_provider(payload):
            nonlocal turn
            turn += 1
            if turn == 1:
                yield {
                    "choices": [
                        {
                            "delta": {
                                "content": '{"name": "tool.execute_command", "arguments": {"command": "uptime"}}'
                            }
                        }
                    ]
                }
            else:
                tool_msgs = [m for m in payload["messages"] if m.get("role") == "tool"]
                assert len(tool_msgs) == 1
                assert tool_msgs[0]["name"] == "execute_command"
                assert "up 10 days" in tool_msgs[0]["content"]
                yield {"choices": [{"delta": {"content": "System has been up 10 days."}}]}

        async def fake_execute_tool(name, **kwargs):
            executed_calls.append((name, kwargs))
            return "Exit code 0\nup 10 days"

        monkeypatch.setattr("zelyr.agents.native_orchestrator.execute_tool", fake_execute_tool)

        orch = NativeOrchestrator(stream_provider=fake_stream_provider)
        monkeypatch.setattr(orch, "get_active_window_context", AsyncMock(return_value=None))

        payload = {"messages": [{"role": "user", "content": "What is the uptime?"}]}
        content_chunks = []
        tool_call_chunks = []

        async for chunk in orch.generate_stream(payload):
            delta = chunk.get("choices", [{}])[0].get("delta", {})
            if delta.get("content"):
                content_chunks.append(delta["content"])
            if delta.get("tool_calls"):
                tool_call_chunks.extend(delta["tool_calls"])

        assert executed_calls == [("execute_command", {"command": "uptime"})]
        assert len(tool_call_chunks) == 1
        assert tool_call_chunks[0]["function"]["name"] == "execute_command"
        assert "".join(content_chunks).strip() == "System has been up 10 days."

    def test_zelyr_run_with_leaked_tool_call_e2e(self, capsys, monkeypatch):
        """zelyr run intercepts a text-leaked 'tool.execute_command' response, executes it, and prints the final answer."""
        from zelyr.cli.main import cmd_run

        turn = 0
        executed = []

        async def mock_generate_stream(self, payload, **kwargs):
            nonlocal turn
            turn += 1
            if turn == 1:
                yield {
                    "choices": [
                        {
                            "delta": {
                                "content": '```json\n{"name": "tool.execute_command", "arguments": {"command": "echo smoke"}}\n```'
                            }
                        }
                    ]
                }
            else:
                yield {"choices": [{"delta": {"content": "Smoke test succeeded."}}]}

        async def mock_exec(name, **kwargs):
            executed.append((name, kwargs))
            return "smoke"

        monkeypatch.setattr(
            "zelyr.agents.native_orchestrator.NativeOrchestrator.generate_stream",
            mock_generate_stream,
        )
        monkeypatch.setattr("zelyr.agents.native_orchestrator.execute_tool", mock_exec)

        args = argparse.Namespace(prompt="run smoke test", model=None, json=False)
        cmd_run(args)

        captured = capsys.readouterr()
        assert executed == [("execute_command", {"command": "echo smoke"})]
        assert captured.out == "Smoke test succeeded.\n"

    def test_normalize_tool_name_aliases_and_arguments(self):
        """normalize_tool_name maps common shell and file aliases to canonical tools and normalizes arguments."""
        from zelyr.agents.native_orchestrator import NativeOrchestrator

        for alias in (
            "shell_exec",
            "bash",
            "sh",
            "terminal",
            "run_command",
            "run_shell",
            "cmd",
            "exec_command",
            "shell_command",
            "shell",
            "tool.shell_exec",
            "functions.bash",
        ):
            assert NativeOrchestrator.normalize_tool_name(alias) == "execute_command"

        for file_alias in ("read_file", "view_file", "tool.read_file", "functions.view_file"):
            assert NativeOrchestrator.normalize_tool_name(file_alias) == "manage_workspace_file"

        # Verify argument mapping for shell_exec / bash with "command" and "cmd"
        parsed_cmd = NativeOrchestrator.extract_first_tool_call(
            '{"name": "shell_exec", "arguments": {"command": "uptime -p"}}'
        )
        assert parsed_cmd is not None
        assert parsed_cmd["name"] == "execute_command"
        assert parsed_cmd["arguments"] == {"command": "uptime -p"}

        parsed_alt_cmd = NativeOrchestrator.extract_first_tool_call(
            '{"name": "bash", "arguments": {"cmd": "uptime -p"}}'
        )
        assert parsed_alt_cmd is not None
        assert parsed_alt_cmd["name"] == "execute_command"
        assert parsed_alt_cmd["arguments"] == {"command": "uptime -p"}

        # Verify argument mapping for file aliases
        parsed_file = NativeOrchestrator.extract_first_tool_call(
            '{"name": "read_file", "arguments": {"file_path": "/etc/hostname"}}'
        )
        assert parsed_file is not None
        assert parsed_file["name"] == "manage_workspace_file"
        assert parsed_file["arguments"] == {"action": "read", "path": "/etc/hostname"}

    @pytest.mark.asyncio
    async def test_leaked_shell_exec_dispatches_execute_command(self, monkeypatch):
        """A leaked JSON payload {'name': 'shell_exec', 'arguments': {'command': 'uptime -p'}} dispatches execute_command."""
        from zelyr.agents.native_orchestrator import NativeOrchestrator

        turn = 0
        executed_calls = []

        async def fake_stream_provider(payload):
            nonlocal turn
            turn += 1
            if turn == 1:
                yield {
                    "choices": [
                        {
                            "delta": {
                                "content": '{"name": "shell_exec", "arguments": {"command": "uptime -p"}}'
                            }
                        }
                    ]
                }
            else:
                yield {"choices": [{"delta": {"content": "up 2 hours, 15 minutes"}}]}

        async def fake_execute_tool(name, **kwargs):
            executed_calls.append((name, kwargs))
            return "up 2 hours, 15 minutes"

        monkeypatch.setattr("zelyr.agents.native_orchestrator.execute_tool", fake_execute_tool)

        orch = NativeOrchestrator(stream_provider=fake_stream_provider)
        monkeypatch.setattr(orch, "get_active_window_context", AsyncMock(return_value=None))

        payload = {"messages": [{"role": "user", "content": "What is my system uptime?"}]}
        content_chunks = []

        async for chunk in orch.generate_stream(payload):
            delta = chunk.get("choices", [{}])[0].get("delta", {})
            if delta.get("content"):
                content_chunks.append(delta["content"])

        assert executed_calls == [("execute_command", {"command": "uptime -p"})]
        assert "".join(content_chunks).strip() == "up 2 hours, 15 minutes"

    def test_system_prompt_streamlined_directives_no_forbidden_strings(self):
        """System prompt contains no contradictory directives or non-existent tools, and contains streamlined directives."""
        from zelyr.agents.native_orchestrator import NativeOrchestrator

        orch = NativeOrchestrator()
        prompt = orch._build_system_prompt()

        # Forbidden contradictory directives and non-existent tools
        assert "ALWAYS prefer dedicated API tools over raw shell commands" not in prompt
        assert "shell_exec" not in prompt
        assert "Distrobox" not in prompt
        assert "ask_human" not in prompt

        # Required concise directives
        assert "If no specialized tool exists for a task, use execute_command with standard shell utilities." in prompt
        assert "NEVER output raw JSON inside conversational text when invoking a tool." in prompt

    @pytest.mark.asyncio
    async def test_tool_observation_structured_exit_code_and_status(self):
        """Tool execution results fed back to the agent contain structured exit_code and status fields."""
        import json
        from zelyr.agents.native_orchestrator import NativeOrchestrator
        from zelyr.engine.observation_framing import ObservationFramingEngine

        # 1. Successful shell command execution
        succ_res = NativeOrchestrator.format_tool_observation("execute_command", "Exit code 0\nAll tests passed")
        succ_dict = ObservationFramingEngine.parse_observation(succ_res)
        assert succ_dict["tool"] == "execute_command"
        assert succ_dict["status"] == "success"
        assert succ_dict["exit_code"] == 0
        assert succ_dict["output"] == "All tests passed"
        assert succ_dict["error"] == ""

        # 2. Failed shell command execution with remediation hint
        fail_res = NativeOrchestrator.format_tool_observation("execute_command", "Exit code 1\ncat: /tmp/none: No such file")
        fail_dict = ObservationFramingEngine.parse_observation(fail_res)
        assert fail_dict["tool"] == "execute_command"
        assert fail_dict["status"] == "error"
        assert fail_dict["exit_code"] == 1
        assert "Recovery Hint:" in fail_res
        assert fail_dict["error_type"] == "PATH_NOT_FOUND"
        assert "Target file or directory does not exist" in fail_dict["remedy_hint"]

        # 3. Structured observation injected into orchestrator message history
        async def mock_stream(payload):
            msgs = payload.get("messages", [])
            if msgs and msgs[-1].get("role") == "tool":
                yield {"choices": [{"delta": {"content": "Task completed successfully."}}]}
            else:
                yield {
                    "choices": [{
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "id": "call_stat_1",
                                "function": {
                                    "name": "execute_command",
                                    "arguments": json.dumps({"command": "echo 'grounded test'"}),
                                },
                            }]
                        }
                    }]
                }

        async def mock_exec(name, **kwargs):
            return "Exit code 0\ngrounded test"

        orch = NativeOrchestrator(stream_provider=mock_stream, tool_executor=mock_exec)
        payload = {"messages": [{"role": "user", "content": "Run grounded test"}]}

        async for _ in orch.generate_stream(payload):
            pass

        tool_msgs = [m for m in payload["messages"] if m.get("role") == "tool"]
        assert len(tool_msgs) == 1
        parsed_obs = ObservationFramingEngine.parse_observation(tool_msgs[0]["content"])
        assert parsed_obs["tool"] == "execute_command"
        assert parsed_obs["status"] == "success"
        assert parsed_obs["exit_code"] == 0
        assert parsed_obs["output"] == "grounded test"
        assert parsed_obs["error"] == ""

    @pytest.mark.asyncio
    async def test_canary_multi_step_create_and_read_file(self, monkeypatch):
        """A multi-step canary prompt executes both tool calls sequentially and completes."""
        import json
        from zelyr.agents.native_orchestrator import NativeOrchestrator
        from zelyr.engine.observation_framing import ObservationFramingEngine

        turn = 0
        executed_calls = []

        async def canary_stream_provider(payload):
            nonlocal turn
            turn += 1
            if turn == 1:
                # Step 1: Model invokes tool to create the file
                yield {
                    "choices": [{
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "id": "call_canary_create",
                                "function": {
                                    "name": "execute_command",
                                    "arguments": json.dumps({"command": "echo 'OK' > /tmp/canary_test.txt"}),
                                },
                            }]
                        }
                    }]
                }
            elif turn == 2:
                # Step 2: Model verifies observation and invokes tool to read the file
                last_tool_msg = payload["messages"][-1]
                assert last_tool_msg.get("role") == "tool"
                obs = ObservationFramingEngine.parse_observation(last_tool_msg["content"])
                assert obs["status"] == "success"
                assert obs["exit_code"] == 0

                yield {
                    "choices": [{
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "id": "call_canary_read",
                                "function": {
                                    "name": "execute_command",
                                    "arguments": json.dumps({"command": "cat /tmp/canary_test.txt"}),
                                },
                            }]
                        }
                    }]
                }
            else:
                # Step 3: Model receives file content observation and generates final response
                last_tool_msg = payload["messages"][-1]
                assert last_tool_msg.get("role") == "tool"
                obs = ObservationFramingEngine.parse_observation(last_tool_msg["content"])
                assert obs["status"] == "success"
                assert obs["output"] == "OK"

                yield {"choices": [{"delta": {"content": "The file /tmp/canary_test.txt was created and verified to contain 'OK'."}}]}

        async def canary_execute_tool(name, **kwargs):
            executed_calls.append((name, kwargs))
            cmd = kwargs.get("command", "")
            if "cat" in cmd:
                return "Exit code 0\nOK"
            return "Exit code 0\n"

        orch = NativeOrchestrator(stream_provider=canary_stream_provider, tool_executor=canary_execute_tool)
        monkeypatch.setattr(orch, "get_active_window_context", AsyncMock(return_value=None))

        payload = {"messages": [{"role": "user", "content": "Create /tmp/canary_test.txt containing 'OK', then read it"}]}
        response_chunks = []

        async for chunk in orch.generate_stream(payload):
            delta = chunk.get("choices", [{}])[0].get("delta", {})
            if delta.get("content"):
                response_chunks.append(delta["content"])

        assert len(executed_calls) == 2
        assert executed_calls[0] == ("execute_command", {"command": "echo 'OK' > /tmp/canary_test.txt"})
        assert executed_calls[1] == ("execute_command", {"command": "cat /tmp/canary_test.txt"})
        final_answer = "".join(response_chunks).strip()
        assert "The file /tmp/canary_test.txt was created and verified to contain 'OK'." in final_answer



