"""Offscreen GUI startup and onboarding regression tests."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6")

from PySide6.QtCore import qInstallMessageHandler  # noqa: E402
from PySide6.QtWidgets import QApplication, QComboBox, QFrame, QLineEdit, QPushButton  # noqa: E402


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture(autouse=True)
def _restore_global_config_after_test():
    """GUI tests mutate the process-wide config; restore it for later test modules."""
    import copy
    from dataclasses import fields

    from zelyr.config import get_config, set_config

    original = get_config()
    snapshot = {
        f.name: copy.deepcopy(getattr(original, f.name))
        for f in fields(original)
        if hasattr(original, f.name)
    }
    try:
        yield
    finally:
        for key, value in snapshot.items():
            try:
                setattr(original, key, value)
            except Exception:
                pass
        set_config(original)


def test_project_manager_initializes_without_none_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    from zelyr.memory.projects import ProjectManager

    manager = ProjectManager()
    assert manager.base_dir == tmp_path / "data" / "zelyr" / "projects"
    assert manager.base_dir.is_dir()
    project_id = manager.create_project("General")
    assert (manager.base_dir / project_id / "project_meta.json").is_file()


def test_onboarding_single_next_and_readable_inputs(qapp: QApplication, monkeypatch: pytest.MonkeyPatch) -> None:
    from zelyr.config import ZelyrConfig
    import zelyr.gui.widgets.oobe_wizard as oobe_mod

    cfg = ZelyrConfig()
    monkeypatch.setattr(oobe_mod, "get_config", lambda: cfg)
    wizard = oobe_mod.OobeWizardDialog()
    try:
        next_buttons = [btn for btn in wizard.findChildren(QPushButton) if btn.text() == "Next"]
        assert len(next_buttons) == 1
        assert next_buttons[0] is wizard.nav_btn

        line_inputs = [
            field for field in wizard.findChildren(QLineEdit)
            if field.objectName() == "oobe_text_input"
        ]
        combos = [
            combo for combo in wizard.findChildren(QComboBox)
            if combo.objectName() == "oobe_combo"
        ]
        assert len(line_inputs) >= 2
        assert len(combos) >= 5
        assert all(field.minimumHeight() >= 32 for field in line_inputs)
        assert all(combo.minimumHeight() >= 32 for combo in combos)

        cards = wizard.findChildren(oobe_mod.SelectionCard)
        assert len(cards) == 3
        assert {card.card_key for card in cards} == {"default", "jarvis", "minimal"}
        cards[1].set_selected(True)
        cards[1].style().unpolish(cards[1])
        cards[1].style().polish(cards[1])
        assert cards[1].property("selected") is True
    finally:
        wizard.deleteLater()


def test_stylesheet_and_main_window_boot_offline(qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(tmp_path / "config" / "zelyr"))

    from zelyr.gui.styles.theme_manager import get_theme_manager
    from zelyr.gui.bridge import ZelyrBridge
    import zelyr.gui.main_window as mw_mod

    cfg = mw_mod.get_config()
    cfg.ollama_model = "qwen3.5:4b"
    cfg.execution_policy_mode = "balanced"
    cfg.show_thinking = True
    monkeypatch.setattr(cfg, "save", lambda: None)
    monkeypatch.setattr(mw_mod, "get_config", lambda: cfg)
    monkeypatch.setattr(mw_mod.SettingsDrawer, "_populate_models", lambda self: None)
    MainWindow = mw_mod.MainWindow

    messages: list[str] = []
    old_handler = qInstallMessageHandler(lambda mode, ctx, msg: messages.append(str(msg)))
    try:
        get_theme_manager().apply_theme(qapp, "zelyr_pro")
        assert qapp.styleSheet()
        bridge = ZelyrBridge()
        window = MainWindow(bridge=bridge)
        try:
            assert window.windowTitle()
            assert window._project_manager is not None
        finally:
            window.deleteLater()
            bridge.deleteLater()
    finally:
        qInstallMessageHandler(old_handler)

    parse_errors = [m for m in messages if "Could not parse stylesheet" in m]
    assert not parse_errors, parse_errors


def _build_main_window(qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(tmp_path / "config" / "zelyr"))
    import zelyr.gui.main_window as mw_mod
    from zelyr.gui.bridge import ZelyrBridge

    cfg = mw_mod.get_config()
    cfg.ollama_model = "qwen3.5:4b"
    cfg.execution_policy_mode = "balanced"
    cfg.show_thinking = True
    monkeypatch.setattr(cfg, "save", lambda: None)
    monkeypatch.setattr(mw_mod, "get_config", lambda: cfg)
    monkeypatch.setattr(mw_mod.SettingsDrawer, "_populate_models", lambda self: None)
    bridge = ZelyrBridge()
    window = mw_mod.MainWindow(bridge=bridge)
    return window, bridge, cfg


def test_mainwindow_zelyr_org_layout_and_no_legacy_text(qapp, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QLabel

    window, bridge, cfg = _build_main_window(qapp, tmp_path, monkeypatch)
    try:
        labels = [label.text() for label in window.findChildren(QLabel)]
        joined = "\n".join(labels)
        assert "Zelyr" in window.sidebar.findChild(QLabel, "sidebarBrandName").text()
        assert "Zelyr" in joined
        assert "Zelyr v11.2" not in joined
        assert "Background services starting" not in joined
        assert "Basic" not in joined
        assert "Strict" not in joined
        assert window._chat_display.welcome is not None
        assert not window._chat_display.input_bar.send_btn.icon().isNull()
        assert window._chat_display.input_bar.send_btn.accessibleName() == "Send message"
        assert window._chat_display.input_bar.send_btn.property("streaming") == "false"
    finally:
        window.deleteLater()
        bridge.deleteLater()


def test_policy_context_and_thinking_controls_update_config(qapp, tmp_path, monkeypatch):
    window, bridge, cfg = _build_main_window(qapp, tmp_path, monkeypatch)
    try:
        assert [b.text() for b in window.policy_group.buttons()] == ["Conservative", "Balanced", "Autopilot"]
        balanced = next(b for b in window.policy_group.buttons() if b.text() == "Balanced")
        balanced.click()
        assert cfg.execution_policy_mode == "balanced"
        autopilot = next(b for b in window.policy_group.buttons() if b.text() == "Autopilot")
        autopilot.click()
        assert cfg.execution_policy_mode == "autopilot"

        window.context_combo.setCurrentText("64k")
        assert cfg.ollama_num_ctx == 65536
        window.thinking_toggle.click()
        assert cfg.show_thinking is False
        assert "Off" in window.thinking_toggle.text()
    finally:
        window.deleteLater()
        bridge.deleteLater()


def test_conversation_new_switch_and_sidebar_population(qapp, tmp_path, monkeypatch):
    window, bridge, cfg = _build_main_window(qapp, tmp_path, monkeypatch)
    try:
        window._on_new_chat()
        first_id = window._current_session_id
        window._session_mgr.append_message(first_id, "user", "First conversation message")
        window._session_mgr.append_message(first_id, "assistant", "First assistant answer")
        window._session_mgr.rename_session(first_id, "Auth Refactor")
        window._refresh_sidebar()
        assert any(window.sidebar.tree.item(i).text().startswith("Auth Refactor") for i in range(window.sidebar.tree.count()))

        window._on_new_chat()
        second_id = window._current_session_id
        assert second_id != first_id
        assert not window._chat_display.welcome.isHidden()

        window._on_session_selected(first_id)
        assert window._current_session_id == first_id
        assert window.title_edit.text() == "Auth Refactor"
        from zelyr.gui.widgets.modern_chat import ModernChatBubble

        bubbles = window._chat_display.findChildren(ModernChatBubble)
        assert bubbles
        texts = [bubble._raw_text for bubble in bubbles]
        assert "First conversation message" in texts
        assert "First assistant answer" in texts
    finally:
        window.deleteLater()
        bridge.deleteLater()


def test_thought_card_toggle_and_streaming_stop_button(qapp, tmp_path, monkeypatch):
    window, bridge, cfg = _build_main_window(qapp, tmp_path, monkeypatch)
    try:
        card = window._chat_display.add_thinking_card()
        card.append_text("reasoning content")
        card.finish()
        assert "Thought for" in card.header_btn.text()
        assert "tokens" in card.header_btn.text()
        assert card.body.isHidden()
        card.toggle()
        assert not card.body.isHidden()
        assert "reasoning content" in card.body.text()
        card.toggle()
        assert card.body.isHidden()

        window._chat_display.set_streaming(True)
        assert window._chat_display.input_bar.send_btn.property("streaming") == "true"
        assert window._chat_display.input_bar.send_btn.accessibleName() == "Stop generation"
        assert not window._chat_display.input_bar.send_btn.icon().isNull()
        window._chat_display.input_bar.stop_requested.emit()
        assert window._chat_display.input_bar.send_btn.property("streaming") == "false"
        assert window._chat_display.input_bar.send_btn.accessibleName() == "Send message"
    finally:
        window.deleteLater()
        bridge.deleteLater()


def test_inline_policy_approval_card_callbacks(qapp, tmp_path, monkeypatch):
    window, bridge, cfg = _build_main_window(qapp, tmp_path, monkeypatch)
    try:
        card = window._chat_display.add_policy_approval("execute_command", "uptime")
        allow = [b for b in card.findChildren(QPushButton) if b.text() == "Allow Once"][0]
        allow.click()
        assert window._last_policy_decision == "allow_once"
        deny_card = window._chat_display.add_policy_approval("execute_command", "rm -rf /tmp/nope")
        deny = [b for b in deny_card.findChildren(QPushButton) if b.text() == "Deny"][0]
        deny.click()
        assert window._last_policy_decision == "deny"
        assert deny_card.diff_view is None
    finally:
        window.deleteLater()
        bridge.deleteLater()


def test_inline_policy_approval_card_renders_monospace_diff_preview(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    window, bridge, _cfg = _build_main_window(qapp, tmp_path, monkeypatch)
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    sample = ws / "app.py"
    sample.write_text("def version() -> int:\n    return 1\n", encoding="utf-8")
    try:
        card = window._chat_display.add_policy_approval(
            "manage_workspace_file",
            json.dumps(
                {
                    "action": "patch",
                    "path": "app.py",
                    "search_text": "    return 1",
                    "replace_text": "    return 2",
                }
            ),
            workspace_root=ws,
        )
        assert card.diff_view is not None
        diff_plain = card.diff_view.toPlainText()
        assert "--- a/app.py" in diff_plain
        assert "+++ b/app.py" in diff_plain
        assert "-    return 1" in diff_plain
        assert "+    return 2" in diff_plain
    finally:
        window.deleteLater()
        bridge.deleteLater()


def test_skills_memory_drawer_routines_pause_resume_run_now_and_remove(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    from zelyr.engine.skills_and_memory import SkillEngine, SkillRoutineStore
    from zelyr.gui.widgets.skills_memory_drawer import SkillsMemoryDrawer

    config_root = tmp_path / "config" / "zelyr"
    SkillEngine(config_root).save_skill(
        "nightly-audit",
        "Check local workspace status",
        "1. Summarize workspace status.",
        triggers=["audit", "nightly"],
    )
    store = SkillRoutineStore(config_root)
    routine = store.add_routine("nightly-audit", "daily 09:00", now=1_000_000.0)

    class _DrawerOrch:
        allowed_tools = None
        current_ledger = None
        tool_registry = None
        confirm_callback = None

        async def generate_stream(self, payload: dict):
            assert "[SKILL PLAYBOOK: nightly-audit]" in payload["messages"][0]["content"]
            yield {"choices": [{"delta": {"content": "Nightly audit green."}}]}

    drawer = SkillsMemoryDrawer(config_dir=config_root, orchestrator=_DrawerOrch())
    try:
        tab_labels = [drawer.tabs.tabText(i) for i in range(drawer.tabs.count())]
        assert "Routines" in tab_labels
        assert "Terminals (PTY)" in tab_labels
        assert "MCP Servers" in tab_labels
        assert "Recall" in tab_labels
        assert drawer.routine_list.count() == 1
        row_text = drawer.routine_list.item(0).text()
        assert "nightly-audit" in row_text
        assert "daily 09:00" in row_text
        assert "[active]" in row_text
        assert "last: never" in row_text
        assert drawer.routine_toggle_btn.text() == "Pause"

        # Pause -> updates store and label
        drawer.routine_toggle_btn.click()
        assert store.get_routine(routine.id).enabled is False
        assert "[paused]" in drawer.routine_list.item(0).text()
        assert drawer.routine_toggle_btn.text() == "Resume"

        # Resume -> back to active
        drawer.routine_toggle_btn.click()
        assert store.get_routine(routine.id).enabled is True
        assert "[active]" in drawer.routine_list.item(0).text()
        assert drawer.routine_toggle_btn.text() == "Pause"

        # Run Now -> executes off the UI thread via QThread worker and updates last_status
        worker = drawer.run_selected_routine()
        assert worker is not None
        assert worker.wait(5000) is True
        qapp.processEvents()
        refreshed = store.get_routine(routine.id)
        assert refreshed is not None
        assert refreshed.last_status == "success"
        assert "Nightly audit green." in refreshed.last_summary
        assert "last: success" in drawer.routine_list.item(0).text()

        # Remove -> deletes from store and clears list
        drawer.routine_remove_btn.click()
        assert drawer.routine_list.count() == 0
        assert store.get_routine(routine.id) is None
    finally:
        drawer.deleteLater()


def test_settings_dialog_model_preset_applies_and_persists(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Selecting a model preset fills dialog fields and accept() persists active_preset at 0600."""
    import json
    import stat

    from zelyr.config import ZelyrConfig, set_config
    from zelyr.gui.widgets.settings_dialog import SettingsDialog

    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(tmp_path / "config" / "zelyr"))
    config_path = tmp_path / "config" / "zelyr" / "config.json"

    cfg = ZelyrConfig()
    _orig_save = cfg.save
    monkeypatch.setattr(cfg, "save", lambda: _orig_save(config_path))
    cfg.provider = "ollama"
    cfg.ollama_model = "qwen3.5:4b"
    cfg.ollama_base_url = "http://127.0.0.1:11434"
    cfg.ollama_num_ctx = 32768
    cfg.active_preset = "fast-local"
    set_config(cfg)

    dialog = SettingsDialog()
    try:
        assert dialog.preset_combo.findData("deep-local") >= 0
        assert dialog.preset_combo.findData("fast-local") >= 0

        dialog.preset_combo.setCurrentIndex(dialog.preset_combo.findData("deep-local"))
        assert dialog.provider_combo.currentText() == "ollama"
        assert dialog.model_combo.currentText() == "qwen3.5:9b"
        assert dialog.ollama_url_edit.text() == "http://127.0.0.1:11434"
        assert dialog.context_edit.text() == "32768"

        dialog.accept()
        assert cfg.active_preset == "deep-local"
        assert cfg.provider == "ollama"
        assert cfg.ollama_model == "qwen3.5:9b"
        assert cfg.ollama_num_ctx == 32768

        assert config_path.is_file()
        assert stat.S_IMODE(config_path.stat().st_mode) == 0o600
        saved = json.loads(config_path.read_text(encoding="utf-8"))
        assert saved["active_preset"] == "deep-local"
        assert saved["ollama_model"] == "qwen3.5:9b"
        assert saved["ollama_base_url"] == "http://127.0.0.1:11434"
        assert saved["ollama_num_ctx"] == 32768
    finally:
        dialog.deleteLater()


def test_settings_dialog_edits_preset_snapshot_on_accept(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Field edits made after selecting a preset are written back into that preset snapshot."""
    import json

    from zelyr.config import ZelyrConfig, set_config
    from zelyr.gui.widgets.settings_dialog import SettingsDialog

    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(tmp_path / "config" / "zelyr"))
    config_path = tmp_path / "config" / "zelyr" / "config.json"

    cfg = ZelyrConfig()
    _orig_save = cfg.save
    monkeypatch.setattr(cfg, "save", lambda: _orig_save(config_path))
    cfg.active_preset = "deep-local"
    set_config(cfg)

    dialog = SettingsDialog()
    try:
        dialog.preset_combo.setCurrentIndex(dialog.preset_combo.findData("deep-local"))
        dialog.model_combo.setCurrentText("qwen3.5:14b")
        dialog.ollama_url_edit.setText("http://100.64.0.9:11434")
        dialog.context_edit.setText("65536")
        dialog.accept()

        selected = dialog.preset_combo.currentData()
        assert selected == "deep-local"
        assert cfg.active_preset == selected
        assert cfg.ollama_model == "qwen3.5:14b"
        assert cfg.ollama_num_ctx == 65536
        assert cfg.ollama_base_url == "http://100.64.0.9:11434"
        saved = json.loads(config_path.read_text(encoding="utf-8"))
        assert saved["active_preset"] == selected
        assert saved["model_presets"][selected]["model"] == "qwen3.5:14b"
        assert saved["model_presets"][selected]["ollama_num_ctx"] == 65536
    finally:
        dialog.deleteLater()


def test_skills_memory_drawer_memory_budget_indicator(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    """Drawer MEMORY.md tab shows usage and highlights >=85% capacity."""
    from zelyr.gui.widgets.skills_memory_drawer import SkillsMemoryDrawer

    config_root = tmp_path / "zelyr"
    config_root.mkdir(parents=True)
    (config_root / "MEMORY.md").write_text("x" * 640, encoding="utf-8")

    drawer = SkillsMemoryDrawer(config_dir=config_root)
    try:
        assert drawer.memory_budget_label.text() == "Memory: 640 / 2,000 chars (32%)"
        assert drawer.memory_budget_label.property("status") == "ok"

        (config_root / "MEMORY.md").write_text("x" * 1800, encoding="utf-8")
        drawer.open_drawer()
        label_text = drawer.memory_budget_label.text()
        assert "Memory: 1,800 / 2,000 chars (90%)" in label_text
        assert "near limit" in label_text
        assert drawer.memory_budget_label.property("status") == "danger"
    finally:
        drawer.deleteLater()


def test_skills_memory_drawer_compact_button_clears_danger(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    """Clicking Compact shrinks an over-85% MEMORY.md and clears the danger indicator."""
    import stat

    from zelyr.gui.widgets.skills_memory_drawer import SkillsMemoryDrawer

    config_root = tmp_path / "zelyr"
    config_root.mkdir(parents=True)
    memory_path = config_root / "MEMORY.md"
    before = (
        "# Zelyr Memory\n\n\n"
        + "\n".join(["- duplicate bullet fact"] * 75)
        + "\n- unique tail\n"
    )
    memory_path.write_text(before, encoding="utf-8")

    drawer = SkillsMemoryDrawer(config_dir=config_root)
    try:
        assert drawer.memory_budget_label.property("status") == "danger"
        assert "near limit" in drawer.memory_budget_label.text()

        drawer.memory_compact_btn.click()

        contents = memory_path.read_text(encoding="utf-8")
        assert len(contents) < len(before)
        assert contents.startswith("# Zelyr Memory")
        assert contents.casefold().count("duplicate bullet fact") == 1
        assert "unique tail" in contents
        assert drawer.memory_edit.toPlainText() == contents
        assert drawer.memory_budget_label.property("status") == "ok"
        assert "near limit" not in drawer.memory_budget_label.text()
        assert stat.S_IMODE(memory_path.stat().st_mode) == 0o600
    finally:
        drawer.deleteLater()


def test_skills_memory_drawer_recall_search_across_sources(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The drawer recall bar live-queries MEMORY.md, SKILL.md, and session history."""
    from zelyr.db.memory import add_message, create_session
    from zelyr.gui.widgets.skills_memory_drawer import SkillsMemoryDrawer

    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    config_root = tmp_path / "zelyr"
    (config_root / "skills" / "arch-tune").mkdir(parents=True)
    (config_root / "MEMORY.md").write_text(
        "# Zelyr Memory\n- User prefers zsh with tmux\n", encoding="utf-8"
    )
    (config_root / "skills" / "arch-tune" / "SKILL.md").write_text(
        "---\nname: arch-tune\ndescription: Diagnose zsh startup slowness on Arch\n"
        "triggers: zsh, startup\n---\n# Steps\n- profile .zshrc\n",
        encoding="utf-8",
    )
    db_file = tmp_path / "memory.db"
    create_session("sess-recall", "zsh startup tuning", db_path=str(db_file))
    add_message("sess-recall", "user", "How do I speed up zsh startup on Arch?", db_path=str(db_file))

    drawer = SkillsMemoryDrawer(config_dir=config_root)
    try:
        assert drawer.recall_results.isHidden()

        drawer.recall_search_input.setText("zsh startup")
        assert not drawer.recall_results.isHidden()
        labels = [
            drawer.recall_results.item(index).text()
            for index in range(drawer.recall_results.count())
        ]
        joined = "\n".join(labels)
        assert "[MEMORY]" in joined
        assert "[SKILL] arch-tune" in joined
        assert "[SESSION] zsh startup tuning" in joined

        drawer.recall_search_input.setText("")
        assert drawer.recall_results.count() == 0
        assert drawer.recall_results.isHidden()

        drawer.recall_search_input.setText("nonexistent-zzz-query")
        assert "No matches" in drawer.recall_results.item(0).text()
    finally:
        drawer.deleteLater()


def test_mainwindow_context_telemetry_pill(qapp, tmp_path, monkeypatch):
    """The desktop workspace header shows preset, token budget, and KV-cache state."""
    window, bridge, cfg = _build_main_window(qapp, tmp_path, monkeypatch)
    try:
        cfg.active_preset = "fast-local"
        window._refresh_context_telemetry()
        label = window.context_telemetry_label
        assert label.objectName() == "contextTelemetryLabel"
        assert "fast-local" in label.text()
        assert "tok" in label.text()
        assert "KV: cold" in label.text()
        assert label.property("kv") == "cold"

        cfg.active_preset = "deep-local"
        window._refresh_context_telemetry()
        assert "deep-local" in label.text()
        assert "MEMORY.md=" in label.toolTip()
    finally:
        window.deleteLater()
        bridge.deleteLater()


def test_settings_dialog_save_as_preset_persists_private_snapshot(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Save As Preset snapshots dialog fields into config.model_presets at 0o600."""
    import json
    import stat

    from zelyr.config import ZelyrConfig, set_config
    from zelyr.gui.widgets.settings_dialog import SettingsDialog

    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(tmp_path / "config" / "zelyr"))
    config_path = tmp_path / "config" / "zelyr" / "config.json"
    cfg = ZelyrConfig()
    _orig_save = cfg.save
    monkeypatch.setattr(cfg, "save", lambda: _orig_save(config_path))
    set_config(cfg)

    dialog = SettingsDialog()
    try:
        dialog.preset_name_input.setText("lan-deep")
        dialog.provider_combo.setCurrentText("ollama")
        dialog.model_combo.setCurrentText("qwen3.5:14b")
        dialog.ollama_url_edit.setText("http://100.64.0.9:11434")
        dialog.context_edit.setText("65536")
        dialog.save_preset_btn.click()

        assert "lan-deep" in cfg.model_presets
        assert cfg.model_presets["lan-deep"]["model"] == "qwen3.5:14b"
        assert cfg.model_presets["lan-deep"]["ollama_num_ctx"] == 65536
        assert cfg.active_preset == "lan-deep"
        assert dialog.preset_combo.findData("lan-deep") >= 0
        assert "Saved 'lan-deep'" in dialog.preset_status_label.text()

        assert config_path.is_file()
        assert stat.S_IMODE(config_path.stat().st_mode) == 0o600
        saved = json.loads(config_path.read_text(encoding="utf-8"))
        assert saved["active_preset"] == "lan-deep"
        assert saved["model_presets"]["lan-deep"]["model"] == "qwen3.5:14b"
        assert saved["model_presets"]["lan-deep"]["ollama_num_ctx"] == 65536
    finally:
        dialog.deleteLater()


def test_skills_memory_drawer_add_routine_builder(qapp: QApplication, tmp_path: Path) -> None:
    """The Routines tab inline builder schedules a SKILL.md and validates schedules."""
    import stat

    from zelyr.engine.skills_and_memory import SkillEngine, SkillRoutineStore
    from zelyr.gui.widgets.skills_memory_drawer import SkillsMemoryDrawer

    config_root = tmp_path / "zelyr"
    SkillEngine(config_dir=config_root).save_skill(
        "nightly-audit",
        "Audit the machine each night",
        "1. Check disks\n2. Check services\n",
    )
    drawer = SkillsMemoryDrawer(config_dir=config_root)
    try:
        assert drawer.routine_skill_combo.findText("nightly-audit") >= 0
        drawer.routine_skill_combo.setCurrentText("nightly-audit")
        drawer.routine_schedule_input.setText("daily 09:00")
        drawer.routine_add_btn.click()

        store = SkillRoutineStore(config_dir=config_root)
        routines = store.list_routines()
        assert len(routines) == 1
        assert routines[0].skill_name == "nightly-audit"
        assert routines[0].schedule == "daily 09:00"
        assert "✓ Scheduled 'nightly-audit'" in drawer.routine_status_label.text()
        assert drawer.routine_list.count() == 1
        assert drawer.routine_schedule_input.text() == ""

        routines_path = config_root / "routines.json"
        assert routines_path.is_file()
        assert stat.S_IMODE(routines_path.stat().st_mode) == 0o600

        drawer.routine_schedule_input.setText("definitely-not-a-schedule")
        drawer.routine_add_btn.click()
        assert "✗" in drawer.routine_status_label.text()
        assert len(store.list_routines()) == 1

        drawer.routine_schedule_input.setText("")
        drawer.routine_add_btn.click()
        assert "Enter a schedule" in drawer.routine_status_label.text()
        assert len(store.list_routines()) == 1
        assert stat.S_IMODE(routines_path.stat().st_mode) == 0o600
    finally:
        drawer.deleteLater()


def test_skills_memory_drawer_pty_tab_lists_previews_and_closes(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Terminals (PTY) tab lists sessions, previews screen text, and closes cleanly."""
    import asyncio
    import sys

    from zelyr.engine.pty_sessions import PTYSessionManager
    from zelyr.gui.widgets.skills_memory_drawer import SkillsMemoryDrawer

    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(tmp_path / "config" / "zelyr"))
    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))

    mgr = PTYSessionManager()

    async def _open() -> dict:
        return await mgr.open_session(
            sys.executable,
            args=["-u", "-c", "print('pty-ready'); import time; time.sleep(30)"],
            cols=80,
            rows=24,
        )

    first = asyncio.run(_open())
    sid = first["session_id"]
    drawer = SkillsMemoryDrawer(config_dir=tmp_path / "config" / "zelyr", pty_manager=mgr)
    try:
        tab_labels = [drawer.tabs.tabText(i) for i in range(drawer.tabs.count())]
        assert "Terminals (PTY)" in tab_labels
        assert drawer.pty_session_list.count() == 1
        row_text = drawer.pty_session_list.item(0).text()
        assert sid in row_text
        assert "alive" in row_text
        assert "80x24" in row_text
        assert "pty-ready" in drawer.pty_screen_preview.toPlainText()
        assert drawer.pty_screen_preview.isReadOnly()

        drawer.pty_refresh_btn.click()
        assert drawer.pty_session_list.count() == 1

        drawer.pty_export_btn.click()
        status_txt = drawer.pty_status_label.text()
        assert f"Exported {sid} transcript to " in status_txt
        exported_files = list((tmp_path / "config" / "zelyr" / "pty_transcripts").glob(f"{sid}-*.md"))
        assert len(exported_files) == 1
        assert "pty-ready" in exported_files[0].read_text(encoding="utf-8")

        drawer.pty_learn_btn.click()
        learn_status = drawer.pty_status_label.text()
        assert "Saved skill '" in learn_status
        skill_items = [drawer.skill_list.item(i).text() for i in range(drawer.skill_list.count())]
        expected_slug = next(s for s in skill_items if f"-session-{sid.removeprefix('pty_')[:8]}" in s)
        assert (tmp_path / "config" / "zelyr" / "skills" / expected_slug / "SKILL.md").is_file()
        assert drawer.routine_skill_combo.findText(expected_slug) >= 0

        drawer.pty_close_btn.click()
        assert drawer.pty_session_list.count() == 0
        assert mgr.list_sessions() == []

        second = asyncio.run(_open())
        drawer.refresh_pty_sessions()
        assert drawer.pty_session_list.count() == 1
        assert second["session_id"] in drawer.pty_session_list.item(0).text()
        drawer.pty_close_all_btn.click()
        assert drawer.pty_session_list.count() == 0
        assert mgr.list_sessions() == []
    finally:
        drawer.deleteLater()
        mgr.close_all()


def test_skills_memory_drawer_pty_interactive_send_and_distill(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Typing in ptySendInput + clicking Send updates ptyScreenPreview and Save as Skill captures the command."""
    import asyncio
    import sys

    from zelyr.engine.pty_sessions import PTYSessionManager
    from zelyr.gui.widgets.skills_memory_drawer import SkillsMemoryDrawer

    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(tmp_path / "config" / "zelyr"))
    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))

    mgr = PTYSessionManager()
    opened = asyncio.run(
        mgr.open_session(
            sys.executable,
            args=["-i", "-q"],
            cols=96,
            rows=26,
        )
    )
    sid = opened["session_id"]
    drawer = SkillsMemoryDrawer(config_dir=tmp_path / "config" / "zelyr", pty_manager=mgr)
    try:
        assert drawer.pty_send_input.objectName() == "ptySendInput"
        assert drawer.pty_send_btn.objectName() == "ptySendBtn"
        assert drawer.pty_key_enter_btn.objectName() == "ptyKeyEnterBtn"
        assert drawer.pty_key_ctrl_c_btn.objectName() == "ptyKeyCtrlCBtn"
        assert drawer.pty_key_esc_btn.objectName() == "ptyKeyEscBtn"

        drawer.pty_send_input.setText("print('DRAWER_INTERACTIVE_OK')")
        drawer.pty_send_btn.click()
        assert drawer.pty_send_input.text() == ""
        for worker in list(drawer._pty_send_workers):
            assert worker.wait(5000) is True
        qapp.processEvents()
        assert "DRAWER_INTERACTIVE_OK" in drawer.pty_screen_preview.toPlainText()

        drawer.pty_key_ctrl_c_btn.click()
        for worker in list(drawer._pty_send_workers):
            assert worker.wait(5000) is True
        qapp.processEvents()
        assert "KeyboardInterrupt" in drawer.pty_screen_preview.toPlainText()

        drawer.pty_learn_btn.click()
        skill_items = [drawer.skill_list.item(i).text() for i in range(drawer.skill_list.count())]
        slug = next(s for s in skill_items if f"-session-{sid.removeprefix('pty_')[:8]}" in s)
        skill_text = (tmp_path / "config" / "zelyr" / "skills" / slug / "SKILL.md").read_text(encoding="utf-8")
        assert "DRAWER_INTERACTIVE_OK" in skill_text
        assert "Ctrl+C" in skill_text
    finally:
        for worker in list(drawer._pty_send_workers):
            worker.wait(5000)
        qapp.processEvents()
        drawer.deleteLater()
        mgr.close_all()


def test_skills_memory_drawer_pty_launcher_and_autorefresh(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    """Terminals (PTY) tab launches a session via ptyOpenBtn and manages auto-refresh QTimer cleanly."""
    import shlex
    import sys
    import time
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QCheckBox, QLineEdit, QListWidget, QPlainTextEdit, QPushButton
    from zelyr.engine.pty_sessions import PTYSessionManager
    from zelyr.gui.widgets.skills_memory_drawer import SkillsMemoryDrawer

    mgr = PTYSessionManager()
    drawer = SkillsMemoryDrawer(config_dir=tmp_path / "config" / "zelyr", pty_manager=mgr)
    try:
        cmd_input = drawer.findChild(QLineEdit, "ptyCommandInput")
        open_btn = drawer.findChild(QPushButton, "ptyOpenBtn")
        session_list = drawer.findChild(QListWidget, "ptySessionList")
        preview = drawer.findChild(QPlainTextEdit, "ptyScreenPreview")
        auto_check = drawer.findChild(QCheckBox, "ptyAutoRefreshCheck")
        assert cmd_input is not None
        assert open_btn is not None
        assert session_list is not None
        assert preview is not None
        assert auto_check is not None
        assert not drawer.pty_refresh_timer.isActive()

        drawer.show()
        drawer.open_drawer()
        qapp.processEvents()

        cmd_input.setText(f"{shlex.quote(sys.executable)} -i -q")
        open_btn.click()

        deadline = time.monotonic() + 5.0
        while (drawer._pty_open_workers or session_list.count() == 0) and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.02)
        qapp.processEvents()

        assert not drawer._pty_open_workers
        assert session_list.count() == 1
        current_item = session_list.currentItem()
        assert current_item is not None
        sid = current_item.data(Qt.ItemDataRole.UserRole)
        assert sid
        assert cmd_input.text() == ""
        assert ">>>" in preview.toPlainText()

        mgr.send_sync(sid, text="print('GUI_AUTO_PING')", keys=["Enter"], wait_for="GUI_AUTO_PING")
        auto_check.setChecked(True)
        qapp.processEvents()
        assert drawer.pty_refresh_timer.isActive()

        deadline = time.monotonic() + 3.0
        while "GUI_AUTO_PING" not in preview.toPlainText() and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.03)
        assert "GUI_AUTO_PING" in preview.toPlainText()

        drawer.close_drawer()
        qapp.processEvents()
        assert not drawer.pty_refresh_timer.isActive()

        drawer.open_drawer()
        qapp.processEvents()
        assert drawer.pty_refresh_timer.isActive()

        auto_check.setChecked(False)
        qapp.processEvents()
        assert not drawer.pty_refresh_timer.isActive()
    finally:
        for worker in list(drawer._pty_open_workers):
            worker.wait(5000)
        for worker in list(drawer._pty_send_workers):
            worker.wait(5000)
        if drawer.pty_refresh_timer.isActive():
            drawer.pty_refresh_timer.stop()
        drawer.close_drawer()
        drawer.deleteLater()
        qapp.processEvents()
        mgr.close_all()


def test_skills_memory_drawer_routine_history_viewer_and_refresh(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Routines tab displays routine_history.jsonl entries and refreshes on open, add, and Run Now."""
    import time
    from PySide6.QtWidgets import QComboBox, QLineEdit, QListWidget, QPushButton
    import zelyr.engine.skills_and_memory as sm_mod
    from zelyr.gui.widgets.skills_memory_drawer import SkillsMemoryDrawer

    monkeypatch.setenv("ZELYR_DISABLE_NOTIFY", "1")
    config_root = tmp_path / "config" / "zelyr"
    skill_dir = config_root / "skills" / "gui-audit"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: gui-audit\ndescription: GUI audit playbook\n---\n1. Inspect cleanly.\n",
        encoding="utf-8",
    )

    drawer = SkillsMemoryDrawer(config_dir=config_root)
    try:
        hist_list = drawer.findChild(QListWidget, "routineHistoryList")
        hist_refresh_btn = drawer.findChild(QPushButton, "routineHistoryRefreshBtn")
        skill_combo = drawer.findChild(QComboBox, "routineSkillCombo")
        sched_input = drawer.findChild(QLineEdit, "routineScheduleInput")
        add_btn = drawer.findChild(QPushButton, "routineAddBtn")
        run_btn = drawer.findChild(QPushButton, "routineRunBtn")
        assert hist_list is not None
        assert hist_refresh_btn is not None
        assert skill_combo is not None
        assert sched_input is not None
        assert add_btn is not None
        assert run_btn is not None

        assert hist_list.count() == 1
        assert hist_list.item(0).text() == "No routine runs recorded yet."

        sm_mod.append_routine_history(
            {
                "timestamp": 1700000000.0,
                "routine_id": "rtn_seed1",
                "skill_name": "gui-audit",
                "schedule": "every 1h",
                "status": "blocked",
                "dry_run": False,
                "blocked_steps": ["execute_shell"],
                "summary": "Blocked unapproved command",
            },
            config_dir=config_root,
        )
        sm_mod.append_routine_history(
            {
                "timestamp": 1700000100.0,
                "routine_id": "rtn_seed2",
                "skill_name": "",
                "schedule": "daily 09:00",
                "status": "ok",
                "dry_run": True,
                "blocked_steps": [],
                "summary": "Dry run verified gui-audit",
            },
            config_dir=config_root,
        )

        hist_refresh_btn.click()
        qapp.processEvents()
        assert hist_list.count() == 2
        row0 = hist_list.item(0).text()
        row1 = hist_list.item(1).text()
        assert "rtn_seed2" in row0
        assert "[ok [dry-run]]" in row0
        assert "Dry run verified gui-audit" in row0
        assert "gui-audit" in row1
        assert "[blocked]" in row1
        assert "Blocked unapproved command" in row1

        # Adding a routine preserves and refreshes history cleanly; open_drawer refreshes too.
        idx = skill_combo.findText("gui-audit")
        assert idx >= 0
        skill_combo.setCurrentIndex(idx)
        sched_input.setText("every 1h")
        add_btn.click()
        qapp.processEvents()
        assert hist_list.count() == 2

        async def _fake_unattended(skill_name, **kwargs):
            return {
                "status": "ok",
                "skill_name": skill_name,
                "summary": "GUI Run Now completed cleanly",
                "blocked_tools": [],
            }

        monkeypatch.setattr(sm_mod, "execute_skill_playbook_unattended", _fake_unattended)
        run_btn.click()
        deadline = time.monotonic() + 5.0
        while (drawer._routine_workers or hist_list.count() < 3) and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.02)
        qapp.processEvents()

        assert not drawer._routine_workers
        assert hist_list.count() == 3
        latest_text = hist_list.item(0).text()
        assert "gui-audit" in latest_text
        assert "[ok]" in latest_text
        assert "GUI Run Now completed cleanly" in latest_text

        sm_mod.append_routine_history(
            {
                "timestamp": 1700000500.0,
                "routine_id": "rtn_seed4",
                "skill_name": "gui-audit",
                "schedule": "every 1h",
                "status": "error",
                "dry_run": False,
                "blocked_steps": [],
                "summary": "Timed out connecting",
            },
            config_dir=config_root,
        )
        drawer.open_drawer()
        qapp.processEvents()
        assert hist_list.count() == 4
        assert "[error]" in hist_list.item(0).text()
        assert "Timed out connecting" in hist_list.item(0).text()
    finally:
        for worker in list(drawer._routine_workers):
            worker.wait(5000)
        drawer.close_drawer()
        drawer.deleteLater()
        qapp.processEvents()


def test_skills_memory_drawer_pty_named_session_display(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    """Terminals (PTY) launcher accepts `--name <alias>` and shows `[alias]` in ptySessionList."""
    import shlex
    import sys
    import time
    from PySide6.QtWidgets import QLineEdit, QListWidget, QPushButton
    from zelyr.engine.pty_sessions import PTYSessionManager
    from zelyr.gui.widgets.skills_memory_drawer import SkillsMemoryDrawer

    mgr = PTYSessionManager()
    drawer = SkillsMemoryDrawer(config_dir=tmp_path / "config" / "zelyr", pty_manager=mgr)
    try:
        cmd_input = drawer.findChild(QLineEdit, "ptyCommandInput")
        open_btn = drawer.findChild(QPushButton, "ptyOpenBtn")
        session_list = drawer.findChild(QListWidget, "ptySessionList")
        assert cmd_input is not None
        assert open_btn is not None
        assert session_list is not None

        cmd_input.setText(f"--name demo {shlex.quote(sys.executable)} -i -q")
        open_btn.click()

        deadline = time.monotonic() + 5.0
        while (drawer._pty_open_workers or session_list.count() == 0) and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.02)
        qapp.processEvents()

        assert session_list.count() == 1
        assert "[demo]" in session_list.item(0).text()
    finally:
        for worker in list(drawer._pty_open_workers):
            worker.wait(5000)
        drawer.close_drawer()
        drawer.deleteLater()
        qapp.processEvents()
        mgr.close_all()


def test_skills_memory_drawer_routine_toggle_remove_and_empty_selection(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    """Routines tab Pause/Resume and Remove buttons persist 0o600 changes and guard empty state."""
    import json
    import stat
    from PySide6.QtWidgets import QListWidget, QPushButton
    from zelyr.engine.skills_and_memory import SkillEngine, SkillRoutineStore
    from zelyr.gui.widgets.skills_memory_drawer import SkillsMemoryDrawer

    config_root = tmp_path / "config" / "zelyr"
    SkillEngine(config_dir=config_root).save_skill(
        "toggle-check",
        "Check routine pause and remove.",
        "1. Verify workspace.",
    )
    store = SkillRoutineStore(config_dir=config_root)
    routine = store.add_routine("toggle-check", "daily 09:00", now=1_000_000.0)

    drawer = SkillsMemoryDrawer(config_dir=config_root)
    try:
        routine_list = drawer.findChild(QListWidget, "routineList")
        toggle_btn = drawer.findChild(QPushButton, "routineToggleBtn")
        remove_btn = drawer.findChild(QPushButton, "routineRemoveBtn")
        assert routine_list is not None
        assert toggle_btn is not None
        assert remove_btn is not None
        assert routine_list.count() == 1
        routine_list.setCurrentRow(0)

        toggle_btn.click()
        routines_json = config_root / "routines.json"
        assert routines_json.is_file()
        assert stat.S_IMODE(routines_json.stat().st_mode) == 0o600
        saved = json.loads(routines_json.read_text(encoding="utf-8"))["routines"]
        assert saved[0]["enabled"] is False
        assert toggle_btn.text() == "Resume"

        toggle_btn.click()
        saved2 = json.loads(routines_json.read_text(encoding="utf-8"))["routines"]
        assert saved2[0]["enabled"] is True
        assert toggle_btn.text() == "Pause"

        remove_btn.click()
        assert routine_list.count() == 0
        assert store.get_routine(routine.id) is None
        assert f"Removed routine '{routine.id}'" in drawer.routine_status_label.text()

        # Empty selection actions must remain no-op without raising.
        assert drawer.toggle_selected_routine() is None
        assert drawer.remove_selected_routine() is False
        assert "No routine selected" in drawer.routine_status_label.text()
    finally:
        drawer.deleteLater()
        qapp.processEvents()


def test_mainwindow_pty_telemetry_pill_and_click_opens_tab(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MainWindow header ptyTelemetryLabel tracks active PTY sessions and opens Terminals (PTY)."""
    import sys
    from zelyr.engine.pty_sessions import get_default_pty_manager
    from zelyr.gui.styles.theme_manager import get_theme_manager

    mgr = get_default_pty_manager()
    mgr.close_all()
    window, bridge, _cfg = _build_main_window(qapp, tmp_path, monkeypatch)
    try:
        get_theme_manager().apply_theme(qapp, "zelyr_pro")
        assert "#ptyTelemetryLabel" in qapp.styleSheet()

        pill = window.pty_telemetry_label
        assert pill.objectName() == "ptyTelemetryLabel"
        assert pill.text() == "PTY: 0"
        assert pill.property("active") == "false"

        snap = mgr.open_session_sync(
            sys.executable,
            args=["-i", "-q"],
            name="prod-ssh",
            wait_for=">>>",
        )
        assert snap["alive"] is True

        pill.click()
        qapp.processEvents()

        assert pill.text() == "PTY: 1 active [prod-ssh]"
        assert pill.property("active") == "true"

        drawer = window._skills_memory_drawer
        current_tab = drawer.tabs.tabText(drawer.tabs.currentIndex())
        assert current_tab == "Terminals (PTY)"
        assert drawer.pty_session_list.count() == 1
        assert "[prod-ssh]" in drawer.pty_session_list.item(0).text()

        drawer.close_selected_pty_session()
        qapp.processEvents()
        assert pill.text() == "PTY: 0"
        assert pill.property("active") == "false"
    finally:
        mgr.close_all()
        window.deleteLater()
        bridge.deleteLater()
        qapp.processEvents()


def test_skills_memory_drawer_skill_create_and_delete_controls(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    """Skills tab + New Skill and Delete Skill manage 0o600 SKILL.md playbooks and sync combos."""
    import stat
    from PySide6.QtWidgets import QComboBox, QLabel, QLineEdit, QListWidget, QPushButton, QTextBrowser
    from zelyr.gui.widgets.skills_memory_drawer import SkillsMemoryDrawer

    config_root = tmp_path / "config" / "zelyr"
    drawer = SkillsMemoryDrawer(config_dir=config_root)
    try:
        name_input = drawer.findChild(QLineEdit, "skillNameInput")
        desc_input = drawer.findChild(QLineEdit, "skillDescInput")
        new_btn = drawer.findChild(QPushButton, "skillNewBtn")
        rm_btn = drawer.findChild(QPushButton, "skillRemoveBtn")
        skill_list = drawer.findChild(QListWidget, "skillList")
        skill_view = drawer.findChild(QTextBrowser, "skillView")
        skill_status = drawer.findChild(QLabel, "skillStatusLabel")
        routine_combo = drawer.findChild(QComboBox, "routineSkillCombo")
        assert name_input is not None
        assert desc_input is not None
        assert new_btn is not None
        assert rm_btn is not None
        assert skill_list is not None
        assert skill_view is not None
        assert skill_status is not None
        assert routine_combo is not None

        name_input.setText("Deploy Check")
        desc_input.setText("Verify zero-downtime rollout")
        new_btn.click()
        qapp.processEvents()

        skill_file = config_root / "skills" / "deploy-check" / "SKILL.md"
        assert skill_file.is_file()
        assert stat.S_IMODE(skill_file.stat().st_mode) == 0o600
        assert name_input.text() == ""
        assert desc_input.text() == ""
        assert skill_list.currentItem() is not None
        assert skill_list.currentItem().text() == "deploy-check"
        assert "Verify zero-downtime rollout" in skill_view.toPlainText()
        assert routine_combo.findText("deploy-check") >= 0
        assert "Created skill 'deploy-check'" in skill_status.text()

        # Duplicate name shows inline error without raising.
        name_input.setText("deploy-check")
        new_btn.click()
        qapp.processEvents()
        assert "already exists" in skill_status.text()
        assert name_input.text() == "deploy-check"

        # Delete Skill removes the user SKILL.md cleanly and refreshes lists.
        matches = [
            skill_list.item(i).text()
            for i in range(skill_list.count())
            if skill_list.item(i).text() == "deploy-check"
        ]
        assert matches == ["deploy-check"]
        for i in range(skill_list.count()):
            if skill_list.item(i).text() == "deploy-check":
                skill_list.setCurrentRow(i)
                break
        assert drawer.remove_selected_skill() is True
        assert not skill_file.parent.exists()
        assert routine_combo.findText("deploy-check") == -1
        assert "Removed skill 'deploy-check'" in skill_status.text()

        # Empty selection guard must not raise.
        skill_list.setCurrentRow(-1)
        skill_list.clearSelection()
        assert drawer.remove_selected_skill() is False
        assert skill_status.text() == "No skill selected."
    finally:
        drawer.deleteLater()
        qapp.processEvents()


def test_skills_memory_drawer_mcp_servers_tab_and_probe(qapp, tmp_path):
    """MCP Servers tab renders configured servers, handles empty state, and probes off-thread."""
    import json
    import sys
    import time

    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QLabel, QListWidget, QPlainTextEdit, QPushButton

    from zelyr.gui.widgets.skills_memory_drawer import SkillsMemoryDrawer

    config_root = tmp_path / "config" / "zelyr"
    config_root.mkdir(parents=True, exist_ok=True)

    # Local stateless stdio MCP server with one tool ("echo").
    mcp_script = tmp_path / "stateless_mcp_server.py"
    mcp_script.write_text(
        "\n".join(
            [
                "import json",
                "import sys",
                "",
                "for raw in sys.stdin:",
                "    raw = raw.strip()",
                "    if not raw:",
                "        continue",
                "    msg = json.loads(raw)",
                "    req_id = msg.get('id')",
                "    method = msg.get('method', '')",
                "    if method == 'initialize':",
                "        resp = {",
                "            'jsonrpc': '2.0',",
                "            'id': req_id,",
                "            'result': {",
                "                'protocolVersion': '2024-11-05',",
                "                'capabilities': {'tools': {}},",
                "                'serverInfo': {'name': 'echo-test', 'version': '1.0'},",
                "            },",
                "        }",
                "        sys.stdout.write(json.dumps(resp) + '\\n')",
                "        sys.stdout.flush()",
                "    elif method == 'tools/list':",
                "        resp = {",
                "            'jsonrpc': '2.0',",
                "            'id': req_id,",
                "            'result': {",
                "                'tools': [",
                "                    {",
                "                        'name': 'echo',",
                "                        'description': 'Echo test payload',",
                "                        'inputSchema': {'type': 'object', 'properties': {}},",
                "                    }",
                "                ]",
                "            },",
                "        }",
                "        sys.stdout.write(json.dumps(resp) + '\\n')",
                "        sys.stdout.flush()",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    drawer = SkillsMemoryDrawer(config_dir=config_root)
    try:
        tab_labels = [drawer.tabs.tabText(i) for i in range(drawer.tabs.count())]
        assert "MCP Servers" in tab_labels

        server_list = drawer.findChild(QListWidget, "mcpServerList")
        probe_output = drawer.findChild(QPlainTextEdit, "mcpProbeOutput")
        status_label = drawer.findChild(QLabel, "mcpStatusLabel")
        probe_btn = drawer.findChild(QPushButton, "mcpProbeBtn")
        probe_all_btn = drawer.findChild(QPushButton, "mcpProbeAllBtn")
        refresh_btn = drawer.findChild(QPushButton, "mcpRefreshBtn")
        assert server_list is not None
        assert probe_output is not None
        assert status_label is not None
        assert probe_btn is not None
        assert probe_all_btn is not None
        assert refresh_btn is not None

        # Empty config.json -> placeholder row and disabled probe buttons.
        assert server_list.count() == 1
        assert server_list.item(0).text() == "No MCP servers configured."
        assert server_list.item(0).data(Qt.ItemDataRole.UserRole) == ""
        assert probe_btn.isEnabled() is False
        assert probe_all_btn.isEnabled() is False

        # Write isolated <config_root>/config.json and refresh via open_drawer / button.
        (config_root / "config.json").write_text(
            json.dumps(
                {
                    "mcp_servers": {
                        "echo-srv": {
                            "command": sys.executable,
                            "args": [str(mcp_script)],
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        refresh_btn.click()
        qapp.processEvents()

        assert server_list.count() == 1
        assert server_list.item(0).data(Qt.ItemDataRole.UserRole) == "echo-srv"
        assert "echo-srv" in server_list.item(0).text()
        assert probe_all_btn.isEnabled() is True
        assert probe_btn.isEnabled() is True

        # Trigger off-thread Probe All via button click.
        probe_all_btn.click()
        qapp.processEvents()

        deadline = time.monotonic() + 8.0
        while drawer._mcp_probe_workers and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.02)

        assert not drawer._mcp_probe_workers
        assert probe_all_btn.isEnabled() is True
        assert probe_btn.isEnabled() is True

        output_text = probe_output.toPlainText()
        assert "echo-srv" in output_text
        assert "2024-11-05" in output_text
        assert "mode=legacy" in output_text
        assert "echo" in output_text
        assert "1 tool(s)" in server_list.item(0).text()
        assert "Probed 1/1 MCP server(s)" in status_label.text()

        # Select server explicitly and probe single server.
        server_list.setCurrentRow(0)
        probe_btn.click()
        qapp.processEvents()

        deadline = time.monotonic() + 8.0
        while drawer._mcp_probe_workers and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.02)

        assert not drawer._mcp_probe_workers
        assert "echo" in probe_output.toPlainText()
        assert "Probed 1/1 MCP server(s)" in status_label.text()

        # Opening drawer refreshes MCP server list cleanly.
        drawer.open_drawer()
        qapp.processEvents()
        assert server_list.count() == 1
        assert server_list.item(0).data(Qt.ItemDataRole.UserRole) == "echo-srv"
    finally:
        for worker in list(getattr(drawer, "_mcp_probe_workers", [])):
            worker.wait(5000)
        drawer.close_drawer()
        drawer.deleteLater()
        qapp.processEvents()


def test_skills_memory_drawer_mcp_add_and_remove_controls(qapp, tmp_path):
    """MCP Servers tab + Add Server / Remove Server manage 0o600 config.json safely."""
    import json
    import stat

    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QLabel, QLineEdit, QListWidget, QPushButton

    from zelyr.gui.widgets.skills_memory_drawer import SkillsMemoryDrawer

    config_root = tmp_path / "config" / "zelyr"
    config_root.mkdir(parents=True, exist_ok=True)
    cfg_path = config_root / "config.json"
    cfg_path.write_text(json.dumps({"provider": "ollama"}), encoding="utf-8")

    drawer = SkillsMemoryDrawer(config_dir=config_root)
    try:
        name_input = drawer.findChild(QLineEdit, "mcpNameInput")
        cmd_input = drawer.findChild(QLineEdit, "mcpCommandInput")
        args_input = drawer.findChild(QLineEdit, "mcpArgsInput")
        add_btn = drawer.findChild(QPushButton, "mcpAddBtn")
        rm_btn = drawer.findChild(QPushButton, "mcpRemoveBtn")
        server_list = drawer.findChild(QListWidget, "mcpServerList")
        status_label = drawer.findChild(QLabel, "mcpStatusLabel")
        assert name_input is not None
        assert cmd_input is not None
        assert args_input is not None
        assert add_btn is not None
        assert rm_btn is not None
        assert server_list is not None
        assert status_label is not None

        assert rm_btn.isEnabled() is False

        # Invalid/empty input feedback without mutating config.json.
        name_input.setText("bad name")
        cmd_input.setText("python3")
        add_btn.click()
        qapp.processEvents()
        assert status_label.text().startswith("✗")
        assert "mcp_servers" not in json.loads(cfg_path.read_text(encoding="utf-8"))

        # Valid server creation preserves unrelated settings and enforces 0o600.
        name_input.setText("demo-srv")
        cmd_input.setText("python3")
        args_input.setText('-m "demo mod" --port 9000')
        add_btn.click()
        qapp.processEvents()

        assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o600
        stored = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert stored["provider"] == "ollama"
        assert stored["mcp_servers"]["demo-srv"] == {
            "command": "python3",
            "args": ["-m", "demo mod", "--port", "9000"],
        }
        assert name_input.text() == ""
        assert cmd_input.text() == ""
        assert args_input.text() == ""
        assert server_list.count() == 1
        assert server_list.item(0).data(Qt.ItemDataRole.UserRole) == "demo-srv"
        assert "Saved MCP server 'demo-srv'" in status_label.text()
        assert rm_btn.isEnabled() is True

        # Empty selection guard disables Remove Server and safely returns False.
        server_list.setCurrentRow(-1)
        server_list.clearSelection()
        qapp.processEvents()
        assert rm_btn.isEnabled() is False
        assert drawer.remove_selected_mcp_server() is False
        assert status_label.text() == "No MCP server selected."

        # Select server and remove via button click.
        server_list.setCurrentRow(0)
        qapp.processEvents()
        assert rm_btn.isEnabled() is True
        rm_btn.click()
        qapp.processEvents()

        stored_after = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert stored_after["provider"] == "ollama"
        assert "demo-srv" not in stored_after["mcp_servers"]
        assert server_list.count() == 1
        assert server_list.item(0).text() == "No MCP servers configured."
        assert rm_btn.isEnabled() is False
        assert "Removed MCP server 'demo-srv'" in status_label.text()
    finally:
        for worker in list(getattr(drawer, "_mcp_probe_workers", [])):
            worker.wait(5000)
        drawer.close_drawer()
        drawer.deleteLater()
        qapp.processEvents()


def test_mainwindow_routine_telemetry_pill_alert_and_click_opens_tab(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MainWindow routineTelemetryLabel shows active count/alerts and opens Routines tab."""
    from zelyr.engine.skills_and_memory import (
        SkillRoutineStore,
        append_routine_history,
        create_skill_template,
    )
    from zelyr.gui.styles.theme_manager import get_theme_manager

    window, bridge, _cfg = _build_main_window(qapp, tmp_path, monkeypatch)
    try:
        get_theme_manager().apply_theme(qapp, "zelyr_pro")
        assert "#routineTelemetryLabel" in qapp.styleSheet()

        pill = window.routine_telemetry_label
        assert pill.objectName() == "routineTelemetryLabel"
        assert pill.text() == "Routines: 0"
        assert pill.property("alert") == "false"

        drawer = window._skills_memory_drawer
        cfg_dir = drawer.config_dir
        create_skill_template("health-check", description="Verify health", config_dir=cfg_dir)
        store = SkillRoutineStore(config_dir=cfg_dir)
        routine = store.add_routine("health-check", "every 1h")

        pill.click()
        qapp.processEvents()

        current_tab = drawer.tabs.tabText(drawer.tabs.currentIndex())
        assert current_tab == "Routines"
        assert pill.text() == "Routines: 1 active"
        assert pill.property("alert") == "false"

        append_routine_history(
            {
                "timestamp": 1700000000.0,
                "routine_id": routine.id,
                "skill_name": "health-check",
                "schedule": "every 1h",
                "status": "error",
                "dry_run": False,
                "blocked_steps": [],
                "summary": "simulated failure",
            },
            config_dir=cfg_dir,
        )
        drawer.close_drawer()
        qapp.processEvents()

        assert pill.text() == "Routines: 1 active (1 alert)"
        assert pill.property("alert") == "true"
    finally:
        window.deleteLater()
        bridge.deleteLater()
        qapp.processEvents()


def test_mainwindow_mcp_telemetry_pill_and_click_opens_tab(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MainWindow header mcpTelemetryLabel tracks MCP servers and opens MCP Servers tab."""
    import sys
    from zelyr.gui.styles.theme_manager import get_theme_manager
    from zelyr.tools.mcp_client import upsert_mcp_server

    window, bridge, _cfg = _build_main_window(qapp, tmp_path, monkeypatch)
    try:
        get_theme_manager().apply_theme(qapp, "zelyr_pro")
        assert "#mcpTelemetryLabel" in qapp.styleSheet()

        pill = window.mcp_telemetry_label
        assert pill.objectName() == "mcpTelemetryLabel"
        assert pill.text() == "MCP: 0"
        assert pill.property("configured") == "false"

        drawer = window._skills_memory_drawer
        cfg_dir = drawer.config_dir
        upsert_mcp_server("echo-srv", sys.executable, args=["-V"], config_dir=cfg_dir)

        pill.click()
        qapp.processEvents()

        current_tab = drawer.tabs.tabText(drawer.tabs.currentIndex())
        assert current_tab == "MCP Servers"
        assert pill.text() == "MCP: 1 server"
        assert pill.property("configured") == "true"
        assert drawer.mcp_server_list.count() == 1
        assert "echo-srv" in drawer.mcp_server_list.item(0).text()

        assert drawer.remove_selected_mcp_server() is True
        qapp.processEvents()
        assert pill.text() == "MCP: 0"
        assert pill.property("configured") == "false"
    finally:
        for worker in list(getattr(window._skills_memory_drawer, "_mcp_probe_workers", [])):
            worker.wait(5000)
        window.deleteLater()
        bridge.deleteLater()
        qapp.processEvents()


def test_skills_memory_drawer_recall_tab_search_preview_and_jump(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Recall tab searches MEMORY.md/SKILL.md/sessions, previews matches, and jumps to source."""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QLineEdit, QListWidget, QPlainTextEdit, QPushButton

    from zelyr.db.memory import add_message, create_session
    from zelyr.gui.widgets.skills_memory_drawer import SkillsMemoryDrawer

    monkeypatch.setenv("ZELYR_MEMORY_DB", str(tmp_path / "memory.db"))
    config_root = tmp_path / "config" / "zelyr"
    (config_root / "skills" / "arch-tune").mkdir(parents=True, exist_ok=True)
    (config_root / "MEMORY.md").write_text(
        "# Memory\n- Prefer fast zsh startup hooks\n",
        encoding="utf-8",
    )
    (config_root / "skills" / "arch-tune" / "SKILL.md").write_text(
        "---\nname: arch-tune\ndescription: Diagnose zsh startup latency\n---\n"
        "## Steps\n- Benchmark zsh startup plugins\n",
        encoding="utf-8",
    )
    db_file = tmp_path / "memory.db"
    create_session("sess-recall-tab", "zsh startup tuning", db_path=str(db_file))
    add_message("sess-recall-tab", "user", "Check zsh startup hooks today", db_path=str(db_file))

    drawer = SkillsMemoryDrawer(config_dir=config_root)
    try:
        query_input = drawer.findChild(QLineEdit, "recallQueryInput")
        search_btn = drawer.findChild(QPushButton, "recallSearchBtn")
        results_list = drawer.findChild(QListWidget, "recallResultsList")
        preview = drawer.findChild(QPlainTextEdit, "recallPreview")
        assert query_input is not None
        assert search_btn is not None
        assert results_list is not None
        assert preview is not None

        assert results_list.count() == 1
        assert "Enter a query" in results_list.item(0).text()

        # Run unified search via Search button.
        query_input.setText("zsh startup")
        search_btn.click()
        qapp.processEvents()

        labels = [results_list.item(i).text() for i in range(results_list.count())]
        joined = "\n".join(labels)
        assert "[MEMORY]" in joined
        assert "[SKILL]" in joined
        assert "[SESSION]" in joined
        assert preview.toPlainText().strip() != ""

        # Activate [SKILL] item -> jumps to Skills tab and selects 'arch-tune'.
        skill_row = next(
            i
            for i in range(results_list.count())
            if isinstance(results_list.item(i).data(Qt.ItemDataRole.UserRole), dict)
            and results_list.item(i).data(Qt.ItemDataRole.UserRole).get("source") == "skill"
        )
        results_list.setCurrentRow(skill_row)
        qapp.processEvents()
        assert "arch-tune" in preview.toPlainText()
        results_list.itemActivated.emit(results_list.item(skill_row))
        qapp.processEvents()
        assert drawer.tabs.tabText(drawer.tabs.currentIndex()) == "Skills"
        assert drawer.skill_list.currentItem() is not None
        assert drawer.skill_list.currentItem().text() == "arch-tune"

        # Activate [MEMORY] item -> jumps back to MEMORY.md tab.
        drawer.select_tab("Recall")
        mem_row = next(
            i
            for i in range(results_list.count())
            if isinstance(results_list.item(i).data(Qt.ItemDataRole.UserRole), dict)
            and results_list.item(i).data(Qt.ItemDataRole.UserRole).get("source") == "memory"
        )
        results_list.setCurrentRow(mem_row)
        qapp.processEvents()
        assert "Prefer fast zsh startup hooks" in preview.toPlainText()
        results_list.itemDoubleClicked.emit(results_list.item(mem_row))
        qapp.processEvents()
        assert drawer.tabs.tabText(drawer.tabs.currentIndex()) == "MEMORY.md"

        # Empty-match search renders clean placeholder.
        query_input.setText("nonexistent-zzz-token")
        query_input.returnPressed.emit()
        qapp.processEvents()
        assert results_list.count() == 1
        assert results_list.item(0).text() == "No matching entries found."
        assert preview.toPlainText() == ""
    finally:
        drawer.close_drawer()
        drawer.deleteLater()
        qapp.processEvents()


def test_mainwindow_context_pill_click_opens_recall_and_live_syncs(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Clicking contextTelemetryLabel opens Recall tab and syncs on skill/memory changes."""
    import re
    from PySide6.QtWidgets import QLineEdit, QPushButton
    from zelyr.gui.styles.theme_manager import get_theme_manager

    window, bridge, _cfg = _build_main_window(qapp, tmp_path, monkeypatch)
    try:
        get_theme_manager().apply_theme(qapp, "zelyr_pro")
        assert "#contextTelemetryLabel:hover" in qapp.styleSheet()

        pill = window.context_telemetry_label
        match_before = re.search(r"skills=(\d+)", pill.toolTip())
        assert match_before is not None
        count_before = int(match_before.group(1))

        pill.click()
        qapp.processEvents()

        drawer = window._skills_memory_drawer
        assert drawer.tabs.tabText(drawer.tabs.currentIndex()) == "Recall"

        # Creating a skill via drawer emits context_changed and updates header pill tooltip.
        name_input = drawer.findChild(QLineEdit, "skillNameInput")
        new_btn = drawer.findChild(QPushButton, "skillNewBtn")
        rm_btn = drawer.findChild(QPushButton, "skillRemoveBtn")
        assert name_input is not None
        assert new_btn is not None
        assert rm_btn is not None

        name_input.setText("sync-demo-skill")
        new_btn.click()
        qapp.processEvents()

        match_after = re.search(r"skills=(\d+)", pill.toolTip())
        assert match_after is not None
        assert int(match_after.group(1)) == count_before + 1

        # Deleting the skill immediately updates header pill back down.
        rm_btn.click()
        qapp.processEvents()

        match_final = re.search(r"skills=(\d+)", pill.toolTip())
        assert match_final is not None
        assert int(match_final.group(1)) == count_before
    finally:
        for worker in list(getattr(window._skills_memory_drawer, "_mcp_probe_workers", [])):
            worker.wait(5000)
        window.deleteLater()
        bridge.deleteLater()
        qapp.processEvents()


def test_skills_memory_drawer_skill_editor_save_and_schedule_shortcut(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    """User SKILL.md is editable/saveable at 0o600 and Schedule -> jumps to Routines."""
    import stat
    from PySide6.QtWidgets import (
        QComboBox,
        QLabel,
        QListWidget,
        QPushButton,
        QTextBrowser,
    )

    from zelyr.engine.skills_and_memory import SkillEngine, create_skill_template
    from zelyr.gui.widgets.skills_memory_drawer import SkillsMemoryDrawer

    config_root = tmp_path / "config" / "zelyr"
    skill_path = create_skill_template(
        "release-audit",
        description="Initial release audit",
        config_dir=config_root,
    )

    drawer = SkillsMemoryDrawer(config_dir=config_root)
    context_events: list[bool] = []
    drawer.context_changed.connect(lambda: context_events.append(True))
    try:
        skill_list = drawer.findChild(QListWidget, "skillList")
        skill_view = drawer.findChild(QTextBrowser, "skillView")
        save_btn = drawer.findChild(QPushButton, "skillSaveBtn")
        sched_btn = drawer.findChild(QPushButton, "skillScheduleBtn")
        status_label = drawer.findChild(QLabel, "skillStatusLabel")
        routine_combo = drawer.findChild(QComboBox, "routineSkillCombo")
        assert skill_list is not None
        assert skill_view is not None
        assert save_btn is not None
        assert sched_btn is not None
        assert status_label is not None
        assert routine_combo is not None

        # Built-in read-only skill (if discovered) stays read-only & cannot be overwritten.
        builtin_items = [
            i for i in range(skill_list.count()) if skill_list.item(i).text() == "pc-system-health"
        ]
        if builtin_items:
            skill_list.setCurrentRow(builtin_items[0])
            qapp.processEvents()
            assert skill_view.isReadOnly() is True
            assert save_btn.isEnabled() is False
            assert drawer.save_selected_skill() is False

        # Select user-owned 'release-audit' skill -> editable, saveable at 0o600.
        user_row = next(
            i for i in range(skill_list.count()) if skill_list.item(i).text() == "release-audit"
        )
        skill_list.setCurrentRow(user_row)
        qapp.processEvents()
        assert skill_view.isReadOnly() is False
        assert save_btn.isEnabled() is True
        assert sched_btn.isEnabled() is True

        updated_md = (
            "---\n"
            "name: release-audit\n"
            'description: "Edited release verification"\n'
            'triggers: "release-audit"\n'
            "---\n\n"
            "## Goal\nEdited release verification\n\n"
            "## Steps\n1. Run smoke checks cleanly.\n"
        )
        skill_view.setPlainText(updated_md)
        save_btn.click()
        qapp.processEvents()

        assert stat.S_IMODE(skill_path.stat().st_mode) == 0o600
        assert "Edited release verification" in skill_path.read_text(encoding="utf-8")
        assert status_label.text() == "✓ Saved skill 'release-audit'."
        assert len(context_events) >= 1

        # Fresh SkillEngine reload sees edited description and body.
        reloaded = SkillEngine(config_dir=config_root).get_skill("release-audit")
        assert reloaded is not None
        assert reloaded.description == "Edited release verification"
        assert "Run smoke checks cleanly." in reloaded.body

        # Clicking 'Schedule ->' pre-selects skill in routineSkillCombo and switches tab.
        sched_btn.click()
        qapp.processEvents()
        assert drawer.tabs.tabText(drawer.tabs.currentIndex()) == "Routines"
        assert routine_combo.currentText() == "release-audit"
    finally:
        drawer.close_drawer()
        drawer.deleteLater()
        qapp.processEvents()


def test_mainwindow_preset_selector_switches_persists_and_updates_header(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MainWindow presetSelector switches presets, writes 0o600 config, and updates header."""
    import json
    import stat
    from PySide6.QtWidgets import QComboBox
    from zelyr.gui.styles.theme_manager import get_theme_manager

    config_root = tmp_path / "config" / "zelyr"
    config_root.mkdir(parents=True, exist_ok=True)
    cfg_path = config_root / "config.json"
    cfg_path.write_text(json.dumps({"preserve_me": "keep-this"}), encoding="utf-8")

    window, bridge, cfg = _build_main_window(qapp, tmp_path, monkeypatch)
    try:
        get_theme_manager().apply_theme(qapp, "zelyr_pro")
        assert "#presetSelector" in qapp.styleSheet()

        cfg.apply_model_preset("fast-local", persist=False)
        window._populate_preset_selector(cfg)
        window._refresh_context_telemetry()

        selector = window.findChild(QComboBox, "presetSelector")
        assert selector is not None
        assert selector.currentData() == "fast-local"
        assert "fast-local" in window.context_telemetry_label.text()

        deep_idx = selector.findData("deep-local")
        assert deep_idx >= 0
        selector.setCurrentIndex(deep_idx)
        qapp.processEvents()

        assert cfg.active_preset == "deep-local"
        assert cfg.ollama_model == "qwen3.5:9b"
        assert window.model_combo.currentText() == "qwen3.5:9b"
        assert "deep-local" in window.context_telemetry_label.text()

        assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o600
        stored = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert stored["preserve_me"] == "keep-this"
        assert stored["active_preset"] == "deep-local"
        assert stored["ollama_model"] == "qwen3.5:9b"
    finally:
        for worker in list(getattr(window._skills_memory_drawer, "_mcp_probe_workers", [])):
            worker.wait(5000)
        window.deleteLater()
        bridge.deleteLater()
        qapp.processEvents()


def test_skills_memory_drawer_run_due_now_button_updates_history(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    """Routines tab Run Due Now button executes only overdue routines off-thread."""
    import time
    from PySide6.QtWidgets import QLabel, QListWidget, QPushButton

    from zelyr.engine.skills_and_memory import SkillRoutineStore, create_skill_template
    from zelyr.gui.widgets.skills_memory_drawer import SkillsMemoryDrawer

    config_root = tmp_path / "config" / "zelyr"
    create_skill_template("due-health", description="Due health check", config_dir=config_root)
    create_skill_template("future-health", description="Future check", config_dir=config_root)
    now_ts = time.time()
    store = SkillRoutineStore(config_dir=config_root)
    store.add_routine("due-health", "every 30s", now=now_ts - 60)
    store.add_routine("future-health", "every 1h", now=now_ts)

    class _DueOrch:
        confirm_callback = None

        async def generate_stream(self, payload: dict):
            yield {"choices": [{"delta": {"content": "Due audit green."}}]}

    drawer = SkillsMemoryDrawer(config_dir=config_root, orchestrator=_DueOrch())
    events: list[bool] = []
    drawer.routines_changed.connect(lambda: events.append(True))
    try:
        run_due_btn = drawer.findChild(QPushButton, "routineRunDueBtn")
        status_label = drawer.findChild(QLabel, "routineStatusLabel")
        history_list = drawer.findChild(QListWidget, "routineHistoryList")
        assert run_due_btn is not None
        assert status_label is not None
        assert history_list is not None
        assert run_due_btn.isEnabled() is True

        run_due_btn.click()
        qapp.processEvents()

        deadline = time.monotonic() + 8.0
        while drawer._routine_workers and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.02)

        assert not drawer._routine_workers
        assert run_due_btn.isEnabled() is True
        assert "Ran 1 due routine(s)" in status_label.text()
        hist_texts = [history_list.item(i).text() for i in range(history_list.count())]
        assert any("due-health" in txt for txt in hist_texts)
        assert not any("future-health" in txt for txt in hist_texts)
        assert len(events) >= 1
    finally:
        for worker in list(getattr(drawer, "_routine_workers", [])):
            worker.wait(5000)
        drawer.close_drawer()
        drawer.deleteLater()
        qapp.processEvents()


def test_mainwindow_command_palette_ctrl_k_filters_and_executes(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ctrl+K / open_command_palette() filters actions live and dispatches tabs/presets."""
    from PySide6.QtWidgets import QDialog, QLineEdit, QListWidget

    window, bridge, cfg = _build_main_window(qapp, tmp_path, monkeypatch)
    try:
        assert window._command_palette_shortcut.key().toString() == "Ctrl+K"
        cfg.apply_model_preset("fast-local", persist=False)
        window._populate_preset_selector(cfg)
        window._refresh_context_telemetry()

        dlg = window.open_command_palette()
        assert isinstance(dlg, QDialog)
        assert dlg.objectName() == "commandPaletteDialog"
        search_input = dlg.findChild(QLineEdit, "paletteSearchInput")
        action_list = dlg.findChild(QListWidget, "paletteActionList")
        assert search_input is not None
        assert action_list is not None
        assert action_list.count() >= 8

        # Filter '/pty' and activate via Return -> opens Terminals (PTY) tab and closes dialog.
        search_input.setText("/pty")
        qapp.processEvents()
        assert action_list.count() == 1
        assert "/pty" in action_list.item(0).text()
        search_input.returnPressed.emit()
        qapp.processEvents()
        assert dlg.isVisible() is False
        drawer = window._skills_memory_drawer
        assert drawer.tabs.tabText(drawer.tabs.currentIndex()) == "Terminals (PTY)"

        # Filter '/preset deep-local' -> switches preset & updates contextTelemetryLabel.
        dlg2 = window.open_command_palette()
        search2 = dlg2.findChild(QLineEdit, "paletteSearchInput")
        list2 = dlg2.findChild(QListWidget, "paletteActionList")
        assert search2 is not None and list2 is not None
        search2.setText("/preset deep-local")
        qapp.processEvents()
        assert list2.count() == 1
        list2.itemActivated.emit(list2.item(0))
        qapp.processEvents()
        assert cfg.active_preset == "deep-local"
        assert "deep-local" in window.context_telemetry_label.text()

        # Filter '/doctor' -> refreshes telemetry & updates startup status label.
        dlg3 = window.open_command_palette()
        search3 = dlg3.findChild(QLineEdit, "paletteSearchInput")
        list3 = dlg3.findChild(QListWidget, "paletteActionList")
        assert search3 is not None and list3 is not None
        search3.setText("/doctor")
        qapp.processEvents()
        assert list3.count() == 1
        search3.returnPressed.emit()
        qapp.processEvents()
        assert "Telemetry Refreshed" in window._startup_status.text()
    finally:
        for worker in list(getattr(window._skills_memory_drawer, "_mcp_probe_workers", [])):
            worker.wait(5000)
        window.deleteLater()
        bridge.deleteLater()
        qapp.processEvents()


def test_skills_memory_drawer_pty_key_picker_and_save_and_schedule(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    """Terminals (PTY) tab key picker sends selected keys and Save & Schedule jumps to Routines."""
    import sys
    import time
    from PySide6.QtWidgets import QComboBox, QListWidget, QPushButton
    from zelyr.engine.pty_sessions import PTYSessionManager
    from zelyr.gui.widgets.skills_memory_drawer import SkillsMemoryDrawer

    config_root = tmp_path / "config" / "zelyr"
    mgr = PTYSessionManager()
    drawer = SkillsMemoryDrawer(config_dir=config_root, pty_manager=mgr)
    try:
        mgr.open_session_sync(
            sys.executable,
            args=["-i", "-q"],
            name="drawer-key-flow",
            wait_for=">>>",
        )
        drawer.refresh_pty_sessions()
        qapp.processEvents()

        key_combo = drawer.findChild(QComboBox, "ptyKeyCombo")
        send_key_btn = drawer.findChild(QPushButton, "ptySendKeyBtn")
        learn_sched_btn = drawer.findChild(QPushButton, "ptyLearnScheduleBtn")
        routine_combo = drawer.findChild(QComboBox, "routineSkillCombo")
        skill_list = drawer.findChild(QListWidget, "skillList")
        assert key_combo is not None
        assert send_key_btn is not None
        assert learn_sched_btn is not None
        assert routine_combo is not None
        assert skill_list is not None

        # Verify expected navigation keys are populated and send Ctrl+L off-thread.
        items = [key_combo.itemText(i) for i in range(key_combo.count())]
        for expected_key in ("Tab", "Up", "Down", "PgUp", "PgDn", "Ctrl+L"):
            assert expected_key in items

        # Put recognizable text in session first, then send Ctrl+L via picker + Send Key.
        mgr.send_sync("drawer-key-flow", text="print('KEY_PICKER_MARK')", keys=["Enter"], wait_for="KEY_PICKER_MARK")
        ctrl_l_idx = key_combo.findText("Ctrl+L")
        assert ctrl_l_idx >= 0
        key_combo.setCurrentIndex(ctrl_l_idx)
        send_key_btn.click()
        qapp.processEvents()

        deadline = time.monotonic() + 8.0
        while drawer._pty_send_workers and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.02)
        qapp.processEvents()
        assert drawer._pty_send_workers == []
        transcript_events = mgr.get_transcript("drawer-key-flow", limit=20)
        assert any("Ctrl+L" in str(ev.get("detail") or "") for ev in transcript_events)

        # Save & Schedule -> distills to SKILL.md, selects it in routineSkillCombo, and opens Routines.
        learn_sched_btn.click()
        qapp.processEvents()

        skill_file = config_root / "skills" / "drawer-key-flow" / "SKILL.md"
        assert skill_file.is_file()
        assert (skill_file.stat().st_mode & 0o777) == 0o600
        assert drawer.tabs.tabText(drawer.tabs.currentIndex()) == "Routines"
        assert routine_combo.currentText() == "drawer-key-flow"
    finally:
        for worker in list(getattr(drawer, "_pty_send_workers", [])):
            worker.wait(5000)
        mgr.close_all()
        drawer.deleteLater()
        qapp.processEvents()


def test_skills_memory_drawer_cached_trajectory_badge_and_replay_button(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    """Skills tab displays Cached Trajectory step badge and replays distilled trajectories off-thread."""
    import sys
    import time
    from PySide6.QtWidgets import QLabel, QListWidget, QPushButton
    from zelyr.engine.pty_sessions import PTYSessionManager
    from zelyr.engine.skills_and_memory import create_skill_template
    from zelyr.gui.widgets.skills_memory_drawer import SkillsMemoryDrawer

    config_root = tmp_path / "config" / "zelyr"
    create_skill_template("plain-manual-skill", description="No trajectory here", config_dir=config_root)

    mgr = PTYSessionManager()
    drawer = SkillsMemoryDrawer(config_dir=config_root, pty_manager=mgr)
    try:
        # Distill a live python PTY session into a cached-trajectory skill.
        mgr.open_session_sync(
            sys.executable,
            args=["-i", "-q"],
            name="gui-replay-src",
            wait_for=">>>",
        )
        mgr.send_sync(
            "gui-replay-src",
            text="print('GUI_REPLAY_VERIFIED')",
            keys=["Enter"],
            wait_for="GUI_REPLAY_VERIFIED",
        )
        mgr.distill_to_skill("gui-replay-src", skill_name="gui-cached-skill", config_dir=config_root)
        mgr.close_all()

        drawer.refresh_skills(select_name="plain-manual-skill")
        qapp.processEvents()

        traj_label = drawer.findChild(QLabel, "skillTrajectoryLabel")
        replay_btn = drawer.findChild(QPushButton, "skillReplayBtn")
        status_label = drawer.findChild(QLabel, "skillStatusLabel")
        skill_list = drawer.findChild(QListWidget, "skillList")
        assert traj_label is not None
        assert replay_btn is not None
        assert status_label is not None
        assert skill_list is not None

        assert traj_label.text() == "No cached trajectory"
        assert replay_btn.isEnabled() is False

        # Select cached-trajectory skill -> badge shows step count and Replay Trajectory enables.
        drawer.refresh_skills(select_name="gui-cached-skill")
        qapp.processEvents()
        assert "Cached Trajectory:" in traj_label.text()
        assert "step(s)" in traj_label.text()
        assert replay_btn.isEnabled() is True

        replay_btn.click()
        qapp.processEvents()
        deadline = time.monotonic() + 8.0
        while getattr(drawer, "_skill_replay_workers", []) and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.02)
        qapp.processEvents()

        assert getattr(drawer, "_skill_replay_workers", []) == []
        assert replay_btn.isEnabled() is True
        assert "Replayed 'gui-cached-skill'" in status_label.text()
        assert "GUI_REPLAY_VERIFIED" in status_label.text()
    finally:
        for worker in list(getattr(drawer, "_skill_replay_workers", [])):
            worker.wait(5000)
        mgr.close_all()
        drawer.deleteLater()
        qapp.processEvents()


def test_mainwindow_command_palette_skill_replay_action(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ctrl+K command palette lists /skill replay entries and triggers off-thread drawer replay."""
    import time
    from PySide6.QtWidgets import QLabel, QLineEdit, QListWidget
    from zelyr.engine.skills_and_memory import SkillEngine, create_skill_template

    config_root = tmp_path / "config" / "zelyr"
    monkeypatch.setenv("ZELYR_CONFIG_DIR", str(config_root))
    create_skill_template("plain-no-replay", description="Plain skill", config_dir=config_root)
    SkillEngine(config_dir=config_root).save_skill(
        "palette-echo-replay",
        "Echo cached trajectory via Ctrl+K palette",
        "## Goal\nReplay echo step.\n\n## Cached Trajectory\n```json\n"
        '[{"action": "open", "command": "/bin/sh", "args": []}, '
        '{"action": "send", "inputs": "echo PALETTE_REPLAY_OK", "keys": ["Enter"], "expected": "PALETTE_REPLAY_OK"}]\n```\n',
    )

    window, bridge, _cfg = _build_main_window(qapp, tmp_path, monkeypatch)
    try:
        dlg = window.open_command_palette()
        search_input = dlg.findChild(QLineEdit, "paletteSearchInput")
        action_list = dlg.findChild(QListWidget, "paletteActionList")
        assert search_input is not None
        assert action_list is not None

        labels = [action_list.item(i).text() for i in range(action_list.count())]
        assert any("/skill replay palette-echo-replay" in lbl and "2 steps" in lbl for lbl in labels)
        assert not any("/skill replay plain-no-replay" in lbl for lbl in labels)

        search_input.setText("/skill replay palette-echo-replay")
        qapp.processEvents()
        assert action_list.count() == 1
        search_input.returnPressed.emit()
        qapp.processEvents()

        assert dlg.isVisible() is False
        drawer = window._skills_memory_drawer
        assert drawer.tabs.tabText(drawer.tabs.currentIndex()) == "Skills"

        deadline = time.monotonic() + 8.0
        while getattr(drawer, "_skill_replay_workers", []) and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.02)
        qapp.processEvents()

        status_label = drawer.findChild(QLabel, "skillStatusLabel")
        assert status_label is not None
        assert "Replayed 'palette-echo-replay'" in status_label.text()
        assert "PALETTE_REPLAY_OK" in status_label.text()
    finally:
        drawer = getattr(window, "_skills_memory_drawer", None)
        if drawer is not None:
            for worker in list(getattr(drawer, "_skill_replay_workers", [])):
                worker.wait(5000)
            for worker in list(getattr(drawer, "_mcp_probe_workers", [])):
                worker.wait(5000)
        window.deleteLater()
        bridge.deleteLater()
        qapp.processEvents()


def test_skills_memory_drawer_history_execution_mode_and_pty_keys_input(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    """Drawer routineHistoryList shows [cached]/[llm] and ptySendInput supports --keys sequences."""
    import sys
    import time
    from PySide6.QtWidgets import QLabel, QLineEdit, QListWidget
    from zelyr.engine.pty_sessions import PTYSessionManager
    from zelyr.engine.skills_and_memory import append_routine_history
    from zelyr.gui.widgets.skills_memory_drawer import SkillsMemoryDrawer

    config_root = tmp_path / "config" / "zelyr"
    append_routine_history(
        {
            "routine_id": "rtn_c",
            "skill_name": "cached-skill",
            "schedule": "every 1h",
            "status": "success",
            "execution_mode": "cached_trajectory",
            "summary": "Cached run ok",
        },
        config_dir=config_root,
    )
    append_routine_history(
        {
            "routine_id": "rtn_l",
            "skill_name": "llm-skill",
            "schedule": "every 1h",
            "status": "success",
            "execution_mode": "llm",
            "summary": "LLM run ok",
        },
        config_dir=config_root,
    )

    mgr = PTYSessionManager()
    drawer = SkillsMemoryDrawer(config_dir=config_root, pty_manager=mgr)
    try:
        hist_list = drawer.findChild(QListWidget, "routineHistoryList")
        send_input = drawer.findChild(QLineEdit, "ptySendInput")
        pty_status = drawer.findChild(QLabel, "ptyStatusLabel")
        assert hist_list is not None
        assert send_input is not None
        assert pty_status is not None

        hist_texts = [hist_list.item(i).text() for i in range(hist_list.count())]
        assert any("[cached]" in t for t in hist_texts)
        assert any("[llm]" in t for t in hist_texts)

        mgr.open_session_sync(
            sys.executable,
            args=["-i", "-q"],
            name="gui-keys-input",
            wait_for=">>>",
        )
        drawer.refresh_pty_sessions()
        qapp.processEvents()

        # Malformed --keys surfaces ValueError cleanly in ptyStatusLabel without clearing input.
        send_input.setText("--keys Down,,Enter")
        assert drawer.send_selected_pty_input() is None
        assert "✗" in pty_status.text()
        assert send_input.text() == "--keys Down,,Enter"

        # Valid --keys sequence dispatches off-thread via _PTYSendWorker.
        send_input.setText("--keys Down,Enter")
        worker = drawer.send_selected_pty_input()
        assert worker is not None
        qapp.processEvents()
        deadline = time.monotonic() + 8.0
        while drawer._pty_send_workers and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.02)
        qapp.processEvents()
        assert drawer._pty_send_workers == []
        events = mgr.get_transcript("gui-keys-input", limit=20)
        assert any("['Down', 'Enter']" in str(ev.get("detail") or "") for ev in events)
    finally:
        for worker in list(getattr(drawer, "_pty_send_workers", [])):
            worker.wait(5000)
        mgr.close_all()
        drawer.deleteLater()
        qapp.processEvents()


def test_skills_memory_drawer_audit_policy_button_verdicts(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    """Skills tab Audit Policy button runs dry-run policy evaluation without spawning processes."""
    from PySide6.QtWidgets import QLabel, QPushButton
    from zelyr.engine.skills_and_memory import SkillEngine, create_skill_template
    from zelyr.gui.widgets.skills_memory_drawer import SkillsMemoryDrawer

    config_root = tmp_path / "config" / "zelyr"
    engine = SkillEngine(config_dir=config_root)
    create_skill_template("plain-no-audit", description="Plain", config_dir=config_root)
    engine.save_skill(
        "safe-audit-traj",
        "Safe echo",
        "## Goal\nSafe.\n\n## Cached Trajectory\n```json\n"
        '[{"action": "open", "command": "/bin/sh"}, {"action": "send", "inputs": "echo OK", "keys": ["Enter"]}]\n```\n',
    )
    engine.save_skill(
        "blocked-audit-traj",
        "Unsafe rm",
        "## Goal\nBlocked.\n\n## Cached Trajectory\n```json\n"
        '[{"action": "open", "command": "/bin/sh"}, {"action": "send", "inputs": "sudo rm -rf /", "keys": ["Enter"]}]\n```\n',
    )

    drawer = SkillsMemoryDrawer(config_dir=config_root)
    try:
        audit_btn = drawer.findChild(QPushButton, "skillAuditBtn")
        status_label = drawer.findChild(QLabel, "skillStatusLabel")
        assert audit_btn is not None
        assert status_label is not None

        drawer.refresh_skills(select_name="plain-no-audit")
        qapp.processEvents()
        assert audit_btn.isEnabled() is False

        drawer.refresh_skills(select_name="safe-audit-traj")
        qapp.processEvents()
        assert audit_btn.isEnabled() is True
        audit_btn.click()
        qapp.processEvents()
        assert "✓ Policy OK (2 step(s) allowed)" in status_label.text()

        drawer.refresh_skills(select_name="blocked-audit-traj")
        qapp.processEvents()
        assert audit_btn.isEnabled() is True
        audit_btn.click()
        qapp.processEvents()
        assert "✗ Policy Blocked:" in status_label.text()
    finally:
        drawer.deleteLater()
        qapp.processEvents()


def test_skills_memory_drawer_export_import_and_clear_history(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    """Drawer exports/imports SKILL.md bundles (policy-gated) and clears routine history."""
    import stat
    from PySide6.QtWidgets import QLabel, QListWidget, QPushButton
    from zelyr.engine.skills_and_memory import (
        SkillEngine,
        append_routine_history,
        read_routine_history,
    )
    from zelyr.gui.widgets.skills_memory_drawer import SkillsMemoryDrawer

    config_root = tmp_path / "config" / "zelyr"
    SkillEngine(config_dir=config_root).save_skill(
        "drawer-export-skill",
        "Portable drawer skill",
        "## Goal\nEcho.\n\n## Cached Trajectory\n```json\n"
        '[{"action": "open", "command": "/bin/sh"}, {"action": "send", "inputs": "echo OK", "keys": ["Enter"]}]\n```\n',
    )
    append_routine_history({"routine_id": "r1", "skill_name": "s1", "status": "success"}, config_dir=config_root)

    drawer = SkillsMemoryDrawer(config_dir=config_root)
    try:
        export_btn = drawer.findChild(QPushButton, "skillExportBtn")
        import_btn = drawer.findChild(QPushButton, "skillImportBtn")
        clear_hist_btn = drawer.findChild(QPushButton, "routineHistoryClearBtn")
        status_label = drawer.findChild(QLabel, "skillStatusLabel")
        hist_list = drawer.findChild(QListWidget, "routineHistoryList")
        assert export_btn is not None
        assert import_btn is not None
        assert clear_hist_btn is not None
        assert status_label is not None
        assert hist_list is not None

        drawer.refresh_skills(select_name="drawer-export-skill")
        qapp.processEvents()

        exported_file = tmp_path / "exported-skill.SKILL.md"
        saved = drawer.export_selected_skill(output_path=exported_file)
        assert saved == exported_file.resolve()
        assert stat.S_IMODE(exported_file.stat().st_mode) == 0o600
        assert "Exported skill 'drawer-export-skill'" in status_label.text()

        # Import valid renamed bundle -> appears in skillList and routineSkillCombo.
        renamed_bundle = tmp_path / "imported-new.SKILL.md"
        renamed_bundle.write_text(
            exported_file.read_text(encoding="utf-8").replace("name: drawer-export-skill", "name: imported-new-skill", 1),
            encoding="utf-8",
        )
        imp_res = drawer.import_skill_from_path(source_path=renamed_bundle)
        assert imp_res is not None
        assert imp_res["name"] == "imported-new-skill"
        assert "Imported skill 'imported-new-skill'" in status_label.text()

        # Policy-blocked bundle is rejected cleanly in skillStatusLabel.
        evil_bundle = tmp_path / "evil-drawer.SKILL.md"
        evil_bundle.write_text(
            '---\nname: evil-drawer\ndescription: "Blocked"\n---\n\n'
            '## Cached Trajectory\n```json\n[{"action": "open", "command": "/bin/sh"}, '
            '{"action": "send", "inputs": "sudo rm -rf /", "keys": ["Enter"]}]\n```\n',
            encoding="utf-8",
        )
        assert drawer.import_skill_from_path(source_path=evil_bundle) is None
        assert "rejected by execution policy" in status_label.text()

        # Clear History button resets routineHistoryList and routine_history.jsonl.
        clear_hist_btn.click()
        qapp.processEvents()
        assert read_routine_history(config_dir=config_root) == []
        assert hist_list.count() == 1
        assert hist_list.item(0).text() == "No routine runs recorded yet."
    finally:
        drawer.deleteLater()
        qapp.processEvents()


def test_skills_memory_drawer_low_vram_disables_slide_animation(qapp, tmp_path, monkeypatch):
    from zelyr.gui.widgets.skills_memory_drawer import SkillsMemoryDrawer

    monkeypatch.setenv("ZELYR_GUI_LOW_VRAM", "1")
    drawer = SkillsMemoryDrawer(config_dir=tmp_path / "cfg")
    try:
        assert drawer.anim.duration() == 0
    finally:
        drawer.deleteLater()
        qapp.processEvents()


def test_mainwindow_accel_telemetry_pill_and_low_vram_badge(qapp, tmp_path, monkeypatch):
    from zelyr.engine import skills_and_memory

    monkeypatch.setenv("ZELYR_GUI_LOW_VRAM", "1")
    monkeypatch.setattr(
        skills_and_memory,
        "collect_subsystem_telemetry",
        lambda config_dir=None, pty_manager=None, config=None: {
            "memory": {"used_chars": 0, "budget_chars": 2000, "pct_used": 0.0},
            "skills": {"count": 0, "names": []},
            "routines": {"total": 0, "enabled": 0, "recent_failures": 0},
            "mcp_servers": {"configured": 0, "names": []},
            "pty_sessions": {"active": 0},
            "rust_accel": {"py_extension": True, "fast_cli": True},
        },
    )

    win, _bridge, _cfg = _build_main_window(qapp, tmp_path, monkeypatch)
    try:
        pill = win.accel_telemetry_label
        assert pill.objectName() == "accelTelemetryLabel"
        assert pill.text() == "Rust: on · 0-VRAM"
        assert pill.property("accelerated") == "true"
        assert pill.property("low_vram") == "true"

        monkeypatch.delenv("ZELYR_GUI_LOW_VRAM", raising=False)
        pill.click()
        qapp.processEvents()
        assert pill.text() == "Rust: on"
        assert pill.property("low_vram") == "false"
    finally:
        win.close()
        win.deleteLater()
        qapp.processEvents()


def test_mainwindow_autonomy_panel_workflows_goals_and_approvals(qapp, tmp_path, monkeypatch):
    """Offscreen MainWindow loads autonomy state and resolves approval tickets."""
    monkeypatch.setenv("ZELYR_DISABLE_NOTIFY", "1")
    window, bridge, cfg = _build_main_window(qapp, tmp_path, monkeypatch)
    from zelyr.engine.approvals import (
        create_approval_request,
        list_pending_approvals,
    )
    from zelyr.engine.goals import create_goal
    from zelyr.engine.workflows import WorkflowStore

    cfg_dir = tmp_path / "config" / "zelyr"
    store = WorkflowStore(cfg_dir)
    store.save(
        "ops-guard",
        {
            "name": "ops-guard",
            "trigger": {"type": "schedule", "schedule": "every 1h"},
            "entry": "check",
            "nodes": [
                {
                    "id": "check",
                    "type": "tool",
                    "tool": "echo",
                    "args": {"text": "ok"},
                }
            ],
        },
    )
    goal = create_goal("Harden the parser", config_dir=cfg_dir)["goal"]
    first = create_approval_request(
        "echo", {"text": "approved"}, "safe test ticket", config_dir=cfg_dir
    )["approval"]
    second = create_approval_request(
        "echo", {"text": "denied"}, "safe deny ticket", config_dir=cfg_dir
    )["approval"]

    try:
        report = window.refresh_autonomy_panel()
        assert window._autonomy_dock is not None
        assert "ops-guard" in window._autonomy_workflow_names
        assert goal["id"] in window._autonomy_goal_ids
        assert first["id"] in window._autonomy_approval_ids
        assert second["id"] in window._autonomy_approval_ids
        briefing_text = window.autonomy_briefing_label.text()
        assert "Goals:" in briefing_text
        assert "Approvals: 2 pending" in briefing_text
        assert report["approvals"]["count"] == 2

        approved = window.approve_autonomy_ticket(first["id"])
        assert approved["ok"] is True
        assert approved["status"] == "approved"
        denied = window.deny_autonomy_ticket(second["id"])
        assert denied["status"] == "denied"
        assert list_pending_approvals(cfg_dir) == []
        assert first["id"] not in window._autonomy_approval_ids

        window.refresh_autonomy_panel()
        assert "Approvals: 0 pending" in window.autonomy_briefing_label.text()

        assert window._autonomy_dock.isHidden() is True
        window._toggle_autonomy_panel()
        assert window._autonomy_dock.isHidden() is False
        window._toggle_autonomy_panel()
        assert window._autonomy_dock.isHidden() is True
    finally:
        window.deleteLater()
        bridge.deleteLater()
