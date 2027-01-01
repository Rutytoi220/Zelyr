#!/usr/bin/env python3
"""Standalone stdlib-only client for Zelyr's Chromium Native Messaging IPC bridge.

Connects directly to the user-private AF_UNIX socket documented in
``docs/browser_bridge_spec.md`` (newline-delimited JSON framing, ``"v": 1``).
Zero Zelyr or third-party imports required.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import stat
import sys
import uuid
from pathlib import Path
from typing import Any, Dict, Optional

PROTOCOL_VERSION = 1
MAX_FRAME_BYTES = 1024 * 1024  # 1 MiB strict frame limit


def resolve_socket_path(override: Optional[str] = None) -> Path:
    """Resolve the active BrowserNativeHost AF_UNIX socket path."""
    if override and override.strip():
        return Path(os.path.expanduser(override.strip()))
    env_sock = os.environ.get("ZELYR_BROWSER_NATIVE_SOCKET", "").strip()
    if env_sock:
        return Path(os.path.expanduser(env_sock))
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if runtime_dir:
        return Path(runtime_dir) / "zelyr" / "browser_native_host.sock"
    data_home = os.environ.get("XDG_DATA_HOME", "").strip()
    base = Path(os.path.expanduser(data_home)) if data_home else Path.home() / ".local" / "share"
    return base / "zelyr" / "run" / "browser_native_host.sock"


def build_request(action: str, **params: Any) -> Dict[str, Any]:
    """Build a Drawstring v1 request object with a unique correlation id."""
    req_id = f"drawstring_{uuid.uuid4().hex[:12]}"
    return {"v": PROTOCOL_VERSION, "id": req_id, "action": action, **params}


def send_command(
    action: str,
    *,
    socket_path: Optional[Path] = None,
    timeout: float = 10.0,
    **params: Any,
) -> Dict[str, Any]:
    """Send one newline-delimited JSON request over AF_UNIX and return the reply dict."""
    sock_path = socket_path if socket_path is not None else resolve_socket_path()
    try:
        st = os.stat(sock_path)
    except OSError as exc:
        raise ConnectionError(
            f"Native browser socket not found at {sock_path}. "
            "Ensure Chromium is running with the Zelyr extension loaded "
            "(run `zelyr browser status` to check)."
        ) from exc
    if not stat.S_ISSOCK(st.st_mode):
        raise ConnectionError(f"Path exists but is not a Unix socket: {sock_path}")

    if not hasattr(socket, "AF_UNIX"):
        raise RuntimeError("AF_UNIX sockets are not supported on this platform.")

    payload = build_request(action, **params)
    raw_out = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
    if len(raw_out) > MAX_FRAME_BYTES:
        raise ValueError(f"Outgoing request exceeds {MAX_FRAME_BYTES} byte limit.")

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(str(sock_path))
        sock.sendall(raw_out)

        chunks = []
        total = 0
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            nl = chunk.find(b"\n")
            if nl != -1:
                chunks.append(chunk[:nl])
                total += nl
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > MAX_FRAME_BYTES:
                raise ValueError(f"Incoming response exceeds {MAX_FRAME_BYTES} byte limit.")

    raw_in = b"".join(chunks).strip()
    if not raw_in:
        raise ConnectionError("Native browser host closed connection without replying.")

    resp = json.loads(raw_in.decode("utf-8"))
    if not isinstance(resp, dict):
        raise ValueError("Native browser host returned a non-object JSON payload.")
    if resp.get("id") is not None and str(resp["id"]) != payload["id"]:
        raise ValueError(f"Mismatched response id '{resp.get('id')}' (expected '{payload['id']}').")
    return resp


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Standalone stdlib client for Zelyr's Chromium Native Messaging IPC bridge (v1)."
    )
    parser.add_argument("--socket", type=str, default=None, help="Override AF_UNIX socket path")
    parser.add_argument("--url", type=str, default=None, help="Optional URL to open in a new tab before snapshotting")
    parser.add_argument("--dom", action="store_true", default=False, help="Also request get_dom text")
    parser.add_argument("--timeout", type=float, default=10.0, help="Socket timeout in seconds (default: 10)")
    args = parser.parse_args(argv)

    sock_path = resolve_socket_path(args.socket)
    try:
        if args.url:
            opened = send_command("open_tab", socket_path=sock_path, timeout=args.timeout, url=args.url)
            if not opened.get("success", opened.get("status") != "error"):
                sys.stderr.write(f"open_tab failed: {opened.get('error', opened)}\n")
                return 1
            print(f"Opened tab: {opened.get('url', args.url)}")

        snap = send_command("get_page_snapshot", socket_path=sock_path, timeout=args.timeout)
        if not snap.get("success", snap.get("status") != "error"):
            sys.stderr.write(f"get_page_snapshot failed: {snap.get('error', snap)}\n")
            return 1

        if snap.get("title"):
            print(f"Title: {snap['title']}")
        if snap.get("url"):
            print(f"URL: {snap['url']}")
        if snap.get("snapshot"):
            print(snap["snapshot"])
        elif snap.get("elements"):
            print(json.dumps(snap["elements"], indent=2))

        if args.dom:
            dom = send_command("get_dom", socket_path=sock_path, timeout=args.timeout)
            if not dom.get("success", dom.get("status") != "error"):
                sys.stderr.write(f"get_dom failed: {dom.get('error', dom)}\n")
                return 1
            print("\n--- DOM ---")
            print(dom.get("content") or dom.get("dom") or json.dumps(dom, indent=2))
        return 0
    except (ConnectionError, RuntimeError, ValueError, OSError) as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
