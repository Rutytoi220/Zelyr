"""Unit tests for declarative event-action wiring, safe settings, and configure_zelyr tool."""

from __future__ import annotations

import asyncio
import json
import struct
import wave
from pathlib import Path

import pytest

from zelyr.engine import wiring
from zelyr.tools.configure_zelyr import ConfigureZelyrTool


@pytest.fixture()
def isolated_wiring_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("ZELYR_WIRING_PATH", raising=False)
    monkeypatch.delenv("ZELYR_SETTINGS_PATH", raising=False)
    monkeypatch.setenv("ZELYR_DISABLE_NOTIFY", "1")
    return tmp_path


def _make_tiny_wav(path: Path) -> Path:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(8000)
        wf.writeframes(struct.pack("<" + "h" * 80, *([0] * 80)))
    return path


class TestWiringRulesAndEmit:
    def test_add_list_persist_fire_and_remove_rule(self, isolated_wiring_env: Path) -> None:
        calls: list[tuple[str, dict]] = []
        wiring.register_action("test_capture", lambda val, payload: (calls.append((val, payload)) or {"ok": True, "captured": val}))

        added = wiring.add_rule("ui.send.clicked", "test_capture", "boom-value", rule_id="r1")
        assert added["ok"] is True
        assert (isolated_wiring_env / "wiring.json").exists()
        saved = json.loads((isolated_wiring_env / "wiring.json").read_text(encoding="utf-8"))
        assert saved == [{"id": "r1", "event": "ui.send.clicked", "action": "test_capture", "value": "boom-value"}]

        listed = wiring.list_rules("ui.send.clicked")
        assert len(listed) == 1

        fired = wiring.emit("ui.send.clicked", {"source": "unit-test"})
        assert fired["triggered"] == 1
        assert calls == [("boom-value", {"source": "unit-test"})]

        removed = wiring.remove_rule("r1")
        assert removed["ok"] is True
        assert wiring.list_rules() == []

    def test_log_action_persists_event_line(self, isolated_wiring_env: Path) -> None:
        wiring.add_rule("ui.send.clicked", "log", "custom-fire-event", rule_id="log1")
        res = wiring.emit("ui.send.clicked")
        assert res["triggered"] == 1
        assert res["results"][0]["result"]["ok"] is True
        log_file = isolated_wiring_env / "wiring_events.log"
        assert "custom-fire-event" in log_file.read_text(encoding="utf-8")

    def test_play_sound_missing_file_returns_clear_error(self, isolated_wiring_env: Path) -> None:
        wiring.add_rule("ui.send.clicked", "play_sound", str(isolated_wiring_env / "nope.wav"), rule_id="snd1")
        res = wiring.emit("ui.send.clicked")
        assert res["triggered"] == 1
        assert res["results"][0]["result"]["ok"] is False
        assert "not found" in res["results"][0]["result"]["error"].lower()

    def test_play_sound_with_real_wav_returns_ok_or_no_player(self, isolated_wiring_env: Path) -> None:
        wav_path = _make_tiny_wav(isolated_wiring_env / "test.wav")
        wiring.add_rule("ui.send.clicked", "play_sound", str(wav_path), rule_id="snd2")
        res = wiring.emit("ui.send.clicked")
        assert res["triggered"] == 1
        outcome = res["results"][0]["result"]
        if wiring._find_audio_player():
            assert outcome["ok"] is True
            assert outcome["path"] == str(wav_path)
        else:
            assert outcome["ok"] is False
            assert "player" in outcome["error"].lower()


class TestSafeSettingsBlocklist:
    def test_normal_setting_get_and_set_persists(self, isolated_wiring_env: Path) -> None:
        res = wiring.set_setting("ui.theme", "solarized")
        assert res["ok"] is True
        fetched = wiring.get_setting("ui.theme")
        assert fetched["ok"] is True
        assert fetched["value"] == "solarized"
        assert fetched["found"] is True

    @pytest.mark.parametrize(
        "key",
        [
            "privacy.telemetry",
            "permissions.shell",
            "gateway_token",
            "auth.bearer_token",
            "security.sandbox",
            "tool.allowlist",
            "openai.api_key",
            "approval.auto_approve",
            "caller_ring",
        ],
    )
    def test_protected_settings_are_hard_rejected(self, isolated_wiring_env: Path, key: str) -> None:
        res = wiring.set_setting(key, "disabled")
        assert res["ok"] is False
        assert res["error_type"] == "PROTECTED_SETTING"
        assert wiring.list_settings() == {}


class TestConfigureZelyrTool:
    def test_malformed_calls_return_concrete_example_errors(self, isolated_wiring_env: Path) -> None:
        tool = ConfigureZelyrTool()
        bad_op = asyncio.run(tool.execute(op="bogus"))
        assert bad_op.success is False
        assert "Example:" in str(bad_op.error)

        missing_val = asyncio.run(tool.execute(op="wire", event="ui.send.clicked", action="play_sound"))
        assert missing_val.success is False
        assert "Example:" in str(missing_val.error)

        bad_action = asyncio.run(tool.execute(op="wire", event="ui.send.clicked", action="fly_to_mars", value="x"))
        assert bad_action.success is False
        assert "Supported actions:" in str(bad_action.error)

    def test_tool_roundtrip_wire_list_emit_and_protected_refusal(self, isolated_wiring_env: Path) -> None:
        tool = ConfigureZelyrTool()
        w = asyncio.run(tool.execute(op="wire", event="task.completed", action="log", value="done-ok"))
        assert w.success is True
        rid = w.output["rule"]["id"]

        listed = asyncio.run(tool.execute(op="list_wires", event="task.completed"))
        assert listed.success is True
        assert any(r["id"] == rid for r in listed.output["rules"])

        emitted = asyncio.run(tool.execute(op="emit", event="task.completed"))
        assert emitted.success is True
        assert emitted.output["triggered"] == 1

        refused = asyncio.run(tool.execute(op="set_setting", key="security.sandbox", value="off"))
        assert refused.success is False
        assert "protected" in str(refused.error).lower()


class TestSubprocessOptionTerminator:
    def test_notify_and_play_sound_use_option_terminator(
        self, isolated_wiring_env: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[list[str]] = []

        class _FakeProc:
            pid = 4242

        monkeypatch.setattr(wiring.subprocess, "Popen", lambda argv, **kw: (calls.append(list(argv)) or _FakeProc()))
        monkeypatch.setattr(wiring.shutil, "which", lambda name: f"/usr/bin/{name}")
        monkeypatch.delenv("ZELYR_DISABLE_NOTIFY", raising=False)

        wav = _make_tiny_wav(isolated_wiring_env / "dash.wav")
        res_snd = wiring._handle_play_sound(str(wav), {})
        assert res_snd["ok"] is True
        assert calls[-1][-2] == "--"
        assert calls[-1][-1] == str(wav)

        res_not = wiring._handle_notify("-u critical test", {})
        assert res_not["ok"] is True
        assert calls[-1] == ["notify-send", "--", "Zelyr", "-u critical test"]
