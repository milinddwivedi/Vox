"""
Comprehensive regression tests for VOX v2.5.0 (70-bug reliability, AI intelligence & M3 UX audit).
Covers key fixes across Batches 1–7.
"""

from __future__ import annotations

import hashlib
import os
import sys
import tempfile
import wave
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT_DIR = Path(__file__).resolve().parent.parent
SRC_DIR = ROOT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from PyQt6.QtWidgets import QApplication, QMessageBox

from tests.token_test_helper import TEST_DEV_PUBLIC_KEY_HEX, sign_entitlement_payload
from voxlocal.audio.meeting_recorder import MeetingRecorder
from voxlocal.calendar.unified_engine import UnifiedCalendarEngine
from voxlocal.calendar.zoom_provider import ZoomCalendarProvider
from voxlocal.core.config import AppConfig
from voxlocal.core.entitlement import EntitlementManager
from voxlocal.core.updater import UpdateManager, verify_manifest_signature
from voxlocal.storage.database import LocalDatabase
from voxlocal.ui.calendar_page import CalendarPage
from voxlocal.ui.floating_pill import DualTierFloatingPill, PillState
from voxlocal.ui.floating_widget import FloatingWidget
from voxlocal.ui.main_window import MainWindow
from voxlocal.ui.notetaker_page import NotetakerPage
from voxlocal.ui.settings_dialog import SettingsWorkspaceWidget
from voxlocal.ui.theme import show_themed_confirm
from voxlocal.ui.tray_manager import SystemTrayManager


def _ensure_qapp():
    return QApplication.instance() or QApplication([])


class _DummySignal:
    def connect(self, *_a, **_k):
        pass

    def disconnect(self, *_a, **_k):
        pass

    def emit(self, *_a, **_k):
        pass


def _make_stub_ctrl(db: LocalDatabase, config: AppConfig | None = None):
    cfg = config or AppConfig()
    noop = lambda *_a, **_k: None
    return SimpleNamespace(
        theme="light",
        db=db,
        config=cfg,
        _shutting_down=False,
        _cancel_ask_vox=False,
        _active_meeting_id=None,
        _finalizing_jobs=set(),
        meeting_state="idle",
        dictation_state="idle",
        is_meeting_recording=False,
        is_screen_recording_active=False,
        active_meeting_id=None,
        calendar_engine=None,
        call_detector=None,
        floating_pill=None,
        entitlement=None,
        history_updated=_DummySignal(),
        meeting_saved_and_transcribed=_DummySignal(),
        meeting_state_changed=_DummySignal(),
        meeting_tick=_DummySignal(),
        dictation_interim_updated=_DummySignal(),
        dictation_state_changed=_DummySignal(),
        dictation_completed=_DummySignal(),
        screen_recording_state_changed=_DummySignal(),
        theme_changed=_DummySignal(),
        entitlement_changed=_DummySignal(),
        usage_updated=_DummySignal(),
        auth_state_changed=_DummySignal(),
        auth_status_changed=_DummySignal(),
        calendar_upcoming_changed=_DummySignal(),
        calendar_accounts_changed=_DummySignal(),
        knowledge_updated=_DummySignal(),
        finalization_progress_changed=_DummySignal(),
        meeting_models_updated=_DummySignal(),
        ask_vox_citations_ready=_DummySignal(),
        ask_vox_token_streamed=_DummySignal(),
        ask_vox_stream_finished=_DummySignal(),
        ask_vox_stream_cancelled=_DummySignal(),
        ask_vox_status_changed=_DummySignal(),
        upgrade_dialog_requested=_DummySignal(),
        get_theme=lambda: "light",
        get_upcoming_calendar_meetings=lambda **_k: [],
        get_daily_calendar_pulse=lambda **_k: {"meetings": [], "summary": ""},
        list_connected_calendar_accounts=lambda: [],
        get_calendar_accounts=lambda: [],
        get_calendar_sync_health=lambda: {"state": "not_connected"},
        start_meeting_recording=noop,
        stop_meeting_recording=noop,
        pause_meeting_recording=noop,
        resume_meeting_recording=noop,
        toggle_dictation=noop,
        toggle_meeting_recording=noop,
        reprocess_meeting=noop,
        transcribe_audio_file=noop,
        query_meeting_memory=lambda *_a, **_k: {"answer": "", "citations": []},
        sync_calendar_events=noop,
        can_use_ai_summary_feature=lambda: (True, "pro", ""),
        can_use_ask_vox_feature=lambda: (True, "pro", ""),
        _is_user_signed_in=lambda: True,
        is_pro=lambda: True,
        get_account_status=lambda: {"signed_in": False, "is_pro": False, "email": "", "name": "Guest", "usage": {}},
    )


def test_1_pill_respects_prompt_on_call_vs_auto_join():
    from voxlocal.core.config import is_auto_start_calls_enabled

    _ensure_qapp()
    ctrl_prompt = SimpleNamespace(
        config=AppConfig(show_floating_icon=False, prompt_on_call=True, auto_record_calls=True),
        is_pro=lambda: True,
        entitlement=None,
    )
    assert is_auto_start_calls_enabled(ctrl_prompt.config) is False
    pill1 = DualTierFloatingPill(controller=ctrl_prompt, theme="light")
    try:
        pill1.set_pill_state(
            PillState.CARD_NOTIFICATION,
            metadata={"platform": "Microsoft Teams", "title": "Weekly Sync"},
            animated=False,
        )
        assert "Auto-joining" not in pill1.lbl_card_subtitle.text()
        assert pill1.btn_join.text() == "Join"
        assert pill1._auto_dismiss_timer.isActive()
        assert not pill1._auto_start_timer.isActive()
    finally:
        pill1.close()

    ctrl_auto = SimpleNamespace(
        config=AppConfig(show_floating_icon=False, prompt_on_call=False, auto_record_calls=True),
        is_pro=lambda: True,
        entitlement=None,
    )
    assert is_auto_start_calls_enabled(ctrl_auto.config) is True
    pill2 = DualTierFloatingPill(controller=ctrl_auto, theme="light")
    try:
        pill2.set_pill_state(
            PillState.CARD_NOTIFICATION,
            metadata={"platform": "Zoom", "title": "Design Review"},
            animated=False,
        )
        # Even when CARD_NOTIFICATION is shown, inactivity MUST NEVER auto-join
        assert "Auto-joining" not in pill2.lbl_card_subtitle.text()
        assert not pill2._auto_start_timer.isActive()
        assert pill2._auto_dismiss_timer.isActive()
    finally:
        pill2.close()


def test_2_notetaker_only_protects_live_or_finalizing_ids():
    _ensure_qapp()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        db = LocalDatabase(Path(td) / "protect.db")
        stale_mid = db.create_meeting("Crashed Stale Recording")
        db.update_meeting(stale_mid, status="recording")
        live_mid = db.create_meeting("Active Call")
        db.update_meeting(live_mid, status="recording")

        ctrl = _make_stub_ctrl(db)
        ctrl._active_meeting_id = live_mid
        ctrl._finalizing_jobs = {99}
        page = NotetakerPage(ctrl)
        try:
            protected = page._get_protected_meeting_ids()
            assert stale_mid not in protected
            assert live_mid in protected
            assert 99 in protected
        finally:
            page.teardown()
            page.close()
            db.close()


def test_3_show_themed_confirm_and_offscreen_upgrade_guard():
    _ensure_qapp()
    with patch("PyQt6.QtWidgets.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes) as spy:
        assert show_themed_confirm(None, "Confirm", "Delete item?") is True
        assert spy.call_count == 1
    with patch("PyQt6.QtWidgets.QMessageBox.question", return_value=QMessageBox.StandardButton.No):
        assert show_themed_confirm(None, "Confirm", "Delete item?") is False

    # Hidden MainWindow under offscreen skips modal dlg.exec() without hanging
    from voxlocal.core.controller import AppController

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        cfg = AppConfig(storage_dir=td)
        cfg.disable_hotkeys = True
        cfg.disable_model_preload = True
        ctrl = AppController(cfg)
        fw = FloatingWidget(ctrl, on_open_dashboard=lambda *_a, **_k: None, on_exit_app=lambda: None)
        mw = MainWindow(ctrl, floating_widget=fw, on_exit_app=lambda: None)
        try:
            with patch("voxlocal.ui.pro_upgrade_dialog.VoxProUpgradeDialog") as dlg_cls:
                mw._show_pro_upgrade_dialog("upgrade")
                assert dlg_cls.call_count == 0
                assert mw._upgrade_dialog_open is False
        finally:
            mw.close()
            fw.close()
            ctrl.shutdown()


def test_4_meeting_recorder_stop_defer_mix_behavior():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        td_p = Path(td)
        mic_wav = td_p / "mic_track.wav"
        with wave.open(str(mic_wav), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            wf.writeframes((b"\x10\x08" * 1600))

        # Synchronous mix (default for screen recording audio)
        rec_sync = MeetingRecorder()
        rec_sync._state = "paused"
        rec_sync._elapsed = 0.1
        rec_sync._out_dir = td_p
        rec_sync._mic = SimpleNamespace(path=mic_wav, close=lambda: None)
        rec_sync._drain_locked = lambda final=False: None
        rec_sync._pad_locked = lambda elapsed: None
        res_sync = rec_sync.stop(preserve_separate_tracks=True)
        assert res_sync is not None
        assert Path(res_sync.mixed_wav_path).stat().st_size > 44

        # Deferred mix (fast stop for meeting finalizer)
        td_def = td_p / "def"
        td_def.mkdir()
        mic_def = td_def / "mic_track.wav"
        with wave.open(str(mic_def), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            wf.writeframes((b"\x10\x08" * 1600))
        rec_def = MeetingRecorder()
        rec_def._state = "paused"
        rec_def._elapsed = 0.1
        rec_def._out_dir = td_def
        rec_def._mic = SimpleNamespace(path=mic_def, close=lambda: None)
        rec_def._drain_locked = lambda final=False: None
        rec_def._pad_locked = lambda elapsed: None
        res_def = rec_def.stop(preserve_separate_tracks=True, defer_mix=True)
        assert res_def is not None
        assert Path(res_def.mixed_wav_path).stat().st_size == 44


def test_5_calendar_snapshot_and_zoom_recurring_ids():
    broker = SimpleNamespace(load_credentials=lambda uid, aid: {"access_token": "tok"})
    eng = UnifiedCalendarEngine(auth_broker=broker, user_id="u1")
    eng._account_meta["zoom:persisted"] = {
        "provider_type": "zoom",
        "account_email": "me@example.com",
        "connection_state": "connected",
    }
    snap = eng._build_account_snapshot("zoom:persisted", None)
    assert snap["is_authenticated"] is True

    # Zoom occurrences without occurrence_id keep unique timestamped IDs
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        zp = ZoomCalendarProvider(auth_file_path=Path(td) / "zoom.dat")
        zp._access_token = "tok"
        zp._expires_at = datetime.now(timezone.utc).timestamp() + 3600
        zp._account_email = "u@zoom.test"
        now = datetime.now(timezone.utc)
        payload = {
            "meetings": [
                {
                    "id": 99887766,
                    "topic": "Daily Standup",
                    "type": 8,
                    "join_url": "https://zoom.us/j/99887766",
                    "occurrences": [
                        {"start_time": (now + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"), "duration": 30},
                        {"start_time": (now + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ"), "duration": 30},
                    ],
                }
            ]
        }
        with patch.object(zp, "_http_get_json_with_recovery", side_effect=[(payload, 200, None), ({"meetings": []}, 200, None)]):
            mtgs = zp.get_upcoming_meetings()
        assert len(mtgs) == 2
        assert mtgs[0].id != mtgs[1].id


def test_6_calendar_spotlight_excludes_ended_meetings():
    _ensure_qapp()
    from voxlocal.calendar.base import CalendarMeeting

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        db = LocalDatabase(Path(td) / "cal.db")
        ctrl = _make_stub_ctrl(db)
        ended_mtg = CalendarMeeting(
            id="past_1",
            title="Already Finished Meeting",
            start_time=datetime.now(timezone.utc) - timedelta(hours=3),
            end_time=datetime.now(timezone.utc) - timedelta(hours=2),
            platform="zoom",
        )
        ctrl.get_upcoming_calendar_meetings = lambda **_k: [ended_mtg]
        page = CalendarPage(ctrl)
        try:
            page.refresh()
            assert page._current_spotlight is None
            assert "No upcoming" in page.lbl_next_title.text()
        finally:
            page.close()
            db.close()


def test_7_settings_config_keys_and_profile_alignment():
    _ensure_qapp()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        cfg = AppConfig(
            storage_dir=td,
            meeting_echo_bleed_suppression=False,
            meeting_glossary_correction=False,
            transcribe_profile="max_accuracy",
        )
        db = LocalDatabase(Path(td) / "settings.db")
        ctrl = _make_stub_ctrl(db, cfg)
        sp = SettingsWorkspaceWidget(ctrl)
        try:
            assert sp.sw_echo_bleed.isChecked() is False
            assert sp.sw_glossary_norm.isChecked() is False
            assert sp.combo_profile.currentData() == "max_accuracy"
            sp.sw_echo_bleed.setChecked(True)
            assert cfg.meeting_echo_bleed_suppression is True
        finally:
            sp.teardown()
            sp.close()
            db.close()


def test_8_tray_paused_and_trial_plan_status():
    _ensure_qapp()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        db = LocalDatabase(Path(td) / "tray.db")
        ctrl = _make_stub_ctrl(db)
        ctrl.meeting_state = "paused"
        ctrl.is_meeting_recording = True  # Even when recording flag stays True during pause!
        ctrl.entitlement = SimpleNamespace(
            get_effective_entitlement=lambda: {"is_pro": False, "trial_active": True, "trial_days_remaining": 6}
        )
        tray = SystemTrayManager(
            parent_widget=None,
            controller=ctrl,
            floating_widget=None,
            on_open_tab=lambda _t: None,
            on_exit_app=lambda: None,
        )
        try:
            assert "Resume Notetaker" in tray.act_meeting_pause.text()
            assert "Notetaker Paused" in tray.act_status.text()
            assert "10-Day Trial (6d left)" in tray.act_plan.text()
        finally:
            tray.hide()
            db.close()


def test_9_updater_incomplete_transfer_and_416_retry():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        mgr = UpdateManager(current_version="2.4.3", public_key_hex=TEST_DEV_PUBLIC_KEY_HEX)
        payload = b"valid-setup-payload-bytes" * 40
        sha = hashlib.sha256(payload).hexdigest()
        manifest = {
            "version": "2.5.0",
            "sha256": sha,
            "installer_size_bytes": len(payload),
            "installer_url": "https://example.invalid/VoxLocal-Setup.exe",
        }
        raw_json = (
            '{"installer_size_bytes":' + str(len(payload))
            + ',"installer_url":"https://example.invalid/VoxLocal-Setup.exe","sha256":"' + sha + '","version":"2.5.0"}'
        )
        # Re-use sign_entitlement_payload helper? No, use ed25519_sign over canonical manifest JSON
        import base64, json
        from tests.token_test_helper import TEST_DEV_PRIVATE_KEY_HEX, ed25519_sign
        canon = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8")
        manifest["signature"] = base64.b64encode(
            ed25519_sign(canon, bytes.fromhex(TEST_DEV_PRIVATE_KEY_HEX))
        ).decode("ascii")
        assert verify_manifest_signature(manifest, TEST_DEV_PUBLIC_KEY_HEX)

        dest = Path(td) / "VoxLocal-Setup.exe"
        part = dest.with_name("VoxLocal-Setup.exe.part")
        part.write_bytes(b"stale-bad-bytes" * 3)  # existing != expected_size

        import io, urllib.error

        class _OkResp(io.BytesIO):
            def __init__(self, data: bytes):
                super().__init__(data)
                self.status = 200
                self.headers = {"Content-Length": str(len(data))}

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        calls = {"n": 0}

        def _fake_open(req, timeout=120):
            calls["n"] += 1
            if calls["n"] == 1:
                raise urllib.error.HTTPError(req.full_url, 416, "Range Not Satisfiable", {}, None)
            return _OkResp(payload)

        with patch("urllib.request.urlopen", side_effect=_fake_open):
            ok, msg = mgr.download_and_verify(manifest, dest)
        assert ok is True, msg
        assert dest.read_bytes() == payload

        # Also verify an incomplete transfer is rejected before verification
        dest2 = Path(td) / "Incomplete.exe"
        with patch("urllib.request.urlopen", side_effect=lambda req, timeout=120: _OkResp(payload[:100])):
            ok2, msg2 = mgr.download_and_verify(manifest, dest2, max_retries=1)
        assert ok2 is False
        assert "Incomplete transfer" in msg2


def test_10_entitlement_offline_expired_for_pro_after_grace():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        mgr = EntitlementManager(cache_file=Path(td) / "ent.vault", verify_key=TEST_DEV_PUBLIC_KEY_HEX)
        now_utc = datetime.now(timezone.utc)
        mgr.set_user_context("usr_pro_off", email="prouser@example.com", plan_code="pro_monthly")
        tok = sign_entitlement_payload(
            {
                "user_id": "usr_pro_off",
                "plan": "pro_monthly",
                "plan_code": "pro_monthly",
                "is_pro": True,
                "status": "active",
                "period_end_utc": (now_utc + timedelta(days=25)).isoformat(),
                "exp": int((now_utc + timedelta(days=25)).timestamp()),
            }
        )
        ok, err = mgr.save_entitlement_token(tok, expected_user_id="usr_pro_off")
        assert ok is True, err
        later = now_utc + timedelta(hours=80)  # Past 72h offline grace, sub still valid
        allowed, code, _msg = mgr.can_use_ai_summary_and_ask(signed_in=True, now_dt=later)
        assert allowed is False
        assert code == "offline_expired"
