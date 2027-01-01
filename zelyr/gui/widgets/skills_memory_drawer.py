"""Skills, MEMORY.md, and Scheduled Routines slide-over drawer for the desktop app."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any, Optional

from PySide6.QtCore import QEasingCurve, QPropertyAnimation, Qt, QThread, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QPushButton,
    QTabWidget,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from zelyr.engine.skills_and_memory import (
    SkillEngine,
    SkillRoutineRunner,
    SkillRoutineStore,
    UserMemory,
    clear_routine_history,
    compact_memory_file,
    export_skill_bundle,
    format_memory_budget,
    get_memory_budget_stats,
    import_skill_bundle,
    parse_cached_trajectory,
    replay_cached_trajectory,
    search_local_knowledge,
)
from zelyr.engine.pty_sessions import get_default_pty_manager


class _SkillReplayWorker(QThread):
    """Deterministically replay a skill's Cached Trajectory off the Qt main thread."""

    replay_completed = Signal(dict)
    replay_failed = Signal(str)

    def __init__(
        self,
        skill_name: str,
        *,
        config_dir: Optional[Any] = None,
        pty_manager: Any = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._skill_name = skill_name
        self._config_dir = config_dir
        self._pty_manager = pty_manager

    def run(self) -> None:
        try:
            res = replay_cached_trajectory(
                self._skill_name,
                config_dir=self._config_dir,
                pty_manager=self._pty_manager,
            )
            self.replay_completed.emit(res)
        except Exception as exc:
            self.replay_failed.emit(str(exc))


class _RoutineRunWorker(QThread):
    """Execute a scheduled SKILL.md routine off the Qt main thread."""

    run_completed = Signal(dict)
    run_failed = Signal(str)

    def __init__(
        self,
        routine_id: str,
        *,
        config_dir: Optional[Any] = None,
        orchestrator: Any = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._routine_id = routine_id
        self._config_dir = config_dir
        self._orchestrator = orchestrator

    def run(self) -> None:
        try:
            runner = SkillRoutineRunner(
                config_dir=self._config_dir,
                orchestrator=self._orchestrator,
            )
            result = asyncio.run(runner.run_routine(self._routine_id))
            self.run_completed.emit(result)
        except Exception as exc:
            self.run_failed.emit(str(exc))


class _RoutineDueWorker(QThread):
    """Execute all due SKILL.md routines off the Qt main thread."""

    run_completed = Signal(list)
    run_failed = Signal(str)

    def __init__(
        self,
        *,
        config_dir: Optional[Any] = None,
        orchestrator: Any = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._config_dir = config_dir
        self._orchestrator = orchestrator

    def run(self) -> None:
        try:
            runner = SkillRoutineRunner(
                config_dir=self._config_dir,
                orchestrator=self._orchestrator,
            )
            results = asyncio.run(runner.run_due())
            self.run_completed.emit(list(results))
        except Exception as exc:
            self.run_failed.emit(str(exc))


class _PTYOpenWorker(QThread):
    """Open a live PTY session off the Qt main thread."""

    open_completed = Signal(dict)
    open_failed = Signal(str)

    def __init__(
        self,
        pty_manager: Any,
        command: str,
        args: Optional[list[str]] = None,
        *,
        name: Optional[str] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._pty_manager = pty_manager
        self._command = command
        self._args = list(args) if args is not None else None
        self._name = name

    def run(self) -> None:
        try:
            result = self._pty_manager.open_session_sync(
                self._command,
                args=self._args,
                name=self._name,
            )
            self.open_completed.emit(dict(result or {}))
        except Exception as exc:
            self.open_failed.emit(str(exc))


class _PTYSendWorker(QThread):
    """Send text or control keystrokes to a live PTY session off the Qt main thread."""

    send_completed = Signal(dict)
    send_failed = Signal(str)

    def __init__(
        self,
        pty_manager: Any,
        session_id: str,
        *,
        text: Optional[str] = None,
        keys: Optional[list[str]] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._pty_manager = pty_manager
        self._session_id = session_id
        self._text = text
        self._keys = list(keys) if keys is not None else None

    def run(self) -> None:
        try:
            result = self._pty_manager.send_sync(
                self._session_id,
                text=self._text,
                keys=self._keys,
            )
            self.send_completed.emit(dict(result or {}))
        except Exception as exc:
            self.send_failed.emit(str(exc))


class _MCPProbeWorker(QThread):
    """Probe configured stdio MCP servers off the Qt main thread."""

    probe_completed = Signal(list)
    probe_failed = Signal(str)

    def __init__(
        self,
        config_obj: Any,
        server_name: Optional[str] = None,
        timeout: float = 5.0,
        *,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._config_obj = config_obj
        self._server_name = server_name
        self._timeout = timeout

    def run(self) -> None:
        try:
            from zelyr.tools.mcp_client import probe_mcp_servers

            results = probe_mcp_servers(
                self._config_obj,
                server_name=self._server_name,
                timeout=self._timeout,
            )
            self.probe_completed.emit(list(results or []))
        except Exception as exc:
            self.probe_failed.emit(str(exc))


class SkillsMemoryDrawer(QFrame):
    pty_sessions_changed = Signal()
    routines_changed = Signal()
    mcp_servers_changed = Signal()
    context_changed = Signal()

    def __init__(
        self,
        parent: Optional[QWidget] = None,
        *,
        config_dir: Optional[Any] = None,
        orchestrator: Any = None,
        pty_manager: Any = None,
    ):
        super().__init__(parent)
        self.setObjectName("skillsMemoryDrawer")
        self.setMinimumWidth(0)
        self.setMaximumWidth(0)
        self.config_dir = config_dir
        self.memory = UserMemory(config_dir=config_dir)
        self.skills = SkillEngine(config_dir=config_dir)
        self.routine_store = SkillRoutineStore(config_dir=config_dir)
        self._pty_manager = pty_manager if pty_manager is not None else get_default_pty_manager()
        self._orchestrator = orchestrator
        self._routine_workers: list[QThread] = []
        self._pty_open_workers: list[_PTYOpenWorker] = []
        self._pty_send_workers: list[_PTYSendWorker] = []
        self._mcp_probe_workers: list[_MCPProbeWorker] = []
        self._mcp_probe_cache: dict[str, dict[str, Any]] = {}
        self._drawer_closed = False
        self.pty_refresh_timer = QTimer(self)
        self.pty_refresh_timer.setInterval(1000)
        self.pty_refresh_timer.timeout.connect(self.refresh_pty_sessions)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 18, 18, 18)
        layout.setSpacing(12)
        header = QHBoxLayout()
        title = QLabel("Skills & Memory")
        title.setObjectName("drawerTitle")
        header.addWidget(title)
        header.addStretch()
        close_btn = QPushButton("✕")
        close_btn.setObjectName("drawerCloseBtn")
        close_btn.clicked.connect(self.close_drawer)
        header.addWidget(close_btn)
        layout.addLayout(header)

        self.recall_search_input = QLineEdit()
        self.recall_search_input.setObjectName("recallSearchInput")
        self.recall_search_input.setPlaceholderText("Search MEMORY.md, skills, and past sessions…")
        self.recall_search_input.textChanged.connect(self._run_recall_search)
        layout.addWidget(self.recall_search_input)

        self.recall_results = QListWidget()
        self.recall_results.setObjectName("quickRecallResultsList")
        self.recall_results.setMaximumHeight(150)
        self.recall_results.setVisible(False)
        layout.addWidget(self.recall_results)

        self.tabs = QTabWidget()
        self.tabs.setObjectName("drawerTabs")
        layout.addWidget(self.tabs, 1)

        memory_page = QWidget()
        memory_layout = QVBoxLayout(memory_page)
        memory_layout.setContentsMargins(0, 8, 0, 0)
        budget_row = QHBoxLayout()
        self.memory_budget_label = QLabel()
        self.memory_budget_label.setObjectName("memoryBudgetLabel")
        self.memory_budget_label.setWordWrap(True)
        budget_row.addWidget(self.memory_budget_label, 1)
        self.memory_compact_btn = QPushButton("Compact")
        self.memory_compact_btn.setObjectName("memoryCompactBtn")
        self.memory_compact_btn.setToolTip("Deduplicate and trim MEMORY.md to the 2,000-char budget")
        self.memory_compact_btn.clicked.connect(self._compact_memory)
        budget_row.addWidget(self.memory_compact_btn)
        memory_layout.addLayout(budget_row)
        self.memory_edit = QPlainTextEdit()
        self.memory_edit.setObjectName("memoryEditor")
        self.memory_edit.setPlainText(self.memory.read())
        memory_layout.addWidget(self.memory_edit, 1)
        save_btn = QPushButton("Save MEMORY.md")
        save_btn.setObjectName("drawerPrimaryBtn")
        save_btn.clicked.connect(self._save_memory)
        memory_layout.addWidget(save_btn)
        self.tabs.addTab(memory_page, "MEMORY.md")
        self._refresh_memory_budget()

        skills_page = QWidget()
        skills_outer = QVBoxLayout(skills_page)
        skills_outer.setContentsMargins(0, 8, 0, 0)
        skills_outer.setSpacing(8)

        skill_create_row = QHBoxLayout()
        skill_create_row.setSpacing(6)
        self.skill_name_input = QLineEdit()
        self.skill_name_input.setObjectName("skillNameInput")
        self.skill_name_input.setPlaceholderText("New skill name (e.g. deploy-check)...")
        self.skill_name_input.returnPressed.connect(lambda: self.create_skill_from_inputs())
        skill_create_row.addWidget(self.skill_name_input, 1)
        self.skill_desc_input = QLineEdit()
        self.skill_desc_input.setObjectName("skillDescInput")
        self.skill_desc_input.setPlaceholderText("Optional description...")
        self.skill_desc_input.returnPressed.connect(lambda: self.create_skill_from_inputs())
        skill_create_row.addWidget(self.skill_desc_input, 1)
        self.skill_new_btn = QPushButton("+ New Skill")
        self.skill_new_btn.setObjectName("skillNewBtn")
        self.skill_new_btn.clicked.connect(lambda _checked=False: self.create_skill_from_inputs())
        skill_create_row.addWidget(self.skill_new_btn)
        skills_outer.addLayout(skill_create_row)

        skills_layout = QHBoxLayout()
        self.skill_list = QListWidget()
        self.skill_list.setObjectName("skillList")
        self.skill_list.currentTextChanged.connect(self._show_skill)
        skills_layout.addWidget(self.skill_list, 1)
        self.skill_view = QTextBrowser()
        self.skill_view.setObjectName("skillView")
        self.skill_view.setOpenExternalLinks(False)
        skills_layout.addWidget(self.skill_view, 2)
        skills_outer.addLayout(skills_layout, 1)

        self.skill_trajectory_label = QLabel("")
        self.skill_trajectory_label.setObjectName("skillTrajectoryLabel")
        skills_outer.addWidget(self.skill_trajectory_label)

        skill_action_row = QHBoxLayout()
        self.skill_status_label = QLabel("")
        self.skill_status_label.setObjectName("skillStatusLabel")
        self.skill_status_label.setWordWrap(True)
        skill_action_row.addWidget(self.skill_status_label, 1)
        self.skill_replay_btn = QPushButton("Replay Trajectory")
        self.skill_replay_btn.setObjectName("skillReplayBtn")
        self.skill_replay_btn.clicked.connect(lambda _checked=False: self.replay_selected_skill())
        skill_action_row.addWidget(self.skill_replay_btn)
        self.skill_audit_btn = QPushButton("Audit Policy")
        self.skill_audit_btn.setObjectName("skillAuditBtn")
        self.skill_audit_btn.clicked.connect(lambda _checked=False: self.audit_selected_skill())
        skill_action_row.addWidget(self.skill_audit_btn)
        self.skill_export_btn = QPushButton("Export Skill")
        self.skill_export_btn.setObjectName("skillExportBtn")
        self.skill_export_btn.clicked.connect(lambda _checked=False: self.export_selected_skill())
        skill_action_row.addWidget(self.skill_export_btn)
        self.skill_import_btn = QPushButton("Import Skill...")
        self.skill_import_btn.setObjectName("skillImportBtn")
        self.skill_import_btn.clicked.connect(lambda _checked=False: self.import_skill_from_path())
        skill_action_row.addWidget(self.skill_import_btn)
        self.skill_save_btn = QPushButton("Save Skill")
        self.skill_save_btn.setObjectName("skillSaveBtn")
        self.skill_save_btn.clicked.connect(lambda _checked=False: self.save_selected_skill())
        skill_action_row.addWidget(self.skill_save_btn)
        self.skill_schedule_btn = QPushButton("Schedule \u2192")
        self.skill_schedule_btn.setObjectName("skillScheduleBtn")
        self.skill_schedule_btn.clicked.connect(lambda _checked=False: self.schedule_selected_skill())
        skill_action_row.addWidget(self.skill_schedule_btn)
        self.skill_remove_btn = QPushButton("Delete Skill")
        self.skill_remove_btn.setObjectName("skillRemoveBtn")
        self.skill_remove_btn.clicked.connect(lambda _checked=False: self.remove_selected_skill())
        skill_action_row.addWidget(self.skill_remove_btn)
        skills_outer.addLayout(skill_action_row)
        self.tabs.addTab(skills_page, "Skills")

        routines_page = QWidget()
        routines_layout = QVBoxLayout(routines_page)
        routines_layout.setContentsMargins(0, 8, 0, 0)
        routines_layout.setSpacing(8)

        routine_create_row = QHBoxLayout()
        routine_create_row.setSpacing(6)
        self.routine_skill_combo = QComboBox()
        self.routine_skill_combo.setObjectName("routineSkillCombo")
        self.routine_skill_combo.setMinimumWidth(110)
        routine_create_row.addWidget(self.routine_skill_combo, 1)
        self.routine_schedule_input = QLineEdit()
        self.routine_schedule_input.setObjectName("routineScheduleInput")
        self.routine_schedule_input.setPlaceholderText("every 1h or daily 09:00")
        routine_create_row.addWidget(self.routine_schedule_input, 1)
        self.routine_add_btn = QPushButton("Add Routine")
        self.routine_add_btn.setObjectName("routineAddBtn")
        self.routine_add_btn.clicked.connect(self.add_routine_from_inputs)
        routine_create_row.addWidget(self.routine_add_btn)
        routines_layout.addLayout(routine_create_row)

        self.routine_list = QListWidget()
        self.routine_list.setObjectName("routineList")
        self.routine_list.currentRowChanged.connect(self._on_routine_selection_changed)
        routines_layout.addWidget(self.routine_list, 1)

        self.routine_status_label = QLabel("")
        self.routine_status_label.setObjectName("routineStatusLabel")
        self.routine_status_label.setWordWrap(True)
        routines_layout.addWidget(self.routine_status_label)

        routine_btn_row = QHBoxLayout()
        self.routine_toggle_btn = QPushButton("Pause")
        self.routine_toggle_btn.setObjectName("routineToggleBtn")
        self.routine_toggle_btn.clicked.connect(self.toggle_selected_routine)
        routine_btn_row.addWidget(self.routine_toggle_btn)

        self.routine_run_btn = QPushButton("Run Now")
        self.routine_run_btn.setObjectName("routineRunBtn")
        self.routine_run_btn.clicked.connect(self.run_selected_routine)
        routine_btn_row.addWidget(self.routine_run_btn)

        self.routine_run_due_btn = QPushButton("Run Due Now")
        self.routine_run_due_btn.setObjectName("routineRunDueBtn")
        self.routine_run_due_btn.clicked.connect(lambda _checked=False: self.run_due_routines())
        routine_btn_row.addWidget(self.routine_run_due_btn)

        self.routine_remove_btn = QPushButton("Remove")
        self.routine_remove_btn.setObjectName("routineRemoveBtn")
        self.routine_remove_btn.clicked.connect(self.remove_selected_routine)
        routine_btn_row.addWidget(self.routine_remove_btn)
        routines_layout.addLayout(routine_btn_row)

        history_header_row = QHBoxLayout()
        history_label = QLabel("Execution History")
        history_label.setObjectName("routineHistoryLabel")
        history_header_row.addWidget(history_label, 1)
        self.routine_history_refresh_btn = QPushButton("Refresh History")
        self.routine_history_refresh_btn.setObjectName("routineHistoryRefreshBtn")
        self.routine_history_refresh_btn.clicked.connect(
            lambda _checked=False: self.refresh_routines()
        )
        history_header_row.addWidget(self.routine_history_refresh_btn)
        self.routine_history_clear_btn = QPushButton("Clear History")
        self.routine_history_clear_btn.setObjectName("routineHistoryClearBtn")
        self.routine_history_clear_btn.clicked.connect(
            lambda _checked=False: self.clear_routine_history_logs()
        )
        history_header_row.addWidget(self.routine_history_clear_btn)
        routines_layout.addLayout(history_header_row)

        self.routine_history_list = QListWidget()
        self.routine_history_list.setObjectName("routineHistoryList")
        routines_layout.addWidget(self.routine_history_list, 1)

        self.tabs.addTab(routines_page, "Routines")

        pty_page = QWidget()
        pty_layout = QVBoxLayout(pty_page)
        pty_layout.setContentsMargins(0, 8, 0, 0)
        pty_layout.setSpacing(8)
        pty_launch_row = QHBoxLayout()
        self.pty_command_input = QLineEdit()
        self.pty_command_input.setObjectName("ptyCommandInput")
        self.pty_command_input.setPlaceholderText("Command to open in PTY (e.g. python3 -i or sh)...")
        self.pty_command_input.returnPressed.connect(self.open_pty_from_input)
        pty_launch_row.addWidget(self.pty_command_input, 1)
        self.pty_open_btn = QPushButton("Open PTY")
        self.pty_open_btn.setObjectName("ptyOpenBtn")
        self.pty_open_btn.clicked.connect(lambda _checked=False: self.open_pty_from_input())
        pty_launch_row.addWidget(self.pty_open_btn)
        pty_layout.addLayout(pty_launch_row)
        self.pty_session_list = QListWidget()
        self.pty_session_list.setObjectName("ptySessionList")
        self.pty_session_list.currentRowChanged.connect(self._on_pty_selection_changed)
        pty_layout.addWidget(self.pty_session_list, 1)
        self.pty_screen_preview = QPlainTextEdit()
        self.pty_screen_preview.setObjectName("ptyScreenPreview")
        self.pty_screen_preview.setReadOnly(True)
        self.pty_screen_preview.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        pty_layout.addWidget(self.pty_screen_preview, 2)
        pty_input_row = QHBoxLayout()
        self.pty_send_input = QLineEdit()
        self.pty_send_input.setObjectName("ptySendInput")
        self.pty_send_input.setPlaceholderText("Send command or text to PTY (Enter sends newline)...")
        self.pty_send_input.returnPressed.connect(lambda: self.send_selected_pty_input())
        pty_input_row.addWidget(self.pty_send_input, 1)
        self.pty_send_btn = QPushButton("Send")
        self.pty_send_btn.setObjectName("ptySendBtn")
        self.pty_send_btn.clicked.connect(lambda _checked=False: self.send_selected_pty_input())
        pty_input_row.addWidget(self.pty_send_btn)
        self.pty_key_enter_btn = QPushButton("Enter")
        self.pty_key_enter_btn.setObjectName("ptyKeyEnterBtn")
        self.pty_key_enter_btn.clicked.connect(lambda _checked=False: self.send_selected_pty_keys(["Enter"]))
        pty_input_row.addWidget(self.pty_key_enter_btn)
        self.pty_key_ctrl_c_btn = QPushButton("Ctrl+C")
        self.pty_key_ctrl_c_btn.setObjectName("ptyKeyCtrlCBtn")
        self.pty_key_ctrl_c_btn.clicked.connect(lambda _checked=False: self.send_selected_pty_keys(["Ctrl+C"]))
        pty_input_row.addWidget(self.pty_key_ctrl_c_btn)
        self.pty_key_esc_btn = QPushButton("Esc")
        self.pty_key_esc_btn.setObjectName("ptyKeyEscBtn")
        self.pty_key_esc_btn.clicked.connect(lambda _checked=False: self.send_selected_pty_keys(["Esc"]))
        pty_input_row.addWidget(self.pty_key_esc_btn)
        self.pty_key_combo = QComboBox()
        self.pty_key_combo.setObjectName("ptyKeyCombo")
        self.pty_key_combo.addItems(
            [
                "Tab",
                "Up",
                "Down",
                "Left",
                "Right",
                "PgUp",
                "PgDn",
                "Home",
                "End",
                "Backspace",
                "Delete",
                "Ctrl+D",
                "Ctrl+Z",
                "Ctrl+L",
            ]
        )
        pty_input_row.addWidget(self.pty_key_combo)
        self.pty_send_key_btn = QPushButton("Send Key")
        self.pty_send_key_btn.setObjectName("ptySendKeyBtn")
        self.pty_send_key_btn.clicked.connect(lambda _checked=False: self.send_selected_pty_picker_key())
        pty_input_row.addWidget(self.pty_send_key_btn)
        pty_layout.addLayout(pty_input_row)
        self.pty_status_label = QLabel("")
        self.pty_status_label.setObjectName("ptyStatusLabel")
        self.pty_status_label.setWordWrap(True)
        pty_layout.addWidget(self.pty_status_label)
        pty_btn_row = QHBoxLayout()
        self.pty_refresh_btn = QPushButton("Refresh")
        self.pty_refresh_btn.setObjectName("ptyRefreshBtn")
        self.pty_refresh_btn.clicked.connect(lambda _checked=False: self.refresh_pty_sessions())
        pty_btn_row.addWidget(self.pty_refresh_btn)
        self.pty_auto_refresh_check = QCheckBox("Auto-Refresh")
        self.pty_auto_refresh_check.setObjectName("ptyAutoRefreshCheck")
        self.pty_auto_refresh_check.toggled.connect(lambda _checked=False: self._sync_pty_autorefresh_timer())
        pty_btn_row.addWidget(self.pty_auto_refresh_check)
        self.pty_export_btn = QPushButton("Export Log")
        self.pty_export_btn.setObjectName("ptyExportBtn")
        self.pty_export_btn.clicked.connect(lambda _checked=False: self.export_selected_pty_session())
        pty_btn_row.addWidget(self.pty_export_btn)
        self.pty_learn_btn = QPushButton("Save as Skill")
        self.pty_learn_btn.setObjectName("ptyLearnBtn")
        self.pty_learn_btn.clicked.connect(lambda _checked=False: self.learn_selected_pty_session())
        pty_btn_row.addWidget(self.pty_learn_btn)
        self.pty_learn_schedule_btn = QPushButton("Save & Schedule →")
        self.pty_learn_schedule_btn.setObjectName("ptyLearnScheduleBtn")
        self.pty_learn_schedule_btn.clicked.connect(
            lambda _checked=False: self.learn_and_schedule_selected_pty_session()
        )
        pty_btn_row.addWidget(self.pty_learn_schedule_btn)
        self.pty_close_btn = QPushButton("Close Session")
        self.pty_close_btn.setObjectName("ptyCloseBtn")
        self.pty_close_btn.clicked.connect(lambda _checked=False: self.close_selected_pty_session())
        pty_btn_row.addWidget(self.pty_close_btn)
        self.pty_close_all_btn = QPushButton("Close All")
        self.pty_close_all_btn.setObjectName("ptyCloseAllBtn")
        self.pty_close_all_btn.clicked.connect(lambda _checked=False: self.close_all_pty_sessions())
        pty_btn_row.addWidget(self.pty_close_all_btn)
        pty_layout.addLayout(pty_btn_row)
        self.tabs.addTab(pty_page, "Terminals (PTY)")

        mcp_page = QWidget()
        mcp_layout = QVBoxLayout(mcp_page)
        mcp_layout.setContentsMargins(0, 8, 0, 0)
        mcp_layout.setSpacing(8)
        mcp_form_row1 = QHBoxLayout()
        self.mcp_name_input = QLineEdit()
        self.mcp_name_input.setObjectName("mcpNameInput")
        self.mcp_name_input.setPlaceholderText("Server name (e.g. git)")
        mcp_form_row1.addWidget(self.mcp_name_input, 1)
        self.mcp_command_input = QLineEdit()
        self.mcp_command_input.setObjectName("mcpCommandInput")
        self.mcp_command_input.setPlaceholderText("Command (e.g. uvx)")
        mcp_form_row1.addWidget(self.mcp_command_input, 1)
        mcp_layout.addLayout(mcp_form_row1)

        mcp_form_row2 = QHBoxLayout()
        self.mcp_args_input = QLineEdit()
        self.mcp_args_input.setObjectName("mcpArgsInput")
        self.mcp_args_input.setPlaceholderText("Args (optional, e.g. mcp-server-git)")
        mcp_form_row2.addWidget(self.mcp_args_input, 1)
        self.mcp_add_btn = QPushButton("+ Add Server")
        self.mcp_add_btn.setObjectName("mcpAddBtn")
        self.mcp_add_btn.clicked.connect(lambda _checked=False: self.add_mcp_server_from_inputs())
        mcp_form_row2.addWidget(self.mcp_add_btn)
        mcp_layout.addLayout(mcp_form_row2)

        self.mcp_server_list = QListWidget()
        self.mcp_server_list.setObjectName("mcpServerList")
        self.mcp_server_list.currentRowChanged.connect(lambda _row: self._sync_mcp_controls())
        mcp_layout.addWidget(self.mcp_server_list, 1)
        self.mcp_probe_output = QPlainTextEdit()
        self.mcp_probe_output.setObjectName("mcpProbeOutput")
        self.mcp_probe_output.setReadOnly(True)
        self.mcp_probe_output.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.mcp_probe_output.setPlaceholderText("Run Probe Selected or Probe All to inspect MCP tools...")
        mcp_layout.addWidget(self.mcp_probe_output, 2)
        self.mcp_status_label = QLabel("")
        self.mcp_status_label.setObjectName("mcpStatusLabel")
        self.mcp_status_label.setWordWrap(True)
        mcp_layout.addWidget(self.mcp_status_label)
        mcp_btn_row = QHBoxLayout()
        self.mcp_probe_btn = QPushButton("Probe Selected")
        self.mcp_probe_btn.setObjectName("mcpProbeBtn")
        self.mcp_probe_btn.clicked.connect(lambda _checked=False: self.probe_selected_mcp_server())
        mcp_btn_row.addWidget(self.mcp_probe_btn)
        self.mcp_probe_all_btn = QPushButton("Probe All")
        self.mcp_probe_all_btn.setObjectName("mcpProbeAllBtn")
        self.mcp_probe_all_btn.clicked.connect(lambda _checked=False: self.probe_all_mcp_servers())
        mcp_btn_row.addWidget(self.mcp_probe_all_btn)
        self.mcp_refresh_btn = QPushButton("Refresh")
        self.mcp_refresh_btn.setObjectName("mcpRefreshBtn")
        self.mcp_refresh_btn.clicked.connect(lambda _checked=False: self.refresh_mcp_servers())
        mcp_btn_row.addWidget(self.mcp_refresh_btn)
        self.mcp_remove_btn = QPushButton("Remove Server")
        self.mcp_remove_btn.setObjectName("mcpRemoveBtn")
        self.mcp_remove_btn.clicked.connect(lambda _checked=False: self.remove_selected_mcp_server())
        mcp_btn_row.addWidget(self.mcp_remove_btn)
        mcp_layout.addLayout(mcp_btn_row)
        self.tabs.addTab(mcp_page, "MCP Servers")

        recall_page = QWidget()
        recall_layout = QVBoxLayout(recall_page)
        recall_layout.setContentsMargins(0, 8, 0, 0)
        recall_layout.setSpacing(8)
        recall_bar = QHBoxLayout()
        recall_bar.setSpacing(6)
        self.recall_query_input = QLineEdit()
        self.recall_query_input.setObjectName("recallQueryInput")
        self.recall_query_input.setPlaceholderText(
            "Search MEMORY.md, skills, and session history..."
        )
        self.recall_query_input.returnPressed.connect(lambda: self.run_recall_tab_search())
        recall_bar.addWidget(self.recall_query_input, 1)
        self.recall_search_btn = QPushButton("Search")
        self.recall_search_btn.setObjectName("recallSearchBtn")
        self.recall_search_btn.clicked.connect(lambda _checked=False: self.run_recall_tab_search())
        recall_bar.addWidget(self.recall_search_btn)
        recall_layout.addLayout(recall_bar)

        self.recall_tab_results = QListWidget()
        self.recall_tab_results.setObjectName("recallResultsList")
        self.recall_tab_results.currentRowChanged.connect(
            lambda _row: self._on_recall_tab_selection_changed()
        )
        self.recall_tab_results.itemActivated.connect(self._on_recall_result_activated)
        self.recall_tab_results.itemDoubleClicked.connect(self._on_recall_result_activated)
        recall_layout.addWidget(self.recall_tab_results, 1)

        self.recall_preview = QPlainTextEdit()
        self.recall_preview.setObjectName("recallPreview")
        self.recall_preview.setReadOnly(True)
        self.recall_preview.setPlaceholderText("Select a recall match to preview its full passage...")
        recall_layout.addWidget(self.recall_preview, 2)
        self.tabs.addTab(recall_page, "Recall")

        self.refresh_skills()
        self.refresh_routines()
        self.refresh_pty_sessions()
        self.refresh_mcp_servers()
        self._reset_recall_tab()

        self.anim = QPropertyAnimation(self, b"maximumWidth")
        self.anim.setDuration(0 if os.environ.get("ZELYR_GUI_LOW_VRAM") == "1" else 240)
        self.anim.setEasingCurve(QEasingCurve.Type.InOutQuart)

    def _refresh_memory_budget(self) -> None:
        """Render MEMORY.md usage and highlight when the 2,000-char cap is near."""
        try:
            stats = get_memory_budget_stats(self.memory.config_dir)
            text = format_memory_budget(stats)
            near_limit = bool(stats.get("near_limit"))
        except Exception:
            text = "Memory: unavailable"
            near_limit = False
        self.memory_budget_label.setText(text)
        self.memory_budget_label.setProperty("status", "danger" if near_limit else "ok")
        self.memory_budget_label.setStyleSheet(
            "color: #f7768e; font-weight: bold;" if near_limit else "color: #9ece6a;"
        )

    def _save_memory(self) -> None:
        memory = self.memory_edit.toPlainText()
        self.memory.path.parent.mkdir(parents=True, exist_ok=True)
        self.memory.path.write_text(memory, encoding="utf-8")
        self._refresh_memory_budget()
        self.context_changed.emit()

    def _run_recall_search(self, text: str) -> None:
        """Live-search MEMORY.md, skills, and FTS5 sessions into the results list."""
        query = str(text or "").strip()
        self.recall_results.clear()
        if not query:
            self.recall_results.setVisible(False)
            return
        try:
            hits = search_local_knowledge(
                query,
                config_dir=self.memory.config_dir,
                limit=20,
            )
        except Exception:
            hits = []
        self.recall_results.setVisible(True)
        if not hits:
            self.recall_results.addItem(f"No matches for '{query}'")
            return
        for hit in hits:
            label = (
                f"[{str(hit.get('source', '')).upper()}] "
                f"{hit.get('title', '')} — {hit.get('snippet', '')}"
            )
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, hit.get("location", ""))
            self.recall_results.addItem(item)

    def _compact_memory(self) -> None:
        """Compact MEMORY.md deterministically, then refresh editor and budget."""
        try:
            compact_memory_file(self.memory.config_dir)
        except Exception:
            pass
        self.memory_edit.setPlainText(self.memory.read())
        self._refresh_memory_budget()
        self.context_changed.emit()

    def _selected_skill_name(self) -> str:
        item = self.skill_list.currentItem()
        return item.text().strip() if item is not None else ""

    def refresh_skills(self, select_name: Optional[str] = None) -> None:
        target = select_name if select_name is not None else self._selected_skill_name()
        self.skill_list.blockSignals(True)
        self.skill_list.clear()
        names: list[str] = []
        for skill in self.skills.list_skills():
            self.skill_list.addItem(skill.name)
            names.append(skill.name)
        self.skill_list.blockSignals(False)

        if names:
            row = 0
            if target:
                for idx, sname in enumerate(names):
                    if sname.lower() == target.strip().lower():
                        row = idx
                        break
            self.skill_list.setCurrentRow(row)
            self._show_skill(names[row])
        else:
            self._show_skill("")

        combo = getattr(self, "routine_skill_combo", None)
        if combo is not None:
            previous = combo.currentText()
            combo.blockSignals(True)
            combo.clear()
            combo.addItems(names)
            if previous:
                index = combo.findText(previous)
                if index >= 0:
                    combo.setCurrentIndex(index)
            combo.blockSignals(False)

    def create_skill_from_inputs(self) -> Optional[Path]:
        """Scaffold a new `SKILL.md` playbook from `skillNameInput` / `skillDescInput`."""
        from zelyr.engine.skills_and_memory import create_skill_template

        raw_name = self.skill_name_input.text().strip() if hasattr(self, "skill_name_input") else ""
        raw_desc = self.skill_desc_input.text().strip() if hasattr(self, "skill_desc_input") else ""
        try:
            created = create_skill_template(
                raw_name,
                description=raw_desc,
                config_dir=self.config_dir,
            )
        except Exception as exc:
            if hasattr(self, "skill_status_label"):
                self.skill_status_label.setProperty("status", "danger")
                self.skill_status_label.style().unpolish(self.skill_status_label)
                self.skill_status_label.style().polish(self.skill_status_label)
                self.skill_status_label.setText(f"✗ {exc}")
            return None

        slug = created.parent.name
        if hasattr(self, "skill_name_input"):
            self.skill_name_input.clear()
        if hasattr(self, "skill_desc_input"):
            self.skill_desc_input.clear()
        self.refresh_skills(select_name=slug)
        if hasattr(self, "skill_status_label"):
            self.skill_status_label.setProperty("status", "ok")
            self.skill_status_label.style().unpolish(self.skill_status_label)
            self.skill_status_label.style().polish(self.skill_status_label)
            self.skill_status_label.setText(f"✓ Created skill '{slug}' -> {created}")
        self.context_changed.emit()
        return created

    def remove_selected_skill(self) -> bool:
        """Delete the selected user `SKILL.md` playbook via `remove_skill()`."""
        from zelyr.engine.skills_and_memory import remove_skill

        slug = self._selected_skill_name()
        if not slug:
            if hasattr(self, "skill_status_label"):
                self.skill_status_label.setText("No skill selected.")
            return False

        removed = remove_skill(slug, config_dir=self.config_dir)
        if not removed:
            if hasattr(self, "skill_status_label"):
                self.skill_status_label.setProperty("status", "danger")
                self.skill_status_label.style().unpolish(self.skill_status_label)
                self.skill_status_label.style().polish(self.skill_status_label)
                self.skill_status_label.setText(f"Cannot remove built-in or missing skill '{slug}'.")
            return False

        self.refresh_skills()
        if self.skill_list.count() == 0:
            self.skill_view.clear()
        if hasattr(self, "skill_status_label"):
            self.skill_status_label.setProperty("status", "ok")
            self.skill_status_label.style().unpolish(self.skill_status_label)
            self.skill_status_label.style().polish(self.skill_status_label)
            self.skill_status_label.setText(f"✓ Removed skill '{slug}'.")
        self.context_changed.emit()
        return True

    def _is_user_owned_skill(self, skill: Any) -> bool:
        """Return True only when `skill.path` is a non-symlink SKILL.md inside `<config_dir>/skills/`."""
        if skill is None:
            return False
        path = getattr(skill, "path", None)
        if path is None:
            return False
        try:
            skill_path = Path(path)
            if not skill_path.is_file() or skill_path.is_symlink():
                return False
            resolved_path = skill_path.resolve()
            skills_root = self.skills.user_dir.resolve()
            return resolved_path.parent.parent == skills_root and resolved_path.name == "SKILL.md"
        except OSError:
            return False

    def save_selected_skill(self) -> bool:
        """Atomically persist `skillView` edits to a user-owned SKILL.md file (`0o600`)."""
        from zelyr.engine.skills_and_memory import _atomic_write_private_text

        slug = self._selected_skill_name()
        if not slug:
            if hasattr(self, "skill_status_label"):
                self.skill_status_label.setText("No skill selected.")
            return False

        skill = self.skills.get_skill(slug)
        if skill is None:
            if hasattr(self, "skill_status_label"):
                self.skill_status_label.setProperty("status", "danger")
                self.skill_status_label.style().unpolish(self.skill_status_label)
                self.skill_status_label.style().polish(self.skill_status_label)
                self.skill_status_label.setText(f"✗ Skill '{slug}' not found.")
            return False

        if not self._is_user_owned_skill(skill):
            if hasattr(self, "skill_status_label"):
                self.skill_status_label.setProperty("status", "danger")
                self.skill_status_label.style().unpolish(self.skill_status_label)
                self.skill_status_label.style().polish(self.skill_status_label)
                self.skill_status_label.setText(
                    f"✗ Cannot modify read-only or built-in skill '{skill.name}'."
                )
            return False

        content = self.skill_view.toPlainText()
        if not content.strip():
            if hasattr(self, "skill_status_label"):
                self.skill_status_label.setProperty("status", "danger")
                self.skill_status_label.style().unpolish(self.skill_status_label)
                self.skill_status_label.style().polish(self.skill_status_label)
                self.skill_status_label.setText("✗ Skill content cannot be empty.")
            return False

        _atomic_write_private_text(skill.path.resolve(), content, prefix=".skill")
        saved_slug = skill.name
        self.refresh_skills(select_name=saved_slug)
        if hasattr(self, "skill_status_label"):
            self.skill_status_label.setProperty("status", "ok")
            self.skill_status_label.style().unpolish(self.skill_status_label)
            self.skill_status_label.style().polish(self.skill_status_label)
            self.skill_status_label.setText(f"✓ Saved skill '{saved_slug}'.")
        self.context_changed.emit()
        return True

    def schedule_selected_skill(self) -> bool:
        """Jump to the Routines tab with the selected skill pre-selected and input focused."""
        slug = self._selected_skill_name()
        if not slug and hasattr(self, "routine_skill_combo"):
            slug = self.routine_skill_combo.currentText().strip()
        if not slug:
            if hasattr(self, "skill_status_label"):
                self.skill_status_label.setText("No skill selected.")
            return False

        combo = getattr(self, "routine_skill_combo", None)
        if combo is not None:
            idx = combo.findText(slug, Qt.MatchFlag.MatchFixedString)
            if idx < 0:
                self.refresh_skills(select_name=slug)
                idx = combo.findText(slug, Qt.MatchFlag.MatchFixedString)
            if idx >= 0:
                combo.setCurrentIndex(idx)

        self.select_tab("Routines")
        sched_input = getattr(self, "routine_schedule_input", None)
        if sched_input is not None:
            sched_input.setFocus()
        return True

    def _show_skill(self, name: str) -> None:
        if not name:
            self.skill_view.clear()
            self.skill_view.setReadOnly(True)
            if hasattr(self, "skill_trajectory_label"):
                self.skill_trajectory_label.setText("")
            if hasattr(self, "skill_replay_btn"):
                self.skill_replay_btn.setEnabled(False)
            if hasattr(self, "skill_audit_btn"):
                self.skill_audit_btn.setEnabled(False)
            if hasattr(self, "skill_save_btn"):
                self.skill_save_btn.setEnabled(False)
            if hasattr(self, "skill_schedule_btn"):
                self.skill_schedule_btn.setEnabled(False)
            return

        skill = self.skills.get_skill(name)
        if skill is None:
            self.skill_view.setPlainText("Skill not found.")
            self.skill_view.setReadOnly(True)
            if hasattr(self, "skill_trajectory_label"):
                self.skill_trajectory_label.setText("No cached trajectory")
            if hasattr(self, "skill_replay_btn"):
                self.skill_replay_btn.setEnabled(False)
            if hasattr(self, "skill_audit_btn"):
                self.skill_audit_btn.setEnabled(False)
            if hasattr(self, "skill_save_btn"):
                self.skill_save_btn.setEnabled(False)
            if hasattr(self, "skill_schedule_btn"):
                self.skill_schedule_btn.setEnabled(False)
            return

        writable = self._is_user_owned_skill(skill)
        if skill.path.is_file():
            try:
                raw_file = skill.path.read_text(encoding="utf-8")
            except OSError:
                raw_file = skill.prompt_block()
        else:
            raw_file = skill.prompt_block()
        raw_text = raw_file if writable else skill.prompt_block()
        traj_steps = parse_cached_trajectory(raw_file)

        self.skill_view.setPlainText(raw_text)
        self.skill_view.setReadOnly(not writable)
        if hasattr(self, "skill_trajectory_label"):
            if traj_steps:
                self.skill_trajectory_label.setText(f"Cached Trajectory: {len(traj_steps)} step(s)")
            else:
                self.skill_trajectory_label.setText("No cached trajectory")
        if hasattr(self, "skill_replay_btn"):
            self.skill_replay_btn.setEnabled(bool(traj_steps) and not getattr(self, "_skill_replay_workers", []))
        if hasattr(self, "skill_audit_btn"):
            self.skill_audit_btn.setEnabled(bool(traj_steps))
        if hasattr(self, "skill_save_btn"):
            self.skill_save_btn.setEnabled(writable)
        if hasattr(self, "skill_schedule_btn"):
            self.skill_schedule_btn.setEnabled(True)

    def replay_selected_skill(self) -> Optional[_SkillReplayWorker]:
        """Deterministically replay the selected skill's Cached Trajectory off the UI thread."""
        slug = self._selected_skill_name()
        if not slug:
            if hasattr(self, "skill_status_label"):
                self.skill_status_label.setText("No skill selected.")
            return None
        skill = self.skills.get_skill(slug)
        if skill is None:
            if hasattr(self, "skill_status_label"):
                self.skill_status_label.setText(f"Skill '{slug}' not found.")
            return None
        raw_file = skill.path.read_text(encoding="utf-8") if skill.path.is_file() else skill.prompt_block()
        if not parse_cached_trajectory(raw_file):
            if hasattr(self, "skill_status_label"):
                self.skill_status_label.setText(f"Skill '{slug}' has no cached trajectory.")
            return None

        if not hasattr(self, "_skill_replay_workers"):
            self._skill_replay_workers: list[_SkillReplayWorker] = []
        if hasattr(self, "skill_replay_btn"):
            self.skill_replay_btn.setEnabled(False)
        if hasattr(self, "skill_status_label"):
            self.skill_status_label.setText(f"Replaying '{slug}'...")

        worker = _SkillReplayWorker(
            slug,
            config_dir=self.config_dir,
            pty_manager=self._pty_manager,
            parent=self,
        )

        def _cleanup() -> None:
            if worker in self._skill_replay_workers:
                self._skill_replay_workers.remove(worker)
            if hasattr(self, "skill_replay_btn"):
                self.skill_replay_btn.setEnabled(not self._skill_replay_workers)
            worker.deleteLater()

        def _on_done(result: dict) -> None:
            _cleanup()
            status_val = str(result.get("status") or "error")
            out_snippet = str(result.get("output") or "").strip().splitlines()[0:2]
            preview = " | ".join(line.strip() for line in out_snippet if line.strip())[:160]
            if hasattr(self, "skill_status_label"):
                prop = "ok" if status_val == "ok" else "err"
                self.skill_status_label.setProperty("status", prop)
                self.skill_status_label.style().unpolish(self.skill_status_label)
                self.skill_status_label.style().polish(self.skill_status_label)
                if status_val == "ok":
                    self.skill_status_label.setText(
                        f"✓ Replayed '{slug}' ({int(result.get('steps_executed') or 0)} step(s))"
                        + (f": {preview}" if preview else ".")
                    )
                else:
                    self.skill_status_label.setText(f"✗ Replay {status_val}: {preview or 'policy/runtime failure'}")

        def _on_err(err: str) -> None:
            _cleanup()
            if hasattr(self, "skill_status_label"):
                self.skill_status_label.setProperty("status", "err")
                self.skill_status_label.style().unpolish(self.skill_status_label)
                self.skill_status_label.style().polish(self.skill_status_label)
                self.skill_status_label.setText(f"✗ Replay failed: {err}")

        worker.replay_completed.connect(_on_done)
        worker.replay_failed.connect(_on_err)
        self._skill_replay_workers.append(worker)
        worker.start()
        return worker

    def audit_selected_skill(self) -> Optional[dict]:
        """Run a synchronous dry-run ExecutionPolicyEngine audit on the selected skill's trajectory."""
        slug = self._selected_skill_name()
        if not slug:
            if hasattr(self, "skill_status_label"):
                self.skill_status_label.setText("No skill selected.")
            return None
        try:
            res = replay_cached_trajectory(slug, config_dir=self.config_dir, dry_run=True)
        except ValueError as exc:
            if hasattr(self, "skill_status_label"):
                self.skill_status_label.setProperty("status", "err")
                self.skill_status_label.style().unpolish(self.skill_status_label)
                self.skill_status_label.style().polish(self.skill_status_label)
                self.skill_status_label.setText(f"✗ {exc}")
            return None
        status_val = str(res.get("status") or "error")
        step_count = len(res.get("steps") or [])
        if hasattr(self, "skill_status_label"):
            prop = "ok" if status_val == "ok" else "err"
            self.skill_status_label.setProperty("status", prop)
            self.skill_status_label.style().unpolish(self.skill_status_label)
            self.skill_status_label.style().polish(self.skill_status_label)
            if status_val == "ok":
                self.skill_status_label.setText(f"✓ Policy OK ({step_count} step(s) allowed)")
            else:
                blocked = "; ".join(res.get("blocked_steps") or []) or str(res.get("output") or "blocked")
                self.skill_status_label.setText(f"✗ Policy Blocked: {blocked}")
        return res

    def export_selected_skill(self, output_path: Optional[str | Path] = None) -> Optional[Path]:
        """Export the selected SKILL.md playbook (0o600), prompting via QFileDialog if output_path is None."""
        slug = self._selected_skill_name()
        if not slug:
            if hasattr(self, "skill_status_label"):
                self.skill_status_label.setText("No skill selected.")
            return None
        target_path: Optional[str | Path] = output_path
        if target_path is None:
            selected_file, _ = QFileDialog.getSaveFileName(
                self,
                "Export SKILL.md Bundle",
                f"{slug}.SKILL.md",
                "Markdown Files (*.md);;All Files (*)",
            )
            if not selected_file:
                return None
            target_path = selected_file
        try:
            saved = export_skill_bundle(slug, output_path=target_path, config_dir=self.config_dir)
        except (ValueError, OSError) as exc:
            if hasattr(self, "skill_status_label"):
                self.skill_status_label.setProperty("status", "err")
                self.skill_status_label.style().unpolish(self.skill_status_label)
                self.skill_status_label.style().polish(self.skill_status_label)
                self.skill_status_label.setText(f"✗ {exc}")
            return None
        if hasattr(self, "skill_status_label"):
            self.skill_status_label.setProperty("status", "ok")
            self.skill_status_label.style().unpolish(self.skill_status_label)
            self.skill_status_label.style().polish(self.skill_status_label)
            self.skill_status_label.setText(f"✓ Exported skill '{slug}' to {saved}")
        return saved

    def import_skill_from_path(
        self,
        source_path: Optional[str | Path] = None,
        *,
        overwrite: bool = False,
    ) -> Optional[dict]:
        """Policy-audit and import a SKILL.md bundle, prompting via QFileDialog if source_path is None."""
        target_path: Optional[str | Path] = source_path
        if target_path is None:
            selected_file, _ = QFileDialog.getOpenFileName(
                self,
                "Import SKILL.md Bundle",
                "",
                "Markdown Files (*.md);;All Files (*)",
            )
            if not selected_file:
                return None
            target_path = selected_file
        try:
            res = import_skill_bundle(
                target_path,
                overwrite=overwrite,
                allow_blocked=False,
                config_dir=self.config_dir,
            )
        except (ValueError, OSError) as exc:
            if hasattr(self, "skill_status_label"):
                self.skill_status_label.setProperty("status", "err")
                self.skill_status_label.style().unpolish(self.skill_status_label)
                self.skill_status_label.style().polish(self.skill_status_label)
                self.skill_status_label.setText(f"✗ {exc}")
            return None
        imported_name = str(res["name"])
        self.refresh_skills(select_name=imported_name)
        self.context_changed.emit()
        if hasattr(self, "skill_status_label"):
            self.skill_status_label.setProperty("status", "ok")
            self.skill_status_label.style().unpolish(self.skill_status_label)
            self.skill_status_label.style().polish(self.skill_status_label)
            self.skill_status_label.setText(
                f"✓ Imported skill '{imported_name}' ({res['trajectory_steps']} step(s), policy={res['policy_status']})"
            )
        return res

    def _selected_pty_session_id(self) -> str:
        item = self.pty_session_list.currentItem()
        if item is None:
            return ""
        sid = item.data(Qt.ItemDataRole.UserRole)
        return str(sid) if sid else ""

    def _on_pty_selection_changed(self, _row: int) -> None:
        self._update_pty_preview()

    def _set_pty_input_enabled(self, enabled: bool) -> None:
        for widget_name in (
            "pty_send_input",
            "pty_send_btn",
            "pty_key_enter_btn",
            "pty_key_ctrl_c_btn",
            "pty_key_esc_btn",
            "pty_key_combo",
            "pty_send_key_btn",
        ):
            widget = getattr(self, widget_name, None)
            if widget is not None:
                widget.setEnabled(enabled)

    def _set_pty_open_enabled(self, enabled: bool) -> None:
        if hasattr(self, "pty_command_input"):
            self.pty_command_input.setEnabled(enabled)
        if hasattr(self, "pty_open_btn"):
            self.pty_open_btn.setEnabled(enabled)

    def _sync_pty_autorefresh_timer(self) -> None:
        if not hasattr(self, "pty_refresh_timer") or not hasattr(self, "pty_auto_refresh_check"):
            return
        should_run = (
            not self._drawer_closed
            and self.pty_auto_refresh_check.isChecked()
            and self.isVisible()
        )
        if should_run:
            if not self.pty_refresh_timer.isActive():
                self.pty_refresh_timer.start()
        elif self.pty_refresh_timer.isActive():
            self.pty_refresh_timer.stop()

    def open_pty_from_input(self) -> Optional[_PTYOpenWorker]:
        """Launch a new PTY session from `ptyCommandInput` off the Qt main thread."""
        from zelyr.engine.pty_sessions import parse_pty_open_command

        raw_cmd = self.pty_command_input.text().strip() if hasattr(self, "pty_command_input") else ""
        if not raw_cmd:
            self.pty_status_label.setText("Enter a command to open in PTY.")
            return None
        try:
            command_bin, command_args, session_name = parse_pty_open_command(raw_cmd)
        except ValueError as exc:
            self.pty_status_label.setText(f"✗ {exc}")
            return None

        self._set_pty_open_enabled(False)
        self.pty_status_label.setText(f"Opening {command_bin}...")
        worker = _PTYOpenWorker(
            self._pty_manager,
            command_bin,
            args=command_args,
            name=session_name,
            parent=self,
        )
        worker.open_completed.connect(self._on_pty_open_completed)
        worker.open_failed.connect(self._on_pty_open_failed)
        worker.finished.connect(
            lambda w=worker: (
                self._pty_open_workers.remove(w) if w in self._pty_open_workers else None,
                w.deleteLater(),
            )
        )
        self._pty_open_workers.append(worker)
        worker.start()
        return worker

    def _on_pty_open_completed(self, snapshot: dict) -> None:
        self._set_pty_open_enabled(True)
        if hasattr(self, "pty_command_input"):
            self.pty_command_input.clear()
        self.refresh_pty_sessions()
        if snapshot:
            sid = str(snapshot.get("session_id") or "")
            if sid:
                for index in range(self.pty_session_list.count()):
                    item = self.pty_session_list.item(index)
                    if item is not None and item.data(Qt.ItemDataRole.UserRole) == sid:
                        self.pty_session_list.blockSignals(True)
                        self.pty_session_list.setCurrentRow(index)
                        self.pty_session_list.blockSignals(False)
                        break
            self.pty_screen_preview.setPlainText(str(snapshot.get("screen_text") or ""))
            self.pty_status_label.setText(
                f"{sid or self._selected_pty_session_id()} · "
                f"{'alive' if snapshot.get('alive') else 'exited'} · "
                f"{snapshot.get('cols', 0)}x{snapshot.get('rows', 0)}"
            )

    def _on_pty_open_failed(self, err: str) -> None:
        self._set_pty_open_enabled(True)
        self.pty_status_label.setText(f"✗ {err}")

    def _start_pty_send(
        self,
        session_id: str,
        *,
        text: Optional[str] = None,
        keys: Optional[list[str]] = None,
    ) -> _PTYSendWorker:
        self._set_pty_input_enabled(False)
        self.pty_status_label.setText(f"Sending to {session_id}...")
        worker = _PTYSendWorker(
            self._pty_manager,
            session_id,
            text=text,
            keys=keys,
            parent=self,
        )
        worker.send_completed.connect(self._on_pty_send_completed)
        worker.send_failed.connect(self._on_pty_send_failed)
        worker.finished.connect(
            lambda w=worker: self._pty_send_workers.remove(w) if w in self._pty_send_workers else None
        )
        self._pty_send_workers.append(worker)
        worker.start()
        return worker

    def _on_pty_send_completed(self, snapshot: dict) -> None:
        self._set_pty_input_enabled(True)
        self.refresh_pty_sessions()
        if snapshot:
            self.pty_screen_preview.setPlainText(str(snapshot.get("screen_text") or ""))
            sid = str(snapshot.get("session_id") or self._selected_pty_session_id())
            self.pty_status_label.setText(
                f"{sid} · {'alive' if snapshot.get('alive') else 'exited'} · "
                f"{snapshot.get('cols', 0)}x{snapshot.get('rows', 0)}"
            )

    def _on_pty_send_failed(self, err: str) -> None:
        self._set_pty_input_enabled(True)
        self.pty_status_label.setText(f"✗ {err}")

    def send_selected_pty_input(self) -> Optional[_PTYSendWorker]:
        """Send text from ptySendInput (+ Enter), --key/--keys sequences, or Enter if empty."""
        sid = self._selected_pty_session_id()
        if not sid:
            self.pty_status_label.setText("No PTY session selected.")
            return None
        raw_text = self.pty_send_input.text()
        stripped = raw_text.lstrip()
        if stripped in ("--key", "--keys") or stripped.startswith(("--key ", "--key=", "--keys ", "--keys=")):
            from zelyr.engine.pty_sessions import parse_pty_send_command

            try:
                _sid, parsed_text, parsed_keys = parse_pty_send_command(f"{sid} {stripped}")
            except ValueError as exc:
                self.pty_status_label.setText(f"✗ {exc}")
                return None
            self.pty_send_input.clear()
            return self._start_pty_send(sid, text=parsed_text, keys=parsed_keys)
        if raw_text:
            self.pty_send_input.clear()
            return self._start_pty_send(sid, text=raw_text, keys=["Enter"])
        return self._start_pty_send(sid, text=None, keys=["Enter"])

    def send_selected_pty_keys(self, keys: list[str]) -> Optional[_PTYSendWorker]:
        """Send named control keys (Enter, Ctrl+C, Esc, etc.) to the selected PTY session."""
        sid = self._selected_pty_session_id()
        if not sid:
            self.pty_status_label.setText("No PTY session selected.")
            return None
        return self._start_pty_send(sid, text=None, keys=list(keys))

    def send_selected_pty_picker_key(self) -> Optional[_PTYSendWorker]:
        """Send the currently selected navigation/control key from `ptyKeyCombo`."""
        combo = getattr(self, "pty_key_combo", None)
        key_name = combo.currentText().strip() if combo is not None else ""
        if not key_name:
            self.pty_status_label.setText("Select a key to send.")
            return None
        return self.send_selected_pty_keys([key_name])

    def _update_pty_preview(self) -> None:
        sid = self._selected_pty_session_id()
        if not sid:
            self.pty_screen_preview.clear()
            self.pty_status_label.setText("No active PTY sessions.")
            return
        try:
            snapshot = self._pty_manager.read_sync(sid)
        except Exception as exc:
            self.pty_screen_preview.clear()
            self.pty_status_label.setText(f"PTY preview unavailable: {exc}")
            return
        self.pty_screen_preview.setPlainText(str(snapshot.get("screen_text") or ""))
        self.pty_status_label.setText(
            f"{sid} · {'alive' if snapshot.get('alive') else 'exited'} · "
            f"{snapshot.get('cols', 0)}x{snapshot.get('rows', 0)}"
        )

    def refresh_pty_sessions(self) -> None:
        """Reload the tracked PTY session list and refresh the selected preview."""
        if not hasattr(self, "pty_session_list"):
            return
        previous = self._selected_pty_session_id()
        try:
            sessions = self._pty_manager.list_sessions()
        except Exception as exc:
            sessions = []
            self.pty_status_label.setText(f"PTY unavailable: {exc}")
        self.pty_session_list.blockSignals(True)
        self.pty_session_list.clear()
        for session in sessions:
            sid = str(session.get("session_id") or "")
            alias = str(session.get("name") or "").strip()
            name_part = f" [{alias}]" if alias else ""
            label = (
                f"{sid}{name_part} · {session.get('command', '')} · "
                f"{'alive' if session.get('alive') else 'exited'} · "
                f"{session.get('cols', 0)}x{session.get('rows', 0)}"
            )
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, sid)
            self.pty_session_list.addItem(item)
        self.pty_session_list.blockSignals(False)
        if self.pty_session_list.count():
            row = 0
            if previous:
                for index in range(self.pty_session_list.count()):
                    if self.pty_session_list.item(index).data(Qt.ItemDataRole.UserRole) == previous:
                        row = index
                        break
            self.pty_session_list.setCurrentRow(row)
        self._update_pty_preview()
        self.pty_sessions_changed.emit()

    def export_selected_pty_session(self) -> Optional[Path]:
        """Export the selected PTY session transcript to Markdown and update the status label."""
        sid = self._selected_pty_session_id()
        if not sid:
            self.pty_status_label.setText("No PTY session selected.")
            return None
        try:
            saved = self._pty_manager.export_transcript(sid, config_dir=self.config_dir)
            self.pty_status_label.setText(f"Exported {sid} transcript to {saved}")
            return saved
        except Exception as exc:
            self.pty_status_label.setText(f"✗ {exc}")
            return None

    def learn_selected_pty_session(self) -> Optional[Path]:
        """Distill the selected PTY session into a reusable SKILL.md playbook and refresh Skills/Routines."""
        sid = self._selected_pty_session_id()
        if not sid:
            self.pty_status_label.setText("No PTY session selected.")
            return None
        try:
            saved = self._pty_manager.distill_to_skill(sid, config_dir=self.config_dir)
            self.refresh_skills(select_name=saved.parent.name)
            self.context_changed.emit()
            self.pty_status_label.setText(f"Saved skill '{saved.parent.name}' to {saved}")
            return saved
        except Exception as exc:
            self.pty_status_label.setText(f"✗ {exc}")
            return None

    def learn_and_schedule_selected_pty_session(self) -> Optional[Path]:
        """Distill the selected PTY session into SKILL.md and jump to Routines with it selected."""
        saved = self.learn_selected_pty_session()
        if saved is None:
            return None
        slug = saved.parent.name
        combo = getattr(self, "routine_skill_combo", None)
        if combo is not None:
            idx = combo.findText(slug, Qt.MatchFlag.MatchFixedString)
            if idx >= 0:
                combo.setCurrentIndex(idx)
        self.select_tab("Routines")
        sched_input = getattr(self, "routine_schedule_input", None)
        if sched_input is not None:
            sched_input.setFocus()
        return saved

    def close_selected_pty_session(self) -> None:
        sid = self._selected_pty_session_id()
        if not sid:
            self.pty_status_label.setText("No PTY session selected.")
            return
        try:
            self._pty_manager.close(sid)
            self.pty_status_label.setText(f"Closed PTY session {sid}.")
        except Exception as exc:
            self.pty_status_label.setText(f"✗ {exc}")
        self.refresh_pty_sessions()

    def close_all_pty_sessions(self) -> None:
        try:
            closed = self._pty_manager.close_all()
            self.pty_status_label.setText(f"Closed {closed} PTY session(s).")
        except Exception as exc:
            self.pty_status_label.setText(f"✗ {exc}")
        self.refresh_pty_sessions()

    def _selected_routine_id(self) -> Optional[str]:
        item = self.routine_list.currentItem()
        if item is None and self.routine_list.count() > 0:
            item = self.routine_list.item(0)
        if item is None:
            return None
        rid = item.data(Qt.ItemDataRole.UserRole)
        return str(rid) if rid else None

    def add_routine_from_inputs(self) -> None:
        """Create a SKILL.md routine from the inline creation bar."""
        skill_name = self.routine_skill_combo.currentText().strip()
        schedule = self.routine_schedule_input.text().strip()
        if not skill_name:
            self.routine_status_label.setText(
                "No SKILL.md playbooks available. Create or install one first."
            )
            self.routine_status_label.setProperty("status", "danger")
            self.routine_status_label.style().unpolish(self.routine_status_label)
            self.routine_status_label.style().polish(self.routine_status_label)
            return
        if not schedule:
            self.routine_status_label.setText(
                "Enter a schedule, e.g. 'every 1h' or 'daily 09:00'."
            )
            self.routine_status_label.setProperty("status", "danger")
            self.routine_status_label.style().unpolish(self.routine_status_label)
            self.routine_status_label.style().polish(self.routine_status_label)
            return
        try:
            routine = self.routine_store.add_routine(skill_name, schedule)
        except Exception as exc:
            self.routine_status_label.setText(f"✗ {exc}")
            self.routine_status_label.setProperty("status", "danger")
            self.routine_status_label.style().unpolish(self.routine_status_label)
            self.routine_status_label.style().polish(self.routine_status_label)
            return
        self.routine_schedule_input.clear()
        self.refresh_routines(select_id=routine.id)
        self.routine_status_label.setProperty("status", "ok")
        self.routine_status_label.style().unpolish(self.routine_status_label)
        self.routine_status_label.style().polish(self.routine_status_label)
        self.routine_status_label.setText(
            f"✓ Scheduled '{routine.skill_name}' ({routine.schedule})"
        )

    def refresh_routines(self, select_id: Optional[str] = None) -> None:
        previous_id = select_id or self._selected_routine_id()
        self.routine_list.blockSignals(True)
        self.routine_list.clear()
        routines = self.routine_store.list_routines(include_disabled=True)
        target_row = 0
        for idx, routine in enumerate(routines):
            state_lbl = "active" if routine.enabled else "paused"
            status_lbl = routine.last_status or "never"
            label = f"{routine.skill_name} · {routine.schedule} · [{state_lbl}] · last: {status_lbl}"
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, routine.id)
            self.routine_list.addItem(item)
            if previous_id and routine.id == previous_id:
                target_row = idx
        if routines:
            self.routine_list.setCurrentRow(target_row)
        self.routine_list.blockSignals(False)
        self._sync_routine_controls()
        self.refresh_routine_history()
        self.routines_changed.emit()

    def refresh_routine_history(self, limit: int = 25) -> None:
        """Reload recent execution audit entries from `<config_dir>/routine_history.jsonl`."""
        if not hasattr(self, "routine_history_list"):
            return
        from datetime import datetime
        from zelyr.engine.skills_and_memory import read_routine_history

        entries = read_routine_history(config_dir=self.config_dir, limit=limit)
        self.routine_history_list.clear()
        if not entries:
            self.routine_history_list.addItem(QListWidgetItem("No routine runs recorded yet."))
            return

        for entry in entries:
            ts_val = entry.get("timestamp")
            ts_str = (
                datetime.fromtimestamp(float(ts_val)).strftime("%Y-%m-%d %H:%M:%S")
                if isinstance(ts_val, (int, float))
                else "-"
            )
            target_lbl = str(entry.get("skill_name") or entry.get("routine_id") or "routine")
            status_lbl = str(entry.get("status") or "unknown")
            if entry.get("dry_run"):
                status_lbl = f"{status_lbl} [dry-run]"
            mode_tag = "[cached]" if str(entry.get("execution_mode") or "").lower() == "cached_trajectory" else "[llm]"
            summary_lbl = str(entry.get("summary") or "").strip()
            label = f"{ts_str} · {target_lbl} · [{status_lbl}] {mode_tag}"
            if summary_lbl:
                label += f" — {summary_lbl}"
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, dict(entry))
            self.routine_history_list.addItem(item)

    def clear_routine_history_logs(self) -> int:
        """Clear `<config_dir>/routine_history.jsonl` and refresh the Routines history list."""
        cleared = clear_routine_history(config_dir=self.config_dir)
        self.refresh_routine_history()
        self.routines_changed.emit()
        if hasattr(self, "routine_status_label"):
            self.routine_status_label.setText(f"Cleared {cleared} routine history entry(ies).")
        return cleared

    def _on_routine_selection_changed(self, _row: int) -> None:
        self._sync_routine_controls()

    def _sync_routine_controls(self) -> None:
        rid = self._selected_routine_id()
        routine = self.routine_store.get_routine(rid) if rid else None
        has_sel = routine is not None
        running = bool(getattr(self, "_routine_workers", []))
        self.routine_toggle_btn.setEnabled(has_sel and not running)
        self.routine_run_btn.setEnabled(has_sel and not running)
        self.routine_remove_btn.setEnabled(has_sel and not running)
        if hasattr(self, "routine_run_due_btn"):
            has_any = self.routine_list.count() > 0
            self.routine_run_due_btn.setEnabled(has_any and not running)
        if routine is None:
            self.routine_toggle_btn.setText("Pause")
            if self.routine_list.count() == 0:
                self.routine_status_label.setText("No scheduled routines configured.")
            return
        self.routine_toggle_btn.setText("Pause" if routine.enabled else "Resume")
        summary_part = f" — {routine.last_summary}" if routine.last_summary else ""
        self.routine_status_label.setText(
            f"{routine.skill_name} ({routine.schedule}) · status: {routine.last_status or 'never'}{summary_part}"
        )

    def toggle_selected_routine(self) -> Optional[bool]:
        rid = self._selected_routine_id()
        if not rid:
            return None
        current = self.routine_store.get_routine(rid)
        if current is None:
            return None
        updated = self.routine_store.set_enabled(rid, enabled=not current.enabled)
        self.refresh_routines(select_id=rid)
        return updated.enabled if updated is not None else None

    def remove_selected_routine(self) -> bool:
        rid = self._selected_routine_id()
        if not rid:
            self.routine_status_label.setText("No routine selected.")
            return False
        removed = self.routine_store.remove_routine(rid)
        self.refresh_routines()
        if removed:
            self.routine_status_label.setText(f"✓ Removed routine '{rid}'.")
        return removed

    def run_selected_routine(self) -> Optional[_RoutineRunWorker]:
        rid = self._selected_routine_id()
        if not rid:
            return None
        self.routine_run_btn.setEnabled(False)
        self.routine_status_label.setText("Running routine...")
        worker = _RoutineRunWorker(
            rid,
            config_dir=self.routine_store.config_dir,
            orchestrator=self._orchestrator,
            parent=self,
        )
        self._routine_workers.append(worker)

        def _cleanup() -> None:
            if worker in self._routine_workers:
                self._routine_workers.remove(worker)
            self._sync_routine_controls()
            worker.deleteLater()

        def _on_done(result: dict) -> None:
            _cleanup()
            self.refresh_routines(select_id=rid)
            self.routine_status_label.setText(
                f"{result.get('skill_name', '')} -> {result.get('status', '')}: {result.get('summary', '')}"
            )

        def _on_err(err: str) -> None:
            _cleanup()
            self.refresh_routines(select_id=rid)
            self.routine_status_label.setText(f"Run failed: {err}")

        worker.run_completed.connect(_on_done)
        worker.run_failed.connect(_on_err)
        self._sync_routine_controls()
        worker.start()
        return worker

    def run_due_routines(self) -> Optional[_RoutineDueWorker]:
        """Run all currently due SKILL.md routines off the Qt main thread."""
        self.routine_status_label.setText("Running due routines...")
        worker = _RoutineDueWorker(
            config_dir=self.routine_store.config_dir,
            orchestrator=self._orchestrator,
            parent=self,
        )
        self._routine_workers.append(worker)
        self._sync_routine_controls()

        def _cleanup() -> None:
            if worker in self._routine_workers:
                self._routine_workers.remove(worker)
            worker.deleteLater()
            self._sync_routine_controls()

        def _on_done(results: list) -> None:
            _cleanup()
            self.refresh_routines()
            if not results:
                self.routine_status_label.setText("No routines currently due.")
            else:
                issues = sum(
                    1
                    for r in results
                    if str(r.get("status") or "").lower() in ("blocked", "error", "timeout")
                )
                self.routine_status_label.setText(
                    f"Ran {len(results)} due routine(s) ({len(results) - issues} ok, {issues} issue(s))."
                )

        def _on_err(err: str) -> None:
            _cleanup()
            self.refresh_routines()
            self.routine_status_label.setText(f"Due run failed: {err}")

        worker.run_completed.connect(_on_done)
        worker.run_failed.connect(_on_err)
        worker.start()
        return worker

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        self._sync_pty_autorefresh_timer()

    def hideEvent(self, event: Any) -> None:
        super().hideEvent(event)
        if hasattr(self, "pty_refresh_timer") and self.pty_refresh_timer.isActive():
            self.pty_refresh_timer.stop()

    def select_tab(self, title: str) -> bool:
        """Activate the tab whose label matches `title` (case-insensitive)."""
        needle = str(title or "").strip().lower()
        aliases = {needle}
        if needle == "memory":
            aliases.add("memory.md")
        elif needle == "memory.md":
            aliases.add("memory")
        for index in range(self.tabs.count()):
            if self.tabs.tabText(index).strip().lower() in aliases:
                self.tabs.setCurrentIndex(index)
                return True
        return False

    def _reset_recall_tab(self) -> None:
        if not hasattr(self, "recall_tab_results"):
            return
        self.recall_tab_results.clear()
        placeholder = QListWidgetItem("Enter a query to search memories, skills, and sessions.")
        placeholder.setData(Qt.ItemDataRole.UserRole, None)
        self.recall_tab_results.addItem(placeholder)
        if hasattr(self, "recall_preview"):
            self.recall_preview.clear()

    def run_recall_tab_search(self, query_override: Optional[str] = None) -> int:
        """Search MEMORY.md, SKILL.md playbooks, and session history into the Recall tab."""
        if not hasattr(self, "recall_tab_results"):
            return 0
        raw_query = (
            query_override
            if query_override is not None
            else (self.recall_query_input.text() if hasattr(self, "recall_query_input") else "")
        )
        query = str(raw_query or "").strip()
        if not query:
            self._reset_recall_tab()
            return 0

        cfg_root = self.config_dir if self.config_dir is not None else self.memory.config_dir
        try:
            hits = search_local_knowledge(query, config_dir=cfg_root, limit=25)
        except Exception:
            hits = []

        self.recall_tab_results.blockSignals(True)
        self.recall_tab_results.clear()
        if not hits:
            empty_item = QListWidgetItem("No matching entries found.")
            empty_item.setData(Qt.ItemDataRole.UserRole, None)
            self.recall_tab_results.addItem(empty_item)
            self.recall_tab_results.blockSignals(False)
            self.recall_preview.clear()
            return 0

        for hit in hits:
            src = str(hit.get("source") or "").upper()
            title = str(hit.get("title") or "")
            snippet = str(hit.get("snippet") or "")
            item = QListWidgetItem(f"[{src}] {title} — {snippet}")
            item.setData(Qt.ItemDataRole.UserRole, dict(hit))
            self.recall_tab_results.addItem(item)
        self.recall_tab_results.setCurrentRow(0)
        self.recall_tab_results.blockSignals(False)
        self._on_recall_tab_selection_changed()
        return len(hits)

    def _on_recall_tab_selection_changed(self) -> None:
        if not hasattr(self, "recall_tab_results") or not hasattr(self, "recall_preview"):
            return
        item = self.recall_tab_results.currentItem()
        data = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
        if not isinstance(data, dict):
            self.recall_preview.clear()
            return
        src = str(data.get("source") or "").upper()
        title = str(data.get("title") or "")
        location = str(data.get("location") or "")
        snippet = str(data.get("snippet") or "")
        lines = [f"[{src}] {title}"]
        if location:
            lines.append(f"Location: {location}")
        lines.append("")
        lines.append(snippet)
        if src == "SKILL":
            skill = self.skills.get_skill(title)
            if skill is not None:
                lines.append("")
                lines.append(skill.prompt_block())
        elif src == "MEMORY":
            mem_text = self.memory.read().strip()
            if mem_text and mem_text not in snippet:
                lines.append("")
                lines.append(mem_text)
        self.recall_preview.setPlainText("\n".join(lines).strip())

    def _on_recall_result_activated(self, item: QListWidgetItem) -> None:
        if item is None:
            return
        data = item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(data, dict):
            return
        src = str(data.get("source") or "").strip().lower()
        title = str(data.get("title") or "").strip()
        if src == "skill" and title:
            self.select_tab("Skills")
            self.refresh_skills(select_name=title)
        elif src == "memory":
            self.select_tab("Memory")

    def _load_mcp_config(self) -> Any:
        import json

        if self.config_dir is not None:
            cfg_dir = Path(self.config_dir).expanduser()
        else:
            from zelyr.config import get_config_dir

            cfg_dir = Path(get_config_dir()).expanduser()

        cfg_path = cfg_dir / "config.json"
        if not cfg_path.is_file():
            return {"mcp_servers": {}}
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        except Exception as exc:
            if hasattr(self, "mcp_status_label"):
                self.mcp_status_label.setText(f"✗ Failed to parse config.json: {exc}")
            return {"mcp_servers": {}}
        if isinstance(raw, dict):
            servers = raw.get("mcp_servers") or raw.get("mcpServers") or {}
            return {"mcp_servers": dict(servers) if isinstance(servers, dict) else {}}
        return {"mcp_servers": {}}

    def _selected_mcp_server_name(self) -> str:
        if not hasattr(self, "mcp_server_list"):
            return ""
        item = self.mcp_server_list.currentItem()
        if item is None and self.mcp_server_list.count() > 0:
            first = self.mcp_server_list.item(0)
            if first is not None and first.data(Qt.ItemDataRole.UserRole):
                item = first
        if item is None:
            return ""
        return str(item.data(Qt.ItemDataRole.UserRole) or "").strip()

    def _sync_mcp_controls(self) -> None:
        if not hasattr(self, "mcp_probe_btn") or not hasattr(self, "mcp_probe_all_btn"):
            return
        has_servers = any(
            bool(self.mcp_server_list.item(i).data(Qt.ItemDataRole.UserRole))
            for i in range(self.mcp_server_list.count())
        )
        probing = bool(getattr(self, "_mcp_probe_workers", []))
        current_item = self.mcp_server_list.currentItem()
        current_name = (
            str(current_item.data(Qt.ItemDataRole.UserRole) or "").strip()
            if current_item is not None
            else ""
        )
        self.mcp_probe_btn.setEnabled(has_servers and not probing and bool(self._selected_mcp_server_name()))
        self.mcp_probe_all_btn.setEnabled(has_servers and not probing)
        if hasattr(self, "mcp_refresh_btn"):
            self.mcp_refresh_btn.setEnabled(not probing)
        if hasattr(self, "mcp_add_btn"):
            self.mcp_add_btn.setEnabled(not probing)
        if hasattr(self, "mcp_remove_btn"):
            self.mcp_remove_btn.setEnabled(has_servers and not probing and bool(current_name))

    def add_mcp_server_from_inputs(self) -> Optional[Path]:
        """Create or update an MCP server in `<config_dir>/config.json` from drawer inputs."""
        import shlex
        from zelyr.tools.mcp_client import upsert_mcp_server

        raw_name = self.mcp_name_input.text().strip() if hasattr(self, "mcp_name_input") else ""
        raw_cmd = self.mcp_command_input.text().strip() if hasattr(self, "mcp_command_input") else ""
        raw_args = self.mcp_args_input.text().strip() if hasattr(self, "mcp_args_input") else ""
        try:
            parsed_args = shlex.split(raw_args) if raw_args else []
            cfg_path = upsert_mcp_server(
                raw_name,
                raw_cmd,
                args=parsed_args,
                config_dir=self.config_dir,
            )
        except Exception as exc:
            if hasattr(self, "mcp_status_label"):
                self.mcp_status_label.setProperty("status", "danger")
                self.mcp_status_label.style().unpolish(self.mcp_status_label)
                self.mcp_status_label.style().polish(self.mcp_status_label)
                self.mcp_status_label.setText(f"✗ {exc}")
            return None

        self._mcp_probe_cache.pop(raw_name, None)
        if hasattr(self, "mcp_name_input"):
            self.mcp_name_input.clear()
        if hasattr(self, "mcp_command_input"):
            self.mcp_command_input.clear()
        if hasattr(self, "mcp_args_input"):
            self.mcp_args_input.clear()
        self.refresh_mcp_servers(select_name=raw_name)
        if hasattr(self, "mcp_status_label"):
            self.mcp_status_label.setProperty("status", "ok")
            self.mcp_status_label.style().unpolish(self.mcp_status_label)
            self.mcp_status_label.style().polish(self.mcp_status_label)
            self.mcp_status_label.setText(f"✓ Saved MCP server '{raw_name}' -> {cfg_path}")
        return cfg_path

    def remove_selected_mcp_server(self) -> bool:
        """Delete the currently selected MCP server from `<config_dir>/config.json`."""
        from zelyr.tools.mcp_client import remove_mcp_server

        item = self.mcp_server_list.currentItem() if hasattr(self, "mcp_server_list") else None
        sname = str(item.data(Qt.ItemDataRole.UserRole) or "").strip() if item is not None else ""
        if not sname:
            if hasattr(self, "mcp_status_label"):
                self.mcp_status_label.setText("No MCP server selected.")
            return False

        removed = remove_mcp_server(sname, config_dir=self.config_dir)
        self._mcp_probe_cache.pop(sname, None)
        self.refresh_mcp_servers()
        if not removed:
            if hasattr(self, "mcp_status_label"):
                self.mcp_status_label.setProperty("status", "danger")
                self.mcp_status_label.style().unpolish(self.mcp_status_label)
                self.mcp_status_label.style().polish(self.mcp_status_label)
                self.mcp_status_label.setText(f"✗ MCP server '{sname}' not found.")
            return False

        if hasattr(self, "mcp_status_label"):
            self.mcp_status_label.setProperty("status", "ok")
            self.mcp_status_label.style().unpolish(self.mcp_status_label)
            self.mcp_status_label.style().polish(self.mcp_status_label)
            self.mcp_status_label.setText(f"✓ Removed MCP server '{sname}'.")
        return True

    def refresh_mcp_servers(self, select_name: Optional[str] = None) -> None:
        """Reload configured MCP servers from `<config_dir>/config.json`."""
        if not hasattr(self, "mcp_server_list"):
            return
        from zelyr.tools.mcp_client import _normalize_server_spec, get_mcp_servers

        previous = select_name or self._selected_mcp_server_name()
        servers = get_mcp_servers(self._load_mcp_config())

        self.mcp_server_list.blockSignals(True)
        self.mcp_server_list.clear()
        if not servers:
            placeholder = QListWidgetItem("No MCP servers configured.")
            placeholder.setData(Qt.ItemDataRole.UserRole, "")
            self.mcp_server_list.addItem(placeholder)
            self.mcp_server_list.blockSignals(False)
            self.mcp_status_label.setText("No MCP servers configured.")
            self._sync_mcp_controls()
            self.mcp_servers_changed.emit()
            return

        target_row = 0
        for idx, (name, spec) in enumerate(servers.items()):
            sname = str(name)
            try:
                argv, extra = _normalize_server_spec(spec)
                cmd_display = " ".join([*argv, *extra]).strip()
            except Exception:
                cmd_display = str(spec)
            cached = self._mcp_probe_cache.get(sname)
            if cached is None:
                badge = "not probed"
            elif cached.get("ok"):
                badge = f"✓ {len(cached.get('tools') or [])} tool(s)"
            else:
                badge = f"✗ {cached.get('error') or 'failed'}"
            item = QListWidgetItem(f"{sname} · {cmd_display} · [{badge}]")
            item.setData(Qt.ItemDataRole.UserRole, sname)
            self.mcp_server_list.addItem(item)
            if previous and sname == previous:
                target_row = idx

        self.mcp_server_list.setCurrentRow(target_row)
        self.mcp_server_list.blockSignals(False)
        if not self._mcp_probe_workers:
            self.mcp_status_label.setText(f"{len(servers)} configured MCP server(s).")
        self._sync_mcp_controls()
        self.mcp_servers_changed.emit()

    def _start_mcp_probe(self, server_name: Optional[str] = None) -> Optional[_MCPProbeWorker]:
        from zelyr.tools.mcp_client import get_mcp_servers

        cfg_obj = self._load_mcp_config()
        servers = get_mcp_servers(cfg_obj)
        if not servers:
            self.mcp_status_label.setText("No MCP servers configured.")
            return None

        self.mcp_status_label.setText(
            f"Probing {server_name}..." if server_name else "Probing all MCP servers..."
        )
        worker = _MCPProbeWorker(cfg_obj, server_name=server_name, parent=self)
        worker.probe_completed.connect(self._on_mcp_probe_completed)
        worker.probe_failed.connect(self._on_mcp_probe_failed)
        worker.finished.connect(
            lambda w=worker: (
                self._mcp_probe_workers.remove(w) if w in self._mcp_probe_workers else None,
                w.deleteLater(),
                self._sync_mcp_controls(),
            )
        )
        self._mcp_probe_workers.append(worker)
        self._sync_mcp_controls()
        worker.start()
        return worker

    def probe_selected_mcp_server(self) -> Optional[_MCPProbeWorker]:
        """Probe the currently selected MCP server off the Qt main thread."""
        sname = self._selected_mcp_server_name()
        if not sname:
            self.mcp_status_label.setText("No MCP server selected.")
            return None
        return self._start_mcp_probe(server_name=sname)

    def probe_all_mcp_servers(self) -> Optional[_MCPProbeWorker]:
        """Probe all configured MCP servers off the Qt main thread."""
        return self._start_mcp_probe(server_name=None)

    def _on_mcp_probe_completed(self, results: list) -> None:
        lines: list[str] = []
        ok_count = 0
        for result in results:
            sname = str(result.get("name") or "?")
            self._mcp_probe_cache[sname] = dict(result)
            if result.get("ok"):
                ok_count += 1
                mode = "stateless" if result.get("stateless") else "legacy"
                tools = ", ".join(result.get("tools") or []) or "(no tools)"
                lines.append(
                    f"✓ {sname} · protocol={result.get('protocol_version')} · mode={mode}\n"
                    f"  tools: {tools}"
                )
            else:
                lines.append(f"✗ {sname} · {result.get('error') or 'probe failed'}")
        self.mcp_probe_output.setPlainText("\n\n".join(lines) if lines else "No MCP servers probed.")
        self.refresh_mcp_servers()
        total = len(results)
        self.mcp_status_label.setText(
            f"✓ Probed {ok_count}/{total} MCP server(s)."
            if ok_count == total
            else f"⚠ Probed {ok_count}/{total} MCP server(s) succeeded."
        )

    def _on_mcp_probe_failed(self, err: str) -> None:
        self.mcp_probe_output.setPlainText(f"✗ MCP probe failed: {err}")
        self.mcp_status_label.setText(f"✗ {err}")
        self._sync_mcp_controls()

    def open_drawer(self) -> None:
        self._drawer_closed = False
        self.memory_edit.setPlainText(self.memory.read())
        self._refresh_memory_budget()
        self.refresh_skills()
        self.refresh_routines()
        self.refresh_pty_sessions()
        self.refresh_mcp_servers()
        self._sync_pty_autorefresh_timer()
        self.anim.stop()
        self.anim.setStartValue(self.maximumWidth())
        self.anim.setEndValue(360)
        self.anim.start()

    def close_drawer(self) -> None:
        self._drawer_closed = True
        self._sync_pty_autorefresh_timer()
        self.anim.stop()
        self.anim.setStartValue(self.width())
        self.anim.setEndValue(0)
        self.anim.start()
        self.pty_sessions_changed.emit()
        self.routines_changed.emit()
        self.mcp_servers_changed.emit()
        self.context_changed.emit()
