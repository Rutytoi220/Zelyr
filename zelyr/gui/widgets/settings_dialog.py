from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QComboBox,
    QDialogButtonBox, QCheckBox, QFrame, QLineEdit, QPushButton
)
from PySide6.QtCore import Qt

from zelyr.gui.styles.squircle import AnimatedSquircleButton


class SettingsDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Settings")
        self.setMinimumWidth(440)
        
        self.setObjectName("settings_dialog")
        
        self.layout = QVBoxLayout(self)
        self.layout.setContentsMargins(20, 20, 20, 20)
        self.layout.setSpacing(14)
        
        # Title
        title_label = QLabel("System Settings")
        title_label.setObjectName("settings_title_label")
        title_label.setStyleSheet("font-size: 16px; font-weight: bold; color: #FFFFFF;")
        self.layout.addWidget(title_label)
        
        # Provider, model, endpoint, and context profile section.
        from zelyr.config import get_config
        config = get_config()

        self._preset_names: list[str] = sorted(
            str(name) for name in (getattr(config, "model_presets", {}) or {})
        )

        self.preset_combo = QComboBox()
        self.preset_combo.setObjectName("settings_preset_combo")
        for name in self._preset_names:
            self.preset_combo.addItem(name, userData=name)
        active_preset = str(getattr(config, "active_preset", "") or "")
        if active_preset in self._preset_names:
            self.preset_combo.setCurrentIndex(self._preset_names.index(active_preset))
        self.layout.addWidget(QLabel("Model Preset:"))
        self.layout.addWidget(self.preset_combo)

        preset_save_row = QHBoxLayout()
        self.preset_name_input = QLineEdit()
        self.preset_name_input.setObjectName("settings_preset_name_input")
        self.preset_name_input.setPlaceholderText("new-preset-name")
        preset_save_row.addWidget(self.preset_name_input, 1)
        self.save_preset_btn = QPushButton("Save As Preset")
        self.save_preset_btn.setObjectName("settings_save_preset_btn")
        self.save_preset_btn.clicked.connect(self._save_preset_from_fields)
        preset_save_row.addWidget(self.save_preset_btn)
        self.layout.addLayout(preset_save_row)
        self.preset_status_label = QLabel("")
        self.preset_status_label.setObjectName("settings_preset_status")
        self.layout.addWidget(self.preset_status_label)

        self.provider_combo = QComboBox()
        self.provider_combo.setObjectName("settings_provider_combo")
        self.provider_combo.addItems(["ollama", "openrouter", "openai", "anthropic", "custom"])
        current_provider = str(getattr(config, "provider", "ollama") or "ollama").lower()
        if self.provider_combo.findText(current_provider) < 0:
            self.provider_combo.addItem(current_provider)
        self.provider_combo.setCurrentText(current_provider)
        self.layout.addWidget(QLabel("Provider:"))
        self.layout.addWidget(self.provider_combo)

        self.model_combo = QComboBox()
        self.model_combo.setObjectName("settings_model_combo")
        self.model_combo.setEditable(True)
        known_models: list[str] = []
        current_model = str(getattr(config, "ollama_model", "") or "")
        for candidate in (
            [current_model]
            + [
                str(entry.get("model") or "")
                for entry in (getattr(config, "model_presets", {}) or {}).values()
                if isinstance(entry, dict)
            ]
            + list(getattr(config, "model_usage_counts", {}) or {})
        ):
            candidate = str(candidate or "").strip()
            if candidate and candidate not in known_models:
                known_models.append(candidate)
        if known_models:
            self.model_combo.addItems(known_models)
        self.model_combo.setCurrentText(current_model)
        self.layout.addWidget(QLabel("Default LLM Model:"))
        self.layout.addWidget(self.model_combo)

        self.ollama_url_edit = QLineEdit()
        self.ollama_url_edit.setObjectName("settings_ollama_url_input")
        self.ollama_url_edit.setText(
            str(getattr(config, "ollama_base_url", "http://127.0.0.1:11434") or "")
        )
        self.layout.addWidget(QLabel("Ollama Base URL:"))
        self.layout.addWidget(self.ollama_url_edit)

        self.context_edit = QLineEdit()
        self.context_edit.setObjectName("settings_context_input")
        self.context_edit.setText(str(getattr(config, "ollama_num_ctx", 32768)))
        self.layout.addWidget(QLabel("Context Window (tokens):"))
        self.layout.addWidget(self.context_edit)

        self.preset_combo.currentIndexChanged.connect(self._on_preset_changed)
        
        self.plugins_checkbox = QCheckBox("Enable Third-Party Plugins")
        self.plugins_checkbox.setObjectName("settings_checkbox")
        self.plugins_checkbox.setChecked(getattr(config, 'allow_third_party_plugins', False))
        
        self.plugins_warning = QLabel("DANGER: Allowing third-party plugins executes unverified Python code on your machine.")
        self.plugins_warning.setObjectName("danger_warning_label")
        self.plugins_warning.setProperty("status", "danger")
        self.plugins_warning.style().unpolish(self.plugins_warning)
        self.plugins_warning.style().polish(self.plugins_warning)
        self.plugins_warning.setWordWrap(True)
        
        self.layout.addWidget(self.plugins_checkbox)
        self.layout.addWidget(self.plugins_warning)
        
        # Persona Selector
        self.persona_combo = QComboBox()
        self.persona_combo.setObjectName("settings_persona_combo")
        from zelyr.core.persona import PERSONA_PRESETS
        self.persona_combo.addItems(list(PERSONA_PRESETS.keys()))
        current_persona = getattr(config, 'persona_key', 'default')
        if current_persona in PERSONA_PRESETS:
            self.persona_combo.setCurrentText(current_persona)
        
        self.layout.addWidget(QLabel("Agent Persona:"))
        self.layout.addWidget(self.persona_combo)
        
        # Wake Word Toggle
        self.wake_word_checkbox = QCheckBox("🎙️ Always-On Wake Word ('hey jarvis')")
        self.wake_word_checkbox.setObjectName("settings_checkbox_wakeword")
        self.wake_word_checkbox.setChecked(getattr(config, 'wake_word_enabled', False))
        self.layout.addWidget(self.wake_word_checkbox)

        # Network Engine Mode Toggle (Local Engine vs Remote Server Engine)
        engine_box = QFrame()
        engine_box.setObjectName("settings_engine_box")
        engine_layout = QVBoxLayout(engine_box)
        engine_layout.setContentsMargins(10, 10, 10, 10)
        engine_layout.setSpacing(6)

        engine_title = QLabel("🌐 Compute Engine & Network")
        engine_title.setStyleSheet("font-weight: bold; font-size: 12px; color: #FFFFFF;")
        engine_layout.addWidget(engine_title)

        self.engine_mode_combo = QComboBox()
        self.engine_mode_combo.setObjectName("settings_engine_mode_combo")
        self.engine_mode_combo.addItems([
            "Local Engine",
            "Remote Server Engine",
            "FastAPI Bridge (localhost:8000)",
        ])
        _mode = getattr(config, 'engine_mode', 'local')
        _mode_idx = {"local": 0, "remote": 1, "fastapi": 2}.get(_mode, 0)
        self.engine_mode_combo.setCurrentIndex(_mode_idx)
        engine_layout.addWidget(self.engine_mode_combo)

        ip_layout = QHBoxLayout()
        ip_label = QLabel("Remote Server IP:Port :")
        self.server_ip_edit = QLineEdit()
        self.server_ip_edit.setObjectName("settings_server_ip_input")
        self.server_ip_edit.setPlaceholderText("127.0.0.1:9412")
        self.server_ip_edit.setText(getattr(config, 'remote_server_ip', '127.0.0.1:9412'))
        self.server_ip_edit.setEnabled(_mode_idx == 1)
        self.engine_mode_combo.currentIndexChanged.connect(
            lambda idx: self.server_ip_edit.setEnabled(idx == 1)
        )
        ip_layout.addWidget(ip_label)
        ip_layout.addWidget(self.server_ip_edit)
        engine_layout.addLayout(ip_layout)

        self.layout.addWidget(engine_box)

        # MCP Servers — curated preset toggles (policy confirmation still applies)
        from zelyr.tools.mcp_client import list_mcp_presets

        mcp_box = QFrame()
        mcp_box.setObjectName("settings_mcp_box")
        mcp_layout = QVBoxLayout(mcp_box)
        mcp_layout.setContentsMargins(10, 10, 10, 10)
        mcp_layout.setSpacing(6)

        mcp_title = QLabel("🔌 MCP Servers (external tools stay confirmation-gated)")
        mcp_title.setStyleSheet("font-weight: bold; font-size: 12px; color: #FFFFFF;")
        mcp_layout.addWidget(mcp_title)

        configured_servers = dict(getattr(config, "mcp_servers", {}) or {})
        active_presets = {
            str(spec.get("preset") or name).lower()
            for name, spec in configured_servers.items()
            if isinstance(spec, dict)
        }
        self.mcp_preset_checks = {}
        for preset in list_mcp_presets():
            checkbox = QCheckBox(preset)
            checkbox.setObjectName(f"settings_mcp_preset_{preset}")
            checkbox.setChecked(preset in active_presets)
            self.mcp_preset_checks[preset] = checkbox
            mcp_layout.addWidget(checkbox)

        self.layout.addWidget(mcp_box)

        # Theme Builder Button
        self.theme_builder_btn = AnimatedSquircleButton("🎨 Open Sovereign Theme Builder", radius=10.0, n=3.2, duration_ms=180)
        self.theme_builder_btn.setObjectName("settings_theme_builder_btn")
        self.theme_builder_btn.clicked.connect(self._open_theme_builder)
        self.layout.addWidget(self.theme_builder_btn)
        
        self.layout.addStretch(1)
        
        # Button Box
        self.button_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        self.button_box.accepted.connect(self.accept)
        self.button_box.rejected.connect(self.reject)
        
        self.layout.addWidget(self.button_box)

    def _reload_preset_combo(self, selected: str = "") -> None:
        """Rebuild preset choices from config after saving a new preset."""
        from zelyr.config import get_config

        config = get_config()
        names = sorted(str(name) for name in (getattr(config, "model_presets", {}) or {}))
        self._preset_names = names
        self.preset_combo.blockSignals(True)
        self.preset_combo.clear()
        for name in names:
            self.preset_combo.addItem(name, userData=name)
        target = selected or str(getattr(config, "active_preset", "") or "")
        if target in names:
            self.preset_combo.setCurrentIndex(names.index(target))
        self.preset_combo.blockSignals(False)

    def _save_preset_from_fields(self) -> None:
        """Snapshot the dialog's provider/model/URL/context values as a named preset."""
        from zelyr.config import (
            get_config,
            normalize_model_preset_name,
            parse_num_ctx_value,
            validate_ollama_base_url,
        )

        name = self.preset_name_input.text().strip()
        if not name:
            self.preset_status_label.setText("Enter a preset name above.")
            return
        config = get_config()
        parsed_ctx = parse_num_ctx_value(self.context_edit.text())
        try:
            saved = config.save_model_preset(
                name,
                provider=self.provider_combo.currentText().strip().lower() or "ollama",
                model=self.model_combo.currentText().strip(),
                ollama_base_url=validate_ollama_base_url(self.ollama_url_edit.text()),
                ollama_num_ctx=(
                    parsed_ctx
                    if parsed_ctx is not None
                    else int(getattr(config, "ollama_num_ctx", 32768) or 32768)
                ),
            )
        except Exception as exc:
            self.preset_status_label.setText(f"✗ {exc}")
            return
        normalized = normalize_model_preset_name(name)
        self._reload_preset_combo(selected=normalized)
        self.preset_status_label.setText(
            f"✓ Saved '{normalized}' "
            f"({saved['provider']} / {saved['model']} · {int(saved['ollama_num_ctx']):,} ctx)"
        )

    def _on_preset_changed(self, index: int) -> None:
        """Auto-fill provider, model, Ollama URL, and context from a saved preset."""
        from zelyr.config import get_config

        config = get_config()
        name = self.preset_combo.itemData(index)
        entry = (getattr(config, "model_presets", {}) or {}).get(str(name))
        if not isinstance(entry, dict):
            return
        provider = str(entry.get("provider") or "ollama").lower()
        if self.provider_combo.findText(provider) < 0:
            self.provider_combo.addItem(provider)
        self.provider_combo.setCurrentText(provider)
        self.model_combo.setCurrentText(str(entry.get("model") or ""))
        self.ollama_url_edit.setText(str(entry.get("ollama_base_url") or ""))
        self.context_edit.setText(str(entry.get("ollama_num_ctx") or ""))

    def _open_theme_builder(self):
        from zelyr.gui.widgets.theme_builder_dialog import ThemeBuilderDialog
        dlg = ThemeBuilderDialog(self)
        dlg.exec()
        
    def accept(self):
        from zelyr.config import get_config
        config = get_config()
        config.allow_third_party_plugins = self.plugins_checkbox.isChecked()
        config.wake_word_enabled = self.wake_word_checkbox.isChecked()
        
        config.persona_key = self.persona_combo.currentText()
        from zelyr.core.persona import PERSONA_PRESETS
        config.persona = PERSONA_PRESETS.get(config.persona_key, PERSONA_PRESETS["default"])

        # Network compute mode (0=local, 1=remote, 2=fastapi)
        _idx_to_mode = {0: "local", 1: "remote", 2: "fastapi"}
        config.engine_mode = _idx_to_mode.get(self.engine_mode_combo.currentIndex(), "local")
        config.remote_server_ip = self.server_ip_edit.text().strip() or "127.0.0.1:9412"

        # Apply MCP preset toggles. Unchecking only removes preset-owned servers
        # so user-authored MCP entries are preserved.
        from zelyr.tools.mcp_client import (
            add_mcp_preset,
            get_mcp_servers,
            list_mcp_presets,
            set_mcp_servers,
        )

        servers = get_mcp_servers(config)
        for preset, checkbox in getattr(self, "mcp_preset_checks", {}).items():
            owned = {
                name
                for name, spec in servers.items()
                if isinstance(spec, dict) and str(spec.get("preset") or name).lower() == preset
            }
            if checkbox.isChecked():
                if not owned:
                    add_mcp_preset(config, preset, persist=False)
                    servers = get_mcp_servers(config)
            else:
                for name in owned:
                    servers.pop(name, None)
                set_mcp_servers(config, servers)
        if list_mcp_presets():
            set_mcp_servers(config, servers)

        # Model preset and provider/model/endpoint/context profile.
        from zelyr.config import parse_num_ctx_value, validate_ollama_base_url

        preset_name = self.preset_combo.currentData()
        provider = self.provider_combo.currentText().strip().lower() or "ollama"
        model = self.model_combo.currentText().strip()
        ollama_url = validate_ollama_base_url(self.ollama_url_edit.text())
        parsed_ctx = parse_num_ctx_value(self.context_edit.text())
        config.provider = provider
        if model:
            config.ollama_model = model
        config.ollama_base_url = ollama_url
        if parsed_ctx is not None:
            config.ollama_num_ctx = parsed_ctx

        def _preset_num_ctx(entry: dict) -> int:
            try:
                return int(entry.get("ollama_num_ctx", -1))
            except (TypeError, ValueError):
                return -1

        if preset_name:
            preset_key = str(preset_name)
            existing = (getattr(config, "model_presets", {}) or {}).get(preset_key)
            unchanged = (
                isinstance(existing, dict)
                and str(existing.get("provider") or "") == provider
                and str(existing.get("model") or "") == model
                and str(existing.get("ollama_base_url") or "") == ollama_url
                and _preset_num_ctx(existing) == config.ollama_num_ctx
            )
            if unchanged:
                config.active_preset = preset_key
            else:
                # Persist in-dialog edits so the selected preset reproduces them.
                config.save_model_preset(
                    preset_key,
                    provider=provider,
                    model=model,
                    ollama_base_url=ollama_url,
                    ollama_num_ctx=config.ollama_num_ctx,
                    persist=False,
                )

        config.save()
        super().accept()
