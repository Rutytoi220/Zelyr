"""zelyr.org-style chat viewport, thinking cards, and composer."""

from __future__ import annotations

import base64
import html
import json
import math
import subprocess
import time
from pathlib import Path
from typing import Any, Optional

import markdown
from PySide6.QtCore import QEvent, QRectF, Qt, QSize, QTimer, Signal
from PySide6.QtGui import QColor, QIcon, QPainter, QPen
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTextBrowser,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from zelyr.gui.styles.theme_manager import ThemeManager
from zelyr.gui.widgets.animations import (
    FADE_IN_MS,
    FOCUS_MS,
    HOVER_MS,
    PRESS_MS,
    animate_float,
    blend_color,
    fade_in_widget,
)


class AutoExpandTextEdit(QTextEdit):
    return_pressed = Signal()

    def __init__(self, theme_manager: ThemeManager):
        super().__init__()
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setPlaceholderText("Ask Zelyr anything…")
        self.textChanged.connect(self.adjust_height)
        self.setFixedHeight(48)

    def adjust_height(self) -> None:
        doc_height = self.document().size().height()
        self.setFixedHeight(max(48, min(int(doc_height) + 10, 160)))

    def keyPressEvent(self, event) -> None:
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                super().keyPressEvent(event)
            else:
                self.return_pressed.emit()
                event.accept()
        else:
            super().keyPressEvent(event)


class ModernInputBar(QFrame):
    message_ready = Signal(str)
    image_attached = Signal(str)
    mic_toggled = Signal(bool)
    stop_requested = Signal()

    def __init__(self, theme_manager: ThemeManager):
        super().__init__()
        self.setObjectName("composerCard")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setMaximumWidth(740)
        self.setMinimumWidth(260)
        self.setMinimumHeight(60)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(14, 8, 10, 8)
        layout.setSpacing(8)
        layout.setAlignment(Qt.AlignmentFlag.AlignVCenter)

        base_dir = Path(__file__).resolve().parent.parent
        icons_dir = base_dir / "assets" / "icons"

        self.attach_btn = QPushButton()
        self.attach_btn.setObjectName("composerIconBtn")
        self.attach_btn.setIcon(QIcon(str(icons_dir / "paperclip.svg")))
        self.attach_btn.setIconSize(QSize(16, 16))
        self.attach_btn.setFixedSize(32, 32)
        self.attach_btn.setToolTip("Attach a screenshot")

        self.input_area = AutoExpandTextEdit(theme_manager)
        self.input_edit = self.input_area
        self.input_area.installEventFilter(self)
        self.input_area.return_pressed.connect(self._on_send)
        self._focus_t = 0.0
        self._send_press_t = 0.0

        self.mic_btn = QPushButton()
        self.mic_btn.setObjectName("composerIconBtn")
        self.mic_btn.setIcon(QIcon(str(icons_dir / "mic.svg")))
        self.mic_btn.setIconSize(QSize(16, 16))
        self.mic_btn.setCheckable(True)
        self.mic_btn.setFixedSize(32, 32)
        self.mic_btn.toggled.connect(self.mic_toggled.emit)

        self._send_icon = QIcon(str(icons_dir / "send.svg"))
        self._stop_icon = QIcon(str(icons_dir / "stop.svg"))

        self.send_btn = QPushButton()
        self.send_btn.setObjectName("composerSendBtn")
        self.send_btn.setIcon(self._send_icon)
        self.send_btn.setIconSize(QSize(16, 16))
        self.send_btn.setFixedSize(34, 34)
        self.send_btn.setAccessibleName("Send message")
        self.send_btn.setToolTip("Send message")
        self.send_btn.setProperty("streaming", "false")
        self.send_btn.clicked.connect(self._on_action_clicked)
        self.send_btn.pressed.connect(self._on_send_pressed)
        self.send_btn.released.connect(self._on_send_released)

        layout.addWidget(self.attach_btn)
        layout.addWidget(self.input_area, 1)
        layout.addWidget(self.mic_btn)
        layout.addWidget(self.send_btn)
        self._streaming = False

    def set_streaming(self, streaming: bool) -> None:
        self._streaming = bool(streaming)
        self.send_btn.setIcon(self._stop_icon if streaming else self._send_icon)
        self.send_btn.setIconSize(QSize(16, 16))
        self.send_btn.setProperty("streaming", "true" if streaming else "false")
        label = "Stop generation" if streaming else "Send message"
        self.send_btn.setAccessibleName(label)
        self.send_btn.setToolTip(label)
        self.send_btn.style().unpolish(self.send_btn)
        self.send_btn.style().polish(self.send_btn)

    def _set_focus_t(self, val: float) -> None:
        self._focus_t = val
        self.update()

    def _on_send_pressed(self) -> None:
        animate_float(self.send_btn, "press", self._send_press_t, 1.0, self._set_send_press_t, PRESS_MS)

    def _on_send_released(self) -> None:
        animate_float(self.send_btn, "press", self._send_press_t, 0.0, self._set_send_press_t, PRESS_MS)

    def _set_send_press_t(self, val: float) -> None:
        self._send_press_t = val
        if self._streaming:
            base = QColor("#f87171")
            pressed = QColor("#ef4444")
        else:
            base = QColor("#a78bfa")
            pressed = QColor("#8b6bf5")
        c = blend_color(base, pressed, val)
        self.send_btn.setStyleSheet(
            f"#composerSendBtn {{ background-color: {c.name()}; border: none; border-radius: 11px; padding: 0; margin: 0; }}"
        )

    def eventFilter(self, obj, event) -> bool:
        if obj is self.input_area:
            if event.type() == QEvent.Type.FocusIn:
                animate_float(self, "focus", self._focus_t, 1.0, self._set_focus_t, FOCUS_MS)
            elif event.type() == QEvent.Type.FocusOut:
                animate_float(self, "focus", self._focus_t, 0.0, self._set_focus_t, FOCUS_MS)
        return super().eventFilter(obj, event)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        painter.setBrush(QColor("#0f101a"))
        border = blend_color(QColor(255, 255, 255, 23), QColor(167, 139, 250, 115), self._focus_t)
        painter.setPen(QPen(border, 1.0))
        painter.drawRoundedRect(rect, 16.0, 16.0)
        painter.end()

    def _on_action_clicked(self) -> None:
        if self._streaming:
            self.stop_requested.emit()
        else:
            self._on_send()

    def _on_send(self) -> None:
        text = self.input_area.toPlainText().strip()
        if text:
            self.message_ready.emit(text)
            self.input_area.clear()


class ModernChatBubble(QFrame):
    def __init__(self, role: str, text: str, theme_manager: ThemeManager):
        super().__init__()
        self.role = role
        self.setObjectName("chatBubble")
        self.setProperty("role", role)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        if role == "user":
            self.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Maximum)
            self.setMaximumWidth(520)
        else:
            self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        self._raw_text = text
        self.theme_manager = theme_manager
        self.text_label: Optional[QLabel] = None
        self.text_browser: Optional[QTextBrowser] = None

        layout = QVBoxLayout(self)
        if role == "user":
            layout.setContentsMargins(14, 10, 14, 10)
            layout.setSpacing(0)
            self.text_label = QLabel(text)
            self.text_label.setObjectName("bubbleUserText")
            self.text_label.setWordWrap(True)
            self.text_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            self.text_label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
            self.text_label.setMaximumWidth(492)
            layout.addWidget(self.text_label)
        else:
            layout.setContentsMargins(16, 12, 16, 12)
            layout.setSpacing(6)
            top = QHBoxLayout()
            top.setContentsMargins(0, 0, 0, 0)
            label = QLabel("Zelyr.")
            label.setObjectName("assistantTurnLabel")
            top.addWidget(label)
            top.addStretch()
            self.copy_btn = QPushButton("Copy")
            self.copy_btn.setObjectName("bubbleCopyBtn")
            self.copy_btn.clicked.connect(self._copy_text)
            top.addWidget(self.copy_btn)
            layout.addLayout(top)

            self.text_browser = QTextBrowser()
            self.text_browser.setObjectName("bubbleText")
            self.text_browser.setFrameShape(QFrame.Shape.NoFrame)
            self.text_browser.setOpenExternalLinks(True)
            self.text_browser.document().setDocumentMargin(2)
            self.text_browser.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            self.text_browser.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            self.text_browser.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            layout.addWidget(self.text_browser)

        self.set_text(text)

    def _copy_text(self) -> None:
        from PySide6.QtWidgets import QApplication

        QApplication.clipboard().setText(self._raw_text)

    def set_text(self, text: str) -> None:
        self._raw_text = text or ""
        if self.role == "user" and self.text_label is not None:
            self.text_label.setText(self._raw_text)
            return
        if self.text_browser is None:
            return
        rendered = markdown.markdown(self._raw_text, extensions=["fenced_code", "tables", "sane_lists"])
        rendered = rendered.replace("<pre>", '<pre style="background:#0d0e14;border:1px solid #26283b;border-radius:8px;padding:10px;">')
        self.text_browser.setHtml(rendered)
        self._resize_to_content()
        QTimer.singleShot(0, self._resize_to_content)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._resize_to_content()

    def _resize_to_content(self) -> None:
        if self.text_browser is None:
            return
        avail = self.text_browser.viewport().width()
        if avail < 60:
            avail = max(240, self.width() - 32)
        self.text_browser.document().setTextWidth(max(100, avail))
        cm = self.text_browser.contentsMargins()
        height = (
            math.ceil(self.text_browser.document().size().height())
            + self.text_browser.frameWidth() * 2
            + cm.top()
            + cm.bottom()
            + 6
        )
        self.text_browser.setFixedHeight(max(24, height))


class ThinkingCard(QFrame):
    """Collapsible thought card with live and settled states."""

    def __init__(self, theme_manager: Optional[ThemeManager] = None):
        super().__init__()
        self.setObjectName("thinkingCard")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        self._expanded = False
        self._started = time.monotonic()
        self._finished_at: Optional[float] = None
        self._tokens = 0
        self._text = ""

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 5, 10, 5)
        layout.setSpacing(4)
        self.header_btn = QPushButton("▸ Thinking... 0.0s")
        self.header_btn.setObjectName("thinkingHeader")
        self.header_btn.setFixedHeight(24)
        self.header_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.header_btn.clicked.connect(self.toggle)
        layout.addWidget(self.header_btn)
        self.body = QLabel("")
        self.body.setObjectName("thinkingBody")
        self.body.setWordWrap(True)
        self.body.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.body.hide()
        layout.addWidget(self.body)
        self._timer = QTimer(self)
        self._timer.setInterval(100)
        self._timer.timeout.connect(self._tick)
        self._timer.start()

    def append_text(self, text: str) -> None:
        if not text:
            return
        self._text += text
        self._tokens = max(1, round(len(self._text) / 4))
        if self._expanded:
            self.body.setText(self._text)
        self._refresh_header()

    def finish(self) -> None:
        if self._finished_at is None:
            self._finished_at = time.monotonic()
        self._timer.stop()
        self._tokens = max(1, round(len(self._text) / 4)) if self._text else self._tokens
        self._refresh_header()

    def toggle(self) -> None:
        self._expanded = not self._expanded
        self.body.setVisible(self._expanded)
        if self._expanded:
            self.body.setText(self._text)
        self._refresh_header()

    def _tick(self) -> None:
        if self._finished_at is None:
            self._refresh_header()

    def _refresh_header(self) -> None:
        elapsed = (self._finished_at or time.monotonic()) - self._started
        duration = f"{elapsed:.1f}s" if elapsed < 10 else f"{int(round(elapsed))}s"
        if self._finished_at is None:
            self.header_btn.setText(f"▸ Thinking... {duration}")
        else:
            marker = "▾" if self._expanded else "▸"
            self.header_btn.setText(f"{marker} Thought for {duration}, {self._tokens} tokens")


class ToolStrip(QFrame):
    def __init__(self, tool_name: str, arguments: str = "", status: str = "running"):
        super().__init__()
        self.setObjectName("toolStrip")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 7, 12, 7)
        self.label = QLabel(f"⟳ {tool_name} · {arguments[:80]}" if arguments else f"⟳ {tool_name}")
        self.label.setObjectName("toolStripLabel")
        layout.addWidget(self.label, 1)
        self.output = QLabel("")
        self.output.setObjectName("toolStripOutput")
        self.output.setWordWrap(True)
        self.output.hide()
        layout.addWidget(self.output)
        self.set_status(status)

    def set_status(self, status: str, duration_ms: Optional[float] = None, output: str = "") -> None:
        glyph = {"running": "⟳", "success": "✓", "error": "✗"}.get(status, "⟳")
        base = self.label.text().lstrip("⟳✓✗ ").strip()
        suffix = f" · {int(duration_ms)}ms" if duration_ms is not None else ""
        self.label.setText(f"{glyph} {base}{suffix}")
        if output:
            self.output.setText(output)
            self.output.show()


def _format_diff_preview_html(diff_text: str) -> str:
    rows: list[str] = []
    for raw_line in str(diff_text or "").splitlines():
        esc = html.escape(raw_line)
        if raw_line.startswith("@@"):
            rows.append(f'<span style="color:#38bdf8;">{esc}</span>')
        elif raw_line.startswith("+"):
            rows.append(f'<span style="color:#4ade80;">{esc}</span>')
        elif raw_line.startswith("-"):
            rows.append(f'<span style="color:#f87171;">{esc}</span>')
        elif raw_line.startswith("... (+"):
            rows.append(f'<span style="color:#9898b0;">{esc}</span>')
        else:
            rows.append(f'<span style="color:#d7d7e2;">{esc}</span>')
    body = "\n".join(rows)
    return (
        "<pre style=\"font-family:'JetBrains Mono','Fira Code',monospace;"
        'font-size:11px;margin:0;white-space:pre;">'
        f"{body}</pre>"
    )


class PolicyApprovalCard(QFrame):
    allow_once = Signal()
    allow_session = Signal()
    deny = Signal()

    def __init__(
        self,
        tool_name: str,
        arguments: Any,
        *,
        diff_preview: Optional[str] = None,
        workspace_root: Any = None,
    ):
        super().__init__()
        self.setObjectName("policyApprovalCard")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(8)
        title = QLabel("Policy approval required")
        title.setObjectName("policyApprovalTitle")
        layout.addWidget(title)
        arg_text = arguments if isinstance(arguments, str) else json.dumps(arguments, ensure_ascii=False)
        detail = QLabel(f"{tool_name}\n{arg_text[:240]}")
        detail.setObjectName("policyApprovalDetail")
        detail.setWordWrap(True)
        layout.addWidget(detail)

        if diff_preview is None:
            try:
                from zelyr.engine.execution_policy import build_file_edit_diff_preview

                diff_preview = build_file_edit_diff_preview(
                    tool_name,
                    arguments,
                    workspace_root=workspace_root,
                )
            except Exception:
                diff_preview = None
        self.diff_preview: Optional[str] = diff_preview
        self.diff_view: Optional[QTextBrowser] = None
        if diff_preview:
            diff_box = QTextBrowser()
            diff_box.setObjectName("policyApprovalDiff")
            diff_box.setOpenExternalLinks(False)
            diff_box.setReadOnly(True)
            diff_box.setMaximumHeight(220)
            diff_box.setHtml(_format_diff_preview_html(diff_preview))
            layout.addWidget(diff_box)
            self.diff_view = diff_box

        row = QHBoxLayout()
        for text, signal in (
            ("Allow Once", self.allow_once),
            ("Allow for Session", self.allow_session),
            ("Deny", self.deny),
        ):
            btn = QPushButton(text)
            btn.setObjectName("policyAllowBtn" if text != "Deny" else "policyDenyBtn")
            btn.clicked.connect(signal.emit)
            row.addWidget(btn)
        row.addStretch()
        layout.addLayout(row)


class StarterCard(QFrame):
    clicked = Signal(str)

    def __init__(
        self,
        meta: str,
        title: str,
        description: str,
        prompt: str,
        icon_path: Optional[Path] = None,
    ):
        super().__init__()
        self.setObjectName("starterCard")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMinimumHeight(0)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.prompt = prompt
        self._hover_t = 0.0
        self._press_t = 0.0

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(6)
        layout.setAlignment(Qt.AlignmentFlag.AlignTop)

        # Row 1: micro-header (tag left, Run ↗ action right)
        meta_row = QHBoxLayout()
        meta_row.setContentsMargins(0, 0, 0, 2)
        meta_row.setSpacing(8)
        meta_label = QLabel(meta)
        meta_label.setObjectName("starterMeta")
        meta_row.addWidget(meta_label, 0, Qt.AlignmentFlag.AlignVCenter)
        meta_row.addStretch(1)
        self._action_label = QLabel("Run ↗")
        self._action_label.setObjectName("starterAction")
        self._action_label.setProperty("hovered", "false")
        meta_row.addWidget(self._action_label, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addLayout(meta_row)

        # Row 2: standalone 18×18 violet outline icon
        if icon_path is not None and icon_path.exists():
            icon_label = QLabel()
            icon_label.setObjectName("starterIcon")
            icon_label.setFixedSize(20, 20)
            icon_label.setPixmap(QIcon(str(icon_path)).pixmap(QSize(18, 18)))
            icon_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            layout.addWidget(icon_label)

        # Row 3: bold 14px title
        title_label = QLabel(title)
        title_label.setObjectName("starterTitle")
        layout.addWidget(title_label)

        # Row 4: crisp muted 12px description
        desc_label = QLabel(description)
        desc_label.setObjectName("starterDesc")
        desc_label.setWordWrap(True)
        desc_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        layout.setSizeConstraint(QVBoxLayout.SizeConstraint.SetMinimumSize)
        layout.addWidget(desc_label)

    def _set_hover_t(self, val: float) -> None:
        self._hover_t = val
        action_color = blend_color(QColor("#8a8ca2"), QColor("#b49cff"), val)
        self._action_label.setStyleSheet(
            f"background: transparent; border: none; color: {action_color.name()}; "
            'font-family: "JetBrains Mono", "Fira Code", monospace; font-size: 10px;'
        )
        self.update()

    def _set_press_t(self, val: float) -> None:
        self._press_t = val
        self.update()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        bg = blend_color(QColor("#0f101a"), QColor("#141624"), self._hover_t)
        if self._press_t > 0.0:
            bg = blend_color(bg, QColor("#1b1d30"), self._press_t)
        border = blend_color(QColor(255, 255, 255, 20), QColor(167, 139, 250, 115), self._hover_t)
        painter.setBrush(bg)
        painter.setPen(QPen(border, 1.0))
        painter.drawRoundedRect(rect, 10.0, 10.0)
        painter.end()

    def enterEvent(self, event) -> None:
        self._action_label.setProperty("hovered", "true")
        animate_float(self, "hover", self._hover_t, 1.0, self._set_hover_t, HOVER_MS)
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._action_label.setProperty("hovered", "false")
        animate_float(self, "hover", self._hover_t, 0.0, self._set_hover_t, HOVER_MS)
        if self._press_t > 0.0:
            animate_float(self, "press", self._press_t, 0.0, self._set_press_t, PRESS_MS)
        super().leaveEvent(event)

    def mousePressEvent(self, event) -> None:
        animate_float(self, "press", self._press_t, 1.0, self._set_press_t, PRESS_MS)
        self.clicked.emit(self.prompt)
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        animate_float(self, "press", self._press_t, 0.0, self._set_press_t, PRESS_MS)
        super().mouseReleaseEvent(event)


class ModernChatDisplay(QWidget):
    starter_prompt = Signal(str)
    stop_requested = Signal()
    policy_decision = Signal(str)  # allow_once / allow_session / deny

    def __init__(self, parent=None):
        super().__init__(parent)
        self.theme_manager = getattr(parent, "theme_manager", ThemeManager())
        self._current_worker = None
        self._temp_bubble = None
        self._current_attachment_path = None
        self._current_image_b64 = None
        self._streaming_text = ""
        self._thinking_card: Optional[ThinkingCard] = None
        self._tool_strips: list[ToolStrip] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.scroll_area = QScrollArea()
        self.scroll_area.setObjectName("chatScrollArea")
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll_widget = QWidget()
        self.scroll_widget.setObjectName("chatScrollWidget")
        self.chat_layout = QVBoxLayout(self.scroll_widget)
        self.chat_layout.setContentsMargins(28, 24, 28, 16)
        self.chat_layout.setSpacing(18)
        self.chat_layout.addStretch(1)
        self.scroll_area.setWidget(self.scroll_widget)
        root.addWidget(self.scroll_area, 1)

        self.welcome = self._build_welcome()
        self.chat_layout.insertWidget(0, self.welcome, 100)

        composer_wrap = QWidget()
        composer_layout = QHBoxLayout(composer_wrap)
        composer_layout.setContentsMargins(24, 6, 24, 20)
        composer_layout.addStretch(0)
        self.input_bar = ModernInputBar(self.theme_manager)
        self.input_bar.stop_requested.connect(self.stop_requested.emit)
        self.input_bar.message_ready.connect(self._handle_user_message)
        self.input_bar.attach_btn.clicked.connect(self._capture_screen)
        composer_layout.addWidget(self.input_bar, 1)
        composer_layout.addStretch(0)
        root.addWidget(composer_wrap)

        # Compatibility aliases used by MainWindow.
        self.settings_btn = QPushButton("Settings")
        self.settings_btn.hide()
        self.watermark = self.welcome
        self.swarm_hud = QWidget()
        self.swarm_hud.hide()

    def _build_welcome(self) -> QWidget:
        page = QWidget()
        page.setObjectName("welcomePage")
        page.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        layout = QVBoxLayout(page)
        layout.setContentsMargins(32, 16, 32, 24)
        layout.setSpacing(12)
        layout.addStretch(3)

        pill = QLabel("● Open source · Local-first")
        pill.setObjectName("welcomePill")
        pill.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(pill, 0, Qt.AlignmentFlag.AlignHCenter)

        hero = QLabel('Zelyr<span style="color:#a78bfa;">.</span>')
        hero.setObjectName("welcomeHero")
        hero.setAlignment(Qt.AlignmentFlag.AlignCenter)
        hero.setTextFormat(Qt.TextFormat.RichText)
        layout.addWidget(hero)

        tagline = QLabel(
            'Your AI. Your machine. <span style="color:#a78bfa;">Your rules.</span>'
        )
        tagline.setObjectName("welcomeTagline")
        tagline.setTextFormat(Qt.TextFormat.RichText)
        tagline.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(tagline)

        icons_dir = Path(__file__).resolve().parent.parent / "assets" / "icons"
        grid_wrap = QWidget()
        grid_wrap.setObjectName("starterGridWrap")
        grid_wrap.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)
        grid_wrap.setAutoFillBackground(False)
        grid_wrap.setMaximumWidth(680)
        grid_wrap.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        grid = QGridLayout(grid_wrap)
        grid.setContentsMargins(0, 16, 0, 0)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(10)
        starters = [
            ("01 / HEALTH", "System Health Check", "CPU, RAM, GPU, and disk status", "Check my CPU, RAM, GPU VRAM, and disk usage.", "activity.svg"),
            ("02 / FILES", "Organize Files", "Sort messy folders safely", "Help me organize the files in my Downloads folder safely.", "folder.svg"),
            ("03 / WORKSPACE", "Inspect Workspace", "Git status and recent commits", "Inspect this workspace: summarize git status, recent commits, and project structure.", "git-branch.svg"),
            ("04 / DESKTOP", "PC Automation", "Open windows and local services", "List my open windows and check which local services are running.", "layout-grid.svg"),
        ]
        for i, (meta, title, desc, prompt, icon_name) in enumerate(starters):
            card = StarterCard(meta, title, desc, prompt, icon_path=icons_dir / icon_name)
            card.clicked.connect(self.starter_prompt.emit)
            grid.addWidget(card, i // 2, i % 2)
        grid_row = QHBoxLayout()
        grid_row.setContentsMargins(0, 0, 0, 0)
        grid_row.addStretch(1)
        grid_row.addWidget(grid_wrap, 10)
        grid_row.addStretch(1)
        layout.addLayout(grid_row)
        layout.addStretch(2)
        return page

    def set_streaming(self, streaming: bool) -> None:
        self.input_bar.set_streaming(streaming)

    def clear_messages(self) -> None:
        for i in reversed(range(self.chat_layout.count())):
            item = self.chat_layout.itemAt(i)
            widget = item.widget()
            if widget is not None and widget is not self.welcome:
                widget.hide()
                widget.deleteLater()
        self.welcome.show()
        self._thinking_card = None
        self._tool_strips.clear()

    def _insert_before_stretch(self, widget: QWidget) -> None:
        index = max(0, self.chat_layout.count() - 1)
        self.chat_layout.insertWidget(index, widget)

    def add_bubble(self, role: str, text: str) -> ModernChatBubble:
        self.welcome.hide()
        bubble = ModernChatBubble(role, text, self.theme_manager)
        if role == "user":
            row = QWidget()
            row.setObjectName("userBubbleRow")
            row.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(0, 0, 0, 0)
            row_layout.addStretch(1)
            row_layout.addWidget(bubble, 0, Qt.AlignmentFlag.AlignRight)
            self._insert_before_stretch(row)
            fade_in_widget(row, duration_ms=FADE_IN_MS)
        else:
            self._insert_before_stretch(bubble)
            fade_in_widget(bubble, duration_ms=FADE_IN_MS)
        self._scroll_to_bottom()
        return bubble

    def add_thinking_card(self) -> ThinkingCard:
        self.welcome.hide()
        card = ThinkingCard(self.theme_manager)
        self._thinking_card = card
        self._insert_before_stretch(card)
        self._scroll_to_bottom()
        return card

    def finish_thinking(self) -> None:
        if self._thinking_card is not None:
            self._thinking_card.finish()

    def add_tool_strip(self, tool_name: str, arguments: str = "", status: str = "running") -> ToolStrip:
        strip = ToolStrip(tool_name, arguments, status)
        self._tool_strips.append(strip)
        self._insert_before_stretch(strip)
        return strip

    def add_policy_approval(
        self,
        tool_name: str,
        arguments: Any,
        *,
        diff_preview: Optional[str] = None,
        workspace_root: Any = None,
    ) -> PolicyApprovalCard:
        card = PolicyApprovalCard(
            tool_name,
            arguments,
            diff_preview=diff_preview,
            workspace_root=workspace_root,
        )
        card.allow_once.connect(lambda: self.policy_decision.emit("allow_once"))
        card.allow_session.connect(lambda: self.policy_decision.emit("allow_session"))
        card.deny.connect(lambda: self.policy_decision.emit("deny"))
        self._insert_before_stretch(card)
        self._scroll_to_bottom()
        return card

    def _scroll_to_bottom(self) -> None:
        QTimer.singleShot(0, lambda: self.scroll_area.verticalScrollBar().setValue(
            self.scroll_area.verticalScrollBar().maximum()
        ))

    def _capture_screen(self) -> None:
        try:
            result = subprocess.run(["grim", "-c", "-"], capture_output=True, check=True)
            self._current_image_b64 = base64.b64encode(result.stdout).decode("utf-8")
        except Exception as exc:
            self.add_bubble("tool", f"Screenshot unavailable: {exc}")

    def _handle_user_message(self, text: str) -> None:
        self.add_bubble("user", text)
        self.set_streaming(True)
        self._thinking_card = None
        self._streaming_text = ""
        self._temp_bubble = self.add_bubble("assistant", "Thinking...")
        from zelyr.gui.workers import InferenceWorker

        worker = InferenceWorker(text, image_b64=self._current_image_b64, parent=self)
        self._current_worker = worker
        worker.response_received.connect(self._on_inference_response)
        worker.error_received.connect(self._on_inference_error)
        worker.token_received.connect(self._on_token_received)
        worker.finished.connect(lambda: self.set_streaming(False))
        worker.start()
        self._current_image_b64 = None

    def _on_token_received(self, token: str) -> None:
        if self._temp_bubble:
            self._streaming_text += token
            self._temp_bubble.set_text(self._streaming_text)

    def _on_inference_response(self, text: str) -> None:
        if self._temp_bubble:
            self._temp_bubble.set_text(text)
            self._temp_bubble = None
        self._current_worker = None
        self.set_streaming(False)

    def _on_inference_error(self, error_msg: str) -> None:
        if self._temp_bubble:
            self._temp_bubble.set_text(error_msg)
            self._temp_bubble = None
        self._current_worker = None
        self.set_streaming(False)

    def cancel_active_worker(self) -> None:
        worker = self._current_worker
        if worker is not None:
            try:
                worker.requestInterruption()
            except Exception:
                pass
            self._current_worker = None
        self.set_streaming(False)
        if self._temp_bubble is not None:
            self._temp_bubble.set_text("│ stopped")
            self._temp_bubble = None

    # Compatibility helpers.
    def set_status(self, _text: str) -> None:
        return

    def clear_status(self) -> None:
        return

    def attach_image(self, filepath: str) -> None:
        self._current_attachment_path = filepath

    def clear_attachment(self) -> None:
        self._current_attachment_path = None

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
