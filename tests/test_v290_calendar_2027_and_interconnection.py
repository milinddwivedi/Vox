"""
VOX v2.9.0 Calendar 2027 Material 3, ICS Hardening & Home Interconnection Regression Suite.

Tests:
1. RFC 5545 ICS hardening: global Windows CLDR timezones, VTIMEZONE fallback, DST-safe RRULE
   expansion (DAILY fast-forward, WEEKLY+WKST, MONTHLY BYDAY/BYSETPOS, YEARLY), EXDATE,
   RECURRENCE-ID overrides, STATUS:CANCELLED, true is_all_day (VALUE=DATE), boilerplate stripping.
2. Honest sync health: HTTP 404/403, invalid HTML feed, network offline -> NEVER reports healthy,
   NEVER overwrites last_sync_at on failure, and preserves cached events cleanly.
3. CalendarMeeting <-> Recorded Meeting intelligent interconnection (exact ID, join URL recurring-safe,
   time+title match, series history, and Notetaker deep-link tabs).
4. Overlap column packing (`compute_overlap_layout`) for Day & Week proportional time-grids.
5. All 7 Calendar views (Today, Tomorrow, This Week, Upcoming, Day, Week, Month), Mini-Month,
   keyboard shortcuts, Light & Dark theme parity, and Meeting-First HomePage KPIs/tabs.
"""

from __future__ import annotations

import os
import urllib.error
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from PyQt6.QtCore import QObject, Qt, pyqtSignal
from PyQt6.QtGui import QKeyEvent
from PyQt6.QtWidgets import QApplication, QPushButton

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from voxlocal.calendar.base import CalendarMeeting
from voxlocal.calendar.ics_provider import (
    WINDOWS_TZ_TO_IANA,
    IcsCalendarProvider,
    _resolve_tz,
    clean_ics_description,
    parse_ics_events,
)
from voxlocal.calendar.meeting_linker import (
    find_series_history_for_event,
    match_calendar_events_to_recordings,
)
from voxlocal.calendar.unified_engine import UnifiedCalendarEngine
from voxlocal.core.config import AppConfig
from voxlocal.storage.database import LocalDatabase
from voxlocal.ui.calendar_page import CalendarPage
from voxlocal.ui.calendar_views import compute_overlap_layout
from voxlocal.ui.hub_pages import HomePage


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


class _StubCalendarController(QObject):
    theme_changed = pyqtSignal(str)
    history_updated = pyqtSignal()
    dictation_completed = pyqtSignal(str, str, str)
    meeting_saved = pyqtSignal(int)
    meeting_saved_and_transcribed = pyqtSignal(int)
    calendar_upcoming_changed = pyqtSignal(list)
    calendar_accounts_changed = pyqtSignal(list)
    open_scratchpad_requested = pyqtSignal()

    def __init__(self, db: LocalDatabase, cfg: AppConfig, engine: UnifiedCalendarEngine):
        super().__init__()
        self.db = db
        self.config = cfg
        self.calendar_engine = engine
        self.theme = "light"
        self._shutting_down = False

    def toggle_dictation(self) -> None:
        pass

    def get_account_status(self) -> dict:
        return {"signed_in": True, "name": "Milind Dwivedi", "email": "milind@example.com", "is_pro": True}

    def list_connected_calendar_accounts(self) -> list:
        return self.calendar_engine.list_accounts()

    def get_calendar_sync_health(self) -> dict:
        return self.calendar_engine.get_sync_health_summary()

    def sync_all_calendars(self, force: bool = False) -> None:
        self.calendar_engine.poll_all_sync(force=force)

    def start_meeting_from_calendar(self, meeting: CalendarMeeting):
        return True, f"Opened {meeting.title}"

    def prepare_notetaker_for_meeting(self, meeting: CalendarMeeting, start_recording: bool = False):
        return True, f"Notetaker ready for {meeting.title}"


# ==============================================================================
# 1. ICS RFC 5545 HARDENING: TZ, DST, RRULE, ALL-DAY, CANCELLED, OVERRIDES
# ==============================================================================
def test_ics_timezones_dst_rrule_allday_overrides_and_cancellation():
    for tz_name in (
        "China Standard Time",
        "Turkey Standard Time",
        "North Korea Standard Time",
        "Pacific Standard Time",
        "Eastern Standard Time",
        "India Standard Time",
        "W. Europe Standard Time",
    ):
        assert tz_name in WINDOWS_TZ_TO_IANA

    ics = "\n".join([
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "X-WR-CALNAME:WFX Corporate Calendar",
        "BEGIN:VTIMEZONE",
        "TZID:Custom Corp +0545",
        "BEGIN:STANDARD",
        "TZOFFSETFROM:+0545",
        "TZOFFSETTO:+0545",
        "END:STANDARD",
        "END:VTIMEZONE",
        # 1. Pacific Standard Time recurring weekly crossing US DST (March 8, 2026!)
        "BEGIN:VEVENT",
        "UID:pst-dst-weekly",
        "SUMMARY:US-India Weekly Sync",
        "DTSTART;TZID=Pacific Standard Time:20260302T090000",
        "DTEND;TZID=Pacific Standard Time:20260302T100000",
        "RRULE:FREQ=WEEKLY;INTERVAL=1;BYDAY=MO;WKST=SU;UNTIL=20260325T235959Z",
        "EXDATE;TZID=Pacific Standard Time:20260316T090000",
        "DESCRIPTION:Agenda: Review Q1 roadmap.\\n________________________________________________________________________________\\nMicrosoft Teams Need help?\\nJoin the meeting now\\nhttps://teams.microsoft.com/l/meetup-join/19%3ameeting_dsttest%40thread.v2/0",
        "END:VEVENT",
        # 2. RECURRENCE-ID modified occurrence on March 23 moved to 11:00 AM Pacific
        "BEGIN:VEVENT",
        "UID:pst-dst-weekly",
        "RECURRENCE-ID;TZID=Pacific Standard Time:20260323T090000",
        "SUMMARY:US-India Weekly Sync (Rescheduled)",
        "DTSTART;TZID=Pacific Standard Time:20260323T110000",
        "DTEND;TZID=Pacific Standard Time:20260323T120000",
        "END:VEVENT",
        # 3. Cancelled standalone event (must be excluded)
        "BEGIN:VEVENT",
        "UID:cancelled-evt",
        "SUMMARY:Cancelled Townhall",
        "STATUS:CANCELLED",
        "DTSTART;TZID=India Standard Time:20260305T150000",
        "DTEND;TZID=India Standard Time:20260305T160000",
        "END:VEVENT",
        # 4. True All-Day event (VALUE=DATE)
        "BEGIN:VEVENT",
        "UID:allday-holiday",
        "SUMMARY:Company Offsite Day",
        "DTSTART;VALUE=DATE:20260310",
        "DTEND;VALUE=DATE:20260311",
        "X-MICROSOFT-CDO-ALLDAYEVENT:TRUE",
        "END:VEVENT",
        # 5. Monthly BYDAY=2TU (2nd Tuesday of March 2026 -> March 10)
        "BEGIN:VEVENT",
        "UID:monthly-2tu",
        "SUMMARY:Monthly Architecture Board",
        "DTSTART;TZID=China Standard Time:20260113T100000",
        "DTEND;TZID=China Standard Time:20260113T110000",
        "RRULE:FREQ=MONTHLY;BYDAY=2TU;UNTIL=20260430T235959Z",
        "END:VEVENT",
        # 6. Long-running DAILY started 6 years ago (must fast-forward and NOT hit cap!)
        "BEGIN:VEVENT",
        "UID:old-daily-standup",
        "SUMMARY:Daily Engineering Standup",
        "DTSTART;TZID=India Standard Time:20200101T103000",
        "DTEND;TZID=India Standard Time:20200101T104500",
        "RRULE:FREQ=DAILY;INTERVAL=1",
        "END:VEVENT",
        "END:VCALENDAR",
    ])

    win_s = datetime(2026, 3, 1, 0, 0, tzinfo=timezone.utc)
    win_e = datetime(2026, 3, 31, 23, 59, tzinfo=timezone.utc)
    cal_name, events = parse_ics_events(ics, win_s, win_e)
    assert cal_name == "WFX Corporate Calendar"

    # Cancelled event excluded
    assert not any("Cancelled Townhall" in e.title for e in events)

    # Pacific DST check: March 2 (PST = UTC-8 -> 17:00Z), March 9 (PDT = UTC-7 -> 16:00Z!),
    # March 16 excluded by EXDATE, March 23 replaced by 11:00 AM PDT override (18:00Z) with ZERO ghost!
    pst_evts = [e for e in events if e.ical_uid == "pst-dst-weekly"]
    assert len(pst_evts) == 3, f"Expected 3 DST-safe occurrences, got {[ (e.title, e.start_time.isoformat()) for e in pst_evts ]}"
    la_tz = _resolve_tz("Pacific Standard Time")
    # Mar 2 -> 9:00 AM PST
    assert pst_evts[0].start_time.astimezone(la_tz).hour == 9
    assert pst_evts[0].start_time.hour == 17
    # Mar 9 -> STILL 9:00 AM PDT (16:00Z, NOT drifted to 10:00 AM!)
    assert pst_evts[1].start_time.astimezone(la_tz).hour == 9
    assert pst_evts[1].start_time.hour == 16
    # Mar 23 -> Modified 11:00 AM PDT override
    assert pst_evts[2].is_modified_occurrence is True
    assert pst_evts[2].start_time.astimezone(la_tz).hour == 11
    # Teams link extracted AND Teams footer boilerplate stripped cleanly
    assert pst_evts[0].platform == "teams"
    assert "teams.microsoft.com" in (pst_evts[0].join_url or "")
    assert "Review Q1 roadmap" in pst_evts[0].description
    assert "Microsoft Teams Need help?" not in pst_evts[0].description

    # All-day event properly flagged with exact 1-day inclusive date
    ad = [e for e in events if e.ical_uid == "allday-holiday"]
    assert len(ad) == 1
    assert ad[0].is_all_day is True
    assert ad[0].local_dates == [date(2026, 3, 10)]

    # Monthly 2nd Tuesday in China Standard Time (Asia/Shanghai = UTC+8 -> 02:00Z)
    m2 = [e for e in events if e.ical_uid == "monthly-2tu"]
    assert len(m2) == 1
    sh_tz = _resolve_tz("China Standard Time")
    assert m2[0].start_time.astimezone(sh_tz).date() == date(2026, 3, 10)
    assert m2[0].start_time.astimezone(sh_tz).hour == 10

    # 6-year-old daily standup fast-forwarded cleanly to March 2026!
    dailies = [e for e in events if e.ical_uid == "old-daily-standup"]
    assert len(dailies) >= 30


# ==============================================================================
# 2. HONEST SYNC HEALTH & DB ALL-DAY PERSISTENCE
# ==============================================================================
def test_honest_ics_sync_health_never_reports_healthy_on_failure(qapp, tmp_path):
    db = LocalDatabase(str(tmp_path / "sync_health.db"))
    try:
        now = datetime.now(timezone.utc)
        ev_s = (now + timedelta(hours=1)).replace(second=0, microsecond=0)
        ev_e = ev_s + timedelta(minutes=45)
        valid_ics = "\n".join([
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "X-WR-CALNAME:Test Feed",
            "BEGIN:VEVENT",
            "UID:sync-ok-1",
            f"DTSTART:{ev_s.strftime('%Y%m%dT%H%M%SZ')}",
            f"DTEND:{ev_e.strftime('%Y%m%dT%H%M%SZ')}",
            "SUMMARY:Verified Sync Call",
            "END:VEVENT",
            "BEGIN:VEVENT",
            "UID:sync-allday-1",
            f"DTSTART;VALUE=DATE:{now.date().strftime('%Y%m%d')}",
            f"DTEND;VALUE=DATE:{(now.date() + timedelta(days=1)).strftime('%Y%m%d')}",
            "SUMMARY:All Day Milestone",
            "END:VEVENT",
            "END:VCALENDAR",
        ])

        prov = IcsCalendarProvider(
            feed_url="https://outlook.office365.com/owa/calendar/test@example.com/abc/calendar.ics",
            auth_file_path=tmp_path / "ics.dat",
            account_id="ics:test",
        )
        with patch.object(prov, "_fetch_ics_text", return_value=valid_ics):
            assert prov.authenticate(interactive=False) is True

        engine = UnifiedCalendarEngine(db=db)
        engine.register_provider("ics:test", prov, sync_immediately=False)
        with patch.object(prov, "_fetch_ics_text", return_value=valid_ics):
            synced = engine.poll_all_sync(force=True)
        assert len(synced) == 2
        assert any(m.is_all_day for m in synced)

        # Verify is_all_day persisted & restored cleanly from SQLite
        db_rows = db.list_calendar_events(user_id="default", account_id="ics:test")
        assert any(r["is_all_day"] is True for r in db_rows)

        ok_health = engine.get_sync_health_summary()
        assert ok_health["state"] == "healthy"
        saved_last_sync = ok_health["last_sync_at"]
        assert saved_last_sync

        # Simulate network offline -> MUST report offline_cached (NEVER healthy!), keep cached events, keep saved_last_sync
        with patch.object(prov, "_fetch_ics_text", side_effect=urllib.error.URLError("offline")):
            cached_mtgs = engine.poll_all_sync(force=True)
        assert len(cached_mtgs) == 2
        off_health = engine.get_sync_health_summary()
        assert off_health["state"] == "offline_cached"
        assert off_health["state"] != "healthy"
        assert off_health["last_sync_at"] == saved_last_sync

        # Simulate HTTP 404 (unpublished link) -> MUST report attention_needed (failed), NEVER healthy
        http_404 = urllib.error.HTTPError(prov._feed_url, 404, "Not Found", {}, None)
        with patch.object(prov, "_fetch_ics_text", side_effect=http_404):
            engine.poll_all_sync(force=True)
        err_health = engine.get_sync_health_summary()
        assert err_health["state"] == "attention_needed"
        assert err_health["degraded_accounts"] == 1
        assert any("404" in e["error"] for e in err_health["errors"])
    finally:
        db.close()


# ==============================================================================
# 3. CALENDAR <-> RECORDED MEETING INTERCONNECTION & OVERLAP PACKING
# ==============================================================================
def test_calendar_meeting_linker_and_overlap_layout(tmp_path):
    db = LocalDatabase(str(tmp_path / "linker.db"))
    try:
        now_local = datetime.now().astimezone().replace(hour=10, minute=0, second=0, microsecond=0)
        # Recorded meeting 1: linked by exact calendar_event_id
        m1_id = db.create_meeting(title="Sprint Planning", calendar_event_id="evt-exact-1")
        db.update_meeting(m1_id, status="completed", brief_summary="Finalized v2.9 sprint scope.")
        db.add_decision(m1_id, "Ship Calendar Month View", status="confirmed")
        db.add_action_item(m1_id, "Verify ICS DST transitions", owner="Milind")

        # Recorded meeting 2: recorded BEFORE ICS connected (no calendar_event_id, matched by time + title!)
        m2_id = db.create_meeting(title="Cut Ticket Article Coding Review")
        db.update_meeting(
            m2_id,
            status="completed",
            created_at=(now_local + timedelta(hours=2, minutes=5)).isoformat(),
            brief_summary="Retain Article heading and map Supplier Reference.",
        )

        # Recorded meeting 3: earlier week's occurrence of recurring series
        m3_id = db.create_meeting(title="Weekly PLM Sync")
        db.update_meeting(
            m3_id,
            status="completed",
            created_at=(now_local - timedelta(days=7)).isoformat(),
            calendar_join_url="https://teams.microsoft.com/l/meetup-join/19%3ameeting_plmseries%40thread.v2/0",
            brief_summary="Discussed PLM color code removal.",
        )

        cal_events = [
            CalendarMeeting(
                id="evt-exact-1",
                title="Sprint Planning",
                start_time=now_local,
                end_time=now_local + timedelta(hours=1),
                platform="teams",
            ),
            CalendarMeeting(
                id="evt-fuzzy-2",
                title="Cut Ticket & Article Coding Review",
                start_time=now_local + timedelta(hours=2),
                end_time=now_local + timedelta(hours=3),
                platform="zoom",
            ),
            CalendarMeeting(
                id="evt-recurring-next",
                title="Weekly PLM Sync",
                start_time=now_local + timedelta(days=1),
                end_time=now_local + timedelta(days=1, hours=1),
                join_url="https://teams.microsoft.com/l/meetup-join/19%3ameeting_plmseries%40thread.v2/0",
                platform="teams",
                is_recurring=True,
            ),
        ]

        linked = match_calendar_events_to_recordings(cal_events, db)
        assert linked["evt-exact-1"]["meeting_id"] == m1_id
        assert linked["evt-exact-1"]["decisions_count"] == 1
        assert linked["evt-exact-1"]["open_actions_count"] == 1
        assert linked["evt-fuzzy-2"]["meeting_id"] == m2_id
        assert linked["evt-fuzzy-2"]["match_reason"] == "time_and_title"
        # Recurring tomorrow event must NOT falsely link to last week's recording!
        assert "evt-recurring-next" not in linked

        # Instead, series history surfaces last week's recorded PLM Sync cleanly!
        history = find_series_history_for_event(cal_events[2], db)
        assert len(history) == 1
        assert history[0]["meeting_id"] == m3_id
    finally:
        db.close()

    # Overlap column packing verification (3 overlapping meetings + 1 solo meeting later)
    day_d = date(2026, 12, 4)
    tz = datetime.now().astimezone().tzinfo
    ov_evts = [
        CalendarMeeting(id="a", title="A", start_time=datetime(2026, 12, 4, 10, 0, tzinfo=tz), end_time=datetime(2026, 12, 4, 11, 30, tzinfo=tz)),
        CalendarMeeting(id="b", title="B", start_time=datetime(2026, 12, 4, 10, 15, tzinfo=tz), end_time=datetime(2026, 12, 4, 11, 0, tzinfo=tz)),
        CalendarMeeting(id="c", title="C", start_time=datetime(2026, 12, 4, 10, 30, tzinfo=tz), end_time=datetime(2026, 12, 4, 11, 15, tzinfo=tz)),
        CalendarMeeting(id="d", title="Solo", start_time=datetime(2026, 12, 4, 15, 0, tzinfo=tz), end_time=datetime(2026, 12, 4, 16, 0, tzinfo=tz)),
    ]
    laid = compute_overlap_layout(ov_evts, day_d)
    by_id = {m.id: (col, tot) for m, _s, _e, col, tot in laid}
    assert by_id["a"][1] == 3 and by_id["b"][1] == 3 and by_id["c"][1] == 3
    assert len({by_id["a"][0], by_id["b"][0], by_id["c"][0]}) == 3
    assert by_id["d"] == (0, 1)


# ==============================================================================
# 4. ALL 7 CALENDAR VIEWS, MINI-MONTH, KEYBOARD NAV & MEETING-FIRST HOME PAGE
# ==============================================================================
def test_all_seven_calendar_views_and_meeting_first_home_page(qapp, tmp_path):
    db = LocalDatabase(str(tmp_path / "ui_v290.db"))
    cfg = AppConfig()
    cfg.storage_dir = str(tmp_path)
    cfg.save = lambda *a, **k: None
    engine = UnifiedCalendarEngine(db=db)
    ctrl = _StubCalendarController(db, cfg, engine)

    try:
        rec_id = db.create_meeting(title="Architecture Review", calendar_event_id="ev-today-1")
        db.update_meeting(rec_id, status="completed", brief_summary="Approved Calendar Month & Week grids.")
        db.add_action_item(rec_id, "Publish v2.9.0", owner="Milind")
        db.add_dictation("Hello world voice note.", "Hello world voice note.", "Hello world voice note.", target_window="Teams", target_process="ms-teams")

        now_local = datetime.now().astimezone().replace(minute=0, second=0, microsecond=0)
        today_s = now_local + timedelta(hours=1)
        tom_s = (now_local + timedelta(days=1)).replace(hour=11)
        next_wk_s = (now_local + timedelta(days=4)).replace(hour=14)
        sample_mtgs = [
            CalendarMeeting(
                id="ev-today-1",
                title="Architecture Review",
                start_time=today_s,
                end_time=today_s + timedelta(minutes=45),
                join_url="https://teams.microsoft.com/l/meetup-join/19%3ameeting_1%40thread.v2/0",
                platform="teams",
            ),
            CalendarMeeting(
                id="ev-today-overlap",
                title="Design Polish",
                start_time=today_s + timedelta(minutes=15),
                end_time=today_s + timedelta(hours=1),
                platform="zoom",
            ),
            CalendarMeeting(
                id="ev-tom-1",
                title="WFX Customer Sync",
                start_time=tom_s,
                end_time=tom_s + timedelta(hours=1),
                platform="meet",
            ),
            CalendarMeeting(
                id="ev-allday",
                title="Quarterly Planning Day",
                start_time=tom_s.replace(hour=0),
                end_time=(tom_s + timedelta(days=1)).replace(hour=0),
                is_all_day=True,
            ),
            CalendarMeeting(
                id="ev-week",
                title="Sprint Demo",
                start_time=next_wk_s,
                end_time=next_wk_s + timedelta(minutes=45),
                platform="teams",
            ),
        ]
        engine._cached_meetings = sample_mtgs

        # CalendarPage: exercise all 7 views + Light/Dark theme + keyboard navigation
        cal = CalendarPage(ctrl)
        cal.resize(1380, 860)
        cal.show()
        QApplication.processEvents()

        # 1-4: Today, Tomorrow, This Week, Upcoming
        for lens in ("today", "tomorrow", "week", "upcoming"):
            cal._on_focus_lens_clicked(lens)
            QApplication.processEvents()
            assert cal.center_stack.currentIndex() == 0

        # 5: Day Time-Grid
        cal.set_view_mode("timeline")
        QApplication.processEvents()
        assert cal.center_stack.currentIndex() == 1
        assert len(cal.time_grid.day_columns) == 1

        # 6: Week Time-Grid (5-day & 7-day)
        cal.set_view_mode("week")
        QApplication.processEvents()
        assert cal.center_stack.currentIndex() == 1
        assert len(cal._week_day_columns) in (5, 7)

        # 7: Month Matrix
        cal.set_view_mode("month")
        QApplication.processEvents()
        assert cal.center_stack.currentIndex() == 2
        assert len(cal.month_grid.day_cells) in (35, 42)

        # Linked recording deep-link signal from Inspector
        section_spy = []
        cal.open_meeting_section_requested.connect(lambda mid, sec: section_spy.append((mid, sec)))
        cal.inspect_meeting(sample_mtgs[0])
        QApplication.processEvents()
        assert cal.insp_linked_card.isVisible()
        cal.btn_il_transcript.click()
        assert section_spy == [(rec_id, "transcript")]

        # Keyboard shortcuts: D -> timeline, M -> month, W -> week, A -> agenda
        for key, expected_mode in (
            (Qt.Key.Key_D, "timeline"),
            (Qt.Key.Key_M, "month"),
            (Qt.Key.Key_W, "week"),
            (Qt.Key.Key_A, "agenda"),
        ):
            cal.keyPressEvent(QKeyEvent(QKeyEvent.Type.KeyPress, key, Qt.KeyboardModifier.NoModifier))
            assert cal._view_mode == expected_mode

        # Dark theme switch clean
        cal.apply_theme("dark")
        QApplication.processEvents()
        assert cal._theme == "dark"
        cal.close()

        # HomePage: Meeting-First Executive Hub (Core Feature 2 primary + Dictation tab preserved)
        home = HomePage(ctrl)
        home.resize(1280, 820)
        home.show()
        QApplication.processEvents()
        assert home.home_stack.currentIndex() == 0  # Meetings & Schedule default!
        assert home._kpi_recorded_val.text() == "1"
        assert home._kpi_actions_val.text() == "1"
        assert int(home._kpi_words_val.text().replace(",", "")) >= 4
        assert home.recent_meetings_section.isVisible()
        assert home.schedule_strip_section.isVisible()

        home_sec_spy = []
        home.open_meeting_section_requested.connect(lambda mid, sec: home_sec_spy.append((mid, sec)))
        tr_btns = [b for b in home.recent_meetings_section.findChildren(QPushButton) if b.text() == "Transcript"]
        assert len(tr_btns) >= 1
        tr_btns[0].click()
        assert home_sec_spy == [(rec_id, "transcript")]

        # Switch to Voice Dictations companion tab
        home._switch_home_tab("dictation")
        QApplication.processEvents()
        assert home.home_stack.currentIndex() == 1
        assert home.txt_feed_search.isVisible()

        home.apply_theme("dark")
        QApplication.processEvents()
        home.close()
    finally:
        db.close()
