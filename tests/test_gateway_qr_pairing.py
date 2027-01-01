"""Unit tests for QR + 3-number confirmation pairing lifecycle and security controls."""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from zelyr.engine.gateway import PairingManager, build_qr_pairing_uri, create_gateway_server


def _http_json(method: str, url: str, payload: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8") or "{}"
        return exc.code, json.loads(body)


def test_qr_session_choices_unique_and_contain_target() -> None:
    pm = PairingManager()
    session = pm.start_qr_session(host_url="http://100.100.33.1:41146")
    assert len(session["choices"]) == 3
    assert len(set(session["choices"])) == 3
    assert session["target_number"] in session["choices"]
    assert session["qr_uri"] == build_qr_pairing_uri(
        "http://100.100.33.1:41146",
        session["pairing_id"],
        session["nonce"],
    )
    assert session["qr_uri"].startswith("zelyr://pair?host=")


def test_qr_confirm_success_single_use_and_no_secret_leak(tmp_path: Path) -> None:
    server = create_gateway_server(
        host="127.0.0.1",
        port=0,
        config_dir=tmp_path,
    )
    port = server.server_address[1]
    base = f"http://127.0.0.1:{port}"
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        st_start, session = _http_json("POST", f"{base}/v1/pair/start", {"host_url": base})
        assert st_start == 200
        pid = session["pairing_id"]
        nonce = session["nonce"]
        target = session["target_number"]

        # Status without nonce leaks no secrets, no target_number, no choices.
        st_stat, pub_stat = _http_json("GET", f"{base}/v1/pair/status/{pid}")
        assert st_stat == 200
        assert pub_stat["status"] == "pending"
        assert "target_number" not in pub_stat
        assert "token" not in pub_stat
        assert "choices" not in pub_stat

        # Status with valid nonce exposes choices only (still never target_number).
        st_ch, ch_stat = _http_json("GET", f"{base}/v1/pair/status/{pid}?nonce={nonce}")
        assert st_ch == 200
        assert ch_stat["choices"] == session["choices"]
        assert "target_number" not in ch_stat

        # Wrong nonce is rejected.
        st_bad_n, bad_n = _http_json(
            "POST",
            f"{base}/v1/pair/confirm",
            {"pairing_id": pid, "nonce": "wrong", "selected_number": target, "device_name": "Phone"},
        )
        assert st_bad_n == 409
        assert bad_n["ok"] is False

        # Correct number confirms once and issues credential.
        st_ok, ok_body = _http_json(
            "POST",
            f"{base}/v1/pair/confirm",
            {"pairing_id": pid, "nonce": nonce, "selected_number": target, "device_name": "Pixel 9"},
        )
        assert st_ok == 200
        assert ok_body["status"] == "confirmed"
        assert isinstance(ok_body["token"], str) and len(ok_body["token"]) >= 16

        # Replay fails.
        st_replay, replay_body = _http_json(
            "POST",
            f"{base}/v1/pair/confirm",
            {"pairing_id": pid, "nonce": nonce, "selected_number": target, "device_name": "Pixel 9"},
        )
        assert st_replay == 409
        assert replay_body["ok"] is False
        assert replay_body["status"] == "confirmed"
    finally:
        server.shutdown()
        server.server_close()


def test_qr_wrong_number_invalidates_after_max_attempts() -> None:
    pm = PairingManager()
    session = pm.start_qr_session(host_url="http://127.0.0.1:41146", max_attempts=2)
    pid = session["pairing_id"]
    nonce = session["nonce"]
    wrong = [c for c in session["choices"] if c != session["target_number"]]

    r1 = pm.confirm_qr_session(
        pid,
        nonce=nonce,
        selected_number=wrong[0],
        device_name="Phone",
        token_issuer=lambda: "never",
    )
    assert r1["ok"] is False
    assert r1["status"] == "retry"
    assert r1["attempts_remaining"] == 1

    r2 = pm.confirm_qr_session(
        pid,
        nonce=nonce,
        selected_number=wrong[1],
        device_name="Phone",
        token_issuer=lambda: "never",
    )
    assert r2["ok"] is False
    assert r2["status"] == "rejected"
    assert r2["attempts_remaining"] == 0

    # Even the right number fails after session invalidation.
    r3 = pm.confirm_qr_session(
        pid,
        nonce=nonce,
        selected_number=session["target_number"],
        device_name="Phone",
        token_issuer=lambda: "never",
    )
    assert r3["ok"] is False
    assert r3["status"] == "rejected"


def test_qr_expired_session_rejects_cleanly() -> None:
    pm = PairingManager()
    session = pm.start_qr_session(host_url="http://127.0.0.1:41146", ttl_seconds=10)
    pid = session["pairing_id"]
    with pm._lock:
        pm._requests[pid]["expires_at"] = time.monotonic() - 1.0

    status = pm.get_status(pid, nonce=session["nonce"])
    assert status["status"] == "expired"
    res = pm.confirm_qr_session(
        pid,
        nonce=session["nonce"],
        selected_number=session["target_number"],
        device_name="Phone",
        token_issuer=lambda: "never",
    )
    assert res["ok"] is False
    assert res["status"] == "expired"


def test_resolve_reachable_gateway_host_priority() -> None:
    from zelyr.engine.gateway import resolve_reachable_gateway_host

    # 1. tailscale serve HTTPS wins over everything.
    r1 = resolve_reachable_gateway_host(
        41146,
        tailscale_serve_fn=lambda: "https://my-pc.tailnet.ts.net",
        tailscale_ip_fn=lambda: "100.100.33.1",
        lan_ip_fn=lambda: "192.168.1.42",
    )
    assert r1 == {"url": "https://my-pc.tailnet.ts.net", "host": "my-pc.tailnet.ts.net", "scope": "Tailscale"}

    # 2. tailscale0 IPv4 wins over LAN IPv4.
    r2 = resolve_reachable_gateway_host(
        41146,
        tailscale_serve_fn=lambda: None,
        tailscale_ip_fn=lambda: "100.100.33.1",
        lan_ip_fn=lambda: "192.168.1.42",
    )
    assert r2 == {"url": "http://100.100.33.1:41146", "host": "100.100.33.1", "scope": "Tailscale"}
    assert "127.0.0.1" not in r2["url"]

    # 3. LAN IPv4 wins over loopback fallback.
    r3 = resolve_reachable_gateway_host(
        41146,
        tailscale_serve_fn=lambda: None,
        tailscale_ip_fn=lambda: None,
        lan_ip_fn=lambda: "192.168.1.42",
    )
    assert r3 == {"url": "http://192.168.1.42:41146", "host": "192.168.1.42", "scope": "LAN"}
    assert "127.0.0.1" not in r3["url"]

    # 4. Fallback only when no Tailscale/LAN exists.
    r4 = resolve_reachable_gateway_host(
        41146,
        tailscale_serve_fn=lambda: None,
        tailscale_ip_fn=lambda: None,
        lan_ip_fn=lambda: None,
    )
    assert r4["scope"] == "Local only"


def test_gateway_modal_narrow_and_wide_no_overflow() -> None:
    from zelyr.cli import tui

    fake_snap = {"running": True, "pid": 4242, "host": "0.0.0.0", "port": 41146}
    fake_host = {"url": "http://100.100.33.1:41146", "host": "100.100.33.1", "scope": "Tailscale"}
    fake_qr = {
        "pairing_id": "pid_test",
        "target_number": "42",
        "expires_in": 180,
        "qr_uri": "zelyr://pair?host=http%3A%2F%2F100.100.33.1%3A41146&id=pid_test&nonce=nce_test",
    }
    for modal_w, modal_h in ((56, 20), (96, 34)):
        inner_w = modal_w - 2
        ft = tui.render_gateway_modal_content(
            modal_width=modal_w,
            modal_height=modal_h,
            status_snapshot=fake_snap,
            host_info=fake_host,
            qr_session=fake_qr,
            qr_status="pending",
        )
        assert all(isinstance(x, tuple) and len(x) == 2 for x in ft)
        text = "".join(t for _, t in ft)
        for line in text.splitlines():
            assert len(line) <= inner_w, f"gateway modal overflow ({len(line)} > {inner_w}): {line!r}"
        assert "Target Number: 42" in text
        assert "Esc Close" in text
        if modal_w == 56:
            assert "Widen terminal" in text
