"""zelyr.org-style conversation sidebar for the desktop app."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pathlib import Path

from PySide6.QtCore import Qt, QSize, Signal
from PySide6.QtGui import QAction, QIcon
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QPushButton,
    QVBoxLayout,
)

from zelyr.gui.styles.theme_manager import ThemeManager


def _relative_time(value: Any) -> str:
    try:
        dt = datetime.fromisoformat(str(value))
        seconds = max(0, int(datetime.now(dt.tzinfo).timestamp() - dt.timestamp()))
    except Exception:
        return "recently"
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{seconds // 60}m ago"
    if seconds < 86400:
        return f"{seconds // 3600}h ago"
    return f"{seconds // 86400}d ago"


class ModernSidebar(QFrame):
    """260px conversation navigator with search, actions, and runtime status."""

    new_chat_requested = Signal()
    new_project_requested = Signal()
    new_project_chat_requested = Signal(str)
    conversation_selected = Signal(str, str)
    session_selected = Signal(str)
    rename_requested = Signal(str, str)
    delete_requested = Signal(str)
    mode_changed = Signal(str)
    chat_selected = Signal(str)
    collapse_requested = Signal()
    skills_memory_requested = Signal()
    settings_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.theme_manager = getattr(parent, "theme_manager", ThemeManager())
        self.setObjectName("modernSidebar")
        self.setFixedWidth(260)
        self._sessions: list[dict[str, Any]] = []
        self._active_session_id = ""

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 10)
        root.setSpacing(8)

        header = QHBoxLayout()
        header.setSpacing(6)
        brand_z = QLabel("Z")
        brand_z.setObjectName("sidebarBrandZ")
        brand_dot = QLabel(".")
        brand_dot.setObjectName("sidebarBrandDot")
        brand_name = QLabel("Zelyr")
        brand_name.setObjectName("sidebarBrandName")
        header.addWidget(brand_z)
        header.addWidget(brand_dot)
        header.addWidget(brand_name)
        header.addStretch()
        icons_dir = Path(__file__).resolve().parent.parent / "assets" / "icons"
        self.collapse_btn = QPushButton()
        self.collapse_btn.setObjectName("sidebarCollapseBtn")
        self.collapse_btn.setIcon(QIcon(str(icons_dir / "sidebar-close.svg")))
        self.collapse_btn.setIconSize(QSize(16, 16))
        self.collapse_btn.setFixedSize(30, 30)
        self.collapse_btn.setToolTip("Collapse sidebar")
        self.collapse_btn.clicked.connect(self.collapse_requested.emit)
        header.addWidget(self.collapse_btn)
        root.addLayout(header)

        self.new_chat_btn = QPushButton("+ New Chat")
        self.new_chat_btn.setObjectName("newChatBtn")
        self.new_chat_btn.setFixedHeight(36)
        self.new_chat_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.new_chat_btn.clicked.connect(self.new_chat_requested.emit)
        root.addWidget(self.new_chat_btn)

        self.search_input = QLineEdit()
        self.search_input.setObjectName("conversationSearch")
        self.search_input.setFixedHeight(32)
        self.search_input.setPlaceholderText("Search conversations…")
        self.search_input.textChanged.connect(self._apply_filter)
        root.addWidget(self.search_input)

        self.tree = QListWidget()
        self.tree.setObjectName("conversationList")
        self.tree.setUniformItemSizes(False)
        self.tree.setSpacing(3)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._show_context_menu)
        self.tree.currentItemChanged.connect(self._on_current_item_changed)
        self.tree.itemDoubleClicked.connect(lambda item: self._begin_rename(item))
        root.addWidget(self.tree, 1)

        footer = QFrame()
        footer.setObjectName("sidebarFooter")
        footer_layout = QVBoxLayout(footer)
        footer_layout.setContentsMargins(0, 6, 0, 0)
        footer_layout.setSpacing(2)

        self.skills_memory_btn = QPushButton("Skills && Memory")
        self.skills_memory_btn.setObjectName("sidebarFooterBtn")
        self.skills_memory_btn.clicked.connect(self.skills_memory_requested.emit)
        footer_layout.addWidget(self.skills_memory_btn)

        self.settings_btn = QPushButton("Settings")
        self.settings_btn.setObjectName("sidebarFooterBtn")
        self.settings_btn.clicked.connect(self.settings_requested.emit)
        footer_layout.addWidget(self.settings_btn)

        status_row = QHBoxLayout()
        status_row.setContentsMargins(2, 0, 2, 0)
        self.runtime_status = QLabel("● Local Mode")
        self.runtime_status.setObjectName("runtimeStatus")
        status_row.addWidget(self.runtime_status)
        status_row.addStretch()
        footer_layout.addLayout(status_row)
        root.addWidget(footer)



    def set_runtime_status(self, text: str, ready: bool = True) -> None:
        self.runtime_status.setText(text)
        self.runtime_status.setProperty("ready", "true" if ready else "false")
        self.runtime_status.style().unpolish(self.runtime_status)
        self.runtime_status.style().polish(self.runtime_status)

    def populate_sessions(self, sessions: list[dict[str, Any]], active_session_id: str = "") -> None:
        self._sessions = list(sessions or [])
        self._active_session_id = active_session_id
        self._rebuild_list()

    def set_active_session(self, session_id: str) -> None:
        self._active_session_id = session_id
        for row in range(self.tree.count()):
            item = self.tree.item(row)
            if item.data(Qt.ItemDataRole.UserRole) == session_id:
                self.tree.setCurrentItem(item)
                break

    def populate_projects(self, projects_data: list) -> None:
        """Compatibility adapter for callers that still pass project bundles."""
        sessions = []
        for bundle in projects_data or []:
            for chat in bundle.get("chats", []):
                sessions.append(
                    {
                        "session_id": chat.get("id"),
                        "title": chat.get("title", "New Chat"),
                        "message_count": len(chat.get("messages", [])),
                        "updated_at": chat.get("updated_at"),
                    }
                )
        self.populate_sessions(sessions, self._active_session_id)

    def _rebuild_list(self) -> None:
        query = self.search_input.text().strip().lower() if hasattr(self, "search_input") else ""
        self.tree.blockSignals(True)
        self.tree.clear()
        for session in self._sessions:
            title = str(session.get("title") or "New Conversation")
            if query and query not in title.lower() and query not in str(session.get("session_id") or "").lower():
                continue
            count = int(session.get("message_count") or 0)
            sid = str(session.get("session_id") or "")
            if not query and count == 0 and sid != self._active_session_id and title.lower().startswith("cli session"):
                continue
            stamp = _relative_time(session.get("updated_at") or session.get("created_at"))
            item = QListWidgetItem(f"{title}\n{count} msgs · {stamp}")
            item.setData(Qt.ItemDataRole.UserRole, str(session.get("session_id") or ""))
            item.setSizeHint(QSize(220, 52))
            item.setToolTip(title)
            if str(session.get("session_id") or "") == self._active_session_id:
                item.setSelected(True)
            self.tree.addItem(item)
        self.tree.blockSignals(False)

    def _apply_filter(self, _text: str) -> None:
        self._rebuild_list()

    def _on_current_item_changed(self, current: QListWidgetItem | None, _previous) -> None:
        if current is None:
            return
        session_id = str(current.data(Qt.ItemDataRole.UserRole) or "")
        if not session_id:
            return
        self._active_session_id = session_id
        self.session_selected.emit(session_id)
        self.chat_selected.emit(session_id)
        self.conversation_selected.emit("general", session_id)

    def _show_context_menu(self, pos) -> None:
        item = self.tree.itemAt(pos)
        if item is None:
            return
        session_id = str(item.data(Qt.ItemDataRole.UserRole) or "")
        title = item.text().splitlines()[0] if item.text() else "Conversation"
        menu = QMenu(self)
        rename_action = QAction("Rename", menu)
        delete_action = QAction("Delete", menu)
        menu.addAction(rename_action)
        menu.addAction(delete_action)
        chosen = menu.exec(self.tree.mapToGlobal(pos))
        if chosen is rename_action:
            self._begin_rename(item)
        elif chosen is delete_action:
            self.delete_requested.emit(session_id)

    def _begin_rename(self, item: QListWidgetItem | None) -> None:
        if item is None:
            return
        session_id = str(item.data(Qt.ItemDataRole.UserRole) or "")
        title = item.text().splitlines()[0] if item.text() else "Conversation"
        from PySide6.QtWidgets import QInputDialog

        new_title, ok = QInputDialog.getText(self, "Rename conversation", "Title:", text=title)
        if ok and new_title.strip():
            self.rename_requested.emit(session_id, new_title.strip())
