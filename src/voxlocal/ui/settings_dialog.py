"""VOX Settings Workspace & Shortcut Capture Dialog (Sand Light / Vast Dark)."""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional

from PyQt6.QtCore import QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QKeyEvent, QKeySequence
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from voxlocal.core.logger import get_logger
from voxlocal.ui.animations import set_reduced_motion_preference
from voxlocal.ui.components import VoxAudioVisualizerBar, VoxToggleSwitch
from voxlocal.ui.icons import get_icon
from voxlocal.ui.mcp_settings_panel import McpSettingsPanel
from voxlocal.ui.meeting_ui_helpers import VoxFlatComboBox, VoxInfoTooltipButton
from voxlocal.ui.theme import (
    MARGINS_CARD,
    SPACING_CARD_ITEMS_PX,
    _get_cached_vector_icon_url,
    _get_checkbox_tick_url,
    get_scrollbar_qss,
    get_theme_tokens,
    get_ui_font,
)

COMPUTE_LABEL_TO_VALUE: Dict[str, str] = {
    "Fastest (Lower Memory)": "int8",
    "Balanced (Recommended)": "int8_float16",
    "Balanced": "default",
    "Maximum Accuracy": "float16",
    "Automatic": "default",
}

COMPUTE_VALUE_TO_LABEL: Dict[str, str] = {
    "int8": "Fastest (Lower Memory)",
    "int8_float16": "Balanced (Recommended)",
    "default": "Balanced",
    "float16": "Maximum Accuracy",
    "float32": "Maximum Accuracy",
}

if TYPE_CHECKING:
    from voxlocal.core.controller import AppController

logger = get_logger("ui.settings")


class ShortcutCaptureDialog(QDialog):
    """Interactive modal dialog for capturing and validating global keyboard shortcuts."""

    def __init__(
        self,
        parent: Optional[QWidget] = None,
        current_shortcut: str = "",
        title: str = "Record Shortcut",
        theme: str = "light",
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setFixedSize(440, 260)
        self.setModal(True)
        self._final_shortcut: str = current_shortcut or ""
        self._theme = "dark" if (theme or "").lower() == "dark" else "light"
        t = get_theme_tokens(self._theme)

        self.setStyleSheet(
            f"QDialog {{ background-color: {t['surface']}; color: {t['text']}; }}"
            f"QLabel {{ color: {t['text']}; background: transparent; border: none; }}"
        )

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(12)

        header_lbl = QLabel(title)
        header_lbl.setFont(get_ui_font(15, 700))
        layout.addWidget(header_lbl)

        instructions = QLabel(
            "Press any key on your keyboard (e.g. F8, F9, CapsLock, Right Alt, Ctrl + Win) or choose a preset below.\n"
            "Note: On PC laptops, the standalone 'Fn' key is handled by BIOS hardware and does not emit a Windows key. "
            "Use F8, F9, CapsLock, or Right Alt for reliable one-touch voice typing."
        )
        instructions.setWordWrap(True)
        instructions.setStyleSheet(f"font-size: 11.5px; color: {t['text_muted']};")
        layout.addWidget(instructions)

        self.display_chip = QLabel(
            self._final_shortcut.upper().replace("+", " + ") if self._final_shortcut else "Press keys..."
        )
        self.display_chip.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.display_chip.setAccessibleName("Recorded shortcut key display")
        self.display_chip.setAccessibleDescription("Shows the currently detected key combination or prompts to press keys")
        self.display_chip.setStyleSheet(
            f"background: {t['surface_well']}; border: 1.5px solid {t['accent_fathom']}; "
            f"border-radius: 10px; padding: 12px; font-size: 14px; font-weight: 700; "
            f"color: {t['text']}; letter-spacing: 0.6px;"
        )
        layout.addWidget(self.display_chip)

        preset_row = QHBoxLayout()
        preset_row.setSpacing(6)
        for label, combo in (
            ("F8 (Recommended)", "f8"),
            ("F9", "f9"),
            ("Caps Lock", "capslock"),
            ("Right Alt", "ralt"),
            ("Right Ctrl", "rctrl"),
            ("Ctrl + Win", "ctrl+win"),
        ):
            pb = QPushButton(label)
            pb.setFixedHeight(24)
            pb.setCursor(Qt.CursorShape.PointingHandCursor)
            pb.setAccessibleName(f"Preset shortcut {label}")
            pb.setAccessibleDescription(f"Set hotkey to {label}")
            pb.setStyleSheet(
                f"QPushButton {{ background: {t['chip_bg']}; color: {t['text']}; "
                f"border: 1px solid {t['border']}; border-radius: 6px; padding: 0 10px; font-size: 11px; }}"
                f"QPushButton:hover {{ background: {t['sidebar_active']}; }}"
            )
            pb.clicked.connect(lambda _=False, c=combo: self._set_candidate(c))
            preset_row.addWidget(pb)
        preset_row.addStretch()
        layout.addLayout(preset_row)

        self.lbl_feedback = QLabel("")
        self.lbl_feedback.setStyleSheet(f"font-size: 11px; color: {t['accent_crimson']}; font-weight: 600;")
        layout.addWidget(self.lbl_feedback)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)
        btn_row.addStretch()

        self.btn_clear = QPushButton("Clear")
        self.btn_clear.setAccessibleName("Clear shortcut")
        self.btn_clear.setAccessibleDescription("Reset and remove the current key binding")
        self.btn_clear.setStyleSheet(
            f"QPushButton {{ background: {t['secondary_btn_bg']}; color: {t['text']}; "
            f"border: 1px solid {t['border']}; border-radius: 8px; padding: 6px 12px; }}"
        )
        self.btn_clear.clicked.connect(self._on_clear)
        btn_row.addWidget(self.btn_clear)

        self.btn_cancel = QPushButton("Cancel")
        self.btn_cancel.setAccessibleName("Cancel shortcut capture")
        self.btn_cancel.setAccessibleDescription("Close dialog without saving shortcut changes")
        self.btn_cancel.setStyleSheet(
            f"QPushButton {{ background: transparent; color: {t['text_muted']}; border: none; padding: 6px 10px; }}"
        )
        self.btn_cancel.clicked.connect(self.reject)
        btn_row.addWidget(self.btn_cancel)

        self.btn_save = QPushButton("Save Shortcut")
        self.btn_save.setAccessibleName("Save shortcut")
        self.btn_save.setAccessibleDescription("Save and apply the recorded key combination")
        self.btn_save.setStyleSheet(
            f"QPushButton {{ background: {t['primary_btn_bg']}; color: {t['primary_btn_text']}; "
            f"font-weight: 700; border-radius: 8px; padding: 6px 16px; }}"
            f"QPushButton:hover {{ background: {t['primary_btn_hover']}; }}"
        )
        self.btn_save.clicked.connect(self._on_save)
        btn_row.addWidget(self.btn_save)
        layout.addLayout(btn_row)

    def _set_candidate(self, candidate: str) -> None:
        t = get_theme_tokens(self._theme)
        self._final_shortcut = candidate
        self.lbl_feedback.setText("")
        self.display_chip.setText(candidate.upper().replace("+", " + "))
        self.display_chip.setStyleSheet(
            f"background: {t['accent_fathom_tint']}; border: 1.5px solid {t['accent_fathom']}; "
            f"border-radius: 10px; padding: 12px; font-size: 14px; font-weight: 700; color: {t['text']};"
        )

    def _on_clear(self) -> None:
        t = get_theme_tokens(self._theme)
        self._final_shortcut = ""
        self.display_chip.setText("Press keys...")
        self.display_chip.setStyleSheet(
            f"background: {t['surface_well']}; border: 1.5px solid {t['border']}; "
            f"border-radius: 10px; padding: 12px; font-size: 14px; font-weight: 700; color: {t['text']};"
        )
        self.lbl_feedback.setText("")

    def keyPressEvent(self, event: QKeyEvent) -> None:
        key = event.key()
        modifiers = event.modifiers()
        if key == Qt.Key.Key_Escape and not modifiers:
            self.reject()
            event.accept()
            return
        if key in (Qt.Key.Key_Control, Qt.Key.Key_Shift, Qt.Key.Key_Alt, Qt.Key.Key_Meta):
            event.accept()
            return

        parts: List[str] = []
        if modifiers & Qt.KeyboardModifier.ControlModifier:
            parts.append("ctrl")
        if modifiers & Qt.KeyboardModifier.AltModifier:
            parts.append("alt")
        if modifiers & Qt.KeyboardModifier.ShiftModifier:
            parts.append("shift")
        if modifiers & Qt.KeyboardModifier.MetaModifier:
            parts.append("win")

        key_name = QKeySequence(key).toString().lower()
        if not key_name or key_name in ("ctrl", "alt", "shift", "meta"):
            if key == Qt.Key.Key_Space:
                key_name = "space"
            elif Qt.Key.Key_F1 <= key <= Qt.Key.Key_F24:
                key_name = f"f{key - Qt.Key.Key_F1 + 1}"
            elif key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                key_name = "enter"
            elif key == Qt.Key.Key_Tab:
                key_name = "tab"
            elif key == Qt.Key.Key_Escape:
                key_name = "esc"

        if key_name and key_name not in parts:
            parts.append(key_name)
        if not parts:
            event.accept()
            return

        candidate = "+".join(parts)
        prohibited = {"ctrl+c", "ctrl+v", "ctrl+x", "ctrl+z", "alt+tab", "ctrl+alt+del", "win+l", "alt+f4"}
        if candidate in prohibited:
            t = get_theme_tokens(self._theme)
            self.lbl_feedback.setText(f"'{candidate.upper()}' is a reserved Windows shortcut.")
            self.display_chip.setStyleSheet(
                f"background: {t['surface_well']}; border: 1.5px solid {t['accent_crimson']}; "
                f"border-radius: 10px; padding: 12px; font-size: 14px; font-weight: 700; color: {t['text']};"
            )
            return

        from voxlocal.win32.hotkeys import parse_hotkey_string
        if not parse_hotkey_string(candidate):
            self.lbl_feedback.setText(f"Unable to bind shortcut: {candidate}")
            return

        self._set_candidate(candidate)
        event.accept()

    def _on_save(self) -> None:
        if not self._final_shortcut:
            self.lbl_feedback.setText("Please press a valid key combination first.")
            return
        self.accept()

    def get_shortcut(self) -> str:
        return self._final_shortcut


class SettingsWorkspaceWidget(QWidget):
    """Wispr Flow-inspired two-group Settings workspace backed directly by AppConfig & DB."""

    replay_tour_requested = pyqtSignal()
    status_toast = pyqtSignal(str, str)
    mic_level_updated = pyqtSignal(float)
    open_calendar_requested = pyqtSignal()
    _model_download_progress = pyqtSignal(str, int, str)
    _model_download_finished = pyqtSignal(str, bool, str)
    _rebuild_index_finished = pyqtSignal(bool, str)
    _mics_loaded = pyqtSignal(list)

    _cached_mics: Optional[List[Any]] = None
    _cached_mics_ts: float = 0.0

    SECTIONS = [
        ("General", "Hotkeys, microphone & local AI engine", "group1"),
        ("System", "Appearance, Flow Bar docking & audio cues", "group1"),
        ("Notetaker", "Call detection, video capture & defaults", "group1"),
        ("Vibe coding", "Developer identifiers & file tagging", "group1"),
        ("MCP", "Connect meetings to Claude, ChatGPT & Gemini", "group1"),
        ("Account & Calendar", "Microsoft 365 calendar sync & profile", "group2"),
        ("Data and Privacy", "Retention, export & selective cleanup", "group2"),
    ]

    def __init__(
        self,
        controller: AppController,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.controller = controller
        self._theme = getattr(controller, "theme", "light")
        self._nav_buttons: List[QPushButton] = []
        self._toggles: List[VoxToggleSwitch] = []
        self._flat_combos: List[VoxFlatComboBox] = []
        self._info_buttons: List[VoxInfoTooltipButton] = []
        self._hotkey_buttons: Dict[str, QPushButton] = {}
        self._calendar_poll_timer: Optional[QTimer] = None
        self._mic_probe = None

        self._build_ui()
        self.mic_level_updated.connect(lambda lvl: self.mic_level_bar.set_level(lvl) if hasattr(self, "mic_level_bar") else None)
        self._model_download_progress.connect(self._on_model_download_progress)
        self._model_download_finished.connect(self._on_model_download_finished)
        self._rebuild_index_finished.connect(self._on_rebuild_index_finished)
        self._mics_loaded.connect(self._apply_mic_devices)
        if hasattr(self.controller, "meeting_models_updated"):
            self.controller.meeting_models_updated.connect(self._refresh_meeting_model_rows)
        if hasattr(self.controller, "auth_state_changed"):
            self.controller.auth_state_changed.connect(self._on_controller_account_changed)
        if hasattr(self.controller, "entitlement_changed"):
            self.controller.entitlement_changed.connect(self._on_controller_account_changed)
        if hasattr(self.controller, "timezone_changed"):
            self.controller.timezone_changed.connect(self._on_controller_timezone_changed)
        self.load_from_config()
        self._update_account_ui()
        self.apply_theme(self._theme)

    def _build_ui(self) -> None:
        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Left sub-navigation pane
        self.sub_nav = QFrame()
        self.sub_nav.setFixedWidth(210)
        nav_layout = QVBoxLayout(self.sub_nav)
        nav_layout.setContentsMargins(16, 22, 12, 22)
        nav_layout.setSpacing(4)

        lbl_settings_hdr = QLabel("Settings")
        lbl_settings_hdr.setFont(get_ui_font(22, 500))
        nav_layout.addWidget(lbl_settings_hdr)
        nav_layout.addSpacing(8)

        self.lbl_group1 = QLabel("WORKSPACE")
        self.lbl_group1.setStyleSheet("font-size: 10px; font-weight: 700; letter-spacing: 0.08em;")
        nav_layout.addWidget(self.lbl_group1)

        _sec_icons = ("sliders", "settings", "meetings", "code", "mcp", "user", "shield")
        added_g2 = False
        for idx, (title, _desc, grp) in enumerate(self.SECTIONS):
            if grp == "group2" and not added_g2:
                added_g2 = True
                nav_layout.addSpacing(12)
                self.lbl_group2 = QLabel("ACCOUNT & PRIVACY")
                self.lbl_group2.setStyleSheet("font-size: 10px; font-weight: 700; letter-spacing: 0.08em;")
                nav_layout.addWidget(self.lbl_group2)

            btn = QPushButton("  " + title.replace("&", "&&"))
            btn.setProperty("vox_icon_name", _sec_icons[idx] if idx < len(_sec_icons) else "settings")
            btn.setIconSize(QSize(15, 15))
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setFixedHeight(34)
            btn.setAccessibleName(f"{title} settings section")
            btn.setAccessibleDescription(_desc)
            btn.clicked.connect(lambda _=False, i=idx: self.select_section(i))
            self._nav_buttons.append(btn)
            nav_layout.addWidget(btn)

        nav_layout.addStretch(1)
        root.addWidget(self.sub_nav)

        # Right content stack inside scroll area
        self.stack = QStackedWidget()
        self.stack.addWidget(self._scroll_wrap(self._build_general_page()))
        self.stack.addWidget(self._scroll_wrap(self._build_system_page()))
        self.stack.addWidget(self._scroll_wrap(self._build_notetaker_page()))
        self.stack.addWidget(self._scroll_wrap(self._build_vibe_page()))
        self.mcp_panel = McpSettingsPanel(self.controller, parent=self)
        self.stack.addWidget(self._scroll_wrap(self.mcp_panel))
        self.stack.addWidget(self._scroll_wrap(self._build_account_page()))
        self.stack.addWidget(self._scroll_wrap(self._build_privacy_page()))
        root.addWidget(self.stack, 1)

        self.select_section(0)

    def _scroll_wrap(self, inner: QWidget) -> QScrollArea:
        sc = QScrollArea()
        sc.setWidgetResizable(True)
        sc.setFrameShape(QFrame.Shape.NoFrame)
        sc.setWidget(inner)
        return sc

    def select_section(self, idx: int) -> None:
        idx = max(0, min(idx, self.stack.count() - 1))
        if idx != 0:
            self._stop_mic_probe()
        self.stack.setCurrentIndex(idx)
        for i, btn in enumerate(self._nav_buttons):
            btn.setChecked(i == idx)
        self._refresh_sub_nav_icons()
        sec_title = self.SECTIONS[idx][0] if 0 <= idx < len(self.SECTIONS) else ""
        if sec_title == "Account & Calendar":
            self._update_account_ui()
            self._refresh_calendar_status()
        elif sec_title == "MCP" and hasattr(self, "mcp_panel"):
            self.mcp_panel.refresh_state()

    def _refresh_sub_nav_icons(self) -> None:
        t = get_theme_tokens(self._theme)
        idle_col = t.get("text_secondary", "#475569")
        act_col = t.get("accent_dawn_text", t.get("accent", "#1967D2"))
        for btn in self._nav_buttons:
            iname = btn.property("vox_icon_name")
            if iname:
                checked = bool(btn.isChecked())
                btn.setIcon(get_icon(str(iname), act_col if checked else idle_col, 15, filled=checked))

    def _make_combo(self, *, min_width: int = 190, max_width: int = 320, leading_icon: str = "") -> VoxFlatComboBox:
        cmb = VoxFlatComboBox(
            leading_icon_name=leading_icon,
            theme=self._theme,
            height=32,
            min_width=min_width,
        )
        if max_width > 0:
            cmb.setMaximumWidth(max_width)
        self._flat_combos.append(cmb)
        return cmb

    # ------------------------------------------------------------------
    # Row builders
    # ------------------------------------------------------------------
    def _page_shell(self, title: str, subtitle: str) -> tuple[QWidget, QVBoxLayout]:
        w = QWidget()
        w.setObjectName("settingsScrollBody")
        lay = QVBoxLayout(w)
        lay.setContentsMargins(28, 22, 28, 26)
        lay.setSpacing(14)

        hdr_row = QHBoxLayout()
        hdr_row.setSpacing(8)
        lbl_t = QLabel(title)
        lbl_t.setFont(get_ui_font(24, 500))
        hdr_row.addWidget(lbl_t)
        info_btn = VoxInfoTooltipButton(subtitle, theme=self._theme, accessible_name=f"About {title} settings")
        self._info_buttons.append(info_btn)
        hdr_row.addWidget(info_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        hdr_row.addStretch(1)
        lay.addLayout(hdr_row)
        return w, lay

    def _make_card(self) -> tuple[QFrame, QVBoxLayout]:
        card = QFrame()
        card.setObjectName("settingsCard")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(18, 14, 18, 14)
        lay.setSpacing(10)
        return card, lay

    def _maybe_add_row_divider(self, parent_lay: QVBoxLayout) -> None:
        if parent_lay.count() > 0:
            div = QFrame()
            div.setObjectName("settingsRowDivider")
            div.setFixedHeight(1)
            parent_lay.addWidget(div)

    def _add_toggle_row(
        self,
        parent_lay: QVBoxLayout,
        title: str,
        desc: str,
        on_toggle: Callable[[bool], None],
    ) -> VoxToggleSwitch:
        self._maybe_add_row_divider(parent_lay)
        row = QHBoxLayout()
        row.setSpacing(12)
        col = QVBoxLayout()
        col.setSpacing(2)
        lbl_t = QLabel(title)
        lbl_t.setStyleSheet("font-size: 13px; font-weight: 600;")
        lbl_d = QLabel(desc)
        lbl_d.setObjectName("settingsMuted")
        lbl_d.setWordWrap(True)
        col.addWidget(lbl_t)
        col.addWidget(lbl_d)
        row.addLayout(col, 1)

        sw = VoxToggleSwitch(theme=self._theme)
        sw.setAccessibleName(f"{title} toggle")
        sw.setAccessibleDescription(desc)
        sw.toggled.connect(on_toggle)
        self._toggles.append(sw)
        row.addWidget(sw)
        parent_lay.addLayout(row)
        return sw

    def _add_control_row(
        self,
        parent_lay: QVBoxLayout,
        title: str,
        desc: str,
        control: QWidget,
    ) -> None:
        self._maybe_add_row_divider(parent_lay)
        row = QHBoxLayout()
        row.setSpacing(12)
        text_wrap = QWidget()
        text_wrap.setStyleSheet("background: transparent;")
        text_wrap.setMinimumWidth(220)
        col = QVBoxLayout(text_wrap)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(2)
        lbl_t = QLabel(title)
        lbl_t.setStyleSheet("font-size: 13px; font-weight: 600;")
        lbl_d = QLabel(desc)
        lbl_d.setObjectName("settingsMuted")
        lbl_d.setWordWrap(True)
        col.addWidget(lbl_t)
        col.addWidget(lbl_d)
        row.addWidget(text_wrap, 1)
        control.setAccessibleName(title)
        control.setAccessibleDescription(desc)
        row.addWidget(control, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        parent_lay.addLayout(row)

    def _add_hotkey_row(
        self,
        parent_lay: QVBoxLayout,
        field_name: str,
        title: str,
        desc: str,
    ) -> QPushButton:
        btn = QPushButton("...")
        btn.setObjectName("keycapBtn")
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setMinimumWidth(148)
        btn.setAccessibleName(f"{title} hotkey")
        btn.setAccessibleDescription(f"Click to record a new key combination for {title}")
        btn.clicked.connect(lambda _=False, f=field_name, t=title: self._edit_hotkey(f, t))
        self._hotkey_buttons[field_name] = btn
        self._add_control_row(parent_lay, title, desc, btn)
        return btn

    # ------------------------------------------------------------------
    # Sub-pages
    # ------------------------------------------------------------------
    def _build_general_page(self) -> QWidget:
        page, lay = self._page_shell("General", "Configure hotkeys, microphone hardware, and local speech models.")

        # Hotkeys card
        card_hk, hk_lay = self._make_card()
        self.combo_dict_mode = self._make_combo(min_width=230, max_width=280)
        self.combo_dict_mode.setAccessibleName("Dictation trigger style")
        self.combo_dict_mode.addItem("Hold to Speak", "push_to_talk")
        self.combo_dict_mode.addItem("Click to Toggle", "toggle")
        self.combo_dict_mode.addItem("Hybrid (Hold or Tap)", "hybrid")
        self.combo_dict_mode.currentIndexChanged.connect(self._on_dict_mode_changed)
        self._add_control_row(
            hk_lay,
            "Dictation Trigger Style",
            "Choose whether your dictation key holds to speak or switches on/off with a click.",
            self.combo_dict_mode,
        )
        self._add_hotkey_row(hk_lay, "ptt_hotkey", "Push-to-Talk / Dictation Key", "Primary key to hold or toggle speech dictation.")
        self.sw_hands_free_dt = self._add_toggle_row(
            hk_lay,
            "Double-tap for Hands-Free",
            "Quickly double-tap your dictation key to lock listening without holding.",
            lambda v: self._save_cfg("hands_free_double_tap", v, apply_hotkeys=True),
        )
        self.sw_notetaker_tt = self._add_toggle_row(
            hk_lay,
            "Triple-tap to start Notetaker",
            "Triple-tap your dictation key to start or stop meeting note capture.",
            lambda v: self._save_cfg("notetaker_triple_tap", v, apply_hotkeys=True),
        )
        self._add_hotkey_row(hk_lay, "typing_hotkey", "Toggle Dictation Hotkey", "Start or stop hands-free voice typing.")
        self._add_hotkey_row(hk_lay, "scratchpad_hotkey", "Open Scratchpad", "Toggle floating note pad from any app.")
        self._add_hotkey_row(hk_lay, "paste_last_hotkey", "Paste Last Dictation", "Re-insert your most recent dictation at cursor.")
        self._add_hotkey_row(hk_lay, "copy_last_hotkey", "Copy Last Dictation", "Copy your most recent dictation to clipboard.")
        lay.addWidget(card_hk)

        # Microphone & Model card
        card_mic, mic_lay = self._make_card()
        mic_wrap = QWidget()
        mic_wrap.setStyleSheet("background: transparent;")
        mic_box = QHBoxLayout(mic_wrap)
        mic_box.setContentsMargins(0, 0, 0, 0)
        mic_box.setSpacing(6)
        self.combo_mic = self._make_combo(min_width=210, max_width=280, leading_icon="mic")
        self.combo_mic.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.combo_mic.setAccessibleName("Microphone input device")
        self.combo_mic.setAccessibleDescription("Select primary audio input device for dictation and meeting recording")
        self.combo_mic.currentIndexChanged.connect(self._on_mic_selected)
        btn_refresh_mic = QPushButton("Refresh")
        btn_refresh_mic.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_refresh_mic.setAccessibleName("Refresh microphones")
        btn_refresh_mic.setAccessibleDescription("Scan and reload available system audio input devices")
        btn_refresh_mic.clicked.connect(self._populate_mics)
        mic_box.addWidget(self.combo_mic)
        mic_box.addWidget(btn_refresh_mic)
        self._add_control_row(mic_lay, "Microphone", "Primary input device for dictation and calls.", mic_wrap)

        # Live microphone deflection level visualizer row
        level_wrap = QWidget()
        level_wrap.setStyleSheet("background: transparent;")
        level_box = QHBoxLayout(level_wrap)
        level_box.setContentsMargins(0, 0, 0, 0)
        level_box.setSpacing(8)

        self.mic_level_bar = VoxAudioVisualizerBar(parent=level_wrap)
        self.mic_level_bar.setFixedHeight(12)
        self.mic_level_bar.setMinimumWidth(160)
        self.mic_level_bar.setAccessibleName("Microphone input level meter")
        self.mic_level_bar.setAccessibleDescription("Live visual volume meter reflecting audio input from the selected microphone")

        self.btn_test_mic = QPushButton("Test Mic")
        self.btn_test_mic.setCheckable(True)
        self.btn_test_mic.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_test_mic.setAccessibleName("Test microphone")
        self.btn_test_mic.setAccessibleDescription("Start or stop real-time microphone level meter testing")
        self.btn_test_mic.clicked.connect(self._toggle_mic_test)

        level_box.addWidget(self.mic_level_bar, 1)
        level_box.addWidget(self.btn_test_mic)
        self._add_control_row(mic_lay, "Microphone Input Level", "Speak into your microphone to verify audio deflection.", level_wrap)

        gain_wrap = QWidget()
        gain_wrap.setStyleSheet("background: transparent;")
        gain_box = QHBoxLayout(gain_wrap)
        gain_box.setContentsMargins(0, 0, 0, 0)
        self.slider_mic_gain = QSlider(Qt.Orientation.Horizontal)
        self.slider_mic_gain.setRange(50, 250)
        self.slider_mic_gain.setFixedWidth(160)
        self.slider_mic_gain.setAccessibleName("Microphone gain slider")
        self.slider_mic_gain.setAccessibleDescription("Adjust digital microphone boost from 0.5x to 2.5x")
        self.lbl_mic_gain = QLabel("1.0x")
        self.slider_mic_gain.valueChanged.connect(self._on_mic_gain_changed)
        gain_box.addWidget(self.slider_mic_gain)
        gain_box.addWidget(self.lbl_mic_gain)
        self._add_control_row(mic_lay, "Microphone Gain", "Boost quiet headset or laptop microphones.", gain_wrap)

        self.combo_lang = self._make_combo(min_width=240, max_width=300, leading_icon="globe")
        self.combo_lang.setAccessibleName("Recognition language")
        self.combo_lang.setAccessibleDescription("Select spoken dictation language: English + Hindi, English only, or Hindi only")
        self.combo_lang.addItem("English + Hindi (Hinglish)", "en+hi")
        self.combo_lang.addItem("English only", "en")
        self.combo_lang.addItem("Hindi only", "hi")
        self.combo_lang.currentIndexChanged.connect(self._on_language_changed)
        self._add_control_row(mic_lay, "Languages", "Select recognized dictation languages.", self.combo_lang)

        self.sw_hinglish = self._add_toggle_row(
            mic_lay,
            "Hinglish Smart Normalization",
            "Keep Romanized Hinglish phrasing crisp and readable automatically.",
            lambda v: self._save_cfg("hinglish_enabled", v),
        )

        self.combo_model = self._make_combo(min_width=250, max_width=320)
        self.combo_model.setAccessibleName("Speech transcription model")
        self.combo_model.setAccessibleDescription("Select local Whisper model for transcription speed versus accuracy")
        for mdl_lbl, mdl in (
            ("small (Recommended · EN/HI)", "small"),
            ("base.en (Ultra-Fast English)", "base.en"),
            ("large-v3-turbo (Multilingual)", "large-v3-turbo"),
            ("large-v3 (Max Accuracy)", "large-v3"),
            ("medium", "medium"),
            ("base", "base"),
            ("tiny", "tiny"),
        ):
            self.combo_model.addItem(mdl_lbl, mdl)
        self.combo_model.currentIndexChanged.connect(self._on_model_changed)
        self._add_control_row(mic_lay, "Speech Model", "All transcription runs locally on your PC.", self.combo_model)

        self.combo_compute = self._make_combo(min_width=230, max_width=300)
        self.combo_compute.setAccessibleName("Whisper compute precision")
        self.combo_compute.setAccessibleDescription("Hardware precision for Whisper speech inference: Fastest (int8), Balanced (default), or Maximum Accuracy (float16)")
        for label, val in (
            ("Fastest (Lower Memory)", "int8"),
            ("Balanced (Recommended)", "int8_float16"),
            ("Maximum Accuracy", "float16"),
            ("Automatic", "default"),
        ):
            self.combo_compute.addItem(label, val)
        self.combo_compute.currentIndexChanged.connect(self._on_compute_changed)
        self._add_control_row(mic_lay, "Compute Precision", "Hardware precision for Whisper speech inference.", self.combo_compute)

        self.combo_profile = self._make_combo(min_width=220, max_width=260)
        self.combo_profile.setAccessibleName("Speed versus accuracy profile")
        self.combo_profile.setAccessibleDescription("Select performance profile: Fast, Balanced, or Maximum Accuracy")
        for prof_lbl, prof in (("Fast", "fast"), ("Balanced (Recommended)", "balanced"), ("Maximum Accuracy", "max_accuracy")):
            self.combo_profile.addItem(prof_lbl, prof)
        self.combo_profile.currentIndexChanged.connect(self._on_profile_changed)
        self._add_control_row(mic_lay, "Speed vs. Accuracy Profile", "Balance dictation latency and accuracy.", self.combo_profile)

        lay.addWidget(card_mic)

        # Time Zone & World Clock card (Google Material 3)
        card_tz, tz_lay = self._make_card()
        from voxlocal.core.timezone_service import list_selectable_timezones

        self.combo_timezone = self._make_combo(min_width=240, max_width=360)
        self.combo_timezone.setAccessibleName("Display time zone")
        self.combo_timezone.setAccessibleDescription(
            "Select primary display time zone applied across all Calendar views, Home, Notetaker, and exports"
        )
        for item in list_selectable_timezones():
            self.combo_timezone.addItem(item["label"], item["id"])
        self.combo_timezone.currentIndexChanged.connect(self._on_primary_timezone_selected)
        self.lbl_tz_now_hint = QLabel("")
        self.lbl_tz_now_hint.setObjectName("settingsMuted")
        self._add_control_row(
            tz_lay,
            "Display Time Zone",
            "Applies globally to all Calendar views (Month, Week, Day, Upcoming), Home, Notetaker & exports.",
            self.combo_timezone,
        )
        tz_lay.addWidget(self.lbl_tz_now_hint)

        # Secondary Time Zones row (up to 3 parallel columns in Week & Day views)
        sec_hdr = QHBoxLayout()
        sec_hdr.setContentsMargins(0, 6, 0, 0)
        sec_hdr.setSpacing(8)
        sec_meta = QVBoxLayout()
        sec_meta.setContentsMargins(0, 0, 0, 0)
        sec_meta.setSpacing(2)
        sec_title = QLabel("Additional Time Zones (Week & Day Grid)")
        sec_title.setStyleSheet("font-size: 13px; font-weight: 600;")
        sec_desc = QLabel("Show up to 3 extra time zones side-by-side in Week & Day views. Click any chip to promote to Primary.")
        sec_desc.setObjectName("settingsMuted")
        sec_desc.setWordWrap(True)
        sec_meta.addWidget(sec_title)
        sec_meta.addWidget(sec_desc)
        sec_hdr.addLayout(sec_meta, 1)

        self.combo_add_sec_tz = self._make_combo(min_width=200, max_width=290)
        self.combo_add_sec_tz.setAccessibleName("Add secondary time zone")
        self.combo_add_sec_tz.addItem("+ Add time zone...", "")
        for item in list_selectable_timezones():
            if item["id"] == "local":
                continue
            self.combo_add_sec_tz.addItem(f"{item['city']} ({item['short']} · {item['offset']})", item["id"])
        self.combo_add_sec_tz.currentIndexChanged.connect(self._on_add_secondary_tz_selected)
        sec_hdr.addWidget(self.combo_add_sec_tz, 0, Qt.AlignmentFlag.AlignVCenter)
        tz_lay.addLayout(sec_hdr)

        self.tz_chips_host = QWidget()
        self.tz_chips_host.setStyleSheet("background: transparent;")
        self.tz_chips_lay = QHBoxLayout(self.tz_chips_host)
        self.tz_chips_lay.setContentsMargins(0, 4, 0, 0)
        self.tz_chips_lay.setSpacing(8)
        tz_lay.addWidget(self.tz_chips_host)

        lay.addWidget(card_tz)
        lay.addStretch(1)
        return page

    def _build_system_page(self) -> QWidget:
        page, lay = self._page_shell("System", "Customize VOX appearance, Flow Bar docking, sound cues, and behavior.")

        card_app, app_lay = self._make_card()
        self.combo_theme = self._make_combo(min_width=190, max_width=240)
        self.combo_theme.setAccessibleName("Appearance theme")
        self.combo_theme.setAccessibleDescription("Select application color theme: Light Sand, Dark Vast, or Windows System")
        self.combo_theme.addItem("Light (Sand)", "light")
        self.combo_theme.addItem("Dark (Vast)", "dark")
        self.combo_theme.addItem("Match Windows System", "system")
        self.combo_theme.currentIndexChanged.connect(self._on_theme_selected)
        self._add_control_row(app_lay, "Appearance Theme", "Editorial Sand Light or Obsidian Vast Dark.", self.combo_theme)

        self.combo_edge = self._make_combo(min_width=190, max_width=240)
        self.combo_edge.setAccessibleName("Flow Bar screen dock edge")
        self.combo_edge.setAccessibleDescription("Pin the floating dictation pill to any screen edge")
        self.combo_edge.addItem("Bottom Edge", "bottom")
        self.combo_edge.addItem("Left Edge", "left")
        self.combo_edge.addItem("Right Edge", "right")
        self.combo_edge.currentIndexChanged.connect(self._on_edge_selected)
        self._add_control_row(app_lay, "Flow Bar Dock Edge", "Pin the floating dictation pill to any screen edge.", self.combo_edge)

        self.sw_show_flow = self._add_toggle_row(
            app_lay,
            "Show Flow Bar",
            "Keep the floating dictation pill accessible on screen.",
            self._on_show_flow_toggled,
        )
        self.sw_hide_screenshare = self._add_toggle_row(
            app_lay,
            "Hide Flow Bar During Screen Share",
            "Exclude VOX floating surfaces from desktop/window screen shares.",
            self._on_hide_screenshare_toggled,
        )
        self.sw_launch_login = self._add_toggle_row(
            app_lay,
            "Launch VOX at Windows Startup",
            "Start quietly in the system tray when you sign in.",
            self._on_startup_toggled,
        )
        self.sw_reduced_motion = self._add_toggle_row(
            app_lay,
            "Reduced Motion",
            "Disable UI transitions and continuous waveform animations (also follows Windows Accessibility settings).",
            self._on_reduced_motion_toggled,
        )
        lay.addWidget(card_app)

        card_ux, ux_lay = self._make_card()
        self.sw_sounds = self._add_toggle_row(
            ux_lay,
            "Sound Effects",
            "Play subtle warm chimes when dictation starts, stops, or cancels.",
            lambda v: self._save_cfg("sound_effects", v),
        )
        self.sw_mute_sys = self._add_toggle_row(
            ux_lay,
            "Mute System Audio While Dictating",
            "Pause background music/video audio during active dictation.",
            lambda v: self._save_cfg("mute_audio_while_dictating", v),
        )
        self.sw_smart_fmt = self._add_toggle_row(
            ux_lay,
            "Smart Formatting & Punctuation",
            "Automatically insert punctuation, capitalization, and list structure.",
            lambda v: self._save_cfg("smart_formatting", v),
        )
        self.sw_auto_dict = self._add_toggle_row(
            ux_lay,
            "Auto-Learn Dictionary From Corrections",
            "Learn spellings automatically when you edit a Home dictation card.",
            lambda v: self._save_cfg("auto_add_dictionary", v),
        )
        self.sw_ctx = self._add_toggle_row(
            ux_lay,
            "App Context Awareness",
            "Adapt tone and formatting based on the active target application.",
            lambda v: self._save_cfg("context_awareness", v),
        )
        self.sw_email_sig = self._add_toggle_row(
            ux_lay,
            "Email Auto-Signature",
            "Append your custom sign-off when dictating in mail apps.",
            lambda v: self._save_cfg("email_auto_signature", v),
        )
        self.txt_email_sig = QLineEdit()
        self.txt_email_sig.setPlaceholderText("e.g. Best regards, Milind")
        self.txt_email_sig.setAccessibleName("Email auto-signature text")
        self.txt_email_sig.setAccessibleDescription("Enter custom sign-off message automatically appended in mail applications")
        self.txt_email_sig.editingFinished.connect(
            lambda: self._save_cfg("email_signature_text", self.txt_email_sig.text().strip())
        )
        self._add_control_row(ux_lay, "Email Sign-Off Text", "Text appended when Email Auto-Signature is enabled.", self.txt_email_sig)

        btn_tour = QPushButton("Replay Onboarding Tour")
        btn_tour.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_tour.setAccessibleName("Replay guided onboarding tour")
        btn_tour.setAccessibleDescription("Launch interactive setup walkthrough and dictation playground")
        btn_tour.clicked.connect(self.replay_tour_requested.emit)
        self._add_control_row(ux_lay, "Guided Tour & Test", "Re-open the VOX setup walkthrough and playground.", btn_tour)
        lay.addWidget(card_ux)
        lay.addStretch(1)
        return page

    def _build_notetaker_page(self) -> QWidget:
        page, lay = self._page_shell("Notetaker", "Control call detection, call-only video recording, and summary automation.")

        card_nt, nt_lay = self._make_card()
        self.sw_prompt_call = self._add_toggle_row(
            nt_lay,
            "Detect Teams / Zoom / Meet Calls",
            "Show a non-intrusive card when an active call window starts.",
            self._on_prompt_call_toggled,
        )
        self.sw_auto_start_call = self._add_toggle_row(
            nt_lay,
            "Start Notetaker Automatically on Call",
            "Turn on Notetaker as soon as your meeting begins without waiting for confirmation.",
            self._on_auto_start_call_toggled,
        )
        self.combo_rec_mode = self._make_combo(min_width=220, max_width=260)
        self.combo_rec_mode.setAccessibleName("Default call capture mode")
        self.combo_rec_mode.setAccessibleDescription("Capture only the meeting window (never your desktop)")
        self.combo_rec_mode.addItem("Audio + Call Window Video", "audio_video")
        self.combo_rec_mode.addItem("Audio Only", "audio_only")
        self.combo_rec_mode.currentIndexChanged.connect(self._on_rec_mode_changed)
        self._add_control_row(nt_lay, "Default Call Capture Mode", "Capture only the meeting window (never your desktop).", self.combo_rec_mode)

        self.spin_fps = QSpinBox()
        self.spin_fps.setRange(5, 30)
        self.spin_fps.setSuffix(" fps")
        self.spin_fps.setAccessibleName("Call video frame rate")
        self.spin_fps.setAccessibleDescription("Frame rate used when recording shared slides/screen")
        self.spin_fps.valueChanged.connect(lambda v: self._save_cfg("screen_fps", int(v)))
        self._add_control_row(nt_lay, "Call Video Frame Rate", "Frame rate used when recording shared slides/screen.", self.spin_fps)

        self.sw_nt_auto_end = self._add_toggle_row(
            nt_lay,
            "Auto-End When Call Closes",
            "Finish and summarize notes automatically when the meeting window closes.",
            lambda v: self._save_cfg("notetaker_auto_end", v),
        )
        self.sw_nt_auto_open = self._add_toggle_row(
            nt_lay,
            "Auto-Open Notes After Call",
            "Open completed summary notes in VOX when call transcription finishes.",
            lambda v: self._save_cfg("notetaker_auto_open_summary", v),
        )
        self.sw_nt_speakers = self._add_toggle_row(
            nt_lay,
            "Automatic Speaker Attribution",
            "Separate voices locally and attribute speakers in transcripts.",
            lambda v: self._save_cfg("notetaker_auto_detect_speakers", v),
        )
        self.sw_speaker_auto_id = self._add_toggle_row(
            nt_lay,
            "Automatic Speaker Identification",
            "Identify real participant names locally using calendar invites, active call roster, and voiceprints.",
            lambda v: self._save_cfg("speaker_auto_identify_enabled", bool(v)),
        )
        self.sw_voiceprint_rec = self._add_toggle_row(
            nt_lay,
            "Remember Local Voiceprints",
            "Learn colleagues' voices on this PC only to recognize speakers across future meetings.",
            lambda v: self._save_cfg("voiceprint_recognition_enabled", bool(v)),
        )
        self.sw_live_participants = self._add_toggle_row(
            nt_lay,
            "Read Active Call Participants",
            "Passively read visible Teams, Zoom, and Google Meet participant names during recording (no bots).",
            lambda v: self._save_cfg("live_participant_capture_enabled", bool(v)),
        )
        self.btn_manage_voiceprints = QPushButton("Manage Voiceprints (0)")
        self.btn_manage_voiceprints.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_manage_voiceprints.setAccessibleName("Manage Locally Saved Speaker Voiceprints")
        self.btn_manage_voiceprints.clicked.connect(self._open_voiceprints_dialog)
        self._add_control_row(
            nt_lay,
            "Saved Speaker Voiceprints (100% Local)",
            "Review or permanently delete locally learned voice signatures stored in SQLite.",
            self.btn_manage_voiceprints,
        )
        self.sw_echo_bleed = self._add_toggle_row(
            nt_lay,
            "Echo-Bleed Suppression",
            "Suppress remote speaker bleed picked up by open laptop microphones during post-call transcription.",
            lambda v: self._save_cfg("meeting_echo_bleed_suppression", bool(v)),
        )
        self.sw_glossary_norm = self._add_toggle_row(
            nt_lay,
            "Glossary & Vocabulary Normalization",
            "Apply custom vocabulary & knowledge glossary terms while keeping immutable raw ASR text.",
            lambda v: self._save_cfg("meeting_glossary_correction", bool(v)),
        )
        self.combo_llm_device = self._make_combo(min_width=240, max_width=300)
        self.combo_llm_device.setAccessibleName("Meeting Intelligence Execution Device")
        self.combo_llm_device.setAccessibleDescription(
            "Select Vulkan GPU (auto CPU fallback), Vulkan GPU preferred, or CPU-only execution for Qwen3.5-4B"
        )
        self.combo_llm_device.addItem("Auto (GPU → CPU Fallback)", "auto")
        self.combo_llm_device.addItem("Vulkan GPU", "vulkan")
        self.combo_llm_device.addItem("CPU Only", "cpu")
        self.combo_llm_device.currentIndexChanged.connect(
            lambda: self._save_cfg("llm_device", str(self.combo_llm_device.currentData() or "auto"))
        )
        self._add_control_row(
            nt_lay,
            "Meeting Intelligence Execution",
            "Local AI Brain runtime (4B or Pro 9B) for summaries, decisions, actions, knowledge & Ask VOX.",
            self.combo_llm_device,
        )
        self.combo_drawer_start = self._make_combo(min_width=210, max_width=260)
        self.combo_drawer_start.setAccessibleName("Notepad on Call Start")
        self.combo_drawer_start.setAccessibleDescription("Drawer behavior when Notetaker begins recording")
        self.combo_drawer_start.addItem("Open Floating Drawer", "open")
        self.combo_drawer_start.addItem("Show Compact Pill Only", "minimized")
        self.combo_drawer_start.addItem("Keep Closed", "closed")
        self.combo_drawer_start.currentIndexChanged.connect(
            lambda: self._save_cfg("notetaker_notepad_on_start", self.combo_drawer_start.currentData())
        )
        self._add_control_row(nt_lay, "Notepad on Call Start", "Drawer behavior when Notetaker begins recording.", self.combo_drawer_start)

        self.spin_max_len = QSpinBox()
        self.spin_max_len.setRange(15, 360)
        self.spin_max_len.setSingleStep(15)
        self.spin_max_len.setSuffix(" min")
        self.spin_max_len.setMinimumWidth(110)
        self.spin_max_len.setAccessibleName("Maximum Recording Length")
        self.spin_max_len.setAccessibleDescription("Safety cap per single call recording")
        self.spin_max_len.valueChanged.connect(lambda v: self._save_cfg("notetaker_max_length_min", int(v)))
        self._add_control_row(nt_lay, "Maximum Recording Length", "Safety cap per single call recording.", self.spin_max_len)

        self.combo_lead_min = self._make_combo(min_width=185, max_width=240)
        self.combo_lead_min.setAccessibleName("Calendar Reminder Lead Time")
        self.combo_lead_min.setAccessibleDescription("When to surface upcoming meeting reminder cards")
        for mins in (1, 2, 5, 10):
            self.combo_lead_min.addItem(f"{mins} min before start", mins)
        self.combo_lead_min.currentIndexChanged.connect(
            lambda: self._save_cfg("calendar_reminder_lead_min", int(self.combo_lead_min.currentData() or 1))
        )
        self._add_control_row(nt_lay, "Calendar Reminder Lead Time", "When to surface upcoming meeting reminder cards.", self.combo_lead_min)

        lay.addWidget(card_nt)

        card_models, mod_lay = self._make_card()
        mod_hdr_row = QHBoxLayout()
        mod_hdr_row.setSpacing(6)
        lbl_mod_hdr = QLabel("Meeting AI Models (100% Local)")
        lbl_mod_hdr.setStyleSheet("font-size: 13.5px; font-weight: 600;")
        mod_hdr_row.addWidget(lbl_mod_hdr)
        btn_mod_info = VoxInfoTooltipButton(
            "Every Meeting AI engine runs 100% locally on your Windows PC — zero audio or transcripts leave your device. "
            "Your Voice Typing (Whisper) models are managed separately in General.",
            theme=self._theme,
            accessible_name="About local meeting AI models",
        )
        self._info_buttons.append(btn_mod_info)
        mod_hdr_row.addWidget(btn_mod_info, 0, Qt.AlignmentFlag.AlignVCenter)
        mod_hdr_row.addStretch(1)
        mod_lay.addLayout(mod_hdr_row)

        # Hardware-adaptive Local LLM Model Tier selector (16 GB Enterprise 9B vs 8 GB Standard 4B)
        ram_gb_label = ""
        self._host_supports_9b = False
        try:
            from voxlocal.engine.llama_server_engine import LlamaServerManager
            tot_mb, _av_mb = LlamaServerManager._get_memory_mb()
            if tot_mb is not None and tot_mb > 0:
                ram_gb = round(tot_mb / 1024.0)
                if tot_mb >= 14000:
                    self._host_supports_9b = True
                    ram_gb_label = f"Detected ~{ram_gb} GB RAM — Pro AI Brain (9B) recommended for the smartest Ask VOX & executive summaries."
                else:
                    ram_gb_label = f"Detected ~{ram_gb} GB RAM — Standard AI Brain (4B) recommended for fast, low-memory performance."
        except Exception:
            ram_gb_label = ""

        tier_row = QHBoxLayout()
        tier_row.setSpacing(10)
        tier_col = QVBoxLayout()
        tier_col.setSpacing(2)
        lbl_tier_t = QLabel("AI Brain Quality Mode")
        lbl_tier_t.setStyleSheet("font-size: 12px; font-weight: 600;")
        lbl_tier_d = QLabel(
            ram_gb_label
            or "Auto uses Pro 9B whenever installed on 16 GB+ PCs and falls back smoothly to Fast 4B when RAM is tight."
        )
        lbl_tier_d.setObjectName("settingsMuted")
        lbl_tier_d.setWordWrap(True)
        tier_col.addWidget(lbl_tier_t)
        tier_col.addWidget(lbl_tier_d)
        tier_row.addLayout(tier_col, 1)

        self.combo_llm_tier = self._make_combo(min_width=250, max_width=320)
        self.combo_llm_tier.addItem("Auto (Pro 9B on 16 GB+, else Fast 4B)", "auto")
        self.combo_llm_tier.addItem("Fast AI Brain — 4B (8 GB+ Safe)", "standard_4b")
        self.combo_llm_tier.addItem("Pro AI Brain — 9B (16 GB+ Smartest)", "enterprise_9b")
        self.combo_llm_tier.currentIndexChanged.connect(self._on_llm_tier_changed)
        tier_row.addWidget(self.combo_llm_tier)
        mod_lay.addLayout(tier_row)

        self._meeting_model_rows: Dict[str, tuple[QLabel, QPushButton, QPushButton]] = {}
        self._meeting_model_progress_bars: Dict[str, QProgressBar] = {}
        model_defs = (
            (
                "meeting_asr",
                "Meeting Speech-to-Text · Cohere Transcribe 2B (~2.75 GB)",
                "Purpose: Converts recorded meeting audio into an accurate English transcript (tuned for Indian & US accents).",
            ),
            (
                "meeting_diarization",
                "Voice Separation & Speaker Recognition · PyAnnote + WeSpeaker (~32 MB)",
                "Purpose: Separates different voices on calls and learns local voiceprints so VOX names who is speaking automatically.",
            ),
            (
                "meeting_llm",
                "Fast AI Brain (Standard) · Qwen3.5-4B (~2.55 GB)",
                "Purpose: Powers Ask VOX chat, summaries, decisions, and action items quickly on any 8 GB+ PC.",
            ),
            (
                "meeting_llm_enterprise",
                "Smartest AI Brain (Pro 9B) · Qwen3.5-9B (~5.29 GB)",
                "Purpose: Upgrades Ask VOX and summaries with deeper ChatGPT-like reasoning, sharper multi-customer analysis, and higher precision (for 16 GB+ PCs).",
            ),
            (
                "meeting_embeddings",
                "Smart Cross-Meeting Search · BGE-Small-EN (~34 MB)",
                "Purpose: Lets Ask VOX search across all your past meetings by meaning — even when you use different words.",
            ),
        )
        for m_key, m_title, m_desc in model_defs:
            row_wrap = QVBoxLayout()
            row_wrap.setSpacing(4)
            row = QHBoxLayout()
            row.setSpacing(8)
            col = QVBoxLayout()
            col.setSpacing(2)
            lt = QLabel(m_title)
            lt.setStyleSheet("font-size: 12px; font-weight: 600;")
            ld = QLabel(m_desc)
            ld.setObjectName("settingsMuted")
            ld.setWordWrap(True)
            col.addWidget(lt)
            col.addWidget(ld)
            row.addLayout(col, 1)

            lbl_st = QLabel("Checking...")
            lbl_st.setStyleSheet("font-size: 11px; font-weight: 600;")
            lbl_st.setMinimumWidth(120)
            lbl_st.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            row.addWidget(lbl_st)

            btn_verify = QPushButton("Verify")
            btn_verify.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_verify.setFixedWidth(72)
            btn_verify.setToolTip("Check that this local AI model is intact and ready to use.")
            btn_verify.clicked.connect(lambda _=False, k=m_key: self._verify_meeting_model(k))
            row.addWidget(btn_verify)

            btn_dl = QPushButton("Download")
            btn_dl.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_dl.setMinimumWidth(128)
            btn_dl.clicked.connect(lambda _=False, k=m_key: self._start_meeting_model_download(k))
            row.addWidget(btn_dl)
            row_wrap.addLayout(row)

            pbar = QProgressBar()
            pbar.setObjectName("settingsUsageBar")
            pbar.setRange(0, 100)
            pbar.setValue(0)
            pbar.setTextVisible(False)
            pbar.setFixedHeight(5)
            pbar.setVisible(False)
            row_wrap.addWidget(pbar)

            mod_lay.addLayout(row_wrap)
            self._meeting_model_rows[m_key] = (lbl_st, btn_dl, btn_verify)
            self._meeting_model_progress_bars[m_key] = pbar

        idx_row = QHBoxLayout()
        idx_row.setSpacing(10)
        idx_col = QVBoxLayout()
        idx_col.setSpacing(2)
        lbl_idx_t = QLabel("Cross-Meeting Search Memory")
        lbl_idx_t.setStyleSheet("font-size: 12px; font-weight: 600;")
        lbl_idx = QLabel(
            "Re-scans your saved meetings so Ask VOX can find answers accurately across all past calls "
            "(useful after renaming speakers or upgrading VOX)."
        )
        lbl_idx.setObjectName("settingsMuted")
        lbl_idx.setWordWrap(True)
        idx_col.addWidget(lbl_idx_t)
        idx_col.addWidget(lbl_idx)
        idx_row.addLayout(idx_col, 1)
        self.btn_rebuild_knowledge = QPushButton("Refresh Search Memory")
        self.btn_rebuild_knowledge.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_rebuild_knowledge.setToolTip("Re-indexes saved meeting transcripts and knowledge for cross-meeting Ask VOX search.")
        self.btn_rebuild_knowledge.clicked.connect(self._start_rebuild_knowledge_index)
        idx_row.addWidget(self.btn_rebuild_knowledge)
        mod_lay.addLayout(idx_row)

        lay.addWidget(card_models)
        lay.addStretch(1)
        return page

    def _build_vibe_page(self) -> QWidget:
        page, lay = self._page_shell("Vibe coding", "Improve accuracy for software development prompts, codebases, and IDEs.")

        card_vc, vc_lay = self._make_card()
        self.sw_vibe_vars = self._add_toggle_row(
            vc_lay,
            "Code Identifier Recognition",
            "Format spoken camelCase, snake_case, PascalCase, and API symbols accurately.",
            lambda v: self._save_cfg("vibe_coding_variable_recognition", v),
        )
        self.sw_vibe_files = self._add_toggle_row(
            vc_lay,
            "Automatic File Tagging",
            "Normalize spoken source file names and paths into clean references.",
            lambda v: self._save_cfg("vibe_coding_file_tagging", v),
        )
        lay.addWidget(card_vc)
        lay.addStretch(1)
        return page

    def _build_account_page(self) -> QWidget:
        page, lay = self._page_shell("Account & Subscription", "VOX Pro entitlements, weekly usage meters, and connected meeting calendars.")

        # 1. Commercial Subscription & Metering Card (P0)
        card_sub, s_lay = self._make_card()

        # Header Row: Plan Badge + Status
        hdr_row = QHBoxLayout()
        self.lbl_user_email = QLabel("Signed in as: <b>Guest / Local Mode</b>")
        self.lbl_user_email.setWordWrap(True)
        self.lbl_user_email.setStyleSheet("font-size: 13px; font-weight: 500;")
        hdr_row.addWidget(self.lbl_user_email, 1)

        self.lbl_plan_badge = QLabel("VOX FREE TIER · ₹0/mo")
        self.lbl_plan_badge.setStyleSheet("color: #f59e0b; font-weight: 700; font-size: 12px; padding: 4px 8px; border-radius: 6px; background: rgba(245, 158, 11, 0.12);")
        hdr_row.addWidget(self.lbl_plan_badge)
        s_lay.addLayout(hdr_row)

        # Editable Profile Display Name Row
        prof_row = QHBoxLayout()
        prof_row.setSpacing(8)
        lbl_disp_name = QLabel("Display Name:")
        lbl_disp_name.setStyleSheet("font-size: 12px; font-weight: 600;")
        prof_row.addWidget(lbl_disp_name)

        self.edit_display_name = QLineEdit()
        self.edit_display_name.setPlaceholderText("Sign in with Google to customize display name")
        self.edit_display_name.setAccessibleName("Profile display name")
        prof_row.addWidget(self.edit_display_name, 1)

        self.btn_save_display_name = QPushButton("Save Profile")
        self.btn_save_display_name.setObjectName("secondaryBtn")
        self.btn_save_display_name.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_save_display_name.clicked.connect(self._on_save_display_name_clicked)
        prof_row.addWidget(self.btn_save_display_name)
        s_lay.addLayout(prof_row)

        s_lay.addSpacing(6)

        # Quota Meters (calm Material 3 tonal bars)
        meter_grid = QVBoxLayout()
        meter_grid.setSpacing(10)

        # 1. Voice Typing Words
        w_box = QVBoxLayout()
        w_box.setSpacing(4)
        self.lbl_usage_words = QLabel("Voice Typing: 0 / 3,000 words this week")
        self.lbl_usage_words.setStyleSheet("font-size: 11.5px; font-weight: 500;")
        self.bar_words = QProgressBar()
        self.bar_words.setObjectName("settingsUsageBar")
        self.bar_words.setFixedHeight(4)
        self.bar_words.setTextVisible(False)
        w_box.addWidget(self.lbl_usage_words)
        w_box.addWidget(self.bar_words)
        meter_grid.addLayout(w_box)

        # 2. Meeting Audio Minutes
        m_box = QVBoxLayout()
        m_box.setSpacing(4)
        self.lbl_usage_minutes = QLabel("Meeting Audio: 0 / 180 mins this week")
        self.lbl_usage_minutes.setStyleSheet("font-size: 11.5px; font-weight: 500;")
        self.bar_minutes = QProgressBar()
        self.bar_minutes.setObjectName("settingsUsageBar")
        self.bar_minutes.setFixedHeight(4)
        self.bar_minutes.setTextVisible(False)
        m_box.addWidget(self.lbl_usage_minutes)
        m_box.addWidget(self.bar_minutes)
        meter_grid.addLayout(m_box)

        # 3. Meeting Count
        c_box = QVBoxLayout()
        c_box.setSpacing(4)
        self.lbl_usage_meetings = QLabel("Meetings Recorded: 0 / 5 sessions this week")
        self.lbl_usage_meetings.setStyleSheet("font-size: 11.5px; font-weight: 500;")
        self.bar_meetings = QProgressBar()
        self.bar_meetings.setObjectName("settingsUsageBar")
        self.bar_meetings.setFixedHeight(4)
        self.bar_meetings.setTextVisible(False)
        c_box.addWidget(self.lbl_usage_meetings)
        c_box.addWidget(self.bar_meetings)
        meter_grid.addLayout(c_box)

        # 4. Ask VOX Queries
        q_box = QVBoxLayout()
        q_box.setSpacing(4)
        self.lbl_usage_ask_vox = QLabel("Ask VOX Queries: 0 / 10 queries this week")
        self.lbl_usage_ask_vox.setStyleSheet("font-size: 11.5px; font-weight: 500;")
        self.bar_ask_vox = QProgressBar()
        self.bar_ask_vox.setObjectName("settingsUsageBar")
        self.bar_ask_vox.setFixedHeight(4)
        self.bar_ask_vox.setTextVisible(False)
        q_box.addWidget(self.lbl_usage_ask_vox)
        q_box.addWidget(self.bar_ask_vox)
        meter_grid.addLayout(q_box)

        s_lay.addLayout(meter_grid)

        s_lay.addSpacing(4)
        lbl_reset_note = QLabel("Quota resets every Monday at 00:00 UTC (05:30 IST). Audio, notes, and local files never leave your PC.")
        lbl_reset_note.setObjectName("settingsMuted")
        lbl_reset_note.setWordWrap(True)
        s_lay.addWidget(lbl_reset_note)

        # Action Buttons Row
        sub_btns = QHBoxLayout()
        sub_btns.setSpacing(8)

        self.btn_auth_action = QPushButton("Sign In with Google")
        self.btn_auth_action.setObjectName("secondaryBtn")
        self.btn_auth_action.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_auth_action.clicked.connect(self._on_login_clicked)
        sub_btns.addWidget(self.btn_auth_action)

        self.btn_switch_account = QPushButton("Switch Account")
        self.btn_switch_account.setObjectName("secondaryBtn")
        self.btn_switch_account.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_switch_account.clicked.connect(self._on_login_clicked)
        self.btn_switch_account.setVisible(False)
        sub_btns.addWidget(self.btn_switch_account)

        self.btn_manual_auth = QPushButton("Paste Sign-in URL...")
        self.btn_manual_auth.setObjectName("secondaryBtn")
        self.btn_manual_auth.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_manual_auth.setToolTip("Paste browser callback URL (e.g. localhost:3000/#access_token=...) if browser did not redirect automatically")
        self.btn_manual_auth.clicked.connect(self._on_manual_auth_clicked)
        sub_btns.addWidget(self.btn_manual_auth)

        self.btn_upgrade_pro = QPushButton("Upgrade to VOX Pro — ₹199/mo →")
        self.btn_upgrade_pro.setObjectName("dawnBtn")
        self.btn_upgrade_pro.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_upgrade_pro.clicked.connect(self._on_upgrade_pro_clicked)
        sub_btns.addWidget(self.btn_upgrade_pro)

        self.btn_sync_sub = QPushButton("Sync Plan")
        self.btn_sync_sub.setObjectName("secondaryBtn")
        self.btn_sync_sub.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_sync_sub.clicked.connect(self._on_sync_subscription_clicked)
        sub_btns.addWidget(self.btn_sync_sub)

        self.btn_manage_web = QPushButton(" Web Account Dashboard")
        self.btn_manage_web.setObjectName("secondaryBtn")
        self.btn_manage_web.setIconSize(QSize(13, 13))
        self.btn_manage_web.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_manage_web.clicked.connect(self._on_manage_web_clicked)
        sub_btns.addWidget(self.btn_manage_web)

        sub_btns.addStretch(1)
        s_lay.addLayout(sub_btns)
        lay.addWidget(card_sub)

        # 2. Calendar Integrations Card
        card_acct, a_lay = self._make_card()
        lbl_local = QLabel("Unified Calendar Integrations · Retrieve real meetings, detect conferencing links, and 1-click capture.")
        lbl_local.setWordWrap(True)
        lbl_local.setStyleSheet("font-size: 13px; font-weight: 600;")
        a_lay.addWidget(lbl_local)

        # 1. Microsoft 365 / Outlook
        ms_box = QHBoxLayout()
        self.lbl_ms_status = QLabel("Microsoft 365 / Outlook: Not connected")
        self.lbl_ms_status.setObjectName("settingsMuted")
        ms_box.addWidget(self.lbl_ms_status, 1)

        self.btn_connect_ms = QPushButton("Connect Outlook")
        self.btn_connect_ms.setObjectName("dawnBtn")
        self.btn_connect_ms.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_connect_ms.clicked.connect(lambda _=False: self._on_connect_calendar_clicked(0))
        ms_box.addWidget(self.btn_connect_ms)

        self.btn_disconnect_ms = QPushButton("Disconnect")
        self.btn_disconnect_ms.setObjectName("secondaryBtn")
        self.btn_disconnect_ms.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_disconnect_ms.clicked.connect(lambda: self._on_disconnect_provider("ms_graph"))
        ms_box.addWidget(self.btn_disconnect_ms)
        a_lay.addLayout(ms_box)

        # 2. Google Calendar
        g_box = QHBoxLayout()
        self.lbl_google_status = QLabel("Google Calendar: Not connected")
        self.lbl_google_status.setObjectName("settingsMuted")
        g_box.addWidget(self.lbl_google_status, 1)

        self.btn_connect_google = QPushButton("Connect Google")
        self.btn_connect_google.setObjectName("dawnBtn")
        self.btn_connect_google.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_connect_google.clicked.connect(lambda _=False: self._on_connect_calendar_clicked(1))
        g_box.addWidget(self.btn_connect_google)

        self.btn_disconnect_google = QPushButton("Disconnect")
        self.btn_disconnect_google.setObjectName("secondaryBtn")
        self.btn_disconnect_google.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_disconnect_google.clicked.connect(lambda: self._on_disconnect_provider("google"))
        g_box.addWidget(self.btn_disconnect_google)
        a_lay.addLayout(g_box)

        # 3. Zoom Meetings
        z_box = QHBoxLayout()
        self.lbl_zoom_status = QLabel("Zoom Meetings: Not connected")
        self.lbl_zoom_status.setObjectName("settingsMuted")
        z_box.addWidget(self.lbl_zoom_status, 1)

        self.btn_connect_zoom = QPushButton("Connect Zoom")
        self.btn_connect_zoom.setObjectName("dawnBtn")
        self.btn_connect_zoom.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_connect_zoom.clicked.connect(lambda _=False: self._on_connect_calendar_clicked(2))
        z_box.addWidget(self.btn_connect_zoom)

        self.btn_disconnect_zoom = QPushButton("Disconnect")
        self.btn_disconnect_zoom.setObjectName("secondaryBtn")
        self.btn_disconnect_zoom.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_disconnect_zoom.clicked.connect(lambda: self._on_disconnect_provider("zoom"))
        z_box.addWidget(self.btn_disconnect_zoom)
        a_lay.addLayout(z_box)

        # Global sync row
        cal_btns = QHBoxLayout()
        cal_btns.setSpacing(8)
        self.btn_sync_cal = QPushButton("Sync All Calendars Now")
        self.btn_sync_cal.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_sync_cal.clicked.connect(self._on_sync_calendar_clicked)
        cal_btns.addWidget(self.btn_sync_cal)

        self.btn_disconnect_cal = QPushButton("Disconnect All")
        self.btn_disconnect_cal.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_disconnect_cal.clicked.connect(self._on_disconnect_calendar_clicked)
        cal_btns.addWidget(self.btn_disconnect_cal)

        self.btn_open_calendar_hub = QPushButton("Manage Accounts && Calendars →")
        self.btn_open_calendar_hub.setObjectName("dawnBtn")
        self.btn_open_calendar_hub.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_open_calendar_hub.clicked.connect(self.open_calendar_requested.emit)
        cal_btns.addWidget(self.btn_open_calendar_hub)

        cal_btns.addStretch(1)
        a_lay.addLayout(cal_btns)

        # Compatibility alias
        self.lbl_cal_status = self.lbl_ms_status

        lay.addWidget(card_acct)
        lay.addStretch(1)
        return page

    def _on_controller_account_changed(self, *_args) -> None:
        try:
            self._update_account_ui()
        except RuntimeError:
            self._disconnect_controller_signals()

    def _disconnect_controller_signals(self) -> None:
        ctrl = getattr(self, "controller", None)
        if ctrl is None:
            return
        for sig_name, slot in (
            ("meeting_models_updated", self._refresh_meeting_model_rows),
            ("auth_state_changed", self._on_controller_account_changed),
            ("entitlement_changed", self._on_controller_account_changed),
            ("timezone_changed", self._on_controller_timezone_changed),
        ):
            sig = getattr(ctrl, sig_name, None)
            if sig is not None:
                try:
                    sig.disconnect(slot)
                except Exception:
                    pass

    def _update_account_ui(self) -> None:
        """Dynamically refresh account status, plan badge, and quota meters."""
        try:
            if not hasattr(self, "lbl_user_email") or not hasattr(self.controller, "get_account_status"):
                return
            status = self.controller.get_account_status()
            signed_in = bool(status.get("signed_in", False))
            raw_email = status.get("email")
            email = raw_email if isinstance(raw_email, str) else ""
            raw_name = status.get("name")
            name = raw_name if isinstance(raw_name, str) and raw_name else "Guest User"
            is_pro = bool(status.get("is_pro", False)) if signed_in else False
            usage = status.get("usage") or {}
            limits = status.get("limits") or {}

            if hasattr(self, "edit_display_name"):
                self.edit_display_name.setText(name if signed_in else "")
                self.edit_display_name.setPlaceholderText(
                    "Sign in with Google to customize display name" if not signed_in else "Your display name"
                )
            if hasattr(self, "btn_save_display_name"):
                self.btn_save_display_name.setEnabled(bool(signed_in))
            if hasattr(self, "btn_switch_account"):
                self.btn_switch_account.setVisible(bool(signed_in))

            if signed_in and email:
                self.lbl_user_email.setText(f"Signed in as: <b>{name}</b> ({email})")
                self.btn_auth_action.setText("Sign Out")
                if hasattr(self, "btn_manual_auth"):
                    self.btn_manual_auth.setVisible(False)
                try:
                    self.btn_auth_action.clicked.disconnect()
                except Exception:
                    pass
                self.btn_auth_action.clicked.connect(self._on_logout_clicked)
            else:
                self.lbl_user_email.setText("Signed in as: <b>Guest / Local Mode</b>")
                self.btn_auth_action.setText("Sign In with Google")
                if hasattr(self, "btn_manual_auth"):
                    self.btn_manual_auth.setVisible(True)
                try:
                    self.btn_auth_action.clicked.disconnect()
                except Exception:
                    pass
                self.btn_auth_action.clicked.connect(self._on_login_clicked)

            if is_pro:
                self.lbl_plan_badge.setText("VOX PRO (Active) · Unlimited")
                self.lbl_plan_badge.setStyleSheet(
                    "color: #059669; font-weight: 700; font-size: 11.5px; padding: 3px 10px; "
                    "border-radius: 10px; min-height: 20px; background: rgba(16, 185, 129, 0.14);"
                )
                self.btn_upgrade_pro.setVisible(False)
                self.lbl_usage_words.setText(f"Voice Typing: {int(usage.get('dictation_words') or 0):,} words this week (Unlimited)")
                self.bar_words.setMaximum(100)
                self.bar_words.setValue(100)
                self.lbl_usage_minutes.setText(f"Meeting Audio: {int(float(usage.get('meeting_duration_sec') or 0) / 60)} mins this week (Unlimited)")
                self.bar_minutes.setMaximum(100)
                self.bar_minutes.setValue(100)
                self.lbl_usage_meetings.setText(f"Meetings Recorded: {int(usage.get('meeting_count') or 0)} sessions this week (Unlimited)")
                self.bar_meetings.setMaximum(100)
                self.bar_meetings.setValue(100)
                self.lbl_usage_ask_vox.setText(f"Ask VOX Queries: {int(usage.get('ask_vox_count') or 0)} queries this week (Unlimited)")
                self.bar_ask_vox.setMaximum(100)
                self.bar_ask_vox.setValue(100)
            else:
                trial_active = bool(status.get("trial_active", False)) and signed_in
                days_rem = int(status.get("trial_days_remaining", 0) or 0)
                if not signed_in:
                    self.lbl_plan_badge.setText("GUEST · Sign in with Google for 10-Day AI Trial")
                    self.lbl_plan_badge.setStyleSheet(
                        "color: #64748b; font-weight: 700; font-size: 11.5px; padding: 3px 10px; "
                        "border-radius: 10px; min-height: 20px; background: rgba(100, 116, 139, 0.12);"
                    )
                elif trial_active:
                    self.lbl_plan_badge.setText(f"10-DAY FULL TRIAL ({days_rem} day{'s' if days_rem != 1 else ''} left)")
                    self.lbl_plan_badge.setStyleSheet(
                        "color: #059669; font-weight: 700; font-size: 11.5px; padding: 3px 10px; "
                        "border-radius: 10px; min-height: 20px; background: rgba(16, 185, 129, 0.14);"
                    )
                else:
                    self.lbl_plan_badge.setText("TRIAL ENDED · Typing & Recording Free Forever")
                    self.lbl_plan_badge.setStyleSheet(
                        "color: #d97706; font-weight: 700; font-size: 11.5px; padding: 3px 10px; "
                        "border-radius: 10px; min-height: 20px; background: rgba(245, 158, 11, 0.14);"
                    )
                self.btn_upgrade_pro.setVisible(True)

                w_used = int(usage.get("dictation_words") or 0)
                self.lbl_usage_words.setText(f"Voice Typing: {w_used:,} words this week (Unlimited Forever)")
                self.bar_words.setMaximum(100)
                self.bar_words.setValue(100)

                m_sec = float(usage.get("meeting_duration_sec") or 0.0)
                m_min = int(m_sec / 60)
                self.lbl_usage_minutes.setText(f"Meeting Audio: {m_min} mins this week (Unlimited Forever)")
                self.bar_minutes.setMaximum(100)
                self.bar_minutes.setValue(100)

                c_used = int(usage.get("meeting_count") or 0)
                self.lbl_usage_meetings.setText(f"Meetings Recorded: {c_used} sessions this week (Unlimited Transcription)")
                self.bar_meetings.setMaximum(100)
                self.bar_meetings.setValue(100)

                q_used = int(usage.get("ask_vox_count") or 0)
                if not signed_in:
                    self.lbl_usage_ask_vox.setText("AI Summaries & Ask VOX: Sign in with Google for 10-Day Free Trial")
                    self.bar_ask_vox.setMaximum(100)
                    self.bar_ask_vox.setValue(0)
                elif trial_active:
                    self.lbl_usage_ask_vox.setText(f"AI Summaries & Ask VOX: {q_used} queries (Active in 10-Day Trial)")
                    self.bar_ask_vox.setMaximum(10)
                    self.bar_ask_vox.setValue(max(1, min(10, days_rem)))
                else:
                    self.lbl_usage_ask_vox.setText("AI Summaries & Ask VOX: Locked (Upgrade to VOX Pro)")
                    self.bar_ask_vox.setMaximum(100)
                    self.bar_ask_vox.setValue(0)
        except RuntimeError:
            self._disconnect_controller_signals()
            return

    _update_subscription_display = _update_account_ui

    def _on_save_display_name_clicked(self) -> None:
        if not hasattr(self, "edit_display_name"):
            return
        new_name = self.edit_display_name.text().strip()
        if not new_name:
            self.status_toast.emit("Profile", "Display name cannot be empty.")
            return
        broker = getattr(self.controller, "desktop_auth_broker", None) or getattr(self.controller, "auth_broker", None)
        if broker is not None:
            user = getattr(broker, "_current_user", None)
            if user is None and hasattr(broker, "get_current_user"):
                user = broker.get_current_user()
            if user is not None:
                user.display_name = new_name
                if hasattr(broker, "_save_session"):
                    broker._save_session(user)
        if hasattr(self.controller, "auth_state_changed") and hasattr(self.controller, "get_account_status"):
            self.controller.auth_state_changed.emit(self.controller.get_account_status())
        self._update_account_ui()
        self.status_toast.emit("Profile Saved", f"Display name updated to '{new_name}'.")

    def _on_manage_web_clicked(self) -> None:
        import webbrowser
        webbrowser.open("https://vox-voice-assistant.vercel.app/account")
        self.status_toast.emit("Account Dashboard", "Opening Web Account Dashboard in your browser...")

    def _on_login_clicked(self) -> None:
        self.status_toast.emit("Signing In", "Opening browser for Google Authentication...")
        if hasattr(self.controller, "login_with_google"):
            self.controller.login_with_google(callback=lambda ok, msg: self.status_toast.emit("Sign In", msg))

    def _on_manual_auth_clicked(self) -> None:
        from PyQt6.QtWidgets import QInputDialog, QLineEdit
        url, ok = QInputDialog.getText(
            self,
            "Complete Sign-In",
            "Paste the authorization redirect URL or access token from your browser:\n(e.g. http://localhost:3000/#access_token=...)",
            QLineEdit.EchoMode.Normal,
            "",
        )
        if ok and url.strip():
            if hasattr(self.controller, "complete_login_from_url"):
                success, msg = self.controller.complete_login_from_url(url.strip())
                self.status_toast.emit("Sign In", msg)
                if success:
                    self._update_subscription_display()
            else:
                self.status_toast.emit("Sign In", "Manual login helper unavailable.")

    def _on_logout_clicked(self) -> None:
        if hasattr(self.controller, "logout_user"):
            self.controller.logout_user()
            self.status_toast.emit("Signed Out", "Reverted to Free tier successfully.")

    def _on_upgrade_pro_clicked(self) -> None:
        try:
            from voxlocal.ui.pro_upgrade_dialog import VoxProUpgradeDialog
            theme = getattr(self.controller, "config", None) and getattr(self.controller.config, "theme", "light") or "light"
            dlg = VoxProUpgradeDialog(
                self.controller,
                reason="Upgrade to VOX Pro to unlock unlimited dictation, unlimited meetings, and cognitive AI memory.",
                theme=theme,
                parent=self,
            )
            dlg.exec()
        except Exception:
            import webbrowser
            webbrowser.open("https://vox-voice-assistant.vercel.app/pricing")

    def _on_sync_subscription_clicked(self) -> None:
        if hasattr(self.controller, "sync_entitlements_with_cloud"):
            self.controller.sync_entitlements_with_cloud()
            self.status_toast.emit("Synchronizing", "Refreshing entitlement token and usage with cloud...")

    def _build_privacy_page(self) -> QWidget:
        page, lay = self._page_shell("Data and Privacy", "Manage local data retention, full backups, and selective data removal.")

        card_ret, ret_lay = self._make_card()
        self.combo_retention = self._make_combo(min_width=180, max_width=240)
        self.combo_retention.setAccessibleName("Data auto-retention window")
        self.combo_retention.setAccessibleDescription("Automatically prune old records past the selected window")
        for lbl, days in (("Keep Forever", 0), ("7 Days", 7), ("30 Days", 30), ("90 Days", 90)):
            self.combo_retention.addItem(lbl, days)
        self.combo_retention.currentIndexChanged.connect(self._on_retention_changed)
        self._add_control_row(ret_lay, "Auto-Retention Window", "Automatically prune old records past the selected window.", self.combo_retention)

        btn_export = QPushButton("Export All VOX Data (.json)")
        btn_export.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_export.setAccessibleName("Export all VOX data")
        btn_export.setAccessibleDescription("Export dictations, dictionary, snippets, scratchpad, and meeting metadata")
        btn_export.clicked.connect(self._on_export_all_data)
        self._add_control_row(ret_lay, "Full Local Backup", "Export dictations, dictionary, snippets, scratchpad, and meeting metadata.", btn_export)
        lay.addWidget(card_ret)

        card_wipe, w_lay = self._make_card()
        lbl_w = QLabel("Selective Data Deletion")
        lbl_w.setStyleSheet("font-size: 13.5px; font-weight: 600;")
        w_lay.addWidget(lbl_w)

        self._wipe_checks: Dict[str, QCheckBox] = {}
        for key, lbl_txt in (
            ("dictation", "Dictation History"),
            ("vocabulary", "Custom Dictionary Words"),
            ("snippets", "Voice Snippets"),
            ("notes", "Scratchpad Notes && Version History"),
            ("meetings", "Recorded Meetings, Transcripts && Audio/Video Files"),
        ):
            cb = QCheckBox(lbl_txt)
            cb.setCursor(Qt.CursorShape.PointingHandCursor)
            clean_acc = lbl_txt.replace("&&", "&")
            cb.setAccessibleName(f"Select {clean_acc} for deletion")
            cb.setAccessibleDescription(f"Include {clean_acc} in permanent deletion")
            self._wipe_checks[key] = cb
            w_lay.addWidget(cb)

        wipe_row = QHBoxLayout()
        btn_wipe = QPushButton("Delete Selected Data")
        btn_wipe.setObjectName("dangerBtn")
        btn_wipe.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_wipe.setAccessibleName("Delete selected data")
        btn_wipe.setAccessibleDescription("Permanently erase selected data categories from local storage")
        btn_wipe.clicked.connect(self._on_selective_wipe)
        wipe_row.addWidget(btn_wipe)
        wipe_row.addStretch(1)
        w_lay.addLayout(wipe_row)
        lay.addWidget(card_wipe)
        lay.addStretch(1)
        return page

    # ------------------------------------------------------------------
    # State hydration & Handlers
    # ------------------------------------------------------------------
    def _apply_mic_devices(self, mics: List[Any]) -> None:
        if not hasattr(self, "combo_mic"):
            return
        self.combo_mic.blockSignals(True)
        self.combo_mic.clear()
        self.combo_mic.addItem("System Default Microphone", None)
        for dev in mics or []:
            tag = " (Default)" if getattr(dev, "is_default", False) else ""
            self.combo_mic.addItem(f"{dev.name}{tag}", (dev.index, dev.name))

        cfg = self.controller.config
        idx_target = getattr(cfg, "mic_device_index", None)
        name_target = getattr(cfg, "mic_device_name", "") or ""
        matched = 0
        for i in range(1, self.combo_mic.count()):
            data = self.combo_mic.itemData(i)
            if isinstance(data, tuple) and (data[0] == idx_target or (name_target and name_target in data[1])):
                matched = i
                break
        self.combo_mic.setCurrentIndex(matched)
        self.combo_mic.blockSignals(False)

    def _populate_mics(self) -> None:
        now = time.monotonic()
        cached = SettingsWorkspaceWidget._cached_mics
        if cached is not None and (now - SettingsWorkspaceWidget._cached_mics_ts) < 30.0:
            self._apply_mic_devices(cached)
            return

        # Populate immediately without blocking UI thread, then enumerate PortAudio asynchronously
        if self.combo_mic.count() == 0:
            self.combo_mic.blockSignals(True)
            self.combo_mic.addItem("System Default Microphone", None)
            cfg = self.controller.config
            saved_name = str(getattr(cfg, "mic_device_name", "") or "").strip()
            saved_idx = getattr(cfg, "mic_device_index", None)
            if saved_name and saved_idx is not None:
                self.combo_mic.addItem(saved_name, (saved_idx, saved_name))
                self.combo_mic.setCurrentIndex(1)
            self.combo_mic.blockSignals(False)

        def _worker() -> None:
            if getattr(self.controller, "_shutting_down", False):
                return
            try:
                from voxlocal.audio.devices import AudioDeviceManager
                mics, _ = AudioDeviceManager.list_devices()
                SettingsWorkspaceWidget._cached_mics = list(mics or [])
                SettingsWorkspaceWidget._cached_mics_ts = time.monotonic()
                if not getattr(self.controller, "_shutting_down", False):
                    self._mics_loaded.emit(list(mics or []))
            except Exception as exc:
                logger.debug("Async mic listing fallback: %s", exc)

        tm = getattr(self.controller, "task_manager", None)
        if tm is not None:
            tm.submit("enumerate_mics", _worker, description="Enumerate audio input devices", dedupe_key="enumerate_mics", lane="io")
        else:
            threading.Thread(target=_worker, name="SettingsEnumerateMics", daemon=True).start()

    def load_from_config(self) -> None:
        """Populate every widget cleanly from controller.config."""
        cfg = self.controller.config
        for field_name, btn in self._hotkey_buttons.items():
            val = str(getattr(cfg, field_name, "") or "").strip()
            btn.setText(val.upper().replace("+", " + ") if val else "Not Set")

        for sw, attr, default in (
            (self.sw_hands_free_dt, "hands_free_double_tap", True),
            (self.sw_notetaker_tt, "notetaker_triple_tap", False),
            (self.sw_hinglish, "hinglish_enabled", True),
            (self.sw_show_flow, "show_floating_icon", True),
            (self.sw_hide_screenshare, "hide_in_screen_share", False),
            (self.sw_launch_login, "launch_at_login", True),
            (self.sw_reduced_motion, "reduced_motion", False),
            (self.sw_sounds, "sound_effects", True),
            (self.sw_mute_sys, "mute_audio_while_dictating", False),
            (self.sw_smart_fmt, "smart_formatting", True),
            (self.sw_auto_dict, "auto_add_dictionary", True),
            (self.sw_ctx, "context_awareness", True),
            (self.sw_email_sig, "email_auto_signature", False),
            (self.sw_prompt_call, "prompt_on_call", True),
            (self.sw_nt_auto_end, "notetaker_auto_end", True),
            (self.sw_nt_auto_open, "notetaker_auto_open_summary", True),
            (self.sw_nt_speakers, "notetaker_auto_detect_speakers", True),
            (self.sw_speaker_auto_id, "speaker_auto_identify_enabled", True),
            (self.sw_voiceprint_rec, "voiceprint_recognition_enabled", True),
            (self.sw_live_participants, "live_participant_capture_enabled", True),
            (self.sw_echo_bleed, "meeting_echo_bleed_suppression", True),
            (self.sw_glossary_norm, "meeting_glossary_correction", True),
            (self.sw_vibe_vars, "vibe_coding_variable_recognition", True),
            (self.sw_vibe_files, "vibe_coding_file_tagging", True),
        ):
            sw.blockSignals(True)
            sw.setChecked(bool(getattr(cfg, attr, default)))
            sw.blockSignals(False)

        if hasattr(self, "sw_auto_start_call"):
            from voxlocal.core.config import is_auto_start_calls_enabled
            self.sw_auto_start_call.blockSignals(True)
            self.sw_auto_start_call.setChecked(is_auto_start_calls_enabled(cfg))
            self.sw_auto_start_call.blockSignals(False)
        set_reduced_motion_preference(True if bool(getattr(cfg, "reduced_motion", False)) else None)

        self._populate_mics()
        gain_val = int(round(float(getattr(cfg, "mic_gain", 1.0) or 1.0) * 100))
        self.slider_mic_gain.blockSignals(True)
        self.slider_mic_gain.setValue(max(50, min(250, gain_val)))
        self.lbl_mic_gain.setText(f"{self.slider_mic_gain.value() / 100.0:.2f}x")
        self.slider_mic_gain.blockSignals(False)

        self._set_combo_by_data(self.combo_dict_mode, getattr(cfg, "dictation_mode", "push_to_talk"))
        self._set_combo_by_data(self.combo_lang, getattr(cfg, "language", "en+hi"))
        self._set_combo_by_data(self.combo_model, getattr(cfg, "whisper_model", "large-v3-turbo"))
        self._set_combo_by_data(self.combo_compute, getattr(cfg, "compute_type", "default") or "default")
        self._set_combo_by_data(self.combo_profile, getattr(cfg, "transcribe_profile", "balanced"))
        self._set_combo_by_data(self.combo_theme, getattr(cfg, "theme", "light"))
        self._set_combo_by_data(self.combo_edge, getattr(cfg, "flow_bar_edge", "bottom"))
        self._set_combo_by_data(self.combo_rec_mode, getattr(cfg, "meeting_recording_mode", "audio_video"))
        self._set_combo_by_data(self.combo_llm_device, str(getattr(cfg, "llm_device", "auto") or "auto").lower())
        if hasattr(self, "combo_llm_tier"):
            self._set_combo_by_data(self.combo_llm_tier, str(getattr(cfg, "llm_model_tier", "auto") or "auto").lower())
        self._set_combo_by_data(self.combo_drawer_start, getattr(cfg, "notetaker_notepad_on_start", "open"))
        self._set_combo_by_data(self.combo_lead_min, int(getattr(cfg, "calendar_reminder_lead_min", 1)))
        self._set_combo_by_data(self.combo_retention, int(getattr(cfg, "retention_days", 0)))

        self.txt_email_sig.setText(str(getattr(cfg, "email_signature_text", "") or ""))
        self.spin_fps.blockSignals(True)
        self.spin_fps.setValue(int(getattr(cfg, "screen_fps", 15)))
        self.spin_fps.blockSignals(False)
        self.spin_max_len.blockSignals(True)
        self.spin_max_len.setValue(int(getattr(cfg, "notetaker_max_length_min", 120)))
        self.spin_max_len.blockSignals(False)
        self._sync_timezone_controls()
        self._refresh_calendar_status()
        self._refresh_meeting_model_rows()
        self._refresh_voiceprint_count()

    def _refresh_voiceprint_count(self) -> None:
        if not hasattr(self, "btn_manage_voiceprints"):
            return
        try:
            vps = (
                self.controller.get_speaker_voiceprints()
                if hasattr(self.controller, "get_speaker_voiceprints")
                else (
                    self.controller.db.list_speaker_voiceprints(limit=200)
                    if hasattr(getattr(self.controller, "db", None), "list_speaker_voiceprints")
                    else []
                )
            )
            self.btn_manage_voiceprints.setText(f"Manage Voiceprints ({len(vps or [])})")
        except Exception:
            self.btn_manage_voiceprints.setText("Manage Voiceprints")

    def _build_voiceprints_dialog(self) -> QDialog:
        from voxlocal.ui.theme import get_dialog_qss, get_theme_palette

        t = get_theme_tokens(self._theme)
        is_dark = self._theme == "dark"
        dlg = QDialog(self if isinstance(self, QWidget) else None)
        dlg.setWindowTitle("Saved Speaker Voiceprints (100% Local)")
        dlg.setMinimumWidth(480)
        dlg.setMaximumWidth(560)
        dlg.setPalette(get_theme_palette(self._theme))
        dlg.setStyleSheet(get_dialog_qss(self._theme))
        root = QVBoxLayout(dlg)
        root.setContentsMargins(24, 20, 24, 20)
        root.setSpacing(14)

        lbl_h = QLabel("Saved Speaker Voiceprints")
        lbl_h.setStyleSheet(f"font-size: 16px; font-weight: 600; color: {t['text_primary']};")
        root.addWidget(lbl_h)

        lbl_sub = QLabel(
            "Voice signatures are mathematical 256-number vectors stored strictly on this PC. "
            "No voice data is ever uploaded. Delete any person below at any time."
        )
        lbl_sub.setWordWrap(True)
        lbl_sub.setStyleSheet(f"font-size: 12.5px; color: {t['text_secondary']};")
        root.addWidget(lbl_sub)

        scroll = QScrollArea(dlg)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setMaximumHeight(320)
        scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        scroll.viewport().setStyleSheet("background: transparent;")
        container = QWidget()
        container.setStyleSheet("background: transparent;")
        list_lay = QVBoxLayout(container)
        list_lay.setContentsMargins(0, 2, 4, 2)
        list_lay.setSpacing(8)
        scroll.setWidget(container)
        root.addWidget(scroll)

        btn_clear_all = QPushButton("Clear All Voiceprints", dlg)
        btn_clear_all.setCursor(Qt.CursorShape.PointingHandCursor)

        def _populate() -> None:
            while list_lay.count():
                it = list_lay.takeAt(0)
                w = it.widget()
                if w is not None:
                    w.deleteLater()
            vps = (
                self.controller.get_speaker_voiceprints()
                if hasattr(self.controller, "get_speaker_voiceprints")
                else (
                    self.controller.db.list_speaker_voiceprints(limit=200)
                    if hasattr(getattr(self.controller, "db", None), "list_speaker_voiceprints")
                    else []
                )
            ) or []
            btn_clear_all.setEnabled(bool(vps))
            self._refresh_voiceprint_count()

            if not vps:
                empty_lbl = QLabel(
                    "No speaker voiceprints saved yet.\n"
                    "VOX learns voices automatically after confirmed 1:1 calls or when you rename a speaker."
                )
                empty_lbl.setWordWrap(True)
                empty_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
                empty_lbl.setStyleSheet(
                    f"font-size: 12.5px; color: {t['text_muted']}; padding: 28px 16px;"
                )
                list_lay.addWidget(empty_lbl)
                list_lay.addStretch(1)
                return

            card_bg = t["surface_container"]
            card_border = t["outline_variant"]
            for vp in vps:
                vp_id = int(vp.get("id") or 0)
                dname = str(vp.get("display_name") or "Unknown")
                scnt = int(vp.get("sample_count") or 1)
                ssec = float(vp.get("total_speech_sec") or 0.0)
                src = str(vp.get("source") or "auto")
                mins, secs = divmod(int(round(ssec)), 60)
                dur_txt = f"{mins}m {secs:02d}s" if mins else f"{secs}s"
                src_txt = "Confirmed" if src == "user_confirmed" else "Auto-learned"

                row_card = QFrame(container)
                row_card.setObjectName("voiceprintRowCard")
                row_card.setStyleSheet(
                    f"QFrame#voiceprintRowCard {{ background: {card_bg}; border: 1px solid {card_border}; border-radius: 12px; }}"
                )
                rl = QHBoxLayout(row_card)
                rl.setContentsMargins(14, 10, 12, 10)
                rl.setSpacing(10)

                info_col = QVBoxLayout()
                info_col.setSpacing(2)
                l_name = QLabel(dname)
                l_name.setStyleSheet(
                    f"font-size: 13px; font-weight: 600; color: {t['text_primary']}; border: none; background: transparent;"
                )
                l_meta = QLabel(f"{scnt} meeting{'s' if scnt != 1 else ''} · {dur_txt} speech · {src_txt}")
                l_meta.setStyleSheet(
                    f"font-size: 11.5px; color: {t['text_muted']}; border: none; background: transparent;"
                )
                info_col.addWidget(l_name)
                info_col.addWidget(l_meta)
                rl.addLayout(info_col, 1)

                btn_del = QPushButton("Delete", row_card)
                btn_del.setCursor(Qt.CursorShape.PointingHandCursor)
                err_fg = "#F28B82" if is_dark else "#C5221F"
                err_bg = "rgba(242, 139, 130, 0.14)" if is_dark else "#FCE8E6"
                btn_del.setStyleSheet(
                    f"QPushButton {{ font-size: 11.5px; font-weight: 600; color: {err_fg}; background: {err_bg}; "
                    f"border: none; border-radius: 12px; padding: 5px 12px; }}"
                )

                def _on_del(_checked: bool = False, target_id: int = vp_id) -> None:
                    if hasattr(self.controller, "delete_speaker_voiceprint"):
                        self.controller.delete_speaker_voiceprint(target_id)
                    elif hasattr(getattr(self.controller, "db", None), "delete_speaker_voiceprint"):
                        self.controller.db.delete_speaker_voiceprint(target_id)
                    _populate()

                btn_del.clicked.connect(_on_del)
                rl.addWidget(btn_del)
                list_lay.addWidget(row_card)
            list_lay.addStretch(1)

        def _on_clear_all() -> None:
            ans = QMessageBox.question(
                dlg,
                "Clear All Voiceprints",
                "Permanently delete all locally saved speaker voiceprints? Existing meeting transcripts will not be modified.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans == QMessageBox.StandardButton.Yes:
                if hasattr(self.controller, "clear_speaker_voiceprints"):
                    self.controller.clear_speaker_voiceprints()
                elif hasattr(getattr(self.controller, "db", None), "clear_all_speaker_voiceprints"):
                    self.controller.db.clear_all_speaker_voiceprints()
                _populate()

        btn_clear_all.clicked.connect(_on_clear_all)
        _populate()

        foot = QHBoxLayout()
        foot.addWidget(btn_clear_all)
        foot.addStretch(1)
        btn_close = QPushButton("Done", dlg)
        btn_close.setObjectName("voiceprintDoneBtn")
        btn_close.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_close.setDefault(True)
        btn_close.setStyleSheet(
            f"QPushButton#voiceprintDoneBtn {{ background: {t['primary_btn_bg']}; color: {t['primary_btn_text']}; font-weight: 600; "
            f"border: none; border-radius: 16px; padding: 8px 22px; min-height: 18px; }}"
            f"QPushButton#voiceprintDoneBtn:hover {{ background: {t['primary_btn_hover']}; }}"
        )
        btn_close.clicked.connect(dlg.accept)
        foot.addWidget(btn_close)
        root.addLayout(foot)
        return dlg

    def _open_voiceprints_dialog(self) -> None:
        dlg = self._build_voiceprints_dialog()
        dlg.exec()
        self._refresh_voiceprint_count()

    def _refresh_meeting_model_rows(self) -> None:
        if not hasattr(self, "_meeting_model_rows"):
            return
        try:
            statuses: Dict[str, Any] = {}
            try:
                if hasattr(self.controller, "get_meeting_models_status"):
                    statuses = dict(self.controller.get_meeting_models_status() or {})
                else:
                    from voxlocal.engine.meeting_model_manager import MeetingModelManager
                    models_dir = getattr(getattr(self.controller, "config", None), "models_dir", None)
                    statuses = MeetingModelManager(models_dir).get_all_statuses()
            except Exception:
                statuses = {}

            t = get_theme_tokens(self._theme)
            for m_key, (lbl_st, btn_dl, btn_verify) in self._meeting_model_rows.items():
                info = dict(statuses.get(m_key) or {})
                is_ok = bool(info.get("installed", False))
                is_opt = bool(info.get("optional", False))
                sz_mb = float(info.get("size_mb") or 0.0)
                exp_mb = float(info.get("expected_size_mb") or 0.0)
                pbar = getattr(self, "_meeting_model_progress_bars", {}).get(m_key)
                if pbar is not None and not pbar.isVisible():
                    pbar.setValue(0)
                if is_ok:
                    sz_str = f"{sz_mb / 1024.0:.2f} GB" if sz_mb >= 1024 else f"{sz_mb:.0f} MB"
                    lbl_st.setText(f"Installed ({sz_str})" if sz_mb > 0 else "Installed")
                    lbl_st.setStyleSheet(f"font-size: 11px; font-weight: 600; color: {t['status_success_text']};")
                    btn_dl.setText("Re-download")
                    btn_dl.setStyleSheet("")
                    btn_dl.setEnabled(True)
                    btn_verify.setVisible(True)
                    btn_verify.setEnabled(True)
                else:
                    if is_opt and m_key == "meeting_llm_enterprise" and getattr(self, "_host_supports_9b", False):
                        lbl_st.setText("Not installed · Recommended")
                        lbl_st.setStyleSheet(f"font-size: 11px; font-weight: 600; color: {t['status_info_text']};")
                    else:
                        lbl_st.setText("Not installed · Optional" if is_opt else "Missing")
                        lbl_st.setStyleSheet(f"font-size: 11px; font-weight: 600; color: {t['text_muted']};")
                    dl_sz = f" ({exp_mb / 1024.0:.1f} GB)" if exp_mb >= 1024 else ""
                    btn_dl.setText(f"Download{dl_sz}")
                    btn_dl.setStyleSheet(
                        f"QPushButton {{ background-color: {t['primary_btn_bg']}; color: {t['primary_btn_text']}; "
                        f"font-weight: 600; border: 1px solid {t['primary_btn_bg']}; border-radius: 9px; padding: 5px 12px; }}"
                        f"QPushButton:hover {{ background-color: {t['primary_btn_hover']}; border-color: {t['primary_btn_hover']}; }}"
                    )
                    btn_dl.setEnabled(True)
                    # Hide Verify until downloaded so users never see an unexplained disabled button
                    btn_verify.setVisible(False)
                    btn_verify.setEnabled(False)
        except RuntimeError:
            self._disconnect_controller_signals()
            return

    def _on_llm_tier_changed(self) -> None:
        if not hasattr(self, "combo_llm_tier"):
            return
        tier = str(self.combo_llm_tier.currentData() or "auto").strip().lower()
        if hasattr(self.controller, "set_llm_model_tier"):
            note = self.controller.set_llm_model_tier(tier)
        else:
            self._save_cfg("llm_model_tier", tier)
            note = tier
        self.status_toast.emit("Intelligence Model Tier Updated", str(note))

    def _verify_meeting_model(self, model_key: str) -> None:
        ok, msg = (False, "Unavailable")
        try:
            if hasattr(self.controller, "verify_meeting_model"):
                ok, msg = self.controller.verify_meeting_model(model_key)
            else:
                from voxlocal.engine.meeting_model_manager import MeetingModelManager
                models_dir = getattr(getattr(self.controller, "config", None), "models_dir", None)
                ok, msg = MeetingModelManager(models_dir).verify_artifact(model_key)
        except Exception as exc:
            ok, msg = False, str(exc)
        self._refresh_meeting_model_rows()
        self.status_toast.emit("Model Verification" if ok else "Model Missing / Corrupt", msg)

    def _start_meeting_model_download(self, model_key: str) -> None:
        if not hasattr(self, "_meeting_model_rows") or model_key not in self._meeting_model_rows:
            return
        lbl_st, btn_dl, btn_verify = self._meeting_model_rows[model_key]
        is_redownload = btn_dl.text().strip().lower().startswith("re-")
        btn_dl.setEnabled(False)
        btn_dl.setText("Downloading...")
        btn_verify.setEnabled(False)
        lbl_st.setText("Starting download...")
        pbar = getattr(self, "_meeting_model_progress_bars", {}).get(model_key)
        if pbar is not None:
            pbar.setValue(2)
            pbar.setVisible(True)

        def _on_prog(pct: int, msg: str) -> None:
            self._model_download_progress.emit(model_key, int(pct), str(msg or ""))

        def _worker() -> None:
            try:
                if hasattr(self.controller, "download_meeting_model"):
                    try:
                        ok, msg = self.controller.download_meeting_model(
                            model_key,
                            progress_callback=_on_prog,
                            force=is_redownload,
                        )
                    except TypeError:
                        ok, msg = self.controller.download_meeting_model(model_key, progress_callback=_on_prog)
                else:
                    from voxlocal.engine.meeting_model_manager import MeetingModelManager
                    models_dir = getattr(getattr(self.controller, "config", None), "models_dir", None)
                    ok, msg = MeetingModelManager(models_dir).download_artifact(
                        model_key,
                        progress_callback=_on_prog,
                        force=is_redownload,
                    )
            except Exception as exc:
                ok, msg = False, str(exc)
            self._model_download_finished.emit(model_key, ok, msg)

        threading.Thread(target=_worker, name=f"DownloadMeetingModel-{model_key}", daemon=True).start()

    def _on_model_download_progress(self, model_key: str, pct: int, msg: str) -> None:
        if hasattr(self, "_meeting_model_rows") and model_key in self._meeting_model_rows:
            lbl_st, btn_dl, _ = self._meeting_model_rows[model_key]
            lbl_st.setText(msg or f"Downloading ({pct}%)...")
            btn_dl.setText(f"{max(1, min(99, int(pct)))}%")
        pbar = getattr(self, "_meeting_model_progress_bars", {}).get(model_key)
        if pbar is not None:
            pbar.setVisible(True)
            pbar.setValue(max(0, min(100, int(pct))))

    def _on_model_download_finished(self, model_key: str, ok: bool, msg: str) -> None:
        pbar = getattr(self, "_meeting_model_progress_bars", {}).get(model_key)
        if pbar is not None:
            pbar.setVisible(False)
            pbar.setValue(0)
        self._refresh_meeting_model_rows()
        if ok:
            if model_key == "meeting_llm_enterprise":
                self.status_toast.emit(
                    "Pro AI Brain Ready",
                    "Qwen3.5-9B is installed & verified. Ask VOX will now use your smartest local AI brain!",
                )
            else:
                self.status_toast.emit("Meeting AI Model Ready", msg)
        else:
            if hasattr(self, "_meeting_model_rows") and model_key in self._meeting_model_rows:
                lbl_st, btn_dl, _ = self._meeting_model_rows[model_key]
                lbl_st.setText("Download failed — Retry")
                btn_dl.setEnabled(True)
            self.status_toast.emit("Meeting AI Model Setup", msg)

    def _start_rebuild_knowledge_index(self) -> None:
        if hasattr(self, "btn_rebuild_knowledge"):
            self.btn_rebuild_knowledge.setEnabled(False)
            self.btn_rebuild_knowledge.setText("Refreshing...")
        self.status_toast.emit("Search Memory", "Refreshing local search memory across all saved meetings...")

        def _worker() -> None:
            try:
                if hasattr(self.controller, "rebuild_knowledge_index"):
                    stats = self.controller.rebuild_knowledge_index()
                    msg = f"Refreshed search memory for {stats.get('meetings_indexed', 0)} meetings ({stats.get('chunks_indexed', 0)} indexed passages)."
                    self._rebuild_index_finished.emit(True, msg)
                else:
                    self._rebuild_index_finished.emit(False, "Search memory indexer not attached.")
            except Exception as exc:
                self._rebuild_index_finished.emit(False, str(exc))

        threading.Thread(target=_worker, name="SettingsRebuildKnowledge", daemon=True).start()

    def _on_rebuild_index_finished(self, ok: bool, msg: str) -> None:
        if hasattr(self, "btn_rebuild_knowledge"):
            self.btn_rebuild_knowledge.setEnabled(True)
            self.btn_rebuild_knowledge.setText("Refresh Search Memory")
        self.status_toast.emit("Search Memory Ready" if ok else "Search Memory Error", msg)

    @staticmethod
    def _set_combo_by_data(combo: QComboBox, target: Any) -> None:
        combo.blockSignals(True)
        for i in range(combo.count()):
            if combo.itemData(i) == target:
                combo.setCurrentIndex(i)
                break
        combo.blockSignals(False)

    def _save_cfg(self, field: str, value: Any, apply_hotkeys: bool = False) -> None:
        setattr(self.controller.config, field, value)
        self.controller.config.save()
        if apply_hotkeys and hasattr(self.controller, "apply_hotkey_config"):
            try:
                self.controller.apply_hotkey_config()
            except Exception as exc:
                logger.warning("Failed re-applying hotkeys: %s", exc)
        if field == "hide_in_screen_share":
            pill = getattr(self.controller, "floating_pill", None)
            if pill is not None and hasattr(pill, "set_screen_share_hidden"):
                pill.set_screen_share_hidden(bool(value))

    def _on_reduced_motion_toggled(self, enabled: bool) -> None:
        self._save_cfg("reduced_motion", bool(enabled))
        set_reduced_motion_preference(True if enabled else None)

    def _edit_hotkey(self, field_name: str, title: str) -> None:
        current = str(getattr(self.controller.config, field_name, "") or "")
        dlg = ShortcutCaptureDialog(self, current_shortcut=current, title=f"Set {title}", theme=self._theme)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            val = dlg.get_shortcut()
            self._save_cfg(field_name, val, apply_hotkeys=True)
            btn = self._hotkey_buttons.get(field_name)
            if btn is not None:
                btn.setText(val.upper().replace("+", " + ") if val else "Not Set")
            self.status_toast.emit("Shortcut Updated", f"{title} bound to {val.upper()}")

    def _on_mic_selected(self) -> None:
        data = self.combo_mic.currentData()
        if isinstance(data, tuple):
            self.controller.config.mic_device_index = int(data[0])
            self.controller.config.mic_device_name = str(data[1])
        else:
            self.controller.config.mic_device_index = None
            self.controller.config.mic_device_name = ""
        self.controller.config.save()
        if hasattr(self, "_mic_probe") and self._mic_probe is not None and getattr(self, "btn_test_mic", None) and self.btn_test_mic.isChecked():
            self._start_mic_probe(self.controller.config.mic_device_index, self.controller.config.mic_device_name)

    def _on_dict_mode_changed(self) -> None:
        val = str(self.combo_dict_mode.currentData() or "push_to_talk")
        self._save_cfg("dictation_mode", val, apply_hotkeys=True)

    def _on_prompt_call_toggled(self, checked: bool) -> None:
        self.controller.config.prompt_on_call = bool(checked)
        if checked:
            # Explicit consent mode disables silent auto-start
            self.controller.config.auto_record_calls = False
            if hasattr(self, "sw_auto_start_call"):
                self.sw_auto_start_call.blockSignals(True)
                self.sw_auto_start_call.setChecked(False)
                self.sw_auto_start_call.blockSignals(False)
        else:
            # If detection card prompt is turned off without auto-start checked, keep both off
            auto_checked = bool(getattr(self, "sw_auto_start_call", None) and self.sw_auto_start_call.isChecked())
            self.controller.config.auto_record_calls = auto_checked
        self.controller.config.save()

    def _on_auto_start_call_toggled(self, checked: bool) -> None:
        if checked:
            self.controller.config.auto_record_calls = True
            self.controller.config.prompt_on_call = False
        else:
            self.controller.config.auto_record_calls = False
            self.controller.config.prompt_on_call = True
        self.controller.config.save()
        if hasattr(self, "sw_prompt_call"):
            self.sw_prompt_call.blockSignals(True)
            self.sw_prompt_call.setChecked(self.controller.config.prompt_on_call)
            self.sw_prompt_call.blockSignals(False)

    def _on_mic_gain_changed(self, value: int) -> None:
        gain = round(value / 100.0, 2)
        self.lbl_mic_gain.setText(f"{gain:.2f}x")
        if hasattr(self.controller, "set_mic_gain"):
            self.controller.set_mic_gain(gain)
        else:
            self._save_cfg("mic_gain", gain)

    def _on_language_changed(self) -> None:
        lang = str(self.combo_lang.currentData() or "en+hi")
        if hasattr(self.controller, "set_language_mode"):
            self.controller.set_language_mode(lang)
        else:
            self._save_cfg("language", lang)

    def _on_model_changed(self) -> None:
        mdl = str(self.combo_model.currentData() or "large-v3-turbo")
        if hasattr(self.controller, "switch_whisper_model"):
            self.controller.switch_whisper_model(mdl)
        else:
            self._save_cfg("whisper_model", mdl)

    def _on_compute_changed(self) -> None:
        val = str(self.combo_compute.currentData() or "default")
        self._save_cfg("compute_type", val)
        if hasattr(self.controller, "set_compute_type"):
            self.controller.set_compute_type(val)

    def _toggle_mic_test(self) -> None:
        if self.btn_test_mic.isChecked():
            dev_idx = None
            dev_name = ""
            data = self.combo_mic.currentData()
            if isinstance(data, tuple):
                dev_idx = int(data[0])
                dev_name = str(data[1])
            self._start_mic_probe(dev_idx, dev_name)
            self.btn_test_mic.setText("Stop Test")
        else:
            self._stop_mic_probe()
            self.btn_test_mic.setText("Test Mic")

    def _start_mic_probe(self, dev_idx: Optional[int] = None, dev_name: str = "") -> None:
        self._stop_mic_probe()
        try:
            from voxlocal.audio.devices import MicrophoneLevelProbe
            self._mic_probe = MicrophoneLevelProbe(
                device_index=dev_idx,
                device_name=dev_name,
                on_level=lambda lvl: self.mic_level_updated.emit(lvl),
                on_error=lambda err: logger.debug("Mic probe error: %s", err),
            )
            self._mic_probe.start()
        except Exception as exc:
            logger.debug("Failed to start mic probe: %s", exc)

    def _stop_mic_probe(self) -> None:
        if getattr(self, "_mic_probe", None) is not None:
            try:
                self._mic_probe.stop()
            except Exception:
                pass
        if hasattr(self, "btn_test_mic") and self.btn_test_mic.isChecked():
            self.btn_test_mic.blockSignals(True)
            self.btn_test_mic.setChecked(False)
            self.btn_test_mic.setText("Test Mic")
            self.btn_test_mic.blockSignals(False)
        if hasattr(self, "mic_level_bar"):
            self.mic_level_bar.set_level(0.0)

    def teardown(self) -> None:
        self._disconnect_controller_signals()
        self._stop_mic_probe()
        if hasattr(self, "mic_level_bar"):
            self.mic_level_bar.teardown()

    def hideEvent(self, event) -> None:
        self._stop_mic_probe()
        super().hideEvent(event)

    def closeEvent(self, event) -> None:
        self.teardown()
        super().closeEvent(event)

    def _on_profile_changed(self) -> None:
        prof = str(self.combo_profile.currentData() or "balanced")
        if hasattr(self.controller, "set_transcribe_profile"):
            self.controller.set_transcribe_profile(prof)
        else:
            self._save_cfg("transcribe_profile", prof)

    def _on_hide_screenshare_toggled(self, checked: bool) -> None:
        self._save_cfg("hide_in_screen_share", bool(checked))
        pill = getattr(self.controller, "floating_pill", None)
        if pill is None:
            win = self.window()
            pill = getattr(win, "floating_pill", None)
        if pill is not None and hasattr(pill, "apply_capture_privacy"):
            try:
                pill.apply_capture_privacy(bool(checked))
            except Exception:
                pass

    def _sync_timezone_controls(self) -> None:
        if not hasattr(self, "combo_timezone"):
            return
        from voxlocal.core.timezone_service import (
            canonicalize_timezone_id,
            get_tz_city_label,
            get_tz_offset_str,
            get_tz_short_label,
            normalize_secondary_timezones,
            now_in_display_tz,
        )

        cfg = self.controller.config
        prim_id = canonicalize_timezone_id(getattr(cfg, "display_timezone", "local"))
        self._set_combo_by_data(self.combo_timezone, prim_id)
        try:
            now_d = now_in_display_tz()
            abbr = get_tz_short_label(prim_id, ref_dt=now_d)
            off = get_tz_offset_str(prim_id, ref_dt=now_d)
            city = get_tz_city_label(prim_id)
            self.lbl_tz_now_hint.setText(
                f"Active now: {now_d.strftime('%a, %b %d · %I:%M %p').replace(' 0', ' ')} {abbr} ({city}, {off})"
            )
        except Exception:
            self.lbl_tz_now_hint.setText("")

        sec_list = normalize_secondary_timezones(
            list(getattr(cfg, "calendar_secondary_timezones", []) or []),
            primary_tz_id=prim_id,
            max_secondary=3,
        )
        self._render_secondary_tz_chips(sec_list)
        if hasattr(self, "combo_add_sec_tz"):
            self.combo_add_sec_tz.setEnabled(len(sec_list) < 3)

    def _render_secondary_tz_chips(self, sec_list: List[str]) -> None:
        if not hasattr(self, "tz_chips_lay"):
            return
        while self.tz_chips_lay.count():
            item = self.tz_chips_lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()

        from voxlocal.core.timezone_service import get_tz_city_label, get_tz_offset_str, get_tz_short_label

        t = get_theme_tokens(self._theme)
        if not sec_list:
            empty_lbl = QLabel("No secondary time zones added yet.")
            empty_lbl.setObjectName("settingsMuted")
            self.tz_chips_lay.addWidget(empty_lbl)
            btn_preset = QPushButton("Preset: Pacific + India + Eastern")
            btn_preset.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_preset.setFixedHeight(26)
            btn_preset.setStyleSheet(
                f"QPushButton {{ background: {t['accent_dawn']}; color: {t['accent_dawn_text']}; "
                f"border: 1px solid transparent; border-radius: 13px; padding: 0 11px; font-size: 11px; font-weight: 600; }}"
                f"QPushButton:hover {{ border: 1px solid {t['accent']}; }}"
            )
            btn_preset.clicked.connect(self._apply_global_tz_preset)
            self.tz_chips_lay.addWidget(btn_preset)
            self.tz_chips_lay.addStretch(1)
            return

        for tz_id in sec_list:
            chip = QFrame()
            chip.setObjectName("settingsTzChip")
            chip.setFixedHeight(30)
            chip.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
            chip.setStyleSheet(
                f"QFrame#settingsTzChip {{ background: {t['accent_dawn']}; border: 1px solid {t['outline_variant']}; border-radius: 15px; }}"
            )
            ch_lay = QHBoxLayout(chip)
            ch_lay.setContentsMargins(11, 0, 6, 0)
            ch_lay.setSpacing(6)

            city = get_tz_city_label(tz_id)
            abbr = get_tz_short_label(tz_id)
            off = get_tz_offset_str(tz_id)
            btn_prom = QPushButton(f"{city} · {abbr}")
            btn_prom.setObjectName("settingsTzChipPromote")
            btn_prom.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_prom.setToolTip(f"{city} ({off}) — Click to make Primary display time zone")
            btn_prom.setStyleSheet(
                f"QPushButton#settingsTzChipPromote {{ background: transparent; border: none; color: {t['accent_dawn_text']}; "
                "font-size: 11.5px; font-weight: 600; padding: 2px 2px; min-height: 0px; }"
                f"QPushButton#settingsTzChipPromote:hover {{ color: {t['accent']}; background: transparent; }}"
            )
            btn_prom.clicked.connect(lambda _=False, tid=tz_id: self._promote_secondary_tz(tid))
            ch_lay.addWidget(btn_prom)

            btn_rm = QPushButton("×")
            btn_rm.setObjectName("settingsTzChipRemove")
            btn_rm.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_rm.setFixedSize(20, 20)
            btn_rm.setToolTip(f"Remove {city}")
            btn_rm.setStyleSheet(
                f"QPushButton#settingsTzChipRemove {{ background: transparent; border: none; color: {t['text_muted']}; "
                "font-size: 13px; font-weight: 700; border-radius: 10px; padding: 0px; min-height: 0px; min-width: 0px; }"
                f"QPushButton#settingsTzChipRemove:hover {{ background: {t['surface_hover']}; color: {t['text']}; }}"
            )
            btn_rm.clicked.connect(lambda _=False, tid=tz_id: self._remove_secondary_tz(tid))
            ch_lay.addWidget(btn_rm)
            self.tz_chips_lay.addWidget(chip)

        self.tz_chips_lay.addStretch(1)

    def _on_controller_timezone_changed(self, *_args: Any) -> None:
        self._sync_timezone_controls()

    def _on_primary_timezone_selected(self) -> None:
        tz_id = str(self.combo_timezone.currentData() or "local")
        if hasattr(self.controller, "set_display_timezone"):
            self.controller.set_display_timezone(tz_id)
        else:
            self._save_cfg("display_timezone", tz_id)
        self._sync_timezone_controls()

    def _on_add_secondary_tz_selected(self) -> None:
        tz_id = str(self.combo_add_sec_tz.currentData() or "").strip()
        if not tz_id:
            return
        cur = list(getattr(self.controller.config, "calendar_secondary_timezones", []) or [])
        if tz_id not in cur:
            cur.append(tz_id)
        if hasattr(self.controller, "set_secondary_timezones"):
            self.controller.set_secondary_timezones(cur)
        self.combo_add_sec_tz.blockSignals(True)
        self.combo_add_sec_tz.setCurrentIndex(0)
        self.combo_add_sec_tz.blockSignals(False)
        self._sync_timezone_controls()

    def _remove_secondary_tz(self, tz_id: str) -> None:
        cur = [x for x in list(getattr(self.controller.config, "calendar_secondary_timezones", []) or []) if x != tz_id]
        if hasattr(self.controller, "set_secondary_timezones"):
            self.controller.set_secondary_timezones(cur)
        self._sync_timezone_controls()

    def _promote_secondary_tz(self, tz_id: str) -> None:
        if hasattr(self.controller, "promote_secondary_timezone_to_primary"):
            self.controller.promote_secondary_timezone_to_primary(tz_id)
        elif hasattr(self.controller, "set_display_timezone"):
            self.controller.set_display_timezone(tz_id)
        self._sync_timezone_controls()

    def _apply_global_tz_preset(self) -> None:
        if hasattr(self.controller, "set_secondary_timezones"):
            self.controller.set_secondary_timezones(["America/Los_Angeles", "Asia/Kolkata", "America/New_York"])
        self._sync_timezone_controls()

    def _on_theme_selected(self) -> None:
        choice = str(self.combo_theme.currentData() or "light")
        if hasattr(self.controller, "set_theme"):
            self.controller.set_theme(choice)

    def _on_edge_selected(self) -> None:
        edge = str(self.combo_edge.currentData() or "bottom")
        if hasattr(self.controller, "set_flow_bar_edge"):
            self.controller.set_flow_bar_edge(edge)

    def _on_show_flow_toggled(self, checked: bool) -> None:
        self._save_cfg("show_floating_icon", checked)
        pill = getattr(self.controller, "floating_pill", None)
        if pill is not None:
            if checked:
                pill.show()
            else:
                pill.hide()

    def _on_startup_toggled(self, checked: bool) -> None:
        self._save_cfg("launch_at_login", checked)
        try:
            from voxlocal.win32.startup import StartupManager
            StartupManager.set_enabled(checked, minimized=True)
        except Exception as exc:
            logger.debug("Startup registry update deferred/blocked: %s", exc)

    def _on_rec_mode_changed(self) -> None:
        mode = str(self.combo_rec_mode.currentData() or "audio_video")
        self.controller.config.meeting_recording_mode = mode
        self.controller.config.record_meeting_screen = (mode == "audio_video")
        self.controller.config.save()

    def _on_retention_changed(self) -> None:
        days = int(self.combo_retention.currentData() or 0)
        self._save_cfg("retention_days", days)
        if days > 0 and getattr(self.controller, "db", None):
            try:
                self.controller.db.apply_retention_policy(days)
            except Exception:
                pass

    def _refresh_calendar_status(self) -> None:
        cfg = getattr(self.controller, "config", None)
        storage_dir = Path(getattr(cfg, "storage_dir", "data"))
        db_accounts = []
        if hasattr(self.controller, "list_connected_calendar_accounts"):
            try:
                db_accounts = list(self.controller.list_connected_calendar_accounts() or [])
            except Exception:
                db_accounts = []

        ms_accounts = [a for a in db_accounts if a.get("provider_type") == "ms_graph" and a.get("is_authenticated")]
        g_accounts = [a for a in db_accounts if a.get("provider_type") == "google" and a.get("is_authenticated")]
        z_accounts = [a for a in db_accounts if a.get("provider_type") == "zoom" and a.get("is_authenticated")]

        # 1. MS Graph status
        ms_connected = bool(ms_accounts or getattr(cfg, "ms_graph_enabled", False) or (storage_dir / "calendar_auth.dat").exists())
        ms_acct = ", ".join(a.get("account_email") or a.get("display_name") or "Outlook" for a in ms_accounts) or getattr(cfg, "calendar_account_email", "") or "Authenticated"
        if ms_connected:
            self.lbl_ms_status.setText(f"Microsoft 365: Connected ({ms_acct})")
            self.btn_connect_ms.setText("Reconnect Outlook")
            self.btn_disconnect_ms.setVisible(True)
        else:
            self.lbl_ms_status.setText("Microsoft 365: Not connected")
            self.btn_connect_ms.setText("Connect Outlook")
            self.btn_disconnect_ms.setVisible(False)

        # 2. Google Calendar status
        google_connected = bool(g_accounts or getattr(cfg, "google_calendar_enabled", False) or (storage_dir / "calendar_google.dat").exists())
        g_acct = ", ".join(a.get("account_email") or a.get("display_name") or "Google" for a in g_accounts) or getattr(cfg, "google_calendar_account_email", "") or "Authenticated"
        if google_connected:
            self.lbl_google_status.setText(f"Google Calendar: Connected ({g_acct})")
            self.btn_connect_google.setText("Reconnect Google")
            self.btn_disconnect_google.setVisible(True)
        else:
            self.lbl_google_status.setText("Google Calendar: Not connected")
            self.btn_connect_google.setText("Connect Google")
            self.btn_disconnect_google.setVisible(False)

        # 3. Zoom status
        zoom_connected = bool(z_accounts or getattr(cfg, "zoom_enabled", False) or (storage_dir / "calendar_zoom.dat").exists())
        z_acct = ", ".join(a.get("account_email") or a.get("display_name") or "Zoom" for a in z_accounts) or getattr(cfg, "zoom_account_email", "") or "Authenticated"
        if zoom_connected:
            self.lbl_zoom_status.setText(f"Zoom Meetings: Connected ({z_acct})")
            self.btn_connect_zoom.setText("Reconnect Zoom")
            self.btn_disconnect_zoom.setVisible(True)
        else:
            self.lbl_zoom_status.setText("Zoom Meetings: Not connected")
            self.btn_connect_zoom.setText("Connect Zoom")
            self.btn_disconnect_zoom.setVisible(False)

        any_connected = ms_connected or google_connected or zoom_connected or bool(db_accounts)
        self.btn_sync_cal.setVisible(any_connected)
        self.btn_disconnect_cal.setVisible(any_connected)

    def _on_disconnect_provider(self, provider_type: str) -> None:
        if hasattr(self.controller, "disconnect_calendar_provider"):
            self.controller.disconnect_calendar_provider(provider_type)
        self._refresh_calendar_status()
        self.status_toast.emit("Calendar Disconnected", f"{provider_type.replace('_', ' ').title()} disconnected.")

    def _on_connect_calendar_clicked(self, tab_index: int = 0) -> None:
        from voxlocal.ui.calendar_connect_dialog import VoxCalendarConnectDialog

        dlg = VoxCalendarConnectDialog(self.controller, theme=self._theme, parent=self)
        if hasattr(dlg, "_select_tab"):
            dlg._select_tab(int(tab_index) if isinstance(tab_index, int) else 0)
        dlg.connected.connect(lambda msg: self.status_toast.emit("Calendar Connection", msg))
        dlg.exec()
        self._refresh_calendar_status()

    def _on_sync_calendar_clicked(self) -> None:
        mgr = getattr(self.controller, "calendar_engine", None) or getattr(self.controller, "calendar_manager", None)
        if mgr is not None:
            mgr.poll_now()
            self.status_toast.emit("Calendar Synced", "Checked all connected calendars for upcoming meetings.")

    def _on_disconnect_calendar_clicked(self) -> None:
        if hasattr(self.controller, "disconnect_calendar"):
            self.controller.disconnect_calendar()
        self._refresh_calendar_status()
        self.status_toast.emit("Calendar Disconnected", "All calendar accounts disconnected.")

    def _on_export_all_data(self) -> None:
        default_name = f"vox_backup_{datetime.now().strftime('%Y%m%d_%H%M')}.json"
        path, _ = QFileDialog.getSaveFileName(self, "Export VOX Data", default_name, "JSON Files (*.json)")
        if not path:
            return
        db = self.controller.db
        payload = {
            "exported_at": datetime.now(timezone.utc).isoformat(),
            "dictation_history": db.list_dictation_history(limit=5000),
            "dictionary": db.list_vocabulary(active_only=False),
            "snippets": db.list_snippets(),
            "scratchpad_notes": db.list_notes(),
            "meetings": db.list_meetings(limit=500),
        }
        Path(path).write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
        self.status_toast.emit("Export Complete", f"Saved VOX data to {Path(path).name}")

    def _on_selective_wipe(self) -> None:
        cats = [k for k, cb in self._wipe_checks.items() if cb.isChecked()]
        if not cats:
            self.status_toast.emit("Nothing Selected", "Select at least one data category to remove.")
            return
        ans = QMessageBox.question(
            self,
            "Delete Selected Data",
            f"Permanently delete {', '.join(cats)} from local storage? This cannot be undone.",
        )
        if ans != QMessageBox.StandardButton.Yes:
            return
        rec_dir = Path(self.controller.config.storage_dir) / "recordings" if self.controller.config.storage_dir else None
        self.controller.db.clear_data_categories(cats, recordings_dir=rec_dir)
        for cb in self._wipe_checks.values():
            cb.setChecked(False)
        self.controller.history_updated.emit()
        self.controller.vocabulary_updated.emit()
        self.controller.snippets_updated.emit()
        self.controller.notes_updated.emit()
        if "meetings" in cats and hasattr(self.controller, "meetings_updated"):
            self.controller.meetings_updated.emit()
        if ("calendar" in cats or "calendar_events" in cats):
            cal_eng = getattr(self.controller, "calendar_engine", None)
            if cal_eng is not None and hasattr(cal_eng, "hydrate_from_database"):
                try:
                    cal_eng.hydrate_from_database()
                except Exception:
                    pass
            if hasattr(self.controller, "calendar_accounts_changed"):
                self.controller.calendar_accounts_changed.emit([])
            if hasattr(self.controller, "calendar_upcoming_changed"):
                self.controller.calendar_upcoming_changed.emit([])
        self.status_toast.emit("Data Deleted", "Selected local data categories were removed.")

    def apply_theme(self, theme_name: str) -> None:
        self._theme = "dark" if (theme_name or "").lower() == "dark" else "light"
        is_dark = self._theme == "dark"
        t = get_theme_tokens(self._theme)
        tick_url = _get_checkbox_tick_url("#0B0F19" if is_dark else "#FFFFFF")
        tick_img_rule = f"image: url({tick_url});" if tick_url else ""
        chev_up_url = _get_cached_vector_icon_url("chevron_up", t["text_secondary"], 10)
        chev_dn_url = _get_cached_vector_icon_url("chevron_down", t["text_secondary"], 10)
        spin_arrows_qss = (
            f"QSpinBox::up-arrow {{ image: url({chev_up_url}); width: 9px; height: 9px; }}"
            f"QSpinBox::down-arrow {{ image: url({chev_dn_url}); width: 9px; height: 9px; }}"
            if (chev_up_url and chev_dn_url)
            else ""
        )
        if hasattr(self, "btn_manage_web"):
            self.btn_manage_web.setIcon(get_icon("external_link", t["text_secondary"], 13))
        if hasattr(self, "tz_chips_lay"):
            self._sync_timezone_controls()
        if hasattr(self, "_meeting_model_rows"):
            self._refresh_meeting_model_rows()
        if hasattr(self, "mcp_panel"):
            self.mcp_panel.apply_theme(self._theme)
        self.setStyleSheet(
            f"""
            SettingsWorkspaceWidget, QScrollArea, QWidget#settingsScrollBody {{ background-color: {t['bg']}; color: {t['text']}; }}
            QLabel {{ background: transparent; border: none; color: {t['text']}; }}
            QLabel#settingsMuted {{ color: {t['text_muted']}; font-size: 11.5px; }}
            QFrame#settingsCard {{
                background-color: {t['surface']};
                border: 1px solid {t['outline_variant']};
                border-radius: 14px;
            }}
            QFrame#settingsRowDivider {{
                background-color: {t['outline_variant']};
                border: none;
            }}
            QPushButton#keycapBtn {{
                background-color: {t['surface_container']};
                color: {t['text_primary']};
                border: 1px solid {t['keycap_border']};
                border-bottom: 2px solid {t['border']};
                border-radius: 8px;
                padding: 5px 12px;
                font-size: 11.5px;
                font-weight: 600;
            }}
            QPushButton#keycapBtn:hover {{ background-color: {t['accent_dawn']}; color: {t['accent_dawn_text']}; }}
            QPushButton#dawnBtn {{
                background-color: {t['dawn_btn_bg']};
                color: {t['dawn_btn_text']};
                border: 1px solid {t['dawn_btn_border']};
                border-radius: 9px;
                padding: 6px 14px;
                font-size: 12px;
                font-weight: 600;
            }}
            QPushButton#dawnBtn:hover {{ background-color: {t['accent_dawn_hover']}; }}
            QPushButton#dangerBtn {{
                background-color: transparent;
                color: {t['status_danger_text']};
                border: 1px solid {t['status_danger']};
                border-radius: 9px;
                padding: 6px 14px;
                font-weight: 600;
            }}
            QPushButton#dangerBtn:hover {{ background-color: {t['status_danger_bg']}; }}
            QLineEdit {{
                background-color: {t['input_bg']};
                color: {t['text_primary']};
                border: 1px solid {t['outline_variant']};
                border-radius: 9px;
                padding: 5px 11px;
                font-size: 12.5px;
                min-height: 22px;
            }}
            QLineEdit:hover {{ border-color: {t['border']}; }}
            QLineEdit:focus {{ border: 1.5px solid {t['input_focus_border']}; }}
            QSpinBox {{
                background-color: {t['surface_container']};
                color: {t['text_primary']};
                border: 1px solid {t['outline_variant']};
                border-radius: 8px;
                padding: 4px 10px;
                font-size: 12.5px;
                font-weight: 500;
                min-height: 22px;
            }}
            QSpinBox:hover {{ background-color: {t['surface_hover']}; border-color: {t['border']}; }}
            QSpinBox:focus {{ background-color: {t['surface']}; border: 1.5px solid {t['input_focus_border']}; }}
            QSpinBox::up-button {{
                subcontrol-origin: border;
                subcontrol-position: top right;
                width: 20px;
                border: none;
                border-left: 1px solid {t['outline_variant']};
                border-top-right-radius: 7px;
                background: transparent;
            }}
            QSpinBox::down-button {{
                subcontrol-origin: border;
                subcontrol-position: bottom right;
                width: 20px;
                border: none;
                border-left: 1px solid {t['outline_variant']};
                border-bottom-right-radius: 7px;
                background: transparent;
            }}
            QSpinBox::up-button:hover, QSpinBox::down-button:hover {{
                background-color: {t['surface_container_high']};
            }}
            {spin_arrows_qss}
            QProgressBar#settingsUsageBar {{
                background-color: {t['surface_container']};
                border: none;
                border-radius: 2px;
            }}
            QProgressBar#settingsUsageBar::chunk {{
                background-color: {t['accent']};
                border-radius: 2px;
            }}
            QPushButton {{
                background-color: {t['surface']};
                color: {t['text_primary']};
                border: 1px solid {t['outline_variant']};
                border-radius: 9px;
                padding: 5px 12px;
                font-size: 12px;
                font-weight: 500;
            }}
            QPushButton:hover {{
                background-color: {t['surface_hover']};
                border-color: {t['border']};
            }}
            QCheckBox {{
                color: {t['text_primary']};
                background: transparent;
                spacing: 10px;
                font-size: 13px;
                padding: 2px 0px;
            }}
            QCheckBox::indicator {{
                width: 16px;
                height: 16px;
                border-radius: 4px;
                border: 1.5px solid {t['border']};
                background-color: {t['surface']};
            }}
            QCheckBox::indicator:hover {{
                border-color: {t['accent']};
                background-color: {t['accent_dawn_tint']};
            }}
            QCheckBox::indicator:checked {{
                background-color: {t['accent']};
                border-color: {t['accent']};
                {tick_img_rule}
            }}
            {get_scrollbar_qss(self._theme)}
            """
        )
        self.sub_nav.setStyleSheet(
            f"QFrame {{ background-color: {t['sidebar_bg']}; border-right: 1px solid {t['line']}; }}"
            f"QLabel {{ color: {t['text']}; border: none; background: transparent; }}"
        )
        for lbl in (self.lbl_group1, self.lbl_group2):
            lbl.setStyleSheet(f"color: {t['text_dim']}; font-size: 10px; font-weight: 700; letter-spacing: 0.08em; padding-left: 8px;")
        nav_qss = (
            f"QPushButton {{ text-align: left; padding: 6px 12px; border-radius: 17px; border: none; "
            f"background: transparent; color: {t['text_secondary']}; font-size: 13px; font-weight: 500; }}"
            f"QPushButton:hover {{ background: {t['sidebar_hover']}; color: {t['text_primary']}; }}"
            f"QPushButton:checked {{ background: {t['sidebar_active']}; color: {t['accent_dawn_text']}; font-weight: 600; }}"
        )
        for btn in self._nav_buttons:
            btn.setStyleSheet(nav_qss)
        self._refresh_sub_nav_icons()
        for sw in self._toggles:
            sw.set_theme(self._theme)
        for cmb in getattr(self, "_flat_combos", []):
            cmb.set_theme(self._theme)
        for info_btn in getattr(self, "_info_buttons", []):
            info_btn.set_theme(self._theme)
        if hasattr(self, "_meeting_model_rows"):
            self._refresh_meeting_model_rows()
        if hasattr(self, "mcp_panel"):
            self.mcp_panel.apply_theme(self._theme)

    set_theme = apply_theme


class SettingsDialog(QDialog):
    """Optional standalone dialog wrapper around SettingsWorkspaceWidget."""

    def __init__(self, controller: AppController, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("VOX Settings")
        self.resize(920, 660)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.workspace = SettingsWorkspaceWidget(controller, parent=self)
        lay.addWidget(self.workspace)

    def reject(self) -> None:
        if hasattr(self, "workspace"):
            self.workspace.teardown()
        super().reject()

    def closeEvent(self, event) -> None:
        if hasattr(self, "workspace"):
            self.workspace.teardown()
        super().closeEvent(event)
