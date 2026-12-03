"""
VOX Onboarding Tour (Google Material 3 — 4 Calm Steps)
======================================================
Minimal, calm, decluttered desktop walkthrough with smooth motion and smart launch rules:
  Step 1: Welcome   — Clear value hero, live breathing Flow Bar preview, 3 concise tiles
  Step 2: Setup     — Visual Light/Dark theme swatches, Flow Bar edge pills, live mic test
  Step 3: Shortcuts — Tactile keycaps + hands-free & Hinglish toggles
  Step 4: Try VOX   — Spacious live dictation sandbox (zero focus-steal) + instant demo

Smart Launch Policy (`should_auto_show_onboarding_tour`):
  - Auto-shows ONCE for genuine first-time users on their first visible interactive launch
    (or first Dashboard open after silent Windows login boot).
  - NEVER auto-shows on subsequent launches after Finish, Skip, Esc, or clicking X.
  - NEVER auto-shows for existing/upgraded users who already have saved meetings/dictations.
  - NEVER interrupts an active Zoom/Teams/Meet call, recording, or active dictation.
  - Always replayable on demand from Sidebar "Tour", Settings, or Command Palette (resets to Step 1).
"""

from __future__ import annotations

import math
import os
import threading
import time
from typing import Any, List, Optional

import numpy as np
from PyQt6.QtCore import (
    QEasingCurve,
    QPoint,
    QPropertyAnimation,
    QRectF,
    Qt,
    QTimer,
    QVariantAnimation,
    pyqtSignal,
)
from PyQt6.QtGui import (
    QBrush,
    QColor,
    QIcon,
    QKeyEvent,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QTextCursor,
)
from PyQt6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QFrame,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from voxlocal import __version__ as VOX_VERSION
from voxlocal.audio.devices import AudioDeviceManager, compute_rms_level, to_mono_f32
from voxlocal.core.logger import get_logger
from voxlocal.engine.dictation_processor import DictationProcessor
from voxlocal.ui.animations import (
    MultiChannelEqualizerWidget,
    VoxMotion,
    is_reduced_motion_enabled,
)
from voxlocal.ui.components import VoxToggleSwitch
from voxlocal.ui.floating_pill import DynamicWaveformCapsule
from voxlocal.ui.theme import (
    create_app_pixmap,
    get_dialog_stylesheet,
    get_theme_tokens,
    get_ui_font,
)

logger = get_logger("ui.onboarding")


_TRY_IT_PROMPTS = [
    (
        "Self-correction",
        "Let's move the sprint review to Tuesday, actually make that Thursday at 3 PM.",
    ),
    (
        "Teams note",
        "Hey team, comma, the Q4 deck is ready for review, period.",
    ),
    (
        "Checklist",
        "Follow up with Finance tomorrow, new line, confirm rollout timing with QA.",
    ),
]


def _persist_onboarding_completed(config: Any, controller: Any = None) -> None:
    """Persist onboarding completion state reliably across config / controller."""
    if controller is not None and hasattr(controller, "update_setting"):
        try:
            controller.update_setting("first_run_done", True)
            controller.update_setting("onboarding_completed", True)
            controller.update_setting("onboarding_version_seen", str(VOX_VERSION))
            return
        except Exception as exc:
            logger.debug("update_setting fallback for onboarding state: %s", exc)
    if config is not None:
        try:
            config.first_run_done = True
            config.onboarding_completed = True
            if hasattr(config, "onboarding_version_seen"):
                config.onboarding_version_seen = str(VOX_VERSION)
            if hasattr(config, "save"):
                config.save()
        except Exception as exc:
            logger.debug("config.save fallback for onboarding state: %s", exc)


def _db_has_existing_user_activity(db: Any) -> bool:
    """Fast read-only check for existing meetings or dictations (upgrading/established user)."""
    if db is None:
        return False
    try:
        if hasattr(db, "list_meetings"):
            meetings = db.list_meetings(limit=1)
            if meetings:
                return True
    except Exception:
        pass
    try:
        if hasattr(db, "list_dictations"):
            dictations = db.list_dictations(limit=1)
            if dictations:
                return True
    except Exception:
        pass
    return False


def _has_active_call_or_session(call_detector: Any = None, controller: Any = None) -> bool:
    """Return True if a live call, recording, or active dictation should not be interrupted."""
    if call_detector is not None:
        try:
            if getattr(call_detector, "active_session", None) is not None:
                return True
            if bool(getattr(call_detector, "is_call_active", False)):
                return True
        except Exception:
            pass
    if controller is not None:
        try:
            mtg_state = str(getattr(controller, "meeting_state", "idle") or "idle").lower()
            if mtg_state in ("recording", "paused", "stopping", "transcribing"):
                return True
        except Exception:
            pass
        try:
            recorder = getattr(controller, "meeting_recorder", None)
            if recorder is not None and bool(getattr(recorder, "is_recording", False)):
                return True
        except Exception:
            pass
        try:
            dict_state = str(
                getattr(controller, "dictation_state", None)
                or getattr(controller, "_dictation_state", "idle")
                or "idle"
            ).lower()
            if dict_state in ("starting", "listening", "speaking", "hands_free", "processing"):
                return True
        except Exception:
            pass
    return False


def should_auto_show_onboarding_tour(
    config: Any,
    db: Any = None,
    call_detector: Any = None,
    controller: Any = None,
    *,
    start_hidden: bool = False,
    smoke_test_ms: int = 0,
    persist_existing_user: bool = True,
) -> bool:
    """
    Decide whether the onboarding tour should auto-open on launch.

    Shows ONCE for genuine first-time users on their first visible interactive launch.
    Suppresses auto-show for returning users, dismissed/skipped tours, silent tray startup,
    smoke tests, established users upgrading with existing history, and active meetings/calls.
    """
    if smoke_test_ms > 0 or start_hidden or config is None:
        return False

    if bool(getattr(config, "onboarding_completed", False)) or bool(
        getattr(config, "first_run_done", False)
    ):
        return False

    # Established user upgrading from an earlier release or restored DB: do not nag with beginner tour
    if _db_has_existing_user_activity(db):
        if persist_existing_user:
            _persist_onboarding_completed(config, controller=controller)
        return False

    # Never pop an onboarding dialog on top of a live call, recording, or active dictation
    if _has_active_call_or_session(call_detector=call_detector, controller=controller):
        return False

    return True


class _AnimatedStepProgressBar(QProgressBar):
    """
    Slim Material 3 progress bar that preserves exact integer `value()` (1..4)
    while smoothly gliding its visual fill with OutCubic motion.
    """

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setRange(0, 4)
        self.setTextVisible(False)
        self.setFixedHeight(4)
        self._visual_value: float = 1.0
        self._track_color = QColor("#E2E8F0")
        self._fill_color = QColor("#1967D2")
        self._reduced_motion = False

        self._anim = QVariantAnimation(self)
        self._anim.setDuration(260)
        self._anim.setEasingCurve(VoxMotion.QUIET_LUXURY)
        self._anim.valueChanged.connect(self._on_anim_value)
        super().setValue(1)

    def set_reduced_motion(self, enabled: bool) -> None:
        self._reduced_motion = bool(enabled)

    def set_colors(self, track_hex: str, fill_hex: str) -> None:
        self._track_color = QColor(track_hex)
        self._fill_color = QColor(fill_hex)
        self.update()

    def setValue(self, value: int) -> None:
        clamped = max(self.minimum(), min(self.maximum(), int(value)))
        super().setValue(clamped)
        target = float(clamped)
        if self._reduced_motion or not self.isVisible():
            self._anim.stop()
            self._visual_value = target
            self.update()
            return
        self._anim.stop()
        self._anim.setStartValue(self._visual_value)
        self._anim.setEndValue(target)
        self._anim.start()

    def _on_anim_value(self, val: Any) -> None:
        self._visual_value = float(val)
        self.update()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(0.0, 0.0, float(self.width()), float(self.height()))
        radius = rect.height() / 2.0

        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(self._track_color))
        p.drawRoundedRect(rect, radius, radius)

        span = max(1.0, float(self.maximum() - self.minimum()))
        ratio = max(0.0, min(1.0, (self._visual_value - float(self.minimum())) / span))
        fill_w = max(rect.height(), rect.width() * ratio) if ratio > 0.0 else 0.0
        if fill_w > 0.0:
            p.setBrush(QBrush(self._fill_color))
            p.drawRoundedRect(QRectF(0.0, 0.0, fill_w, rect.height()), radius, radius)
        p.end()


class _StepDotButton(QPushButton):
    """Minimal Google-style step indicator dot that morphs smoothly into an active pill."""

    def __init__(self, step_index: int, step_name: str, parent: Optional[QWidget] = None) -> None:
        super().__init__("", parent)
        self._step_index = step_index
        self._step_name = step_name
        self._dot_width = 8
        self._color = QColor("#CBD5E1")
        self._reduced_motion = False

        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setToolTip(f"{step_index + 1}. {step_name}")
        self.setAccessibleName(f"Step {step_index + 1}: {step_name}")
        self.setStyleSheet("min-height: 0px; min-width: 0px; padding: 0px; border: none; background: transparent;")
        self.setFixedSize(8, 8)

        self._w_anim = QVariantAnimation(self)
        self._w_anim.setDuration(220)
        self._w_anim.setEasingCurve(VoxMotion.QUIET_LUXURY)
        self._w_anim.valueChanged.connect(self._apply_width)

    def set_reduced_motion(self, enabled: bool) -> None:
        self._reduced_motion = bool(enabled)

    def set_dot_state(self, active: bool, color_hex: str) -> None:
        self._color = QColor(color_hex)
        target_w = 24 if active else 8
        if self._reduced_motion or not self.isVisible():
            self._w_anim.stop()
            self._apply_width(target_w)
        elif target_w != self._dot_width:
            self._w_anim.stop()
            self._w_anim.setStartValue(self._dot_width)
            self._w_anim.setEndValue(target_w)
            self._w_anim.start()
        self.update()

    def _apply_width(self, val: Any) -> None:
        self._dot_width = max(8, int(round(float(val))))
        self.setFixedSize(self._dot_width, 8)
        self.update()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(self._color))
        p.drawRoundedRect(QRectF(0.0, 0.0, float(self.width()), float(self.height())), 4.0, 4.0)
        p.end()


def _make_mic_icon(color_hex: str = "#FFFFFF") -> QIcon:
    """Render a crisp 2x DPI vector microphone icon (immune to font emoji fallback boxes)."""
    pm = QPixmap(28, 28)
    pm.setDevicePixelRatio(2.0)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    col = QColor(color_hex)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QBrush(col))
    # Mic capsule
    p.drawRoundedRect(QRectF(4.8, 1.5, 4.4, 7.2), 2.2, 2.2)
    # Mic arc & stand
    pen = QPen(col, 1.4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawArc(QRectF(3.0, 3.8, 8.0, 6.8), 180 * 16, 180 * 16)
    p.drawLine(QRectF(7.0, 10.6, 0.0, 2.0).topLeft(), QRectF(7.0, 10.6, 0.0, 2.0).bottomLeft())
    p.drawLine(QRectF(5.0, 12.6, 4.0, 0.0).topLeft(), QRectF(5.0, 12.6, 4.0, 0.0).topRight())
    p.end()
    return QIcon(pm)


def _make_stop_icon(color_hex: str = "#FFFFFF") -> QIcon:
    """Render a crisp 2x DPI rounded-square stop glyph."""
    pm = QPixmap(28, 28)
    pm.setDevicePixelRatio(2.0)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QBrush(QColor(color_hex)))
    p.drawRoundedRect(QRectF(3.2, 3.2, 7.6, 7.6), 2.0, 2.0)
    p.end()
    return QIcon(pm)


class _HeroVoiceWave(QWidget):
    """Sculpted 12-bar acoustic waveform for the Step 1 FlowBar preview capsule."""

    _BASE_PROFILE = (0.28, 0.48, 0.72, 0.56, 0.92, 1.00, 0.78, 0.96, 0.62, 0.80, 0.45, 0.26)

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._phase = 0.0
        self._level = 0.45
        self.setFixedSize(62, 22)

    def set_level(self, level: float) -> None:
        self._level = max(0.20, min(1.0, float(level)))
        self._phase += 0.24
        self.update()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setPen(Qt.PenStyle.NoPen)
        n = len(self._BASE_PROFILE)
        bar_w = 2.6
        gap = (float(self.width()) - n * bar_w) / max(1, n - 1)
        mid_y = float(self.height()) / 2.0
        max_h = float(self.height()) - 4.0

        for i, base in enumerate(self._BASE_PROFILE):
            mod = 0.76 + 0.24 * math.sin(self._phase + i * 0.65)
            h = max(3.5, max_h * base * (0.55 + 0.45 * self._level) * mod)
            x = i * (bar_w + gap)
            alpha = int(175 + 80 * base)
            p.setBrush(QBrush(QColor(226, 232, 240, min(255, alpha))))
            p.drawRoundedRect(QRectF(x, mid_y - h / 2.0, bar_w, h), 1.3, 1.3)
        p.end()


class _ChevronComboBox(QComboBox):
    """QComboBox with a crisp Material 3 vector chevron on the right edge."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._chevron_color = QColor("#475569")

    def set_chevron_color(self, color_hex: str) -> None:
        self._chevron_color = QColor(color_hex)
        self.update()

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        cx = float(self.width()) - 16.0
        cy = float(self.height()) / 2.0
        p.setPen(
            QPen(
                self._chevron_color,
                1.6,
                Qt.PenStyle.SolidLine,
                Qt.PenCapStyle.RoundCap,
                Qt.PenJoinStyle.RoundJoin,
            )
        )
        path = QPainterPath()
        path.moveTo(cx - 4.0, cy - 1.8)
        path.lineTo(cx, cy + 2.2)
        path.lineTo(cx + 4.0, cy - 1.8)
        p.drawPath(path)
        p.end()


class _ThemeSwatchButton(QPushButton):
    """Clean Material 3 visual theme card with miniature window preview swatch."""

    def __init__(self, mode: str, label: str, parent: Optional[QWidget] = None) -> None:
        super().__init__(label, parent)
        self._mode = mode  # "light" | "dark"
        self._label = label
        self._ui_theme = "light"
        self._hovered = False
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setStyleSheet("min-height: 64px; max-height: 64px; padding: 0px; border: none; background: transparent;")
        self.setFixedHeight(64)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def set_ui_theme(self, theme: str) -> None:
        self._ui_theme = (theme or "light").lower()
        self.update()

    def enterEvent(self, event) -> None:
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, _event) -> None:
        t = get_theme_tokens(self._ui_theme)
        active = self.isChecked()

        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        rect = QRectF(1.0, 1.0, float(self.width() - 2), float(self.height() - 2))
        bg = QColor(t["accent_dawn_tint"] if active else (t["surface_hover"] if self._hovered else t["surface_secondary"]))
        border_col = QColor(t["accent_fathom"] if active else (t["line_hover"] if self._hovered else t["line"]))
        pen_w = 2.0 if active else 1.0

        p.setPen(QPen(border_col, pen_w))
        p.setBrush(QBrush(bg))
        p.drawRoundedRect(rect, 12.0, 12.0)

        # Miniature window swatch on left (48 x 34)
        sw_x = 14.0
        sw_y = (float(self.height()) - 34.0) / 2.0
        sw_rect = QRectF(sw_x, sw_y, 48.0, 34.0)
        is_dark_swatch = self._mode == "dark"
        sw_bg = QColor("#181A20" if is_dark_swatch else "#FFFFFF")
        sw_side = QColor("#222630" if is_dark_swatch else "#F1F5F9")
        sw_border = QColor("#334155" if is_dark_swatch else "#CBD5E1")
        sw_line = QColor("#475569" if is_dark_swatch else "#CBD5E1")
        sw_accent = QColor("#60A5FA" if is_dark_swatch else "#1967D2")

        clip = QPainterPath()
        clip.addRoundedRect(sw_rect, 6.0, 6.0)
        p.save()
        p.setClipPath(clip)
        p.fillRect(sw_rect, sw_bg)
        p.fillRect(QRectF(sw_x, sw_y, 14.0, 34.0), sw_side)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(sw_accent))
        p.drawRoundedRect(QRectF(sw_x + 19.0, sw_y + 8.0, 16.0, 4.0), 2.0, 2.0)
        p.setBrush(QBrush(sw_line))
        p.drawRoundedRect(QRectF(sw_x + 19.0, sw_y + 16.0, 22.0, 3.0), 1.5, 1.5)
        p.drawRoundedRect(QRectF(sw_x + 19.0, sw_y + 22.0, 14.0, 3.0), 1.5, 1.5)
        p.restore()

        p.setPen(QPen(sw_border, 1.0))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(sw_rect, 6.0, 6.0)

        # Crisp label text
        p.setPen(QColor(t["text"]))
        p.setFont(get_ui_font(13.5, 600 if active else 500))
        text_rect = QRectF(sw_x + 60.0, 0.0, float(self.width()) - (sw_x + 92.0), float(self.height()))
        p.drawText(text_rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, self._label)

        # Minimal active check circle on right
        cx = float(self.width()) - 22.0
        cy = float(self.height()) / 2.0
        if active:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QBrush(QColor(t["accent_fathom"])))
            p.drawEllipse(QRectF(cx - 8.0, cy - 8.0, 16.0, 16.0))
            chk_color = "#0B0F19" if self._ui_theme == "dark" else "#FFFFFF"
            p.setPen(QPen(QColor(chk_color), 1.9, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
            chk = QPainterPath()
            chk.moveTo(cx - 3.6, cy + 0.2)
            chk.lineTo(cx - 0.8, cy + 3.0)
            chk.lineTo(cx + 4.0, cy - 2.6)
            p.drawPath(chk)
        else:
            p.setPen(QPen(QColor(t["line_hover"]), 1.4))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawEllipse(QRectF(cx - 7.0, cy - 7.0, 14.0, 14.0))

        p.end()


class VoxOnboardingWizard(QDialog):
    """Calm, Google Material 3 4-step onboarding tour with live voice testing & smooth motion."""

    _mic_probe_level = pyqtSignal(float)
    _mic_probe_error = pyqtSignal(str)
    tour_dismissed = pyqtSignal(bool)  # True = skipped/closed early on first run, False = completed

    def __init__(self, controller, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.controller = controller
        self._theme = getattr(controller, "theme", "light") if controller else "light"
        self._step_names = ["Welcome", "Setup", "Shortcuts", "Try VOX"]
        self._step_pills: List[_StepDotButton] = []
        self._edge_buttons: List[tuple[str, QPushButton]] = []

        self._mic_probe_stop = threading.Event()
        self._mic_probe_thread: Optional[threading.Thread] = None
        self._tiy_received_text: bool = False
        self._tiy_active_state: str = "idle"
        self._closing_for_app_exit: bool = False
        self._accepted_cleanly: bool = False
        self._dismiss_notified: bool = False
        self._is_replay: bool = False
        self._page_fade_anim: Optional[QPropertyAnimation] = None
        self._wave_phase: float = 0.0

        self._welcome_wave_timer = QTimer(self)
        self._welcome_wave_timer.setInterval(65)
        self._welcome_wave_timer.timeout.connect(self._tick_welcome_wave)

        self.setObjectName("voxOnboardingWizard")
        self.setWindowTitle("Welcome to VOX")
        self.setMinimumSize(680, 500)
        self.resize(760, 548)

        self._build_ui()
        self._connect_signals()
        self.apply_theme(self._theme)
        self._go_to_step(0, animate=False)

    def _is_reduced_motion(self) -> bool:
        cfg = getattr(self.controller, "config", None) if self.controller else None
        if is_reduced_motion_enabled(cfg):
            return True
        if os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen":
            return True
        return False

    # ------------------------------------------------------------------
    # Construction (Google M3 — Calm, Airy, High Whitespace)
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(36, 26, 36, 26)
        root.setSpacing(14)

        # Minimal Header: Brand mark on left · Animated step dots + quiet step count on right
        hdr = QHBoxLayout()
        hdr.setSpacing(10)

        self.brand_mark = QLabel()
        self.brand_mark.setFixedSize(24, 24)
        hdr.addWidget(self.brand_mark)

        brand_title = QLabel("VOX")
        brand_title.setFont(get_ui_font(14.5, 700))
        hdr.addWidget(brand_title)

        hdr.addStretch()

        self._pills_wrap = QFrame()
        self._pills_wrap.setStyleSheet("background: transparent; border: none;")
        pills_lay = QHBoxLayout(self._pills_wrap)
        pills_lay.setContentsMargins(0, 0, 0, 0)
        pills_lay.setSpacing(6)
        reduced = self._is_reduced_motion()
        for i, sname in enumerate(self._step_names):
            dot = _StepDotButton(i, sname, self._pills_wrap)
            dot.set_reduced_motion(reduced)
            dot.clicked.connect(lambda _c=False, idx=i: self._go_to_step(idx))
            pills_lay.addWidget(dot)
            self._step_pills.append(dot)
        hdr.addWidget(self._pills_wrap)

        hdr.addSpacing(8)
        self.lbl_step = QLabel("Step 1 of 4")
        self.lbl_step.setObjectName("mutedLabel")
        self.lbl_step.setFont(get_ui_font(11.5, 500))
        hdr.addWidget(self.lbl_step)
        root.addLayout(hdr)

        # Smooth animated 4px progress bar (logical value 1..4 preserved for API/tests)
        self.progress_bar = _AnimatedStepProgressBar(self)
        self.progress_bar.set_reduced_motion(self._is_reduced_motion())
        root.addWidget(self.progress_bar)

        # Pages
        self.stack = QStackedWidget()
        self.stack.addWidget(self._build_step_welcome())
        self.stack.addWidget(self._build_step_setup())
        self.stack.addWidget(self._build_step_shortcuts())
        self.stack.addWidget(self._build_step_try_it_out())
        root.addWidget(self.stack, 1)

        # Clean Footer Action Row
        foot = QHBoxLayout()
        foot.setSpacing(10)

        self.btn_skip = QPushButton("Skip")
        self.btn_skip.setObjectName("ghostBtn")
        self.btn_skip.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_skip.clicked.connect(self._skip_tour)
        foot.addWidget(self.btn_skip)

        foot.addStretch()

        self.btn_back = QPushButton("Back")
        self.btn_back.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_back.clicked.connect(self._prev_step)
        foot.addWidget(self.btn_back)

        self.btn_next = QPushButton("Get started")
        self.btn_next.setObjectName("primaryBtn")
        self.btn_next.setMinimumWidth(116)
        self.btn_next.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_next.clicked.connect(self._next_step)
        foot.addWidget(self.btn_next)
        root.addLayout(foot)

    def _build_step_welcome(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 8, 0, 4)
        lay.setSpacing(18)

        lay.addStretch(1)

        # Clean centered editorial hero (no eyebrow, no dense copy)
        hero_wrap = QVBoxLayout()
        hero_wrap.setSpacing(6)

        headline = QLabel("Don’t type, just speak.")
        headline.setObjectName("onbHeadline")
        headline.setFont(get_ui_font(29, 600))
        headline.setAlignment(Qt.AlignmentFlag.AlignCenter)
        hero_wrap.addWidget(headline)

        sub = QLabel("Local voice dictation and private meeting notes on your PC.")
        sub.setObjectName("mutedLabel")
        sub.setFont(get_ui_font(13.5, 400))
        sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
        sub.setWordWrap(True)
        hero_wrap.addWidget(sub)
        lay.addLayout(hero_wrap)

        # Centered Live Breathing Obsidian FlowBar Preview
        cap_row = QHBoxLayout()
        cap_row.addStretch()

        self.welcome_capsule = QFrame()
        self.welcome_capsule.setFixedHeight(44)
        self.welcome_capsule.setStyleSheet(
            "QFrame { background-color: #0B0F19; border: 1px solid #263145; border-radius: 22px; }"
        )
        cap_lay = QHBoxLayout(self.welcome_capsule)
        cap_lay.setContentsMargins(16, 6, 16, 6)
        cap_lay.setSpacing(12)

        cap_dot = QLabel("●")
        cap_dot.setStyleSheet("color: #34D399; font-size: 9px; border: none; background: transparent;")
        cap_lay.addWidget(cap_dot)

        cap_txt = QLabel("VOX Ready")
        cap_txt.setStyleSheet(
            "color: #F8FAFC; font-size: 12.5px; font-weight: 600; border: none; background: transparent;"
        )
        cap_lay.addWidget(cap_txt)

        self.welcome_wave = _HeroVoiceWave(self.welcome_capsule)
        self.welcome_wave.set_level(0.52)
        cap_lay.addWidget(self.welcome_wave)

        mode_chip = QLabel("Ctrl + Win")
        mode_chip.setStyleSheet(
            "background-color: #1E293B; color: #E2E8F0; border: 1px solid #334155;"
            "border-radius: 10px; padding: 2px 9px; font-size: 11px; font-weight: 600;"
        )
        cap_lay.addWidget(mode_chip)

        cap_row.addWidget(self.welcome_capsule)
        cap_row.addStretch()
        lay.addLayout(cap_row)

        # 3 Calm Minimalist Capability Tiles (content-hugging, balanced whitespace)
        cards = QHBoxLayout()
        cards.setSpacing(14)
        for tag, title, desc in [
            ("Dictate", "Any app", "Speak directly into every window."),
            ("Meetings", "Zero bots", "Private notes for Teams & Zoom."),
            ("Offline", "100% local", "AI runs right on your PC."),
        ]:
            card = QFrame()
            card.setObjectName("voxCard")
            card.setMinimumHeight(112)
            card.setMaximumHeight(134)
            cl = QVBoxLayout(card)
            cl.setContentsMargins(18, 15, 18, 15)
            cl.setSpacing(7)

            badge = QLabel(tag)
            badge.setObjectName("onbMicroPill")
            badge.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
            cl.addWidget(badge)

            tl = QLabel(title)
            tl.setFont(get_ui_font(15, 600))
            cl.addWidget(tl)

            dl = QLabel(desc)
            dl.setObjectName("mutedLabel")
            dl.setFont(get_ui_font(12.5, 400))
            dl.setWordWrap(True)
            cl.addWidget(dl)
            cards.addWidget(card, 1)
        lay.addLayout(cards)

        lay.addStretch(1)

        # Quiet single-line local readiness pill (no dense 6-item text dump)
        readiness_row = QHBoxLayout()
        readiness_row.addStretch()

        self.readiness_pill = QFrame()
        self.readiness_pill.setObjectName("onbReadinessPill")
        self.readiness_pill.setFixedHeight(30)
        rd_lay = QHBoxLayout(self.readiness_pill)
        rd_lay.setContentsMargins(14, 0, 14, 0)
        rd_lay.setSpacing(8)

        self._readiness_dot = QLabel("●")
        self._readiness_dot.setStyleSheet("color: #137333; font-size: 9px; background: transparent; border: none;")
        rd_lay.addWidget(self._readiness_dot)

        self.lbl_readiness_title = QLabel("Checking local AI engines...")
        self.lbl_readiness_title.setFont(get_ui_font(12, 600))
        rd_lay.addWidget(self.lbl_readiness_title)

        self.lbl_readiness_items = QLabel("")
        self.lbl_readiness_items.setObjectName("mutedLabel")
        self.lbl_readiness_items.setFont(get_ui_font(11.5, 400))
        self.lbl_readiness_items.setVisible(False)
        rd_lay.addWidget(self.lbl_readiness_items)

        readiness_row.addWidget(self.readiness_pill)
        readiness_row.addStretch()
        lay.addLayout(readiness_row)

        QTimer.singleShot(40, self._refresh_first_run_readiness)
        return page

    def _refresh_first_run_readiness(self) -> None:
        """Populate compact, truthful local engine readiness on Step 1."""
        if not hasattr(self, "lbl_readiness_items"):
            return
        try:
            from voxlocal.core.first_run_health import run_first_run_health_check

            cfg = getattr(self.controller, "config", None)
            report = run_first_run_health_check(config=cfg, verify_hashes=False)
            feats = report.get("features") or {}
            checks = [
                bool(feats.get("vox_installed")),
                bool(feats.get("voice_dictation_ready")),
                bool(feats.get("meeting_transcription_ready")),
                bool(feats.get("speaker_identification_ready")),
                bool(feats.get("meeting_intelligence_ready")),
                bool(feats.get("knowledge_ready")),
            ]
            ready_count = sum(1 for ok in checks if ok)
            total_count = len(checks)

            if report.get("overall_ready"):
                self.lbl_readiness_title.setText("All local AI engines ready")
                self.lbl_readiness_items.setText(f"{ready_count}/{total_count} ready")
                if hasattr(self, "lbl_readiness_items") and hasattr(self.lbl_readiness_items, "setVisible"):
                    self.lbl_readiness_items.setVisible(False)
                if hasattr(self, "_readiness_dot"):
                    self._readiness_dot.setStyleSheet(
                        "color: #137333; font-size: 9px; background: transparent; border: none;"
                    )
            else:
                friendly_map = {
                    "meeting_asr": "Meeting Transcription",
                    "meeting_diarization": "Speaker Identification",
                    "meeting_llm": "Meeting Intelligence",
                    "meeting_embeddings": "Knowledge Search",
                    "dictation_whisper_turbo": "Voice Dictation",
                    "dictation_whisper_small": "Voice Dictation",
                    "runtime/llama_cpp": "Local AI Runtime",
                }
                missing_labels: List[str] = []
                for comp in (report.get("missing_components") or []):
                    lbl = friendly_map.get(str(comp), str(comp).replace("_", " ").title())
                    if lbl not in missing_labels:
                        missing_labels.append(lbl)
                missing = ", ".join(missing_labels[:3])
                if len(missing_labels) > 3:
                    missing += f" (+{len(missing_labels) - 3})"
                self.lbl_readiness_title.setText(
                    f"Setup needed: {missing or 'Settings → Models'}"
                )
                self.lbl_readiness_items.setText("Settings → Models")
                if hasattr(self, "lbl_readiness_items") and hasattr(self.lbl_readiness_items, "setVisible"):
                    self.lbl_readiness_items.setVisible(True)
                if hasattr(self, "_readiness_dot"):
                    self._readiness_dot.setStyleSheet(
                        "color: #D97706; font-size: 9px; background: transparent; border: none;"
                    )
        except Exception as exc:
            self.lbl_readiness_title.setText("Local readiness check skipped")
            self.lbl_readiness_items.setText(str(exc))

    def _build_step_setup(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 8, 0, 4)
        lay.setSpacing(14)

        t = QLabel("Personalize your space")
        t.setObjectName("onbStepTitle")
        t.setFont(get_ui_font(23, 600))
        lay.addWidget(t)

        # Card 1: Visual Theme Swatches
        theme_card = QFrame()
        theme_card.setObjectName("voxCard")
        tc_lay = QVBoxLayout(theme_card)
        tc_lay.setContentsMargins(18, 14, 18, 14)
        tc_lay.setSpacing(10)

        tc_hdr = QLabel("Appearance")
        tc_hdr.setFont(get_ui_font(13, 600))
        tc_lay.addWidget(tc_hdr)

        th_row = QHBoxLayout()
        th_row.setSpacing(12)

        self.btn_theme_light = _ThemeSwatchButton("light", "Light", theme_card)
        self.btn_theme_light.clicked.connect(lambda: self._pick_theme("light"))

        self.btn_theme_dark = _ThemeSwatchButton("dark", "Dark", theme_card)
        self.btn_theme_dark.clicked.connect(lambda: self._pick_theme("dark"))

        th_row.addWidget(self.btn_theme_light, 1)
        th_row.addWidget(self.btn_theme_dark, 1)
        tc_lay.addLayout(th_row)
        lay.addWidget(theme_card)

        # Card 2: Flow Bar Position (1-click M3 segmented pills + synced combo_edge for API parity)
        pos_card = QFrame()
        pos_card.setObjectName("voxCard")
        pos_lay = QHBoxLayout(pos_card)
        pos_lay.setContentsMargins(18, 14, 18, 14)
        pos_lay.setSpacing(12)

        pos_title = QLabel("Flow Bar position")
        pos_title.setFont(get_ui_font(13.5, 600))
        pos_lay.addWidget(pos_title)
        pos_lay.addStretch()

        self._edge_seg_frame = QFrame()
        self._edge_seg_frame.setObjectName("onbSegmentedWrap")
        seg_lay = QHBoxLayout(self._edge_seg_frame)
        seg_lay.setContentsMargins(3, 3, 3, 3)
        seg_lay.setSpacing(3)

        self.combo_edge = QComboBox(self)
        self.combo_edge.setVisible(False)
        for label, val in (
            ("Bottom", "bottom"),
            ("Right", "right"),
            ("Left", "left"),
            ("Top", "top"),
        ):
            self.combo_edge.addItem(label, val)
            ebtn = QPushButton(label)
            ebtn.setCheckable(True)
            ebtn.setCursor(Qt.CursorShape.PointingHandCursor)
            ebtn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            ebtn.setFixedHeight(30)
            ebtn.clicked.connect(lambda _c=False, edge_val=val: self._select_flow_bar_edge(edge_val))
            seg_lay.addWidget(ebtn)
            self._edge_buttons.append((val, ebtn))

        cur_edge = str(getattr(self.controller.config, "flow_bar_edge", "right") or "right")
        idx_e = max(0, self.combo_edge.findData(cur_edge))
        self.combo_edge.setCurrentIndex(idx_e)
        self.combo_edge.currentIndexChanged.connect(self._on_edge_changed)
        pos_lay.addWidget(self._edge_seg_frame)
        lay.addWidget(pos_card)

        # Card 3: Microphone + Live Equalizer Test
        mic_card = QFrame()
        mic_card.setObjectName("voxCard")
        mc_lay = QVBoxLayout(mic_card)
        mc_lay.setContentsMargins(18, 14, 18, 14)
        mc_lay.setSpacing(12)

        mc_top = QHBoxLayout()
        mc_top.setSpacing(10)
        mc_title = QLabel("Microphone")
        mc_title.setFont(get_ui_font(13.5, 600))
        mc_top.addWidget(mc_title)
        mc_top.addStretch()

        self.combo_mic = _ChevronComboBox()
        self.combo_mic.setMinimumWidth(260)
        self.combo_mic.setMaximumWidth(340)
        self._populate_mic_combo()
        self.combo_mic.currentIndexChanged.connect(self._on_mic_changed)
        mc_top.addWidget(self.combo_mic)

        self.btn_test_mic = QPushButton("Test")
        self.btn_test_mic.setObjectName("fathomBtn")
        self.btn_test_mic.setCheckable(True)
        self.btn_test_mic.setMinimumWidth(78)
        self.btn_test_mic.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_test_mic.clicked.connect(self._toggle_mic_probe)
        mc_top.addWidget(self.btn_test_mic)
        mc_lay.addLayout(mc_top)

        meter_row = QHBoxLayout()
        meter_row.setSpacing(12)
        self.mic_eq = MultiChannelEqualizerWidget(channels=10)
        meter_row.addWidget(self.mic_eq)

        self.mic_meter = QProgressBar()
        self.mic_meter.setRange(0, 100)
        self.mic_meter.setValue(0)
        self.mic_meter.setTextVisible(False)
        self.mic_meter.setFixedHeight(6)
        meter_row.addWidget(self.mic_meter, 1)

        self.lbl_mic_status = QLabel("Ready")
        self.lbl_mic_status.setObjectName("mutedLabel")
        self.lbl_mic_status.setMinimumWidth(115)
        self.lbl_mic_status.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        meter_row.addWidget(self.lbl_mic_status)
        mc_lay.addLayout(meter_row)

        lay.addWidget(mic_card)
        lay.addStretch()
        return page

    def _populate_mic_combo(self) -> None:
        self.combo_mic.blockSignals(True)
        self.combo_mic.clear()
        self.combo_mic.addItem("System Default", None)
        try:
            for d in AudioDeviceManager.list_input_devices():
                tag = " (Default)" if d.is_default else ""
                self.combo_mic.addItem(f"{d.name}{tag}", (d.index, d.name))
        except Exception:
            pass
        cur_mic_name = str(getattr(self.controller.config, "mic_device_name", "") or "") if self.controller else ""
        for i in range(1, self.combo_mic.count()):
            data = self.combo_mic.itemData(i)
            if isinstance(data, tuple) and cur_mic_name and cur_mic_name in data[1]:
                self.combo_mic.setCurrentIndex(i)
                break
        self.combo_mic.blockSignals(False)

    def _build_step_shortcuts(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 8, 0, 4)
        lay.setSpacing(16)

        t = QLabel("Speak from anywhere")
        t.setObjectName("onbStepTitle")
        t.setFont(get_ui_font(23, 600))
        lay.addWidget(t)

        pref_card = QFrame()
        pref_card.setObjectName("voxCard")
        pl = QVBoxLayout(pref_card)
        pl.setContentsMargins(22, 18, 22, 18)
        pl.setSpacing(16)

        # Row 1: Primary Hotkey + Tactile Keycaps
        r1 = QHBoxLayout()
        r1.setSpacing(12)
        r1_txt = QVBoxLayout()
        r1_txt.setSpacing(2)
        r1_t = QLabel("Dictation shortcut")
        r1_t.setFont(get_ui_font(14, 600))
        r1_d = QLabel("Hold to speak in any app.")
        r1_d.setObjectName("mutedLabel")
        r1_txt.addWidget(r1_t)
        r1_txt.addWidget(r1_d)
        r1.addLayout(r1_txt, 1)

        hotkey_str = str(getattr(self.controller.config, "ptt_hotkey", "ctrl+win") or "ctrl+win") if self.controller else "ctrl+win"
        keys_row = QHBoxLayout()
        keys_row.setSpacing(6)
        parts = [p.strip().title() for p in hotkey_str.split("+") if p.strip()] or ["Ctrl", "Win"]
        for idx, kpart in enumerate(parts):
            if idx > 0:
                plus = QLabel("+")
                plus.setObjectName("mutedLabel")
                keys_row.addWidget(plus)
            cap = QLabel(kpart)
            cap.setObjectName("keycapBadge")
            keys_row.addWidget(cap)
        r1.addLayout(keys_row)
        pl.addLayout(r1)

        div1 = QFrame()
        div1.setObjectName("onbHairline")
        div1.setFixedHeight(1)
        pl.addWidget(div1)

        # Row 2: Double-tap hands-free
        r2 = QHBoxLayout()
        r2.setSpacing(12)
        r2_txt = QVBoxLayout()
        r2_txt.setSpacing(2)
        r2_t = QLabel("Double-tap hands-free")
        r2_t.setFont(get_ui_font(14, 600))
        r2_d = QLabel("Tap twice to stay listening.")
        r2_d.setObjectName("mutedLabel")
        r2_txt.addWidget(r2_t)
        r2_txt.addWidget(r2_d)
        r2.addLayout(r2_txt, 1)

        self.chk_double_tap = VoxToggleSwitch("", theme=self._theme)
        self.chk_double_tap.setChecked(bool(getattr(self.controller.config, "hands_free_double_tap", True)))
        self.chk_double_tap.toggled.connect(lambda v: self.controller.update_setting("hands_free_double_tap", bool(v)))
        r2.addWidget(self.chk_double_tap)
        pl.addLayout(r2)

        div2 = QFrame()
        div2.setObjectName("onbHairline")
        div2.setFixedHeight(1)
        pl.addWidget(div2)

        # Row 3: English + Hinglish
        r3 = QHBoxLayout()
        r3.setSpacing(12)
        r3_txt = QVBoxLayout()
        r3_txt.setSpacing(2)
        r3_t = QLabel("English + Hinglish")
        r3_t.setFont(get_ui_font(14, 600))
        r3_d = QLabel("Auto-mix into clean Romanized text.")
        r3_d.setObjectName("mutedLabel")
        r3_txt.addWidget(r3_t)
        r3_txt.addWidget(r3_d)
        r3.addLayout(r3_txt, 1)

        self.chk_hinglish = VoxToggleSwitch("", theme=self._theme)
        self.chk_hinglish.setChecked(bool(getattr(self.controller.config, "hinglish_enabled", True)))
        self.chk_hinglish.toggled.connect(lambda v: self.controller.update_setting("hinglish_enabled", bool(v)))
        r3.addWidget(self.chk_hinglish)
        pl.addLayout(r3)

        lay.addWidget(pref_card)

        # Subtle quiet command chips row (no bulky colored banner box)
        cmd_row = QHBoxLayout()
        cmd_row.setContentsMargins(4, 2, 4, 0)
        cmd_row.setSpacing(8)
        cb_lbl = QLabel("Try saying")
        cb_lbl.setObjectName("mutedLabel")
        cmd_row.addWidget(cb_lbl)
        for cmd_name in ("new line", "delete that", "stop listening"):
            cbadge = QLabel(cmd_name)
            cbadge.setObjectName("onbMicroPill")
            cmd_row.addWidget(cbadge)
        cmd_row.addStretch()
        lay.addLayout(cmd_row)

        lay.addStretch()
        return page

    def _build_step_try_it_out(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 8, 0, 4)
        lay.setSpacing(12)

        hdr_col = QVBoxLayout()
        hdr_col.setSpacing(3)
        t = QLabel("Try it live")
        t.setObjectName("onbStepTitle")
        t.setFont(get_ui_font(23, 600))
        hdr_col.addWidget(t)

        sub = QLabel("Speak directly below or click Demo to see instant cleanup.")
        sub.setObjectName("mutedLabel")
        sub.setFont(get_ui_font(13, 400))
        hdr_col.addWidget(sub)
        lay.addLayout(hdr_col)

        # Lightweight prompt chips (no heavy banner box)
        chips_row = QHBoxLayout()
        chips_row.setSpacing(8)
        self._prompt_chips: List[QPushButton] = []
        for label, phrase in _TRY_IT_PROMPTS:
            chip = QPushButton(label)
            chip.setObjectName("onbPromptChip")
            chip.setCursor(Qt.CursorShape.PointingHandCursor)
            chip.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            chip.clicked.connect(
                lambda _c=False, ph=phrase: self.lbl_tiy_status.setText(f"Say: “{ph}”")
            )
            chips_row.addWidget(chip)
            self._prompt_chips.append(chip)
        chips_row.addStretch()
        lay.addLayout(chips_row)

        # Spacious Writing Canvas
        self.tiy_editor = QPlainTextEdit()
        self.tiy_editor.setPlaceholderText("Click Speak or press Ctrl+Win and say anything...")
        self.tiy_editor.setFont(get_ui_font(14.5, 400))
        self.tiy_editor.textChanged.connect(
            lambda: self.btn_tiy_clear.setEnabled(bool(self.tiy_editor.toPlainText().strip()))
        )
        lay.addWidget(self.tiy_editor, 1)

        # Unified Calm Action Dock
        ctrl_bar = QFrame()
        ctrl_bar.setObjectName("voxCard")
        cb = QHBoxLayout(ctrl_bar)
        cb.setContentsMargins(14, 10, 14, 10)
        cb.setSpacing(10)

        self.tiy_wave_pill = QFrame()
        self.tiy_wave_pill.setFixedSize(56, 30)
        self.tiy_wave_pill.setStyleSheet(
            "background-color: #0B0F19; border: 1px solid #263145; border-radius: 15px;"
        )
        wp_lay = QHBoxLayout(self.tiy_wave_pill)
        wp_lay.setContentsMargins(8, 5, 8, 5)
        self.tiy_waveform = DynamicWaveformCapsule(bar_count=10)
        wp_lay.addWidget(self.tiy_waveform)
        cb.addWidget(self.tiy_wave_pill)

        self.lbl_tiy_status = QLabel("Ready")
        self.lbl_tiy_status.setObjectName("mutedLabel")
        self.lbl_tiy_status.setWordWrap(True)
        cb.addWidget(self.lbl_tiy_status, 1)

        self.btn_tiy_clear = QPushButton("Clear")
        self.btn_tiy_clear.setObjectName("ghostBtn")
        self.btn_tiy_clear.setEnabled(False)
        self.btn_tiy_clear.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_tiy_clear.clicked.connect(self._clear_tiy_editor)
        cb.addWidget(self.btn_tiy_clear)

        self.btn_tiy_demo = QPushButton("Demo")
        self.btn_tiy_demo.setObjectName("dawnBtn")
        self.btn_tiy_demo.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_tiy_demo.clicked.connect(self._run_sample_preview)
        cb.addWidget(self.btn_tiy_demo)

        self.btn_tiy_speak = QPushButton("Speak")
        self.btn_tiy_speak.setObjectName("fathomBtn")
        self.btn_tiy_speak.setIcon(_make_mic_icon("#FFFFFF"))
        self.btn_tiy_speak.setMinimumWidth(100)
        self.btn_tiy_speak.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_tiy_speak.clicked.connect(self._trigger_tiy_voice)
        cb.addWidget(self.btn_tiy_speak)

        lay.addWidget(ctrl_bar)
        return page

    # ------------------------------------------------------------------
    # Signal Wiring, Ambient Motion & Lifecycle Cleanup
    # ------------------------------------------------------------------
    def _connect_signals(self) -> None:
        self._mic_probe_level.connect(self._on_mic_level)
        self._mic_probe_error.connect(self._on_mic_probe_error)
        if not self.controller:
            return
        if hasattr(self.controller, "dictation_level_changed"):
            self.controller.dictation_level_changed.connect(self._on_mic_level)
        if hasattr(self.controller, "dictation_completed"):
            self.controller.dictation_completed.connect(self._on_tiy_dictation_completed)
        if hasattr(self.controller, "dictation_state_changed"):
            self.controller.dictation_state_changed.connect(self._on_dictation_state_changed)
        if hasattr(self.controller, "dictation_interim_updated"):
            self.controller.dictation_interim_updated.connect(self._on_dictation_interim_updated)

    def _tick_welcome_wave(self) -> None:
        if not self.isVisible() or self.stack.currentIndex() != 0 or self._is_reduced_motion():
            self._welcome_wave_timer.stop()
            return
        self._wave_phase += 0.16
        level = 0.18 + 0.18 * (0.5 + 0.5 * math.sin(self._wave_phase))
        if hasattr(self, "welcome_wave"):
            self.welcome_wave.set_level(level)

    def _sync_welcome_wave_timer(self) -> None:
        should_run = (
            self.isVisible()
            and hasattr(self, "stack")
            and self.stack.currentIndex() == 0
            and not self._is_reduced_motion()
        )
        if should_run:
            if not self._welcome_wave_timer.isActive():
                self._welcome_wave_timer.start()
        else:
            if self._welcome_wave_timer.isActive():
                self._welcome_wave_timer.stop()

    def _stop_active_sessions(self) -> None:
        if self._welcome_wave_timer.isActive():
            self._welcome_wave_timer.stop()
        self._stop_mic_probe()
        if self.controller:
            if hasattr(self.controller, "clear_in_app_dictation_target"):
                self.controller.clear_in_app_dictation_target(self.tiy_editor)
            cur_state = getattr(self.controller, "_dictation_state", "idle")
            if cur_state in ("starting", "listening", "speaking", "hands_free") and hasattr(
                self.controller, "cancel_dictation"
            ):
                self.controller.cancel_dictation()

    def prepare_force_quit(self) -> None:
        """Mark closing as involuntary app exit so an unseen tour is not marked completed."""
        self._closing_for_app_exit = True

    def _handle_early_dismissal(self) -> None:
        """Persist completion when user skips, presses Esc, or closes via X so it never nags again."""
        if self._closing_for_app_exit or self._accepted_cleanly:
            return
        cfg = getattr(self.controller, "config", None) if self.controller else None
        was_first_run = bool(
            cfg is not None
            and not getattr(cfg, "onboarding_completed", False)
            and not self._is_replay
        )
        _persist_onboarding_completed(cfg, controller=self.controller)
        if not self._dismiss_notified:
            self._dismiss_notified = True
            self.tour_dismissed.emit(was_first_run)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._sync_welcome_wave_timer()

    def hideEvent(self, event) -> None:
        self._stop_active_sessions()
        super().hideEvent(event)

    def closeEvent(self, event) -> None:
        self._stop_active_sessions()
        self._handle_early_dismissal()
        super().closeEvent(event)

    def reject(self) -> None:
        self._stop_active_sessions()
        self._handle_early_dismissal()
        super().reject()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.modifiers() & Qt.KeyboardModifier.AltModifier:
            if event.key() == Qt.Key.Key_Right:
                self._next_step()
                event.accept()
                return
            if event.key() == Qt.Key.Key_Left:
                self._prev_step()
                event.accept()
                return
        super().keyPressEvent(event)

    def center_on_host(self, host: Optional[QWidget] = None) -> None:
        """Center the wizard over the host window (or screen) and clamp inside available screen bounds."""
        screen = None
        if host is not None and host.isVisible():
            screen = host.screen() or QApplication.primaryScreen()
            host_geo = host.frameGeometry()
            cx = host_geo.center().x() - self.width() // 2
            cy = host_geo.center().y() - self.height() // 2
        else:
            screen = QApplication.primaryScreen()
            if screen is None:
                return
            avail = screen.availableGeometry()
            cx = avail.center().x() - self.width() // 2
            cy = avail.center().y() - self.height() // 2

        if screen is not None:
            avail = screen.availableGeometry()
            max_x = max(avail.left(), avail.right() - self.width() + 1)
            max_y = max(avail.top(), avail.bottom() - self.height() + 1)
            cx = max(avail.left(), min(cx, max_x))
            cy = max(avail.top(), min(cy, max_y))
        self.move(QPoint(int(cx), int(cy)))

    def reset_for_replay(self, is_replay: bool = False) -> None:
        """Reset wizard cleanly back to Step 1 and re-sync live settings for fresh replay."""
        self._stop_active_sessions()
        self._closing_for_app_exit = False
        self._accepted_cleanly = False
        self._dismiss_notified = False
        self._is_replay = bool(is_replay)
        self._tiy_received_text = False
        self._tiy_active_state = "idle"

        # Sync theme & motion preference
        if self.controller:
            self._theme = getattr(self.controller, "theme", self._theme)
            cfg = getattr(self.controller, "config", None)
            if cfg is not None:
                cur_edge = str(getattr(cfg, "flow_bar_edge", "right") or "right")
                idx_e = max(0, self.combo_edge.findData(cur_edge))
                self.combo_edge.blockSignals(True)
                self.combo_edge.setCurrentIndex(idx_e)
                self.combo_edge.blockSignals(False)
                self.chk_double_tap.blockSignals(True)
                self.chk_double_tap.setChecked(bool(getattr(cfg, "hands_free_double_tap", True)))
                self.chk_double_tap.blockSignals(False)
                self.chk_hinglish.blockSignals(True)
                self.chk_hinglish.setChecked(bool(getattr(cfg, "hinglish_enabled", True)))
                self.chk_hinglish.blockSignals(False)
            self._populate_mic_combo()

        # Reset Step 4 sandbox
        self.tiy_editor.clear()
        self.lbl_tiy_status.setText("Ready")
        self.btn_tiy_clear.setEnabled(False)
        self._set_speak_button_role("fathomBtn", "Speak", enabled=True, icon_kind="mic")
        self.tiy_waveform.set_processing(False)
        self.tiy_waveform.set_level(0.0)

        reduced = self._is_reduced_motion()
        self.progress_bar.set_reduced_motion(reduced)
        for dot in self._step_pills:
            dot.set_reduced_motion(reduced)

        self.apply_theme(self._theme)
        self._go_to_step(0, animate=False)
        self._refresh_first_run_readiness()

    # ------------------------------------------------------------------
    # Microphone Hardware Probe (Step 2)
    # ------------------------------------------------------------------
    def _toggle_mic_probe(self, checked: bool) -> None:
        if checked:
            self._start_mic_probe()
        else:
            self._stop_mic_probe()

    def _start_mic_probe(self) -> None:
        if self._mic_probe_thread and self._mic_probe_thread.is_alive():
            return
        if getattr(self.controller, "_dictation_state", "idle") in ("starting", "listening", "speaking"):
            self.btn_test_mic.setChecked(False)
            self.lbl_mic_status.setText("Dictation active")
            return

        self._mic_probe_stop.clear()
        self.btn_test_mic.setChecked(True)
        self.btn_test_mic.setText("Stop")
        self.lbl_mic_status.setText("Speak to test...")

        idx = getattr(self.controller.config, "mic_device_index", None) if self.controller else None
        name = str(getattr(self.controller.config, "mic_device_name", "") or "") if self.controller else ""

        self._mic_probe_thread = threading.Thread(
            target=self._mic_probe_loop,
            args=(idx, name),
            name="OnboardingMicProbe",
            daemon=True,
        )
        self._mic_probe_thread.start()

    def _stop_mic_probe(self) -> None:
        self._mic_probe_stop.set()
        if hasattr(self, "btn_test_mic"):
            self.btn_test_mic.setChecked(False)
            self.btn_test_mic.setText("Test")
        if hasattr(self, "mic_meter"):
            self.mic_meter.setValue(0)
        if hasattr(self, "mic_eq"):
            self.mic_eq.set_level(0.0)
        if hasattr(self, "lbl_mic_status"):
            self.lbl_mic_status.setText("Ready")

    def _mic_probe_loop(self, preferred_index: Optional[int], preferred_name: str) -> None:
        pa = None
        stream = None
        try:
            import pyaudiowpatch as pyaudio

            dev = AudioDeviceManager.resolve_microphone(preferred_index, preferred_name)
            if not dev:
                self._mic_probe_error.emit("No microphone found")
                return
            pa = pyaudio.PyAudio()
            rate = max(16000, int(dev.sample_rate or 48000))
            channels = max(1, int(dev.channels or 1))
            chunk = 1024
            stream = pa.open(
                format=pyaudio.paInt16,
                channels=channels,
                rate=rate,
                input=True,
                input_device_index=dev.index,
                frames_per_buffer=chunk,
            )
            while not self._mic_probe_stop.is_set():
                data = stream.read(chunk, exception_on_overflow=False)
                pcm = np.frombuffer(data, dtype=np.int16)
                mono = to_mono_f32(pcm, channels)
                lvl = float(compute_rms_level(mono))
                self._mic_probe_level.emit(min(1.0, lvl * 2.2))
                time.sleep(0.01)
        except Exception as exc:
            logger.debug("Mic probe ended/unavailable: %s", exc)
            if not self._mic_probe_stop.is_set():
                self._mic_probe_error.emit("Mic unavailable")
        finally:
            try:
                if stream is not None:
                    stream.stop_stream()
                    stream.close()
            except Exception:
                pass
            try:
                if pa is not None:
                    pa.terminate()
            except Exception:
                pass

    def _on_mic_probe_error(self, msg: str) -> None:
        self._stop_mic_probe()
        self.lbl_mic_status.setText(msg)

    # ------------------------------------------------------------------
    # Actions & Live Voice Test Handlers
    # ------------------------------------------------------------------
    def _pick_theme(self, theme: str) -> None:
        self._theme = theme
        if hasattr(self.controller, "set_theme"):
            self.controller.set_theme(theme)
        self.apply_theme(theme)

    def _select_flow_bar_edge(self, edge: str) -> None:
        idx = self.combo_edge.findData(edge)
        if idx >= 0:
            if self.combo_edge.currentIndex() != idx:
                self.combo_edge.setCurrentIndex(idx)
            else:
                self._on_edge_changed(idx)
        self._refresh_edge_pills()

    def _on_edge_changed(self, _idx: int) -> None:
        val = self.combo_edge.currentData()
        if val and self.controller:
            self.controller.update_setting("flow_bar_edge", str(val))
        self._refresh_edge_pills()

    def _on_mic_changed(self, _idx: int) -> None:
        data = self.combo_mic.currentData()
        was_probing = bool(self.btn_test_mic.isChecked())
        if was_probing:
            self._stop_mic_probe()
        if isinstance(data, tuple):
            self.controller.update_setting("mic_device_index", data[0])
            self.controller.update_setting("mic_device_name", data[1])
        else:
            self.controller.update_setting("mic_device_index", None)
            self.controller.update_setting("mic_device_name", "")
        if was_probing:
            QTimer.singleShot(120, self._start_mic_probe)

    def _on_mic_level(self, lvl: float) -> None:
        val = int(min(100.0, max(0.0, float(lvl)) * 140.0))
        self.mic_meter.setValue(val)
        if hasattr(self, "mic_eq"):
            self.mic_eq.set_level(float(lvl))
        if hasattr(self, "tiy_waveform") and self.stack.currentIndex() == 3:
            self.tiy_waveform.set_level(float(lvl))
        if self._mic_probe_thread and self._mic_probe_thread.is_alive() and self.stack.currentIndex() == 1:
            if val >= 20:
                self.lbl_mic_status.setText("Signal good ✓")

    def _clear_tiy_editor(self) -> None:
        self.tiy_editor.clear()
        self.tiy_editor.setFocus()
        self.lbl_tiy_status.setText("Ready")

    def _trigger_tiy_voice(self) -> None:
        self._stop_mic_probe()
        self.tiy_editor.setFocus()
        if hasattr(self.controller, "toggle_in_app_dictation"):
            state = getattr(self.controller, "_dictation_state", "idle")
            if state in ("idle", "completed", "failed"):
                self._tiy_received_text = False
            self.controller.toggle_in_app_dictation(self.tiy_editor, "VOX Onboarding — Try It Out")
        else:
            self.controller.toggle_dictation()

    def _on_dictation_state_changed(self, state: str, msg: str) -> None:
        self._tiy_active_state = state
        if self.stack.currentIndex() != 3:
            return

        if state == "starting":
            self._set_speak_button_role("fathomBtn", "Starting...", enabled=False, icon_kind="none")
            self.tiy_waveform.set_processing(True)
            self.lbl_tiy_status.setText(msg or "Warming up mic...")
        elif state in ("listening", "speaking", "hands_free"):
            self._set_speak_button_role("startBtn", "Stop", enabled=True, icon_kind="stop")
            self.tiy_waveform.set_processing(False)
            self.lbl_tiy_status.setText("Listening..." if state != "speaking" else "Hearing speech...")
        elif state in ("stopping", "processing", "transcribing"):
            self._set_speak_button_role("fathomBtn", "Formatting...", enabled=False, icon_kind="none")
            self.tiy_waveform.set_processing(True)
            self.lbl_tiy_status.setText("Transcribing locally...")
        elif state == "completed":
            self._set_speak_button_role("fathomBtn", "Speak", enabled=True, icon_kind="mic")
            self.tiy_waveform.set_processing(False)
            self.tiy_waveform.set_level(0.0)
            self.lbl_tiy_status.setText("✓ Inserted")
        elif state == "failed":
            self._set_speak_button_role("fathomBtn", "Speak", enabled=True, icon_kind="mic")
            self.tiy_waveform.set_processing(False)
            self.tiy_waveform.set_level(0.0)
            self.lbl_tiy_status.setText(f"⚠ {msg or 'Microphone unavailable'}")
        else:  # idle
            self._set_speak_button_role("fathomBtn", "Speak", enabled=True, icon_kind="mic")
            self.tiy_waveform.set_processing(False)
            self.tiy_waveform.set_level(0.0)
            if "No speech detected" in (msg or "") and not self._tiy_received_text:
                self.lbl_tiy_status.setText("No speech heard — try Demo or speak closer.")
            elif self._tiy_received_text:
                self.lbl_tiy_status.setText("✓ Ready")
            else:
                self.lbl_tiy_status.setText("Ready")

    def _set_speak_button_role(
        self, object_name: str, text: str, enabled: bool = True, icon_kind: str = "mic"
    ) -> None:
        self.btn_tiy_speak.setText(text)
        self.btn_tiy_speak.setEnabled(enabled)
        if icon_kind == "mic":
            self.btn_tiy_speak.setIcon(_make_mic_icon("#FFFFFF"))
        elif icon_kind == "stop":
            self.btn_tiy_speak.setIcon(_make_stop_icon("#FFFFFF"))
        else:
            self.btn_tiy_speak.setIcon(QIcon())
        if self.btn_tiy_speak.objectName() != object_name:
            self.btn_tiy_speak.setObjectName(object_name)
            st = self.btn_tiy_speak.style()
            if st is not None:
                st.unpolish(self.btn_tiy_speak)
                st.polish(self.btn_tiy_speak)
            self.btn_tiy_speak.update()

    def _on_dictation_interim_updated(self, provisional: str, stable: str) -> None:
        if self.stack.currentIndex() != 3:
            return
        combined = f"{stable} {provisional}".strip()
        if combined:
            snippet = combined if len(combined) <= 64 else "..." + combined[-61:]
            self.lbl_tiy_status.setText(f"“{snippet}”")

    def _run_sample_preview(self) -> None:
        sample_raw = (
            "um hey team comma so we should ship the onboarding flow on tuesday "
            "actually wait make that wednesday at 3 pm period new paragraph let's follow up on teams"
        )
        cleaned = DictationProcessor.process(sample_raw, mode="clean")
        self.tiy_editor.setPlainText(cleaned)
        cursor = self.tiy_editor.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        self.tiy_editor.setTextCursor(cursor)
        self.tiy_editor.setFocus()
        self.btn_tiy_clear.setEnabled(True)
        self.lbl_tiy_status.setText("Cleaned: removed 'um' & fixed Tuesday → Wednesday.")

    def _on_tiy_dictation_completed(self, text: str, *args) -> None:
        if self.stack.currentIndex() == 3 and text:
            self._tiy_received_text = True
            method_used = str(args[1] or "") if len(args) >= 2 else ""
            if method_used != "in_app_qt":
                cursor = self.tiy_editor.textCursor()
                existing = self.tiy_editor.toPlainText()
                pos = cursor.position()
                if text == "\n":
                    to_insert = "\n"
                elif existing and pos > 0 and not existing[pos - 1].isspace():
                    to_insert = " " + text.lstrip()
                else:
                    to_insert = text.lstrip() if existing and pos > 0 and existing[pos - 1].isspace() else text
                cursor.insertText(to_insert)
                self.tiy_editor.setTextCursor(cursor)
            self.tiy_editor.ensureCursorVisible()
            self.tiy_editor.setFocus()
            self.btn_tiy_clear.setEnabled(True)
            self.lbl_tiy_status.setText("✓ Live speech inserted")

    # ------------------------------------------------------------------
    # Navigation, Smooth Page Transitions & Theme
    # ------------------------------------------------------------------
    def _animate_page_reveal(self, widget: Optional[QWidget]) -> None:
        if widget is None or self._is_reduced_motion() or not self.isVisible():
            return
        if self._page_fade_anim is not None:
            try:
                self._page_fade_anim.stop()
            except Exception:
                pass
            self._page_fade_anim = None

        effect = QGraphicsOpacityEffect(widget)
        effect.setOpacity(0.0)
        widget.setGraphicsEffect(effect)

        anim = QPropertyAnimation(effect, b"opacity", self)
        anim.setDuration(190)
        anim.setStartValue(0.0)
        anim.setEndValue(1.0)
        anim.setEasingCurve(VoxMotion.QUIET_LUXURY)

        def _cleanup() -> None:
            if widget.graphicsEffect() is effect:
                widget.setGraphicsEffect(None)

        anim.finished.connect(_cleanup)
        self._page_fade_anim = anim
        anim.start()

    def _go_to_step(self, idx: int, animate: bool = True) -> None:
        idx = max(0, min(3, int(idx)))
        prev_idx = self.stack.currentIndex() if hasattr(self, "stack") else -1

        if idx != 1:
            self._stop_mic_probe()
        if self.controller and hasattr(self.controller, "set_in_app_dictation_target"):
            if idx == 3:
                self.controller.set_in_app_dictation_target(self.tiy_editor, "VOX Onboarding — Try It Out")
            else:
                self.controller.clear_in_app_dictation_target(self.tiy_editor)
                cur_state = getattr(self.controller, "_dictation_state", "idle")
                if cur_state in ("starting", "listening", "speaking", "hands_free") and hasattr(
                    self.controller, "cancel_dictation"
                ):
                    self.controller.cancel_dictation()

        self.stack.setCurrentIndex(idx)
        self.progress_bar.setValue(idx + 1)
        self.lbl_step.setText(f"Step {idx + 1} of 4")

        self.btn_back.setVisible(idx > 0)
        self.btn_skip.setVisible(idx < 3)

        if idx == 0:
            self.btn_next.setText("Get started")
        elif idx < 3:
            self.btn_next.setText("Next")
        else:
            self.btn_next.setText("Done")
            self.tiy_editor.setFocus()

        self._refresh_step_pills()
        self._sync_welcome_wave_timer()

        if animate and prev_idx != idx:
            self._animate_page_reveal(self.stack.currentWidget())

    def _prev_step(self) -> None:
        self._go_to_step(self.stack.currentIndex() - 1)

    def _next_step(self) -> None:
        idx = self.stack.currentIndex()
        if idx < 3:
            self._go_to_step(idx + 1)
        else:
            self._finish_tour()

    def _skip_tour(self) -> None:
        self._stop_active_sessions()
        cfg = getattr(self.controller, "config", None) if self.controller else None
        was_first_run = bool(
            cfg is not None
            and not getattr(cfg, "onboarding_completed", False)
            and not self._is_replay
        )
        _persist_onboarding_completed(cfg, controller=self.controller)
        self._accepted_cleanly = True
        if not self._dismiss_notified:
            self._dismiss_notified = True
            self.tour_dismissed.emit(was_first_run)
        self.accept()

    def _finish_tour(self) -> None:
        self._stop_active_sessions()
        cfg = getattr(self.controller, "config", None) if self.controller else None
        _persist_onboarding_completed(cfg, controller=self.controller)
        self._accepted_cleanly = True
        if not self._dismiss_notified:
            self._dismiss_notified = True
            self.tour_dismissed.emit(False)
        self.accept()

    def _refresh_step_pills(self) -> None:
        t = get_theme_tokens(self._theme)
        cur = self.stack.currentIndex() if hasattr(self, "stack") else 0
        for i, dot in enumerate(self._step_pills):
            if i == cur:
                dot.set_dot_state(True, t["accent_fathom"])
            elif i < cur:
                dot.set_dot_state(False, t["accent_fathom"])
            else:
                dot.set_dot_state(False, t["border"])

    def _refresh_edge_pills(self) -> None:
        if not hasattr(self, "combo_edge"):
            return
        t = get_theme_tokens(self._theme)
        active_val = str(self.combo_edge.currentData() or "right")
        for val, btn in self._edge_buttons:
            is_sel = val == active_val
            btn.setChecked(is_sel)
            if is_sel:
                btn.setStyleSheet(
                    f"QPushButton {{ min-height: 28px; background-color: {t['surface']}; color: {t['text']};"
                    f" border: 1px solid {t['border']}; border-radius: 14px;"
                    f" padding: 0px 14px; font-size: 12px; font-weight: 600; }}"
                )
            else:
                btn.setStyleSheet(
                    f"QPushButton {{ min-height: 28px; background-color: transparent; color: {t['text_muted']};"
                    f" border: none; border-radius: 14px;"
                    f" padding: 0px 14px; font-size: 12px; font-weight: 500; }}"
                    f"QPushButton:hover {{ color: {t['text']}; }}"
                )

    def apply_theme(self, theme: str = "light") -> None:
        self._theme = (theme or "light").lower()
        t = get_theme_tokens(self._theme)

        extra_qss = f"""
        QLabel#onbMicroPill {{
            background-color: {t['chip_bg']};
            color: {t['text_muted']};
            border: 1px solid {t['line']};
            border-radius: 9px;
            padding: 2px 9px;
            font-size: 11px;
            font-weight: 600;
        }}
        QFrame#onbReadinessPill {{
            background-color: {t['surface']};
            border: 1px solid {t['line']};
            border-radius: 14px;
        }}
        QFrame#onbSegmentedWrap {{
            background-color: {t['surface_secondary']};
            border: 1px solid {t['line']};
            border-radius: 17px;
        }}
        QFrame#onbHairline {{
            background-color: {t['line']};
            border: none;
        }}
        QComboBox {{
            border-radius: 10px;
            min-height: 22px;
            padding: 6px 28px 6px 12px;
        }}
        QComboBox::drop-down {{
            border: none;
            background: transparent;
            width: 26px;
        }}
        QPushButton {{
            min-height: 34px;
            border-radius: 17px;
            padding: 0px 18px;
        }}
        QPushButton#onbPromptChip {{
            min-height: 26px;
            background-color: {t['surface']};
            color: {t['text_secondary']};
            border: 1px solid {t['line']};
            border-radius: 13px;
            padding: 0px 12px;
            font-size: 12px;
            font-weight: 500;
        }}
        QPushButton#onbPromptChip:hover {{
            background-color: {t['accent_dawn_tint']};
            color: {t['accent_dawn_text']};
            border-color: {t['accent_dawn_hover']};
        }}
        QPushButton#primaryBtn, QPushButton#fathomBtn, QPushButton#dawnBtn, QPushButton#startBtn {{
            min-height: 36px;
            border-radius: 18px;
            padding: 0px 20px;
        }}
        QPushButton#ghostBtn {{
            min-height: 32px;
            border-radius: 16px;
            padding: 0px 14px;
        }}
        QPlainTextEdit {{
            border-radius: 14px;
            padding: 14px 16px;
        }}
        """
        self.setStyleSheet(get_dialog_stylesheet(self._theme) + extra_qss)

        reduced = self._is_reduced_motion()
        if hasattr(self, "progress_bar"):
            self.progress_bar.set_reduced_motion(reduced)
            self.progress_bar.set_colors(t["progressbar_bg"], t["accent_fathom"])
        for dot in self._step_pills:
            dot.set_reduced_motion(reduced)

        if hasattr(self, "brand_mark"):
            self.brand_mark.setPixmap(create_app_pixmap("idle", 24, self._theme))

        if hasattr(self, "mic_eq"):
            self.mic_eq.set_color(t["accent_fathom"])
        if hasattr(self, "combo_mic") and hasattr(self.combo_mic, "set_chevron_color"):
            self.combo_mic.set_chevron_color(t["text_muted"])

        if hasattr(self, "chk_double_tap") and hasattr(self.chk_double_tap, "set_theme"):
            self.chk_double_tap.set_theme(self._theme)
        if hasattr(self, "chk_hinglish") and hasattr(self.chk_hinglish, "set_theme"):
            self.chk_hinglish.set_theme(self._theme)

        if hasattr(self, "btn_theme_light") and hasattr(self, "btn_theme_dark"):
            self.btn_theme_light.setChecked(self._theme == "light")
            self.btn_theme_dark.setChecked(self._theme == "dark")
            self.btn_theme_light.set_ui_theme(self._theme)
            self.btn_theme_dark.set_ui_theme(self._theme)

        self._refresh_edge_pills()
        self._refresh_step_pills()
