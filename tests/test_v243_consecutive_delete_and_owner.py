"""
Regression tests for VOX v2.4.3 fixes:
1. NotetakerPage left panel keeps refreshing even when Ask VOX was cancelled (_cancel_ask_vox=True);
   only halts when controller._shutting_down=True.
2. Select All & Delete protect actively recording and finalizing meeting IDs, and delete_meeting cleans up
   rag_chunks, knowledge_sources, and finalization_jobs.
3. _on_meeting_saved resets conflicting search/folder/status filters and displays created_at dates cleanly.
4. AppController stop-and-finalize worker resurrects a missing DB row if deleted mid-recording.
5. DualTierFloatingPill clears _meeting_active on "transcribing"/"finalizing" and surfaces CARD_NOTIFICATION
   for consecutive calls instead of suppressing them behind a finishing spinner.
6. verify_and_normalize_intelligence never assigns a remote speaker's commitment to a muted local user.
"""

from __future__ import annotations

import os
import sys
import tempfile
import threading
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT_DIR = Path(__file__).resolve().parent.parent
SRC_DIR = ROOT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from PyQt6.QtCore import QObject, pyqtSignal
from PyQt6.QtWidgets import QApplication

from voxlocal.core.config import AppConfig
from voxlocal.core.controller import AppController, FinalizingJobsSet
from voxlocal.engine.intelligence_verifier import verify_and_normalize_intelligence
from voxlocal.storage.database import LocalDatabase
from voxlocal.ui.floating_pill import DualTierFloatingPill, PillState
from voxlocal.ui.notetaker_page import NotetakerPage, VoxMeetingListDelegate


def _ensure_qapp():
    return QApplication.instance() or QApplication([])


class _DummySignal:
    def connect(self, *_a, **_k):
        pass

    def emit(self, *_a, **_k):
        pass


def _make_dummy_ctrl(db: LocalDatabase, active_id=None, finalizing_ids=()):
    noop = lambda *_a, **_k: None
    ctrl = SimpleNamespace(
        theme="light",
        db=db,
        config=AppConfig(),
        _shutting_down=False,
        _cancel_ask_vox=False,
        _active_meeting_id=active_id,
        _finalizing_jobs=set(finalizing_ids),
        meeting_state="idle",
        is_meeting_recording=False,
        active_meeting_id=active_id,
        calendar_engine=None,
        call_detector=None,
        history_updated=_DummySignal(),
        meeting_saved_and_transcribed=_DummySignal(),
        meeting_state_changed=_DummySignal(),
        meeting_tick=_DummySignal(),
        calendar_upcoming_changed=_DummySignal(),
        dictation_interim_updated=_DummySignal(),
        dictation_state_changed=_DummySignal(),
        dictation_completed=_DummySignal(),
        knowledge_updated=_DummySignal(),
        finalization_progress_changed=_DummySignal(),
        ask_vox_citations_ready=_DummySignal(),
        ask_vox_token_streamed=_DummySignal(),
        ask_vox_stream_finished=_DummySignal(),
        ask_vox_stream_cancelled=_DummySignal(),
        ask_vox_status_changed=_DummySignal(),
        upgrade_dialog_requested=_DummySignal(),
        get_theme=lambda: "light",
        get_upcoming_calendar_meetings=lambda **kwargs: [],
        start_meeting_recording=noop,
        stop_meeting_recording=noop,
        pause_meeting_recording=noop,
        resume_meeting_recording=noop,
        reprocess_meeting=noop,
        transcribe_audio_file=noop,
        query_meeting_memory=lambda *a, **k: {"answer": "", "citations": []},
        get_calendar_accounts=lambda: [],
        sync_calendar_events=noop,
        can_use_ai_summary_feature=lambda: (True, "pro", ""),
        can_use_ask_vox_feature=lambda: (True, "pro", ""),
        is_pro=lambda: True,
        entitlement=None,
    )
    return ctrl


def test_left_panel_refreshes_with_cancel_ask_vox_and_resets_filters_on_save():
    _ensure_qapp()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        db = LocalDatabase(Path(td) / "left_panel.db")
        m1 = db.create_meeting("Past Meeting", source_platform="Zoom")
        db.update_meeting(m1, status="completed", duration_sec=60.0)
        m2 = db.create_meeting("Zoom Meeting", source_platform="Zoom")
        db.update_meeting(m2, status="completed", duration_sec=3281.0)

        ctrl = _make_dummy_ctrl(db)
        page = NotetakerPage(ctrl)
        try:
            # 1. _cancel_ask_vox=True MUST NOT block refresh_meetings_list!
            ctrl._cancel_ask_vox = True
            page.refresh_meetings_list(force=True)
            assert page.meetings_list.count() == 2

            # Fallback created_at date must render in subtitle when started_at is empty
            sub0 = page.meetings_list.item(0).data(VoxMeetingListDelegate.ROLE_META)["sub"]
            _month_prefixes = ("Jan ", "Feb ", "Mar ", "Apr ", "May ", "Jun ", "Jul ", "Aug ", "Sep ", "Oct ", "Nov ", "Dec ")
            assert sub0[:4].isdigit() or sub0.startswith(_month_prefixes), f"Unexpected subtitle without date: {sub0!r}"

            # 2. _shutting_down=True SHOULD short-circuit refresh
            ctrl._shutting_down = True
            db.delete_meeting(m1)
            page.refresh_meetings_list(force=True)
            assert page.meetings_list.count() == 2
            ctrl._shutting_down = False

            # 3. Active search filter hiding new meeting resets automatically on _on_meeting_saved
            page.txt_search.setText("nonexistent_filter_term")
            page.refresh_meetings_list(force=True)
            assert page.meetings_list.count() == 0
            page._on_meeting_saved(m2)
            assert page.txt_search.text() == ""
            assert page.meetings_list.count() == 1
            assert page.meetings_list.item(0).data(256) == m2  # Qt.ItemDataRole.UserRole == 256
        finally:
            page.teardown()
            page.close()
            db.close()


def test_delete_protection_while_recording_and_orphan_cleanup():
    _ensure_qapp()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        db = LocalDatabase(Path(td) / "delete_guard.db")
        old_id = db.create_meeting("Old Completed Sync", source_platform="Zoom")
        db.update_meeting(old_id, status="completed", duration_sec=120.0)
        with db._connect() as conn:
            conn.execute(
                "INSERT INTO finalization_jobs (meeting_id, state, created_at, updated_at) VALUES (?, 'COMPLETED', datetime('now'), datetime('now'))",
                (old_id,),
            )
            conn.commit()

        rec_id = db.create_meeting("Live Zoom Call", source_platform="Zoom")
        db.update_meeting(rec_id, status="recording")

        ctrl = _make_dummy_ctrl(db, active_id=rec_id, finalizing_ids=())
        page = NotetakerPage(ctrl)
        try:
            page.refresh_meetings_list(force=True)
            assert page.meetings_list.count() == 2

            # Select All must exclude actively recording rec_id
            page._toggle_multi_select_mode(True)
            page._toggle_select_all_meetings()
            assert old_id in page._checked_meeting_ids
            assert rec_id not in page._checked_meeting_ids

            # Attempting to delete only rec_id is refused without confirmation
            with patch("voxlocal.ui.notetaker_page.show_themed_confirm", return_value=True) as dlg_spy:
                ok_rec = page._delete_meetings([rec_id])
                assert ok_rec is False
                assert dlg_spy.call_count == 0
                assert db.get_meeting(rec_id) is not None

            # Deleting old_id cleans up meetings + finalization_jobs
            with patch("voxlocal.ui.notetaker_page.show_themed_confirm", return_value=True):
                ok_old = page._delete_meetings([old_id, rec_id])
                assert ok_old is True
                assert db.get_meeting(old_id) is None
                assert db.get_meeting(rec_id) is not None
                with db._connect() as conn:
                    fj_left = conn.execute("SELECT count(*) FROM finalization_jobs WHERE meeting_id=?", (old_id,)).fetchone()[0]
                    assert fj_left == 0
        finally:
            page.teardown()
            page.close()
            db.close()


def test_stop_worker_resurrects_deleted_meeting_row():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        td_p = Path(td)
        db = LocalDatabase(td_p / "resurrect.db")
        wav_p = td_p / "rec.wav"
        with wave.open(str(wav_p), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            wf.writeframes(b"\x00\x00" * 16000)

        ctrl = AppController.__new__(AppController)
        QObject.__init__(ctrl)
        ctrl._state_lock = threading.RLock()
        ctrl.db = db
        ctrl.config = AppConfig(storage_dir=str(td_p))
        ctrl._capture_state = "recording"
        deleted_mid = db.create_meeting("Deleted Mid-Call Zoom", source_platform="Zoom")
        db.delete_meeting(deleted_mid)  # simulate missing row before stop
        ctrl._active_meeting_id = deleted_mid
        ctrl._active_meeting_title = "Rescued Zoom Meeting"
        ctrl._active_meeting_platform = "Zoom"
        ctrl._active_meeting_target_hwnd = None
        ctrl._active_meeting_pid = None
        ctrl._active_meeting_session_id = ""
        ctrl._manual_target_lost_since = None
        ctrl._active_meeting_diarizer = None
        ctrl._active_meeting_calendar_event_id = ""
        ctrl._active_meeting_calendar_join_url = ""
        ctrl._active_meeting_calendar_attendees = ""
        ctrl._active_meeting_calendar_organizer = ""
        ctrl._active_meeting_calendar_provider = ""
        ctrl._active_meeting_calendar_account_id = ""
        ctrl._prepared_calendar_meeting = None
        ctrl._meeting_prompt_popup = None
        ctrl._meeting_video_recorder = None
        ctrl._pending_video_bind = False
        ctrl._pending_video_folder = None
        ctrl.streaming_transcriber = None
        ctrl.call_detector = SimpleNamespace(end_active_session_immediately=lambda: None)
        ctrl._finalizing_jobs = FinalizingJobsSet()
        ctrl.set_meeting_lifecycle_state = lambda *a, **k: None
        ctrl.meeting_state_changed = SimpleNamespace(emit=lambda *a, **k: None)
        ctrl.meeting_saved_and_transcribed = SimpleNamespace(emit=lambda *a, **k: None)
        ctrl.notification_requested = SimpleNamespace(emit=lambda *a, **k: None)
        enqueued = []
        ctrl._enqueue_finalization_job = lambda mid, res, vp="", **kw: enqueued.append({"meeting_id": mid, "result": res, "video_path": vp})
        ctrl.meeting_recorder = SimpleNamespace(
            is_recording=False,
            stop=lambda preserve_separate_tracks=True: SimpleNamespace(
                duration_sec=12.0,
                mixed_wav_path=str(wav_p),
                mic_wav_path="",
                sys_wav_path="",
                mic_device_name="Mic",
                loopback_device_name="Speaker",
                audio_health={},
            ),
        )

        # Run stop_meeting_recording and wait briefly for background stop thread
        with patch("voxlocal.core.controller.threading.Thread") as mock_th:
            def _run_inline(target=None, **_k):
                return SimpleNamespace(start=target)
            mock_th.side_effect = _run_inline
            ctrl.stop_meeting_recording()

        assert len(enqueued) == 1
        new_mid = enqueued[0]["meeting_id"]
        assert new_mid != deleted_mid
        row = db.get_meeting(new_mid)
        assert row is not None
        assert row["title"] == "Rescued Zoom Meeting"
        db.close()


def test_floating_pill_allows_consecutive_call_during_finishing():
    _ensure_qapp()
    ctrl = SimpleNamespace(
        config=AppConfig(show_floating_icon=False, prompt_on_call=True),
        is_pro=lambda: True,
        entitlement=None,
    )
    pill = DualTierFloatingPill(controller=ctrl, theme="light")
    try:
        pill.set_pill_state(PillState.ACTIVE_RECORDING, animated=False)
        assert pill._meeting_active is True

        # Meeting 1 ends & moves to background transcription ("transcribing" / "finalizing")
        pill._on_controller_meeting_state("transcribing", "Stage 2/5: Transcribing...")
        assert pill._meeting_active is False

        # Consecutive Meeting 2 arrives on Microsoft Teams immediately after!
        pill._on_controller_call_detected("Microsoft Teams", "Account Mgmt Call")
        assert pill._state == PillState.CARD_NOTIFICATION

        # Subsequent background finalization progress messages MUST NOT clobber CARD_NOTIFICATION
        pill._on_controller_meeting_state("transcribing", "Stage 3/5: Verifying...")
        assert pill._state == PillState.CARD_NOTIFICATION
        assert pill._meeting_active is False
    finally:
        pill.close()


def test_verifier_never_assigns_muted_user_to_remote_commitment():
    segments = [
        {"start_time": 300.0, "end_time": 310.0, "speaker": "Speaker 1", "text": "The user list, I will be updating this pretty soon. Maybe by the end of today."},
        {"start_time": 315.0, "end_time": 325.0, "speaker": "Speaker 6", "text": "Everything up until here looks good."},
    ]
    raw_mom = {
        "brief_summary": "Reviewed user list.",
        "detailed_summary": "Reviewed user list and moved to colors.",
        "action_items": [
            {
                "description": "Update user list by end of day.",
                "owner": "Milind Krishna Dwivedi",
                "due_date": "today",
                "evidence_quote": "I will be updating this pretty soon. Maybe by the end of today.",
                "timestamp_str": "05:00",
            }
        ],
        "decisions": [],
        "risks": [],
        "open_questions": [],
    }
    verified, report = verify_and_normalize_intelligence(
        raw_mom,
        segments,
        meeting_timestamp="2026-12-01 21:32:44",
        local_user_name="Milind Krishna Dwivedi",
    )
    assert verified["action_items"][0]["owner"] is None
    assert report["owner_downgrades"] >= 1
