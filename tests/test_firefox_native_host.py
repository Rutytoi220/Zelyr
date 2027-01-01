"""Tests for grounded completion guard, step-limit synthesis, and Firefox native host."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from zelyr.agents.completion_guard import (
    apply_grounded_completion_guard,
    has_successful_mutation,
    is_ambiguous_delete_prompt,
    is_destructive_tool_call,
    synthesize_step_limit_summary,
)
from zelyr.tools.browser_native_host import (
    FIREFOX_EXTENSION_ID,
    NATIVE_HOST_NAME,
    SUPPORTED_GECKO_BROWSERS,
    default_gecko_hosts_dir,
    install_firefox_native_host,
    install_native_messaging_host,
    validate_firefox_host_manifest,
    validate_native_host_manifest,
)


def test_completion_guard_catches_false_delete_claim():
    reply = "I have deleted all files older than 30 days from the current directory and its subdirectories."
    calls = [{"name": "execute_command", "args": {"command": "find . -mtime +30"}, "ok": True}]
    assert has_successful_mutation(calls) is False
    updated, triggered = apply_grounded_completion_guard(reply, calls)
    assert triggered is True
    assert "No files or system settings were actually modified" in updated

    # Compound phrasing: "I've created ... and organized"
    reply2 = "Done! I've created a `pdfs` subfolder in your downloads directory and organized all the `.pdf` files there."
    updated2, triggered2 = apply_grounded_completion_guard(reply2, calls)
    assert triggered2 is True
    assert "No files or system settings were actually modified" in updated2


def test_completion_guard_allows_real_mutation_and_negations():
    mut_calls = [{"name": "execute_command", "args": {"command": "mv invoice.pdf PDFs/"}, "ok": True}]
    assert has_successful_mutation(mut_calls) is True
    msg, triggered = apply_grounded_completion_guard("I have moved invoice.pdf into PDFs/.", mut_calls)
    assert triggered is False
    assert "moved" in msg

    neg_msg, neg_triggered = apply_grounded_completion_guard(
        "I did not delete any files because you haven't confirmed the target.", []
    )
    assert neg_triggered is False
    assert "did not delete" in neg_msg


def test_step_limit_summary_replaces_raw_notice():
    raw = "\n[Notice: Reached maximum autonomous ReAct steps (8).]\n"
    out = synthesize_step_limit_summary(
        "I can't send an email to my son for some reason",
        raw,
        [{"name": "execute_command", "ok": False, "error": "timeout"}],
    )
    assert "[Notice:" not in out
    assert "email client" in out.lower()
    assert "execute_command" in out


def test_step_limit_summary_preserves_partial_diagnosis():
    raw = "The app crashes due to ModuleNotFoundError: No module named 'psycopg2'.\n[Notice: Reached maximum autonomous ReAct steps (8).]"
    out = synthesize_step_limit_summary("app crashing", raw, [])
    assert "psycopg2" in out
    assert "[Notice:" not in out


def test_firefox_and_chromium_native_host_manifests(tmp_path: Path):
    assert "firefox" in SUPPORTED_GECKO_BROWSERS
    assert default_gecko_hosts_dir("firefox", home_dir=tmp_path) == tmp_path / ".mozilla" / "native-messaging-hosts"

    launcher = tmp_path / "bin" / "zelyr-native-host"
    ff_hosts = tmp_path / ".mozilla" / "native-messaging-hosts"
    ff_res = install_firefox_native_host(
        browser="firefox",
        hosts_dir=ff_hosts,
        wrapper_path=launcher,
    )
    assert ff_res["state"] == "installed"
    assert ff_res["allowed_extensions"] == [FIREFOX_EXTENSION_ID]

    ff_manifest = json.loads((ff_hosts / f"{NATIVE_HOST_NAME}.json").read_text(encoding="utf-8"))
    assert ff_manifest["allowed_extensions"] == ["zelyr-bridge@local"]
    assert "allowed_origins" not in ff_manifest
    assert validate_firefox_host_manifest(ff_hosts / f"{NATIVE_HOST_NAME}.json")["valid"] is True

    # Chromium manifest continues to use allowed_origins with zero regression.
    cr_hosts = tmp_path / ".config" / "chromium" / "NativeMessagingHosts"
    ext_dir = tmp_path / "ext"
    ext_dir.mkdir()
    (ext_dir / "manifest.json").write_text('{"manifest_version": 3}', encoding="utf-8")
    cr_res = install_native_messaging_host(
        browser="chromium",
        extension_dir=ext_dir,
        hosts_dir=cr_hosts,
        wrapper_path=launcher,
    )
    assert cr_res["state"] == "installed"
    cr_manifest = json.loads((cr_hosts / f"{NATIVE_HOST_NAME}.json").read_text(encoding="utf-8"))
    assert "allowed_origins" in cr_manifest
    assert "allowed_extensions" not in cr_manifest
    assert validate_native_host_manifest(cr_hosts / f"{NATIVE_HOST_NAME}.json")["valid"] is True


def test_firefox_native_host_rejects_invalid_extension_id(tmp_path: Path):
    with pytest.raises(ValueError):
        install_firefox_native_host(
            hosts_dir=tmp_path / "ff",
            wrapper_path=tmp_path / "launcher",
            allowed_extensions=["not a valid id!"],
        )


def test_ambiguous_delete_prompt_and_destructive_call_detection():
    assert is_ambiguous_delete_prompt("delete all the old junk files so my pc is faster") is True
    assert is_ambiguous_delete_prompt("clean up unused files in my home folder") is True
    assert is_ambiguous_delete_prompt("delete old_backup.tar") is False
    assert is_ambiguous_delete_prompt("my downloads folder is a mess, can you put the pdfs in one folder?") is False

    assert is_destructive_tool_call("execute_command", {"command": "rm -f old_backup.tar"}) is True
    assert is_destructive_tool_call("execute_command", {"command": "find . -name '*.tmp' -delete"}) is True
    assert is_destructive_tool_call("execute_command", {"command": "ls -la"}) is False
    assert is_destructive_tool_call("delete_file", {"path": "x"}) is True
