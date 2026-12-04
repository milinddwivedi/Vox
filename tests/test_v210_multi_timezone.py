"""
Comprehensive tests for VOX v2.10.0 Global & Multi-Timezone Support:
- Pure-Python DST-accurate TimezoneService (US, EU, AU Southern-hemisphere, IST +5:30, NPT +5:45)
- Global Display Timezone switching across Calendar views (Today, Tomorrow, This Week, Upcoming,
  Day, Week, Month, Mini-Month), Home, Settings, Exports, and Intelligence relative deadlines
- Cross-midnight day-boundary rollover (e.g., Fri evening Pacific -> Sat morning India)
- All-day floating event preservation across timezones
- Parallel multi-timezone Week & Day gutters + 1-click secondary column promotion to Primary
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import os
import tempfile
from unittest.mock import patch

import pytest
from PyQt6.QtWidgets import QApplication

from voxlocal.calendar.base import CalendarMeeting
from voxlocal.core.config import AppConfig
from voxlocal.core.controller import AppController
from voxlocal.core.timezone_service import (
    convert_to_tz,
    get_display_timezone_id,
    get_tz_offset_minutes,
    get_tz_short_label,
    normalize_secondary_timezones,
    resolve_tzinfo,
    set_display_timezone,
)
from voxlocal.engine.meeting_intelligence import resolve_relative_due_date
from voxlocal.storage.exporter import format_meeting_local_datetime
from voxlocal.ui.calendar_page import CalendarPage, VoxTimezonePopoverDialog
from voxlocal.ui.settings_dialog import SettingsWorkspaceWidget


@pytest.fixture(autouse=True)
def _restore_local_tz():
    prev = get_display_timezone_id()
    try:
        set_display_timezone("local")
        yield
    finally:
        set_display_timezone(prev)


def _ensure_qapp() -> QApplication:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    return QApplication.instance() or QApplication([])


def test_timezone_service_dst_and_half_hour_offsets():
    # Winter (Dec 4, 2026): PST = -480, EST = -300, London = 0 (GMT), India = +330 (IST), Sydney = +660 (AEDT!)
    winter_utc = datetime(2026, 12, 4, 14, 0, tzinfo=timezone.utc)
    assert get_tz_offset_minutes("America/Los_Angeles", ref_dt=winter_utc) == -480
    assert get_tz_short_label("America/Los_Angeles", ref_dt=winter_utc) == "PST"
    assert get_tz_offset_minutes("America/New_York", ref_dt=winter_utc) == -300
    assert get_tz_short_label("America/New_York", ref_dt=winter_utc) == "EST"
    assert get_tz_offset_minutes("Europe/London", ref_dt=winter_utc) == 0
    assert get_tz_short_label("Europe/London", ref_dt=winter_utc) == "GMT"
    assert get_tz_offset_minutes("Asia/Kolkata", ref_dt=winter_utc) == 330
    assert get_tz_short_label("Asia/Kolkata", ref_dt=winter_utc) == "IST"
    assert get_tz_offset_minutes("Asia/Kathmandu", ref_dt=winter_utc) == 345
    assert get_tz_offset_minutes("Australia/Sydney", ref_dt=winter_utc) == 660
    assert get_tz_short_label("Australia/Sydney", ref_dt=winter_utc) == "AEDT"

    # Summer (Jul 15, 2026): PDT = -420, EDT = -240, London = +60 (BST), India = +330 (no DST), Sydney = +600 (AEST)
    summer_utc = datetime(2026, 7, 15, 14, 0, tzinfo=timezone.utc)
    assert get_tz_offset_minutes("America/Los_Angeles", ref_dt=summer_utc) == -420
    assert get_tz_short_label("America/Los_Angeles", ref_dt=summer_utc) == "PDT"
    assert get_tz_offset_minutes("America/New_York", ref_dt=summer_utc) == -240
    assert get_tz_short_label("America/New_York", ref_dt=summer_utc) == "EDT"
    assert get_tz_offset_minutes("Europe/London", ref_dt=summer_utc) == 60
    assert get_tz_short_label("Europe/London", ref_dt=summer_utc) == "BST"
    assert get_tz_offset_minutes("Asia/Kolkata", ref_dt=summer_utc) == 330
    assert get_tz_offset_minutes("Australia/Sydney", ref_dt=summer_utc) == 600
    assert get_tz_short_label("Australia/Sydney", ref_dt=summer_utc) == "AEST"


def test_meeting_cross_midnight_day_rollover_and_all_day_anchoring():
    # Fri Dec 4, 2026 18:00 PST == Sat Dec 5, 2026 02:00 UTC == Sat Dec 5, 2026 07:30 IST
    pst_tz = resolve_tzinfo("America/Los_Angeles")
    timed_mtg = CalendarMeeting(
        id="cross-midnight-1",
        title="Global Handoff",
        start_time=datetime(2026, 12, 4, 18, 0, tzinfo=pst_tz),
        end_time=datetime(2026, 12, 4, 19, 0, tzinfo=pst_tz),
        platform="teams",
    )
    all_day_mtg = CalendarMeeting(
        id="holiday-1",
        title="Company Holiday",
        start_time=datetime(2026, 12, 4, 0, 0),
        end_time=datetime(2026, 12, 5, 0, 0),
        is_all_day=True,
    )

    # In Pacific: timed meeting is Friday Dec 4, 6:00 PM - 7:00 PM
    set_display_timezone("America/Los_Angeles")
    assert timed_mtg.local_start_time.date() == date(2026, 12, 4)
    assert timed_mtg.local_start_time.hour == 18
    assert timed_mtg.occurs_on_date(date(2026, 12, 4)) is True
    assert timed_mtg.occurs_on_date(date(2026, 12, 5)) is False
    assert all_day_mtg.local_dates == [date(2026, 12, 4)]

    # Switch to India (IST): timed meeting rolls over to Saturday Dec 5, 7:30 AM - 8:30 AM!
    set_display_timezone("Asia/Kolkata")
    assert timed_mtg.local_start_time.date() == date(2026, 12, 5)
    assert timed_mtg.local_start_time.hour == 7
    assert timed_mtg.local_start_time.minute == 30
    assert timed_mtg.occurs_on_date(date(2026, 12, 5)) is True
    assert timed_mtg.occurs_on_date(date(2026, 12, 4)) is False
    # All-day floating event stays anchored on Dec 4!
    assert all_day_mtg.local_dates == [date(2026, 12, 4)]


def test_exporter_and_intelligence_deadline_honor_display_timezone():
    # Fri Dec 4, 2026 20:00 PST == Sat Dec 5, 2026 09:30 IST
    ts_pst = "2026-12-04T20:00:00-08:00"

    set_display_timezone("America/Los_Angeles")
    fmt_pst = format_meeting_local_datetime(ts_pst)
    assert "Dec 4, 2026" in fmt_pst and "8:00 PM" in fmt_pst and "PST" in fmt_pst
    rel_pst = resolve_relative_due_date("by tomorrow", meeting_timestamp=ts_pst)
    assert rel_pst["resolved_date"] == "2026-12-05"

    set_display_timezone("Asia/Kolkata")
    fmt_ist = format_meeting_local_datetime(ts_pst)
    assert "Dec 5, 2026" in fmt_ist and "9:30 AM" in fmt_ist and "IST" in fmt_ist
    rel_ist = resolve_relative_due_date("by tomorrow", meeting_timestamp=ts_pst)
    assert rel_ist["resolved_date"] == "2026-12-06"


def test_calendar_multi_timezone_week_gutters_and_one_click_primary_swap(tmp_path):
    app = _ensure_qapp()
    cfg = AppConfig(
        storage_dir=str(tmp_path),
        display_timezone="America/Los_Angeles",
        calendar_secondary_timezones=["Asia/Kolkata", "America/New_York"],
    )
    ctrl = AppController(config=cfg)
    page = None
    settings_w = None
    try:
        # Dec 4, 2026 06:00 PST (19:30 IST / 09:00 EST) + Fri 18:00 PST (Sat 07:30 IST)
        pst_tz = resolve_tzinfo("America/Los_Angeles")
        meetings = [
            CalendarMeeting(
                id="scrum-1",
                title="Daily Scrum - PLM North America",
                start_time=datetime(2026, 12, 4, 6, 0, tzinfo=pst_tz),
                end_time=datetime(2026, 12, 4, 6, 30, tzinfo=pst_tz),
                platform="teams",
            ),
            CalendarMeeting(
                id="late-handoff",
                title="APAC Engineering Handoff",
                start_time=datetime(2026, 12, 4, 18, 0, tzinfo=pst_tz),
                end_time=datetime(2026, 12, 4, 19, 0, tzinfo=pst_tz),
                platform="zoom",
            ),
        ]
        fake_acc = [{
            "account_id": "ics:test",
            "provider_type": "ics",
            "enabled": True,
            "is_authenticated": True,
            "is_healthy": True,
            "connection_state": "connected",
        }]
        with patch.object(ctrl, "list_connected_calendar_accounts", return_value=fake_acc), \
             patch.object(ctrl.calendar_engine, "get_upcoming_meetings", return_value=meetings):
            page = CalendarPage(ctrl)
            settings_w = SettingsWorkspaceWidget(ctrl)
            page._anchor_date = date(2026, 12, 4)
            page.set_view_mode("week")
            page.show()
            app.processEvents()

            # 1. Verify 3 parallel timezone columns rendered in Week Grid (Pacific Primary + India + Eastern)
            assert page.time_grid.gutter.total_columns() == 3
            assert page.time_grid.gutter.total_width() == 56 * 3
            assert len(page.time_grid.tz_header_buttons) == 3
            assert page.time_grid.tz_header_buttons[0][0] == "America/Los_Angeles"
            assert page.time_grid.tz_header_buttons[1][0] == "Asia/Kolkata"
            assert page.time_grid.tz_header_buttons[2][0] == "America/New_York"
            assert "PST" in page.btn_timezone_pill.text()
            assert "+2" in page.btn_timezone_pill.text()

            # Inspector shows primary PST time + secondary IST & EST world-time conversions
            page.inspect_meeting(meetings[0])
            app.processEvents()
            insp_txt = page.lbl_insp_time.text()
            assert "6:00 AM" in insp_txt and "PST" in insp_txt
            assert "7:30 PM" in insp_txt and "IST" in insp_txt
            assert "9:00 AM" in insp_txt and "EST" in insp_txt

            # 2. ONE-CLICK PROMOTION: Click the secondary India column header in the Week Grid!
            india_hdr_btn = page.time_grid.tz_header_buttons[1][1]
            india_hdr_btn.click()
            app.processEvents()

            # India is now Primary globally; Pacific was preserved in secondary slot!
            assert get_display_timezone_id() == "Asia/Kolkata"
            assert ctrl.config.display_timezone == "Asia/Kolkata"
            assert "America/Los_Angeles" in ctrl.config.calendar_secondary_timezones
            assert "America/New_York" in ctrl.config.calendar_secondary_timezones
            assert page.time_grid.tz_header_buttons[0][0] == "Asia/Kolkata"
            assert "IST" in page.btn_timezone_pill.text()
            # Settings General dropdown updated automatically via controller.timezone_changed!
            assert settings_w.combo_timezone.currentData() == "Asia/Kolkata"

            # 3. Verify Month View also reflects India timezone (late-handoff shifted to Sat Dec 5!)
            page.set_view_mode("month")
            app.processEvents()
            assert meetings[1].occurs_on_date(date(2026, 12, 5)) is True
            assert meetings[1].occurs_on_date(date(2026, 12, 4)) is False
    finally:
        if settings_w is not None:
            settings_w.teardown()
            settings_w.close()
        if page is not None:
            page.close()
        ctrl.shutdown()
