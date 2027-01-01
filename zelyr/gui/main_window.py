"""Zelyr Desktop v6.0 LTS — Main Application Window.

Implements the modular layout:
  - Toolbar (model badge, auth mode selector, expert toggle)
  - Central chat viewport with streaming message bubbles
  - Collapsible right dock: System Telemetry & Expert Logs
  - Bottom control bar: multiline input + send button
  - Status bar: active model + mode badge
"""
from __future__ import annotations
import html
import json
import logging
import os
from pathlib import Path
from typing import Any, TYPE_CHECKING
from PySide6.QtCore import Qt, QSize, Slot, QTimer, Signal
from PySide6.QtGui import QAction, QFont, QIcon, QKeySequence, QShortcut
from PySide6.QtWidgets import QButtonGroup, QDockWidget, QFrame, QHBoxLayout, QLabel, QMainWindow, QPushButton, QScrollArea, QSizePolicy, QStatusBar, QTextEdit, QToolBar, QToolButton, QVBoxLayout, QWidget, QSystemTrayIcon, QMenu, QApplication, QSplitter, QFileDialog, QDialog
from zelyr.config import get_config, AuthMode, mask_secret, normalize_ollama_url
from zelyr.core.shortcuts import SHORTCUTS
from zelyr.gui.styles.theme_manager import get_theme_manager
from zelyr.gui.widgets.swarm_pill import SwarmPill
from zelyr.gui.widgets.settings_dialog import SettingsDialog
from zelyr.gui.widgets.hub_dialog import ZelyrHubDialog
from zelyr.gui.widgets.skills_memory_drawer import SkillsMemoryDrawer
from zelyr.gui.windows.project_dialog import ProjectDialog
if TYPE_CHECKING:
    from zelyr.gui.bridge import ZelyrBridge
logger = logging.getLogger(__name__)
_AUTH_LABELS = {AuthMode.BASIC: '🛡️ BASIC', AuthMode.AUTOPILOT: '⚡ AUTOPILOT', AuthMode.STRICT: '🔒 STRICT'}
_AUTH_COLORS = {AuthMode.BASIC: '#f59e0b', AuthMode.AUTOPILOT: '#10b981', AuthMode.STRICT: '#ef4444'}

class ChatInputEdit(QTextEdit):
    """Custom input edit that sends on Enter and adds a newline on Shift+Enter."""
    send_requested = Signal()

    def keyPressEvent(self, event) -> None:
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                super().keyPressEvent(event)
            else:
                self.send_requested.emit()
                event.accept()
        else:
            super().keyPressEvent(event)

from PySide6.QtCore import QPropertyAnimation, QEasingCurve
from PySide6.QtWidgets import QComboBox, QLineEdit
import subprocess

class SettingsDrawer(QFrame):
    """Sleek dark-mode settings/swarm sidebar."""

    model_changed = Signal(str)
    connect_requested = Signal(str)   # emits the host string
    disconnect_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMaximumWidth(0)
        self.setMinimumWidth(0)
        self.setObjectName("surface")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(15)

        # ── Title ──────────────────────────────────────────────────────── #
        title = QLabel("Settings")
        title
        layout.addWidget(title)

        # ── Model Settings ─────────────────────────────────────────────── #
        model_label = QLabel("\U0001f9e0 Model Settings")
        model_label.setProperty("status", "muted")
        layout.addWidget(model_label)

        self.model_combo = QComboBox()
        
        layout.addWidget(self.model_combo)
        self._populate_models()
        self.model_combo.currentTextChanged.connect(self.model_changed)
        
        # ── Theme Settings ─────────────────────────────────────────────── #
        theme_label = QLabel("🎨 Theme Settings")
        theme_label.setProperty("status", "muted")
        layout.addWidget(theme_label)
        
        self.theme_combo = QComboBox()
        from zelyr.gui.styles.theme_manager import get_theme_manager
        tm = get_theme_manager()
        self.theme_combo.addItems(["zelyr_pro", "jarvis"] + [t for t in tm._registry.list_theme_ids() if t not in ["zelyr_pro", "jarvis"]])
        
        current = tm.active_theme_name or "zelyr_pro"
        if current in [self.theme_combo.itemText(i) for i in range(self.theme_combo.count())]:
            self.theme_combo.setCurrentText(current)
            
        layout.addWidget(self.theme_combo)
        self.theme_combo.currentTextChanged.connect(
            lambda text: get_theme_manager().apply_theme(QApplication.instance(), text)
        )

        # ── Connections & API Keys ─────────────────────────────────────── #
        conn_label = QLabel("Connections & API Keys")
        conn_label.setProperty("status", "muted")
        layout.addWidget(conn_label)

        self.ollama_host_input = QLineEdit()
        self.ollama_host_input.setPlaceholderText("192.168.1.50 or http://gpu-rig:11434")
        self.ollama_host_input.setText(get_config().get_effective_ollama_base_url())
        layout.addWidget(self.ollama_host_input)
        self.ollama_connect_btn = QPushButton("Test & Save Ollama Host")
        self.ollama_connect_btn.clicked.connect(self._apply_ollama_host)
        layout.addWidget(self.ollama_connect_btn)
        self.connection_status = QLabel("")
        self.connection_status.setProperty("status", "muted")
        layout.addWidget(self.connection_status)

        self.provider_combo = QComboBox()
        self.provider_combo.addItems(["ollama", "openrouter", "openai", "anthropic", "custom"])
        self.provider_combo.setCurrentText(getattr(get_config(), "provider", "ollama"))
        layout.addWidget(self.provider_combo)
        self.provider_base_input = QLineEdit()
        self.provider_base_input.setPlaceholderText("Optional provider base URL")
        self.provider_base_input.setText(getattr(get_config(), "provider_base_url", ""))
        layout.addWidget(self.provider_base_input)
        self.api_key_input = QLineEdit()
        self.api_key_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.api_key_input.setPlaceholderText("API key (stored chmod 0600)")
        layout.addWidget(self.api_key_input)
        self.provider_save_btn = QPushButton("Save Provider & Key")
        self.provider_save_btn.clicked.connect(self._save_provider_key)
        layout.addWidget(self.provider_save_btn)
        self.provider_status = QLabel("")
        self.provider_status.setProperty("status", "muted")
        layout.addWidget(self.provider_status)
        self._refresh_provider_status()

        # ── Swarm Nodes ────────────────────────────────────────────────── #
        node_label = QLabel("\U0001f310 Swarm Nodes")
        node_label.setProperty("status", "muted")
        layout.addWidget(node_label)

        # Status indicator
        self._status_label = QLabel("● Disconnected")
        self._status_label.setProperty("status", "danger"); self._status_label
        layout.addWidget(self._status_label)

        node_layout = QHBoxLayout()
        node_layout.setContentsMargins(0, 0, 0, 0)
        node_layout.setSpacing(6)
        self.node_input = QLineEdit()
        self.node_input.setPlaceholderText("192.168.x.x:8000")
        

        self.connect_btn = QPushButton("Connect")
        self.connect_btn.setCursor(Qt.PointingHandCursor)
        self.connect_btn.setProperty("status", "")
        self.connect_btn.style().unpolish(self.connect_btn)
        self.connect_btn.style().polish(self.connect_btn)
        self.connect_btn.clicked.connect(self._on_connect_clicked)

        node_layout.addWidget(self.node_input, 1)
        node_layout.addWidget(self.connect_btn)
        layout.addLayout(node_layout)

        # Node list — shows connected node
        self._node_list_label = QLabel("")
        self._node_list_label.setProperty("status", "muted"); self._node_list_label
        self._node_list_label.setWordWrap(True)
        layout.addWidget(self._node_list_label)

        layout.addStretch()

        # ── Audio / TTS Controls ─────────────────────────────────────────── #
        audio_label = QLabel("🔉 Audio")
        audio_label.setProperty("status", "muted"); audio_label
        layout.addWidget(audio_label)

        self._tts_toggle_btn = QPushButton("🔊  Voice Responses: ON")
        self._tts_toggle_btn.setCheckable(True)
        self._tts_toggle_btn.setChecked(True)
        self._tts_toggle_btn.setCursor(Qt.PointingHandCursor)
        self._tts_toggle_btn
        self._tts_toggle_btn.toggled.connect(self._on_tts_toggled)
        layout.addWidget(self._tts_toggle_btn)

        layout.addSpacing(20)

        self._sync_btn = QPushButton("\U0001f504 Device Sync")
        self._sync_btn.setCursor(Qt.PointingHandCursor)
        self._sync_btn
        self._sync_btn.clicked.connect(self._on_sync_clicked)
        layout.addWidget(self._sync_btn)

        layout.addSpacing(10)

        self._update_btn = QPushButton("🔄 Check for Updates")
        self._update_btn.setCursor(Qt.PointingHandCursor)
        self._update_btn
        self._update_btn.clicked.connect(self._on_update_clicked)
        layout.addWidget(self._update_btn)

        # ── Animation ────────────────────────────────────────────────────── #
        self.anim = QPropertyAnimation(self, b"maximumWidth")
        self.anim.setDuration(300)
        self.anim.setEasingCurve(QEasingCurve.Type.InOutQuart)

        self._connected = False

    def _on_tts_toggled(self, checked: bool):
        label = "🔊  Voice Responses: ON" if checked else "🔇  Voice Responses: OFF"
        self._tts_toggle_btn.setText(label)
    
    @property
    def tts_enabled(self) -> bool:
        """Whether TTS voice responses are currently enabled."""
        return self._tts_toggle_btn.isChecked()

    def _on_sync_clicked(self):
        from zelyr.gui.widgets.sync_dialog import SyncDialog
        dlg = SyncDialog(self)
        dlg.exec()

    def _on_update_clicked(self):
        from zelyr.gui.widgets.update_dialog import UpdateDialog
        dlg = UpdateDialog(self)
        dlg.exec()

    # ── Private helpers ────────────────────────────────────────────────── #
    def _populate_models(self):
        """Fetch installed Ollama models and populate the dropdown."""
        self.model_combo.blockSignals(True)
        self.model_combo.clear()
        self.model_combo.addItem("Auto-Select")
        try:
            result = subprocess.run(
                ['ollama', 'list'],
                capture_output=True, text=True, timeout=5
            )
            if result.returncode == 0:
                lines = result.stdout.strip().splitlines()
                for line in lines[1:]:  # skip header row
                    parts = line.split()
                    if parts:
                        self.model_combo.addItem(parts[0])
        except (FileNotFoundError, subprocess.TimeoutExpired):
            pass  # Ollama not installed / timed out — silently skip
        except Exception as e:
            logger.warning(f"SettingsDrawer: could not fetch ollama models: {e}")
        finally:
            self.model_combo.blockSignals(False)

    def _refresh_provider_status(self) -> None:
        cfg = get_config()
        key = (getattr(cfg, "api_keys", {}) or {}).get(getattr(cfg, "provider", "ollama"), "")
        self.provider_status.setText(
            f"provider={getattr(cfg, 'provider', 'ollama')} · key={mask_secret(key)}"
        )

    def _apply_ollama_host(self) -> None:
        import httpx

        target = normalize_ollama_url(self.ollama_host_input.text())
        try:
            with httpx.Client(timeout=3.0) as client:
                resp = client.get(f"{target}/api/tags")
            if resp.status_code != 200:
                self.connection_status.setText(f"✗ HTTP {resp.status_code} from {target}")
                return
            models = [m.get("name") for m in resp.json().get("models", []) if m.get("name")]
        except Exception as exc:
            self.connection_status.setText(f"✗ Could not reach {target}: {exc}")
            return
        cfg = get_config()
        cfg.ollama_base_url = target
        cfg.save()
        self.connection_status.setText(f"✓ {target} · {len(models)} models")
        parent = self.parent()
        if hasattr(parent, "_refresh_endpoint_badge"):
            parent._refresh_endpoint_badge()

    def _save_provider_key(self) -> None:
        cfg = get_config()
        provider = self.provider_combo.currentText().lower()
        cfg.provider = provider
        cfg.provider_base_url = self.provider_base_input.text().strip()
        key = self.api_key_input.text().strip()
        if key:
            cfg.api_keys[provider] = key
            env_map = {
                "openrouter": "OPENROUTER_API_KEY",
                "openai": "OPENAI_API_KEY",
                "anthropic": "ANTHROPIC_API_KEY",
                "custom": "ZELYR_CUSTOM_API_KEY",
            }
            if provider in env_map:
                os.environ[env_map[provider]] = key
        cfg.save()
        self.api_key_input.clear()
        self._refresh_provider_status()
        parent = self.parent()
        if hasattr(parent, "_refresh_endpoint_badge"):
            parent._refresh_endpoint_badge()

    def _on_connect_clicked(self):
        if self._connected:
            self.disconnect_requested.emit()
        else:
            host = self.node_input.text().strip()
            if host:
                self.connect_btn.setText("Connecting…")
                self.connect_btn.setEnabled(False)
                self.connect_btn.setProperty("status", "warning")
                self.connect_btn.style().unpolish(self.connect_btn)
                self.connect_btn.style().polish(self.connect_btn)
                self.connect_requested.emit(host)

    # ── Public slots called by MainWindow ─────────────────────────────── #
    def on_swarm_connected(self):
        self._connected = True
        self._status_label.setText("● Connected")
        self._status_label.setProperty("status", "success"); self._status_label.style().unpolish(self._status_label); self._status_label.style().polish(self._status_label)
        host = self.node_input.text().strip()
        self._node_list_label.setText(f"Node: {host}")
        self.connect_btn.setText("Disconnect")
        self.connect_btn.setEnabled(True)
        self.connect_btn.setProperty("status", "active")
        self.connect_btn.style().unpolish(self.connect_btn)
        self.connect_btn.style().polish(self.connect_btn)

    def on_swarm_disconnected(self):
        self._connected = False
        self._status_label.setText("● Disconnected")
        self._status_label.setProperty("status", "danger"); self._status_label
        self._node_list_label.setText("")
        self.connect_btn.setText("Connect")
        self.connect_btn.setEnabled(True)
        self.connect_btn.setProperty("status", "")
        self.connect_btn.style().unpolish(self.connect_btn)
        self.connect_btn.style().polish(self.connect_btn)

    def on_swarm_error(self, msg: str):
        self._connected = False
        self._status_label.setText(f"● Error: {msg[:40]}")
        self._status_label.setProperty("status", "warning"); self._status_label.style().unpolish(self._status_label); self._status_label.style().polish(self._status_label)
        self.connect_btn.setText("Retry")
        self.connect_btn.setEnabled(True)
        self.connect_btn.setProperty("status", "")
        self.connect_btn.style().unpolish(self.connect_btn)
        self.connect_btn.style().polish(self.connect_btn)

    # ── Toggle animation ──────────────────────────────────────────────── #
    def toggle(self):
        if self.maximumWidth() == 0:
            self._populate_models()   # refresh models each open
            self.anim.setStartValue(0)
            self.anim.setEndValue(300)
            self.anim.start()
        else:
            self.anim.setStartValue(self.width())
            self.anim.setEndValue(0)
            self.anim.start()

class MainWindow(QMainWindow):
    """Zelyr Desktop v6.0 LTS main application window."""

    def __init__(self, bridge: 'ZelyrBridge', parent: QWidget | None=None) -> None:
        super().__init__(parent)
        self._bridge = bridge
        self._streaming_bubble = None
        self._streaming_text = ''
        self.setWindowTitle('Zelyr Pro — Sovereign AI')
        self.setMinimumSize(480, 420)
        self._sidebar_auto_collapsed = False
        self.resize(1000, 750)
        self._theme_manager = get_theme_manager()

        from zelyr.memory.projects import ProjectManager
        from zelyr.memory.sessions import SessionManager

        self._project_manager = ProjectManager()
        self._current_project_id = "general"
        self._current_chat_id = None
        if not any(p["id"] == "general" for p in self._project_manager.get_projects()):
            self._project_manager.create_project(
                title="General",
                context_text="",
                project_id="general"
            )
        self._session_mgr = SessionManager()
        sessions = self._session_mgr.list_sessions(limit=100)
        self._current_session_id = sessions[0]["session_id"] if sessions else self._session_mgr.create_session(
            title="New Conversation",
            model_name=getattr(get_config(), "ollama_model", ""),
        )

        from zelyr.gui.widgets.modern_chat import ModernChatDisplay
        from zelyr.gui.widgets.modern_sidebar import ModernSidebar

        central_widget = QWidget()
        central_widget.setObjectName("mainCanvas")
        main_layout = QHBoxLayout(central_widget)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)

        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.splitter.setObjectName("workspaceSplitter")

        self.sidebar = ModernSidebar(self)
        self.sidebar.new_chat_requested.connect(self._on_new_chat)
        self.sidebar.session_selected.connect(self._on_session_selected)
        self.sidebar.rename_requested.connect(self._rename_session)
        self.sidebar.delete_requested.connect(self._delete_session)
        self.sidebar.skills_memory_requested.connect(self._show_skills_memory)
        self.sidebar.settings_requested.connect(self._show_settings)
        self.sidebar.collapse_requested.connect(lambda: self._toggle_sidebar(animate=True))
        self.sidebar.mode_changed.connect(self._on_mode_changed)
        self.sidebar.set_runtime_status("● Local Mode", True)
        self.splitter.addWidget(self.sidebar)

        workspace = QWidget()
        workspace.setObjectName("workspacePane")
        workspace_layout = QVBoxLayout(workspace)
        workspace_layout.setContentsMargins(0, 0, 0, 0)
        workspace_layout.setSpacing(0)
        self._init_autonomy_panel()
        self.workspace_bar = self._build_workspace_bar()
        workspace_layout.addWidget(self.workspace_bar)
        self._chat_display = ModernChatDisplay(self)
        self._chat_display.starter_prompt.connect(self._on_starter_prompt)
        self._chat_display.stop_requested.connect(self._stop_generation)
        self._chat_display.policy_decision.connect(self._on_policy_decision)
        self._chat_display.input_bar.attach_btn.clicked.connect(self._on_attach_file)
        workspace_layout.addWidget(self._chat_display, 1)
        self.splitter.addWidget(workspace)
        self.splitter.setCollapsible(0, False)
        self.splitter.setCollapsible(1, False)
        self.splitter.setHandleWidth(1)
        self.splitter.setSizes([260, 940])
        main_layout.addWidget(self.splitter, 1)

        self.settings_drawer = SettingsDrawer(self)
        self.settings_drawer.hide()
        from zelyr.gui.widgets.health_radar import HealthRadarWidget

        self.health_radar = HealthRadarWidget(self)
        self.health_radar.hide()
        
        # Radar sidebar button has been removed per design spec (v11.2 purge).
        # The radar_btn stub is kept so any residual references don't raise AttributeError.
        self.radar_btn = QPushButton("📡 Radar")
        self.radar_btn.setCheckable(True)
        self.radar_btn.clicked.connect(self.health_radar.setVisible)
        self.radar_btn.setParent(self)
        self.radar_btn.hide()  # NOT added to sidebar layout

        # ── Swarm Client ──────────────────────────────────────────────── #
        from zelyr.gui.swarm_client import SwarmClient
        self._swarm = SwarmClient(self)
        self._swarm.connected.connect(self.settings_drawer.on_swarm_connected)
        self._swarm.connected.connect(lambda: self._chat_display.add_bubble('assistant', 'Swarm Node connected — prompts will be routed remotely.'))
        self._swarm.disconnected.connect(self.settings_drawer.on_swarm_disconnected)
        self._swarm.disconnected.connect(lambda: self._chat_display.add_bubble('assistant', '🔌 Swarm Node disconnected — falling back to local engine.'))
        self._swarm.connection_error.connect(self.settings_drawer.on_swarm_error)
        self._swarm.connection_error.connect(lambda msg: self._chat_display.add_bubble('tool', f'⚠️ Swarm connection error: {msg}'))
        self._swarm.response_complete.connect(self._on_swarm_response)
        self.settings_drawer.connect_requested.connect(self._swarm.connect_to_node)
        self.settings_drawer.disconnect_requested.connect(self._swarm.disconnect_from_node)

        # ── Model selection ────────────────────────────────────────────── #
        self.settings_drawer.model_changed.connect(self._on_model_changed)

        self._refresh_sidebar()

        self.setCentralWidget(central_widget)

        self._input = self._chat_display.input_bar.input_edit
        self._chat_display.input_bar.message_ready.connect(self._on_send)
        self._chat_display.input_bar.mic_toggled.connect(self._on_mic_toggled)
        self._connect_bridge()
        self._init_audio()
        self._init_tray()
        QTimer.singleShot(0, self._init_hotkey)
        self._register_local_shortcuts()
        # (geometry test bubbles removed — watermark shows cleanly on startup)
        
        # Keep sidebar footer as the single clean "● Local Mode" indicator;
        # keep hidden attribute for any legacy caller referencing _startup_status.
        self._startup_status = QLabel("● Local Mode")
        self._startup_status.setObjectName("runtimeStatus")
        self._startup_status.hide()
        self.statusBar().hide()

        self._apply_theme()
        self._theme_manager.theme_changed.connect(self._apply_theme)
        self._refresh_sidebar()
        self._refresh_context_telemetry()
        self._refresh_pty_telemetry()
        self._refresh_routine_telemetry()
        self._refresh_mcp_telemetry()
        self._refresh_accel_telemetry()
        self.title_edit.deselect()
        self.title_edit.setCursorPosition(0)
        self.title_edit.clearFocus()

    def _init_autonomy_panel(self) -> None:
        """Create the collapsible Autonomy & Ops dock (workflows, goals, approvals)."""
        if getattr(self, "_autonomy_dock", None) is not None:
            return
        dock = QDockWidget("Autonomy & Ops", self)
        dock.setObjectName("autonomyDock")
        dock.setAllowedAreas(Qt.DockWidgetArea.LeftDockWidgetArea | Qt.DockWidgetArea.RightDockWidgetArea)
        dock.setMinimumWidth(260)
        container = QWidget()
        container.setMinimumWidth(240)
        outer = QVBoxLayout(container)
        outer.setContentsMargins(10, 10, 10, 10)
        outer.setSpacing(8)

        self.autonomy_briefing_label = QLabel("Loading workstation briefing...")
        self.autonomy_briefing_label.setWordWrap(True)
        self.autonomy_briefing_label.setObjectName("autonomyBriefingLabel")
        outer.addWidget(self.autonomy_briefing_label)

        refresh_btn = QPushButton("⟳ Refresh")
        refresh_btn.setObjectName("autonomyRefreshButton")
        refresh_btn.clicked.connect(lambda _checked=False: self.refresh_autonomy_panel())
        outer.addWidget(refresh_btn)

        self._autonomy_ops_host = QVBoxLayout()
        self._autonomy_ops_host.setContentsMargins(0, 0, 0, 0)
        self._autonomy_ops_host.setSpacing(6)
        outer.addLayout(self._autonomy_ops_host)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        inner = QWidget()
        sections = QVBoxLayout(inner)
        sections.setContentsMargins(0, 0, 0, 0)
        sections.setSpacing(10)

        sections.addWidget(QLabel("Saved workflows"))
        self.autonomy_workflows_layout = QVBoxLayout()
        sections.addLayout(self.autonomy_workflows_layout)
        sections.addWidget(QLabel("Active goals"))
        self.autonomy_goals_layout = QVBoxLayout()
        sections.addLayout(self.autonomy_goals_layout)
        sections.addWidget(QLabel("Pending approvals"))
        self.autonomy_approvals_layout = QVBoxLayout()
        sections.addLayout(self.autonomy_approvals_layout)
        sections.addStretch(1)
        scroll.setWidget(inner)
        outer.addWidget(scroll, 1)

        dock.setWidget(container)
        self.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, dock)
        dock.hide()
        self._autonomy_dock = dock
        self._autonomy_workflow_names = []
        self._autonomy_goal_ids = []
        self._autonomy_approval_ids = []
        self._autonomy_last_run = None
        self._autonomy_last_approval = None
        self._autonomy_last_goal = None

    @staticmethod
    def _clear_qt_layout(layout: Any) -> None:
        while layout is not None and layout.count():
            item = layout.takeAt(0)
            widget = item.widget() if item is not None else None
            if widget is not None:
                widget.deleteLater()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        def _clear_title_selection() -> None:
            te = getattr(self, "title_edit", None)
            if te is not None:
                te.deselect()
                te.setCursorPosition(0)
                te.clearFocus()
            chat = getattr(self, "_chat_display", None)
            if chat is not None and getattr(chat, "input_bar", None) is not None:
                chat.input_bar.input_area.setFocus()
        QTimer.singleShot(0, _clear_title_selection)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        w = self.width()
        prev_w = getattr(self, "_last_responsive_width", w)
        self._last_responsive_width = w
        dock = getattr(self, "_autonomy_dock", None)
        if w < 1100 and dock is not None and not dock.isHidden():
            dock.hide()
        sidebar = getattr(self, "sidebar", None)
        expand_btn = getattr(self, "sidebar_expand_btn", None)
        if sidebar is not None:
            # Only auto-collapse when crossing below 900px, not when user
            # explicitly opened the sidebar in a narrow window.
            if w < 900 and prev_w >= 900 and sidebar.isVisible() and not getattr(self, "_sidebar_user_opened", False):
                sidebar.hide()
                self._sidebar_auto_collapsed = True
            elif w >= 900 and getattr(self, "_sidebar_auto_collapsed", False):
                sidebar.show()
                sidebar.setFixedWidth(260)
                self._sidebar_auto_collapsed = False
                self._sidebar_user_opened = False
            if expand_btn is not None:
                expand_btn.setVisible(not sidebar.isVisible())

    def _toggle_autonomy_panel(self) -> None:
        dock = getattr(self, "_autonomy_dock", None)
        if dock is not None:
            if dock.isHidden():
                dock.show()
            else:
                dock.hide()

    def refresh_autonomy_panel(self) -> dict:
        """Reload briefing, workflows, goals, and approvals into the Autonomy dock."""
        from zelyr.engine.approvals import list_pending_approvals
        from zelyr.engine.briefing import build_workstation_briefing
        from zelyr.engine.goals import list_goals
        from zelyr.engine.workflows import WorkflowStore

        self._init_autonomy_panel()
        report = build_workstation_briefing()
        goals = report.get("goals") or {}
        approvals = report.get("approvals") or {}
        heartbeat = report.get("heartbeat") or {}
        git = report.get("git") or {}
        self.autonomy_briefing_label.setText(
            f"Goals: {goals.get('active', 0)} active · {goals.get('blocked', 0)} blocked\n"
            f"Approvals: {approvals.get('count', 0)} pending\n"
            f"Heartbeat: {heartbeat.get('status') if heartbeat.get('available') else 'not configured'}\n"
            f"Git: {('branch=' + str(git.get('branch'))) if git.get('is_repo') else 'not a repository'} "
            f"(dirty={git.get('dirty_files', 0)})"
        )

        store = WorkflowStore()
        workflow_names = store.names()
        self._autonomy_workflow_names = list(workflow_names)
        self._clear_qt_layout(self.autonomy_workflows_layout)
        for name in workflow_names:
            row = QWidget()
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(0, 0, 0, 0)
            row_layout.addWidget(QLabel(name), 1)
            run_btn = QPushButton("Run")
            run_btn.setObjectName(f"autonomyRun_{name}")
            run_btn.clicked.connect(lambda _checked=False, n=name: self.run_autonomy_workflow(n))
            row_layout.addWidget(run_btn)
            self.autonomy_workflows_layout.addWidget(row)
        if not workflow_names:
            self.autonomy_workflows_layout.addWidget(QLabel("(no saved workflows)"))

        active_goals = [g for g in list_goals() if str(g.get("status")) in ("active", "blocked", "paused")]
        self._autonomy_goal_ids = [str(g.get("id")) for g in active_goals]
        self._clear_qt_layout(self.autonomy_goals_layout)
        for goal in active_goals:
            row = QWidget()
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(0, 0, 0, 0)
            row_layout.addWidget(QLabel(f"{goal.get('title')} [{goal.get('status')}]"), 1)
            step_btn = QPushButton("Step")
            step_btn.setObjectName(f"autonomyStep_{goal.get('id')}")
            step_btn.clicked.connect(
                lambda _checked=False, gid=str(goal.get("id")): self.step_autonomy_goal(gid)
            )
            row_layout.addWidget(step_btn)
            self.autonomy_goals_layout.addWidget(row)
        if not active_goals:
            self.autonomy_goals_layout.addWidget(QLabel("(no active goals)"))

        pending = list_pending_approvals()
        self._autonomy_approval_ids = [str(t.get("id")) for t in pending]
        self._clear_qt_layout(self.autonomy_approvals_layout)
        for ticket in pending:
            row = QWidget()
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(0, 0, 0, 0)
            row_layout.addWidget(
                QLabel(f"{ticket.get('id')} {ticket.get('tool')}"), 1
            )
            approve_btn = QPushButton("Approve")
            approve_btn.setObjectName(f"autonomyApprove_{ticket.get('id')}")
            approve_btn.clicked.connect(
                lambda _checked=False, aid=str(ticket.get("id")): self.approve_autonomy_ticket(aid)
            )
            deny_btn = QPushButton("Deny")
            deny_btn.setObjectName(f"autonomyDeny_{ticket.get('id')}")
            deny_btn.clicked.connect(
                lambda _checked=False, aid=str(ticket.get("id")): self.deny_autonomy_ticket(aid)
            )
            row_layout.addWidget(approve_btn)
            row_layout.addWidget(deny_btn)
            self.autonomy_approvals_layout.addWidget(row)
        if not pending:
            self.autonomy_approvals_layout.addWidget(QLabel("(no pending approvals)"))
        return report

    def _execute_autonomy_workflow(self, name: str) -> dict:
        import asyncio

        from zelyr.engine.workflows import run_workflow

        try:
            result = asyncio.run(run_workflow(name))
        except Exception as exc:
            result = {"ok": False, "status": "error", "error": str(exc)}
        self._autonomy_last_run = result
        return result

    def run_autonomy_workflow(self, name: str) -> None:
        import threading

        def _worker() -> None:
            self._execute_autonomy_workflow(name)
            QTimer.singleShot(0, self.refresh_autonomy_panel)

        threading.Thread(target=_worker, daemon=True).start()

    def approve_autonomy_ticket(self, approval_id: str) -> dict:
        from zelyr.engine.approvals import resolve_approval

        result = resolve_approval(approval_id, approved=True)
        self._autonomy_last_approval = result
        self.refresh_autonomy_panel()
        return result

    def deny_autonomy_ticket(self, approval_id: str) -> dict:
        from zelyr.engine.approvals import resolve_approval

        result = resolve_approval(approval_id, approved=False)
        self._autonomy_last_approval = result
        self.refresh_autonomy_panel()
        return result

    def step_autonomy_goal(self, goal_id: str) -> dict:
        from zelyr.engine.goals import advance_goal

        result = advance_goal(goal_id)
        self._autonomy_last_goal = result
        self.refresh_autonomy_panel()
        return result

    def _build_workspace_bar(self) -> QFrame:
        bar = QFrame()
        bar.setObjectName("workspaceBar")
        bar.setFixedHeight(44)
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(16, 0, 16, 0)
        layout.setSpacing(6)

        icons_dir = Path(__file__).resolve().parent / "assets" / "icons"
        self.sidebar_expand_btn = QPushButton()
        self.sidebar_expand_btn.setObjectName("sidebarCollapseBtn")
        self.sidebar_expand_btn.setIcon(QIcon(str(icons_dir / "sidebar-open.svg")))
        self.sidebar_expand_btn.setIconSize(QSize(16, 16))
        self.sidebar_expand_btn.setFixedSize(30, 30)
        self.sidebar_expand_btn.setToolTip("Show sidebar")
        self.sidebar_expand_btn.clicked.connect(lambda: self._toggle_sidebar(animate=True))
        self.sidebar_expand_btn.hide()
        layout.addWidget(self.sidebar_expand_btn)

        self.title_edit = QLineEdit()
        self.title_edit.setObjectName("conversationTitleEdit")
        self.title_edit.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.title_edit.setMinimumWidth(120)
        self.title_edit.setMaximumWidth(210)
        self.title_edit.editingFinished.connect(self._rename_active_from_title)
        layout.addWidget(self.title_edit)

        layout.addStretch(1)

        cfg = get_config()
        self.preset_selector = QComboBox()
        self.preset_selector.setObjectName("presetSelector")
        self.preset_selector.setMinimumWidth(115)
        self.preset_selector.setToolTip("Switch model and context window preset")
        self._populate_preset_selector(cfg)
        self.preset_selector.currentIndexChanged.connect(self._on_preset_selected)
        layout.addWidget(self.preset_selector)

        self.model_combo = QComboBox()
        self.model_combo.setObjectName("workspaceModelCombo")
        self.model_combo.setMinimumWidth(160)
        model_names = [cfg.ollama_model] + [m for m in getattr(cfg, "model_usage_counts", {}) if m != cfg.ollama_model]
        for name in dict.fromkeys(model_names):
            if name:
                self.model_combo.addItem(str(name))
        self.model_combo.setCurrentText(str(cfg.ollama_model))
        self.model_combo.currentTextChanged.connect(self._on_model_changed)
        layout.addWidget(self.model_combo)

        self.context_combo = QComboBox()
        self.context_combo.setObjectName("workspaceContextCombo")
        self.context_combo.addItems(["32k", "64k", "128k"])
        current_ctx = getattr(cfg, "ollama_num_ctx", 32768) or 32768
        self.context_combo.setCurrentText("32k" if current_ctx <= 32768 else "64k" if current_ctx <= 65536 else "128k")
        self.context_combo.currentTextChanged.connect(self._on_context_changed)
        layout.addWidget(self.context_combo)

        self.endpoint_badge = QLabel("")
        self.endpoint_badge.setObjectName("endpointBadge")
        layout.addWidget(self.endpoint_badge)

        self.context_telemetry_label = QPushButton("context: …")
        self.context_telemetry_label.setObjectName("contextTelemetryLabel")
        self.context_telemetry_label.setFlat(True)
        self.context_telemetry_label.setCursor(Qt.CursorShape.PointingHandCursor)
        self.context_telemetry_label.setToolTip(
            "Active preset, context window usage, and KV-cache state — click to open Recall"
        )
        self.context_telemetry_label.clicked.connect(
            lambda _checked=False: self._open_recall_drawer_tab()
        )
        layout.addWidget(self.context_telemetry_label)

        self.pty_telemetry_label = QPushButton("PTY: 0")
        self.pty_telemetry_label.setObjectName("ptyTelemetryLabel")
        self.pty_telemetry_label.setFlat(True)
        self.pty_telemetry_label.setCursor(Qt.CursorShape.PointingHandCursor)
        self.pty_telemetry_label.setToolTip("Active PTY sessions — click to open Terminals (PTY)")
        self.pty_telemetry_label.clicked.connect(lambda _checked=False: self._open_pty_drawer_tab())
        layout.addWidget(self.pty_telemetry_label)

        self.routine_telemetry_label = QPushButton("Routines: 0")
        self.routine_telemetry_label.setObjectName("routineTelemetryLabel")
        self.routine_telemetry_label.setFlat(True)
        self.routine_telemetry_label.setCursor(Qt.CursorShape.PointingHandCursor)
        self.routine_telemetry_label.setToolTip("Scheduled SKILL.md routines — click to open Routines")
        self.routine_telemetry_label.clicked.connect(lambda _checked=False: self._open_routine_drawer_tab())
        layout.addWidget(self.routine_telemetry_label)

        self.mcp_telemetry_label = QPushButton("MCP: 0")
        self.mcp_telemetry_label.setObjectName("mcpTelemetryLabel")
        self.mcp_telemetry_label.setFlat(True)
        self.mcp_telemetry_label.setCursor(Qt.CursorShape.PointingHandCursor)
        self.mcp_telemetry_label.setToolTip("Configured MCP servers — click to open MCP Servers")
        self.mcp_telemetry_label.clicked.connect(lambda _checked=False: self._open_mcp_drawer_tab())
        layout.addWidget(self.mcp_telemetry_label)

        self.accel_telemetry_label = QPushButton("Rust: off")
        self.accel_telemetry_label.setObjectName("accelTelemetryLabel")
        self.accel_telemetry_label.setFlat(True)
        self.accel_telemetry_label.setCursor(Qt.CursorShape.PointingHandCursor)
        self.accel_telemetry_label.setToolTip("Native Rust acceleration & software rendering status — click to refresh")
        self.accel_telemetry_label.clicked.connect(lambda _checked=False: self._run_palette_doctor_refresh())
        layout.addWidget(self.accel_telemetry_label)

        self.autonomy_toggle_btn = QPushButton("Autonomy")
        self.autonomy_toggle_btn.setObjectName("autonomyToggleButton")
        self.autonomy_toggle_btn.setFlat(True)
        self.autonomy_toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.autonomy_toggle_btn.setToolTip("Toggle the Autonomy & Ops panel")
        self.autonomy_toggle_btn.clicked.connect(lambda _checked=False: self._toggle_autonomy_panel())
        layout.addWidget(self.autonomy_toggle_btn)

        policy_frame = QFrame()
        policy_frame.setObjectName("policySwitcher")
        policy_layout = QHBoxLayout(policy_frame)
        policy_layout.setContentsMargins(3, 3, 3, 3)
        policy_layout.setSpacing(2)
        self.policy_group = QButtonGroup(self)
        self.policy_group.setExclusive(True)
        current_policy = str(getattr(cfg, "execution_policy_mode", "conservative") or "conservative").lower()
        for label, value in (("Conservative", "conservative"), ("Balanced", "balanced"), ("Autopilot", "autopilot")):
            btn = QPushButton(label)
            btn.setObjectName("policySegmentBtn")
            btn.setCheckable(True)
            btn.setProperty("mode", value)
            btn.setChecked(value == current_policy)
            btn.clicked.connect(lambda _checked, v=value: self._set_policy_mode(v))
            self.policy_group.addButton(btn)
            policy_layout.addWidget(btn)
        layout.addWidget(policy_frame)

        self.thinking_toggle = QPushButton()
        self.thinking_toggle.setObjectName("thinkingToggleBtn")
        self.thinking_toggle.setCheckable(True)
        self.thinking_toggle.setChecked(bool(getattr(cfg, "show_thinking", True)))
        self.thinking_toggle.clicked.connect(self._on_thinking_toggled)
        self._refresh_thinking_toggle()
        layout.addWidget(self.thinking_toggle)

        # Keep secondary telemetry pills and policy switcher inside Autonomy dock
        # so the top bar stays calm and uncluttered at every window size.
        ops_host = getattr(self, "_autonomy_ops_host", None)
        if ops_host is not None:
            for secondary in (
                self.preset_selector,
                self.endpoint_badge,
                policy_frame,
                self.context_telemetry_label,
                self.pty_telemetry_label,
                self.routine_telemetry_label,
                self.mcp_telemetry_label,
                self.accel_telemetry_label,
            ):
                ops_host.addWidget(secondary)

        self._skills_memory_drawer = SkillsMemoryDrawer(self)
        self._skills_memory_drawer.pty_sessions_changed.connect(self._refresh_pty_telemetry)
        self._skills_memory_drawer.routines_changed.connect(self._refresh_routine_telemetry)
        self._skills_memory_drawer.mcp_servers_changed.connect(self._refresh_mcp_telemetry)
        self._skills_memory_drawer.context_changed.connect(self._refresh_context_telemetry)
        self._skills_memory_drawer.hide()
        self._skills_memory_drawer.setParent(self)
        self._refresh_endpoint_badge()
        return bar

    def _populate_preset_selector(self, cfg: Any = None) -> None:
        """Populate `presetSelector` with available model presets cleanly."""
        combo = getattr(self, "preset_selector", None)
        if combo is None:
            return
        if cfg is None:
            cfg = get_config()
        presets = dict(getattr(cfg, "model_presets", {}) or {})
        active = str(getattr(cfg, "active_preset", "") or "").strip()
        names = sorted(str(k) for k in presets.keys())

        combo.blockSignals(True)
        combo.clear()
        if not active or active not in names:
            combo.addItem("custom", "")
        for pname in names:
            combo.addItem(pname, pname)
        if active and active in names:
            idx = combo.findData(active)
            if idx >= 0:
                combo.setCurrentIndex(idx)
        else:
            combo.setCurrentIndex(0)
        combo.blockSignals(False)

    @Slot(int)
    def _on_preset_selected(self, index: int) -> None:
        """Apply and atomically persist (`0o600`) the chosen preset in `presetSelector`."""
        combo = getattr(self, "preset_selector", None)
        if combo is None or index < 0:
            return
        preset_name = str(combo.itemData(index) or "").strip()
        if not preset_name:
            return
        try:
            from pathlib import Path
            from zelyr.config import get_config_dir
            from zelyr.tools.mcp_client import _load_raw_config_json, _write_raw_config_json

            cfg = get_config()
            applied = cfg.apply_model_preset(preset_name, persist=False)

            drawer = getattr(self, "_skills_memory_drawer", None)
            cfg_dir = getattr(drawer, "config_dir", None) or get_config_dir()
            cfg_path = Path(cfg_dir).expanduser() / "config.json"
            raw_data = _load_raw_config_json(cfg_path) if cfg_path.is_file() else {}
            raw_data["active_preset"] = cfg.active_preset
            raw_data["provider"] = cfg.provider
            raw_data["ollama_model"] = cfg.ollama_model
            raw_data["ollama_base_url"] = cfg.ollama_base_url
            raw_data["ollama_num_ctx"] = cfg.ollama_num_ctx
            _write_raw_config_json(cfg_path, raw_data)

            self._populate_preset_selector(cfg)
            if hasattr(self, "model_combo"):
                self.model_combo.blockSignals(True)
                if self.model_combo.findText(applied["model"]) < 0:
                    self.model_combo.addItem(applied["model"])
                self.model_combo.setCurrentText(applied["model"])
                self.model_combo.blockSignals(False)
            if hasattr(self, "context_combo"):
                ctx_val = int(applied["ollama_num_ctx"])
                ctx_lbl = "32k" if ctx_val <= 32768 else "64k" if ctx_val <= 65536 else "128k"
                self.context_combo.blockSignals(True)
                self.context_combo.setCurrentText(ctx_lbl)
                self.context_combo.blockSignals(False)
            if self._bridge and hasattr(self._bridge, "_engine"):
                llm = getattr(self._bridge._engine, "ollama", None)
                if llm and hasattr(llm, "config"):
                    llm.config.model = applied["model"]
                    llm.config.num_ctx = int(applied["ollama_num_ctx"])
            self._refresh_endpoint_badge()
            self._refresh_context_telemetry()
        except Exception as exc:
            logger.warning(f"Could not apply preset '{preset_name}': {exc}")

    def _refresh_endpoint_badge(self) -> None:
        if not hasattr(self, "endpoint_badge"):
            return
        cfg = get_config()
        url = cfg.get_effective_ollama_base_url().rstrip("/")
        if "127.0.0.1:11434" in url or "localhost:11434" in url:
            self.endpoint_badge.setText("")
            return
        self.endpoint_badge.setText(f"@ {url.replace('http://', '').replace('https://', '')}")

    def _refresh_context_telemetry(self) -> None:
        """Update the workspace header pill with context/KV-cache telemetry."""
        label = getattr(self, "context_telemetry_label", None)
        if label is None:
            return
        try:
            from zelyr.engine.skills_and_memory import build_context_snapshot

            drawer = getattr(self, "_skills_memory_drawer", None)
            cfg_dir = getattr(drawer, "config_dir", None)
            snapshot = build_context_snapshot(config=get_config(), config_dir=cfg_dir)
            ctx = snapshot["context"]
            kv = snapshot["kv_cache"]
            preset = snapshot["active_preset"] or "custom"
            state = "warm" if kv["cache_warm"] else "cold"
            label.setText(
                f"{preset} · {ctx['total_estimated_tokens']:,}/{snapshot['num_ctx']:,} tok "
                f"({ctx['pct_context_used']:.0f}%) · KV: {state}"
            )
            label.setToolTip(
                f"model={snapshot['model']} endpoint={snapshot['ollama_base_url']}\n"
                f"MEMORY.md={snapshot['memory']['used_chars']}/{snapshot['memory']['max_chars']} chars\n"
                f"skills={snapshot['skills']['count']} · mcp={snapshot['mcp_servers']['count']}"
            )
            label.setProperty("kv", state)
            label.style().unpolish(label)
            label.style().polish(label)
        except Exception:
            label.setText("context: unavailable")

    def _refresh_pty_telemetry(self) -> None:
        """Update the workspace header pill with active PTY session count & aliases."""
        pill = getattr(self, "pty_telemetry_label", None)
        if pill is None:
            return
        try:
            from zelyr.engine.pty_sessions import get_default_pty_manager

            drawer = getattr(self, "_skills_memory_drawer", None)
            mgr = getattr(drawer, "_pty_manager", None) or get_default_pty_manager()
            sessions = mgr.list_sessions()
            alive_sessions = [s for s in sessions if s.get("alive")]
            count = len(alive_sessions)
            if count > 0:
                aliases = [
                    str(s.get("name") or "").strip()
                    for s in alive_sessions
                    if str(s.get("name") or "").strip()
                ]
                if aliases:
                    preview = ", ".join(aliases[:2]) + ("…" if len(aliases) > 2 else "")
                    pill.setText(f"PTY: {count} active [{preview}]")
                else:
                    pill.setText(f"PTY: {count} active")
                tip_lines = []
                for sess in alive_sessions[:6]:
                    sid = str(sess.get("session_id") or "")
                    alias = str(sess.get("name") or "").strip()
                    tag = f"{sid} [{alias}]" if alias else sid
                    tip_lines.append(f"{tag} · {sess.get('command', '')}")
                pill.setToolTip("\n".join(tip_lines) + "\nClick to open Terminals (PTY)")
            else:
                pill.setText("PTY: 0")
                pill.setToolTip("No active PTY sessions — click to open Terminals (PTY)")
            pill.setProperty("active", "true" if count > 0 else "false")
            pill.style().unpolish(pill)
            pill.style().polish(pill)
        except Exception:
            pill.setText("PTY: unavailable")

    def _refresh_routine_telemetry(self) -> None:
        """Update the workspace header pill with enabled routines and recent failure alerts."""
        pill = getattr(self, "routine_telemetry_label", None)
        if pill is None:
            return
        try:
            from zelyr.engine.skills_and_memory import SkillRoutineStore, read_routine_history

            drawer = getattr(self, "_skills_memory_drawer", None)
            cfg_dir = getattr(drawer, "config_dir", None)
            routines = SkillRoutineStore(config_dir=cfg_dir).list_routines(include_disabled=True)
            history = read_routine_history(config_dir=cfg_dir, limit=25)
            total = len(routines)
            enabled = sum(1 for r in routines if bool(getattr(r, "enabled", False)))
            recent_failures = sum(
                1
                for entry in history
                if str(entry.get("status") or "").strip().lower() in {"blocked", "error", "failed"}
            )
            if total == 0 and recent_failures == 0:
                pill.setText("Routines: 0")
            elif recent_failures > 0:
                pill.setText(f"Routines: {enabled} active ({recent_failures} alert)")
            else:
                pill.setText(f"Routines: {enabled} active")
            pill.setToolTip(
                f"{enabled}/{total} routine(s) enabled · {recent_failures} recent failure(s)\n"
                "Click to open Routines"
            )
            pill.setProperty("alert", "true" if recent_failures > 0 else "false")
            pill.style().unpolish(pill)
            pill.style().polish(pill)
        except Exception:
            pill.setText("Routines: unavailable")

    def _refresh_mcp_telemetry(self) -> None:
        """Update the workspace header pill with configured MCP server count & names."""
        pill = getattr(self, "mcp_telemetry_label", None)
        if pill is None:
            return
        try:
            from zelyr.engine.skills_and_memory import collect_subsystem_telemetry

            drawer = getattr(self, "_skills_memory_drawer", None)
            cfg_dir = getattr(drawer, "config_dir", None)
            mcp_info = collect_subsystem_telemetry(config_dir=cfg_dir).get("mcp_servers") or {}
            count = int(mcp_info.get("configured", 0) or 0)
            names = [str(n) for n in (mcp_info.get("names") or []) if str(n).strip()]
            if count == 0:
                pill.setText("MCP: 0")
                pill.setToolTip("No MCP servers configured — click to open MCP Servers")
            else:
                suffix = "server" if count == 1 else "servers"
                pill.setText(f"MCP: {count} {suffix}")
                pill.setToolTip(
                    f"Configured MCP servers: {', '.join(names[:8])}\nClick to open MCP Servers"
                )
            pill.setProperty("configured", "true" if count > 0 else "false")
            pill.style().unpolish(pill)
            pill.style().polish(pill)
        except Exception:
            pill.setText("MCP: unavailable")

    def _refresh_accel_telemetry(self) -> None:
        """Update the workspace header pill with Rust acceleration and 0-VRAM mode state."""
        pill = getattr(self, "accel_telemetry_label", None)
        if pill is None:
            return
        try:
            from zelyr.engine.skills_and_memory import collect_subsystem_telemetry

            drawer = getattr(self, "_skills_memory_drawer", None)
            cfg_dir = getattr(drawer, "config_dir", None)
            rust_info = collect_subsystem_telemetry(config_dir=cfg_dir).get("rust_accel") or {}
            py_ext = bool(rust_info.get("py_extension", False))
            fast_cli = bool(rust_info.get("fast_cli", False))
            low_vram = os.environ.get("ZELYR_GUI_LOW_VRAM") == "1"
            accelerated = py_ext or fast_cli
            base = "Rust: on" if accelerated else "Rust: off"
            label = f"{base} · 0-VRAM" if low_vram else base
            pill.setText(label)
            pill.setToolTip(
                f"Rust PyO3 extension: {'on' if py_ext else 'off'}\n"
                f"Rust fast CLI: {'on' if fast_cli else 'off'}\n"
                f"Low-VRAM software UI: {'on (0 MB GPU VRAM)' if low_vram else 'off'}\n"
                "Click to refresh telemetry"
            )
            pill.setProperty("accelerated", "true" if accelerated else "false")
            pill.setProperty("low_vram", "true" if low_vram else "false")
            pill.style().unpolish(pill)
            pill.style().polish(pill)
        except Exception:
            pill.setText("Rust: unavailable")

    def _refresh_thinking_toggle(self) -> None:
        enabled = self.thinking_toggle.isChecked()
        self.thinking_toggle.setText("Thinking: On" if enabled else "Thinking: Off")
        self.thinking_toggle.setProperty("active", "true" if enabled else "false")
        self.thinking_toggle.style().unpolish(self.thinking_toggle)
        self.thinking_toggle.style().polish(self.thinking_toggle)

    def _on_thinking_toggled(self) -> None:
        cfg = get_config()
        cfg.show_thinking = self.thinking_toggle.isChecked()
        try:
            cfg.save()
        except Exception:
            pass
        self._refresh_thinking_toggle()

    def _set_policy_mode(self, mode: str) -> None:
        cfg = get_config()
        cfg.execution_policy_mode = mode
        if mode == "autopilot":
            cfg.auth_mode = AuthMode.AUTOPILOT
        elif mode == "conservative":
            cfg.auth_mode = AuthMode.STRICT
        else:
            cfg.auth_mode = AuthMode.BASIC
        try:
            cfg.save()
        except Exception:
            pass
        if self._bridge and hasattr(self._bridge, "set_auth_mode"):
            try:
                self._bridge.set_auth_mode(mode)
            except Exception:
                pass

    def _on_context_changed(self, text: str) -> None:
        sizes = {"32k": 32768, "64k": 65536, "128k": 131072}
        cfg = get_config()
        cfg.ollama_num_ctx = sizes.get(text, 32768)
        try:
            cfg.save()
        except Exception:
            pass

    def _toggle_sidebar(self, animate: bool = False) -> None:
        from zelyr.gui.widgets.animations import SIDEBAR_MS, animate_property, animations_enabled

        expanding = (not self.sidebar.isVisible()) or self.sidebar.width() == 0
        target = 260 if expanding else 0
        expand_btn = getattr(self, "sidebar_expand_btn", None)
        self._sidebar_user_opened = expanding
        self._sidebar_auto_collapsed = not expanding

        if not animate or not animations_enabled():
            self.sidebar.setVisible(expanding)
            if expanding:
                self.sidebar.setFixedWidth(target)
                self.sidebar.raise_()
            else:
                self.sidebar.setFixedWidth(0)
            if expand_btn is not None:
                expand_btn.setVisible(not expanding)
            return

        if expanding:
            self.sidebar.setMinimumWidth(0)
            self.sidebar.setMaximumWidth(0)
            self.sidebar.show()
            self.sidebar.raise_()
            if expand_btn is not None:
                expand_btn.hide()

        start = self.sidebar.width() if self.sidebar.isVisible() else 0

        def _finish() -> None:
            self.sidebar.setVisible(expanding)
            self.sidebar.setFixedWidth(target)
            if expand_btn is not None:
                expand_btn.setVisible(not expanding)

        self.sidebar.setMinimumWidth(0)
        animate_property(self.sidebar, "maximumWidth", start, target, duration_ms=SIDEBAR_MS, on_finished=_finish)

    def _ensure_skills_memory_drawer(self) -> SkillsMemoryDrawer:
        drawer = getattr(self, "_skills_memory_drawer", None)
        if drawer is None:
            drawer = SkillsMemoryDrawer(self)
            drawer.pty_sessions_changed.connect(self._refresh_pty_telemetry)
            drawer.routines_changed.connect(self._refresh_routine_telemetry)
            drawer.mcp_servers_changed.connect(self._refresh_mcp_telemetry)
            drawer.context_changed.connect(self._refresh_context_telemetry)
            self._skills_memory_drawer = drawer
        return drawer

    def _show_skills_memory(self) -> None:
        drawer = self._ensure_skills_memory_drawer()
        if drawer.maximumWidth() <= 0:
            self._chat_display.layout().addWidget(drawer)
            drawer.show()
            drawer.open_drawer()
        else:
            drawer.close_drawer()

    def _open_drawer_tab(self, tab_title: str) -> SkillsMemoryDrawer:
        """Show the Skills & Memory drawer and switch to `tab_title`."""
        drawer = self._ensure_skills_memory_drawer()
        if drawer.maximumWidth() <= 0:
            self._chat_display.layout().addWidget(drawer)
            drawer.show()
        drawer.select_tab(tab_title)
        drawer.open_drawer()
        return drawer

    def _open_recall_drawer_tab(self) -> None:
        self._open_drawer_tab("Recall")
        self._refresh_context_telemetry()

    def _open_pty_drawer_tab(self) -> None:
        self._open_drawer_tab("Terminals (PTY)")

    def _open_routine_drawer_tab(self) -> None:
        self._open_drawer_tab("Routines")
        self._refresh_routine_telemetry()

    def _open_mcp_drawer_tab(self) -> None:
        self._open_drawer_tab("MCP Servers")
        self._refresh_mcp_telemetry()

    def _rename_active_from_title(self) -> None:
        title = self.title_edit.text().strip()
        if title and getattr(self, "_current_session_id", None):
            self._session_mgr.rename_session(self._current_session_id, title)
            self._refresh_sidebar()

    def _on_session_selected(self, session_id: str) -> None:
        if not session_id or session_id == getattr(self, "_current_session_id", None):
            return
        self._current_session_id = session_id
        self._load_session(session_id)

    def _load_session(self, session_id: str) -> None:
        record = self._session_mgr.get_session(session_id) or {}
        self.title_edit.setText(str(record.get("title") or "New Conversation"))
        self._chat_display.clear_messages()
        messages = self._session_mgr.get_messages(session_id) or []
        for message in messages:
            role = message.get("role", "user")
            content = message.get("content", "")
            if role in {"user", "assistant", "system", "tool"}:
                self._chat_display.add_bubble(role, content)
        self.sidebar.set_active_session(session_id)

    def _rename_session(self, session_id: str, title: str) -> None:
        self._session_mgr.rename_session(session_id, title)
        if session_id == self._current_session_id:
            self.title_edit.setText(title)
        self._refresh_sidebar()

    def _delete_session(self, session_id: str) -> None:
        self._session_mgr.delete_session(session_id)
        if session_id == self._current_session_id:
            self._on_new_chat()
        else:
            self._refresh_sidebar()

    def _on_starter_prompt(self, prompt: str) -> None:
        self._input.setPlainText(prompt)
        self._on_send()

    def _stop_generation(self) -> None:
        self._chat_display.cancel_active_worker()
        if self._streaming_bubble is not None:
            self._streaming_bubble.set_text("│ stopped")
            self._streaming_bubble = None
        self._streaming_text = ""
        self._chat_display.set_streaming(False)

    def _on_policy_decision(self, decision: str) -> None:
        self._last_policy_decision = decision
        if decision == "deny":
            self._chat_display.add_bubble("tool", "Policy action denied.")
        else:
            label = "Allow for session" if decision == "allow_session" else "Allow once"
            self._chat_display.add_bubble("tool", f"Policy approved: {label}.")

    def _apply_theme(self):
        t = self._theme_manager.theme

    def _show_settings(self):
        dialog = SettingsDialog(self)
        if dialog.exec():
            if self._bridge and hasattr(self._bridge, 'send_config_updated'):
                self._bridge.send_config_updated()
            self._refresh_context_telemetry()

    def _show_hub(self):
        dialog = ZelyrHubDialog(self)
        dialog.tool_installed.connect(self._on_tool_installed)
        dialog.exec()

    def _on_tool_installed(self, tool_id: str):
        if self._bridge and hasattr(self._bridge, 'send_reload_plugins'):
            self._bridge.send_reload_plugins()
        self._chat_display.add_bubble('system', f'✅ Tool "{tool_id}" installed and dynamically hot-reloaded.')

    def _on_attach_file(self):
        file_name, _ = QFileDialog.getOpenFileName(
            self, "Attach File", "", "Text Files (*.txt *.py *.md *.json *.csv);;All Files (*)"
        )
        if file_name:
            try:
                with open(file_name, "r", encoding="utf-8") as f:
                    file_content = f.read()
                current_text = self._chat_display.input_bar.input_area.toPlainText()
                new_text = f"{current_text}\n\n--- FILE: {file_name} ---\n{file_content}\n"
                self._chat_display.input_bar.input_area.setPlainText(new_text)
            except Exception as e:
                logger.error("Failed to read file: %s", e)

    def _refresh_sidebar(self) -> None:
        sessions = self._session_mgr.list_sessions(limit=100)
        self.sidebar.populate_sessions(sessions, getattr(self, "_current_session_id", ""))
        if getattr(self, "_current_session_id", None):
            record = self._session_mgr.get_session(self._current_session_id) or {}
            title = str(record.get("title") or "New Conversation")
            if hasattr(self, "title_edit"):
                self.title_edit.setText(title)

    def _on_new_project_requested(self) -> None:
        try:
            dialog = ProjectDialog(self)
            dialog.project_created.connect(self._create_project)
            dialog.exec()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Project creation stub — dialog failed: %s", exc)

    def _create_project(self, title: str, context: str, files: list) -> None:
        self._project_manager.create_project(title=title, context_text=context, attached_files=files)
        self._refresh_sidebar()

    def _on_conversation_selected(self, project_id: str, chat_id: str) -> None:
        if chat_id:
            self._on_session_selected(chat_id)

    def _on_new_chat(self) -> None:
        self._current_session_id = self._session_mgr.create_session(
            title="New Conversation",
            model_name=getattr(get_config(), "ollama_model", ""),
        )
        self._current_chat_id = None
        self._chat_display.clear_messages()
        self.title_edit.setText("New Conversation")
        self.sidebar.set_active_session(self._current_session_id)
        self._refresh_sidebar()

    def _on_mode_changed(self, mode: str) -> None:
        if self._bridge and hasattr(self._bridge, 'set_auth_mode'):
            self._bridge.set_auth_mode(mode)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if hasattr(self, '_temporal_service'):
            self._temporal_service.start()
        else:
            try:
                from zelyr.services.scheduler import TemporalService
                self._temporal_service = TemporalService()
                self._temporal_service.start()
            except Exception:
                pass
        if hasattr(self, '_sys_watchdog'):
            self._sys_watchdog.start()
        else:
            try:
                from zelyr.services.sys_watchdog import SystemHealthWatchdog
                self._sys_watchdog = SystemHealthWatchdog()
                self._sys_watchdog.start()
            except Exception:
                pass

    def closeEvent(self, event) -> None:
        """Handle window close."""
        if event.spontaneous():
            event.ignore()
            self.hide()
            logger.info('Window hidden to system tray.')
        else:
            super().closeEvent(event)

    def force_quit(self) -> None:
        """Actually shut down the application."""
        if hasattr(self, '_swarm'):
            self._swarm.shutdown()
        if hasattr(self, '_temporal_service'):
            self._temporal_service.stop()
        if hasattr(self, '_sys_watchdog'):
            self._sys_watchdog.stop()
        if hasattr(self, '_wake_daemon') and self._wake_daemon:
            self._wake_daemon.stop()
        if hasattr(self, '_hotkey_service'):
            self._hotkey_service.stop()
        logger.info('Zelyr shutting down gracefully.')
        QApplication.quit()

    def _init_audio(self) -> None:
        """Initialize the AudioManager facade (TTS + STT) in a background thread.

        AudioManager may trigger WhisperModel loading which takes several
        seconds.  Running it on a daemon thread lets the UI paint and respond
        immediately while the model loads silently in the background.
        """
        import threading

        def _load():
            try:
                import socket
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                    s.settimeout(0.5)
                    if s.connect_ex(('127.0.0.1', 8000)) == 0:
                        logger.info("Daemon is running (port 8000 open). Skipping GUI local audio engine to prevent lock contention.")
                        self._audio = None
                        return
                        
                from zelyr.core.audio import AudioManager
                self._audio = AudioManager.instance()
                logger.info('AudioManager initialized (background thread)')
            except Exception as exc:
                self._audio = None
                logger.warning('AudioManager init failed (expected if daemon owns lock): %s', exc)

        threading.Thread(target=_load, daemon=True).start()

    def _init_tray(self) -> None:
        self.tray_icon = QSystemTrayIcon(self)
        icon = self.style().standardIcon(self.style().StandardPixmap.SP_ComputerIcon)
        self.tray_icon.setIcon(icon)
        tray_menu = QMenu()
        toggle_action = QAction('Show/Hide Zelyr', self)
        toggle_action.triggered.connect(lambda: self.hide() if self.isVisible() else self.show())
        tray_menu.addAction(toggle_action)
        settings_action = QAction('Settings', self)
        settings_action.triggered.connect(lambda: None)
        tray_menu.addAction(settings_action)
        quit_action = QAction('Quit Zelyr', self)
        quit_action.triggered.connect(self.force_quit)
        tray_menu.addAction(quit_action)
        self.tray_icon.setContextMenu(tray_menu)
        self.tray_icon.show()

    def _init_hotkey(self) -> None:
        try:
            from zelyr.services.hotkey_service import GlobalHotkeyService
            self._hotkey_service = GlobalHotkeyService()
            self._hotkey_service.signaler.toggle_requested.connect(
                lambda: self.hide() if self.isVisible() else self.show()
            )
            self._hotkey_service.signaler.context_summoned.connect(self._on_context_summoned)
            self._hotkey_service.signaler.vision_summoned.connect(self._on_vision_summoned)
            # New registry-driven global signals
            self._hotkey_service.signaler.start_audio.connect(self._on_global_start_audio)
            self._hotkey_service.signaler.capture_screen.connect(self._on_vision_summoned)
            self._hotkey_service.start()
        except ImportError:
            logger.error('pynput not found. Global hotkey disabled.')

    def _register_local_shortcuts(self) -> None:
        """Create QShortcut bindings for every non-global entry in SHORTCUTS plus Ctrl+K palette."""
        actions = {
            "new_chat":       lambda: self._on_new_chat(),
            "new_project":    lambda: self._on_new_project_requested(),
            "toggle_sidebar": lambda: self._toggle_sidebar(),
            "clear_chat":     lambda: self._on_clear_chat(),
            "open_settings":  lambda: self.settings_drawer.toggle(),
            "prev_chat":      lambda: self._on_prev_chat(),
            "next_chat":      lambda: self._on_next_chat(),
            # search_history: no UI hook yet — skipped gracefully
        }
        for action_id, spec in SHORTCUTS.items():
            if spec.get("global"):
                continue
            key = spec.get("default")
            if not key or str(key).lower() == "ctrl+k":
                continue
            handler = actions.get(action_id)
            if handler is None:
                continue
            sc = QShortcut(QKeySequence(key), self)
            sc.activated.connect(handler)
            print(f"[GUI] Registered local shortcut: {action_id} -> {key}")

        self._command_palette_shortcut = QShortcut(QKeySequence("Ctrl+K"), self)
        self._command_palette_shortcut.activated.connect(self.open_command_palette)

    def _run_palette_doctor_refresh(self) -> None:
        """Refresh all header subsystem telemetry pills and report in the status bar."""
        self._refresh_context_telemetry()
        self._refresh_pty_telemetry()
        self._refresh_routine_telemetry()
        self._refresh_mcp_telemetry()
        self._refresh_accel_telemetry()
        if hasattr(self, "_startup_status"):
            self._startup_status.setText("● Subsystem Telemetry Refreshed")
        self.statusBar().showMessage("Subsystem telemetry refreshed.", 4000)

    def _palette_actions(self) -> list[tuple[str, Any]]:
        """Build ordered command palette actions matching Zelyr's slash-command surface."""
        items: list[tuple[str, Any]] = [
            ("/recall — Search Memory, Skills & Sessions", self._open_recall_drawer_tab),
            ("/skills — Manage & Edit SKILL.md Playbooks", lambda: self._open_drawer_tab("Skills")),
            ("/routines — Schedule & Inspect Routines", self._open_routine_drawer_tab),
            ("/pty — Interactive Terminals (PTY)", self._open_pty_drawer_tab),
            ("/mcp — Probe & Configure MCP Servers", self._open_mcp_drawer_tab),
            ("/memory — View & Compact MEMORY.md", lambda: self._open_drawer_tab("MEMORY.md")),
            ("/doctor — Refresh Subsystem Telemetry", self._run_palette_doctor_refresh),
        ]
        selector = getattr(self, "preset_selector", None)
        if selector is not None:
            for idx in range(selector.count()):
                pname = str(selector.itemData(idx) or "").strip()
                if not pname:
                    continue
                def _activate_preset(target_name: str = pname) -> None:
                    cur_selector = getattr(self, "preset_selector", None)
                    if cur_selector is None:
                        return
                    target_idx = cur_selector.findData(target_name)
                    if target_idx < 0:
                        return
                    if cur_selector.currentIndex() != target_idx:
                        cur_selector.setCurrentIndex(target_idx)
                    else:
                        self._on_preset_selected(target_idx)
                items.append((f"/preset {pname} — Switch Model Preset", _activate_preset))
        try:
            from zelyr.engine.skills_and_memory import SkillEngine, parse_cached_trajectory

            drawer = getattr(self, "_skills_memory_drawer", None)
            cfg_dir = getattr(drawer, "config_dir", None)
            for skill in SkillEngine(config_dir=cfg_dir).list_skills():
                raw_md = skill.body
                if skill.path.is_file():
                    try:
                        raw_md = skill.path.read_text(encoding="utf-8")
                    except OSError:
                        pass
                steps = parse_cached_trajectory(raw_md)
                if not steps:
                    continue
                target_skill = skill.name

                def _replay_skill(sname: str = target_skill) -> None:
                    d = self._open_drawer_tab("Skills")
                    d.refresh_skills(select_name=sname)
                    d.replay_selected_skill()

                step_word = "step" if len(steps) == 1 else "steps"
                items.append(
                    (
                        f"/skill replay {target_skill} — Replay Cached Trajectory ({len(steps)} {step_word})",
                        _replay_skill,
                    )
                )
        except Exception:
            pass
        return items

    def open_command_palette(self) -> Any:
        """Open a lightweight non-blocking Ctrl+K quick command palette dialog."""
        from PySide6.QtWidgets import QDialog, QListWidget, QListWidgetItem, QVBoxLayout

        existing = getattr(self, "_command_palette_dialog", None)
        if existing is not None:
            try:
                existing.close()
                existing.deleteLater()
            except RuntimeError:
                pass

        dialog = QDialog(self)
        dialog.setObjectName("commandPaletteDialog")
        dialog.setWindowTitle("Zelyr Command Palette")
        dialog.setModal(False)
        dialog.resize(480, 340)

        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)

        search_input = QLineEdit(dialog)
        search_input.setObjectName("paletteSearchInput")
        search_input.setPlaceholderText(
            "Type a command (/recall, /skills, /routines, /pty, /mcp, /memory, /doctor, /preset)..."
        )
        layout.addWidget(search_input)

        action_list = QListWidget(dialog)
        action_list.setObjectName("paletteActionList")
        layout.addWidget(action_list, 1)

        all_actions = self._palette_actions()
        executed = {"done": False}

        def _populate(query: str = "") -> None:
            tokens = [t for t in str(query or "").strip().lower().split() if t]
            action_list.clear()
            for label, callback in all_actions:
                low = label.lower()
                if tokens and not all(tok in low for tok in tokens):
                    continue
                item = QListWidgetItem(label)
                item.setData(Qt.ItemDataRole.UserRole, callback)
                action_list.addItem(item)
            if action_list.count() > 0:
                action_list.setCurrentRow(0)

        def _trigger(item: QListWidgetItem | None) -> None:
            if item is None or executed["done"]:
                return
            cb = item.data(Qt.ItemDataRole.UserRole)
            if callable(cb):
                executed["done"] = True
                dialog.accept()
                cb()

        search_input.textChanged.connect(_populate)
        search_input.returnPressed.connect(lambda: _trigger(action_list.currentItem()))
        action_list.itemActivated.connect(_trigger)
        action_list.itemDoubleClicked.connect(_trigger)

        _populate("")
        self._command_palette_dialog = dialog
        dialog.show()
        search_input.setFocus()
        return dialog

    def _on_clear_chat(self) -> None:
        """Clear all bubbles from the chat view."""
        layout = self._chat_display.scroll_layout
        while layout.count():
            item = layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

    def _on_prev_chat(self) -> None:
        """Select the previous chat item in the sidebar tree."""
        self._navigate_chat(direction=-1)

    def _on_next_chat(self) -> None:
        """Select the next chat item in the sidebar tree."""
        self._navigate_chat(direction=+1)

    def _navigate_chat(self, direction: int) -> None:
        """Walk the sidebar tree by `direction` (+1 next, -1 prev).

        Project headers are not selectable (ItemIsSelectable cleared in
        populate_projects), so we skip them and only land on chat leaves.
        """
        tree = self.sidebar.tree

        # Flatten all tree items into a list in display order.
        def _flatten(parent_item=None):
            items = []
            count = parent_item.childCount() if parent_item else tree.topLevelItemCount()
            for i in range(count):
                child = parent_item.child(i) if parent_item else tree.topLevelItem(i)
                items.append(child)
                items.extend(_flatten(child))
            return items

        all_items = _flatten()
        # Keep only selectable chat leaves (project headers have ItemIsSelectable cleared).
        selectable = [
            it for it in all_items
            if bool(it.flags() & Qt.ItemFlag.ItemIsSelectable)
        ]
        if not selectable:
            return

        selected = tree.selectedItems()
        current = selected[0] if selected else None

        if current and current in selectable:
            idx = selectable.index(current)
        else:
            # Nothing selected yet — jump to first or last depending on direction.
            idx = -1 if direction > 0 else 0

        new_idx = (idx + direction) % len(selectable)
        tree.setCurrentItem(selectable[new_idx])
        tree.scrollToItem(selectable[new_idx])

    def _on_global_start_audio(self) -> None:
        """Activate the mic from a global hotkey — show window then start STT."""
        self.show()
        self.activateWindow()
        self.raise_()
        # Simulate a mic toggle-on if the button exists
        if hasattr(self._chat_display, 'input_bar'):
            mic_btn = self._chat_display.input_bar.mic_btn
            if not mic_btn.isChecked():
                mic_btn.click()

    @Slot()
    def _on_context_summoned(self) -> None:
        """Fetch clipboard, inject into prompt, and summon."""
        from zelyr.services.clipboard_service import ClipboardService
        clipboard_text = ClipboardService.get_text()
        if clipboard_text:
            injection = f'\\n```\\n{clipboard_text}\\n```\\n'
            self._input.setText(injection)
            cursor = self._input.textCursor()
            cursor.setPosition(0)
            self._input.setTextCursor(cursor)
        self.show()
        self.activateWindow()
        self.raise_()
        if hasattr(self, '_input'):
            self._input.setFocus()

    @Slot()
    def _on_vision_summoned(self) -> None:
        """Capture screen, preview it, and summon."""
        from zelyr.services.vision_service import VisionService
        import os
        path = VisionService.capture_screen()
        if path and os.path.exists(path):
            self._chat_display.attach_image(path)
        self.show()
        self.activateWindow()
        self.raise_()
        if hasattr(self, '_input'):
            self._input.setFocus()

    def _check_updates_async(self):
        import asyncio
        from zelyr.updater.manager import UpdateManager

        async def _check():
            mgr = UpdateManager()
            res = await mgr.check_for_updates()
            if res.get('update_available'):
                self._status_updates.setText(f"[ Updates: {res['latest_version']} Available ]")
                self._status_updates.setProperty("status", "danger"); self._status_updates.style().unpolish(self._status_updates); self._status_updates.style().polish(self._status_updates)
                from PySide6.QtCore import QMetaObject, Q_ARG, Qt
                QMetaObject.invokeMethod(self, '_prompt_update', Qt.ConnectionType.QueuedConnection, Q_ARG(str, res['latest_version']))
            else:
                self._status_updates.setText('[ Updates: Up-to-Date ]')
                self._status_updates.setProperty("status", "success"); self._status_updates.style().unpolish(self._status_updates); self._status_updates.style().polish(self._status_updates)
        loop = asyncio.get_event_loop()
        if loop.is_running():
            asyncio.run_coroutine_threadsafe(_check(), loop)
        else:
            asyncio.run(_check())

    def _connect_bridge(self) -> None:
        if not self._bridge:
            return
        
        # Core Chat Event
        if hasattr(self._bridge, 'chat_event'):
            self._bridge.chat_event.connect(lambda role, text: self._chat_display.add_bubble(role, text))
            
        # Standard Events
        self._bridge.token_received.connect(self._on_token)
        self._bridge.response_finished.connect(self._on_response_finished)
        self._bridge.telemetry_updated.connect(self._on_telemetry)
        self._bridge.error_occurred.connect(self._on_error)
        self._bridge.system_alert.connect(self._on_system_alert)
        
        # Health Radar Hooks
        if hasattr(self._bridge, 'telemetry_tick_received'):
            self._bridge.telemetry_tick_received.connect(self.health_radar.update_telemetry)
        if hasattr(self._bridge, 'lifecycle_state_changed'):
            self._bridge.lifecycle_state_changed.connect(self.health_radar.update_lifecycle)
        if hasattr(self._bridge, 'startup_service_update'):
            self._bridge.startup_service_update.connect(self.health_radar.update_service_status)
            
        self._bridge.request_gui_auth.connect(self._on_request_gui_auth)
        self._bridge.swarm_status_changed.connect(self._on_swarm_status_changed)
        self._bridge.swarm_agent_started.connect(self._on_swarm_started)
        self._bridge.swarm_agent_token.connect(self._on_swarm_token)
        self._bridge.swarm_agent_completed.connect(self._on_swarm_completed)
        self._bridge.zelyrfs_status.connect(self._on_zelyrfs_status)
        self._bridge.governor_approval_requested.connect(self._on_approval_requested)
        if hasattr(self._bridge, 'tool_status_changed'):
            self._bridge.tool_status_changed.connect(self._on_tool_status)
        pass
        self._bridge.ui_widget_generated.connect(self._on_widget_generated)
        pass
        self._bridge.startup_service_update.connect(self._on_startup_service_update)
        self._bridge.lifecycle_state_changed.connect(self._on_lifecycle_state_changed)
        self._bridge.agent_loop_status.connect(self._on_agent_loop_status)
        self._bridge.power_mode_changed.connect(self._on_power_mode_changed)

    def _on_startup_service_update(self, payload: dict) -> None:
        service = payload.get("service")
        state = payload.get("state")
        if service and state:
            if state == "READY":
                self._startup_status.setText(f"✅ {service} Ready")
                self._startup_status.setProperty("status", "success")
                self._startup_status.style().unpolish(self._startup_status)
                self._startup_status.style().polish(self._startup_status)
            elif state == "DEGRADED":
                self._startup_status.setText(f"⚠️ {service} Degraded")
                self._startup_status.setProperty("status", "danger")
                self._startup_status.style().unpolish(self._startup_status)
                self._startup_status.style().polish(self._startup_status)
        elif state == "READY":
            # The final startup.service.ready event has no service name
            self._startup_status.setText("✅ System Ready")
            self._startup_status.setProperty("status", "success")
            self._startup_status.style().unpolish(self._startup_status)
            self._startup_status.style().polish(self._startup_status)
            QTimer.singleShot(5000, lambda: self._startup_status.hide())

    def _on_lifecycle_state_changed(self, payload: dict) -> None:
        new_state = payload.get("new_state", "")
        if new_state == "READY":
            self._startup_status.setText("✅ System Ready")
            self._startup_status.setProperty("status", "success")
            self._startup_status.style().unpolish(self._startup_status)
            self._startup_status.style().polish(self._startup_status)
            QTimer.singleShot(5000, lambda: self._startup_status.hide())
        elif new_state == "DEGRADED":
            self._startup_status.setText("⚠️ System Degraded")
            self._startup_status.setProperty("status", "danger")
            self._startup_status.style().unpolish(self._startup_status)
            self._startup_status.style().polish(self._startup_status)
        elif new_state == "GUI_READY":
            self._startup_status.setText("⏳ Core initializing...")
            self._startup_status.setProperty("status", "warning")
            self._startup_status.style().unpolish(self._startup_status)
            self._startup_status.style().polish(self._startup_status)

    def _on_zelyrfs_status(self, status: str) -> None:
        self._status_zelyrfs.setText(f'ZelyrFS: {status}')

    def _on_daemon_connection_changed(self, state: str) -> None:
        if state == 'connected':
            self._status_daemon.setText('⚡ Daemon: Connected')
            self._status_daemon.setProperty("status", "success")
            self._status_daemon.style().unpolish(self._status_daemon)
            self._status_daemon.style().polish(self._status_daemon)
        elif state == 'connecting':
            self._status_daemon.setText('⏳ Daemon: Starting...')
            self._status_daemon.setProperty("status", "warning")
            self._status_daemon.style().unpolish(self._status_daemon)
            self._status_daemon.style().polish(self._status_daemon)
        else:
            self._status_daemon.setText('🔌 Daemon: Disconnected')
            self._status_daemon.setProperty("status", "danger")
            self._status_daemon.style().unpolish(self._status_daemon)
            self._status_daemon.style().polish(self._status_daemon)

    @Slot(dict)
    def _on_swarm_status_changed(self, payload: dict) -> None:
        pass

    def _on_request_gui_auth(self, tool_name: str, arguments: Any, ctx: dict) -> None:
        from zelyr.engine.execution_policy import build_file_edit_diff_preview

        diff_preview = build_file_edit_diff_preview(tool_name, arguments, workspace_root=Path.cwd())
        arg_str = arguments if isinstance(arguments, str) else json.dumps(arguments, ensure_ascii=False)
        card = self._chat_display.add_policy_approval(
            tool_name,
            arg_str,
            diff_preview=diff_preview,
        )

        def _finish(decision: str) -> None:
            ctx['result']['granted'] = decision != 'deny'
            ctx['result']['decision'] = decision
            try:
                ctx['event'].set()
            except Exception:
                pass

        card.allow_once.connect(lambda: _finish('allow_once'))
        card.allow_session.connect(lambda: _finish('allow_session'))
        card.deny.connect(lambda: _finish('deny'))

    def _on_submit_background_task(self, prompt: str) -> None:
        self._chat_display.add_bubble('user', f'[SYSTEM/BACKGROUND] {prompt}')
        self._streaming_text = ''
        self._streaming_bubble = self._chat_display.add_bubble('assistant', '')
        self._active_swarm_pill = None
        self._bridge.submit_task(prompt)

    @Slot()
    def _on_send(self) -> None:
        from zelyr.config import get_config

        text = self._input.toPlainText().strip()
        attachment_path = getattr(self._chat_display, '_current_attachment_path', None)
        
        if not text and not attachment_path:
            return
        
        self._input.clear()
        
        # Build the routing payload
        if attachment_path:
            import base64
            try:
                with open(attachment_path, 'rb') as f:
                    raw = f.read()
                b64 = base64.b64encode(raw).decode('utf-8')
                # Detect mime type from extension
                ext = attachment_path.rsplit('.', 1)[-1].lower()
                mime = 'image/png' if ext == 'png' else 'image/jpeg'
                multimodal_payload = [
                    {"type": "text", "text": text or "Describe this image."},
                    {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}}
                ]
                route_payload = multimodal_payload  # list-style OpenAI content
                display_text = f'{text}\\n\\n*[Image: {os.path.basename(attachment_path)}]*' if text else f'*[Image: {os.path.basename(attachment_path)}]*'
            except Exception as e:
                logger.error(f'Failed to encode attachment: {e}')
                route_payload = text
                display_text = text
            finally:
                self._chat_display.clear_attachment()
        else:
            route_payload = text
            display_text = text
        
        self._chat_display.add_bubble('user', display_text.strip())
        self._streaming_text = ''
        self._chat_display.set_streaming(True)
        self._chat_display.add_thinking_card()
        self._streaming_bubble = self._chat_display.add_bubble('assistant', '')
        self._active_swarm_pill = None

        if not getattr(self, "_current_session_id", None):
            self._current_session_id = self._session_mgr.create_session(
                title="New Conversation",
                model_name=getattr(get_config(), "ollama_model", ""),
            )
        record = self._session_mgr.get_session(self._current_session_id) or {}
        if str(record.get("title") or "") in {"", "New Conversation"}:
            title = display_text.strip().splitlines()[0][:42] or "New Conversation"
            self._session_mgr.rename_session(self._current_session_id, title)
        self._session_mgr.append_message(self._current_session_id, "user", display_text.strip())
        self._refresh_sidebar()

        # Route: FastAPI Bridge, Remote Server Engine, Swarm Node, or Local Engine
        from zelyr.config import get_config
        config = get_config()
        engine_mode = getattr(config, 'engine_mode', 'local')
        if engine_mode == 'fastapi':
            self._send_fastapi_inference_task(text if not attachment_path else str(route_payload))
        elif engine_mode == 'remote':
            self._send_remote_server_task(text if not attachment_path else str(route_payload))
        elif self._swarm.is_connected:
            sent = self._swarm.send_prompt(text if not attachment_path else str(route_payload))
            if not sent:
                self._streaming_bubble.set_text('')
                self._bridge.submit_task(route_payload)
        else:
            self._bridge.submit_task(route_payload)

    def _send_remote_server_task(self, prompt: str) -> None:
        """Offload agentic execution to the centralized Zelyr Remote Server."""
        import threading
        import json
        from urllib.request import Request, urlopen
        from zelyr.config import get_config
        config = get_config()
        server_addr = getattr(config, 'remote_server_ip', '127.0.0.1:9412')
        if not server_addr.startswith("http://") and not server_addr.startswith("https://"):
            url = f"http://{server_addr}/v1/orchestrate"
        else:
            url = f"{server_addr}/v1/orchestrate"

        bubble = self._streaming_bubble

        def _worker():
            try:
                payload = json.dumps({"prompt": prompt, "session_id": getattr(self, '_current_chat_id', None)}).encode('utf-8')
                req = Request(url, data=payload, headers={'Content-Type': 'application/json'}, method='POST')
                with urlopen(req, timeout=30) as resp:
                    data = json.loads(resp.read().decode('utf-8'))
                    answer = data.get("response", "Task completed.")
                    QTimer.singleShot(0, lambda: self._on_remote_server_response(answer, bubble))
            except Exception as e:
                err_msg = f"[Remote Server Error]: {e} — Falling back to local engine..."
                QTimer.singleShot(0, lambda: self._on_remote_server_error(prompt, bubble, err_msg))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_remote_server_response(self, response: str, bubble) -> None:
        if bubble:
            bubble.set_text(response)
        self._streaming_bubble = None
        self._streaming_text = ''
        self._chat_display._scroll_to_bottom()
        if hasattr(self, '_project_manager') and self._current_chat_id:
            self._project_manager.append_message(self._current_project_id, self._current_chat_id, {
                'role': 'assistant',
                'content': response
            })
        self._refresh_context_telemetry()
        self._refresh_pty_telemetry()
        self._refresh_routine_telemetry()
        self._refresh_mcp_telemetry()
        self._refresh_accel_telemetry()

    def _on_remote_server_error(self, prompt: str, bubble, error_msg: str) -> None:
        if bubble:
            bubble.set_text(error_msg)
        # Fallback to local engine
        self._bridge.submit_task(prompt)

    # ------------------------------------------------------------------
    # FastAPI HTTP Bridge (QThread)
    # ------------------------------------------------------------------

    def _send_fastapi_inference_task(self, prompt: str) -> None:
        """Post a chat-completion request to the local FastAPI backend.

        Uses :class:`~zelyr.gui.workers.InferenceWorker` (a ``QThread``
        subclass) so the HTTP round-trip never blocks the Qt event loop.
        A strong reference is kept in ``self._current_worker`` to prevent
        the Python GC from destroying the thread before it finishes.
        """
        from zelyr.gui.workers import InferenceWorker

        bubble = self._streaming_bubble

        worker = InferenceWorker(prompt, parent=self)
        # Keep a strong reference — without this Qt/Python GC may destroy
        # the thread object before run() has finished.
        self._current_worker = worker

        worker.response_received.connect(
            lambda text: self._on_fastapi_response(text, bubble)
        )
        worker.error_received.connect(
            lambda msg: self._on_fastapi_error(msg, bubble)
        )
        # Clean up the reference once the thread is done
        worker.finished.connect(self._on_fastapi_worker_finished)

        worker.start()

    @Slot()
    def _on_fastapi_worker_finished(self) -> None:
        """Release the worker reference after the QThread exits."""
        self._current_worker = None

    @Slot(str)
    def _on_fastapi_response(self, response: str, bubble) -> None:
        """Inject the FastAPI assistant reply into the chat bubble."""
        if bubble:
            bubble.set_text(response)
        self._streaming_bubble = None
        self._streaming_text = ''
        self._chat_display._scroll_to_bottom()
        if hasattr(self, '_project_manager') and self._current_chat_id:
            self._project_manager.append_message(
                self._current_project_id,
                self._current_chat_id,
                {'role': 'assistant', 'content': response},
            )
        self._refresh_context_telemetry()
        self._refresh_pty_telemetry()
        self._refresh_routine_telemetry()
        self._refresh_mcp_telemetry()
        self._refresh_accel_telemetry()

    @Slot(str)
    def _on_fastapi_error(self, error_msg: str, bubble) -> None:
        """Display the FastAPI error inside the assistant bubble."""
        if bubble:
            bubble.set_text(error_msg)
        self._streaming_bubble = None
        self._streaming_text = ''
        self._chat_display._scroll_to_bottom()



    @Slot(str)
    def _on_swarm_response(self, response: str) -> None:
        """Handle the final response from a remote Zelyr Swarm Node."""
        if self._streaming_bubble:
            self._streaming_bubble.set_text(response)
            self._streaming_bubble = None
        self._streaming_text = ''
        self._chat_display._scroll_to_bottom()
        # Persist to local JSON history
        if hasattr(self, '_project_manager') and self._current_chat_id:
            self._project_manager.append_message(self._current_project_id, self._current_chat_id, {
                'role': 'assistant',
                'content': response
            })
        # TTS — respects the speaker toggle in SettingsDrawer
        audio = getattr(self, '_audio', None)
        if audio and self.settings_drawer.tts_enabled and self._bridge:
            import asyncio
            asyncio.run_coroutine_threadsafe(audio.speak(response), self._bridge._loop)
        self._refresh_context_telemetry()
        self._refresh_pty_telemetry()
        self._refresh_routine_telemetry()
        self._refresh_mcp_telemetry()
        self._refresh_accel_telemetry()

    @Slot(str)
    def _on_model_changed(self, model: str) -> None:
        """Apply model selection from the Settings Drawer dropdown."""
        if model == 'Auto-Select':
            return
        try:
            from zelyr.config import get_config
            cfg = get_config()
            cfg.ollama_model = model
            if self._bridge and hasattr(self._bridge, '_engine'):
                llm = getattr(self._bridge._engine, 'ollama', None)
                if llm and hasattr(llm, 'config'):
                    llm.config.model = model
            logger.info(f'Model switched to: {model}')
            self._chat_display.add_bubble('assistant', f'🔄 Model switched to **{model}**')
        except Exception as e:
            logger.warning(f'Could not apply model change: {e}')

    @Slot(bool)
    def _on_mic_toggled(self, listening: bool) -> None:
        """Handle push-to-talk: start/stop recording and transcribe."""
        audio = getattr(self, '_audio', None)
        mic_btn = self._chat_display.input_bar.mic_btn
        if not audio or not audio.has_stt:
            # No STT available: uncheck the button visually and bail
            if mic_btn and mic_btn.isChecked():
                mic_btn.blockSignals(True)
                mic_btn.setChecked(False)
                mic_btn.blockSignals(False)
            return

        if listening:
            import asyncio
            async def _start():
                from PySide6.QtCore import QMetaObject, Qt, Q_ARG
                QMetaObject.invokeMethod(self._input, 'setPlaceholderText', Qt.ConnectionType.QueuedConnection, Q_ARG(str, 'Loading Voice Engine...'))
                QMetaObject.invokeMethod(mic_btn, 'setEnabled', Qt.ConnectionType.QueuedConnection, Q_ARG(bool, False))
                
                await audio.prepare_stt()
                
                QMetaObject.invokeMethod(mic_btn, 'setEnabled', Qt.ConnectionType.QueuedConnection, Q_ARG(bool, True))
                if not audio.has_stt:
                    mic_btn.blockSignals(True)
                    QMetaObject.invokeMethod(mic_btn, 'setChecked', Qt.ConnectionType.QueuedConnection, Q_ARG(bool, False))
                    mic_btn.blockSignals(False)
                    QMetaObject.invokeMethod(self._input, 'setPlaceholderText', Qt.ConnectionType.QueuedConnection, Q_ARG(str, 'Message...'))
                    return
                
                audio.start_listening_sync()
                QMetaObject.invokeMethod(self._input, 'setPlaceholderText', Qt.ConnectionType.QueuedConnection, Q_ARG(str, 'Listening...'))

            if self._bridge:
                asyncio.run_coroutine_threadsafe(_start(), self._bridge._loop)
        else:
            self._input.setPlaceholderText('Transcribing...')
            audio_data = audio.stop_listening()
            import asyncio

            async def _transcribe():
                text = await audio.transcribe(audio_data)
                from PySide6.QtCore import QMetaObject, Q_ARG
                QMetaObject.invokeMethod(
                    self, '_on_transcription_complete',
                    Qt.ConnectionType.QueuedConnection,
                    Q_ARG(str, text)
                )
            if self._bridge:
                asyncio.run_coroutine_threadsafe(_transcribe(), self._bridge._loop)

    @Slot(str)
    def _on_transcription_complete(self, text: str) -> None:
        self._input.setPlaceholderText('Ask Zelyr anything… (Enter to send, Shift+Enter for new line)')
        if text:
            current = self._input.toPlainText()
            self._input.setPlainText((current + ' ' + text).strip())

    @Slot()
    def _on_wake_word(self) -> None:
        self._chat_display.add_bubble('user', '[Wake Word Detected] Listening...')
        pass

    @Slot(str)
    def _on_token(self, token: str) -> None:
        if self._streaming_bubble:
            if not self._streaming_text:
                self._chat_display.finish_thinking()
            self._streaming_text += token
            self._streaming_bubble.set_text(self._streaming_text)
            self._chat_display._scroll_to_bottom()

    @Slot(str, str)
    def _on_tool_status(self, tool_id: str, status: str) -> None:
        self._chat_display.finish_thinking()
        self._chat_display.add_tool_strip(tool_id, "", "running" if "Running" in status else "success")
        self._chat_display._scroll_to_bottom()

    @Slot(dict)
    def _on_agent_loop_status(self, payload: dict) -> None:
        if hasattr(self, '_chat_display'):
            action = payload.get('action', f"Zelyr is reasoning (Step {payload.get('iteration', '?')})...")
            self._chat_display.set_status(action)
            
    @Slot(bool, str)
    def _on_power_mode_changed(self, throttled: bool, msg: str) -> None:
        if hasattr(self, '_chat_display'):
            bubble = self._chat_display.add_bubble('system', msg)
            if bubble:
                # Optional: Make the bubble visually distinct
                if throttled:
                    bubble
                else:
                    bubble

    def _on_swarm_started(self, agent_name: str, task: str) -> None:
        if hasattr(self, '_swarm_hud'):
            self._chat_display.swarm_hud.add_pill(agent_name, task)

    @Slot(str, str)
    def _on_swarm_token(self, agent_name: str, chunk: str) -> None:
        if hasattr(self, '_swarm_hud'):
            self._chat_display.swarm_hud.update_pill(agent_name, chunk)

    @Slot(str, str)
    def _on_swarm_completed(self, agent_name: str, result: str) -> None:
        if hasattr(self, '_swarm_hud'):
            self._chat_display.swarm_hud.remove_pill(agent_name)

    @Slot(dict)
    def _on_telemetry(self, data: dict) -> None:
        pass

    def _on_response_finished(self, text: str) -> None:
        if self._streaming_bubble and (not self._streaming_text):
            # Do NOT html.escape — _basic_markdown already escapes safely
            self._streaming_bubble.set_text(text)
        self._streaming_bubble = None
        self._streaming_text = ''
        if hasattr(self, '_chat_display'):
            self._chat_display.finish_thinking()
            self._chat_display.set_streaming(False)
            self._chat_display.clear_status()
            self._chat_display._scroll_to_bottom()

        if getattr(self, "_current_session_id", None) and text:
            self._session_mgr.append_message(self._current_session_id, "assistant", text)
            self._refresh_sidebar()
            
        if hasattr(self, '_tts') and self._tts:
            import asyncio
            asyncio.run_coroutine_threadsafe(self._tts.speak(text), self._bridge._loop)
        self._refresh_context_telemetry()
        self._refresh_pty_telemetry()
        self._refresh_routine_telemetry()
        self._refresh_mcp_telemetry()
        self._refresh_accel_telemetry()

    @Slot(str)
    def _on_error(self, message: str) -> None:
        if self._streaming_bubble:
            self._streaming_bubble.deleteLater()
            self._streaming_bubble = None
            self._streaming_text = ''
        self._chat_display.finish_thinking()
        self._chat_display.set_streaming(False)
        self._chat_display.add_bubble('tool', f'⚠️ {message}')
        self._chat_display._scroll_to_bottom()

    @Slot(str, str)
    def _on_system_alert(self, level: str, message: str) -> None:
        icon = "🚨" if level == "danger" else "⚠️"
        self._chat_display.add_bubble('assistant', f'{icon} **{message}**')
        self._chat_display._scroll_to_bottom()

    @Slot(bool, float)
    def _on_ollama_status_changed(self, is_online: bool, latency: float) -> None:
        if is_online:
            self._ollama_status_label.setText(f'🟢 Ollama: Online ({latency:.0f}ms)')
            self._ollama_status_label.setProperty("status", "success"); self._ollama_status_label.style().unpolish(self._ollama_status_label); self._ollama_status_label.style().polish(self._ollama_status_label)
            self._ollama_start_btn.setVisible(False)
            self._ollama_start_action.setVisible(False)
            self._bridge.refresh_models()
        else:
            self._ollama_status_label.setText('🔴 Ollama: Offline')
            self._ollama_status_label.setProperty("status", "danger"); self._ollama_status_label.style().unpolish(self._ollama_status_label); self._ollama_status_label.style().polish(self._ollama_status_label)
            self._ollama_start_btn.setVisible(True)
            self._ollama_start_action.setVisible(True)
            if getattr(self, '_first_ollama_ping', True):
                from zelyr.config import get_config
                if get_config().auto_ollama_start:
                    self._on_ollama_start_clicked()
        self._first_ollama_ping = False

    @Slot(str, dict)
    @Slot(dict)
    def _on_widget_generated(self, payload: dict) -> None:
        widget_type = payload.get('widget_type', 'unknown')
        spec = payload.get('spec', {})
        try:
            from zelyr.gui.widgets.sandbox_container import SandboxContainer
            sandbox = SandboxContainer(widget_type, spec, self)
            count = self._chat_display.chat_layout.count()
            self._chat_display.chat_layout.insertWidget(count - 1, sandbox)
            self._chat_display._scroll_to_bottom()
        except Exception as e:
            print(f'Failed to render widget: {e}')

    def _on_approval_requested(self, tool_name: str, arguments: dict) -> None:
        from zelyr.gui.widgets.governor_dialog import ExecutionGateDialog
        dlg = ExecutionGateDialog(tool_name, arguments, self)
        approved = dlg.exec_() == QDialog.Accepted
        self._bridge.send_approval_response(tool_name, approved)

    @Slot()
    def _on_settings_updated(self):
        import zelyr.gui.app as gui_app
        from PySide6.QtWidgets import QApplication
        from zelyr.config import get_config
        gui_app._load_stylesheet(QApplication.instance())
        config = get_config()
        if config.model_selection_mode == 'manual':
            self.update_model_label(f'{config.ollama_model} (Manual)')
        else:
            self.update_model_label(config.ollama_model)

    @Slot()
    def _on_ollama_start_clicked(self) -> None:
        self._ollama_status_label.setText('🟡 Starting Daemon...')
        self._ollama_status_label.setProperty("status", "warning"); self._ollama_status_label.style().unpolish(self._ollama_status_label); self._ollama_status_label.style().polish(self._ollama_status_label)
        self._ollama_start_btn.setEnabled(False)
        self._ollama_monitor.trigger_rapid_polling()
        import threading

        def _spawn():
            success = self._ollama_monitor.spawn_ollama_service()
            if not success:
                from PySide6.QtCore import QTimer
                QTimer.singleShot(0, lambda: self._ollama_start_btn.setEnabled(True))
        threading.Thread(target=_spawn, daemon=True).start()

    def _on_dock_visibility_changed(self, visible: bool) -> None:
        self._expert_btn.setChecked(visible)
        self._expert_btn.setText(f"Expert Mode: {('ON' if visible else 'OFF')}")
        
    def update_model_label(self, model: str) -> None:
        pass
