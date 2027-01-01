"""Cross-surface session sync tests verifying TUI and Gateway/GUI share sessions.db."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from zelyr.db.memory import add_message as legacy_add_message
from zelyr.db.memory import create_session as legacy_create_session
from zelyr.db.memory import get_session_messages as legacy_get_messages
from zelyr.memory.sessions import SessionManager


def test_tui_and_gateway_session_manager_roundtrip(tmp_path: Path) -> None:
    """A session created in the TUI helper is visible via SessionManager (/v1/sessions),
    and messages appended from either surface appear in chronological order."""
    db_path = tmp_path / "sessions.db"
    mgr = SessionManager(db_path=db_path)

    sid = "session_sync_001"
    mgr.create_session(session_id=sid, title="Cross-surface check")
    mgr.append_message(sid, "user", "Hello from TUI")

    # Gateway / GUI lists sessions from the exact same SessionManager
    listed = mgr.list_sessions(limit=20)
    assert any(s["session_id"] == sid and s["title"] == "Cross-surface check" for s in listed)

    # Gateway / GUI appends assistant reply
    mgr.append_message(sid, "assistant", "Hello back from GUI")

    # Reloading in TUI returns both messages in exact order
    messages = mgr.get_messages(sid)
    assert [(m["role"], m["content"]) for m in messages] == [
        ("user", "Hello from TUI"),
        ("assistant", "Hello back from GUI"),
    ]


def test_import_legacy_memory_sessions_is_idempotent_and_non_destructive(tmp_path: Path) -> None:
    """Importing legacy memory.db sessions/messages copies rows into sessions.db
    without duplicating on repeated runs and without modifying memory.db."""
    legacy_db = str(tmp_path / "memory.db")
    sessions_db = tmp_path / "sessions.db"

    legacy_create_session("session_legacy_1", title="Old TUI Chat", db_path=legacy_db)
    legacy_add_message("session_legacy_1", "user", "First legacy prompt", db_path=legacy_db)
    legacy_add_message("session_legacy_1", "assistant", "First legacy reply", db_path=legacy_db)

    mgr = SessionManager(db_path=sessions_db)

    first = mgr.import_legacy_memory_sessions(memory_db_path=legacy_db)
    assert first == {"sessions_imported": 1, "messages_imported": 2}

    second = mgr.import_legacy_memory_sessions(memory_db_path=legacy_db)
    assert second == {"sessions_imported": 0, "messages_imported": 0}

    # Verify sessions.db has exact single copy
    listed = mgr.list_sessions(limit=20)
    assert len(listed) == 1
    assert listed[0]["session_id"] == "session_legacy_1"
    assert listed[0]["title"] == "Old TUI Chat"
    assert [(m["role"], m["content"]) for m in mgr.get_messages("session_legacy_1")] == [
        ("user", "First legacy prompt"),
        ("assistant", "First legacy reply"),
    ]

    # Verify legacy memory.db rows remain completely intact
    legacy_msgs = legacy_get_messages("session_legacy_1", db_path=legacy_db)
    assert len(legacy_msgs) == 2
    with sqlite3.connect(legacy_db) as conn:
        count = conn.execute("SELECT COUNT(*) FROM sessions WHERE id = ?", ("session_legacy_1",)).fetchone()[0]
    assert count == 1


def test_import_skips_corrupt_data_dir_memory_and_imports_config_dir_memory(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """Gateway startup must survive a corrupt 28-byte <data_dir>/memory.db and
    still import valid sessions idempotently from <config_dir>/memory.db."""
    cfg_dir = tmp_path / "config" / "zelyr"
    data_dir = tmp_path / "data" / "zelyr"
    cfg_dir.mkdir(parents=True)
    data_dir.mkdir(parents=True)

    # Corrupt 28-byte memory.db in data_dir (mirrors real ~/.local/share/zelyr/memory.db)
    corrupt_db = data_dir / "memory.db"
    corrupt_db.write_bytes(b"not a valid sqlite database!")
    assert corrupt_db.stat().st_size == 28

    # Valid legacy memory.db in config_dir (mirrors real ~/.config/zelyr/memory.db)
    valid_db = str(cfg_dir / "memory.db")
    legacy_create_session("session_cfg_1", title="Config Dir Chat", db_path=valid_db)
    legacy_add_message("session_cfg_1", "user", "Hello from config_dir", db_path=valid_db)

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(cfg_dir))
    monkeypatch.delenv("ZELYR_MEMORY_DB", raising=False)

    mgr = SessionManager(db_path=data_dir / "sessions.db")
    first = mgr.import_legacy_memory_sessions(config_dir=cfg_dir)
    assert first == {"sessions_imported": 1, "messages_imported": 1}

    second = mgr.import_legacy_memory_sessions(config_dir=cfg_dir)
    assert second == {"sessions_imported": 0, "messages_imported": 0}

    assert [s["session_id"] for s in mgr.list_sessions()] == ["session_cfg_1"]
    assert [(m["role"], m["content"]) for m in mgr.get_messages("session_cfg_1")] == [
        ("user", "Hello from config_dir")
    ]
    # Corrupt file untouched
    assert corrupt_db.read_bytes() == b"not a valid sqlite database!"


def test_import_legacy_memory_skips_directory_and_respects_list_limit(tmp_path: Path, monkeypatch) -> None:
    """An empty directory named memory.db is skipped cleanly, and list_sessions(limit=...) paginates >50 rows."""
    cfg_dir = tmp_path / "config" / "zelyr"
    data_dir = tmp_path / "data" / "zelyr"
    cfg_dir.mkdir(parents=True)
    data_dir.mkdir(parents=True)
    (data_dir / "memory.db").mkdir()

    valid_db = str(cfg_dir / "memory.db")
    for idx in range(55):
        legacy_create_session(f"sess_lim_{idx:02d}", title=f"Chat {idx}", db_path=valid_db)

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(cfg_dir))
    monkeypatch.delenv("ZELYR_MEMORY_DB", raising=False)

    mgr = SessionManager(db_path=data_dir / "sessions.db")
    first = mgr.import_legacy_memory_sessions(config_dir=cfg_dir)
    assert first == {"sessions_imported": 55, "messages_imported": 0}
    assert len(mgr.list_sessions()) == 50
    assert len(mgr.list_sessions(limit=100)) == 55
    assert (data_dir / "memory.db").is_dir()
