"""Tests for atomic pre-edit file backups and conflict-aware Undo."""

from __future__ import annotations

import asyncio
import concurrent.futures
import http.client
import json
import os
from pathlib import Path
from typing import Any, Dict

import pytest

from zelyr.core.file_backups import (
    BackupError,
    current_backup_records,
    current_tool_call_id,
    get_backup_dir,
    prepare_file_backup,
    undo_backup,
)
from zelyr.engine.gateway import GatewayConfigStore, create_gateway_server
from zelyr.tools.edit_file import EditFileTool
from zelyr.tools.workspace_file import ManageWorkspaceFileTool


@pytest.fixture()
def isolated_backup_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    bdir = tmp_path / "backups"
    monkeypatch.setenv("ZELYR_BACKUP_DIR", str(bdir))
    return bdir


def _read_meta(backup_dir: Path, backup_id: str) -> Dict[str, Any]:
    return json.loads((backup_dir / "meta" / f"{backup_id}.json").read_text(encoding="utf-8"))


def test_modify_snapshot_and_undo_restores_exact_bytes(tmp_path: Path, isolated_backup_dir: Path) -> None:
    target = tmp_path / "notes.txt"
    original_bytes = b"line 1\r\nline 2\n"
    target.write_bytes(original_bytes)

    tool = EditFileTool()
    res = tool.execute(path=str(target), old_text="line 2", new_text="LINE TWO", workspace_root=str(tmp_path))
    assert res.success is True
    assert "LINE TWO" in target.read_text(encoding="utf-8")

    bid = res.metadata["backup_id"]
    assert res.metadata["backup_action"] == "modify"
    assert res.metadata["undo_available"] is True
    meta = _read_meta(isolated_backup_dir, bid)
    assert meta["status"] == "available"
    assert meta["action"] == "modify"
    assert meta["pre_sha256"] and meta["post_sha256"]
    assert Path(meta["backup_path"]).is_file()

    undo_res = undo_backup(bid, workspace_root=tmp_path)
    assert undo_res["ok"] is True
    assert undo_res["status"] == "undone"
    assert target.read_bytes() == original_bytes

    # Double-undo returns explicit already_undone error.
    again = undo_backup(bid, workspace_root=tmp_path)
    assert again["ok"] is False
    assert again["error"] == "already_undone"


def test_create_file_and_undo_deletes_cleanly(tmp_path: Path, isolated_backup_dir: Path) -> None:
    target = tmp_path / "brand_new.txt"
    assert not target.exists()

    tool = ManageWorkspaceFileTool()
    res = asyncio.run(tool.execute(action="write", path=str(target), content="hello world\n"))
    assert res.success is True
    assert target.read_text(encoding="utf-8") == "hello world\n"

    bid = res.metadata["backup_id"]
    assert res.metadata["backup_action"] == "create"
    assert res.metadata["undo_available"] is True
    meta = _read_meta(isolated_backup_dir, bid)
    assert meta["backup_path"] is None
    assert meta["pre_sha256"] is None
    assert meta["post_sha256"]

    undo_res = undo_backup(bid, workspace_root=tmp_path)
    assert undo_res["ok"] is True
    assert undo_res["status"] == "undone"
    assert not target.exists()


def test_failed_modification_leaves_no_available_undo(tmp_path: Path, isolated_backup_dir: Path) -> None:
    target = tmp_path / "sample.py"
    original = "def greet():\n    return 'hi'\n"
    target.write_text(original, encoding="utf-8")

    # Failed verify_cmd rolls back the file and marks the backup attempt failed.
    tool = EditFileTool()
    res = tool.execute(
        path=str(target),
        old_text="return 'hi'",
        new_text="return 'bye'",
        verify_cmd="python3 -c 'import sys; sys.exit(1)'",
        workspace_root=str(tmp_path),
    )
    assert res.success is False
    assert target.read_text(encoding="utf-8") == original

    metas = list((isolated_backup_dir / "meta").glob("bk_*.json"))
    assert len(metas) == 1
    rec = json.loads(metas[0].read_text(encoding="utf-8"))
    assert rec["status"] == "failed"
    assert rec["backup_path"] is None  # Unused blob cleaned up because target was untouched.

    undo_res = undo_backup(rec["backup_id"], workspace_root=tmp_path)
    assert undo_res["ok"] is False
    assert undo_res["error"] == "not_available"


def test_external_modification_conflicts_without_overwriting(tmp_path: Path, isolated_backup_dir: Path) -> None:
    target = tmp_path / "doc.txt"
    target.write_text("alpha", encoding="utf-8")

    tool = ManageWorkspaceFileTool()
    res = asyncio.run(tool.execute(action="write", path=str(target), content="beta"))
    assert res.success is True
    bid = res.metadata["backup_id"]

    # User edits the file externally after Zelyr's edit.
    target.write_text("user newer content", encoding="utf-8")

    undo_res = undo_backup(bid, workspace_root=tmp_path)
    assert undo_res["ok"] is False
    assert undo_res["status"] == "conflict"
    assert undo_res["error"] == "external_modification"
    assert target.read_text(encoding="utf-8") == "user newer content"
    assert _read_meta(isolated_backup_dir, bid)["status"] == "conflict"


def test_missing_or_corrupted_backup_fails_explicitly(tmp_path: Path, isolated_backup_dir: Path) -> None:
    target = tmp_path / "cfg.ini"
    target.write_text("a=1\n", encoding="utf-8")

    tool = EditFileTool()
    res1 = tool.execute(path=str(target), old_text="a=1", new_text="a=2", workspace_root=str(tmp_path))
    bid1 = res1.metadata["backup_id"]
    blob1 = Path(_read_meta(isolated_backup_dir, bid1)["backup_path"])
    blob1.write_bytes(b"CORRUPTED")

    corrupt_res = undo_backup(bid1, workspace_root=tmp_path)
    assert corrupt_res["ok"] is False
    assert corrupt_res["error"] == "backup_corrupted"
    assert target.read_text(encoding="utf-8") == "a=2\n"

    blob1.unlink()
    missing_res = undo_backup(bid1, workspace_root=tmp_path)
    assert missing_res["ok"] is False
    assert missing_res["error"] == "backup_missing"
    assert target.read_text(encoding="utf-8") == "a=2\n"


def test_symlink_target_and_backup_rejected(tmp_path: Path, isolated_backup_dir: Path) -> None:
    real_file = tmp_path / "real.txt"
    real_file.write_text("secret", encoding="utf-8")
    link_file = tmp_path / "link.txt"
    os.symlink(real_file, link_file)

    with pytest.raises(BackupError) as exc_info:
        prepare_file_backup(link_file, tool_name="edit_file", workspace_root=tmp_path)
    assert exc_info.value.code == "symlink_rejected"

    tool = EditFileTool()
    edit_res = tool.execute(path=str(link_file), old_text="secret", new_text="owned", workspace_root=str(tmp_path))
    assert edit_res.success is False
    assert real_file.read_text(encoding="utf-8") == "secret"

    # Also verify Undo refuses if the backup blob itself was replaced with a symlink.
    res = tool.execute(path=str(real_file), old_text="secret", new_text="updated", workspace_root=str(tmp_path))
    assert res.success is True
    bid = res.metadata["backup_id"]
    blob = Path(_read_meta(isolated_backup_dir, bid)["backup_path"])
    blob.unlink()
    os.symlink(tmp_path / "link.txt", blob)

    undo_res = undo_backup(bid, workspace_root=tmp_path)
    assert undo_res["ok"] is False
    assert undo_res["error"] == "symlink_rejected"


def test_concurrent_modifications_create_distinct_backups(tmp_path: Path, isolated_backup_dir: Path) -> None:
    target = tmp_path / "counter.txt"
    target.write_text("v0", encoding="utf-8")

    def _worker(i: int) -> str:
        handle = prepare_file_backup(target, tool_name="concurrent_test", workspace_root=tmp_path)
        try:
            data = f"v{i}".encode("utf-8")
            target.write_bytes(data)
            rec = handle.finalize_success(post_bytes=data)
            return str(rec["backup_id"])
        except Exception as exc:
            handle.finalize_failure(str(exc), cleanup_if_untouched=True)
            raise

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        bids = list(pool.map(_worker, range(1, 7)))

    assert len(set(bids)) == 6
    blobs = list((get_backup_dir() / "blobs").glob("bk_*.bak"))
    assert len(blobs) == 6


def test_e2e_tool_execution_and_gateway_undo_endpoint(tmp_path: Path, isolated_backup_dir: Path) -> None:
    target = tmp_path / "app.conf"
    target.write_text("port=8080\n", encoding="utf-8")

    # Simulate gateway _streaming_exec contextvars wrapping real tool execution.
    bucket: list[Dict[str, Any]] = []
    t_cid = current_tool_call_id.set("tc_e2e_001")
    t_bks = current_backup_records.set(bucket)
    try:
        res = EditFileTool().execute(
            path=str(target),
            old_text="port=8080",
            new_text="port=9090",
            workspace_root=str(tmp_path),
        )
    finally:
        current_tool_call_id.reset(t_cid)
        current_backup_records.reset(t_bks)

    assert res.success is True
    assert target.read_text(encoding="utf-8") == "port=9090\n"
    assert len(bucket) == 1
    ev_meta = bucket[0]
    assert ev_meta["undo_available"] is True
    assert ev_meta["backup_action"] == "modify"
    assert ev_meta["undo_status"] == "available"
    assert "port=8080" not in json.dumps(ev_meta)  # Never leaks raw original contents.

    # Call the real bearer-authenticated POST /v1/backups/undo HTTP endpoint.
    cfg_dir = tmp_path / "gw_cfg"
    store = GatewayConfigStore(config_dir=cfg_dir)
    gw_cfg = store.setup(host="127.0.0.1", port=0)
    token = gw_cfg["bearer_token"]

    server = create_gateway_server("127.0.0.1", 0, config_dir=cfg_dir)
    import threading

    host, port = server.server_address[:2]
    thr = threading.Thread(target=server.serve_forever, daemon=True)
    thr.start()
    try:
        # Unauthenticated request rejected with 401.
        conn = http.client.HTTPConnection(host, port, timeout=5)
        conn.request(
            "POST",
            "/v1/backups/undo",
            body=json.dumps({"backup_id": ev_meta["backup_id"]}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        unauth_resp = conn.getresponse()
        unauth_resp.read()
        conn.close()
        assert unauth_resp.status == 401

        # Authenticated request restores original file.
        conn = http.client.HTTPConnection(host, port, timeout=5)
        conn.request(
            "POST",
            "/v1/backups/undo",
            body=json.dumps({"backup_id": ev_meta["backup_id"]}).encode("utf-8"),
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
        auth_resp = conn.getresponse()
        raw = auth_resp.read().decode("utf-8")
        conn.close()
        assert auth_resp.status == 200
        body = json.loads(raw)
        assert body["ok"] is True
        assert body["status"] == "undone"
        assert target.read_text(encoding="utf-8") == "port=8080\n"
    finally:
        server.shutdown()
        server.server_close()
        thr.join(timeout=2)
