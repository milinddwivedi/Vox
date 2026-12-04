"""VOX v2.8.0 Corner-to-Corner Google Material 3 Unification Regression Suite."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from PyQt6.QtCore import Qt, QObject, pyqtSignal
from PyQt6.QtWidgets import QApplication, QComboBox, QLabel, QPushButton

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from voxlocal.audio.call_detector import MeetingSessionInfo
from voxlocal.core.config import AppConfig
from voxlocal.storage.database import LocalDatabase
from voxlocal.ui.animations import ThemeToggleCapsule
from voxlocal.ui.calendar_connect_dialog import VoxCalendarConnectDialog
from voxlocal.ui.calendar_page import CalendarPage
from voxlocal.ui.call_consent_dialog import CallConsentDialog
from voxlocal.ui.command_palette import VoxCommandPaletteDialog
from voxlocal.ui.components import VoxEmptyStateWidget, VoxToggleSwitch
from voxlocal.ui.hub_pages import (
    DictionaryPage,
    HomePage,
    InsightsPage,
    ScratchpadHubPage,
    SnippetsPage,
    StylePage,
)
from voxlocal.ui.icons import get_pixmap
from voxlocal.ui.main_window import MainWindow
from voxlocal.ui.meeting_prompt_popup import MeetingPromptPopup
from voxlocal.ui.meeting_ui_helpers import VoxFlatComboBox, VoxInfoTooltipButton
from voxlocal.ui.notetaker_drawer import VoxNotetakerDrawer
from voxlocal.ui.pro_upgrade_dialog import VoxProUpgradeDialog
from voxlocal.ui.scratchpad_window import VoxScratchpadWindow
from voxlocal.ui.settings_dialog import SettingsWorkspaceWidget
from voxlocal.ui.theme import DARK_TOKENS, LIGHT_TOKENS, get_chrome_stylesheet
from voxlocal.ui.video_share_dialog import VideoShareDialog


TOFU_GLYPHS = ("⚡", "👑", "👤", "🔒", "✨", "🧠", "🎙", "🔄", "⚠️", "🎉", "↵", "✦", "☆", "📖", "ℹ️", "🎬", "🖥️", "📐", "💾", "📋", "🔗", "📁", "🪟", "🔊", "⏺")


class _StubController(QObject):
    theme_changed = pyqtSignal(str)
    history_updated = pyqtSignal()
    vocabulary_updated = pyqtSignal()
    snippets_updated = pyqtSignal()
    notes_updated = pyqtSignal()
    dictation_completed = pyqtSignal(str, str, str)
    dictation_state_changed = pyqtSignal(str, str)
    dictation_interim_updated = pyqtSignal(str, str)
    meeting_state_changed = pyqtSignal(str, str)
    meeting_tick = pyqtSignal(float)
    meeting_saved = pyqtSignal(int)
    meeting_saved_and_transcribed = pyqtSignal(int)
    meeting_models_updated = pyqtSignal()
    calendar_upcoming_changed = pyqtSignal(list)
    calendar_accounts_changed = pyqtSignal(list)
    auth_state_changed = pyqtSignal(dict)
    entitlement_changed = pyqtSignal(dict)
    open_scratchpad_requested = pyqtSignal()
    open_notetaker_drawer_requested = pyqtSignal()
    notification_requested = pyqtSignal(str, str)

    def __init__(self, db: LocalDatabase, cfg: AppConfig, *, signed_in: bool = True, is_pro: bool = True):
        super().__init__()
        self.db = db
        self.config = cfg
        self.theme = "light"
        self._shutting_down = False
        self.meeting_state = "idle"
        self.capture_state = "idle"
        self.active_meeting_id = None
        self.floating_pill = None
        self._signed_in = signed_in
        self._is_pro = is_pro
        self.entitlement = None
        self.metering = None

    def set_theme(self, theme: str) -> None:
        self.theme = theme
        self.theme_changed.emit(theme)

    def toggle_theme(self) -> None:
        self.set_theme("dark" if self.theme == "light" else "light")

    def toggle_dictation(self) -> None:
        pass

    def get_account_status(self) -> dict:
        if not self._signed_in:
            return {"signed_in": False, "is_pro": False, "plan_name": "VOX Free", "usage": {}, "limits": {}}
        return {
            "signed_in": True,
            "email": "user@example.com",
            "name": "Alex Rivera",
            "user_id": "u-123",
            "is_pro": self._is_pro,
            "plan_name": "VOX Pro" if self._is_pro else "VOX Free",
            "usage": {},
            "limits": {},
        }

    def list_connected_calendar_accounts(self) -> list:
        return []

    def get_calendar_sync_health(self) -> dict:
        return {"status": "idle", "last_sync": None}

    def get_upcoming_calendar_meetings(self) -> list:
        return []

    def get_calendar_status(self) -> dict:
        return {}

    def start_meeting_recording(self, *args, **kwargs) -> None:
        pass

    def stop_meeting_recording(self, *args, **kwargs) -> None:
        pass

    def pause_meeting_recording(self, *args, **kwargs) -> None:
        pass

    def resume_meeting_recording(self, *args, **kwargs) -> None:
        pass

    def dismiss_call_prompt(self, *args, **kwargs) -> None:
        pass

    def register_ui_hwnd(self, *args, **kwargs) -> None:
        pass

    def check_for_updates(self, *args, **kwargs) -> None:
        pass

    def open_pro_upgrade_dialog(self, *args, **kwargs) -> None:
        pass

    def start_google_login(self, *args, **kwargs) -> None:
        pass

    def sign_out(self, *args, **kwargs) -> None:
        pass

    def refresh_audio_devices(self, *args, **kwargs) -> list:
        return []

    def get_meeting_models_status(self, *args, **kwargs) -> dict:
        return {}

    def get_current_tier_info(self, *args, **kwargs) -> dict:
        return {}

    def list_meeting_folders(self, *args, **kwargs) -> list:
        return []

    def is_dictating(self) -> bool:
        return False


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture
def env(qapp, tmp_path):
    db = LocalDatabase(str(tmp_path / "test_v280.db"))
    cfg = AppConfig()
    cfg.storage_dir = str(tmp_path)
    cfg.save = lambda *a, **k: None
    ctrl = _StubController(db, cfg, signed_in=True, is_pro=True)
    yield ctrl, db, cfg
    db.close()


def _assert_no_tofu(text: str, context: str = "") -> None:
    for ch in TOFU_GLYPHS:
        assert ch not in text, f"Broken emoji/tofu glyph {ch!r} found in {context}: {text!r}"


def test_vector_icons_and_chrome_qss(qapp):
    for name in (
        "sun", "moon", "user", "crown", "shield", "pin", "code", "sliders",
        "import", "external_link", "monitor", "volume", "compass",
        "check_circle", "share", "minus", "save", "brain", "chevron_up", "bolt",
    ):
        pm = get_pixmap(name, "#1967D2", 16)
        assert not pm.isNull() and pm.width() >= 16, f"Missing/empty vector icon: {name}"

    for mode in ("light", "dark"):
        css = get_chrome_stylesheet(mode)
        assert "\n    QWidget {" not in css and "\nQWidget {" not in css
        assert "QPushButton {" in css
        assert "QCheckBox::indicator {" in css
        assert "QCheckBox::indicator:checked {" in css
        assert "QSpinBox, QDoubleSpinBox {" in css
        assert "QSpinBox::up-arrow" in css

    cap = ThemeToggleCapsule("light")
    assert "Light" in cap.text()
    assert "○" not in cap.text() and "●" not in cap.text()
    assert not cap.icon().isNull()
    cap.set_theme("dark")
    assert "Dark" in cap.text()
    assert not cap.icon().isNull()
    cap.close()


def test_empty_state_renders_vector_icons_for_all_legacy_emojis(qapp):
    for raw_icon in ("⚡", "📖", "🎙️", "snippets", "dictionary", "sparkles"):
        w = VoxEmptyStateWidget(icon=raw_icon, title="Empty", subtitle="Helpful subtitle text")
        assert w.lbl_icon.pixmap() is not None and not w.lbl_icon.pixmap().isNull()
        assert w.lbl_sub.minimumHeight() >= 48
        assert w.cards_wrap.isHidden()
        w.add_starter_card("Sample", "Desc", "k", tag="Tag")
        assert not w.cards_wrap.isHidden()
        w.close()


def test_sidebar_and_hub_pages_m3_unification(env):
    ctrl, db, _cfg = env
    db.add_dictation("hello", "hello", "Hello world.", target_window="Teams", target_process="ms-teams")
    db.upsert_vocabulary("vox", "VOX", category="Company")
    db.create_note("Design Review", "<p>Body</p>", "Body", is_pinned=1)

    win = MainWindow(ctrl)
    win.resize(1360, 860)
    win.show()
    QApplication.processEvents()

    # Sidebar zero tofu & crisp icons
    _assert_no_tofu(win.btn_plan_upgrade.text(), "sidebar btn_plan_upgrade")
    _assert_no_tofu(win.lbl_plan_badge.text(), "sidebar lbl_plan_badge")
    _assert_no_tofu(win.profile_avatar.text(), "sidebar profile_avatar")
    assert "VOX Pro" in win.lbl_plan_badge.text()
    assert not win.btn_plan_upgrade.icon().isNull()

    # Also test Guest mode sidebar avatar uses vector pixmap, zero 👤 tofu
    ctrl._signed_in = False
    ctrl._is_pro = False
    win._update_plan_card()
    _assert_no_tofu(win.profile_avatar.text(), "guest profile_avatar")
    _assert_no_tofu(win.btn_plan_upgrade.text(), "guest btn_plan_upgrade")
    assert win.profile_avatar.pixmap() is not None and not win.profile_avatar.pixmap().isNull()
    ctrl._signed_in = True
    ctrl._is_pro = True
    win._update_plan_card()

    # Hub pages progressive disclosure (i) badges & VoxFlatComboBox upgrades
    assert isinstance(win.home_page.btn_home_info, VoxInfoTooltipButton)
    assert isinstance(win.calendar_page.btn_cal_info, VoxInfoTooltipButton)
    assert isinstance(win.dictionary_page.btn_dict_info, VoxInfoTooltipButton)
    assert isinstance(win.snippets_page.btn_snip_info, VoxInfoTooltipButton)
    assert isinstance(win.style_page.btn_style_info, VoxInfoTooltipButton)
    assert isinstance(win.scratchpad_page.btn_sp_info, VoxInfoTooltipButton)
    assert isinstance(win.insights_page.btn_ins_info, VoxInfoTooltipButton)

    assert isinstance(win.calendar_page.cmb_account_filter, VoxFlatComboBox)
    assert isinstance(win.dictionary_page.combo_cat, VoxFlatComboBox)
    assert isinstance(win.dictionary_page.combo_sort, VoxFlatComboBox)
    assert isinstance(win.snippets_page.combo_sort, VoxFlatComboBox)

    # Zero SQLite technical jargon on Calendar
    assert "sqlite" not in win.calendar_page.lbl_insp_brief_meta.text().lower()
    _assert_no_tofu(win.calendar_page.btn_toggle_briefing.text(), "calendar Daily Pulse")

    # Zero broken star tofu on Dictionary rows
    for btn in win.dictionary_page.findChildren(QPushButton):
        _assert_no_tofu(btn.text(), "DictionaryPage button")

    win.close()


def test_settings_all_six_tabs_m3_unification(env):
    ctrl, _db, _cfg = env
    sw = SettingsWorkspaceWidget(ctrl)
    sw.resize(1100, 760)
    sw.show()
    QApplication.processEvents()

    # All 14 dropdowns across Settings are VoxFlatComboBox
    combo_attrs = (
        "combo_dict_mode", "combo_mic", "combo_lang", "combo_model",
        "combo_compute", "combo_profile", "combo_theme", "combo_edge",
        "combo_rec_mode", "combo_llm_device", "combo_drawer_start",
        "combo_lead_min", "combo_llm_tier", "combo_retention",
    )
    for attr in combo_attrs:
        cmb = getattr(sw, attr)
        assert isinstance(cmb, VoxFlatComboBox), f"Settings.{attr} is not VoxFlatComboBox"

    # All 6 tabs + Meeting AI Models have (i) progressive disclosure
    assert len(sw._info_buttons) >= 7
    for ib in sw._info_buttons:
        assert isinstance(ib, VoxInfoTooltipButton)

    # Privacy checkboxes: properly escaped && + visible QCheckBox::indicator QSS
    assert "&&" in sw._wipe_checks["notes"].text()
    assert "&&" in sw._wipe_checks["meetings"].text()
    assert "QCheckBox::indicator" in sw.styleSheet()

    # Account tab: zero tofu glyphs + properly escaped &&
    sw.select_section(4)
    QApplication.processEvents()
    _assert_no_tofu(sw.lbl_plan_badge.text(), "Settings Account plan badge")
    assert "&&" in sw.btn_open_calendar_hub.text()

    # Dark mode toggle switch uses vivid Google Blue primary_btn_bg (not dark navy accent_dawn)
    sw.apply_theme("dark")
    assert DARK_TOKENS["primary_btn_bg"] == "#8AB4F8"
    assert sw.sw_prompt_call._theme == "dark"

    sw.close()


def test_overlays_and_dialogs_m3_geometry_and_zero_tofu(env):
    ctrl, db, _cfg = env
    db.create_note("Q4 Checklist", "<p>Body</p>", "Body", is_pinned=1)

    # 1. VOX Pro Upgrade Dialog
    up = VoxProUpgradeDialog(ctrl, theme="light")
    up.show()
    QApplication.processEvents()
    assert up.card_annual.objectName() == "proAnnualCard"
    assert up.btn_pay_monthly.height() >= 32
    assert up.btn_pay_annual.height() >= 32
    assert "Monthly" in up.btn_pay_monthly.text()
    assert "Annual" in up.btn_pay_annual.text()
    for lbl in up.findChildren(QLabel):
        _assert_no_tofu(lbl.text(), "VoxProUpgradeDialog label")
    for btn in up.findChildren(QPushButton):
        _assert_no_tofu(btn.text(), "VoxProUpgradeDialog button")
    up.close()

    # 2. Floating Scratchpad Window — non-overlapping top bar at 560px width
    sp = VoxScratchpadWindow(ctrl)
    sp.resize(560, 660)
    sp.show()
    QApplication.processEvents()
    assert isinstance(sp.combo_recent, VoxFlatComboBox)
    top_widgets = [sp.combo_recent, sp.btn_new, sp.btn_pin, sp.btn_dictate, sp.btn_versions]
    for i in range(len(top_widgets)):
        for j in range(i + 1, len(top_widgets)):
            g1 = top_widgets[i].geometry()
            g2 = top_widgets[j].geometry()
            assert not g1.intersects(g2), f"Overlap in Scratchpad top bar: {i} {g1} vs {j} {g2}"
    sp.close()

    # 3. Live Notetaker Drawer — unclipped Workspace mode pill & wrapped action list
    dr = VoxNotetakerDrawer(ctrl)
    dr.resize(440, 720)
    dr.select_dynamic_mode("workspace")
    dr.show()
    QApplication.processEvents()
    ws_btn = dr._mode_buttons["workspace"]
    assert ws_btn.width() >= 76, f"Drawer Workspace pill squeezed to {ws_btn.width()}px"
    assert dr.workspace_actions_list.wordWrap() is True
    assert dr.workspace_actions_list.horizontalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
    _assert_no_tofu(dr.btn_ws_start_rec.text(), "Drawer btn_ws_start_rec")
    dr.close()

    # 4. Command Palette — zero ↵ tofu box
    cp = VoxCommandPaletteDialog(commands=[], controller=ctrl, theme="light")
    _assert_no_tofu(cp.lbl_hint.text(), "CommandPalette hint")
    assert "Enter" in cp.lbl_hint.text()
    cp.close()

    # 5. Calendar Connect Dialog — (i) badge & escaped &&
    cc = VoxCalendarConnectDialog(ctrl, theme="light")
    assert isinstance(cc.btn_cal_dlg_info, VoxInfoTooltipButton)
    assert "&&" in cc.btn_copy_and_open.text()
    cc.close()

    # 6. Call Consent Dialog — all VoxFlatComboBox & zero tofu
    cd = CallConsentDialog("Zoom", "Sprint Review", ctrl)
    assert isinstance(cd.combo_res, VoxFlatComboBox)
    assert isinstance(cd.combo_fps, VoxFlatComboBox)
    assert isinstance(cd.combo_audio, VoxFlatComboBox)
    for lbl in cd.findChildren(QLabel):
        _assert_no_tofu(lbl.text(), "CallConsentDialog label")
    for btn in cd.findChildren(QPushButton):
        _assert_no_tofu(btn.text(), "CallConsentDialog button")
    cd.close()

    # 7. Meeting Prompt Popup & Video Share Dialog — zero tofu & clean init
    session = MeetingSessionInfo(
        session_id="sess-1",
        platform="Microsoft Teams",
        window_hwnd=0,
        window_title="Weekly Design Sync",
        clean_title="Weekly Design Sync",
        bounds=(0, 0, 1280, 720),
        is_call_stage=True,
        mic_active=True,
    )
    mp = MeetingPromptPopup(session, ctrl)
    for lbl in mp.findChildren(QLabel):
        _assert_no_tofu(lbl.text(), "MeetingPromptPopup label")
    for btn in mp.findChildren(QPushButton):
        _assert_no_tofu(btn.text(), "MeetingPromptPopup button")
    mp.close()

    vs = VideoShareDialog(str(Path(ctrl.config.storage_dir) / "sample.mp4"), title="Demo", theme="light")
    for lbl in vs.findChildren(QLabel):
        _assert_no_tofu(lbl.text(), "VideoShareDialog label")
    for btn in vs.findChildren(QPushButton):
        _assert_no_tofu(btn.text(), "VideoShareDialog button")
    vs.close()
