"""Tests for Milestone 3: Active Context Resolver, pre-LLM fast-path router, and REPL /undo precedence."""

from __future__ import annotations

import asyncio
import io
import json
import time
from types import SimpleNamespace

import pytest
from rich.console import Console

import zelyr.cli.repl as repl_mod
import zelyr.tools.workspace_file as wf_mod
from zelyr.agents.native_orchestrator import NativeOrchestrator
from zelyr.config import ZelyrConfig
from zelyr.core.fast_path_router import FastPathPlan, FastestPathRouter
from zelyr.engine import active_context as ac
from zelyr.engine.edge_profile import BUDGET_8K_MAX_ACTIVE_CONTEXT_TOKENS
from zelyr.tools.edit_file import EditFileTool


class TestActiveContextResolver:
    def test_deictic_detection(self) -> None:
        assert ac.needs_active_context("open this file") is True
        assert ac.needs_active_context("explain what's on my screen") is True
        assert ac.needs_active_context("fix that window") is True
        assert ac.needs_active_context("open it") is True
        assert ac.needs_active_context("summarize this tab") is True
        assert ac.needs_active_context("what is 2 + 2?") is False
        assert ac.needs_active_context("hi") is False

    def test_hyprland_active_window_resolution(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(ac.shutil, "which", lambda exe: "/usr/bin/hyprctl" if exe == "hyprctl" else None)

        def _fake_run(cmd, **kwargs):
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({"title": "server.py - Code", "class": "code", "workspace": {"id": 2}}).encode(),
            )

        monkeypatch.setattr(ac.subprocess, "run", _fake_run)
        win = ac.get_active_window_sync()
        assert win is not None
        assert win["title"] == "server.py - Code"
        assert win["class"] == "code"
        assert win["source"] == "hyprland"

    def test_x11_fallback_active_window_resolution(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            ac.shutil,
            "which",
            lambda exe: f"/usr/bin/{exe}" if exe in ("xdotool", "xprop") else None,
        )

        def _fake_run(cmd, **kwargs):
            if cmd[:2] == ["xdotool", "getactivewindow"]:
                return SimpleNamespace(returncode=0, stdout=b"12345\n")
            if cmd[:2] == ["xdotool", "getwindowname"]:
                return SimpleNamespace(returncode=0, stdout=b"Notes - gedit\n")
            if cmd[0] == "xprop":
                return SimpleNamespace(returncode=0, stdout=b'WM_CLASS(STRING) = "gedit", "Gedit"\n')
            return SimpleNamespace(returncode=1, stdout=b"")

        monkeypatch.setattr(ac.subprocess, "run", _fake_run)
        win = ac.get_active_window_sync()
        assert win == {"title": "Notes - gedit", "class": "Gedit", "workspace": "", "source": "x11"}

    def test_headless_degrades_gracefully(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(ac.shutil, "which", lambda _exe: None)
        assert ac.get_active_window_sync() is None
        assert ac.get_clipboard_snippet() is None
        assert ac.get_active_browser_tab(bridge=None) is None

    @pytest.mark.parametrize(
        "secret_text",
        [
            "sk-1234567890abcdefghijklmnop",
            "ghp_1234567890abcdefghij1234567890",
            "-----BEGIN RSA PRIVATE KEY-----\nMIIE...",
            "Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig",
            "api_key=super_secret_value_123",
        ],
    )
    def test_clipboard_filters_secrets(self, monkeypatch: pytest.MonkeyPatch, secret_text: str) -> None:
        monkeypatch.setattr(ac.shutil, "which", lambda exe: "/usr/bin/wl-paste" if exe == "wl-paste" else None)
        monkeypatch.setattr(
            ac.subprocess,
            "run",
            lambda _cmd, **_kw: SimpleNamespace(returncode=0, stdout=secret_text.encode()),
        )
        assert ac.get_clipboard_snippet() is None

    def test_clipboard_caps_length_and_skips_huge(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(ac.shutil, "which", lambda exe: "/usr/bin/wl-paste" if exe == "wl-paste" else None)
        monkeypatch.setattr(
            ac.subprocess,
            "run",
            lambda _cmd, **_kw: SimpleNamespace(returncode=0, stdout=("hello world " * 40).encode()),
        )
        clip = ac.get_clipboard_snippet(max_chars=80)
        assert clip is not None and len(clip) <= 80 and clip.endswith("...")

        monkeypatch.setattr(
            ac.subprocess,
            "run",
            lambda _cmd, **_kw: SimpleNamespace(returncode=0, stdout=("x" * 5000).encode()),
        )
        assert ac.get_clipboard_snippet() is None

    def test_browser_tab_only_injected_when_bridge_connected(self) -> None:
        disconnected = SimpleNamespace(is_connected=lambda: False, last_active_tab={"title": "A", "url": "https://a.test"})
        connected = SimpleNamespace(is_connected=lambda: True, last_active_tab={"title": "Docs", "url": "https://docs.test"})
        assert ac.get_active_browser_tab(bridge=disconnected) is None
        assert ac.get_active_browser_tab(bridge=connected) == {"title": "Docs", "url": "https://docs.test"}

    def test_resolve_active_context_strictly_capped_to_300_tokens(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path
    ) -> None:
        (tmp_path / "recent.py").write_text("print(1)\n", encoding="utf-8")
        monkeypatch.setattr(ac, "get_active_window_sync", lambda **_kw: {"title": "T" * 200, "class": "code", "workspace": 1})
        monkeypatch.setattr(ac, "get_clipboard_snippet", lambda **_kw: "snippet " * 100)
        connected = SimpleNamespace(
            is_connected=lambda: True,
            last_active_tab={"title": "Long Tab " * 30, "url": "https://example.com/" + ("a" * 200)},
        )
        block = ac.resolve_active_context(
            "explain what's on my screen",
            workspace=tmp_path,
            max_tokens=BUDGET_8K_MAX_ACTIVE_CONTEXT_TOKENS,
            bridge=connected,
        )
        assert "[Active Window:" in block
        assert "[Browser Tab:" in block
        assert ac._estimate_tokens(block) <= BUDGET_8K_MAX_ACTIVE_CONTEXT_TOKENS
        assert len(block) <= BUDGET_8K_MAX_ACTIVE_CONTEXT_TOKENS * 4


class TestPreLlmFastPathRouter:
    def test_matches_safe_single_step_intents(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            "zelyr.core.fast_path_router.shutil.which",
            lambda exe: f"/usr/bin/{exe}" if exe in ("xdg-open", "firefox", "hyprctl", "wpctl", "zelyr-fast") else None,
        )
        assert FastestPathRouter.match_user_prompt("open https://example.com").command == ["xdg-open", "https://example.com"]
        assert FastestPathRouter.match_user_prompt("open firefox").command == ["/usr/bin/firefox"]
        assert FastestPathRouter.match_user_prompt("open ./README.md").command == ["xdg-open", "./README.md"]
        assert FastestPathRouter.match_user_prompt("focus firefox").command == ["hyprctl", "dispatch", "focuswindow", "class:firefox"]
        assert FastestPathRouter.match_user_prompt("mute").command == ["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "1"]
        assert FastestPathRouter.match_user_prompt("volume up").command == ["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", "5%+"]
        assert FastestPathRouter.match_user_prompt("zelyr status").command == ["/usr/bin/zelyr-fast", "status"]

    @pytest.mark.parametrize(
        "prompt",
        [
            "open firefox and search for news",
            "open ./notes.txt; rm -rf /",
            "sudo open firefox",
            "focus it",
            "restart nginx",
            "explain how closures work in python",
        ],
    )
    def test_rejects_ambiguous_compound_or_risky_prompts(self, prompt: str) -> None:
        assert FastestPathRouter.match_user_prompt(prompt) is None

    def test_orchestrator_pre_llm_fast_path_makes_zero_llm_calls(self, monkeypatch: pytest.MonkeyPatch) -> None:
        llm_calls = 0

        async def _mock_stream(_payload: dict):
            nonlocal llm_calls
            llm_calls += 1
            yield {"choices": [{"delta": {"content": "should not run"}}]}

        fake_plan = FastPathPlan(
            original_action="mute",
            command=["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "1"],
            description="Mute sink",
            confidence=0.97,
            category="audio",
        )
        monkeypatch.setattr(FastestPathRouter, "match_user_prompt", classmethod(lambda cls, p: fake_plan if p == "mute" else None))
        monkeypatch.setattr(
            FastestPathRouter,
            "execute_fast_path",
            classmethod(lambda cls, plan: (True, f"FAST:{plan.original_action}")),
        )

        orch = NativeOrchestrator(stream_provider=_mock_stream)
        orch.enable_pre_llm_fast_path = True

        async def _collect(text: str) -> str:
            out = []
            async for chunk in orch.generate_stream({"model": "qwen3:1.7b", "messages": [{"role": "user", "content": text}]}):
                for ch in chunk.get("choices", []):
                    out.append(ch.get("delta", {}).get("content", ""))
            return "".join(out)

        hit = asyncio.run(_collect("mute"))
        assert hit == "FAST:mute"
        assert llm_calls == 0

        miss = asyncio.run(_collect("explain decorators"))
        assert miss == "should not run"
        assert llm_calls == 1


def test_repl_undo_prefers_newer_checkpoint_over_stale_legacy_file(tmp_path, monkeypatch) -> None:
    config_dir = tmp_path / "config"
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(config_dir))
    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))

    # Simulate an older legacy workspace_file edit still sitting on disk.
    stale = tmp_path / "stale.py"
    stale.write_text("stale = 1\n", encoding="utf-8")
    monkeypatch.setattr(wf_mod, "_last_modified_file", stale)
    monkeypatch.setattr(wf_mod, "_last_modified_at", time.time() - 60.0)

    # Now make a newer EditFileTool edit that creates a checkpoint.
    target = tmp_path / "newer.py"
    target.write_text("value = 1\n", encoding="utf-8")
    res = EditFileTool().execute({"path": str(target), "old_text": "value = 1", "new_text": "value = 2"})
    assert res.success is True
    assert target.read_text(encoding="utf-8") == "value = 2\n"

    repl = repl_mod.InlineRepl.__new__(repl_mod.InlineRepl)
    repl.config = ZelyrConfig()
    repl.orchestrator = None
    repl.session_id = "session-undo-order"
    repl.session_usage = {"prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0, "turns": 0}
    buf = io.StringIO()
    monkeypatch.setattr(
        repl_mod,
        "console",
        Console(file=buf, theme=repl_mod.TOKYO_NIGHT_THEME, highlight=False, width=120),
    )

    assert repl.handle_command("/undo") is True
    assert target.read_text(encoding="utf-8") == "value = 1\n"
    assert stale.read_text(encoding="utf-8") == "stale = 1\n"


def test_json_only_request_detection_and_orchestrator_sets_format_without_tools() -> None:
    from zelyr.engine.output_repair import is_json_only_request

    assert is_json_only_request('Reply with ONLY valid JSON: {"ok": true}') is True
    assert is_json_only_request("Return json only for this status") is True
    assert is_json_only_request("Write a Python function to parse JSON") is False

    captured: dict = {}

    async def _mock_stream(payload: dict):
        captured.update(payload)
        yield {"choices": [{"delta": {"content": '{"project": "zelyr-core", "mode": "budget-8k", "ok": true}'}}]}

    orch = NativeOrchestrator(
        tool_schemas=[{"type": "function", "function": {"name": "configure_zelyr", "parameters": {"type": "object"}}}],
        stream_provider=_mock_stream,
    )

    async def _run() -> str:
        out = []
        async for chunk in orch.generate_stream(
            {
                "model": "qwen3:1.7b",
                "messages": [{"role": "user", "content": 'Reply with ONLY valid JSON: {"ok": true}'}],
            }
        ):
            for ch in chunk.get("choices", []):
                out.append(ch.get("delta", {}).get("content", ""))
        return "".join(out)

    text = asyncio.run(_run())
    assert json.loads(text)["ok"] is True
    assert captured.get("format") == "json"
    assert "tools" not in captured


def test_active_context_injects_recent_file_excerpt_within_300_tokens(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    recent = tmp_path / "notes.md"
    recent.write_text("# Release Notes\nZelyr budget-8k profile reduces VRAM usage.\n", encoding="utf-8")
    monkeypatch.setattr(ac, "get_active_window_sync", lambda **_kw: None)
    monkeypatch.setattr(ac, "get_clipboard_snippet", lambda **_kw: None)

    block = ac.resolve_active_context(
        "Which recent file was edited and what is this file about?",
        workspace=tmp_path,
        include_browser_tab=False,
        max_tokens=BUDGET_8K_MAX_ACTIVE_CONTEXT_TOKENS,
    )
    assert "[Recent Files: notes.md]" in block
    assert "[Excerpt (notes.md):" in block
    assert "budget-8k" in block
    assert ac._estimate_tokens(block) <= BUDGET_8K_MAX_ACTIVE_CONTEXT_TOKENS


def test_zelyr_status_builtin_fallback_without_rust_binary(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("zelyr.core.fast_path_router.shutil.which", lambda _exe: None)
    monkeypatch.setattr("pathlib.Path.is_file", lambda self: False)
    plan = FastestPathRouter.match_user_prompt("zelyr status")
    assert plan is not None
    assert plan.category == "status_builtin"
    ok, msg = FastestPathRouter.execute_fast_path(plan)
    assert ok is True
    assert "Zelyr " in msg and "profile=" in msg


def test_fallback_tool_parser_skipped_when_tools_stripped_for_excerpt(monkeypatch: pytest.MonkeyPatch) -> None:
    """When tools are intentionally stripped (e.g. excerpt injected), tool-like text stays text."""
    exec_calls: list[tuple[str, dict]] = []

    monkeypatch.setattr(ac, "get_active_window_sync", lambda **_kw: None)
    monkeypatch.setattr(ac, "get_clipboard_snippet", lambda **_kw: None)
    monkeypatch.setattr(ac, "get_recent_files", lambda **_kw: ["demo.py"])
    monkeypatch.setattr(ac, "get_file_excerpt", lambda *_a, **_kw: "print('hello')")

    hallucinated = '{"name": "search_code", "arguments": {"query": "demo.py", "mode": "files"}}'

    async def _mock_stream(payload: dict):
        assert "tools" not in payload
        yield {"choices": [{"delta": {"content": hallucinated}}]}

    async def _mock_exec(name: str, args: dict) -> str:
        exec_calls.append((name, args))
        return "{}"

    orch = NativeOrchestrator(
        tool_schemas=[{"type": "function", "function": {"name": "search_code", "parameters": {"type": "object"}}}],
        stream_provider=_mock_stream,
        tool_executor=_mock_exec,
    )

    async def _run() -> str:
        out = []
        async for chunk in orch.generate_stream(
            {
                "model": "qwen3:1.7b",
                "messages": [{"role": "user", "content": "Which recent file was edited and what is this file about?"}],
            }
        ):
            for ch in chunk.get("choices", []):
                out.append(ch.get("delta", {}).get("content", ""))
        return "".join(out)

    text = asyncio.run(_run())
    assert exec_calls == []
    assert "search_code" in text
