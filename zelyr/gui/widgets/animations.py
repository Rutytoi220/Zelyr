"""Snappy, interrupt-safe OutCubic micro-animations for Zelyr Desktop (Qt)."""

from __future__ import annotations

import os
from typing import Callable, Optional

from PySide6.QtCore import (
    QEasingCurve,
    QObject,
    QPropertyAnimation,
    QVariantAnimation,
)
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QGraphicsOpacityEffect, QWidget

FAST_CURVE = QEasingCurve.Type.OutCubic
HOVER_MS = 130
FOCUS_MS = 120
PRESS_MS = 100
FADE_IN_MS = 180
SIDEBAR_MS = 160

_ACTIVE_ANIMS: dict[tuple[int, str], QVariantAnimation] = {}


def animations_enabled() -> bool:
    """Respect offscreen test mode and explicit reduced-motion env flags."""
    if os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen":
        return False
    for var in ("ZELYR_REDUCED_MOTION", "ZELYR_DISABLE_ANIMATIONS"):
        if os.environ.get(var, "").strip().lower() in {"1", "true", "yes", "on"}:
            return False
    return True


def blend_color(start: QColor, end: QColor, t: float) -> QColor:
    """Linearly interpolate RGBA between two QColors."""
    u = max(0.0, min(1.0, float(t)))
    return QColor(
        round(start.red() + (end.red() - start.red()) * u),
        round(start.green() + (end.green() - start.green()) * u),
        round(start.blue() + (end.blue() - start.blue()) * u),
        round(start.alpha() + (end.alpha() - start.alpha()) * u),
    )


def stop_widget_animation(widget: QObject, key: str) -> None:
    """Stop and forget any running animation for ``(widget, key)``."""
    slot = (id(widget), key)
    existing = _ACTIVE_ANIMS.pop(slot, None)
    if existing is not None:
        try:
            existing.stop()
            existing.deleteLater()
        except RuntimeError:
            pass


def animate_float(
    widget: QWidget,
    key: str,
    start: float,
    end: float,
    on_value: Callable[[float], None],
    duration_ms: int = HOVER_MS,
    on_finished: Optional[Callable[[], None]] = None,
) -> Optional[QVariantAnimation]:
    """Interrupt-safe OutCubic float tween (100-160ms)."""
    stop_widget_animation(widget, key)
    if not animations_enabled() or duration_ms <= 0:
        on_value(end)
        if on_finished is not None:
            on_finished()
        return None

    anim = QVariantAnimation(widget)
    anim.setDuration(max(1, min(int(duration_ms), 220)))
    anim.setEasingCurve(FAST_CURVE)
    anim.setStartValue(float(start))
    anim.setEndValue(float(end))
    slot = (id(widget), key)

    def _on_val(val) -> None:
        try:
            on_value(float(val))
        except RuntimeError:
            stop_widget_animation(widget, key)

    def _on_done() -> None:
        if _ACTIVE_ANIMS.get(slot) is anim:
            _ACTIVE_ANIMS.pop(slot, None)
        if on_finished is not None:
            on_finished()

    anim.valueChanged.connect(_on_val)
    anim.finished.connect(_on_done)
    _ACTIVE_ANIMS[slot] = anim
    anim.start()
    return anim


def animate_property(
    widget: QWidget,
    prop_name: str,
    start: int,
    end: int,
    duration_ms: int = SIDEBAR_MS,
    on_finished: Optional[Callable[[], None]] = None,
) -> Optional[QPropertyAnimation]:
    """Interrupt-safe OutCubic property animation (100-160ms)."""
    stop_widget_animation(widget, prop_name)
    if not animations_enabled() or duration_ms <= 0:
        widget.setProperty(prop_name, end)
        if on_finished is not None:
            on_finished()
        return None

    anim = QPropertyAnimation(widget, prop_name.encode("ascii"), widget)
    anim.setDuration(max(1, min(int(duration_ms), 220)))
    anim.setEasingCurve(FAST_CURVE)
    anim.setStartValue(start)
    anim.setEndValue(end)
    slot = (id(widget), prop_name)

    def _on_done() -> None:
        if _ACTIVE_ANIMS.get(slot) is anim:
            _ACTIVE_ANIMS.pop(slot, None)
        if on_finished is not None:
            on_finished()

    anim.finished.connect(_on_done)
    _ACTIVE_ANIMS[slot] = anim
    anim.start()
    return anim


def fade_in_widget(
    widget: QWidget,
    duration_ms: int = FADE_IN_MS,
) -> Optional[QPropertyAnimation]:
    """Fade a newly inserted widget from 0.0 -> 1.0, then strip the effect."""
    stop_widget_animation(widget, "opacity")
    if not animations_enabled() or duration_ms <= 0:
        return None

    effect = QGraphicsOpacityEffect(widget)
    effect.setOpacity(0.0)
    widget.setGraphicsEffect(effect)

    anim = QPropertyAnimation(effect, b"opacity", widget)
    anim.setDuration(max(1, min(int(duration_ms), 220)))
    anim.setEasingCurve(FAST_CURVE)
    anim.setStartValue(0.0)
    anim.setEndValue(1.0)
    slot = (id(widget), "opacity")

    def _cleanup() -> None:
        if _ACTIVE_ANIMS.get(slot) is anim:
            _ACTIVE_ANIMS.pop(slot, None)
        try:
            if widget.graphicsEffect() is effect:
                widget.setGraphicsEffect(None)
        except RuntimeError:
            pass

    anim.finished.connect(_cleanup)
    _ACTIVE_ANIMS[slot] = anim
    anim.start()
    return anim
