"""
VOX v2.6.3 — Smart Onboarding Tour Lifecycle, Dismissal, Replay & Google M3 UX Tests.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from PyQt6.QtCore import QObject, Qt, pyqtSignal
from PyQt6.QtWidgets import QApplication

from voxlocal import __version__ as VOX_VERSION
from voxlocal.core.config import AppConfig
from voxlocal.ui.onboarding_wizard import (
    VoxOnboardingWizard,
    should_auto_show_onboarding_tour,
)


class _DummyController(QObject):
    dictation_level_changed = pyqtSignal(float)
    dictation_completed = pyqtSignal(str, object, object)
    dictation_state_changed = pyqtSignal(str, str)
    dictation_interim_updated = pyqtSignal(str, str)
    theme_changed = pyqtSignal(str)

    def __init__(self, tmp_path: Path) -> None:
        super().__init__()
        self.theme = "light"
        self.config = AppConfig(
            storage_dir=str(tmp_path / "data"),
            models_dir=str(tmp_path / "models"),
        )
        self._dictation_state = "idle"
        self.meeting_state = "idle"
        self.meeting_recorder = SimpleNamespace(is_recording=False)
        self.in_app_target = None

    def update_setting(self, key: str, value) -> None:
        setattr(self.config, key, value)
        self.config.save()

    def set_theme(self, theme: str) -> None:
        self.theme = theme
        self.config.theme = theme
        self.theme_changed.emit(theme)

    def set_in_app_dictation_target(self, editor, title: str = "") -> None:
        self.in_app_target = (editor, title)

    def clear_in_app_dictation_target(self, editor=None) -> None:
        self.in_app_target = None

    def cancel_dictation(self) -> None:
        self._dictation_state = "idle"


@pytest.fixture
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


# ------------------------------------------------------------------
# 1. Smart Auto-Show Launch Policy Matrix
# ------------------------------------------------------------------
def test_auto_show_policy_first_time_genuine_user(tmp_path: Path):
    cfg = AppConfig(storage_dir=str(tmp_path / "data"), models_dir=str(tmp_path / "models"))
    empty_db = SimpleNamespace(list_meetings=lambda limit=1: [], list_dictations=lambda limit=1: [])
    idle_det = SimpleNamespace(active_session=None, is_call_active=False)
    idle_ctrl = SimpleNamespace(
        meeting_state="idle",
        dictation_state="idle",
        meeting_recorder=SimpleNamespace(is_recording=False),
    )

    assert should_auto_show_onboarding_tour(
        config=cfg,
        db=empty_db,
        call_detector=idle_det,
        controller=idle_ctrl,
        start_hidden=False,
        smoke_test_ms=0,
    ) is True


def test_auto_show_policy_never_shows_on_returning_launch_or_after_first_run(tmp_path: Path):
    cfg1 = AppConfig(
        storage_dir=str(tmp_path / "d1"),
        models_dir=str(tmp_path / "m1"),
        onboarding_completed=True,
    )
    assert should_auto_show_onboarding_tour(cfg1) is False

    cfg2 = AppConfig(
        storage_dir=str(tmp_path / "d2"),
        models_dir=str(tmp_path / "m2"),
        first_run_done=True,
        onboarding_completed=False,
    )
    assert should_auto_show_onboarding_tour(cfg2) is False


def test_auto_show_policy_suppressed_on_silent_login_boot_and_smoke_test(tmp_path: Path):
    cfg = AppConfig(storage_dir=str(tmp_path / "d"), models_dir=str(tmp_path / "m"))
    assert should_auto_show_onboarding_tour(cfg, start_hidden=True) is False
    assert should_auto_show_onboarding_tour(cfg, smoke_test_ms=3500) is False


def test_auto_show_policy_suppressed_for_existing_upgraded_user_with_meetings_or_dictations(tmp_path: Path):
    cfg = AppConfig(storage_dir=str(tmp_path / "d1"), models_dir=str(tmp_path / "m1"))
    db_with_meeting = SimpleNamespace(
        list_meetings=lambda limit=1: [{"id": 1, "title": "Weekly Sync"}],
        list_dictations=lambda limit=1: [],
    )
    assert should_auto_show_onboarding_tour(cfg, db=db_with_meeting) is False
    assert cfg.onboarding_completed is True
    assert cfg.first_run_done is True
    assert cfg.onboarding_version_seen == str(VOX_VERSION)

    cfg2 = AppConfig(storage_dir=str(tmp_path / "d2"), models_dir=str(tmp_path / "m2"))
    db_with_dictation = SimpleNamespace(
        list_meetings=lambda limit=1: [],
        list_dictations=lambda limit=1: [{"id": 9, "text": "hello"}],
    )
    assert should_auto_show_onboarding_tour(cfg2, db=db_with_dictation) is False
    assert cfg2.onboarding_completed is True


def test_auto_show_policy_never_interrupts_active_call_recording_or_dictation(tmp_path: Path):
    cfg = AppConfig(storage_dir=str(tmp_path / "d"), models_dir=str(tmp_path / "m"))
    empty_db = SimpleNamespace(list_meetings=lambda limit=1: [], list_dictations=lambda limit=1: [])

    # Active Zoom/Teams call detected
    det_active = SimpleNamespace(active_session=SimpleNamespace(app_name="Teams"), is_call_active=True)
    assert should_auto_show_onboarding_tour(cfg, db=empty_db, call_detector=det_active) is False
    # Crucially: does NOT mark onboarding completed when merely deferred by an active call
    assert cfg.onboarding_completed is False

    # Active meeting recording
    ctrl_rec = SimpleNamespace(
        meeting_state="recording",
        dictation_state="idle",
        meeting_recorder=SimpleNamespace(is_recording=True),
    )
    assert should_auto_show_onboarding_tour(cfg, db=empty_db, controller=ctrl_rec) is False
    assert cfg.onboarding_completed is False

    # Active live dictation
    ctrl_dict = SimpleNamespace(
        meeting_state="idle",
        dictation_state="listening",
        meeting_recorder=SimpleNamespace(is_recording=False),
    )
    assert should_auto_show_onboarding_tour(cfg, db=empty_db, controller=ctrl_dict) is False
    assert cfg.onboarding_completed is False


# ------------------------------------------------------------------
# 2. Dismissal Persistence (Skip, Esc/reject, Window X, Force Quit)
# ------------------------------------------------------------------
def test_skip_and_escape_and_window_x_persist_opt_out_and_never_nag_again(tmp_path: Path, qapp):
    # Case A: Skip button
    ctrl_a = _DummyController(tmp_path / "a")
    wiz_a = VoxOnboardingWizard(ctrl_a)
    dismissed_flags_a = []
    wiz_a.tour_dismissed.connect(dismissed_flags_a.append)
    wiz_a._skip_tour()
    assert ctrl_a.config.onboarding_completed is True
    assert ctrl_a.config.first_run_done is True
    assert ctrl_a.config.onboarding_version_seen == str(VOX_VERSION)
    assert dismissed_flags_a == [True]
    assert should_auto_show_onboarding_tour(ctrl_a.config) is False

    # Case B: Esc / reject()
    ctrl_b = _DummyController(tmp_path / "b")
    wiz_b = VoxOnboardingWizard(ctrl_b)
    dismissed_flags_b = []
    wiz_b.tour_dismissed.connect(dismissed_flags_b.append)
    wiz_b.reject()
    assert ctrl_b.config.onboarding_completed is True
    assert ctrl_b.config.first_run_done is True
    assert dismissed_flags_b == [True]

    # Case C: Window X closeEvent
    ctrl_c = _DummyController(tmp_path / "c")
    wiz_c = VoxOnboardingWizard(ctrl_c)
    wiz_c.show()
    qapp.processEvents()
    wiz_c.close()
    qapp.processEvents()
    assert ctrl_c.config.onboarding_completed is True
    assert ctrl_c.config.first_run_done is True

    # Case D: App force quit does NOT falsely mark unseen tour completed
    ctrl_d = _DummyController(tmp_path / "d")
    wiz_d = VoxOnboardingWizard(ctrl_d)
    wiz_d.prepare_force_quit()
    wiz_d.close()
    assert ctrl_d.config.onboarding_completed is False
    assert ctrl_d.config.first_run_done is False


# ------------------------------------------------------------------
# 3. Replay Reset, Segmented Edge Sync, Theme Swatches & M3 UX
# ------------------------------------------------------------------
def test_replay_always_resets_to_step_one_and_clears_stale_state(tmp_path: Path, qapp):
    ctrl = _DummyController(tmp_path)
    wiz = VoxOnboardingWizard(ctrl)

    wiz._go_to_step(3, animate=False)
    wiz._run_sample_preview()
    assert "wednesday" in wiz.tiy_editor.toPlainText().lower()
    wiz._finish_tour()
    assert ctrl.config.onboarding_completed is True

    # Re-open via Replay -> must reset cleanly back to Step 0 with clean sandbox & synced controls
    ctrl.config.flow_bar_edge = "left"
    ctrl.config.hands_free_double_tap = False
    wiz.reset_for_replay(is_replay=True)

    assert wiz.stack.currentIndex() == 0
    assert wiz.progress_bar.value() == 1
    assert wiz.lbl_step.text() == "Step 1 of 4"
    assert wiz.tiy_editor.toPlainText() == ""
    assert wiz.combo_edge.currentData() == "left"
    assert wiz.chk_double_tap.isChecked() is False
    assert wiz.btn_skip.isVisible() or not wiz.isVisible()

    # Closing a manual replay must NOT emit skipped=True toast for first-run
    dismissed = []
    wiz.tour_dismissed.connect(dismissed.append)
    wiz.reject()
    assert dismissed == [False]


def test_segmented_flow_bar_pills_and_theme_swatches_and_step_controls(tmp_path: Path, qapp):
    ctrl = _DummyController(tmp_path)
    wiz = VoxOnboardingWizard(ctrl)
    wiz.show()
    qapp.processEvents()

    # Step 1: Skip visible, Back hidden, CTA says "Get started"
    assert wiz.btn_back.isVisible() is False
    assert wiz.btn_skip.isVisible() is True
    assert wiz.btn_next.text() == "Get started"

    # Step 2: Visual swatches & segmented FlowBar edge sync
    wiz._next_step()
    assert wiz.stack.currentIndex() == 1
    assert wiz.progress_bar.value() == 2
    assert wiz.btn_back.isVisible() is True

    wiz._pick_theme("dark")
    assert ctrl.theme == "dark"
    assert wiz.btn_theme_dark.isChecked() is True
    assert wiz.btn_theme_light.isChecked() is False

    wiz._select_flow_bar_edge("bottom")
    assert ctrl.config.flow_bar_edge == "bottom"
    assert wiz.combo_edge.currentData() == "bottom"

    # Step 4: Skip hidden so only Done primary CTA appears, no tofu emoji in Speak button
    wiz._go_to_step(3, animate=False)
    assert wiz.btn_skip.isVisible() is False
    assert wiz.btn_next.text() == "Done"
    assert "🎙" not in wiz.btn_tiy_speak.text()
    assert wiz.btn_tiy_speak.text() == "Speak"

    # Centering helper clamps safely inside screen geometry
    wiz.center_on_host(None)

    wiz.prepare_force_quit()
    wiz.close()


def test_reduced_motion_respected_across_progress_and_dots(tmp_path: Path, qapp):
    ctrl = _DummyController(tmp_path)
    ctrl.config.reduced_motion = True
    wiz = VoxOnboardingWizard(ctrl)
    assert wiz._is_reduced_motion() is True
    assert wiz.progress_bar._reduced_motion is True
    assert all(dot._reduced_motion is True for dot in wiz._step_pills)
    wiz._go_to_step(2, animate=True)
    assert wiz.stack.currentIndex() == 2
    assert wiz.progress_bar.value() == 3
    assert wiz._welcome_wave_timer.isActive() is False
    wiz.prepare_force_quit()
    wiz.close()


def test_step4_live_dictation_completion_and_status_transitions(tmp_path: Path, qapp):
    ctrl = _DummyController(tmp_path)
    wiz = VoxOnboardingWizard(ctrl)
    wiz.show()
    wiz._go_to_step(3, animate=False)
    qapp.processEvents()

    assert ctrl.in_app_target is not None
    assert ctrl.in_app_target[0] is wiz.tiy_editor

    wiz._on_dictation_state_changed("listening", "")
    assert wiz.btn_tiy_speak.text() == "Stop"
    assert wiz.btn_tiy_speak.objectName() == "startBtn"

    wiz._on_dictation_interim_updated("hello world", "testing")
    assert "testing hello world" in wiz.lbl_tiy_status.text()

    wiz._on_tiy_dictation_completed("Hello from live dictation.", "VOX", "clipboard")
    assert "Hello from live dictation." in wiz.tiy_editor.toPlainText()
    assert wiz.btn_tiy_clear.isEnabled() is True

    wiz._on_dictation_state_changed("completed", "")
    assert wiz.btn_tiy_speak.text() == "Speak"
    assert wiz.btn_tiy_speak.objectName() == "fathomBtn"

    # Leaving Step 4 clears the in-app dictation target cleanly
    wiz._go_to_step(2, animate=False)
    assert ctrl.in_app_target is None

    wiz.prepare_force_quit()
    wiz.close()

