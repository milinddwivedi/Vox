"""
Regression tests for VOX v2.12.1:
Floating bar upcoming meeting reminder dominant dismiss & per-meeting snooze.

Covers:
1. Dismissing/closing an upcoming meeting popup (15m / 5m) NEVER allows it to re-pop on
   subsequent 60s calendar sync polls, ICS ID changes, or 5-minute imminent alerts.
2. Recurring meeting occurrence isolation: dismissing today's standup never suppresses
   tomorrow's standup or a different upcoming meeting.
3. Snoozing suppresses all automatic popups (60s sync polls + 5m alerts) until the exact
   snooze wake time, survives unrelated live calls ending, and pops up CARD_NOTIFICATION
   right at the snoozed time with fresh remaining minutes.
4. Dominant Dismiss cancels/overrides any active snooze and auto-dismiss after snooze
   permanently suppresses further popups.
5. Snooze wakeup politely defers during active voice dictation (`LISTENING`) and drops
   silently if the meeting was cancelled or already ended.
6. Smart context-aware Snooze menu options (`5m`, `10m`, `2 min before start`, `at start time`).
7. Clicking `Join` marks the calendar reminder consumed so stopping recording early never re-pops it.
"""

from __future__ import annotations

import os
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from PyQt6.QtWidgets import QApplication

from voxlocal.calendar.base import CalendarMeeting, build_calendar_reminder_keys
from voxlocal.core.config import AppConfig
from voxlocal.core.controller import AppController
from voxlocal.ui.floating_pill import PillState, VoxFlowBar


@pytest.fixture
def qapp():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _make_stub_controller():
    ctrl = SimpleNamespace(
        config=AppConfig(show_floating_icon=False, auto_record_calls=False, prompt_on_call=True),
        _capture_state="idle",
        _dismissed_call_keys=set(),
        _dismissed_call_hwnds=set(),
        _dismissed_calendar_keys=set(),
        _snoozed_calendar_until={},
        floating_pill=None,
        join_calls=[],
    )
    ctrl.start_meeting_from_calendar = lambda mtg: (ctrl.join_calls.append(mtg), (True, "ok"))[1]
    ctrl.dismiss_calendar_reminder = lambda mtg: AppController.dismiss_calendar_reminder(ctrl, mtg)
    ctrl.snooze_calendar_reminder = lambda mtg, wake: AppController.snooze_calendar_reminder(ctrl, mtg, wake)
    ctrl.clear_calendar_snooze = lambda mtg: AppController.clear_calendar_snooze(ctrl, mtg)
    ctrl.is_calendar_reminder_suppressed = lambda mtg, now_ts=None: AppController.is_calendar_reminder_suppressed(ctrl, mtg, now_ts=now_ts)
    ctrl._on_calendar_meeting_alert = lambda mtg, mins, atype: AppController._on_calendar_meeting_alert(ctrl, mtg, mins, atype)
    return ctrl


def test_dismissing_15m_meeting_never_repops_across_syncs_ics_id_change_or_5m_alert(qapp):
    ctrl = _make_stub_controller()
    pill = VoxFlowBar(controller=ctrl, theme="dark")
    ctrl.floating_pill = pill
    try:
        now = datetime.now(timezone.utc)
        mtg = CalendarMeeting(
            id="ics-ev-101",
            title="Strata - WFX Meeting",
            start_time=now + timedelta(minutes=14),
            end_time=now + timedelta(minutes=44),
            platform="teams",
            join_url="https://teams.microsoft.com/l/meetup-join/strata",
        )

        # 1. Calendar poll surfaces MINI_MEETING 14 minutes before start
        pill._on_calendar_upcoming_changed([mtg])
        assert pill.pill_state == PillState.MINI_MEETING

        # 2. User hovers MINI_MEETING -> expands to CARD_NOTIFICATION, then clicks X (Dismiss)
        pill.enterEvent(None)
        assert pill.pill_state == PillState.CARD_NOTIFICATION
        pill.btn_card_dismiss.click()
        qapp.processEvents()
        assert pill.pill_state == PillState.RESTING

        # 3. Simulate hover leave after closing -> must stay RESTING
        pill._handle_delayed_hover_leave()
        assert pill.pill_state == PillState.RESTING

        # 4. Simulate repeated 60s calendar refreshes (including regenerated ICS ID!)
        for idx in range(5):
            refreshed = CalendarMeeting(
                id=f"ics-ev-regenerated-{idx}",
                title="Strata - WFX Meeting",
                start_time=mtg.start_time,
                end_time=mtg.end_time,
                platform="teams",
                join_url=mtg.join_url,
            )
            pill._on_calendar_upcoming_changed([refreshed])
            assert pill.pill_state == PillState.RESTING, f"Dismissed meeting re-popped on sync #{idx + 1}!"

        # 5. Simulate 15m and 5m controller alerts -> both MUST be suppressed!
        ctrl._on_calendar_meeting_alert(mtg, 14, "15min")
        assert pill.pill_state == PillState.RESTING
        ctrl._on_calendar_meeting_alert(mtg, 5, "5min")
        assert pill.pill_state == PillState.RESTING

        # 6. Manual Upcoming Meetings list STILL contains the meeting so user can open it on demand
        assert len(pill._active_upcoming_meetings) == 1
        assert pill._active_upcoming_meetings[0].title == "Strata - WFX Meeting"
    finally:
        pill.close()


def test_recurring_meeting_dismiss_only_suppresses_todays_occurrence(qapp):
    ctrl = _make_stub_controller()
    pill = VoxFlowBar(controller=ctrl, theme="dark")
    ctrl.floating_pill = pill
    try:
        now = datetime.now(timezone.utc)
        today_scrum = CalendarMeeting(
            id="scrum-series",
            title="Daily Scrum",
            start_time=now + timedelta(minutes=12),
            end_time=now + timedelta(minutes=27),
            platform="teams",
            is_recurring=True,
        )
        tomorrow_scrum = CalendarMeeting(
            id="scrum-series",
            title="Daily Scrum",
            start_time=now + timedelta(days=1, minutes=12),
            end_time=now + timedelta(days=1, minutes=27),
            platform="teams",
            is_recurring=True,
        )
        other_meeting = CalendarMeeting(
            id="acct-mgmt",
            title="Acct Mgmt Call",
            start_time=now + timedelta(minutes=10),
            end_time=now + timedelta(minutes=40),
            platform="zoom",
        )

        # Dismiss today's Daily Scrum
        pill._on_calendar_upcoming_changed([today_scrum])
        pill.enterEvent(None)
        pill.dismiss_notification()
        assert pill.pill_state == PillState.RESTING
        assert pill.is_calendar_meeting_suppressed(today_scrum) is True

        # Tomorrow's occurrence of the exact same recurring series is NOT suppressed!
        assert pill.is_calendar_meeting_suppressed(tomorrow_scrum) is False
        assert set(build_calendar_reminder_keys(today_scrum)).isdisjoint(set(build_calendar_reminder_keys(tomorrow_scrum)))

        # Another distinct upcoming meeting within 15m STILL pops normally!
        pill._on_calendar_upcoming_changed([today_scrum, other_meeting])
        assert pill.pill_state == PillState.MINI_MEETING
        assert pill._meeting_title == "Acct Mgmt Call"
    finally:
        pill.close()


def test_snooze_suppresses_until_exact_time_survives_call_end_and_wakes_on_schedule(qapp):
    ctrl = _make_stub_controller()
    pill = VoxFlowBar(controller=ctrl, theme="dark")
    ctrl.floating_pill = pill
    try:
        now = datetime.now(timezone.utc)
        mtg = CalendarMeeting(
            id="ev-snooze-1",
            title="Design Review",
            start_time=now + timedelta(minutes=14),
            end_time=now + timedelta(minutes=44),
            platform="zoom",
            join_url="https://zoom.us/j/123456",
        )

        # Open reminder and snooze for 5 minutes
        pill._on_calendar_upcoming_changed([mtg])
        pill.enterEvent(None)
        assert pill.pill_state == PillState.CARD_NOTIFICATION
        pill.snooze_notification(minutes=5)
        assert pill.pill_state == PillState.RESTING
        assert pill._snooze_timer.isActive()
        assert pill.is_calendar_meeting_suppressed(mtg) is True
        assert ctrl.is_calendar_reminder_suppressed(mtg) is True

        # During snooze window: 60s calendar syncs AND 5m alerts MUST stay silent!
        pill._on_calendar_upcoming_changed([mtg])
        assert pill.pill_state == PillState.RESTING
        ctrl._on_calendar_meeting_alert(mtg, 5, "5min")
        assert pill.pill_state == PillState.RESTING

        # An unrelated live call ending MUST NOT kill the snoozed calendar meeting timer!
        pill._on_controller_call_ended("Microsoft Teams")
        assert pill._snooze_timer.isActive()
        assert len(pill._snoozed_reminders) == 1

        # Snooze expires at scheduled time -> pops CARD_NOTIFICATION cleanly (never auto-joining!)
        pill._snooze_timer.stop()
        pill._on_snooze_timeout()
        qapp.processEvents()
        assert pill.pill_state == PillState.CARD_NOTIFICATION
        assert pill._meeting_title == "Design Review"
        assert pill._current_metadata.get("from_snooze") is True
        assert pill._current_metadata.get("auto_start") is False
        assert len(ctrl.join_calls) == 0

        # Dismissing the snoozed popup makes Dismiss dominant -> never pops again!
        pill.btn_card_dismiss.click()
        qapp.processEvents()
        assert pill.pill_state == PillState.RESTING
        pill._on_calendar_upcoming_changed([mtg])
        assert pill.pill_state == PillState.RESTING
    finally:
        pill.close()


def test_dominant_dismiss_overrides_active_snooze(qapp):
    ctrl = _make_stub_controller()
    pill = VoxFlowBar(controller=ctrl, theme="dark")
    ctrl.floating_pill = pill
    try:
        now = datetime.now(timezone.utc)
        mtg = CalendarMeeting(
            id="ev-dom-1",
            title="Leadership Sync",
            start_time=now + timedelta(minutes=12),
            end_time=now + timedelta(minutes=42),
            platform="teams",
        )
        pill._on_calendar_upcoming_changed([mtg])
        pill.enterEvent(None)
        pill.snooze_notification(minutes=5)
        assert len(pill._snoozed_reminders) == 1

        # Dismiss dominates snooze
        ctrl.dismiss_calendar_reminder(mtg)
        pill._snooze_timer.stop()
        pill._on_snooze_timeout()
        qapp.processEvents()
        assert pill.pill_state == PillState.RESTING
    finally:
        pill.close()


def test_snooze_defers_during_active_dictation_and_skips_ended_meetings(qapp):
    ctrl = _make_stub_controller()
    pill = VoxFlowBar(controller=ctrl, theme="dark")
    ctrl.floating_pill = pill
    try:
        now = datetime.now(timezone.utc)
        mtg = CalendarMeeting(
            id="ev-dict-1",
            title="Product Sync",
            start_time=now + timedelta(minutes=10),
            end_time=now + timedelta(minutes=40),
            platform="meet",
        )
        pill._on_calendar_upcoming_changed([mtg])
        pill.enterEvent(None)
        pill.snooze_notification(minutes=5)

        # User is actively dictating when snooze fires -> defer politely, NEVER interrupt dictation!
        pill._state = PillState.LISTENING
        pill._snooze_timer.stop()
        pill._on_snooze_timeout()
        assert pill._state == PillState.LISTENING
        assert len(pill._snoozed_reminders) == 1
        assert pill._snooze_timer.isActive()

        # Ended meeting -> drops silently instead of showing stale popup
        ended_mtg = CalendarMeeting(
            id="ev-ended-1",
            title="Already Over",
            start_time=now - timedelta(minutes=45),
            end_time=now - timedelta(minutes=15),
            platform="zoom",
        )
        pill._state = PillState.RESTING
        pill._snoozed_reminders.clear()
        pill._snoozed_reminders["ended"] = {
            "keys": build_calendar_reminder_keys(ended_mtg),
            "wake_at": time.time() - 1.0,
            "meta": {"title": ended_mtg.title, "platform": "zoom", "calendar_meeting": ended_mtg},
            "label": "5m",
        }
        pill._on_snooze_timeout()
        assert pill.pill_state == PillState.RESTING
    finally:
        pill.close()


def test_smart_snooze_menu_options_and_join_consumes_calendar_reminder(qapp):
    ctrl = _make_stub_controller()
    pill = VoxFlowBar(controller=ctrl, theme="dark")
    ctrl.floating_pill = pill
    try:
        now = datetime.now(timezone.utc)
        mtg_14m = CalendarMeeting(
            id="ev-opt-14",
            title="Quarterly Planning",
            start_time=now + timedelta(minutes=14),
            end_time=now + timedelta(minutes=44),
            platform="teams",
            join_url="https://teams.microsoft.com/l/meetup-join/qplan",
        )
        pill.set_pill_state(
            PillState.CARD_NOTIFICATION,
            metadata={"title": mtg_14m.title, "platform": "teams", "calendar_meeting": mtg_14m, "source": "calendar"},
            animated=False,
        )
        labels_14 = [lbl for lbl, _, _ in pill._build_snooze_options()]
        assert "Snooze for 5 minutes" in labels_14
        assert "Snooze for 10 minutes" in labels_14
        assert "Remind 2 min before start" in labels_14
        assert "Remind at start time" in labels_14

        # Join consumes the calendar reminder so stopping recording early does not re-pop it
        pill.btn_join.click()
        qapp.processEvents()
        assert pill.pill_state == PillState.ACTIVE_RECORDING
        assert len(ctrl.join_calls) == 1

        # Simulate stopping recording cleanly
        pill.set_pill_state(PillState.RESTING, animated=False)
        pill._on_calendar_upcoming_changed([mtg_14m])
        assert pill.pill_state == PillState.RESTING
    finally:
        pill.close()
