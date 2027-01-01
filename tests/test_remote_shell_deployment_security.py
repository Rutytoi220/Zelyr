"""Offline deployment-security tests for zelyr.server.node_api.

Covers startup invariants that application-level request tests cannot prove:
1. Exactly one Uvicorn worker is enforced from env vars, argv, and an instance lock.
2. Invalid worker/isolation configuration fails closed before serving.
3. Token provisioning is random, 0600, owner-only, and refuses overwrite/symlinks.
4. Forwarding headers cannot turn a proxy into a trusted loopback peer.
5. Optional bubblewrap mode fails closed when unavailable and never falls back to
   an unsandboxed shell.
6. The launcher defaults to loopback when Tailscale is absent.
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import stat
import threading
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import MagicMock

from fastapi.testclient import TestClient
import pytest

from zelyr.server import node_api
from zelyr.server import remote_shell_credentials as credentials_module
from zelyr.server.remote_shell_credentials import (
    MIN_REMOTE_SHELL_TOKEN_LENGTH,
    provision_remote_shell_token,
)

TEST_TOKEN = "deployment-security-test-token-4a7c9e2b"


class _FakeByteStream:
    def __init__(self, data: bytes = b"") -> None:
        self._data = data
        self._offset = 0

    async def read(self, n: int = -1) -> bytes:
        if self._offset >= len(self._data):
            return b""
        size = 4096 if n <= 0 else min(n, 4096)
        chunk = self._data[self._offset : self._offset + size]
        self._offset += len(chunk)
        return chunk


class _FakeProcess:
    def __init__(self, *, stdout: bytes = b"ok\n", returncode: int = 0) -> None:
        self.stdout = _FakeByteStream(stdout)
        self.stderr = _FakeByteStream(b"")
        self.returncode = None
        self._final_rc = returncode
        self.pid = 123456

    async def wait(self) -> int:
        self.returncode = self._final_rc
        return self._final_rc

    def kill(self) -> None:
        self.returncode = -9


@pytest.fixture(autouse=True)
def _isolated_node_api(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("ZELYR_TESTING", "1")
    monkeypatch.setattr(node_api, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(node_api, "state_file", lambda *parts: tmp_path / parts[0])
    monkeypatch.setattr(node_api.state, "remote_shell_token", None)
    # A previous test may have started the app without a matching shutdown;
    # release any leftover descriptor before each lock-related test.
    node_api._release_single_instance_lock()
    monkeypatch.delenv("ZELYR_REMOTE_SHELL_TOKEN", raising=False)
    monkeypatch.delenv("ZELYR_REMOTE_SHELL_TOKEN_FILE", raising=False)
    monkeypatch.delenv("ZELYR_REMOTE_SHELL_CWD", raising=False)
    monkeypatch.delenv("ZELYR_REMOTE_SHELL_ALLOWED_CWDS", raising=False)
    monkeypatch.delenv("ZELYR_REMOTE_SHELL_MAX_CONCURRENT", raising=False)
    monkeypatch.delenv("ZELYR_REMOTE_SHELL_ISOLATION", raising=False)
    monkeypatch.delenv("ZELYR_REMOTE_SHELL_ISOLATION_NETWORK", raising=False)
    for var in node_api._WORKER_COUNT_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setitem(node_api._SHELL_CONCURRENCY_STATE, "active", 0)
    monkeypatch.setattr(node_api.app.router, "on_startup", [])
    monkeypatch.setattr(node_api.app.router, "on_shutdown", [])
    yield
    node_api._release_single_instance_lock()


def _auth_headers(token: str = TEST_TOKEN) -> Dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# ── Worker-count enforcement ────────────────────────────────────────────────


def test_single_worker_validation_accepts_one_and_rejects_unsafe_counts(monkeypatch) -> None:
    node_api._validate_single_worker_configuration([])

    monkeypatch.setenv("UVICORN_WORKERS", "1")
    monkeypatch.setenv("WEB_CONCURRENCY", "1")
    node_api._validate_single_worker_configuration([])

    for var, value in (
        ("UVICORN_WORKERS", "2"),
        ("WEB_CONCURRENCY", "4"),
        ("GUNICORN_WORKERS", "3"),
        ("ZELYR_NODE_WORKERS", "0"),
    ):
        monkeypatch.setenv(var, value)
        with pytest.raises(RuntimeError, match="exactly one"):
            node_api._validate_single_worker_configuration(["--workers", "4"])
        monkeypatch.delenv(var)

    for argv in (["--workers", "2"], ["--workers=5"], ["-w", "3"], ["-w4"]):
        with pytest.raises(RuntimeError, match="exactly one|multiple workers"):
            node_api._validate_single_worker_configuration(argv)

    node_api._validate_single_worker_configuration(["--workers", "1"])
    node_api._validate_single_worker_configuration(["-w", "1"])


def test_non_integer_worker_configuration_fails_closed(monkeypatch) -> None:
    monkeypatch.setenv("UVICORN_WORKERS", "many")
    with pytest.raises(RuntimeError, match="must be an integer"):
        node_api._validate_single_worker_configuration([])
    monkeypatch.delenv("UVICORN_WORKERS")

    with pytest.raises(RuntimeError, match="not an integer"):
        node_api._validate_single_worker_configuration(["--workers", "lots"])


@pytest.mark.asyncio
async def test_startup_event_rejects_unsafe_worker_count_before_engine(monkeypatch) -> None:
    monkeypatch.setenv("UVICORN_WORKERS", "2")

    def _engine_must_not_start():
        raise AssertionError("Engine initialization must not run with unsafe worker config")

    monkeypatch.setattr(node_api, "get_config", _engine_must_not_start)
    with pytest.raises(RuntimeError, match="multiple workers"):
        await node_api.startup_event()
    assert node_api.state.instance_lock_fd is None


@pytest.mark.asyncio
async def test_startup_event_rejects_unavailable_isolation_before_engine(monkeypatch) -> None:
    monkeypatch.setenv("ZELYR_REMOTE_SHELL_ISOLATION", "bwrap")
    monkeypatch.setattr(node_api.shutil, "which", lambda _name: None)

    def _engine_must_not_start():
        raise AssertionError("Engine initialization must not run when isolation is unavailable")

    monkeypatch.setattr(node_api, "get_config", _engine_must_not_start)
    with pytest.raises(RuntimeError, match="bwrap"):
        await node_api.startup_event()
    assert node_api.state.instance_lock_fd is None


def test_instance_lock_prevents_two_node_processes(tmp_path: Path) -> None:
    node_api._acquire_single_instance_lock()
    try:
        assert node_api.state.instance_lock_fd is not None
        with pytest.raises(RuntimeError, match="instance lock"):
            node_api._acquire_single_instance_lock()
    finally:
        node_api._release_single_instance_lock()

    assert node_api.state.instance_lock_fd is None
    # The lock is released and can be reacquired by the same process.
    node_api._acquire_single_instance_lock()
    node_api._release_single_instance_lock()


def test_instance_lock_rejects_symlink_without_touching_target(tmp_path: Path, monkeypatch) -> None:
    victim = tmp_path / "victim.txt"
    victim.write_text("do-not-truncate\n", encoding="utf-8")
    lock_path = tmp_path / "node_api.instance.lock"
    lock_path.symlink_to(victim)
    monkeypatch.setattr(node_api, "state_file", lambda *parts: lock_path)

    with pytest.raises(RuntimeError, match="Unable to open instance lock"):
        node_api._acquire_single_instance_lock()

    assert node_api.state.instance_lock_fd is None
    assert victim.read_text(encoding="utf-8") == "do-not-truncate\n"
    assert lock_path.is_symlink()


def test_instance_lock_tightens_state_directory_permissions(tmp_path: Path, monkeypatch) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    os.chmod(state_dir, 0o777)
    lock_path = state_dir / "node_api.instance.lock"
    monkeypatch.setattr(node_api, "state_file", lambda *parts: lock_path)

    node_api._acquire_single_instance_lock()
    try:
        assert (os.lstat(state_dir).st_mode & 0o777) == 0o700
    finally:
        node_api._release_single_instance_lock()


def test_instance_lock_tightens_existing_permissions(tmp_path: Path, monkeypatch) -> None:
    lock_path = tmp_path / "node_api.instance.lock"
    lock_path.write_text("stale\n", encoding="utf-8")
    os.chmod(lock_path, 0o666)
    monkeypatch.setattr(node_api, "state_file", lambda *parts: lock_path)

    node_api._acquire_single_instance_lock()
    try:
        assert (os.lstat(lock_path).st_mode & 0o777) == 0o600
    finally:
        node_api._release_single_instance_lock()


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX FIFO support required")
def test_instance_lock_rejects_non_regular_file(tmp_path: Path, monkeypatch) -> None:
    lock_path = tmp_path / "node_api.instance.lock"
    os.mkfifo(lock_path)
    monkeypatch.setattr(node_api, "state_file", lambda *parts: lock_path)

    with pytest.raises(RuntimeError, match="not a regular file"):
        node_api._acquire_single_instance_lock()
    assert node_api.state.instance_lock_fd is None


def test_instance_lock_fails_closed_without_fcntl(monkeypatch) -> None:
    monkeypatch.setattr(
        node_api,
        "_load_fcntl",
        lambda: (_ for _ in ()).throw(ImportError("fcntl unavailable")),
    )

    with pytest.raises(RuntimeError, match="requires POSIX fcntl"):
        node_api._acquire_single_instance_lock()
    assert node_api.state.instance_lock_fd is None


@pytest.mark.asyncio
async def test_startup_releases_lock_when_engine_initialization_fails(monkeypatch) -> None:
    def _fail_config():
        raise RuntimeError("engine init boom")

    monkeypatch.setattr(node_api, "get_config", _fail_config)
    with pytest.raises(RuntimeError, match="engine init boom"):
        await node_api.startup_event()
    assert node_api.state.instance_lock_fd is None


@pytest.mark.asyncio
async def test_shutdown_releases_lock_even_when_engine_shutdown_fails(monkeypatch) -> None:
    node_api._acquire_single_instance_lock()
    engine = MagicMock()
    engine.shutdown.side_effect = RuntimeError("shutdown boom")
    monkeypatch.setattr(node_api.state, "engine", engine)
    monkeypatch.setattr(node_api.state, "memory", MagicMock())
    monkeypatch.setattr(node_api.state, "ollama", MagicMock())

    with pytest.raises(RuntimeError, match="shutdown boom"):
        await node_api.shutdown_event()
    assert node_api.state.instance_lock_fd is None


# ── Token provisioning ───────────────────────────────────────────────────────


def test_token_provisioning_is_private_random_and_non_overwriting(tmp_path: Path) -> None:
    token_path = tmp_path / "private-state" / "remote_shell.token"
    created = provision_remote_shell_token(token_path)

    assert created == token_path
    st = os.lstat(token_path)
    assert (st.st_mode & 0o777) == 0o600
    parent_st = os.lstat(token_path.parent)
    assert (parent_st.st_mode & 0o777) == 0o700
    content = token_path.read_text(encoding="utf-8").strip()
    assert len(content) >= MIN_REMOTE_SHELL_TOKEN_LENGTH
    assert content != TEST_TOKEN

    with pytest.raises(FileExistsError, match="Refusing to overwrite"):
        provision_remote_shell_token(token_path)
    assert token_path.read_text(encoding="utf-8").strip() == content

    replacement = provision_remote_shell_token(token_path, overwrite=True)
    assert replacement == token_path
    assert token_path.read_text(encoding="utf-8").strip() != content
    assert (os.lstat(token_path).st_mode & 0o777) == 0o600


def test_default_token_path_is_state_dir_and_provisioned_privately(
    tmp_path: Path, monkeypatch
) -> None:
    from zelyr.server.remote_shell_credentials import resolve_remote_shell_token_path

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    expected = tmp_path / ".zelyr" / "remote_shell.token"
    assert resolve_remote_shell_token_path() == expected

    created = provision_remote_shell_token()
    assert created == expected
    assert (os.lstat(expected).st_mode & 0o777) == 0o600
    assert (os.lstat(expected.parent).st_mode & 0o777) == 0o700


def test_token_provisioning_rejects_symlink_destination(tmp_path: Path) -> None:
    real = tmp_path / "real.token"
    real.write_text(TEST_TOKEN, encoding="utf-8")
    link = tmp_path / "remote_shell.token"
    link.symlink_to(real)

    with pytest.raises((FileExistsError, PermissionError)):
        provision_remote_shell_token(link, overwrite=True)
    assert link.is_symlink()
    assert real.read_text(encoding="utf-8") == TEST_TOKEN


def test_token_provisioning_tightens_parent_and_existing_file_permissions(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    os.chmod(state_dir, 0o777)
    token_path = state_dir / "remote_shell.token"
    token_path.write_text("old-token-value\n", encoding="utf-8")
    os.chmod(token_path, 0o666)

    provision_remote_shell_token(token_path, overwrite=True)

    assert (os.lstat(state_dir).st_mode & 0o777) == 0o700
    assert (os.lstat(token_path).st_mode & 0o777) == 0o600
    assert token_path.read_text(encoding="utf-8").strip() != "old-token-value"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX FIFO support required")
def test_token_provisioning_rejects_fifo_without_blocking(tmp_path: Path) -> None:
    token_path = tmp_path / "remote_shell.token"
    os.mkfifo(token_path)

    with pytest.raises(PermissionError, match="non-regular"):
        provision_remote_shell_token(token_path, overwrite=True)
    assert stat.S_ISFIFO(os.lstat(token_path).st_mode)


def test_atomic_token_replacement_never_exposes_partial_token(tmp_path: Path) -> None:
    token_path = tmp_path / "remote_shell.token"
    provision_remote_shell_token(token_path)

    observed: List[str] = []
    stop = threading.Event()

    def _reader() -> None:
        while not stop.is_set():
            try:
                observed.append(token_path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                observed.append("")

    reader = threading.Thread(target=_reader)
    reader.start()
    try:
        for _ in range(20):
            provision_remote_shell_token(token_path, overwrite=True)
    finally:
        stop.set()
        reader.join(timeout=5)

    assert observed
    for value in observed:
        assert value.endswith("\n")
        assert len(value.strip()) >= MIN_REMOTE_SHELL_TOKEN_LENGTH
    assert (os.lstat(token_path).st_mode & 0o777) == 0o600


def test_atomic_token_replacement_failure_preserves_old_and_cleans_temp(
    tmp_path: Path, monkeypatch
) -> None:
    token_path = tmp_path / "remote_shell.token"
    provision_remote_shell_token(token_path)
    old_value = token_path.read_text(encoding="utf-8")

    def _fail_replace(_src, _dst):
        raise OSError("simulated replace failure")

    monkeypatch.setattr("zelyr.server.remote_shell_credentials.os.replace", _fail_replace)
    with pytest.raises(OSError, match="simulated replace failure"):
        provision_remote_shell_token(token_path, overwrite=True)

    assert token_path.read_text(encoding="utf-8") == old_value
    leftovers = [p for p in tmp_path.iterdir() if p.name.startswith(f".{token_path.name}.")]
    assert leftovers == []


def test_atomic_token_replacement_uses_same_directory_and_fsyncs_parent(
    tmp_path: Path, monkeypatch
) -> None:
    token_path = tmp_path / "remote_shell.token"
    provision_remote_shell_token(token_path)

    captured: Dict[str, Any] = {}
    fsynced: List[Path] = []
    real_mkstemp = credentials_module.tempfile.mkstemp

    def _capture_mkstemp(*args, **kwargs):
        captured["dir"] = kwargs.get("dir")
        return real_mkstemp(*args, **kwargs)

    monkeypatch.setattr(credentials_module.tempfile, "mkstemp", _capture_mkstemp)
    monkeypatch.setattr(credentials_module, "_fsync_directory", lambda p: fsynced.append(p))

    provision_remote_shell_token(token_path, overwrite=True)

    assert captured["dir"] == str(tmp_path)
    assert fsynced == [tmp_path]


def test_provisioned_token_authenticates_and_insecure_mode_is_refused(
    tmp_path: Path, monkeypatch
) -> None:
    token_path = tmp_path / "remote_shell.token"
    provision_remote_shell_token(token_path)
    token = token_path.read_text(encoding="utf-8").strip()

    monkeypatch.setattr(
        node_api,
        "state_file",
        lambda *parts: token_path if parts[0] == "remote_shell.token" else tmp_path / parts[0],
    )
    spawns: List[str] = []

    async def _mock_spawn(*_a, **_kw):
        spawns.append("spawned")
        return _FakeProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_shell", _mock_spawn)

    client = TestClient(node_api.app, client=("127.0.0.1", 50000))
    ok = client.post("/execute_shell", headers=_auth_headers(token), json={"command": "echo ok"})
    assert ok.status_code == 200
    assert ok.json()["stdout"] == "ok\n"
    assert spawns == ["spawned"]

    os.chmod(token_path, 0o644)
    refused = client.post("/execute_shell", headers=_auth_headers(token), json={"command": "echo ok"})
    assert refused.status_code == 503
    assert spawns == ["spawned"]


def test_token_source_precedence_and_file_override(tmp_path: Path, monkeypatch) -> None:
    custom = tmp_path / "custom-remote-shell.token"
    provision_remote_shell_token(custom)
    file_token = custom.read_text(encoding="utf-8").strip()
    env_token = "environment-token-9d2f7c1a"
    memory_token = "memory-token-3b8e6f4d"

    monkeypatch.setenv("ZELYR_REMOTE_SHELL_TOKEN_FILE", str(custom))

    async def _mock_spawn(*_a, **_kw):
        return _FakeProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_shell", _mock_spawn)
    client = TestClient(node_api.app, client=("127.0.0.1", 50000))

    assert client.post(
        "/execute_shell", headers=_auth_headers(file_token), json={"command": "echo ok"}
    ).status_code == 200

    # Environment token wins over the token file.
    monkeypatch.setenv("ZELYR_REMOTE_SHELL_TOKEN", env_token)
    assert client.post(
        "/execute_shell", headers=_auth_headers(file_token), json={"command": "echo ok"}
    ).status_code == 401
    assert client.post(
        "/execute_shell", headers=_auth_headers(env_token), json={"command": "echo ok"}
    ).status_code == 200

    # Programmatically embedded state token wins over the environment.
    monkeypatch.setattr(node_api.state, "remote_shell_token", memory_token)
    assert client.post(
        "/execute_shell", headers=_auth_headers(env_token), json={"command": "echo ok"}
    ).status_code == 401
    assert client.post(
        "/execute_shell", headers=_auth_headers(memory_token), json={"command": "echo ok"}
    ).status_code == 200


# ── Proxy headers / IP perimeter ─────────────────────────────────────────────


def test_forwarding_headers_never_bypass_ip_checks(monkeypatch) -> None:
    monkeypatch.setenv("ZELYR_REMOTE_SHELL_TOKEN", TEST_TOKEN)
    spawns: List[str] = []

    async def _mock_spawn(*_a, **_kw):
        spawns.append("spawned")
        return _FakeProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_shell", _mock_spawn)

    # A public client stays rejected regardless of claimed forwarding headers.
    public = TestClient(node_api.app, client=("8.8.8.8", 50000))
    for headers in (
        {"X-Forwarded-For": "127.0.0.1"},
        {"X-Real-IP": "127.0.0.1"},
        {"Forwarded": "for=127.0.0.1"},
        {"CF-Connecting-IP": "127.0.0.1"},
    ):
        resp = public.post(
            "/execute_shell",
            headers={**_auth_headers(), **headers},
            json={"command": "id"},
        )
        assert resp.status_code == 403

    # A loopback peer carrying proxy headers is also refused: no trusted proxy
    # configuration exists, so accepting it would legitimize a reverse proxy.
    local = TestClient(node_api.app, client=("127.0.0.1", 50000))
    for headers in (
        {"X-Forwarded-For": "203.0.113.9"},
        {"X-Real-IP": "203.0.113.9"},
        {"Forwarded": "for=203.0.113.9"},
    ):
        resp = local.post(
            "/execute_shell",
            headers={**_auth_headers(), **headers},
            json={"command": "id"},
        )
        assert resp.status_code == 403

    direct = local.post("/execute_shell", headers=_auth_headers(), json={"command": "echo ok"})
    assert direct.status_code == 200
    assert spawns == ["spawned"]


# ── Optional isolation mode ──────────────────────────────────────────────────


def test_isolation_configuration_fails_closed_when_invalid_or_unavailable(monkeypatch) -> None:
    monkeypatch.setenv("ZELYR_REMOTE_SHELL_ISOLATION", "docker")
    with pytest.raises(RuntimeError, match="must be 'off' or 'bwrap'"):
        node_api._validate_remote_shell_isolation_configuration()

    monkeypatch.setenv("ZELYR_REMOTE_SHELL_ISOLATION", "bwrap")
    monkeypatch.setenv("ZELYR_REMOTE_SHELL_ISOLATION_NETWORK", "perhaps")
    with pytest.raises(RuntimeError, match="must be one of"):
        node_api._validate_remote_shell_isolation_configuration()

    monkeypatch.setenv("ZELYR_REMOTE_SHELL_ISOLATION_NETWORK", "0")
    monkeypatch.setattr(node_api.shutil, "which", lambda _name: None)
    with pytest.raises(RuntimeError, match="bwrap"):
        node_api._validate_remote_shell_isolation_configuration()

    monkeypatch.setattr(
        node_api.shutil,
        "which",
        lambda name: "/usr/bin/bwrap" if name == "bwrap" else None,
    )
    with pytest.raises(RuntimeError, match="prlimit"):
        node_api._validate_remote_shell_isolation_configuration()


def test_prlimit_must_be_inside_bound_system_tree(monkeypatch) -> None:
    monkeypatch.setattr(node_api.shutil, "which", lambda _name: "/nix/store/example/prlimit")
    assert node_api._find_isolation_prlimit() is None


def test_isolation_request_fails_closed_without_spawning(monkeypatch) -> None:
    monkeypatch.setenv("ZELYR_REMOTE_SHELL_TOKEN", TEST_TOKEN)
    monkeypatch.setenv("ZELYR_REMOTE_SHELL_ISOLATION", "bwrap")
    monkeypatch.setattr(node_api.shutil, "which", lambda _name: None)

    async def _fail_spawn(*_a, **_kw):
        raise AssertionError("No subprocess may spawn when isolation is unavailable")

    monkeypatch.setattr(asyncio, "create_subprocess_shell", _fail_spawn)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fail_spawn)

    client = TestClient(node_api.app, client=("127.0.0.1", 50000))
    resp = client.post("/execute_shell", headers=_auth_headers(), json={"command": "id"})
    assert resp.status_code == 503
    assert "bwrap" in resp.json()["detail"]


def test_isolation_request_fails_closed_without_prlimit(monkeypatch) -> None:
    monkeypatch.setenv("ZELYR_REMOTE_SHELL_TOKEN", TEST_TOKEN)
    monkeypatch.setenv("ZELYR_REMOTE_SHELL_ISOLATION", "bwrap")
    monkeypatch.setattr(
        node_api.shutil,
        "which",
        lambda name: "/usr/bin/bwrap" if name == "bwrap" else None,
    )

    async def _fail_spawn(*_a, **_kw):
        raise AssertionError("No subprocess may spawn without the file-size limiter")

    monkeypatch.setattr(asyncio, "create_subprocess_shell", _fail_spawn)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fail_spawn)

    client = TestClient(node_api.app, client=("127.0.0.1", 50000))
    resp = client.post("/execute_shell", headers=_auth_headers(), json={"command": "id"})
    assert resp.status_code == 503
    assert "prlimit" in resp.json()["detail"]


def test_isolation_mode_uses_bwrap_exec_and_network_flag(monkeypatch) -> None:
    monkeypatch.setenv("ZELYR_REMOTE_SHELL_TOKEN", TEST_TOKEN)
    monkeypatch.setenv("ZELYR_REMOTE_SHELL_ISOLATION", "bwrap")
    monkeypatch.setattr(
        node_api.shutil,
        "which",
        lambda name: {"bwrap": "/usr/bin/bwrap", "prlimit": "/usr/bin/prlimit"}.get(name),
    )
    calls: List[tuple[List[str], Dict[str, Any]]] = []

    async def _mock_exec(*args, **kwargs):
        calls.append((list(args), dict(kwargs)))
        return _FakeProcess(stdout=b"sandboxed\n")

    async def _shell_must_not_run(*_a, **_kw):
        raise AssertionError("Isolation mode must not use create_subprocess_shell")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _mock_exec)
    monkeypatch.setattr(asyncio, "create_subprocess_shell", _shell_must_not_run)

    client = TestClient(node_api.app, client=("100.64.0.7", 50000))
    resp = client.post("/execute_shell", headers=_auth_headers(), json={"command": "echo sandboxed"})
    assert resp.status_code == 200
    assert resp.json()["stdout"] == "sandboxed\n"

    argv, kwargs = calls[0]
    assert argv[0].endswith("bwrap")
    assert "--ro-bind" in argv and "/usr" in argv and "/bin" in argv
    assert "/lib" in argv and "/lib64" in argv
    assert not any(
        argv[i] == "--ro-bind" and argv[i + 1] == "/" and argv[i + 2] == "/"
        for i in range(len(argv) - 2)
    )
    assert "/home" not in argv and "/root" not in argv and "/etc/shadow" not in argv
    assert "/workspace" in argv
    assert "--tmpfs" in argv and "/tmp" in argv and "/run" in argv and "/var/tmp" in argv
    assert "--symlink" in argv and "/var/run" in argv
    assert "--remount-ro" in argv and "/" in argv
    assert "--unshare-net" in argv
    assert "/usr/bin/prlimit" in argv
    assert any(arg.startswith("--fsize=") for arg in argv)
    assert argv[-3:] == ["/bin/bash", "-c", "echo sandboxed"]
    assert kwargs["cwd"]
    assert kwargs["env"]["HOME"] == "/workspace"
    assert kwargs["env"]["PWD"] == "/workspace"
    assert kwargs["env"]["TMPDIR"] == "/tmp"

    calls.clear()
    monkeypatch.setenv("ZELYR_REMOTE_SHELL_ISOLATION_NETWORK", "1")
    resp_net = client.post("/execute_shell", headers=_auth_headers(), json={"command": "echo net"})
    assert resp_net.status_code == 200
    assert "--unshare-net" not in calls[0][0]
    assert "/etc/resolv.conf" in calls[0][0]


# ── Launcher binding defaults ────────────────────────────────────────────────


def _load_node_launcher():
    launcher_path = Path(__file__).resolve().parents[1] / "zelyr-node.py"
    spec = importlib.util.spec_from_file_location("zelyr_node_launcher_under_test", launcher_path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_launcher_defaults_to_loopback_without_tailscale() -> None:
    launcher = _load_node_launcher()

    assert launcher.select_bind_address() == "127.0.0.1"
    assert launcher.select_bind_address(explicit_bind="192.168.1.10") == "192.168.1.10"
    assert launcher.select_bind_address(no_tailscale=True) == "0.0.0.0"
    assert launcher.select_bind_address(tailscale_ip="100.64.0.42") == "100.64.0.42"
    assert launcher.select_bind_address(tailscale_ip=None) == "127.0.0.1"

    assert launcher.is_loopback_bind("127.0.0.1") is True
    assert launcher.is_loopback_bind("::1") is True
    assert launcher.is_loopback_bind("localhost") is True
    assert launcher.is_loopback_bind("0.0.0.0") is False
    assert launcher.is_loopback_bind("100.64.0.42") is False
