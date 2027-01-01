"""Tests for deterministic post-edit syntax checks and Undo integration."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from zelyr.core.file_backups import undo_backup
from zelyr.core.syntax_check import _tomllib, check_file_syntax, strip_jsonc
from zelyr.tools.edit_file import EditFileTool
from zelyr.tools.workspace_file import ManageWorkspaceFileTool


def test_json_valid_and_invalid(tmp_path: Path) -> None:
    good = tmp_path / "good.json"
    good.write_text('{"a": 1, "b": [true, null]}\n', encoding="utf-8")
    assert check_file_syntax(good) is None

    bad = tmp_path / "bad.json"
    bad.write_text('{\n  "a": 1,\n}\n', encoding="utf-8")
    err = check_file_syntax(bad)
    assert err is not None and "JSON syntax error" in err and "line" in err and "col" in err


def test_jsonc_comments_urls_trailing_commas_and_broken_waybar(tmp_path: Path) -> None:
    valid_text = """{
  // Waybar-style line comment
  "url": "https://zelyr.org/models.html", /* inline block */
  "battery": {
    "format": "{capacity}%",
    /* multi-line
       comment */
    "states": {
      "warning": 30,
    },
  },
}
"""
    assert "https://zelyr.org/models.html" in strip_jsonc(valid_text)
    good = tmp_path / "config.jsonc"
    good.write_text(valid_text, encoding="utf-8")
    assert check_file_syntax(good) is None

    broken = tmp_path / "broken_waybar.jsonc"
    broken.write_text('{\n  "battery": {\n    "format": "{capacity}%"\n    "tooltip": true\n  }\n}\n', encoding="utf-8")
    err = check_file_syntax(broken)
    assert err is not None and "JSONC syntax error" in err and "line" in err and "col" in err


@pytest.mark.skipif(_tomllib is None, reason="No tomllib/tomli available on this Python")
def test_toml_valid_and_invalid(tmp_path: Path) -> None:
    good = tmp_path / "good.toml"
    good.write_text('[project]\nname = "zelyr"\n', encoding="utf-8")
    assert check_file_syntax(good) is None

    bad = tmp_path / "bad.toml"
    bad.write_text('[project\nname = "zelyr"\n', encoding="utf-8")
    err = check_file_syntax(bad)
    assert err is not None and "TOML syntax error" in err


def test_python_valid_and_invalid(tmp_path: Path) -> None:
    good = tmp_path / "ok.py"
    good.write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    assert check_file_syntax(good) is None

    bad = tmp_path / "broken.py"
    bad.write_text("def add(a, b)\n    return a + b\n", encoding="utf-8")
    err = check_file_syntax(bad)
    assert err is not None and "Python syntax error" in err and "line 1" in err


def test_unsupported_extensions_skipped(tmp_path: Path) -> None:
    for name in ("notes.txt", "README.md", "styles.css", "app.js"):
        p = tmp_path / name
        p.write_text("{{{ not json at all", encoding="utf-8")
        assert check_file_syntax(p) is None


def test_broken_jsonc_write_fails_and_backup_undo_restores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bdir = tmp_path / "backups"
    monkeypatch.setenv("ZELYR_BACKUP_DIR", str(bdir))

    target = tmp_path / "config.jsonc"
    original = '{\n  // valid config\n  "format": "{capacity}%",\n}\n'
    target.write_text(original, encoding="utf-8")

    # 1. ManageWorkspaceFileTool write with broken JSONC returns failure + backup_id
    tool = ManageWorkspaceFileTool()
    res = asyncio.run(
        tool.execute(
            action="write",
            path=str(target),
            content='{\n  "format": "{capacity}%"\n  "bad": true\n}\n',
        )
    )
    assert res.success is False
    assert "Syntax check failed" in (res.error or "")
    assert "backup_id=" in (res.error or "")
    bid = res.metadata["backup_id"]
    assert res.metadata["undo_available"] is True

    # 2. Undo restores the original valid file cleanly with no false conflict.
    undo_res = undo_backup(bid, workspace_root=tmp_path)
    assert undo_res["ok"] is True
    assert undo_res["status"] == "undone"
    assert target.read_text(encoding="utf-8") == original

    # 3. EditFileTool also fails loudly on broken JSONC and preserves Undo.
    edit_res = EditFileTool().execute(
        path=str(target),
        old_text='"format": "{capacity}%",',
        new_text='"format": "{capacity}%" "oops": 1,',
        workspace_root=str(tmp_path),
    )
    assert edit_res.success is False
    assert "Syntax check failed" in (edit_res.error or "")
    undo_res2 = undo_backup(edit_res.metadata["backup_id"], workspace_root=tmp_path)
    assert undo_res2["ok"] is True
    assert target.read_text(encoding="utf-8") == original
