"""Unit tests for first-class Strata local OpenAI-compatible backend integration."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from zelyr.llm.strata import (
    DEFAULT_STRATA_BASE_URL,
    get_strata_base_url,
    is_strata_model,
    normalize_strata_base_url,
    probe_strata_models,
    resolve_strata_model,
    stream_strata_chat,
    strip_strata_prefix,
)


class TestStrataConfigAndSelectors:
    def test_defaults_and_env_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("STRATA_BASE_URL", raising=False)
        assert get_strata_base_url() == DEFAULT_STRATA_BASE_URL
        assert normalize_strata_base_url("http://127.0.0.1:9000") == "http://127.0.0.1:9000/v1"
        assert normalize_strata_base_url("http://localhost:8080/v1/") == "http://127.0.0.1:8080/v1"

        monkeypatch.setenv("STRATA_BASE_URL", "http://127.0.0.1:8123")
        assert get_strata_base_url() == "http://127.0.0.1:8123/v1"
        assert get_strata_base_url("http://127.0.0.1:8999/v1") == "http://127.0.0.1:8999/v1"

    def test_model_prefix_detection_leaves_other_providers_untouched(self) -> None:
        assert is_strata_model("strata") is True
        assert is_strata_model("strata/qwen4-35b-a3b-compact") is True
        assert strip_strata_prefix("strata/qwen4-35b-a3b-compact") == "qwen4-35b-a3b-compact"
        assert strip_strata_prefix("strata") == ""

        assert is_strata_model("qwen3:1.7b") is False
        assert is_strata_model("ollama/qwen3:8b") is False
        assert is_strata_model("openai/gpt-4o") is False


class TestStrataDiscoveryAndStreaming:
    def test_probe_offline_returns_actionable_strata_launch_error(self) -> None:
        res = probe_strata_models(base_url="http://127.0.0.1:49997/v1", timeout=0.5)
        assert res["ok"] is False
        assert "strata launch" in res["error"]
        with pytest.raises(RuntimeError, match="strata launch"):
            resolve_strata_model("strata", base_url="http://127.0.0.1:49997/v1", timeout=0.5)

    @pytest.mark.asyncio
    async def test_probe_and_stream_against_openai_compatible_server(self) -> None:
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # noqa: D401
                pass

            def do_GET(self):
                if self.path == "/v1/models":
                    body = json.dumps({
                        "object": "list",
                        "data": [
                            {"id": "demo-model-1", "object": "model", "status": {"value": "loaded"}},
                        ],
                    }).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(404)
                    self.end_headers()

            def do_POST(self):
                if self.path == "/v1/chat/completions":
                    length = int(self.headers.get("Content-Length", "0"))
                    _ = self.rfile.read(length)
                    chunks = [
                        {"id": "c1", "choices": [{"delta": {"role": "assistant", "content": "OK-"}}]},
                        {"id": "c1", "choices": [{"delta": {"content": "STRATA"}}]},
                    ]
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    for ch in chunks:
                        self.wfile.write(f"data: {json.dumps(ch)}\n\n".encode("utf-8"))
                    self.wfile.write(b"data: [DONE]\n\n")
                else:
                    self.send_response(404)
                    self.end_headers()

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{port}/v1"
            probe = probe_strata_models(base_url=base, timeout=2.0)
            assert probe["ok"] is True
            assert probe["active_model"] == "demo-model-1"

            model_id, url = resolve_strata_model("strata", base_url=base, timeout=2.0)
            assert model_id == "demo-model-1"
            assert url == base

            parts = []
            async for ev in stream_strata_chat(
                {"model": f"strata/{model_id}", "messages": [{"role": "user", "content": "hi"}]},
                base_url=base,
            ):
                delta = (ev.get("choices") or [{}])[0].get("delta") or {}
                if delta.get("content"):
                    parts.append(delta["content"])
            assert "".join(parts) == "OK-STRATA"
        finally:
            server.shutdown()
            server.server_close()
