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
        assert window._chat_display.input_bar.send_btn.text() == "➤"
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
        assert window._chat_display.input_bar.send_btn.text() == "■"
        window._chat_display.input_bar.stop_requested.emit()
        assert window._chat_display.input_bar.send_btn.text() == "➤"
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
    finally:
        window.deleteLater()
        bridge.deleteLater()
