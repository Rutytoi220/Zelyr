"""Remote Ollama hosts and cloud-provider setup regressions."""

from __future__ import annotations

import asyncio
import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from zelyr.config import ZelyrConfig, mask_secret, normalize_ollama_url
from zelyr.cli import tui as tui_mod


def test_normalize_ollama_url_variants() -> None:
    assert normalize_ollama_url("local") == "http://127.0.0.1:11434"
    assert normalize_ollama_url("localhost") == "http://127.0.0.1:11434"
    assert normalize_ollama_url("192.168.1.50") == "http://192.168.1.50:11434"
    assert normalize_ollama_url("gpu-rig:11434") == "http://gpu-rig:11434"
    assert normalize_ollama_url("http://100.x.y.z:11434") == "http://100.x.y.z:11434"


def test_config_api_key_persistence_is_private(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(tmp_path / "config" / "zelyr"))
    cfg = ZelyrConfig()
    cfg.provider = "openrouter"
    cfg.provider_base_url = "https://openrouter.ai/api/v1"
    cfg.api_keys = {"openrouter": "sk-or-v1-secret1234"}
    target = tmp_path / "config" / "zelyr" / "config.json"
    cfg.save(target)
    assert target.is_file()
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert mask_secret("sk-or-v1-secret1234") == "sk-…1234"
    assert "sk-or-v1-secret1234" in target.read_text()
    # Raw keys stay in the private 0600 config; UI/status output must use mask_secret.


def test_tui_ollama_and_provider_commands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(tmp_path / "config" / "zelyr"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")
    cfg = ZelyrConfig()
    _orig_save = cfg.save
    monkeypatch.setattr(cfg, "save", lambda: _orig_save(tmp_path / "config" / "zelyr" / "config.json"))
    monkeypatch.setattr(tui_mod, "get_config", lambda: cfg)
    monkeypatch.setattr(tui_mod, "probe_ollama_server", lambda url, timeout=3.0: (True, ["qwen3.5:4b", "qwen3.5:9b"]))
    monkeypatch.setattr(tui_mod, "copy_text_to_clipboard", lambda text: "test-clipboard")

    async def _build():
        return tui_mod.create_tui_app()

    app = asyncio.run(_build())
    history = app.layout.container.content.children[1]
    accept = app.current_buffer.accept_handler
    monkeypatch.setattr(tui_mod, "get_app", lambda: SimpleNamespace(
        invalidate=lambda: None,
        exit=lambda: None,
        layout=SimpleNamespace(focus=lambda widget: None),
        current_buffer=app.current_buffer,
        create_background_task=lambda coro: coro.close(),
        output=SimpleNamespace(get_size=lambda: SimpleNamespace(columns=100, rows=30)),
    ))

    accept(SimpleNamespace(text="/ollama 192.168.1.50"))
    assert cfg.ollama_base_url == "http://192.168.1.50:11434"
    assert "Models discovered: 2" in history.content.buffer.text

    cfg.provider = "openrouter"
    cfg.api_keys["openrouter"] = "sk-or-v1-secret1234"
    accept(SimpleNamespace(text="/provider"))
    assert "openrouter" in history.content.buffer.text
    assert "sk-or-v1-secret1234" not in history.content.buffer.text
    assert mask_secret("sk-or-v1-secret1234") in history.content.buffer.text

    accept(SimpleNamespace(text="/key openrouter sk-or-v1-newsecret9999"))
    assert cfg.api_keys["openrouter"] == "sk-or-v1-newsecret9999"
    assert os.environ.get("OPENROUTER_API_KEY") == "sk-or-v1-newsecret9999"
    assert "sk-or-v1-newsecret9999" not in history.content.buffer.text

    tui_mod.RESPONSE_HISTORY[:] = ["copyable answer"]
    accept(SimpleNamespace(text="/copy"))
    assert "Copied response via test-clipboard" in history.content.buffer.text


def test_cloud_provider_routing_uses_bearer_header(monkeypatch: pytest.MonkeyPatch) -> None:
    import zelyr.agents.native_orchestrator as nat_mod

    cfg = ZelyrConfig()
    cfg.provider = "openrouter"
    cfg.provider_base_url = "https://openrouter.ai/api/v1"
    cfg.api_keys = {"openrouter": "sk-or-v1-testsecret"}
    captured: dict = {}

    class FakeResponse:
        status_code = 200

        async def aread(self):
            return b""

        async def aiter_lines(self):
            yield 'data: {"choices":[{"delta":{"content":"hello"}}]}'
            yield "data: [DONE]"

    class FakeStream:
        async def __aenter__(self):
            return FakeResponse()

        async def __aexit__(self, exc_type, exc, tb):
            return False

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        def stream(self, method, url, json=None, headers=None):
            captured.update({"method": method, "url": url, "json": json, "headers": headers})
            return FakeStream()

    monkeypatch.setattr(nat_mod.httpx, "AsyncClient", lambda *a, **k: FakeClient())
    orch = nat_mod.NativeOrchestrator(config=cfg)

    async def _run():
        events = []
        async for event in orch._stream_model_events(
            {"model": "openrouter/deepseek/deepseek-chat", "messages": [{"role": "user", "content": "hi"}]},
            "http://127.0.0.1:11434",
        ):
            events.append(event)
        return events

    events = asyncio.run(_run())
    assert captured["url"] == "https://openrouter.ai/api/v1/chat/completions"
    assert captured["headers"]["Authorization"] == "Bearer sk-or-v1-testsecret"
    assert captured["json"]["model"] == "deepseek/deepseek-chat"
    assert events[0]["choices"][0]["delta"]["content"] == "hello"
