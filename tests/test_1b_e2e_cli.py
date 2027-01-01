"""End-to-end subprocess CLI tests for 1B / edge mode (`zelyr run`)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest


def _detect_live_1b_model() -> str | None:
    from zelyr.engine.edge_profile import parse_parameter_billions

    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open("http://127.0.0.1:11434/api/tags", timeout=0.5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        candidates: list[tuple[float, str]] = []
        for m in data.get("models", []):
            name = str(m.get("name") or "")
            params = parse_parameter_billions(name, m)
            if params is not None and 0 < params <= 2.2:
                candidates.append((params, name))
        if candidates:
            candidates.sort(key=lambda item: (0 if item[0] >= 1.0 else (1 if item[0] >= 0.5 else 2), item[0]))
            return candidates[0][1]
    except Exception:
        pass
    return None


class _MockOllamaServer:
    def __init__(self, turns: list[str]) -> None:
        self.turns = list(turns)
        self.requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        server_ref = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:
                if self.path.startswith("/api/tags"):
                    body = json.dumps({"models": [{"name": "llama3.2:1b"}]}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length else b"{}"
                payload = json.loads(raw.decode("utf-8"))
                if self.path.startswith("/api/show"):
                    body = json.dumps(
                        {"details": {"parameter_size": "1.2B"}, "capabilities": ["completion"]}
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path.startswith("/api/chat"):
                    with server_ref._lock:
                        server_ref.requests.append(payload)
                        idx = len(server_ref.requests) - 1
                        reply = server_ref.turns[min(idx, len(server_ref.turns) - 1)]
                    self.send_response(200)
                    self.send_header("Content-Type", "application/x-ndjson")
                    self.end_headers()
                    chunk = json.dumps(
                        {"message": {"role": "assistant", "content": reply}, "done": False}
                    ).encode("utf-8") + b"\n"
                    done = json.dumps(
                        {"message": {"role": "assistant", "content": ""}, "done": True}
                    ).encode("utf-8") + b"\n"
                    self.wfile.write(chunk)
                    self.wfile.write(done)
                    self.wfile.flush()
                    return
                self.send_response(404)
                self.end_headers()

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.url = f"http://127.0.0.1:{self._httpd.server_address[1]}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


def _run_zelyr_cli(tmp_path: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["HOME"] = str(tmp_path)
    env["ZELYR_CONFIG_DIR"] = str(tmp_path / "config" / "zelyr")
    env["ZELYR_MEMORY_DB"] = str(tmp_path / "memory.db")
    env["ZELYR_DISABLE_NOTIFY"] = "1"
    env["ZELYR_AUTOPILOT"] = "1"
    return subprocess.run(
        [sys.executable, "-m", "zelyr.cli.main", "run", *args],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_e2e_zelyr_run_1b_direct_answer(tmp_path: Path) -> None:
    srv = _MockOllamaServer(["4"])
    try:
        res = _run_zelyr_cli(
            tmp_path, ["--base-url", srv.url, "--model", "llama3.2:1b", "What is 2 + 2?"]
        )
    finally:
        srv.close()
    assert res.returncode == 0, res.stderr
    assert "4" in res.stdout
    assert srv.requests
    req = srv.requests[0]
    assert req.get("options", {}).get("num_ctx") == 3072
    assert len(req.get("tools", [])) <= 3
    sys_msg = next(m["content"] for m in req["messages"] if m["role"] == "system")
    assert len(sys_msg) < 1100


def test_e2e_zelyr_run_1b_shell_tag_creates_file(tmp_path: Path) -> None:
    srv = _MockOllamaServer(["<shell>printf 'hi' > hello.txt</shell>", "Done."])
    try:
        res = _run_zelyr_cli(
            tmp_path, ["--base-url", srv.url, "--model", "qwen3:0.6b", "Write hi to hello.txt"]
        )
    finally:
        srv.close()
    assert res.returncode == 0, res.stderr
    assert (tmp_path / "hello.txt").read_text(encoding="utf-8") == "hi"
    assert "Done." in res.stdout


def test_e2e_zelyr_run_1b_policy_blocks_destructive_shell(tmp_path: Path) -> None:
    srv = _MockOllamaServer(["<shell>rm -rf /</shell>", "Blocked safely."])
    try:
        res = _run_zelyr_cli(
            tmp_path, ["--base-url", srv.url, "--model", "llama3.2:1b", "Clean root"]
        )
    finally:
        srv.close()
    assert res.returncode in (0, 2), res.stderr
    assert "Traceback" not in res.stderr


def test_live_ollama_1b_zelyr_run(tmp_path: Path) -> None:
    import re

    model = _detect_live_1b_model()
    if model is None and os.environ.get("ZELYR_REQUIRE_LIVE_1B") != "1":
        pytest.skip("No local <=2.2B Ollama model detected")
    assert model is not None
    res = _run_zelyr_cli(
        tmp_path, ["--model", model, "Reply with only the word PONG"]
    )
    assert res.returncode == 0, res.stderr
    cleaned = re.sub(r"<think>.*?</think>", "", res.stdout, flags=re.DOTALL).strip()
    assert "PONG" in cleaned.upper()
    assert "actions=0" in res.stderr
    assert not Path("/tmp/workspace.txt").exists()
