"""Regression tests for the shared router, HTTP gateway, WhatsApp, Discord, and Stoat."""

from __future__ import annotations

import json
import stat
import threading
import http.client
from urllib.parse import urlencode, urlparse

import pytest

from zelyr.engine import workflows as wf
from zelyr.engine.chat_bridges import DiscordBridge, DiscordConfigStore, StoatBridge, StoatConfigStore, chunk_text
from zelyr.engine.gateway import GatewayConfigStore, WhatsAppConfigStore, create_gateway_server
from zelyr.engine.remote_router import dispatch_remote_message


def _http(method: str, url: str, body=None, token: str | None = None):
    # Use http.client directly: the test suite blocks urllib.request network IO.
    parsed = urlparse(url)
    connection = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=5)
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    path = parsed.path + (f"?{parsed.query}" if parsed.query else "")
    try:
        connection.request(method, path, body=data, headers=headers)
        response = connection.getresponse()
        raw = response.read().decode("utf-8")
        return response.status, raw
    finally:
        connection.close()


def _start(server):
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    return f"http://127.0.0.1:{port}", server, thread


def test_remote_router_dispatch_commands(tmp_path, monkeypatch):
    """The shared router handles commands and bounded free-text delegation."""
    config_dir = tmp_path / "config"
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(config_dir))
    wf.WorkflowStore(config_dir).save(
        "router-demo",
        {"name": "router-demo", "nodes": [{"id": "e", "type": "tool", "tool": "echo", "args": {"text": "routed"}}]},
    )
    assert dispatch_remote_message("/status", config_dir=config_dir).startswith("Zelyr status")
    assert dispatch_remote_message("/flow list", config_dir=config_dir).startswith("Workflows:")
    assert "routed" in dispatch_remote_message("/flow run router-demo", config_dir=config_dir)
    assert "Token Usage" in dispatch_remote_message("/usage")
    assert "Unknown command" in dispatch_remote_message("/nope")
    assert dispatch_remote_message("hello", orchestrator_runner=lambda prompt: f"echo:{prompt}") == "echo:hello"


def test_gateway_bearer_auth_status_flows_chat_and_whatsapp(tmp_path, monkeypatch):
    """Gateway endpoints enforce bearer auth and WhatsApp allowlisting."""
    config_dir = tmp_path / "config"
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(config_dir))
    monkeypatch.setenv("ZELYR_DISABLE_NOTIFY", "1")

    store = GatewayConfigStore(config_dir)
    gateway = store.setup(host="127.0.0.1", port=41146)
    token = gateway["bearer_token"]
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
    assert stat.S_IMODE(config_dir.stat().st_mode) == 0o700

    wa_store = WhatsAppConfigStore(config_dir)
    wa_store.setup(
        mode="bridge",
        verify_token="verify-123",
        api_url="http://127.0.0.1:9999",
        allowed_phone_numbers=["15550001111"],
    )
    assert stat.S_IMODE(wa_store.path.stat().st_mode) == 0o600

    wf.WorkflowStore(config_dir).save(
        "gw-demo",
        {"name": "gw-demo", "nodes": [{"id": "e", "type": "tool", "tool": "echo", "args": {"text": "gw-ok"}}]},
    )

    replies = []

    def wa_transport(url, data=None):
        replies.append((url, dict(data or {})))
        return {"ok": True}

    server = create_gateway_server(
        "127.0.0.1",
        0,
        config_dir=config_dir,
        transport=wa_transport,
        orchestrator_runner=lambda prompt: f"gw:{prompt}",
    )
    base, server, thread = _start(server)
    try:
        status, raw = _http("GET", f"{base}/v1/health")
        assert status == 200 and json.loads(raw)["service"] == "zelyr-gateway"

        status, _ = _http("GET", f"{base}/v1/status")
        assert status == 401
        status, raw = _http("GET", f"{base}/v1/status", token="wrong")
        assert status == 401
        status, raw = _http("GET", f"{base}/v1/status", token=token)
        assert status == 200
        payload = json.loads(raw)
        assert payload["ok"] and "memory" in payload["status"]

        status, raw = _http("GET", f"{base}/v1/flows", token=token)
        assert status == 200
        assert {item["name"] for item in json.loads(raw)["flows"]} >= {"gw-demo"}

        status, raw = _http("POST", f"{base}/v1/flows/gw-demo/run", token=token)
        assert status == 200
        assert json.loads(raw)["status"] == "completed"

        status, raw = _http("POST", f"{base}/v1/chat", {"message": "/status", "session_id": "abc"}, token=token)
        assert status == 200
        chat = json.loads(raw)
        assert chat["ok"] and "Zelyr status" in chat["reply"] and chat["session_id"] == "abc"

        status, raw = _http("POST", f"{base}/v1/chat", {"message": "hello"}, token=token)
        assert status == 200
        assert json.loads(raw)["reply"] == "gw:hello"

        query = urlencode({"hub.mode": "subscribe", "hub.verify_token": "verify-123", "hub.challenge": "challenge-xyz"})
        status, raw = _http("GET", f"{base}/v1/channels/whatsapp?{query}")
        assert status == 200 and raw == "challenge-xyz"
        bad_query = urlencode({"hub.mode": "subscribe", "hub.verify_token": "wrong", "hub.challenge": "x"})
        status, _ = _http("GET", f"{base}/v1/channels/whatsapp?{bad_query}")
        assert status == 403

        evolution = {
            "data": [
                {"key": {"remoteJid": "999@s.whatsapp.net", "id": "x"}, "message": {"conversation": "/status"}},
                {"key": {"remoteJid": "15550001111@s.whatsapp.net", "id": "y"}, "message": {"conversation": "/status"}},
            ]
        }
        status, raw = _http("POST", f"{base}/v1/channels/whatsapp", evolution)
        assert status == 200
        result = json.loads(raw)
        assert result["processed"] == 1 and result["ignored"] == 1
        assert replies and replies[-1][1].get("to") == "15550001111"

        cloud = {
            "entry": [
                {
                    "changes": [
                        {
                            "value": {
                                "messages": [
                                    {"from": "15550001111", "id": "m1", "text": {"body": "/heartbeat"}}
                                ]
                            }
                        }
                    ]
                }
            ]
        }
        status, raw = _http("POST", f"{base}/v1/channels/whatsapp", cloud)
        assert status == 200
        assert json.loads(raw)["processed"] == 1
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_discord_and_stoat_bridges_allowlists_and_chunking(tmp_path, monkeypatch):
    """Bridges skip bot/unauthorized senders, route replies, and chunk long output."""
    config_dir = tmp_path / "config"
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(config_dir))
    monkeypatch.setenv("ZELYR_DISABLE_NOTIFY", "1")

    discord_store = DiscordConfigStore(config_dir)
    discord_store.setup(
        bot_token="discord-token",
        channel_id="123",
        allowed_user_ids=["u1"],
        bot_user_id="bot1",
    )
    assert stat.S_IMODE(discord_store.path.stat().st_mode) == 0o600
    discord_calls = []

    def discord_transport(method, url, data=None, headers=None):
        discord_calls.append((method, url, dict(data or {}), dict(headers or {})))
        if method == "GET" and "/messages" in url and "after=" in url:
            return [
                {"id": "1", "author": {"id": "bot1", "bot": True}, "content": "self loop"},
                {"id": "2", "author": {"id": "u2", "bot": False}, "content": "unauthorized"},
                {"id": "3", "author": {"id": "u1", "bot": False}, "content": "hello discord"},
            ]
        return {"id": "99"}

    bridge = DiscordBridge(
        config_dir,
        transport=discord_transport,
        orchestrator_runner=lambda prompt: "D" * 4500,
    )
    result = bridge.poll_once()
    assert result["ok"] is True
    assert result["processed"] == 1
    assert result["skipped"] == 2
    posts = [call for call in discord_calls if call[0] == "POST"]
    assert len(posts) == 3
    assert all(len(call[2]["content"]) <= 2000 for call in posts)
    assert discord_store.load()["last_message_ids"]["123"] == "3"

    stoat_store = StoatConfigStore(config_dir)
    stoat_store.setup(
        bot_token="stoat-token",
        api_url="http://127.0.0.1:9998/api",
        channel_id="chan1",
        allowed_user_ids=["user-ok"],
        bot_user_id="stoat-bot",
    )
    assert stat.S_IMODE(stoat_store.path.stat().st_mode) == 0o600
    stoat_calls = []

    def stoat_transport(method, url, data=None, headers=None):
        stoat_calls.append((method, url, dict(data or {}), dict(headers or {})))
        if method == "GET":
            return {
                "messages": [
                    {"_id": "a1", "author_id": "stoat-bot", "content": "self loop"},
                    {"_id": "a2", "author_id": "stranger", "content": "unauthorized"},
                    {"_id": "a3", "author_id": "user-ok", "content": "hello stoat"},
                ]
            }
        return {"ok": True}

    stoat_bridge = StoatBridge(
        config_dir,
        transport=stoat_transport,
        orchestrator_runner=lambda prompt: "stoat reply",
    )
    result = stoat_bridge.poll_once()
    assert result["ok"] is True
    assert result["processed"] == 1
    assert result["skipped"] == 2
    assert any(call[0] == "POST" and call[2].get("content") == "stoat reply" for call in stoat_calls)
    assert all(call[3].get("x-bot-token") == "stoat-token" for call in stoat_calls)
    assert stoat_store.load()["last_message_ids"]["chan1"] == "a3"

    chunks = chunk_text("y" * 5000)
    assert len(chunks) == 3 and all(len(part) <= 2000 for part in chunks)


def test_workflow_notify_node_broadcasts_to_configured_channels(tmp_path, monkeypatch):
    """A notify node interpolates step output and delivers via injected transports."""
    config_dir = tmp_path / "config"
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(config_dir))
    from zelyr.engine.chat_bridges import DiscordConfigStore, StoatConfigStore
    from zelyr.engine.gateway import WhatsAppConfigStore
    from zelyr.engine.telegram_bridge import TelegramConfigStore

    TelegramConfigStore(config_dir).setup("tg-token", "42")
    DiscordConfigStore(config_dir).setup(bot_token="dc-token", channel_id="chan-dc")
    StoatConfigStore(config_dir).setup(bot_token="st-token", channel_id="chan-st", api_url="http://127.0.0.1:9997/api")
    WhatsAppConfigStore(config_dir).setup(
        mode="bridge", api_url="http://127.0.0.1:9996", allowed_phone_numbers=["15550001111"]
    )

    sent = {"telegram": [], "discord": [], "stoat": [], "whatsapp": []}

    def tg_transport(url, data=None, timeout=30.0):
        sent["telegram"].append(dict(data or {}))
        return {"ok": True}

    def dc_transport(method, url, data=None, headers=None):
        sent["discord"].append(dict(data or {}))
        return {"id": "x"}

    def st_transport(method, url, data=None, headers=None):
        sent["stoat"].append(dict(data or {}))
        return {"ok": True}

    def wa_transport(url, data=None):
        sent["whatsapp"].append(dict(data or {}))
        return {"ok": True}

    wf.WorkflowStore(config_dir).save(
        "notify-demo",
        {
            "name": "notify-demo",
            "start": "echo",
            "nodes": [
                {"id": "echo", "type": "tool", "tool": "echo", "args": {"text": "disk full"}, "next": "alert"},
                {
                    "id": "alert",
                    "type": "notify",
                    "channel": "all",
                    "message": "Workflow alert: {{steps.echo.output}}",
                },
            ],
        },
    )

    import asyncio

    result = asyncio.run(
        wf.run_workflow(
            "notify-demo",
            config_dir=config_dir,
            notification_transports={
                "telegram": tg_transport,
                "discord": dc_transport,
                "stoat": st_transport,
                "whatsapp": wa_transport,
            },
        )
    )
    assert result["ok"] is True
    notify_step = result["steps"][-1]
    assert notify_step["type"] == "notify"
    summary = json.loads(notify_step["output"])
    assert summary["ok"] is True
    assert {item["channel"] for item in summary["sent"]} == {"telegram", "discord", "stoat", "whatsapp"}
    for channel, messages in sent.items():
        assert messages, channel
        assert any("disk full" in str(msg.get("text") or msg.get("content")) for msg in messages)


def test_heartbeat_alert_forwards_to_remote_transport_only(tmp_path, monkeypatch):
    """HEARTBEAT_ALERT forwards a concise alert; HEARTBEAT_OK stays remote-silent."""
    monkeypatch.setenv("ZELYR_DISABLE_NOTIFY", "1")
    from zelyr.engine import skills_and_memory as sms
    from zelyr.engine.telegram_bridge import TelegramConfigStore

    config_dir = tmp_path / "config"
    TelegramConfigStore(config_dir).setup("tg-token", "42")
    heartbeat = config_dir / "HEARTBEAT.md"
    config_dir.mkdir(exist_ok=True)
    heartbeat.write_text("- [ ] disk-usage-above-0%\n", encoding="utf-8")

    calls = []

    def tg_transport(url, data=None, timeout=30.0):
        calls.append(dict(data or {}))
        return {"ok": True}

    alert = sms.run_heartbeat_check(config_dir, remote_transport={"telegram": tg_transport})
    assert alert["status"] == "HEARTBEAT_ALERT"
    assert alert["remote"]["ok"] is True
    assert alert["remote"]["sent"][0]["channel"] == "telegram"
    assert calls and "HEARTBEAT_ALERT" in calls[-1].get("text", "")

    heartbeat.write_text("- [ ] disk-usage-above-100%\n", encoding="utf-8")
    healthy = sms.run_heartbeat_check(config_dir, remote_transport={"telegram": tg_transport})
    assert healthy["status"] == "HEARTBEAT_OK"
    assert "remote" not in healthy
    assert len(calls) == 1


def test_approval_queue_notify_deny_allow_and_hard_denial(tmp_path, monkeypatch):
    """Approval tickets persist 0o600, notify, deny/approve, and never execute hard denials."""
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(tmp_path / "config"))
    config_dir = tmp_path / "config"
    monkeypatch.setenv("ZELYR_DISABLE_NOTIFY", "1")
    from zelyr.engine import approvals
    from zelyr.engine.telegram_bridge import TelegramConfigStore

    TelegramConfigStore(config_dir).setup("tg-token", "42")
    sent = []

    def tg_transport(url, data=None, timeout=30.0):
        sent.append(dict(data or {}))
        return {"ok": True}

    created = approvals.create_approval_request(
        "echo",
        {"text": "approved-text"},
        "Policy confirmation required.",
        config_dir=config_dir,
        notify_transports={"telegram": tg_transport},
    )
    ticket = created["approval"]
    approval_id = ticket["id"]
    assert approval_id.startswith("apr_")
    assert created["notification"]["sent"][0]["channel"] == "telegram"
    assert any(approval_id in str(msg.get("text")) for msg in sent)
    approvals_path = config_dir / "pending_approvals.json"
    assert stat.S_IMODE(approvals_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(config_dir.stat().st_mode) == 0o700
    assert [t["id"] for t in approvals.list_pending_approvals(config_dir)] == [approval_id]
    assert approval_id in dispatch_remote_message("/approvals", config_dir=config_dir)

    denied = dispatch_remote_message(f"/deny {approval_id}", config_dir=config_dir)
    assert "denied" in denied
    assert approvals.list_pending_approvals(config_dir) == []
    assert approvals.resolve_approval(approval_id, approved=True, config_dir=config_dir)["ok"] is False

    approved_created = approvals.create_approval_request(
        "echo",
        {"text": "execute-me"},
        "Confirm echo",
        config_dir=config_dir,
        notify_transports={"telegram": tg_transport},
    )
    approved_id = approved_created["approval"]["id"]
    result = dispatch_remote_message(f"/approve {approved_id}", config_dir=config_dir)
    assert "execution=completed" in result
    assert "execute-me" in result
    assert approvals.list_pending_approvals(config_dir) == []

    dangerous = approvals.create_approval_request(
        "execute_command",
        {"command": "rm -rf / --no-preserve-root"},
        "Destructive command",
        config_dir=config_dir,
        notify_transports={"telegram": tg_transport},
    )
    blocked_id = dangerous["approval"]["id"]
    routed = dispatch_remote_message(f"/approve {blocked_id}", config_dir=config_dir)
    assert "blocked" in routed
    assert approvals.list_pending_approvals(config_dir) == []
    again = approvals.resolve_approval(blocked_id, approved=True, config_dir=config_dir)
    assert again["ok"] is False
    assert "already" in (again.get("error") or "").lower()


@pytest.mark.asyncio
async def test_headless_orchestrator_creates_remote_approval_ticket(tmp_path, monkeypatch):
    """A confirmation-required headless tool call is paused into the approval queue."""
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(tmp_path / "config"))
    config_dir = tmp_path / "config"
    monkeypatch.setenv("ZELYR_DISABLE_NOTIFY", "1")
    from zelyr.agents.native_orchestrator import NativeOrchestrator
    from zelyr.engine import approvals
    from zelyr.engine.execution_policy import ExecutionPolicyConfig, ExecutionPolicyEngine

    policy = ExecutionPolicyEngine(config=ExecutionPolicyConfig(policy_mode="conservative"))
    executed = []

    async def _exec(tool_name, args):
        executed.append((tool_name, args))
        return {"status": "success", "output": "should-not-run"}

    turns = 0

    async def _stream(_payload):
        nonlocal turns
        turns += 1
        if turns == 1:
            yield {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call_headless_1",
                                    "type": "function",
                                    "function": {
                                        "name": "manage_workspace_file",
                                        "arguments": json.dumps(
                                            {
                                                "action": "write",
                                                "path": str(tmp_path / "pending.txt"),
                                                "content": "needs approval",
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
            yield {"choices": [{"delta": {"content": "Paused for approval."}}]}

    orchestrator = NativeOrchestrator(
        stream_provider=_stream,
        tool_executor=_exec,
        max_steps=2,
        headless_approval=True,
        approval_source="test-remote",
    )
    orchestrator.execution_policy_engine = policy
    orchestrator.workspace_root = tmp_path
    schema = {
        "type": "function",
        "function": {
            "name": "manage_workspace_file",
            "description": "write files",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string"},
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
            },
        },
    }
    payload = {
        "messages": [{"role": "user", "content": "Write pending.txt"}],
        "tools": [schema],
    }
    async for _chunk in orchestrator.generate_stream(payload):
        pass

    assert executed == [], "headless confirmation-required call must not execute"
    tool_messages = [m for m in payload["messages"] if m.get("role") == "tool"]
    assert tool_messages
    tool_payload = json.loads(tool_messages[0]["content"])
    assert "Paused for approval [apr_" in tool_payload["detail"]
    assert "/approve apr_" in tool_payload["detail"]

    pending = approvals.list_pending_approvals(config_dir)
    assert len(pending) == 1
    assert pending[0]["tool"] == "manage_workspace_file"
    assert pending[0]["source"] == "test-remote"
    assert stat.S_IMODE((config_dir / "pending_approvals.json").stat().st_mode) == 0o600
    assert not (tmp_path / "pending.txt").exists()
