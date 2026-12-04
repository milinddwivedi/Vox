"""
Regression tests for:
1. Floating meeting notification card: zero inactivity auto-join, subtle thin auto-dismiss
   progress line, clear Join & Dismiss actions, hover pause/resume, caret-menu safety,
   single-fire race guard, duplicate prompt suppression, and Settings enforcement.
2. Floating pill Upcoming Meetings popover & engine: exclusion of past/cancelled/declined/
   all-day/free-non-online events, live ongoing prioritization, overlap tagging, deduplication,
   cross-timezone & DST accuracy, invalid join-URL handling, disconnected/offline states,
   and zero background polling when hidden.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from PyQt6.QtCore import QPoint, QRect
from PyQt6.QtWidgets import QApplication

from voxlocal.calendar.base import CalendarMeeting, is_valid_meeting_join_url
from voxlocal.calendar.calendar_manager import CalendarAlertEvaluator
from voxlocal.calendar.ics_provider import parse_ics_events
from voxlocal.calendar.unified_engine import (
    UnifiedCalendarEngine,
    detect_overlapping_meeting_indices,
    select_upcoming_meetings,
)
from voxlocal.core.config import AppConfig, is_auto_start_calls_enabled
from voxlocal.core.timezone_service import (
    convert_to_tz,
    get_display_timezone_id,
    set_display_timezone,
)
from voxlocal.ui.floating_pill import (
    PillState,
    VoxFlowBar,
    VoxUpcomingNotesPopover,
)


def _drain_events(app: QApplication, duration_sec: float = 0.25) -> None:
    deadline = time.monotonic() + duration_sec
    while time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)


@pytest.fixture
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


@pytest.fixture(autouse=True)
def _restore_tz():
    prev = get_display_timezone_id()
    yield
    set_display_timezone(prev)


# =============================================================================
# PART 1: FLOATING PILL AUTO-DISMISS & ZERO INACTIVITY AUTO-JOIN
# =============================================================================


def test_is_auto_start_calls_enabled_strict_truth_table():
    # Default/legacy config with prompt_on_call=True MUST NEVER enable auto-start
    assert is_auto_start_calls_enabled(AppConfig(auto_record_calls=True, prompt_on_call=True)) is False
    assert is_auto_start_calls_enabled(AppConfig(auto_record_calls=False, prompt_on_call=True)) is False
    assert is_auto_start_calls_enabled(AppConfig(auto_record_calls=False, prompt_on_call=False)) is False
    assert is_auto_start_calls_enabled(None) is False
    # Only explicitly enabled auto_record_calls=True with prompt_on_call=False returns True
    assert is_auto_start_calls_enabled(AppConfig(auto_record_calls=True, prompt_on_call=False)) is True


def test_card_inactivity_auto_dismisses_and_never_auto_joins(qapp):
    join_calls = []
    dismiss_calls = []
    ctrl = SimpleNamespace(
        config=AppConfig(show_floating_icon=False, auto_record_calls=True, prompt_on_call=True),
        _capture_state="idle",
        start_meeting_recording=lambda **kw: (join_calls.append(kw), (True, "ok"))[1],
        dismiss_call_prompt=lambda key=None, window_hwnd=None: dismiss_calls.append((key, window_hwnd)),
    )
    pill = VoxFlowBar(controller=ctrl, theme="light")
    toggles = []
    pill.meeting_toggle_requested.connect(lambda: toggles.append(True))

    try:
        sess = SimpleNamespace(session_id="teams_sess_1", window_hwnd=4242, platform="Microsoft Teams", clean_title="Weekly Sync")
        pill.set_pill_state(
            PillState.CARD_NOTIFICATION,
            metadata={"platform": "Microsoft Teams", "title": "Weekly Sync", "session": sess, "auto_dismiss_delay": 160},
            animated=False,
        )
        assert pill.pill_state == PillState.CARD_NOTIFICATION
        assert pill._auto_dismiss_timer.isActive()
        assert not pill._auto_start_timer.isActive()
        assert pill.auto_dismiss_progress == 1.0
        assert pill.btn_join.text() == "Join"
        assert pill.btn_card_dismiss.isVisible() or not pill.btn_card_dismiss.isHidden()

        # Wait for inactivity countdown to expire
        _drain_events(qapp, 0.35)

        assert pill.pill_state == PillState.RESTING
        assert not pill._auto_dismiss_timer.isActive()
        assert not pill._auto_start_timer.isActive()
        assert len(join_calls) == 0, "Inactivity MUST NEVER auto-join a meeting!"
        assert len(toggles) == 0, "Inactivity MUST NEVER emit meeting_toggle_requested!"
        assert len(dismiss_calls) >= 1

        # Duplicate detection for the exact same dismissed session MUST NOT re-open the card
        pill._on_controller_call_detected("Microsoft Teams", "Weekly Sync")
        assert pill.pill_state == PillState.RESTING

        # After call ends, a fresh new session CAN notify again
        pill._on_controller_call_ended("Microsoft Teams")
        new_sess = SimpleNamespace(session_id="teams_sess_2", window_hwnd=9999, platform="Microsoft Teams", clean_title="New Standup")
        pill.set_pill_state(
            PillState.CARD_NOTIFICATION,
            metadata={"platform": "Microsoft Teams", "title": "New Standup", "session": new_sess, "auto_dismiss_delay": 5000},
            animated=False,
        )
        assert pill.pill_state == PillState.CARD_NOTIFICATION
    finally:
        pill.close()


def test_card_hover_pauses_dismiss_and_leave_resumes_dismiss_never_joining(qapp):
    join_calls = []
    ctrl = SimpleNamespace(
        config=AppConfig(show_floating_icon=False, auto_record_calls=True, prompt_on_call=True),
        _capture_state="idle",
        start_meeting_recording=lambda **kw: (join_calls.append(kw), (True, "ok"))[1],
        dismiss_call_prompt=lambda *a, **kw: None,
    )
    pill = VoxFlowBar(controller=ctrl, theme="dark")
    try:
        pill.set_pill_state(
            PillState.CARD_NOTIFICATION,
            metadata={"platform": "Zoom", "title": "Design Critique", "auto_dismiss_delay": 180},
            animated=False,
        )
        assert pill._auto_dismiss_timer.isActive()

        # Hover pauses dismiss countdown
        pill.enterEvent(None)
        assert not pill._auto_dismiss_timer.isActive()
        assert pill._auto_dismiss_paused is True
        assert not pill._auto_start_timer.isActive()

        # Leaving resumes dismiss countdown (NEVER starts _auto_start_timer!)
        pill._handle_delayed_hover_leave()
        assert pill._auto_dismiss_paused is False
        assert pill._auto_dismiss_timer.isActive()
        assert not pill._auto_start_timer.isActive()

        _drain_events(qapp, 0.35)
        assert pill.pill_state == PillState.RESTING
        assert len(join_calls) == 0
    finally:
        pill.close()


def test_card_manual_join_and_dismiss_immediate_no_race_condition(qapp):
    join_calls = []
    ctrl = SimpleNamespace(
        config=AppConfig(show_floating_icon=False, auto_record_calls=False, prompt_on_call=True),
        _capture_state="idle",
        start_meeting_recording=lambda **kw: (join_calls.append(kw), (True, "ok"))[1],
        dismiss_call_prompt=lambda *a, **kw: None,
    )
    pill = VoxFlowBar(controller=ctrl, theme="light")
    try:
        # 1. Manual Join at last millisecond fires ONCE and stops dismiss timer
        pill.set_pill_state(
            PillState.CARD_NOTIFICATION,
            metadata={"platform": "Microsoft Teams", "title": "Sprint Planning", "auto_dismiss_delay": 5000},
            animated=False,
        )
        pill.auto_dismiss_progress = 0.02
        pill.btn_join.click()
        pill._on_auto_dismiss_tick()  # Simulate race tick right after click
        pill._on_auto_dismiss_timeout()
        qapp.processEvents()

        assert pill.pill_state == PillState.ACTIVE_RECORDING
        assert len(join_calls) == 1
        assert not pill._auto_dismiss_timer.isActive()

        # 2. Manual Dismiss button closes immediately without joining
        pill.set_pill_state(PillState.RESTING, animated=False)
        pill.set_pill_state(
            PillState.CARD_NOTIFICATION,
            metadata={"platform": "Google Meet", "title": "Quick Sync", "auto_dismiss_delay": 5000},
            animated=False,
        )
        pill.btn_card_dismiss.click()
        qapp.processEvents()
        assert pill.pill_state == PillState.RESTING
        assert len(join_calls) == 1
        assert not pill._auto_dismiss_timer.isActive()
    finally:
        pill.close()


def test_deprecated_auto_start_tick_never_triggers_join(qapp):
    join_calls = []
    ctrl = SimpleNamespace(
        config=AppConfig(show_floating_icon=False, auto_record_calls=False, prompt_on_call=True),
        _capture_state="idle",
        start_meeting_recording=lambda **kw: (join_calls.append(kw), (True, "ok"))[1],
        dismiss_call_prompt=lambda *a, **kw: None,
    )
    pill = VoxFlowBar(controller=ctrl, theme="dark")
    try:
        # Even if legacy metadata passes auto_start=True / auto_start_delay=150, inactivity MUST dismiss, NEVER join
        pill.set_pill_state(
            PillState.CARD_NOTIFICATION,
            metadata={"platform": "Teams", "title": "Legacy Caller", "auto_start": True, "auto_start_delay": 150, "auto_dismiss_delay": 160},
            animated=False,
        )
        pill._on_auto_start_tick()
        _drain_events(qapp, 0.35)
        assert pill.pill_state == PillState.RESTING
        assert len(join_calls) == 0
    finally:
        pill.close()


# =============================================================================
# PART 2: UPCOMING MEETINGS SMART FILTERING, TIMEZONE ACCURACY & POPOVER UI
# =============================================================================


def test_select_upcoming_meetings_filters_past_cancelled_declined_allday_and_sorts():
    now = datetime(2026, 12, 5, 10, 0, 0, tzinfo=timezone.utc)

    past_45d = CalendarMeeting(
        id="past-oct", title="Old Oct Sync", start_time=now - timedelta(days=45), end_time=now - timedelta(days=45) + timedelta(minutes=30),
        platform="teams", join_url="https://teams.microsoft.com/l/meetup-join/old1",
    )
    ended_1m = CalendarMeeting(
        id="ended-1m", title="Just Ended", start_time=now - timedelta(minutes=31), end_time=now - timedelta(minutes=1),
        platform="zoom", join_url="https://zoom.us/j/111222333",
    )
    cancelled = CalendarMeeting(
        id="canc-1", title="Cancelled Standup", start_time=now + timedelta(minutes=20), end_time=now + timedelta(minutes=50),
        is_cancelled=True, platform="teams",
    )
    cancelled_prefix = CalendarMeeting(
        id="canc-2", title="Canceled: Vendor Review", start_time=now + timedelta(minutes=25), end_time=now + timedelta(minutes=55),
        platform="teams",
    )
    declined = CalendarMeeting(
        id="decl-1", title="Optional Webinar", start_time=now + timedelta(minutes=30), end_time=now + timedelta(hours=1),
        response_status="declined", platform="zoom",
    )
    declined_prefix = CalendarMeeting(
        id="decl-2", title="Declined: All Hands", start_time=now + timedelta(minutes=40), end_time=now + timedelta(hours=1),
        platform="meet",
    )
    all_day_holiday = CalendarMeeting(
        id="ad-1", title="Company Holiday", start_time=now - timedelta(hours=2), end_time=now + timedelta(hours=22),
        is_all_day=True, platform="generic",
    )
    free_oof = CalendarMeeting(
        id="oof-1", title="Working from home", start_time=now + timedelta(minutes=10), end_time=now + timedelta(hours=4),
        show_as="free", is_online=False, platform="generic",
    )
    marathon_block = CalendarMeeting(
        id="desk-8h", title="Focus Desk Block", start_time=now - timedelta(hours=1), end_time=now + timedelta(hours=7),
        is_online=False, platform="generic",
    )
    far_future = CalendarMeeting(
        id="far-30d", title="Next Month Planning", start_time=now + timedelta(days=30), end_time=now + timedelta(days=30, minutes=30),
        platform="teams",
    )

    # Genuine ongoing + upcoming + duplicate mirror + overlap
    live_now = CalendarMeeting(
        id="live-1", title="Active Architecture Call", start_time=now - timedelta(minutes=10), end_time=now + timedelta(minutes=10),
        platform="teams", join_url="https://teams.microsoft.com/l/meetup-join/live123",
    )
    soon_a = CalendarMeeting(
        id="soon-a", title="Client Demo", start_time=now + timedelta(minutes=15), end_time=now + timedelta(minutes=45),
        platform="zoom", join_url="https://zoom.us/j/987654321",
    )
    soon_a_dup = CalendarMeeting(
        id="soon-a-mirror", title="Client Demo", start_time=now + timedelta(minutes=15), end_time=now + timedelta(minutes=45),
        platform="generic", join_url=None,
    )
    soon_overlap = CalendarMeeting(
        id="soon-b", title="Design Catchup", start_time=now + timedelta(minutes=30), end_time=now + timedelta(minutes=60),
        platform="meet", join_url="https://meet.google.com/abc-defg-hij",
    )
    tomorrow_mtg = CalendarMeeting(
        id="tom-1", title="Tomorrow Retro", start_time=now + timedelta(hours=26), end_time=now + timedelta(hours=26, minutes=45),
        platform="webex", join_url="https://acme.webex.com/meet/retro",
    )

    pool = [
        past_45d, ended_1m, cancelled, cancelled_prefix, declined, declined_prefix,
        all_day_holiday, free_oof, marathon_block, far_future,
        tomorrow_mtg, soon_overlap, soon_a_dup, soon_a, live_now,
    ]
    selected = select_upcoming_meetings(pool, now_utc=now, limit=5, horizon_hours=168.0)

    ids = [m.id for m in selected]
    assert ids == ["live-1", "soon-a", "soon-b", "tom-1"]
    # Duplicate kept the richer Zoom entry with join_url
    assert selected[1].join_url == "https://zoom.us/j/987654321"
    # Overlap detection flags soon-a (index 1) and soon-b (index 2)
    ov = detect_overlapping_meeting_indices(selected)
    assert ov == {1, 2}


def test_unified_engine_limit_returns_genuine_upcoming_not_45day_old_events():
    engine = UnifiedCalendarEngine()
    now = datetime.now(timezone.utc)
    old_1 = CalendarMeeting(id="old1", title="Oct 20 Old", start_time=now - timedelta(days=45), end_time=now - timedelta(days=45) + timedelta(minutes=30))
    old_2 = CalendarMeeting(id="old2", title="Oct 21 Old", start_time=now - timedelta(days=44), end_time=now - timedelta(days=44) + timedelta(minutes=30))
    next_1 = CalendarMeeting(id="next1", title="Real Upcoming", start_time=now + timedelta(minutes=25), end_time=now + timedelta(minutes=55), platform="teams", join_url="https://teams.microsoft.com/l/meetup-join/real1")

    with engine._lock:
        engine._cached_meetings = [old_1, old_2, next_1]

    # Full cache (limit=None) keeps history for Month/Week calendar browsing
    assert len(engine.get_upcoming_meetings()) == 3
    # Limited query MUST return only genuinely upcoming meetings (NEVER 45-day-old events!)
    limited = engine.get_upcoming_meetings(limit=3)
    assert [m.id for m in limited] == ["next1"]
    assert [m.id for m in engine.get_next_upcoming_meetings(limit=3)] == ["next1"]


def test_ics_declined_partstat_and_alert_evaluator_skip_allday_and_declined():
    now = datetime(2026, 12, 5, 12, 0, 0, tzinfo=timezone.utc)
    ics = (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
        "BEGIN:VEVENT\r\nUID:dec-1\r\nSUMMARY:Declined Meeting\r\n"
        "DTSTART:20261205T120300Z\r\nDTEND:20261205T123000Z\r\n"
        "ATTENDEE;PARTSTAT=DECLINED:mailto:user@company.com\r\n"
        "END:VEVENT\r\n"
        "BEGIN:VEVENT\r\nUID:ad-1\r\nSUMMARY:National Holiday\r\n"
        "DTSTART;VALUE=DATE:20261205\r\nDTEND;VALUE=DATE:20261206\r\n"
        "END:VEVENT\r\n"
        "BEGIN:VEVENT\r\nUID:ok-1\r\nSUMMARY:Real Sync\r\n"
        "DTSTART:20261205T120300Z\r\nDTEND:20261205T123000Z\r\n"
        "END:VEVENT\r\n"
        "END:VCALENDAR\r\n"
    )
    _, events = parse_ics_events(ics, now - timedelta(hours=12), now + timedelta(days=2), provider_account="user@company.com")
    by_uid = {e.ical_uid: e for e in events}
    assert by_uid["dec-1"].is_declined is True
    assert by_uid["ad-1"].is_all_day is True

    ev = CalendarAlertEvaluator()
    alerts = ev.evaluate_meeting_alerts(events, current_time=now)
    assert [a["meeting"].ical_uid for a in alerts] == ["ok-1"]


def test_upcoming_popover_timezone_accuracy_links_and_zero_bg_polling(qapp):
    now_utc = datetime.now(timezone.utc)
    # Schedule meeting at fixed UTC time 2 hours from now so cross-TZ formatting is deterministic
    st_utc = (now_utc + timedelta(hours=2)).replace(minute=0, second=0, microsecond=0)
    et_utc = st_utc + timedelta(minutes=45)

    m_valid = CalendarMeeting(
        id="m-valid",
        title="Global PLM Sync",
        start_time=st_utc,
        end_time=et_utc,
        platform="teams",
        join_url="https://teams.microsoft.com/l/meetup-join/valid-link",
    )
    m_broken_link = CalendarMeeting(
        id="m-broken",
        title="Room Briefing",
        start_time=st_utc + timedelta(hours=1),
        end_time=st_utc + timedelta(hours=1, minutes=30),
        platform="generic",
        join_url="not-a-valid-url",
    )
    assert is_valid_meeting_join_url(m_valid.join_url) is True
    assert is_valid_meeting_join_url(m_broken_link.join_url) is False

    engine = UnifiedCalendarEngine()
    with engine._lock:
        engine._cached_meetings = [m_valid, m_broken_link]
        engine._account_meta["ics:demo"] = {"account_id": "ics:demo", "enabled": True, "connection_state": "connected"}
        engine._account_enabled["ics:demo"] = True

    ctrl = SimpleNamespace(calendar_engine=engine, config=SimpleNamespace(theme="light"))
    pop = VoxUpcomingNotesPopover(controller=ctrl)
    anchor = QRect(1200, 500, 40, 80)

    try:
        # Render in Pacific Time (America/Los_Angeles)
        set_display_timezone("America/Los_Angeles")
        pop.refresh_and_position(anchor, "right")
        assert pop.lbl_tz_badge.text() in ("PST", "PDT")
        assert "Global PLM Sync" in pop.lbl_title.text()
        assert pop.btn_start.text().replace("&&", "&") == "Join & notes"
        assert "45m" in pop.lbl_time.text()
        pt_expected = convert_to_tz(st_utc, "America/Los_Angeles").strftime("%I:%M").lstrip("0")
        assert pt_expected in pop.lbl_time.text()

        # Switch to India Standard Time (Asia/Kolkata) -> times & badge update immediately!
        set_display_timezone("Asia/Kolkata")
        pop.refresh_and_position(anchor, "right")
        assert pop.lbl_tz_badge.text() == "IST"
        ist_expected = convert_to_tz(st_utc, "Asia/Kolkata").strftime("%I:%M").lstrip("0")
        assert ist_expected in pop.lbl_time.text()
        assert ist_expected != pt_expected

        # Dismiss stops all background timers cleanly
        pop.dismiss()
        assert not pop._live_refresh_timer.isActive()
        assert not pop._dismiss_poll_timer.isActive()
    finally:
        pop.close()


def test_upcoming_popover_disconnected_and_offline_empty_states(qapp):
    engine = UnifiedCalendarEngine()
    ctrl = SimpleNamespace(calendar_engine=engine, config=SimpleNamespace(theme="dark"))
    pop = VoxUpcomingNotesPopover(controller=ctrl)
    anchor = QRect(800, 900, 80, 32)
    try:
        # 1. No connected accounts -> shows Connect CTA
        pop.refresh_and_position(anchor, "bottom")
        assert "No calendar connected" in pop.lbl_title.text()
        assert pop.btn_start.text() == "Connect"

        # 2. Connected account in attention_needed state with 0 cached events -> shows Retry sync
        with engine._lock:
            engine._account_meta["ics:broken"] = {
                "account_id": "ics:broken",
                "enabled": True,
                "connection_state": "failed",
                "error_code": "ICS_NOT_FOUND",
                "last_error": "HTTP 404",
            }
            engine._account_enabled["ics:broken"] = True
        pop.refresh_and_position(anchor, "bottom")
        assert "unavailable" in pop.lbl_title.text().lower()
        assert pop.btn_start.text() == "Retry sync"
        assert not pop.btn_sync_status.isHidden()
    finally:
        pop.close()
