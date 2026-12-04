"""Skills & MEMORY.md slide-over drawer for the desktop app."""

from __future__ import annotations

from PySide6.QtCore import QEasingCurve, QPropertyAnimation, Qt
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QPlainTextEdit,
    QPushButton,
    QTabWidget,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from zelyr.engine.skills_and_memory import SkillEngine, UserMemory


class SkillsMemoryDrawer(QFrame):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("skillsMemoryDrawer")
        self.setMinimumWidth(0)
        self.setMaximumWidth(0)
        self.memory = UserMemory()
        self.skills = SkillEngine()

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

        self.tabs = QTabWidget()
        self.tabs.setObjectName("drawerTabs")
        layout.addWidget(self.tabs, 1)

        memory_page = QWidget()
        memory_layout = QVBoxLayout(memory_page)
        memory_layout.setContentsMargins(0, 8, 0, 0)
        self.memory_edit = QPlainTextEdit()
        self.memory_edit.setObjectName("memoryEditor")
        self.memory_edit.setPlainText(self.memory.read())
        memory_layout.addWidget(self.memory_edit, 1)
        save_btn = QPushButton("Save MEMORY.md")
        save_btn.setObjectName("drawerPrimaryBtn")
        save_btn.clicked.connect(self._save_memory)
        memory_layout.addWidget(save_btn)
        self.tabs.addTab(memory_page, "MEMORY.md")

        skills_page = QWidget()
        skills_layout = QHBoxLayout(skills_page)
        skills_layout.setContentsMargins(0, 8, 0, 0)
        self.skill_list = QListWidget()
        self.skill_list.setObjectName("skillList")
        self.skill_list.currentTextChanged.connect(self._show_skill)
        skills_layout.addWidget(self.skill_list, 1)
        self.skill_view = QTextBrowser()
        self.skill_view.setObjectName("skillView")
        self.skill_view.setOpenExternalLinks(False)
        skills_layout.addWidget(self.skill_view, 2)
        self.tabs.addTab(skills_page, "Skills")
        self.refresh_skills()

        self.anim = QPropertyAnimation(self, b"maximumWidth")
        self.anim.setDuration(240)
        self.anim.setEasingCurve(QEasingCurve.Type.InOutQuart)

    def _save_memory(self) -> None:
        memory = self.memory_edit.toPlainText()
        self.memory.path.parent.mkdir(parents=True, exist_ok=True)
        self.memory.path.write_text(memory, encoding="utf-8")

    def refresh_skills(self) -> None:
        self.skill_list.clear()
        for skill in self.skills.list_skills():
            self.skill_list.addItem(skill.name)

    def _show_skill(self, name: str) -> None:
        if not name:
            return
        skill = self.skills.get_skill(name)
        self.skill_view.setPlainText(skill.prompt_block() if skill else "Skill not found.")

    def open_drawer(self) -> None:
        self.memory_edit.setPlainText(self.memory.read())
        self.refresh_skills()
        self.anim.stop()
        self.anim.setStartValue(self.maximumWidth())
        self.anim.setEndValue(360)
        self.anim.start()

    def close_drawer(self) -> None:
        self.anim.stop()
        self.anim.setStartValue(self.width())
        self.anim.setEndValue(0)
        self.anim.start()
