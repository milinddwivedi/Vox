"""Regression tests for VOX v2.16.1:
- Active-meeting deduplication in VoxContextualMeetingPanel and VoxUpcomingNotesPopover
- Zero horizontal clipping on Style chips & Scratchpad button in VoxContextualMeetingPanel
- Back-to-back calendar switch CARD_NOTIFICATION during active recording (<=5m & start)
- Post-stop imminent next-meeting prompt & recently-started meeting visibility when idle
- Seamless calendar-meeting switch wiring (popover + card -> controller.switch_to_meeting)
- Teams Chat Hub -> Call Stage HWND rebind syncing CallDetector without false self-switch
- Platform-hint guard preventing Zoom/Teams calendar start from hijacking another app's hub
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from voxlocal.audio.call_detector import CallDetector, MeetingSessionInfo
from voxlocal.calendar.base import CalendarMeeting
from voxlocal.calendar.calendar_manager import CalendarAlertEvaluator
from voxlocal.calendar.unified_engine import is_calendar_meeting_same_as_active
from voxlocal.core.config import AppConfig
from voxlocal.core.controller import AppController
from voxlocal.ui.floating_pill import (
    PillState,
    VoxContextualMeetingPanel,
    VoxFlowBar,
    VoxUpcomingNotesPopover,
)
from voxlocal.video.meeting_capture import MeetingSourceDescriptor, resolve_meeting_source


class _StubCalendar:
    def __init__(self, items):
        self._items = list(items)

    def get_upcoming_meetings(self, limit=None):
        return list(self._items)

    def get_sync_health_summary(self):
        return {"state": "healthy", "connected_accounts": 1}


def _make_stub_controller(meetings=None, capture_state="recording"):
    now = datetime.now(timezone.utc)
    ctrl = SimpleNamespace(
        _capture_state=capture_state,
        _active_meeting_title="Account Mgmt Call",
        _active_meeting_platform="teams",
        _active_meeting_calendar_event_id="ev-acct-mgmt",
        _active_meeting_calendar_join_url="https://teams.microsoft.com/l/meetup-join/19%3ameeting_acct123%40thread.v2/0",
        _active_meeting_scheduled_start_at=(now - timedelta(minutes=10)).isoformat(),
        calendar_engine=_StubCalendar(meetings or []),
        calendar_manager=None,
        config=SimpleNamespace(
            theme="dark",
            ptt_hotkey="ctrl+win",
            scratchpad_in_flow_bar=True,
            reduced_motion=True,
            reminder_muted_until=0.0,
        ),
        switch_to_meeting=MagicMock(return_value=(True, "Switched")),
        start_meeting_from_calendar=MagicMock(return_value=(True, "Started")),
        dismiss_calendar_reminder=MagicMock(),
        snooze_calendar_reminder=MagicMock(),
        is_calendar_reminder_suppressed=MagicMock(return_value=False),
        dismiss_call_prompt=MagicMock(),
        call_detector=MagicMock(),
    )
    return ctrl


def test_active_meeting_identity_matcher_excludes_current_preserves_tomorrow_recurring():
    now = datetime.now(timezone.utc)
    active_start = now - timedelta(minutes=10)
    join_url = "https://teams.microsoft.com/l/meetup-join/19%3ameeting_acct123%40thread.v2/0"

    same_today = CalendarMeeting(
        id="ev-acct-mgmt",
        title="Account Mgmt Call",
        start_time=active_start,
        end_time=now + timedelta(minutes=35),
        platform="teams",
        join_url=join_url,
    )
    same_today_mirror = CalendarMeeting(
        id="ev-acct-mgmt-mirror",
        title="Account Mgmt Call",
        start_time=active_start,
        end_time=now + timedelta(minutes=35),
        platform="teams",
        join_url=join_url + "?context=abc",
    )
    tomorrow_recurring = CalendarMeeting(
        id="ev-acct-mgmt-tomorrow",
        title="Account Mgmt Call",
        start_time=active_start + timedelta(days=1),
        end_time=now + timedelta(days=1, minutes=35),
        platform="teams",
        join_url=join_url,
    )
    overlapping_other = CalendarMeeting(
        id="ev-other-overlap",
        title="Client Escalation Sync",
        start_time=active_start,
        end_time=now + timedelta(minutes=25),
        platform="zoom",
        join_url="https://zoom.us/j/98765432100",
    )

    kwargs = dict(
        active_event_id="ev-acct-mgmt",
        active_join_url=join_url,
        active_title="Account Mgmt Call",
        active_scheduled_start_at=active_start.isoformat(),
        now_utc=now,
    )
    assert is_calendar_meeting_same_as_active(same_today, **kwargs) is True
    assert is_calendar_meeting_same_as_active(same_today_mirror, **kwargs) is True
    assert is_calendar_meeting_same_as_active(tomorrow_recurring, **kwargs) is False
    assert is_calendar_meeting_same_as_active(overlapping_other, **kwargs) is False

    # Fallback match by title only when started manually without calendar_event_id
    assert is_calendar_meeting_same_as_active(
        same_today,
        active_title="Account Mgmt Call",
        now_utc=now,
    ) is True
    assert is_calendar_meeting_same_as_active(
        tomorrow_recurring,
        active_title="Account Mgmt Call",
        now_utc=now,
    ) is False


def test_contextual_panel_deduplicates_active_shows_upcoming_and_zero_clipping(qapp):
    now = datetime.now(timezone.utc)
    m_active = CalendarMeeting(
        id="ev-acct-mgmt",
        title="Account Mgmt Call",
        start_time=now - timedelta(minutes=10),
        end_time=now + timedelta(minutes=35),
        platform="teams",
        join_url="https://teams.microsoft.com/l/meetup-join/19%3ameeting_acct123%40thread.v2/0",
    )
    m_next1 = CalendarMeeting(
        id="ev-loeffler",
        title="Loeffler Randall x WFX",
        start_time=now + timedelta(minutes=45),
        end_time=now + timedelta(minutes=105),
        platform="teams",
        join_url="https://teams.microsoft.com/l/meetup-join/19%3ameeting_loeffler%40thread.v2/0",
    )
    m_next2 = CalendarMeeting(
        id="ev-laligne",
        title="INTERNAL - La Ligne - Article coding",
        start_time=now + timedelta(minutes=50),
        end_time=now + timedelta(minutes=80),
        platform="zoom",
        join_url="https://zoom.us/j/98765432100",
    )

    ctrl = _make_stub_controller([m_active, m_next1, m_next2], capture_state="recording")
    panel = VoxContextualMeetingPanel(controller=ctrl)
    try:
        panel.update_meeting_data(
            is_recording=True,
            active_title="Account Mgmt Call",
            elapsed_str="10:15",
            platform="teams",
        )
        panel.show()
        qapp.processEvents()

        # Active meeting must NEVER appear as an upcoming Switch candidate
        shown_ids = [m.id for m in panel._upcoming_meetings]
        assert "ev-acct-mgmt" not in shown_ids
        assert shown_ids == ["ev-loeffler", "ev-laligne"]
        assert "Loeffler Randall" in panel.lbl_up_title.text()
        assert panel.btn_join_up.text() == "Join && Switch"
        assert len(panel._extra_upcoming_rows) == 1

        # Geometry check: Scratchpad & all Style chips must fit cleanly inside card without clipping
        card_r = panel.card.rect()
        sp_g = panel.btn_sp_ftr.geometry()
        assert sp_g.right() <= card_r.right() - 8, f"Scratchpad clipped: {sp_g} vs {card_r}"
        assert sp_g.width() >= panel.btn_sp_ftr.sizeHint().width()
        for chip in panel.style_chips:
            cg = chip.geometry()
            assert cg.right() < sp_g.left(), f"Chip overlaps Scratchpad: {cg} vs {sp_g}"

        # When ONLY the active recording exists on calendar -> show clean empty state, NEVER self-Switch
        ctrl.calendar_engine = _StubCalendar([m_active])
        panel.update_meeting_data(
            is_recording=True,
            active_title="Account Mgmt Call",
            elapsed_str="10:20",
            platform="teams",
        )
        qapp.processEvents()
        assert panel._upcoming_meeting is None
        assert panel.lbl_up_title.text() == "No other upcoming meetings"
        assert panel.btn_join_up.text() == "Calendar"
        assert len(panel._extra_upcoming_rows) == 0
    finally:
        panel.close()


def test_upcoming_popover_deduplicates_active_meeting_and_uses_switch_cta(qapp):
    now = datetime.now(timezone.utc)
    m_active = CalendarMeeting(
        id="ev-acct-mgmt",
        title="Account Mgmt Call",
        start_time=now - timedelta(minutes=10),
        end_time=now + timedelta(minutes=35),
        platform="teams",
        join_url="https://teams.microsoft.com/l/meetup-join/19%3ameeting_acct123%40thread.v2/0",
    )
    m_next = CalendarMeeting(
        id="ev-next",
        title="Architecture Review",
        start_time=now + timedelta(minutes=25),
        end_time=now + timedelta(minutes=55),
        platform="zoom",
        join_url="https://zoom.us/j/11223344556",
    )
    ctrl = _make_stub_controller([m_active, m_next], capture_state="recording")
    pop = VoxUpcomingNotesPopover(controller=ctrl)
    try:
        from PyQt6.QtCore import QRect
        pop.refresh_and_position(QRect(400, 700, 72, 30), "bottom")
        qapp.processEvents()
        assert [m.id for m in pop._meetings] == ["ev-next"]
        assert "Architecture Review" in pop.lbl_title.text()
        assert pop.btn_start.text() == "Join && Switch"
    finally:
        pop.close()


def test_popover_and_card_switch_route_calendar_meeting_to_switch_to_meeting(qapp):
    now = datetime.now(timezone.utc)
    m_next = CalendarMeeting(
        id="ev-next",
        title="Loeffler Randall x WFX",
        start_time=now + timedelta(minutes=2),
        end_time=now + timedelta(minutes=62),
        platform="teams",
        join_url="https://teams.microsoft.com/l/meetup-join/19%3ameeting_loeffler%40thread.v2/0",
    )
    ctrl = _make_stub_controller([m_next], capture_state="recording")
    pill = VoxFlowBar(controller=ctrl, theme="dark")
    try:
        # 1. Clicking Switch from contextual panel calls switch_to_meeting(calendar_meeting=m_next)
        pill._on_start_notes_from_popover(m_next)
        ctrl.switch_to_meeting.assert_called_once()
        kw = ctrl.switch_to_meeting.call_args.kwargs
        assert kw["calendar_meeting"] is m_next
        assert kw["new_title"] == "Loeffler Randall x WFX"
        ctrl.start_meeting_from_calendar.assert_not_called()

        # 2. Clicking Switch on CARD_NOTIFICATION also passes calendar_meeting
        ctrl.switch_to_meeting.reset_mock()
        pill._meeting_active = True
        pill._state = PillState.ACTIVE_RECORDING
        pill.set_pill_state(
            PillState.CARD_NOTIFICATION,
            metadata={
                "title": m_next.title,
                "platform": "teams",
                "minutes_until_start": 2,
                "alert_type": "5min",
                "source": "calendar",
                "is_switch": True,
                "calendar_meeting": m_next,
            },
            animated=False,
        )
        assert pill.btn_join.text() == "Switch"
        assert pill.lbl_card_subtitle.text() == "Up next in 2m • Switch call"
        pill.btn_join.click()
        ctrl.switch_to_meeting.assert_called_once()
        assert ctrl.switch_to_meeting.call_args.kwargs["calendar_meeting"] is m_next
    finally:
        pill.close()


def test_back_to_back_calendar_alert_and_switch_lifecycle_on_real_controller(qapp, tmp_path):
    cfg = AppConfig()
    cfg.storage_dir = str(tmp_path)
    cfg.disable_hotkeys = True
    ctrl = AppController(cfg)
    pill = VoxFlowBar(controller=ctrl, theme="dark")
    ctrl.floating_pill = pill

    now = datetime.now(timezone.utc)
    m_strata = CalendarMeeting(
        id="ev-strata",
        title="STRATA x WFX - Implementation & Planning",
        start_time=now - timedelta(minutes=57),
        end_time=now + timedelta(minutes=3),
        platform="zoom",
        join_url="https://zoom.us/j/55511122233",
    )
    m_acct = CalendarMeeting(
        id="ev-acct",
        title="Account Mgmt Call",
        start_time=now + timedelta(minutes=3),
        end_time=now + timedelta(minutes=48),
        platform="teams",
        join_url="https://teams.microsoft.com/l/meetup-join/19%3ameeting_acct999%40thread.v2/0",
    )

    try:
        with patch.object(ctrl.meeting_recorder, "start", return_value=(True, "Started")), \
             patch.object(ctrl.meeting_recorder, "stop", return_value=SimpleNamespace(duration_sec=12.0)), \
             patch("webbrowser.open") as mock_open, \
             patch("voxlocal.video.meeting_capture.resolve_meeting_source", return_value=None):

            ok, _ = ctrl.start_meeting_from_calendar(m_strata)
            assert ok is True
            assert ctrl._capture_state == "recording"
            pill.set_pill_state(PillState.ACTIVE_RECORDING, animated=False)
            id_a = ctrl._active_meeting_id

            # 1. Distant 15m alert for Call B stays quiet while Call A is recording
            ctrl._on_calendar_meeting_alert(m_acct, 12, "15min")
            assert pill.pill_state == PillState.ACTIVE_RECORDING

            # 2. Alert for Call A itself is strictly suppressed
            ctrl._on_calendar_meeting_alert(m_strata, 0, "start")
            assert pill.pill_state == PillState.ACTIVE_RECORDING

            # 3. Imminent 3m alert for DIFFERENT Call B surfaces Switch CARD_NOTIFICATION!
            ctrl._on_calendar_meeting_alert(m_acct, 3, "5min")
            assert pill.pill_state == PillState.CARD_NOTIFICATION
            assert pill.btn_join.text() == "Switch"
            assert "Up next in 3m" in pill.lbl_card_subtitle.text()

            # 4. Self-switch guard: switching to Call A while recording Call A is a safe no-op
            ok_self, msg_self = ctrl.switch_to_meeting(calendar_meeting=m_strata)
            assert ok_self is True
            assert "already recording" in msg_self.lower()
            assert ctrl._active_meeting_id == id_a

            # 5. Switching to Call B cleanly finalizes Call A, opens Call B's join link, and binds Call B metadata!
            mock_open.reset_mock()
            ok_sw, _ = ctrl.switch_to_meeting(calendar_meeting=m_acct)
            assert ok_sw is True
            assert ctrl._active_meeting_id != id_a
            assert ctrl._active_meeting_calendar_event_id == "ev-acct"
            assert ctrl._active_meeting_title == "Account Mgmt Call"
            mock_open.assert_called_once_with(m_acct.join_url)

            # 6. Dictation protection: LISTENING state is never interrupted by calendar alerts
            m_later = CalendarMeeting(
                id="ev-later",
                title="Loeffler Randall x WFX",
                start_time=now + timedelta(minutes=2),
                end_time=now + timedelta(minutes=62),
                platform="teams",
            )
            pill._state = PillState.LISTENING
            ctrl._on_calendar_meeting_alert(m_later, 2, "5min")
            assert pill._state == PillState.LISTENING

            ctrl.stop_meeting_recording()
    finally:
        pill.close()


def test_post_stop_imminent_next_meeting_prompt_and_start_time_evaluator(qapp, tmp_path):
    cfg = AppConfig()
    cfg.storage_dir = str(tmp_path)
    cfg.disable_hotkeys = True
    ctrl = AppController(cfg)
    pill = VoxFlowBar(controller=ctrl, theme="dark")
    ctrl.floating_pill = pill

    now = datetime.now(timezone.utc)
    m_strata = CalendarMeeting(
        id="ev-strata",
        title="STRATA x WFX",
        start_time=now - timedelta(minutes=60),
        end_time=now + timedelta(minutes=1),
        platform="zoom",
    )
    # Account Mgmt Call started 12 seconds ago (exact 22:30:12 forensic scenario!)
    m_acct = CalendarMeeting(
        id="ev-acct",
        title="Account Mgmt Call",
        start_time=now - timedelta(seconds=12),
        end_time=now + timedelta(minutes=45),
        platform="teams",
        join_url="https://teams.microsoft.com/l/meetup-join/19%3ameeting_acct%40thread.v2/0",
    )
    ctrl.calendar_engine = _StubCalendar([m_strata, m_acct])

    try:
        # 1. CalendarAlertEvaluator emits a deduplicated "start" alert at -12 seconds
        ev = CalendarAlertEvaluator()
        alerts1 = ev.evaluate_meeting_alerts([m_acct], current_time=now)
        assert len(alerts1) == 1
        assert alerts1[0]["alert_type"] == "start"
        assert alerts1[0]["minutes_until_start"] == 0
        assert ev.evaluate_meeting_alerts([m_acct], current_time=now) == []

        # 2. After stopping STRATA, post-stop hook immediately surfaces Account Mgmt Call (NOT STRATA!)
        surfaced = ctrl._maybe_surface_next_meeting_after_stop(
            stopped_event_id="ev-strata",
            stopped_title="STRATA x WFX",
            now_utc=now,
        )
        assert surfaced is m_acct
        assert pill.pill_state == PillState.CARD_NOTIFICATION
        assert "Account Mgmt Call" in pill.lbl_card_title.text()

        # 3. Dismissing Account Mgmt Call prevents post-stop hook from ever re-surfacing it
        pill.dismiss_notification()
        assert pill.pill_state == PillState.RESTING
        surfaced_again = ctrl._maybe_surface_next_meeting_after_stop(
            stopped_event_id="ev-strata",
            stopped_title="STRATA x WFX",
            now_utc=now,
        )
        assert surfaced_again is None
        assert pill.pill_state == PillState.RESTING

        # 4. Idle _on_calendar_upcoming_changed includes recently-started (-12s) meeting as "Live now"
        m_live_fresh = CalendarMeeting(
            id="ev-fresh-live",
            title="Design Sync",
            start_time=now - timedelta(seconds=90),
            end_time=now + timedelta(minutes=28),
            platform="meet",
        )
        pill._on_calendar_upcoming_changed([m_live_fresh])
        assert pill.pill_state == PillState.MINI_MEETING
        assert pill.lbl_countdown_timer.text() == "Live now"
    finally:
        pill.close()


def test_teams_rebind_syncs_call_detector_and_suppresses_false_self_switch(qapp, tmp_path):
    cfg = AppConfig()
    cfg.storage_dir = str(tmp_path)
    cfg.disable_hotkeys = True
    ctrl = AppController(cfg)
    pill = VoxFlowBar(controller=ctrl, theme="dark")
    ctrl.floating_pill = pill

    try:
        # Set up active recording on Teams (initially bound to Chat HWND 655426)
        ctrl._capture_state = "recording"
        ctrl._active_meeting_title = "Account Mgmt Call"
        ctrl._active_meeting_platform = "Microsoft Teams"
        ctrl._active_meeting_target_hwnd = 655426
        ctrl._active_meeting_pid = 14200
        ctrl._meeting_started_at = time.time() - 2.0

        det = CallDetector()
        det.active_session = MeetingSessionInfo(
            session_id="microsoft_teams_accountmgmtcall_655426_1",
            platform="Microsoft Teams",
            window_title="Chat | Cut ticket Update | Microsoft Teams",
            clean_title="Account Mgmt Call",
            window_hwnd=655426,
            bounds=(0, 0, 1920, 1080),
            mic_active=True,
            pid=14200,
            is_call_stage=False,
        )
        ctrl.call_detector = det
        ctrl._meeting_mute_guard = MagicMock()

        # 1. Video source rebounds to real Teams Call Stage HWND 1246716 -> must sync CallDetector & controller!
        rebound_desc = MeetingSourceDescriptor(
            provider_id="teams_desktop",
            platform_name="Microsoft Teams",
            hwnd=1246716,
            pid=14200,
            process_name="ms-teams.exe",
            class_name="TeamsWebView",
            window_title="Meeting join | Microsoft Teams meeting | Microsoft Teams",
            bounds=(0, 0, 1920, 1080),
            is_call_stage=True,
        )
        ctrl._meeting_video_recorder = SimpleNamespace(source_descriptor=rebound_desc)
        ctrl._on_video_source_state_changed("rebound_to_teams_call_stage", "Rebound")

        assert ctrl._active_meeting_target_hwnd == 1246716
        assert det.active_session.window_hwnd == 1246716
        assert det.active_session.is_call_stage is True
        ctrl._meeting_mute_guard.update_target.assert_called_once_with(
            hwnd=1246716, platform="Microsoft Teams", pid=14200
        )

        # 2. Even if CallDetector emits 'started' for same meeting on new HWND -> suppress self-switch & rebind!
        ctrl._active_meeting_target_hwnd = 655426
        same_sess = MeetingSessionInfo(
            session_id="microsoft_teams_accountmgmtcall_1246716_2",
            platform="Microsoft Teams",
            window_title="Account Mgmt Call | Microsoft Teams",
            clean_title="Account Mgmt Call",
            window_hwnd=1246716,
            bounds=(0, 0, 1920, 1080),
            mic_active=True,
            pid=14200,
            is_call_stage=True,
        )
        det.active_session = same_sess
        with patch.object(det, "poll", return_value="started"), \
             patch.object(ctrl, "show_meeting_prompt_popup") as mock_popup:
            ctrl._poll_call_detector_impl()
            mock_popup.assert_not_called()
            assert ctrl._active_meeting_target_hwnd == 1246716

        # 3. Genuine DIFFERENT consecutive call on Teams STILL triggers Switch popup!
        diff_sess = MeetingSessionInfo(
            session_id="microsoft_teams_loefflerrandall_999999_3",
            platform="Microsoft Teams",
            window_title="Loeffler Randall x WFX | Microsoft Teams",
            clean_title="Loeffler Randall x WFX",
            window_hwnd=999999,
            bounds=(0, 0, 1920, 1080),
            mic_active=True,
            pid=14200,
            is_call_stage=True,
        )
        det.active_session = diff_sess
        with patch.object(det, "poll", return_value="started"), \
             patch.object(ctrl, "show_meeting_prompt_popup") as mock_popup:
            ctrl._poll_call_detector_impl()
            mock_popup.assert_called_once()
    finally:
        ctrl._capture_state = "idle"
        pill.close()


def test_platform_hint_prevents_hijacking_unrelated_or_chat_hub_window():
    teams_chat_hub = MeetingSourceDescriptor(
        provider_id="teams_desktop",
        platform_name="Microsoft Teams",
        hwnd=655426,
        pid=14200,
        process_name="ms-teams.exe",
        class_name="TeamsWebView",
        window_title="Chat | Cut ticket Update | Microsoft Teams",
        bounds=(0, 0, 1920, 1020),
        score=20,
        is_call_stage=False,
    )
    teams_call_stage = MeetingSourceDescriptor(
        provider_id="teams_desktop",
        platform_name="Microsoft Teams",
        hwnd=1246716,
        pid=14200,
        process_name="ms-teams.exe",
        class_name="TeamsWebView",
        window_title="Account Mgmt Call | Microsoft Teams",
        bounds=(0, 0, 1920, 1020),
        score=250,
        is_call_stage=True,
    )

    with patch("voxlocal.video.meeting_capture.discover_meeting_sources", return_value=[teams_chat_hub]):
        # Starting a Zoom calendar meeting before Zoom opens must NOT hijack Teams Chat Hub
        assert resolve_meeting_source(platform_hint="zoom") is None
        # Starting a Teams calendar meeting before Teams Call Stage opens must NOT bind Teams Chat Hub
        assert resolve_meeting_source(platform_hint="teams") is None

    with patch("voxlocal.video.meeting_capture.discover_meeting_sources", return_value=[teams_call_stage, teams_chat_hub]):
        # Starting a Zoom meeting while Teams call is open still returns None (wait for Zoom)
        assert resolve_meeting_source(platform_hint="zoom") is None
        # Starting a Teams meeting binds the real Teams Call Stage
        resolved = resolve_meeting_source(platform_hint="teams")
        assert resolved is not None and resolved.hwnd == 1246716
