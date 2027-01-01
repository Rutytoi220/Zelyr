"""Remote Ollama hosts and cloud-provider setup regressions."""

from __future__ import annotations

import asyncio
import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from zelyr.config import (
    DEFAULT_MODEL_PRESETS,
    ZelyrConfig,
    mask_secret,
    normalize_ollama_url,
    sync_orchestrator_to_config,
)
from zelyr.cli import tui as tui_mod
import zelyr.config as config_mod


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
    assert "Copied response to clipboard" in history.content.buffer.text


def test_config_model_presets_save_apply_remove_and_private_permissions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Presets round-trip through 0600 config.json and switch provider/model/ctx/URL."""
    config_root = tmp_path / "config" / "zelyr"
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(config_root))
    monkeypatch.setattr(config_mod, "get_config_dir", lambda: config_root)

    cfg = ZelyrConfig()
    assert set(DEFAULT_MODEL_PRESETS).issubset(cfg.model_presets)
    assert cfg.model_presets["fast-local"]["model"] == "qwen3.5:4b"
    assert cfg.model_presets["fast-local"]["ollama_num_ctx"] == 32768
    assert cfg.model_presets["deep-local"]["model"] == "qwen3.5:9b"
    assert cfg.active_preset == ""

    cfg.provider = "ollama"
    cfg.ollama_model = "qwen3.5:9b"
    cfg.ollama_base_url = "http://100.64.0.5:11434"
    cfg.ollama_num_ctx = 65536
    saved = cfg.save_model_preset("lan-deep")
    assert saved == {
        "provider": "ollama",
        "model": "qwen3.5:9b",
        "ollama_base_url": "http://100.64.0.5:11434",
        "ollama_num_ctx": 65536,
    }
    assert cfg.active_preset == "lan-deep"

    target = config_root / "config.json"
    assert target.is_file()
    assert stat.S_IMODE(target.stat().st_mode) == 0o600

    reloaded = ZelyrConfig.load(target)
    assert reloaded.active_preset == "lan-deep"
    assert reloaded.model_presets["lan-deep"] == saved
    assert reloaded.model_presets["fast-local"]["model"] == "qwen3.5:4b"

    applied = reloaded.apply_model_preset("fast-local")
    assert applied["model"] == "qwen3.5:4b"
    assert reloaded.provider == "ollama"
    assert reloaded.ollama_model == "qwen3.5:4b"
    assert reloaded.ollama_base_url == "http://127.0.0.1:11434"
    assert reloaded.ollama_num_ctx == 32768
    assert reloaded.active_preset == "fast-local"

    # A user-customised preset survives reload instead of being reset to defaults.
    reloaded.ollama_model = "custom-tuned:1b"
    reloaded.save_model_preset("deep-local")
    rereloaded = ZelyrConfig.load(target)
    assert rereloaded.model_presets["deep-local"]["model"] == "custom-tuned:1b"

    assert rereloaded.delete_model_preset("lan-deep") is True
    assert "lan-deep" not in ZelyrConfig.load(target).model_presets

    with pytest.raises(ValueError):
        rereloaded.delete_model_preset("fast-local")
    with pytest.raises(ValueError):
        rereloaded.save_model_preset("bad name!")
    with pytest.raises(KeyError):
        rereloaded.apply_model_preset("does-not-exist")


def test_sync_orchestrator_to_config_invalidates_kv_prefix() -> None:
    """Applying a preset pushes the new profile to a live orchestrator and drops its cache."""

    class _FakeOrchestrator:
        model = "stale"
        ollama_base_url = "http://stale:11434"
        max_context_tokens = 8192

        def __init__(self) -> None:
            self.invalidations = 0

        def invalidate_system_prompt_cache(self) -> None:
            self.invalidations += 1

    cfg = ZelyrConfig()
    cfg.apply_model_preset("deep-local", persist=False)
    orch = _FakeOrchestrator()
    assert sync_orchestrator_to_config(orch, cfg) is True
    assert orch.model == "qwen3.5:9b"
    assert orch.ollama_base_url == "http://127.0.0.1:11434"
    assert orch.max_context_tokens == 32768
    assert orch.invalidations == 1
    assert sync_orchestrator_to_config(None, cfg) is False


def test_tui_preset_save_list_use_and_remove(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``/preset`` snapshots and switches the live model, context window, and Ollama host."""
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(tmp_path / "config" / "zelyr"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(tui_mod, "CURRENT_SESSION_ID", "")
    monkeypatch.setattr(tui_mod, "CURRENT_NUM_CTX", None)
    cfg = ZelyrConfig()
    _orig_save = cfg.save
    monkeypatch.setattr(cfg, "save", lambda: _orig_save(tmp_path / "config" / "zelyr" / "config.json"))
    monkeypatch.setattr(tui_mod, "get_config", lambda: cfg)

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

    cfg.ollama_model = "qwen3.5:9b"
    cfg.ollama_base_url = "http://100.64.0.5:11434"
    cfg.ollama_num_ctx = 65536
    accept(SimpleNamespace(text="/preset save lan-deep"))
    assert cfg.model_presets["lan-deep"]["model"] == "qwen3.5:9b"
    assert cfg.model_presets["lan-deep"]["ollama_base_url"] == "http://100.64.0.5:11434"
    assert cfg.model_presets["lan-deep"]["ollama_num_ctx"] == 65536
    assert cfg.active_preset == "lan-deep"
    assert "Saved 'lan-deep'" in history.content.buffer.text

    accept(SimpleNamespace(text="/preset"))
    text = history.content.buffer.text
    assert "· active: lan-deep" in text
    assert "* lan-deep" in text
    assert "fast-local" in text
    assert "http://100.64.0.5:11434" in text

    accept(SimpleNamespace(text="/preset use fast-local"))
    assert cfg.active_preset == "fast-local"
    assert cfg.ollama_model == "qwen3.5:4b"
    assert cfg.ollama_num_ctx == 32768
    assert cfg.ollama_base_url == "http://127.0.0.1:11434"
    assert tui_mod.CURRENT_NUM_CTX == 32768
    assert "Active 'fast-local'" in history.content.buffer.text

    accept(SimpleNamespace(text="/preset lan-deep"))
    assert cfg.active_preset == "lan-deep"
    assert cfg.ollama_model == "qwen3.5:9b"
    assert cfg.ollama_num_ctx == 65536
    assert cfg.ollama_base_url == "http://100.64.0.5:11434"
    assert tui_mod.CURRENT_NUM_CTX == 65536

    accept(SimpleNamespace(text="/preset remove lan-deep"))
    assert "lan-deep" not in cfg.model_presets
    assert cfg.active_preset == ""

    accept(SimpleNamespace(text="/preset use missing-preset"))
    assert "Unknown preset 'missing-preset'" in history.content.buffer.text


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
