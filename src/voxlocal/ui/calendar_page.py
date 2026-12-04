"""
VOX 2027 Calendar Workspace — Google Material 3 Experience.

Features:
- 7 distinct purpose-built views: Today, Tomorrow, This Week, Upcoming, Day (hourly grid), Week (5/7-day grid), Month (full matrix)
- Collapsible Mini-Month Navigator with meeting indicator dots & instant date jumping
- Honest sync status pill & banner (Syncing / Healthy / Offline Cached / Sync Error with Retry)
- Smart Calendar <-> Recorded VOX Meeting interconnection (Summary, Transcript, Ask VOX & Recurring Series History)
- Responsive Light & Dark Material 3 theme architecture + keyboard shortcuts (T, D, W, M, A, Left/Right, R)
"""

from __future__ import annotations

import calendar as pycal
import html
import os
import re
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from PyQt6.QtCore import QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QGuiApplication, QKeyEvent
from PyQt6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from voxlocal.calendar.auth_service import sanitize_oauth_error_for_user
from voxlocal.calendar.base import CalendarMeeting
from voxlocal.calendar.graph_provider import copy_to_clipboard_win32
from voxlocal.calendar.meeting_linker import (
    find_series_history_for_event,
    match_calendar_events_to_recordings,
)
from voxlocal.core.logger import get_logger
from voxlocal.ui.calendar_views import (
    VoxMiniMonthWidget,
    VoxMonthGridWidget,
    VoxTimeGridWidget,
    VoxWeekDistributionBar,
    platform_palette,
)
from voxlocal.core.timezone_service import (
    canonicalize_timezone_id,
    convert_to_display_tz,
    convert_to_tz,
    get_display_timezone_id,
    get_tz_city_label,
    get_tz_display_name,
    get_tz_offset_str,
    get_tz_short_label,
    list_selectable_timezones,
    normalize_secondary_timezones,
    now_in_display_tz,
    today_in_display_tz,
)
from voxlocal.ui.icons import get_icon
from voxlocal.ui.meeting_ui_helpers import VoxFlatComboBox, VoxInfoTooltipButton
from voxlocal.ui.theme import get_dialog_stylesheet, get_scrollbar_qss, get_theme_tokens, get_ui_font

logger = get_logger("ui.calendar_page")

_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _strip_html(text: str) -> str:
    if not text:
        return ""
    cleaned = _HTML_TAG_RE.sub(" ", html.unescape(text))
    return re.sub(r"[ \t]+", " ", cleaned).strip()


def _as_local(dt: Optional[datetime]) -> datetime:
    if dt is None:
        return now_in_display_tz()
    if dt.tzinfo is None:
        return convert_to_display_tz(dt.replace(tzinfo=timezone.utc))
    return convert_to_display_tz(dt)


def _provider_display_info(provider_type: str) -> Tuple[str, str]:
    pt = (provider_type or "").lower()
    mapping = {
        "ms_graph": ("M", "Microsoft Outlook"),
        "google": ("G", "Google Calendar"),
        "zoom": ("Z", "Zoom"),
        "ics": ("ICS", "Calendar Feed (.ics)"),
        "outlook_mapi": ("O", "Classic Outlook (MAPI)"),
        "local_mapi": ("O", "Classic Outlook (MAPI)"),
    }
    return mapping.get(pt, ("C", pt.replace("_", " ").title() or "Calendar"))


def _platform_display_info(platform: str, tokens: Dict[str, Any]) -> Tuple[str, str]:
    p = (platform or "generic").lower()
    mapping = {
        "teams": ("Microsoft Teams", str(tokens.get("platform_teams", "#5B5FC7"))),
        "meet": ("Google Meet", str(tokens.get("platform_meet", "#0F9D58"))),
        "zoom": ("Zoom", str(tokens.get("platform_zoom", "#1D74F5"))),
        "webex": ("Cisco Webex", str(tokens.get("platform_webex", "#0284C7"))),
        "in_person": ("In Person", str(tokens.get("text_muted", "#736E62"))),
    }
    return mapping.get(p, ("Calendar Event", str(tokens.get("primary_btn_bg", "#1967D2"))))


def _account_kind_label(kind: str) -> str:
    k = (kind or "").strip().lower()
    if k == "personal":
        return "Personal"
    if k in {"work", "corporate", "business"}:
        return "Work / Org"
    if k == "school":
        return "School"
    return ""


def _state_display_info(state: str, is_healthy: bool, enabled: bool) -> Tuple[str, str]:
    if not enabled or (state or "").lower() in {"disabled", "paused"}:
        return ("Paused", "muted")
    st = (state or "").strip().lower()
    if st == "syncing":
        return ("Syncing...", "info")
    if st in {"offline_cached", "network_offline"}:
        return ("Offline (Cached)", "muted")
    if st == "expired":
        return ("Expired — Reconnect", "warn")
    if st in {"admin_approval_required", "admin_blocked"}:
        return ("Admin Approval Needed", "warn")
    if st in {"failed", "sync_error"}:
        return ("Sync Error", "warn")
    if st == "disconnected":
        return ("Disconnected", "muted")
    if st == "connected" or is_healthy:
        return ("Connected", "ok")
    return ("Connected", "ok") if is_healthy else ("Attention Needed", "warn")


def _format_last_sync(raw_ts: Any) -> str:
    if not raw_ts:
        return "Not synced yet"
    dt: Optional[datetime] = None
    if isinstance(raw_ts, datetime):
        dt = raw_ts
    elif isinstance(raw_ts, str):
        try:
            dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
        except Exception:
            return "Synced recently"
    if dt is None:
        return "Not synced yet"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    now = datetime.now(timezone.utc)
    diff = max(0, int((now - dt.astimezone(timezone.utc)).total_seconds()))
    if diff < 45:
        return "Synced just now"
    if diff < 3600:
        return f"Synced {diff // 60}m ago"
    if diff < 86400:
        return f"Synced {diff // 3600}h ago"
    return f"Synced {diff // 86400}d ago"


def _format_time_window(m: CalendarMeeting) -> Tuple[str, str]:
    """Return (time_range_str, status_or_day_str) using actual event dates and active display timezone."""
    try:
        ls = m.local_start_time
        le = m.local_end_time
        tz_abbr = get_tz_short_label(get_display_timezone_id(), ref_dt=ls)
        tz_short = f" {tz_abbr}" if tz_abbr and len(tz_abbr) <= 5 else ""
        if bool(getattr(m, "is_all_day", False)):
            dates = m.local_dates
            if len(dates) > 1:
                time_str = f"All day · {dates[0].strftime('%b %d')} – {dates[-1].strftime('%b %d')}"
            else:
                time_str = "All day"
        else:
            start_fmt = ls.strftime("%I:%M %p").lstrip("0")
            end_fmt = le.strftime("%I:%M %p").lstrip("0")
            time_str = f"{start_fmt} – {end_fmt}{tz_short}"
    except Exception:
        time_str = "Scheduled"
        ls = now_in_display_tz()
        le = ls

    now_local = now_in_display_tz()
    try:
        if m.is_all_day:
            if m.is_today:
                rel = "Today"
            elif m.is_tomorrow:
                rel = "Tomorrow"
            elif m.is_past:
                rel = f"Ended · {ls.strftime('%b %d')}"
            else:
                rel = ls.strftime("%a, %b %d")
        elif ls <= now_local <= le:
            rel = "Happening now"
        elif le < now_local:
            rel = "Ended" if m.is_today else ls.strftime("%a, %b %d")
        elif m.is_today:
            rel = "Today"
        elif m.is_tomorrow:
            rel = f"Tomorrow · {ls.strftime('%b %d')}"
        else:
            rel = ls.strftime("%a, %b %d")
    except Exception:
        rel = ""
    return time_str, rel


def _fmt_duration(total_mins: int) -> str:
    if total_mins <= 0:
        return "0m"
    h, m = divmod(total_mins, 60)
    if h and m:
        return f"{h}h {m}m"
    if h:
        return f"{h}h"
    return f"{m}m"


class CalendarSelectionDialog(QDialog):
    """Modal allowing users to pick which calendars within a connected account to synchronize."""

    _loaded = pyqtSignal(list)

    def __init__(
        self,
        controller: Any,
        account: Dict[str, Any],
        theme: str = "light",
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.controller = controller
        self.account = dict(account)
        self._theme = "dark" if (theme or "").lower() == "dark" else "light"
        self._checkboxes: List[Tuple[str, QCheckBox]] = []
        self._selected_ids: List[str] = list(self.account.get("selected_calendars") or [])

        ident = self.account.get("account_email") or self.account.get("display_name") or self.account.get("account_id", "")
        self.setWindowTitle(f"Select Calendars — {ident}")
        self.setModal(True)
        self.setMinimumSize(460, 420)
        self._loaded.connect(self._populate_calendars)

        self._build_ui()
        self.apply_theme(self._theme)
        self._load_async()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 22, 24, 20)
        root.setSpacing(12)

        lbl_title = QLabel("Choose Calendars to Sync")
        lbl_title.setFont(get_ui_font(18, 600))
        root.addWidget(lbl_title)

        ident = self.account.get("account_email") or self.account.get("display_name") or "Account"
        lbl_sub = QLabel(f"Only checked calendars from {ident} will appear in VOX Calendar and Notetaker.")
        lbl_sub.setWordWrap(True)
        lbl_sub.setObjectName("onbSub")
        root.addWidget(lbl_sub)

        sel_row = QHBoxLayout()
        btn_all = QPushButton("Select All")
        btn_all.setObjectName("secondaryBtn")
        btn_all.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_all.clicked.connect(lambda: self._set_all_checked(True))
        sel_row.addWidget(btn_all)

        btn_none = QPushButton("Clear")
        btn_none.setObjectName("secondaryBtn")
        btn_none.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_none.clicked.connect(lambda: self._set_all_checked(False))
        sel_row.addWidget(btn_none)
        sel_row.addStretch(1)
        root.addLayout(sel_row)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._list_host = QWidget()
        self._list_lay = QVBoxLayout(self._list_host)
        self._list_lay.setContentsMargins(4, 4, 4, 4)
        self._list_lay.setSpacing(8)
        self._lbl_loading = QLabel("Loading calendars from your account...")
        self._list_lay.addWidget(self._lbl_loading)
        self._list_lay.addStretch(1)
        scroll.setWidget(self._list_host)
        root.addWidget(scroll, 1)

        footer = QHBoxLayout()
        footer.addStretch(1)
        btn_cancel = QPushButton("Cancel")
        btn_cancel.setObjectName("secondaryBtn")
        btn_cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_cancel.clicked.connect(self.reject)
        footer.addWidget(btn_cancel)

        self.btn_save = QPushButton("Save Selection")
        self.btn_save.setObjectName("fathomBtn")
        self.btn_save.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_save.clicked.connect(self._save)
        footer.addWidget(self.btn_save)
        root.addLayout(footer)

    def _load_async(self) -> None:
        cached = list(self.account.get("available_calendars") or [])
        if cached:
            self._populate_calendars(cached)

        account_id = str(self.account.get("account_id") or "")
        if not account_id or not hasattr(self.controller, "fetch_account_calendars"):
            if not cached:
                self._populate_calendars([])
            return

        def _worker() -> None:
            try:
                cals = self.controller.fetch_account_calendars(account_id) or []
            except Exception as exc:
                logger.debug("fetch_account_calendars failed: %s", exc)
                cals = cached
            try:
                self._loaded.emit(list(cals))
            except RuntimeError:
                pass

        threading.Thread(target=_worker, daemon=True, name="VoxCalPicker").start()

    def _populate_calendars(self, calendars: List[Dict[str, Any]]) -> None:
        self._checkboxes.clear()
        while self._list_lay.count():
            item = self._list_lay.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        if not calendars:
            lbl = QLabel("No selectable sub-calendars returned. Your primary calendar will be synced automatically.")
            lbl.setWordWrap(True)
            self._list_lay.addWidget(lbl)
            self._list_lay.addStretch(1)
            return

        selected_set = set(self._selected_ids or [])
        for cal in calendars:
            cid = str(cal.get("id") or "")
            name = str(cal.get("name") or cid or "Calendar")
            is_primary = bool(cal.get("primary"))
            if is_primary:
                name = f"{name} (Primary)"
            cb = QCheckBox(name)
            checked = (cid in selected_set) if selected_set else (bool(cal.get("selected", True)) or is_primary)
            cb.setChecked(checked)
            self._checkboxes.append((cid, cb))
            self._list_lay.addWidget(cb)
        self._list_lay.addStretch(1)

    def _set_all_checked(self, state: bool) -> None:
        for _cid, cb in self._checkboxes:
            cb.setChecked(state)

    def selected_calendar_ids(self) -> List[str]:
        return [cid for cid, cb in self._checkboxes if cb.isChecked() and cid]

    def _save(self) -> None:
        ids = self.selected_calendar_ids()
        account_id = str(self.account.get("account_id") or "")
        if account_id and hasattr(self.controller, "set_account_selected_calendars"):
            self.controller.set_account_selected_calendars(account_id, ids)
        self.accept()

    def apply_theme(self, theme_name: str) -> None:
        self._theme = "dark" if (theme_name or "").lower() == "dark" else "light"
        self.setStyleSheet(get_dialog_stylesheet(self._theme))


class VoxTimezonePopoverDialog(QDialog):
    """
    Google Material 3 Time Zone Switcher & Multi-Zone Week/Day Manager.
    Allows switching the global Primary Display Time Zone and managing up to 3
    secondary parallel time zones for Week & Day views with 1-click Make Primary.
    """

    def __init__(self, controller: Any, theme: str = "light", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.controller = controller
        self._theme = "dark" if (theme or "").lower() == "dark" else "light"
        self.setWindowTitle("Time Zones")
        self.setModal(True)
        self.setMinimumWidth(468)
        self.setMaximumWidth(540)
        self._build_ui()
        self.apply_theme(self._theme)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 18)
        root.setSpacing(14)

        hdr = QHBoxLayout()
        hdr.setSpacing(8)
        lbl_title = QLabel("Time Zones")
        lbl_title.setFont(get_ui_font(16, 600))
        hdr.addWidget(lbl_title)
        hdr.addStretch(1)
        self.btn_reset_local = QPushButton("Reset to Local")
        self.btn_reset_local.setObjectName("tzPopMiniBtn")
        self.btn_reset_local.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_reset_local.clicked.connect(self._on_reset_local)
        hdr.addWidget(self.btn_reset_local)
        root.addLayout(hdr)

        lbl_sub = QLabel(
            "Primary time zone updates all Calendar views (Month, Week, Day, Upcoming), Home, Notetaker & exports."
        )
        lbl_sub.setObjectName("onbSub")
        lbl_sub.setWordWrap(True)
        root.addWidget(lbl_sub)

        # Section 1: Primary Display Time Zone
        lbl_prim = QLabel("PRIMARY DISPLAY TIME ZONE")
        lbl_prim.setStyleSheet("font-size: 10.5px; font-weight: 700; letter-spacing: 0.6px;")
        root.addWidget(lbl_prim)

        self.cmb_primary = VoxFlatComboBox(theme=self._theme, height=34, min_width=320)
        self.cmb_primary.setAccessibleName("Primary display time zone")
        for item in list_selectable_timezones():
            self.cmb_primary.addItem(item["label"], item["id"])
        self.cmb_primary.currentIndexChanged.connect(self._on_primary_changed)
        root.addWidget(self.cmb_primary)

        self.lbl_prim_now = QLabel("")
        self.lbl_prim_now.setObjectName("onbSub")
        root.addWidget(self.lbl_prim_now)

        # Divider
        sep = QFrame()
        sep.setObjectName("tzPopSep")
        sep.setFrameShape(QFrame.Shape.NoFrame)
        sep.setFixedHeight(1)
        root.addWidget(sep)

        # Section 2: Secondary Time Zones (Week & Day Grid Columns)
        sec_hdr = QHBoxLayout()
        sec_hdr.setSpacing(10)
        lbl_sec = QLabel("WEEK & DAY TIME ZONES")
        lbl_sec.setStyleSheet("font-size: 10.5px; font-weight: 700; letter-spacing: 0.6px;")
        sec_hdr.addWidget(lbl_sec)
        sec_hdr.addStretch(1)
        self.btn_preset_global = QPushButton("Pacific + India + Eastern")
        self.btn_preset_global.setObjectName("tzPopMiniBtn")
        self.btn_preset_global.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_preset_global.setToolTip("Show Pacific, India, and Eastern time zones side-by-side")
        self.btn_preset_global.clicked.connect(self._on_apply_preset)
        sec_hdr.addWidget(self.btn_preset_global)
        root.addLayout(sec_hdr)

        self.sec_list_host = QWidget()
        self.sec_list_lay = QVBoxLayout(self.sec_list_host)
        self.sec_list_lay.setContentsMargins(0, 0, 0, 0)
        self.sec_list_lay.setSpacing(6)
        root.addWidget(self.sec_list_host)

        add_row = QHBoxLayout()
        add_row.setSpacing(8)
        self.cmb_add_sec = VoxFlatComboBox(theme=self._theme, height=32, min_width=240)
        self.cmb_add_sec.setAccessibleName("Add secondary time zone")
        self.cmb_add_sec.addItem("+ Add time zone to Week & Day view...", "")
        for item in list_selectable_timezones():
            if item["id"] == "local":
                continue
            self.cmb_add_sec.addItem(f"{item['city']} ({item['short']} · {item['offset']})", item["id"])
        self.cmb_add_sec.currentIndexChanged.connect(self._on_add_secondary)
        add_row.addWidget(self.cmb_add_sec, 1)
        root.addLayout(add_row)

        footer = QHBoxLayout()
        footer.addStretch(1)
        btn_done = QPushButton("Done")
        btn_done.setObjectName("fathomBtn")
        btn_done.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_done.clicked.connect(self.accept)
        footer.addWidget(btn_done)
        root.addLayout(footer)

    def _sync_state(self) -> None:
        cfg = getattr(self.controller, "config", None)
        prim_id = canonicalize_timezone_id(getattr(cfg, "display_timezone", "local") if cfg else get_display_timezone_id())
        sec_ids = normalize_secondary_timezones(
            list(getattr(cfg, "calendar_secondary_timezones", []) or []) if cfg else [],
            primary_tz_id=prim_id,
            max_secondary=3,
        )

        self.cmb_primary.blockSignals(True)
        for i in range(self.cmb_primary.count()):
            if self.cmb_primary.itemData(i) == prim_id:
                self.cmb_primary.setCurrentIndex(i)
                break
        self.cmb_primary.blockSignals(False)

        self.btn_reset_local.setVisible(prim_id != "local")
        now_p = now_in_display_tz()
        abbr = get_tz_short_label(prim_id, ref_dt=now_p)
        off = get_tz_offset_str(prim_id, ref_dt=now_p)
        self.lbl_prim_now.setText(
            f"Current time: {now_p.strftime('%a, %b %d · %I:%M %p').replace(' 0', ' ')} {abbr} ({off})"
        )

        while self.sec_list_lay.count():
            it = self.sec_list_lay.takeAt(0)
            w = it.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()

        t = get_theme_tokens(self._theme)
        if not sec_ids:
            empty = QLabel("Single time zone view. Add up to 3 extra zones to compare side-by-side in Week & Day views.")
            empty.setObjectName("onbSub")
            empty.setWordWrap(True)
            self.sec_list_lay.addWidget(empty)
        else:
            now_utc = datetime.now(timezone.utc)
            for tid in sec_ids:
                row_f = QFrame()
                row_f.setObjectName("tzPopRowCard")
                rl = QHBoxLayout(row_f)
                rl.setContentsMargins(12, 7, 8, 7)
                rl.setSpacing(8)

                city = get_tz_city_label(tid)
                s_abbr = get_tz_short_label(tid, ref_dt=now_utc)
                s_off = get_tz_offset_str(tid, ref_dt=now_utc)
                col_now = convert_to_tz(now_utc, tid)
                now_str = col_now.strftime("%I:%M %p").lstrip("0")

                lbl_info = QLabel(f"<b>{html.escape(city)}</b> ({html.escape(s_abbr)}) · {html.escape(now_str)}")
                lbl_info.setToolTip(f"{city} ({s_off})")
                lbl_info.setStyleSheet(f"font-size: 12.5px; color: {t['text_primary']}; background: transparent; border: none;")
                rl.addWidget(lbl_info, 1)

                btn_make = QPushButton("Make Primary")
                btn_make.setObjectName("tzPopPrimaryBtn")
                btn_make.setCursor(Qt.CursorShape.PointingHandCursor)
                btn_make.setFixedHeight(26)
                btn_make.clicked.connect(lambda _=False, target=tid: self._on_make_primary(target))
                rl.addWidget(btn_make)

                btn_rm = QPushButton("×")
                btn_rm.setObjectName("tzPopRemoveBtn")
                btn_rm.setCursor(Qt.CursorShape.PointingHandCursor)
                btn_rm.setFixedSize(26, 26)
                btn_rm.setToolTip(f"Remove {city}")
                btn_rm.clicked.connect(lambda _=False, target=tid: self._on_remove_secondary(target))
                rl.addWidget(btn_rm)

                self.sec_list_lay.addWidget(row_f)

        self.cmb_add_sec.setEnabled(len(sec_ids) < 3)

    def _on_primary_changed(self) -> None:
        tz_id = str(self.cmb_primary.currentData() or "local")
        if hasattr(self.controller, "set_display_timezone"):
            self.controller.set_display_timezone(tz_id)
        self._sync_state()

    def _on_reset_local(self) -> None:
        if hasattr(self.controller, "set_display_timezone"):
            self.controller.set_display_timezone("local")
        self._sync_state()

    def _on_add_secondary(self) -> None:
        tz_id = str(self.cmb_add_sec.currentData() or "").strip()
        if not tz_id:
            return
        cfg = getattr(self.controller, "config", None)
        cur = list(getattr(cfg, "calendar_secondary_timezones", []) or []) if cfg else []
        if tz_id not in cur:
            cur.append(tz_id)
        if hasattr(self.controller, "set_secondary_timezones"):
            self.controller.set_secondary_timezones(cur)
        self.cmb_add_sec.blockSignals(True)
        self.cmb_add_sec.setCurrentIndex(0)
        self.cmb_add_sec.blockSignals(False)
        self._sync_state()

    def _on_remove_secondary(self, tz_id: str) -> None:
        cfg = getattr(self.controller, "config", None)
        cur = [x for x in (list(getattr(cfg, "calendar_secondary_timezones", []) or []) if cfg else []) if x != tz_id]
        if hasattr(self.controller, "set_secondary_timezones"):
            self.controller.set_secondary_timezones(cur)
        self._sync_state()

    def _on_make_primary(self, tz_id: str) -> None:
        if hasattr(self.controller, "promote_secondary_timezone_to_primary"):
            self.controller.promote_secondary_timezone_to_primary(tz_id)
        elif hasattr(self.controller, "set_display_timezone"):
            self.controller.set_display_timezone(tz_id)
        self._sync_state()

    def _on_apply_preset(self) -> None:
        if hasattr(self.controller, "set_secondary_timezones"):
            self.controller.set_secondary_timezones(["America/Los_Angeles", "Asia/Kolkata", "America/New_York"])
        self._sync_state()

    def apply_theme(self, theme_name: str) -> None:
        self._theme = "dark" if (theme_name or "").lower() == "dark" else "light"
        t = get_theme_tokens(self._theme)
        self.setStyleSheet(
            get_dialog_stylesheet(self._theme)
            + f"""
            QFrame#tzPopSep {{
                background: {t['outline_variant']};
                border: none;
            }}
            QFrame#tzPopRowCard {{
                background: {t['surface_container_low']};
                border: 1px solid {t['outline_variant']};
                border-radius: 10px;
            }}
            QPushButton#tzPopMiniBtn {{
                background: {t['surface_container']};
                color: {t['text_secondary']};
                border: 1px solid {t['outline_variant']};
                border-radius: 12px;
                padding: 3px 11px;
                min-height: 20px;
                font-size: 11.5px;
                font-weight: 600;
            }}
            QPushButton#tzPopMiniBtn:hover {{
                background: {t['surface_hover']};
                color: {t['text_primary']};
                border-color: {t['border']};
            }}
            QPushButton#tzPopPrimaryBtn {{
                background: {t['accent_dawn']};
                color: {t['accent_dawn_text']};
                border: 1px solid {t['accent_dawn']};
                border-radius: 13px;
                padding: 0px 12px;
                min-height: 0px;
                font-size: 11.5px;
                font-weight: 600;
            }}
            QPushButton#tzPopPrimaryBtn:hover {{
                background: {t['primary_btn_bg']};
                color: {t['primary_btn_text']};
                border-color: {t['primary_btn_bg']};
            }}
            QPushButton#tzPopRemoveBtn {{
                background: transparent;
                color: {t['text_secondary']};
                border: 1px solid transparent;
                border-radius: 13px;
                padding: 0px;
                min-width: 0px;
                min-height: 0px;
                font-size: 15px;
                font-weight: 700;
            }}
            QPushButton#tzPopRemoveBtn:hover {{
                background: {t['surface_hover']};
                color: {t['text_primary']};
                border-color: {t['outline_variant']};
            }}
            """
        )
        if hasattr(self, "cmb_primary"):
            self.cmb_primary.set_theme(self._theme)
        if hasattr(self, "cmb_add_sec"):
            self.cmb_add_sec.set_theme(self._theme)
        self._sync_state()


class CalendarMeetingDetailsDialog(QDialog):
    """Polished modal inspection view for a calendar event with linked Summary/Transcript jumps."""

    prepare_notetaker_clicked = pyqtSignal(object)
    open_recording_clicked = pyqtSignal(int)
    open_section_clicked = pyqtSignal(int, str)

    def __init__(
        self,
        meeting: CalendarMeeting,
        controller: Any,
        recording_id: Optional[int] = None,
        recording_info: Optional[Dict[str, Any]] = None,
        theme: str = "light",
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.meeting = meeting
        self.controller = controller
        self.recording_info = recording_info
        self.recording_id = recording_id or (int(recording_info["meeting_id"]) if recording_info else None)
        self._theme = "dark" if (theme or "").lower() == "dark" else "light"

        self.setWindowTitle(f"Meeting Details — {meeting.title or 'Untitled'}")
        self.setModal(True)
        self.setMinimumSize(580, 500)
        self._build_ui()
        self.apply_theme(self._theme)

    def _build_ui(self) -> None:
        t = get_theme_tokens(self._theme)
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 22, 24, 20)
        root.setSpacing(14)

        plat_label, plat_accent, plat_bg, plat_fg = platform_palette(self.meeting.platform, self._theme)
        top_pills = QHBoxLayout()
        top_pills.setSpacing(6)
        p_pill = QLabel(plat_label)
        p_pill.setStyleSheet(
            f"background: {plat_bg}; color: {plat_fg}; "
            "border-radius: 6px; padding: 2px 9px; font-size: 11px; font-weight: 700;"
        )
        top_pills.addWidget(p_pill)
        if self.meeting.is_all_day:
            ad_pill = QLabel("All Day")
            ad_pill.setStyleSheet(
                f"background: {t['chip_bg']}; color: {t['text_secondary']}; border-radius: 6px; padding: 2px 8px; font-size: 11px; font-weight: 600;"
            )
            top_pills.addWidget(ad_pill)
        if self.meeting.is_recurring:
            rec_pill = QLabel("Modified Occurrence" if self.meeting.is_modified_occurrence else "Recurring")
            rec_pill.setStyleSheet(
                f"background: {t['accent_dawn']}; color: {t['accent_dawn_text']}; border-radius: 6px; padding: 2px 8px; font-size: 11px; font-weight: 600;"
            )
            top_pills.addWidget(rec_pill)
        if self.recording_id:
            vr_pill = QLabel("Recorded in VOX")
            vr_pill.setStyleSheet(
                f"background: {t['accent_emerald_tint']}; color: {t['accent_emerald']}; border-radius: 6px; padding: 2px 8px; font-size: 11px; font-weight: 700;"
            )
            top_pills.addWidget(vr_pill)
        top_pills.addStretch(1)
        root.addLayout(top_pills)

        lbl_title = QLabel(self.meeting.title or "Untitled Meeting")
        lbl_title.setFont(get_ui_font(20, 600))
        lbl_title.setWordWrap(True)
        root.addWidget(lbl_title)

        time_str, rel_str = _format_time_window(self.meeting)
        tz_label = self.meeting.timezone_name or (self.meeting.local_start_time.tzname() or "Local Time")
        date_str = self.meeting.local_start_time.strftime("%A, %B %d, %Y")
        lbl_when = QLabel(f"{date_str}  ·  {time_str} ({tz_label})" + (f"  ·  {rel_str}" if rel_str else ""))
        lbl_when.setWordWrap(True)
        lbl_when.setStyleSheet(f"color: {t['text_secondary']}; font-size: 13px;")
        root.addWidget(lbl_when)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        sc_host = QWidget()
        sc_lay = QVBoxLayout(sc_host)
        sc_lay.setContentsMargins(0, 0, 4, 0)
        sc_lay.setSpacing(12)

        card = QFrame()
        card.setObjectName("voxCard")
        c_lay = QVBoxLayout(card)
        c_lay.setContentsMargins(16, 14, 16, 14)
        c_lay.setSpacing(10)

        def _add_row(label: str, value: str) -> None:
            if not value:
                return
            row = QHBoxLayout()
            row.setSpacing(10)
            k = QLabel(label)
            k.setFixedWidth(116)
            k.setStyleSheet(f"color: {t['text_muted']}; font-size: 12px; font-weight: 600;")
            k.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
            v = QLabel(value)
            v.setWordWrap(True)
            v.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            v.setStyleSheet(f"color: {t['text_primary']}; font-size: 13px;")
            row.addWidget(k)
            row.addWidget(v, 1)
            c_lay.addLayout(row)

        src_accounts = self.meeting.provider_account or (
            ", ".join(self.meeting.source_accounts or []) or self.meeting.calendar_provider_label
        )
        if self.meeting.calendar_name and self.meeting.calendar_name.lower() not in src_accounts.lower():
            src_accounts = f"{src_accounts} ({self.meeting.calendar_name})"
        _add_row("Calendar", src_accounts)
        _add_row("Platform", plat_label)
        org = self.meeting.organizer_name or self.meeting.organizer
        if org:
            _add_row("Organizer", org)
        if self.meeting.attendees:
            att_preview = ", ".join(self.meeting.attendees[:12])
            if len(self.meeting.attendees) > 12:
                att_preview += f" (+{len(self.meeting.attendees) - 12} more)"
            _add_row("Attendees", att_preview)
        if self.meeting.location and not str(self.meeting.location).startswith("http"):
            _add_row("Location", self.meeting.location)
        if self.meeting.join_url:
            _add_row("Meeting Link", self.meeting.join_url)

        desc = _strip_html(self.meeting.description)
        if desc:
            _add_row("Agenda / Notes", desc[:1400] + ("..." if len(desc) > 1400 else ""))

        sc_lay.addWidget(card)

        # Linked VOX Recording card if recorded
        if self.recording_id:
            rec_card = QFrame()
            rec_card.setObjectName("voxCard")
            rl = QVBoxLayout(rec_card)
            rl.setContentsMargins(16, 12, 16, 12)
            rl.setSpacing(8)
            rl_hdr = QLabel("LINKED VOX RECORDING & INTELLIGENCE")
            rl_hdr.setStyleSheet(f"color: {t['accent_emerald']}; font-size: 10.5px; font-weight: 700; letter-spacing: 0.6px;")
            rl.addWidget(rl_hdr)
            if self.recording_info and self.recording_info.get("brief_excerpt"):
                ex = QLabel(str(self.recording_info["brief_excerpt"]))
                ex.setWordWrap(True)
                ex.setStyleSheet(f"color: {t['text_secondary']}; font-size: 12.5px;")
                rl.addWidget(ex)
            jump_row = QHBoxLayout()
            jump_row.setSpacing(8)
            for lbl, sec in (("Open Summary", "summary"), ("Transcript", "transcript"), ("Ask VOX", "ask_vox")):
                jb = QPushButton(lbl)
                jb.setObjectName("dawnBtn" if sec == "summary" else "secondaryBtn")
                jb.setCursor(Qt.CursorShape.PointingHandCursor)
                jb.clicked.connect(lambda _=False, s=sec: self._on_open_section(s))
                jump_row.addWidget(jb)
            jump_row.addStretch(1)
            rl.addLayout(jump_row)
            sc_lay.addWidget(rec_card)

        sc_lay.addStretch(1)
        scroll.setWidget(sc_host)
        root.addWidget(scroll, 1)

        footer = QHBoxLayout()
        footer.setSpacing(8)
        if self.meeting.join_url:
            btn_join = QPushButton("Join Meeting")
            btn_join.setObjectName("fathomBtn")
            btn_join.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_join.clicked.connect(self._on_join)
            footer.addWidget(btn_join)

        if self.recording_id:
            btn_rec = QPushButton("Open Recording")
            btn_rec.setObjectName("dawnBtn")
            btn_rec.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_rec.clicked.connect(self._on_open_recording)
            footer.addWidget(btn_rec)

        btn_prep = QPushButton("Prepare Notetaker")
        btn_prep.setObjectName("secondaryBtn")
        btn_prep.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_prep.clicked.connect(self._on_prepare)
        footer.addWidget(btn_prep)

        footer.addStretch(1)
        btn_close = QPushButton("Close")
        btn_close.setObjectName("secondaryBtn")
        btn_close.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_close.clicked.connect(self.accept)
        footer.addWidget(btn_close)
        root.addLayout(footer)

    def _on_join(self) -> None:
        if hasattr(self.controller, "start_meeting_from_calendar"):
            self.controller.start_meeting_from_calendar(self.meeting)

    def _on_prepare(self) -> None:
        self.prepare_notetaker_clicked.emit(self.meeting)
        self.accept()

    def _on_open_recording(self) -> None:
        if self.recording_id:
            self.open_recording_clicked.emit(int(self.recording_id))
            self.accept()

    def _on_open_section(self, section: str) -> None:
        if self.recording_id:
            self.open_section_clicked.emit(int(self.recording_id), section)
            self.open_recording_clicked.emit(int(self.recording_id))
            self.accept()

    def apply_theme(self, theme_name: str) -> None:
        self._theme = "dark" if (theme_name or "").lower() == "dark" else "light"
        self.setStyleSheet(get_dialog_stylesheet(self._theme))


class CalendarPage(QWidget):
    """
    2027 Google Material 3 Dedicated Calendar Workspace.
    Unifies Today, Tomorrow, This Week, Upcoming, Day Time-Grid, Week Time-Grid, Month Matrix,
    Mini-Month navigation, honest sync feedback, and bidirectional Notetaker interconnection.
    """

    status_toast = pyqtSignal(str, str)
    prepare_notetaker_requested = pyqtSignal(object)
    open_meeting_recording_requested = pyqtSignal(int)
    open_meeting_section_requested = pyqtSignal(int, str)

    def __init__(self, controller: Any, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.controller = controller
        self._theme = str(getattr(controller, "theme", "light") or "light").lower()
        self._active_filter: str = "upcoming"  # today | tomorrow | week | upcoming
        self._view_mode: str = "agenda"        # agenda | timeline (Day) | week | month
        self._briefing_expanded: bool = False
        self._daily_summary_text: str = ""
        self._selected_account_filter: str = ""
        self._search_text: str = ""
        self._filter_buttons: Dict[str, QPushButton] = {}
        self._current_spotlight: Optional[CalendarMeeting] = None
        self._anchor_date: date = today_in_display_tz()
        self._week_show_weekends: bool = False
        self._inspected_meeting: Optional[CalendarMeeting] = None
        self._inspected_recording_id: Optional[int] = None
        self._inspected_recording_info: Optional[Dict[str, Any]] = None
        self._inspected_brief_md: str = ""
        self._right_panel_mode: str = "inspector"
        self._user_pinned_right_mode: bool = False
        self._week_day_columns: List[Tuple[date, QFrame]] = []
        self._mini_rail_visible: bool = True
        self._upcoming_limit: int = 35
        self._latest_recording_info_map: Dict[str, Dict[str, Any]] = {}

        self._search_debounce_timer = QTimer(self)
        self._search_debounce_timer.setSingleShot(True)
        self._search_debounce_timer.setInterval(200)
        self._search_debounce_timer.timeout.connect(self._refresh_meetings_only)

        self._dirty_refresh: bool = False
        self._refresh_coalesce_timer = QTimer(self)
        self._refresh_coalesce_timer.setSingleShot(True)
        self._refresh_coalesce_timer.setInterval(60)
        self._refresh_coalesce_timer.timeout.connect(self._run_coalesced_refresh)

        self._build_ui()
        self.apply_theme(self._theme)

        if hasattr(controller, "calendar_upcoming_changed"):
            controller.calendar_upcoming_changed.connect(lambda *_: self._schedule_background_refresh())
        if hasattr(controller, "calendar_accounts_changed"):
            controller.calendar_accounts_changed.connect(lambda *_: self._schedule_background_refresh())
        if hasattr(controller, "meetings_updated"):
            controller.meetings_updated.connect(lambda *_: self._schedule_background_refresh())
        if hasattr(controller, "timezone_changed"):
            controller.timezone_changed.connect(self._on_timezone_changed)
        engine = getattr(controller, "calendar_engine", None)
        if engine is not None:
            if hasattr(engine, "sync_started"):
                engine.sync_started.connect(self._on_sync_started_signal)
            if hasattr(engine, "sync_finished"):
                engine.sync_finished.connect(lambda *_: self._schedule_background_refresh())

        self._tick_timer = QTimer(self)
        self._tick_timer.setInterval(60000)
        self._tick_timer.timeout.connect(self._schedule_background_refresh)
        if self.isVisible():
            self._tick_timer.start()

    def _schedule_background_refresh(self) -> None:
        if not self.isVisible():
            self._dirty_refresh = True
            return
        self._refresh_coalesce_timer.start()

    def _run_coalesced_refresh(self) -> None:
        if not self.isVisible():
            self._dirty_refresh = True
            return
        self._dirty_refresh = False
        self.refresh()

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        if hasattr(self, "_tick_timer") and not self._tick_timer.isActive():
            self._tick_timer.start()
        if getattr(self, "_dirty_refresh", False):
            self._dirty_refresh = False
            self.refresh()

    def hideEvent(self, event: Any) -> None:
        if hasattr(self, "_tick_timer") and self._tick_timer.isActive():
            self._tick_timer.stop()
        if hasattr(self, "_refresh_coalesce_timer") and self._refresh_coalesce_timer.isActive():
            self._refresh_coalesce_timer.stop()
        super().hideEvent(event)

    def closeEvent(self, event: Any) -> None:
        for tmr_attr in ("_tick_timer", "_search_debounce_timer", "_refresh_coalesce_timer"):
            tmr = getattr(self, tmr_attr, None)
            if tmr is not None and tmr.isActive():
                tmr.stop()
        super().closeEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        # Keyboard shortcuts when search input is not actively focused
        if hasattr(self, "txt_search") and self.txt_search.hasFocus():
            if event.key() == Qt.Key.Key_Escape:
                self.txt_search.clear()
                self.txt_search.clearFocus()
                event.accept()
                return
            super().keyPressEvent(event)
            return

        key = event.key()
        mods = event.modifiers()
        if mods == Qt.KeyboardModifier.NoModifier:
            if key == Qt.Key.Key_T:
                self._reset_anchor_today()
                event.accept()
                return
            if key == Qt.Key.Key_Left:
                self._shift_anchor_date(-1)
                event.accept()
                return
            if key == Qt.Key.Key_Right:
                self._shift_anchor_date(1)
                event.accept()
                return
            if key == Qt.Key.Key_D:
                self.set_view_mode("timeline")
                event.accept()
                return
            if key == Qt.Key.Key_W:
                self.set_view_mode("week")
                event.accept()
                return
            if key == Qt.Key.Key_M:
                self.set_view_mode("month")
                event.accept()
                return
            if key == Qt.Key.Key_A:
                self.set_view_mode("agenda")
                event.accept()
                return
            if key == Qt.Key.Key_R:
                self._on_sync_all_clicked()
                event.accept()
                return
        super().keyPressEvent(event)

    def resizeEvent(self, event: Any) -> None:
        super().resizeEvent(event)
        if hasattr(self, "left_mini_rail"):
            # Auto-hide left mini-calendar on compact widths so the schedule canvas stays roomy
            should_show = self._mini_rail_visible and self.width() >= 1060
            self.left_mini_rail.setVisible(should_show)

    # ------------------------------------------------------------------ UI Build
    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(24, 18, 24, 16)
        outer.setSpacing(12)

        # ---- Row 1: Calm Google Calendar Top Command Bar ----
        hdr = QHBoxLayout()
        hdr.setSpacing(10)

        self.btn_toggle_mini_rail = QPushButton("")
        self.btn_toggle_mini_rail.setObjectName("calIconGhostBtn")
        self.btn_toggle_mini_rail.setFixedSize(32, 32)
        self.btn_toggle_mini_rail.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_toggle_mini_rail.setToolTip("Toggle mini calendar sidebar")
        self.btn_toggle_mini_rail.clicked.connect(self._toggle_mini_rail)
        hdr.addWidget(self.btn_toggle_mini_rail)

        self.lbl_title = QLabel("Calendar")
        self.lbl_title.setFont(get_ui_font(22, 500))
        self.lbl_title.setAccessibleName("Calendar Workspace")
        hdr.addWidget(self.lbl_title)

        self.btn_cal_info = VoxInfoTooltipButton(
            "Connect Outlook (.ics or M365), Google Calendar, or Zoom. Browse Today, Tomorrow, This Week, Upcoming, "
            "Day, Week, and Month views — with automatic links to recorded VOX Summaries & Transcripts.\n\n"
            "Shortcuts: T (Today) · ←/→ (Prev/Next) · D (Day) · W (Week) · M (Month) · A (Agenda) · R (Sync)",
            theme=self._theme,
            accessible_name="About Calendar",
        )
        hdr.addWidget(self.btn_cal_info, 0, Qt.AlignmentFlag.AlignVCenter)

        # Hidden compatibility label
        self.lbl_subtitle = QLabel("Manage calendars, inspect schedules, and link meetings to Notetaker.")
        self.lbl_subtitle.setVisible(False)

        # Always-accessible Date Navigation cluster (Today + < > + Range Title)
        self.date_nav_bar = QFrame()
        self.date_nav_bar.setObjectName("calNavInline")
        nav_lay = QHBoxLayout(self.date_nav_bar)
        nav_lay.setContentsMargins(6, 0, 4, 0)
        nav_lay.setSpacing(5)

        self.btn_nav_today = QPushButton("Today")
        self.btn_nav_today.setObjectName("calSecondaryBtn")
        self.btn_nav_today.setFixedHeight(30)
        self.btn_nav_today.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_nav_today.setToolTip("Jump to Today (T)")
        self.btn_nav_today.clicked.connect(self._reset_anchor_today)
        nav_lay.addWidget(self.btn_nav_today)

        self.btn_nav_prev = QPushButton("")
        self.btn_nav_prev.setObjectName("calIconGhostBtn")
        self.btn_nav_prev.setFixedSize(28, 28)
        self.btn_nav_prev.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_nav_prev.setToolTip("Previous (←)")
        self.btn_nav_prev.clicked.connect(lambda: self._shift_anchor_date(-1))
        nav_lay.addWidget(self.btn_nav_prev)

        self.btn_nav_next = QPushButton("")
        self.btn_nav_next.setObjectName("calIconGhostBtn")
        self.btn_nav_next.setFixedSize(28, 28)
        self.btn_nav_next.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_nav_next.setToolTip("Next (→)")
        self.btn_nav_next.clicked.connect(lambda: self._shift_anchor_date(1))
        nav_lay.addWidget(self.btn_nav_next)

        self.lbl_nav_range = QLabel(self._anchor_date.strftime("%B %Y"))
        self.lbl_nav_range.setFont(get_ui_font(15, 600))
        nav_lay.addWidget(self.lbl_nav_range)

        self.btn_week_weekend = QPushButton("7-Day")
        self.btn_week_weekend.setCheckable(True)
        self.btn_week_weekend.setObjectName("calMiniBtn")
        self.btn_week_weekend.setFixedHeight(26)
        self.btn_week_weekend.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_week_weekend.setToolTip("Show Saturday & Sunday in Week Grid")
        self.btn_week_weekend.setVisible(False)
        self.btn_week_weekend.clicked.connect(self._toggle_week_weekends)
        nav_lay.addWidget(self.btn_week_weekend)
        hdr.addWidget(self.date_nav_bar)

        hdr.addStretch(1)

        # Calm M3 Time Zone Switcher Pill (click -> switch global TZ or add Week/Day parallel zones)
        self.btn_timezone_pill = QPushButton("IST")
        self.btn_timezone_pill.setObjectName("calTzPillBtn")
        self.btn_timezone_pill.setFixedHeight(30)
        self.btn_timezone_pill.setIconSize(QSize(13, 13))
        self.btn_timezone_pill.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_timezone_pill.setAccessibleName("Switch display time zone and multi-time-zone view")
        self.btn_timezone_pill.clicked.connect(self._open_timezone_popover)
        hdr.addWidget(self.btn_timezone_pill)

        # Honest Live Sync Health Pill (clickable -> Accounts / Retry)
        self.btn_sync_status_pill = QPushButton("Not Connected")
        self.btn_sync_status_pill.setObjectName("calSyncPill")
        self.btn_sync_status_pill.setFixedHeight(30)
        self.btn_sync_status_pill.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_sync_status_pill.clicked.connect(self._on_sync_status_pill_clicked)
        hdr.addWidget(self.btn_sync_status_pill)

        self.btn_sync_now = QPushButton(" Sync")
        self.btn_sync_now.setObjectName("calSecondaryBtn")
        self.btn_sync_now.setIconSize(QSize(13, 13))
        self.btn_sync_now.setFixedHeight(32)
        self.btn_sync_now.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_sync_now.setAccessibleName("Sync all calendars now")
        self.btn_sync_now.setToolTip("Refresh all connected calendars (R)")
        self.btn_sync_now.clicked.connect(self._on_sync_all_clicked)
        hdr.addWidget(self.btn_sync_now)

        self.btn_add_account = QPushButton(" Add Calendar")
        self.btn_add_account.setObjectName("calPrimaryBtn")
        self.btn_add_account.setIconSize(QSize(13, 13))
        self.btn_add_account.setFixedHeight(32)
        self.btn_add_account.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_add_account.setAccessibleName("Add calendar account")
        self.btn_add_account.clicked.connect(lambda: self._open_connect_dialog())
        hdr.addWidget(self.btn_add_account)
        outer.addLayout(hdr)

        # Compatibility KPI labels (updated cleanly in _render_kpis_and_spotlight without admin-dashboard bloat)
        self.lbl_kpi_today = QLabel("0")
        self.lbl_kpi_today_sub = QLabel("")
        self.lbl_kpi_accounts = QLabel("0")
        self.lbl_kpi_accounts_sub = QLabel("")
        self.lbl_kpi_health = QLabel("Idle")
        self.lbl_kpi_health_sub = QLabel("Not synced yet")
        for _compat in (
            self.lbl_kpi_today,
            self.lbl_kpi_today_sub,
            self.lbl_kpi_accounts,
            self.lbl_kpi_accounts_sub,
            self.lbl_kpi_health,
            self.lbl_kpi_health_sub,
        ):
            _compat.setVisible(False)

        # ---- Row 2: View Switcher + Filter + Search Ribbon ----
        ctrl_bar = QHBoxLayout()
        ctrl_bar.setSpacing(6)

        # Quick Focus Lenses: Today | Tomorrow | This Week | Upcoming
        for fid, label in (
            ("today", "Today"),
            ("tomorrow", "Tomorrow"),
            ("week", "This Week"),
            ("upcoming", "Upcoming"),
        ):
            btn = QPushButton(label)
            btn.setCheckable(True)
            btn.setObjectName("calFilterBtn")
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _=False, key=fid: self._on_focus_lens_clicked(key))
            ctrl_bar.addWidget(btn)
            self._filter_buttons[fid] = btn

        # Hairline divider between Focus Lenses and Calendar Grid Layouts
        sep = QFrame()
        sep.setFixedSize(1, 20)
        sep.setObjectName("calRibbonSep")
        ctrl_bar.addWidget(sep)

        # Calendar Layout Switcher: Agenda | Day | Week | Month
        self.btn_view_agenda = QPushButton("Agenda")
        self.btn_view_agenda.setCheckable(True)
        self.btn_view_agenda.setChecked(True)
        self.btn_view_agenda.setObjectName("calFilterBtnActive")
        self.btn_view_agenda.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_view_agenda.setToolTip("Chronological Agenda View (A)")
        self.btn_view_agenda.clicked.connect(lambda: self.set_view_mode("agenda"))
        ctrl_bar.addWidget(self.btn_view_agenda)

        self.btn_view_timeline = QPushButton("Day")
        self.btn_view_timeline.setCheckable(True)
        self.btn_view_timeline.setChecked(False)
        self.btn_view_timeline.setObjectName("calFilterBtn")
        self.btn_view_timeline.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_view_timeline.setToolTip("Hourly Day Timeline (D)")
        self.btn_view_timeline.clicked.connect(lambda: self.set_view_mode("timeline"))
        ctrl_bar.addWidget(self.btn_view_timeline)

        self.btn_view_week = QPushButton("Week")
        self.btn_view_week.setCheckable(True)
        self.btn_view_week.setChecked(False)
        self.btn_view_week.setObjectName("calFilterBtn")
        self.btn_view_week.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_view_week.setToolTip("Multi-Day Week Time-Grid (W)")
        self.btn_view_week.clicked.connect(lambda: self.set_view_mode("week"))
        ctrl_bar.addWidget(self.btn_view_week)

        self.btn_view_month = QPushButton("Month")
        self.btn_view_month.setCheckable(True)
        self.btn_view_month.setChecked(False)
        self.btn_view_month.setObjectName("calFilterBtn")
        self.btn_view_month.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_view_month.setToolTip("Full Month View (M)")
        self.btn_view_month.clicked.connect(lambda: self.set_view_mode("month"))
        ctrl_bar.addWidget(self.btn_view_month)

        ctrl_bar.addStretch(1)

        self.cmb_account_filter = VoxFlatComboBox(
            leading_icon_name="calendar",
            theme=self._theme,
            height=30,
            min_width=155,
        )
        self.cmb_account_filter.setObjectName("calCombo")
        self.cmb_account_filter.setMaximumWidth(220)
        self.cmb_account_filter.addItem("All Accounts", "")
        self.cmb_account_filter.currentIndexChanged.connect(self._on_account_filter_changed)
        ctrl_bar.addWidget(self.cmb_account_filter)

        self.txt_search = QLineEdit()
        self.txt_search.setObjectName("calSearchInput")
        self.txt_search.setPlaceholderText("Search meetings...")
        self.txt_search.setClearButtonEnabled(True)
        self.txt_search.setFixedHeight(30)
        self.txt_search.setFixedWidth(185)
        self._cal_search_action = self.txt_search.addAction(
            get_icon("search", "#64748B", 13), QLineEdit.ActionPosition.LeadingPosition
        )
        self.txt_search.textChanged.connect(self._on_search_changed)
        ctrl_bar.addWidget(self.txt_search)

        self.btn_toggle_briefing = QPushButton(" Daily Pulse")
        self.btn_toggle_briefing.setCheckable(True)
        self.btn_toggle_briefing.setChecked(False)
        self.btn_toggle_briefing.setObjectName("calPulseBtn")
        self.btn_toggle_briefing.setIconSize(QSize(13, 13))
        self.btn_toggle_briefing.setFixedHeight(30)
        self.btn_toggle_briefing.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_toggle_briefing.clicked.connect(self._toggle_briefing)
        ctrl_bar.addWidget(self.btn_toggle_briefing)

        outer.addLayout(ctrl_bar)

        # ---- Row 3: Sleek Account Health Pills Strip ----
        self.accounts_health_bar = QFrame()
        self.accounts_health_bar.setObjectName("calHealthStrip")
        health_outer = QHBoxLayout(self.accounts_health_bar)
        health_outer.setContentsMargins(10, 6, 10, 6)
        health_outer.setSpacing(8)
        self.accounts_health_lay = QHBoxLayout()
        self.accounts_health_lay.setSpacing(6)
        health_outer.addLayout(self.accounts_health_lay, 1)

        self.btn_toggle_accounts_panel = QPushButton("Accounts (0)")
        self.btn_toggle_accounts_panel.setCheckable(True)
        self.btn_toggle_accounts_panel.setObjectName("calMiniBtn")
        self.btn_toggle_accounts_panel.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_toggle_accounts_panel.clicked.connect(
            lambda: self.set_right_panel_mode(
                "accounts" if self._right_panel_mode != "accounts" else "inspector",
                user_initiated=True,
            )
        )
        health_outer.addWidget(self.btn_toggle_accounts_panel)
        outer.addWidget(self.accounts_health_bar)

        # ---- Honest Sync Alert Banner (hidden when healthy; shown on error or offline-cached) ----
        self.sync_alert_banner = QFrame()
        self.sync_alert_banner.setObjectName("calSyncAlertBanner")
        self.sync_alert_banner.setVisible(False)
        sa_lay = QHBoxLayout(self.sync_alert_banner)
        sa_lay.setContentsMargins(12, 8, 12, 8)
        sa_lay.setSpacing(10)
        self.lbl_sync_alert_msg = QLabel("")
        self.lbl_sync_alert_msg.setWordWrap(True)
        sa_lay.addWidget(self.lbl_sync_alert_msg, 1)
        self.btn_sync_retry = QPushButton("Retry Sync")
        self.btn_sync_retry.setObjectName("calMiniBtn")
        self.btn_sync_retry.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_sync_retry.clicked.connect(self._on_sync_all_clicked)
        sa_lay.addWidget(self.btn_sync_retry)
        outer.addWidget(self.sync_alert_banner)

        # ---- Expandable Daily Pulse & Focus Summary (calm & collapsed by default) ----
        self.pulse_container = QFrame()
        self.pulse_container.setObjectName("calCard")
        self.pulse_container.setVisible(False)
        self.pulse_lay = QVBoxLayout(self.pulse_container)
        self.pulse_lay.setContentsMargins(14, 10, 14, 10)
        self.pulse_lay.setSpacing(8)

        self.pulse_metrics_row = QHBoxLayout()
        self.pulse_metrics_row.setSpacing(12)
        self.lbl_flow_time = QLabel("0h 0m Scheduled Today")
        self.lbl_flow_time.setFont(get_ui_font(12, 600))
        self.pulse_metrics_row.addWidget(self.lbl_flow_time)

        self.lbl_focus_time = QLabel("Focus: All Day")
        self.lbl_focus_time.setObjectName("calMutedText")
        self.pulse_metrics_row.addWidget(self.lbl_focus_time)

        self.lbl_longest_chunk = QLabel("Uninterrupted Deep Work")
        self.lbl_longest_chunk.setObjectName("calMutedText")
        self.pulse_metrics_row.addWidget(self.lbl_longest_chunk)

        self.lbl_buffer_status = QLabel("")
        self.lbl_buffer_status.setVisible(False)
        self.pulse_metrics_row.addWidget(self.lbl_buffer_status)
        self.pulse_metrics_row.addStretch(1)

        self.btn_copy_briefing = QPushButton("Copy Summary")
        self.btn_copy_briefing.setObjectName("calMiniBtn")
        self.btn_copy_briefing.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_copy_briefing.clicked.connect(self._copy_daily_summary)
        self.pulse_metrics_row.addWidget(self.btn_copy_briefing)
        self.pulse_lay.addLayout(self.pulse_metrics_row)

        self.briefing_box = QWidget()
        self.briefing_box.setVisible(False)
        b_lay = QVBoxLayout(self.briefing_box)
        b_lay.setContentsMargins(0, 4, 0, 0)
        b_lay.setSpacing(6)
        self.lbl_briefing_title = QLabel("DAILY EXECUTIVE BRIEFING")
        self.lbl_briefing_title.setObjectName("calKpiLabel")
        b_lay.addWidget(self.lbl_briefing_title)
        self.lbl_briefing_content = QLabel("")
        self.lbl_briefing_content.setObjectName("calMutedText")
        self.lbl_briefing_content.setWordWrap(True)
        b_lay.addWidget(self.lbl_briefing_content)
        self.pulse_lay.addWidget(self.briefing_box)
        outer.addWidget(self.pulse_container)

        # ---- Main 3-Pane Body: [Left Mini-Month + Up Next] | [Center Views Stack] | [Right Inspector/Accounts] ----
        body = QHBoxLayout()
        body.setSpacing(14)

        # LEFT RAIL: Mini-Month + Up Next Spotlight
        self.left_mini_rail = QWidget()
        self.left_mini_rail.setFixedWidth(226)
        lm_lay = QVBoxLayout(self.left_mini_rail)
        lm_lay.setContentsMargins(0, 0, 0, 0)
        lm_lay.setSpacing(12)

        self.mini_month = VoxMiniMonthWidget(theme=self._theme)
        self.mini_month.date_selected.connect(self._on_mini_month_date_selected)
        lm_lay.addWidget(self.mini_month)

        # Compact "Up Next" Intelligent Card
        self.spotlight_card = QFrame()
        self.spotlight_card.setObjectName("calSpotlightCard")
        sp_lay = QVBoxLayout(self.spotlight_card)
        sp_lay.setContentsMargins(14, 12, 14, 12)
        sp_lay.setSpacing(6)

        sp_top = QHBoxLayout()
        self.lbl_sp_eye = QLabel("UP NEXT")
        self.lbl_sp_eye.setObjectName("calKpiLabel")
        sp_top.addWidget(self.lbl_sp_eye)
        sp_top.addStretch(1)
        self.lbl_next_platform = QLabel("")
        self.lbl_next_platform.setVisible(False)
        sp_top.addWidget(self.lbl_next_platform)
        sp_lay.addLayout(sp_top)

        self.lbl_next_title = QLabel("No upcoming meetings")
        self.lbl_next_title.setFont(get_ui_font(13.5, 600))
        self.lbl_next_title.setWordWrap(True)
        sp_lay.addWidget(self.lbl_next_title)

        self.lbl_next_meta = QLabel("Connect a calendar to see your next call.")
        self.lbl_next_meta.setObjectName("calMutedText")
        self.lbl_next_meta.setWordWrap(True)
        sp_lay.addWidget(self.lbl_next_meta)

        sp_act = QHBoxLayout()
        sp_act.setSpacing(6)
        self.btn_next_join = QPushButton("Join")
        self.btn_next_join.setObjectName("calFathomBtn")
        self.btn_next_join.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_next_join.setVisible(False)
        self.btn_next_join.clicked.connect(self._on_spotlight_join)
        sp_act.addWidget(self.btn_next_join)

        self.btn_next_prepare = QPushButton("Notetaker")
        self.btn_next_prepare.setObjectName("calDawnBtn")
        self.btn_next_prepare.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_next_prepare.setVisible(False)
        self.btn_next_prepare.clicked.connect(self._on_spotlight_prepare)
        sp_act.addWidget(self.btn_next_prepare)
        sp_act.addStretch(1)
        sp_lay.addLayout(sp_act)
        lm_lay.addWidget(self.spotlight_card)

        # Quick Day Summary Tile (Today calls & free hours)
        self.quick_summary_card = QFrame()
        self.quick_summary_card.setObjectName("calCard")
        qs_lay = QVBoxLayout(self.quick_summary_card)
        qs_lay.setContentsMargins(14, 10, 14, 10)
        qs_lay.setSpacing(4)
        qs_hdr = QLabel("TODAY AT A GLANCE")
        qs_hdr.setObjectName("calKpiLabel")
        qs_lay.addWidget(qs_hdr)
        self.lbl_quick_today_stat = QLabel("0 meetings today")
        self.lbl_quick_today_stat.setFont(get_ui_font(13, 600))
        qs_lay.addWidget(self.lbl_quick_today_stat)
        self.lbl_quick_today_sub = QLabel("Open schedule for deep work")
        self.lbl_quick_today_sub.setObjectName("calMutedText")
        self.lbl_quick_today_sub.setWordWrap(True)
        qs_lay.addWidget(self.lbl_quick_today_sub)
        lm_lay.addWidget(self.quick_summary_card)
        lm_lay.addStretch(1)
        body.addWidget(self.left_mini_rail)

        # CENTER PRIMARY CANVAS STACK (Agenda/Focus | Proportional TimeGrid | Month Grid)
        self.center_stack = QStackedWidget()

        # Stack 0: Agenda & Focused Lenses (Today, Tomorrow, This Week, Upcoming)
        self.meetings_scroll = QScrollArea()
        self.meetings_scroll.setWidgetResizable(True)
        self.meetings_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.meetings_host = QWidget()
        self.meetings_host.setObjectName("calScrollHost")
        self.meetings_lay = QVBoxLayout(self.meetings_host)
        self.meetings_lay.setContentsMargins(0, 2, 6, 12)
        self.meetings_lay.setSpacing(10)
        self.meetings_scroll.setWidget(self.meetings_host)
        self.center_stack.addWidget(self.meetings_scroll)

        # Stack 1: Proportional Hourly Time-Grid (Day View & Week Grid)
        self.time_grid = VoxTimeGridWidget(theme=self._theme)
        self.time_grid.meeting_clicked.connect(self._on_grid_meeting_clicked)
        self.time_grid.day_header_clicked.connect(self._on_day_header_clicked)
        self.time_grid.timezone_promoted.connect(self._on_promote_timezone)
        self.time_grid.timezone_manage_requested.connect(self._open_timezone_popover)
        self.center_stack.addWidget(self.time_grid)

        # Stack 2: Full Month Matrix
        self.month_grid = VoxMonthGridWidget(theme=self._theme)
        self.month_grid.meeting_clicked.connect(self._on_grid_meeting_clicked)
        self.month_grid.day_clicked.connect(self._on_day_header_clicked)
        self.center_stack.addWidget(self.month_grid)

        body.addWidget(self.center_stack, 1)

        # RIGHT CONTEXTUAL PANEL: Meeting Detail Inspector / Connected Accounts Manager
        right_card = QFrame()
        right_card.setObjectName("calSidePanel")
        right_card.setMinimumWidth(295)
        right_card.setMaximumWidth(375)
        r_lay = QVBoxLayout(right_card)
        r_lay.setContentsMargins(14, 12, 14, 12)
        r_lay.setSpacing(10)

        r_hdr = QHBoxLayout()
        r_hdr.setSpacing(6)
        self.btn_right_inspector = QPushButton("Details")
        self.btn_right_inspector.setCheckable(True)
        self.btn_right_inspector.setChecked(True)
        self.btn_right_inspector.setObjectName("calFilterBtnActive")
        self.btn_right_inspector.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_right_inspector.clicked.connect(lambda: self.set_right_panel_mode("inspector", user_initiated=True))
        r_hdr.addWidget(self.btn_right_inspector)

        self.btn_right_accounts = QPushButton("Accounts")
        self.btn_right_accounts.setCheckable(True)
        self.btn_right_accounts.setChecked(False)
        self.btn_right_accounts.setObjectName("calFilterBtn")
        self.btn_right_accounts.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_right_accounts.clicked.connect(lambda: self.set_right_panel_mode("accounts", user_initiated=True))
        r_hdr.addWidget(self.btn_right_accounts)

        r_hdr.addStretch(1)
        self.btn_side_add = QPushButton("+ Connect")
        self.btn_side_add.setObjectName("calDawnBtn")
        self.btn_side_add.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_side_add.clicked.connect(lambda: self._open_connect_dialog())
        r_hdr.addWidget(self.btn_side_add)
        r_lay.addLayout(r_hdr)

        self.right_panel_stack = QStackedWidget()

        # Page 0: Contextual Meeting Inspector + Linked Recording + Prior Series Brief
        self.inspector_page = QWidget()
        insp_outer = QVBoxLayout(self.inspector_page)
        insp_outer.setContentsMargins(0, 0, 0, 0)
        insp_outer.setSpacing(8)

        insp_scroll = QScrollArea()
        insp_scroll.setWidgetResizable(True)
        insp_scroll.setFrameShape(QFrame.Shape.NoFrame)
        insp_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        insp_host = QWidget()
        insp_host.setObjectName("calScrollHost")
        insp_lay = QVBoxLayout(insp_host)
        insp_lay.setContentsMargins(0, 2, 4, 8)
        insp_lay.setSpacing(10)

        insp_meta_card = QFrame()
        insp_meta_card.setObjectName("calInspectorCard")
        im_lay = QVBoxLayout(insp_meta_card)
        im_lay.setContentsMargins(14, 12, 14, 12)
        im_lay.setSpacing(7)

        badge_row = QHBoxLayout()
        badge_row.setSpacing(6)
        self.lbl_insp_platform = QLabel("")
        self.lbl_insp_platform.setVisible(False)
        badge_row.addWidget(self.lbl_insp_platform)
        self.lbl_insp_state_pill = QLabel("")
        self.lbl_insp_state_pill.setVisible(False)
        badge_row.addWidget(self.lbl_insp_state_pill)
        badge_row.addStretch(1)
        im_lay.addLayout(badge_row)

        self.lbl_insp_title = QLabel("Select a meeting")
        self.lbl_insp_title.setFont(get_ui_font(15, 600))
        self.lbl_insp_title.setWordWrap(True)
        im_lay.addWidget(self.lbl_insp_title)

        self.lbl_insp_time = QLabel("Click any event in Agenda, Day, Week, or Month view to inspect details & notes.")
        self.lbl_insp_time.setObjectName("calMutedText")
        self.lbl_insp_time.setWordWrap(True)
        im_lay.addWidget(self.lbl_insp_time)

        self.lbl_insp_source = QLabel("")
        self.lbl_insp_source.setObjectName("calMutedText")
        self.lbl_insp_source.setWordWrap(True)
        self.lbl_insp_source.setVisible(False)
        im_lay.addWidget(self.lbl_insp_source)

        self.lbl_insp_attendees = QLabel("")
        self.lbl_insp_attendees.setObjectName("calMutedText")
        self.lbl_insp_attendees.setWordWrap(True)
        self.lbl_insp_attendees.setVisible(False)
        im_lay.addWidget(self.lbl_insp_attendees)

        self.lbl_insp_agenda = QLabel("")
        self.lbl_insp_agenda.setObjectName("calAgendaPreview")
        self.lbl_insp_agenda.setWordWrap(True)
        self.lbl_insp_agenda.setVisible(False)
        im_lay.addWidget(self.lbl_insp_agenda)

        insp_btns = QHBoxLayout()
        insp_btns.setSpacing(6)
        self.btn_insp_join = QPushButton("Join Meeting")
        self.btn_insp_join.setObjectName("calFathomBtn")
        self.btn_insp_join.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_insp_join.setVisible(False)
        self.btn_insp_join.clicked.connect(
            lambda: self._on_join_meeting(self._inspected_meeting) if self._inspected_meeting else None
        )
        insp_btns.addWidget(self.btn_insp_join)

        self.btn_insp_prepare = QPushButton("Prepare Notetaker")
        self.btn_insp_prepare.setObjectName("calDawnBtn")
        self.btn_insp_prepare.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_insp_prepare.setEnabled(False)
        self.btn_insp_prepare.clicked.connect(
            lambda: self._on_prepare_notetaker(self._inspected_meeting) if self._inspected_meeting else None
        )
        insp_btns.addWidget(self.btn_insp_prepare)
        im_lay.addLayout(insp_btns)

        insp_btns2 = QHBoxLayout()
        insp_btns2.setSpacing(6)
        self.btn_insp_recording = QPushButton("Open Summary")
        self.btn_insp_recording.setObjectName("calSecondaryBtn")
        self.btn_insp_recording.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_insp_recording.setVisible(False)
        self.btn_insp_recording.clicked.connect(self._on_insp_open_recording)
        insp_btns2.addWidget(self.btn_insp_recording)

        self.btn_insp_details = QPushButton("Full Details")
        self.btn_insp_details.setObjectName("calMiniBtn")
        self.btn_insp_details.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_insp_details.setEnabled(False)
        self.btn_insp_details.clicked.connect(
            lambda: self._open_meeting_details(
                self._inspected_meeting, self._inspected_recording_id, self._inspected_recording_info
            )
            if self._inspected_meeting
            else None
        )
        insp_btns2.addWidget(self.btn_insp_details)
        insp_btns2.addStretch(1)
        im_lay.addLayout(insp_btns2)
        insp_lay.addWidget(insp_meta_card)

        # Interconnected VOX Recording Card (Summary, Transcript, Ask VOX)
        self.insp_linked_card = QFrame()
        self.insp_linked_card.setObjectName("calLinkedRecCard")
        self.insp_linked_card.setVisible(False)
        il_lay = QVBoxLayout(self.insp_linked_card)
        il_lay.setContentsMargins(14, 12, 14, 12)
        il_lay.setSpacing(7)

        il_hdr = QHBoxLayout()
        lbl_il_eye = QLabel("RECORDED IN VOX")
        lbl_il_eye.setObjectName("calKpiLabel")
        il_hdr.addWidget(lbl_il_eye)
        il_hdr.addStretch(1)
        self.lbl_il_stats = QLabel("")
        self.lbl_il_stats.setObjectName("calMutedText")
        il_hdr.addWidget(self.lbl_il_stats)
        il_lay.addLayout(il_hdr)

        self.lbl_il_excerpt = QLabel("")
        self.lbl_il_excerpt.setWordWrap(True)
        self.lbl_il_excerpt.setObjectName("calMutedText")
        il_lay.addWidget(self.lbl_il_excerpt)

        il_btns = QHBoxLayout()
        il_btns.setSpacing(6)
        self.btn_il_summary = QPushButton("Summary")
        self.btn_il_summary.setObjectName("calDawnBtn")
        self.btn_il_summary.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_il_summary.clicked.connect(lambda: self._emit_inspected_section("summary"))
        il_btns.addWidget(self.btn_il_summary)

        self.btn_il_transcript = QPushButton("Transcript")
        self.btn_il_transcript.setObjectName("calMiniBtn")
        self.btn_il_transcript.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_il_transcript.clicked.connect(lambda: self._emit_inspected_section("transcript"))
        il_btns.addWidget(self.btn_il_transcript)

        self.btn_il_ask = QPushButton("Ask VOX")
        self.btn_il_ask.setObjectName("calMiniBtn")
        self.btn_il_ask.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_il_ask.clicked.connect(lambda: self._emit_inspected_section("ask_vox"))
        il_btns.addWidget(self.btn_il_ask)
        il_btns.addStretch(1)
        il_lay.addLayout(il_btns)
        insp_lay.addWidget(self.insp_linked_card)

        # AI Pre-Meeting Carry-Over Brief + Series History Card
        self.insp_brief_card = QFrame()
        self.insp_brief_card.setObjectName("calInspectorCard")
        ib_lay = QVBoxLayout(self.insp_brief_card)
        ib_lay.setContentsMargins(14, 12, 14, 12)
        ib_lay.setSpacing(8)

        ib_hdr = QHBoxLayout()
        lbl_brief_eye = QLabel("PRE-MEETING CONTEXT")
        lbl_brief_eye.setObjectName("calKpiLabel")
        ib_hdr.addWidget(lbl_brief_eye)
        ib_hdr.addStretch(1)
        self.btn_insp_copy_brief = QPushButton("Copy Brief")
        self.btn_insp_copy_brief.setObjectName("calMiniBtn")
        self.btn_insp_copy_brief.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_insp_copy_brief.setEnabled(False)
        self.btn_insp_copy_brief.clicked.connect(self._copy_inspected_brief)
        ib_hdr.addWidget(self.btn_insp_copy_brief)
        ib_lay.addLayout(ib_hdr)

        self.lbl_insp_brief_meta = QLabel("Prior context from your recorded meetings.")
        self.lbl_insp_brief_meta.setObjectName("calMutedText")
        self.lbl_insp_brief_meta.setWordWrap(True)
        ib_lay.addWidget(self.lbl_insp_brief_meta)

        self.txt_insp_brief = QLabel("Select a meeting to surface related prior decisions & open action items.")
        self.txt_insp_brief.setWordWrap(True)
        self.txt_insp_brief.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.txt_insp_brief.setFont(get_ui_font(12, 400))
        ib_lay.addWidget(self.txt_insp_brief)

        # Clickable prior sessions in this recurring series
        self.series_history_host = QWidget()
        self.series_history_lay = QVBoxLayout(self.series_history_host)
        self.series_history_lay.setContentsMargins(0, 4, 0, 0)
        self.series_history_lay.setSpacing(5)
        self.series_history_host.setVisible(False)
        ib_lay.addWidget(self.series_history_host)

        insp_lay.addWidget(self.insp_brief_card)
        insp_lay.addStretch(1)
        insp_scroll.setWidget(insp_host)
        insp_outer.addWidget(insp_scroll, 1)
        self.right_panel_stack.addWidget(self.inspector_page)

        # Page 1: Connected Accounts Manager
        self.accounts_page = QWidget()
        acc_p_lay = QVBoxLayout(self.accounts_page)
        acc_p_lay.setContentsMargins(0, 0, 0, 0)
        self.accounts_scroll = QScrollArea()
        self.accounts_scroll.setWidgetResizable(True)
        self.accounts_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.accounts_host = QWidget()
        self.accounts_host.setObjectName("calScrollHost")
        self.accounts_lay = QVBoxLayout(self.accounts_host)
        self.accounts_lay.setContentsMargins(0, 2, 4, 6)
        self.accounts_lay.setSpacing(10)
        self.accounts_scroll.setWidget(self.accounts_host)
        acc_p_lay.addWidget(self.accounts_scroll, 1)
        self.right_panel_stack.addWidget(self.accounts_page)

        r_lay.addWidget(self.right_panel_stack, 1)
        body.addWidget(right_card)
        outer.addLayout(body, 1)

        self._sync_filter_button_states()

    # ------------------------------------------------------------------ Navigation & Filters
    def _toggle_mini_rail(self) -> None:
        self._mini_rail_visible = not self._mini_rail_visible
        if hasattr(self, "left_mini_rail"):
            self.left_mini_rail.setVisible(self._mini_rail_visible)

    def _on_focus_lens_clicked(self, key: str) -> None:
        """Clicking Today/Tomorrow/This Week/Upcoming switches to that focused Agenda view."""
        self._view_mode = "agenda"
        self._sync_view_buttons()
        self.set_time_filter(key)

    def set_time_filter(self, filter_id: str) -> None:
        if filter_id not in self._filter_buttons:
            filter_id = "upcoming"
        self._active_filter = filter_id
        self._upcoming_limit = 35
        today_d = today_in_display_tz()
        if filter_id == "tomorrow":
            self._anchor_date = today_d + timedelta(days=1)
        else:
            self._anchor_date = today_d
        self._sync_filter_button_states()
        if hasattr(self, "btn_week_weekend"):
            self.btn_week_weekend.setVisible(
                self._view_mode == "week" or (self._view_mode == "timeline" and filter_id == "week")
            )
        self.refresh()

    def _sync_filter_button_states(self) -> None:
        for fid, btn in self._filter_buttons.items():
            active = (self._view_mode == "agenda" and fid == self._active_filter)
            btn.setChecked(active)
            btn.setObjectName("calFilterBtnActive" if active else "calFilterBtn")
            btn.style().unpolish(btn)
            btn.style().polish(btn)

    def _style_toggle_btn(self, btn: Optional[QPushButton], active: bool) -> None:
        if btn is None:
            return
        btn.setChecked(active)
        btn.setObjectName("calFilterBtnActive" if active else "calFilterBtn")
        btn.style().unpolish(btn)
        btn.style().polish(btn)

    def _sync_view_buttons(self) -> None:
        m = self._view_mode
        self._style_toggle_btn(getattr(self, "btn_view_agenda", None), m == "agenda")
        self._style_toggle_btn(getattr(self, "btn_view_timeline", None), m == "timeline")
        self._style_toggle_btn(getattr(self, "btn_view_week", None), m == "week")
        self._style_toggle_btn(getattr(self, "btn_view_month", None), m == "month")
        self._sync_filter_button_states()

    def set_view_mode(self, mode: str) -> None:
        if mode not in ("agenda", "timeline", "week", "month"):
            mode = "agenda"
        if mode == "timeline" and self._active_filter == "week":
            # Explicitly choosing Day Timeline from This Week switches cleanly to 1-day view
            self._active_filter = "today"
        self._view_mode = mode
        self._sync_view_buttons()
        if hasattr(self, "btn_week_weekend"):
            self.btn_week_weekend.setVisible(mode == "week" or (mode == "timeline" and self._active_filter == "week"))
        self.refresh()

    def _shift_anchor_date(self, delta_steps: int) -> None:
        if self._view_mode == "month":
            total = self._anchor_date.year * 12 + (self._anchor_date.month - 1) + delta_steps
            y, m0 = divmod(total, 12)
            m = m0 + 1
            max_d = pycal.monthrange(y, m)[1]
            self._anchor_date = date(y, m, min(self._anchor_date.day, max_d))
        elif self._view_mode == "week" or (self._view_mode == "timeline" and self._active_filter == "week") or (self._view_mode == "agenda" and self._active_filter == "week"):
            self._anchor_date = self._anchor_date + timedelta(days=7 * delta_steps)
        else:
            self._anchor_date = self._anchor_date + timedelta(days=delta_steps)
        self._refresh_meetings_only()

    def _reset_anchor_today(self) -> None:
        self._anchor_date = today_in_display_tz()
        self._refresh_meetings_only()

    def _get_timezone_config(self) -> Tuple[str, List[str]]:
        cfg = getattr(self.controller, "config", None)
        prim_id = canonicalize_timezone_id(getattr(cfg, "display_timezone", "local") if cfg else get_display_timezone_id())
        sec_ids = normalize_secondary_timezones(
            list(getattr(cfg, "calendar_secondary_timezones", []) or []) if cfg else [],
            primary_tz_id=prim_id,
            max_secondary=3,
        )
        return prim_id, sec_ids

    def _update_timezone_pill(self) -> None:
        if not hasattr(self, "btn_timezone_pill"):
            return
        prim_id, sec_ids = self._get_timezone_config()
        now_p = now_in_display_tz()
        abbr = get_tz_short_label(prim_id, ref_dt=now_p)
        label = f" {abbr} · +{len(sec_ids)}" if sec_ids else f" {abbr}"
        self.btn_timezone_pill.setText(label)

        now_utc = datetime.now(timezone.utc)
        tip_lines = [
            f"Primary: {get_tz_display_name(prim_id, ref_dt=now_p)} — {now_p.strftime('%I:%M %p').lstrip('0')}"
        ]
        for tid in sec_ids:
            t_dt = convert_to_tz(now_utc, tid)
            tip_lines.append(
                f"Also showing: {get_tz_city_label(tid)} ({get_tz_short_label(tid, ref_dt=t_dt)}) — {t_dt.strftime('%I:%M %p').lstrip('0')}"
            )
        tip_lines.append("Click to switch primary time zone or manage Week & Day time zones")
        self.btn_timezone_pill.setToolTip("\n".join(tip_lines))

        t = get_theme_tokens(self._theme)
        is_custom = (prim_id != "local") or bool(sec_ids)
        bg = t["accent_dawn"] if is_custom else t["surface_container_low"]
        fg = t["accent_dawn_text"] if is_custom else t["text_secondary"]
        bdr = t["primary_btn_bg"] if prim_id != "local" else t["outline_variant"]
        self.btn_timezone_pill.setIcon(get_icon("clock", fg, 13))
        self.btn_timezone_pill.setStyleSheet(
            f"QPushButton#calTzPillBtn {{ background: {bg}; color: {fg}; border: 1px solid {bdr}; "
            "border-radius: 15px; padding: 0px 11px; font-size: 11.5px; font-weight: 600; }"
            f"QPushButton#calTzPillBtn:hover {{ border-color: {t['primary_btn_bg']}; }}"
        )

    def _open_timezone_popover(self) -> None:
        dlg = VoxTimezonePopoverDialog(self.controller, theme=self._theme, parent=self)
        dlg.exec()
        self._update_timezone_pill()
        self.refresh()

    def _on_promote_timezone(self, tz_id: str) -> None:
        if hasattr(self.controller, "promote_secondary_timezone_to_primary"):
            self.controller.promote_secondary_timezone_to_primary(tz_id)
        elif hasattr(self.controller, "set_display_timezone"):
            self.controller.set_display_timezone(tz_id)
        self._update_timezone_pill()
        self.refresh()

    def _on_timezone_changed(self, *_args: Any) -> None:
        self._update_timezone_pill()
        self.refresh()

    def _toggle_week_weekends(self) -> None:
        if hasattr(self, "btn_week_weekend"):
            self._week_show_weekends = bool(self.btn_week_weekend.isChecked())
        self._refresh_meetings_only()

    def _on_mini_month_date_selected(self, target_d: date) -> None:
        self._anchor_date = target_d
        if self._view_mode == "agenda":
            # Jump directly to Day View so clicking a date in the mini-calendar feels crisp and immediate
            self.set_view_mode("timeline")
        else:
            self._refresh_meetings_only()

    def _on_day_header_clicked(self, target_d: date) -> None:
        self._anchor_date = target_d
        self._active_filter = "today"
        self.set_view_mode("timeline")

    def _on_grid_meeting_clicked(self, meeting: CalendarMeeting, rec_info: Optional[Dict[str, Any]]) -> None:
        rid = int(rec_info["meeting_id"]) if rec_info and rec_info.get("meeting_id") else None
        self.inspect_meeting(meeting, recording_id=rid, recording_info=rec_info)

    def _on_sync_started_signal(self) -> None:
        if hasattr(self, "btn_sync_status_pill"):
            self.btn_sync_status_pill.setText("Syncing...")

    def _on_sync_status_pill_clicked(self) -> None:
        health = self._get_sync_health()
        st = str(health.get("state") or "").lower()
        if st in ("offline_cached", "failed", "attention_needed", "partial"):
            self._on_sync_all_clicked()
        else:
            self.set_right_panel_mode("accounts", user_initiated=True)

    # ------------------------------------------------------------------ Right Panel & Inspector
    def set_right_panel_mode(self, mode: str, user_initiated: bool = True) -> None:
        clean_mode = "accounts" if str(mode).lower() == "accounts" else "inspector"
        self._right_panel_mode = clean_mode
        if user_initiated:
            self._user_pinned_right_mode = True
        if hasattr(self, "right_panel_stack"):
            self.right_panel_stack.setCurrentIndex(1 if clean_mode == "accounts" else 0)
        self._style_toggle_btn(getattr(self, "btn_right_inspector", None), clean_mode == "inspector")
        self._style_toggle_btn(getattr(self, "btn_right_accounts", None), clean_mode == "accounts")
        toggle_btn = getattr(self, "btn_toggle_accounts_panel", None)
        if toggle_btn is not None:
            is_acc = (clean_mode == "accounts")
            toggle_btn.setChecked(is_acc)
            toggle_btn.setObjectName("calFilterBtnActive" if is_acc else "calMiniBtn")
            toggle_btn.style().unpolish(toggle_btn)
            toggle_btn.style().polish(toggle_btn)

    def inspect_meeting(
        self,
        meeting: Optional[CalendarMeeting],
        recording_id: Optional[int] = None,
        recording_info: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Select a calendar meeting in the Contextual Inspector and show the Details tab."""
        self._populate_inspector(meeting, recording_id, recording_info)
        self.set_right_panel_mode("inspector", user_initiated=True)

    def _on_insp_open_recording(self) -> None:
        if self._inspected_recording_id:
            self.open_meeting_section_requested.emit(int(self._inspected_recording_id), "summary")
            self.open_meeting_recording_requested.emit(int(self._inspected_recording_id))

    def _emit_inspected_section(self, section: str) -> None:
        if self._inspected_recording_id:
            self.open_meeting_section_requested.emit(int(self._inspected_recording_id), section)

    def _populate_inspector(
        self,
        meeting: Optional[CalendarMeeting],
        recording_id: Optional[int] = None,
        recording_info: Optional[Dict[str, Any]] = None,
    ) -> None:
        self._inspected_meeting = meeting
        if recording_info is None and meeting is not None:
            recording_info = self._latest_recording_info_map.get(meeting.id)
        self._inspected_recording_info = recording_info
        self._inspected_recording_id = (
            int(recording_id)
            if recording_id
            else (int(recording_info["meeting_id"]) if recording_info and recording_info.get("meeting_id") else None)
        )
        self._inspected_brief_md = ""
        if not hasattr(self, "lbl_insp_title"):
            return

        t = get_theme_tokens(self._theme)
        self._clear_layout(self.series_history_lay)
        self.series_history_host.setVisible(False)

        if meeting is None:
            self.lbl_insp_platform.setVisible(False)
            self.lbl_insp_state_pill.setVisible(False)
            self.lbl_insp_title.setText("Select a meeting")
            self.lbl_insp_time.setText("Click any event in Agenda, Day, Week, or Month view to inspect details & notes.")
            self.lbl_insp_source.setVisible(False)
            self.lbl_insp_attendees.setVisible(False)
            self.lbl_insp_agenda.setVisible(False)
            self.btn_insp_join.setVisible(False)
            self.btn_insp_prepare.setEnabled(False)
            self.btn_insp_recording.setVisible(False)
            self.btn_insp_details.setEnabled(False)
            self.btn_insp_copy_brief.setEnabled(False)
            self.insp_linked_card.setVisible(False)
            self.lbl_insp_brief_meta.setText("Prior context from your recorded meetings.")
            self.txt_insp_brief.setText("Select an upcoming meeting to generate a local carry-over brief.")
            return

        plat_name, plat_acc, plat_bg, plat_fg = platform_palette(meeting.platform, self._theme)
        self.lbl_insp_platform.setText(plat_name)
        self.lbl_insp_platform.setStyleSheet(
            f"background: {plat_bg}; color: {plat_fg}; "
            "border-radius: 6px; padding: 2px 8px; font-size: 11px; font-weight: 700;"
        )
        self.lbl_insp_platform.setVisible(True)

        # Temporal state pill (Live Now / Ended / All Day / Recurring)
        st_txt = ""
        st_bg, st_fg = t["chip_bg"], t["text_muted"]
        if meeting.is_happening_now:
            st_txt = "Live Now"
            st_bg, st_fg = t["accent_emerald_tint"], t["accent_emerald"]
        elif meeting.is_all_day:
            st_txt = "All Day"
            st_bg, st_fg = t["accent_dawn"], t["accent_dawn_text"]
        elif meeting.is_past:
            st_txt = "Ended"
        elif meeting.is_recurring:
            st_txt = "Modified" if meeting.is_modified_occurrence else "Recurring"
            st_bg, st_fg = t["accent_dawn"], t["accent_dawn_text"]
        if st_txt:
            self.lbl_insp_state_pill.setText(st_txt)
            self.lbl_insp_state_pill.setStyleSheet(
                f"background: {st_bg}; color: {st_fg}; border-radius: 6px; padding: 2px 8px; font-size: 10.5px; font-weight: 600;"
            )
            self.lbl_insp_state_pill.setVisible(True)
        else:
            self.lbl_insp_state_pill.setVisible(False)

        self.lbl_insp_title.setText(meeting.title or "Untitled Meeting")

        time_str, rel_str = _format_time_window(meeting)
        date_str = meeting.local_start_time.strftime("%A, %b %d, %Y")
        extra_tz_line = ""
        if not meeting.is_all_day:
            _prim_tz, sec_tzs = self._get_timezone_config()
            if sec_tzs:
                conv_parts: List[str] = []
                for tid in sec_tzs:
                    s_dt = convert_to_tz(meeting.start_time, tid)
                    e_dt = convert_to_tz(meeting.end_time, tid)
                    s_abbr = get_tz_short_label(tid, ref_dt=s_dt)
                    day_note = ""
                    if s_dt.date() != meeting.local_start_time.date():
                        day_note = f" ({s_dt.strftime('%a')})"
                    conv_parts.append(
                        f"{s_dt.strftime('%I:%M %p').lstrip('0')}–{e_dt.strftime('%I:%M %p').lstrip('0')} {s_abbr}{day_note}"
                    )
                if conv_parts:
                    extra_tz_line = "\n" + " · ".join(conv_parts)
        self.lbl_insp_time.setText(f"{date_str}\n{time_str}{extra_tz_line}")

        src_parts = []
        src_acc = meeting.provider_account or (meeting.source_accounts[0] if meeting.source_accounts else "") or meeting.calendar_provider_label
        if src_acc:
            src_parts.append(src_acc)
        org = meeting.organizer_name or meeting.organizer
        if org:
            src_parts.append(f"Host: {org}")
        if meeting.location and not str(meeting.location).startswith("http") and meeting.location.lower() != "online meeting":
            src_parts.append(meeting.location)
        if src_parts:
            self.lbl_insp_source.setText(" · ".join(src_parts))
            self.lbl_insp_source.setVisible(True)
        else:
            self.lbl_insp_source.setVisible(False)

        atts = list(meeting.attendees or [])
        if atts:
            preview = ", ".join(atts[:8]) + (f" (+{len(atts) - 8} more)" if len(atts) > 8 else "")
            self.lbl_insp_attendees.setText(f"Attendees ({len(atts)}): {preview}")
            self.lbl_insp_attendees.setVisible(True)
        else:
            self.lbl_insp_attendees.setVisible(False)

        cleaned_agenda = _strip_html(meeting.description)
        if cleaned_agenda:
            self.lbl_insp_agenda.setText(cleaned_agenda[:260] + ("..." if len(cleaned_agenda) > 260 else ""))
            self.lbl_insp_agenda.setVisible(True)
        else:
            self.lbl_insp_agenda.setVisible(False)

        self.btn_insp_join.setVisible(bool(meeting.join_url) and not meeting.is_past)
        self.btn_insp_prepare.setEnabled(True)
        self.btn_insp_recording.setVisible(bool(self._inspected_recording_id))
        self.btn_insp_details.setEnabled(True)

        # Linked Recording Card (Summary + Transcript + Ask VOX)
        if self._inspected_recording_id:
            info = self._inspected_recording_info or {}
            decs = int(info.get("decisions_count") or 0)
            acts = int(info.get("open_actions_count") or 0)
            stat_bits = []
            if info.get("has_summary"):
                stat_bits.append("Summary Ready")
            if decs:
                stat_bits.append(f"{decs} decision{'s' if decs != 1 else ''}")
            if acts:
                stat_bits.append(f"{acts} open action{'s' if acts != 1 else ''}")
            self.lbl_il_stats.setText(" · ".join(stat_bits) if stat_bits else "Recorded")
            excerpt = str(info.get("brief_excerpt") or "").strip()
            self.lbl_il_excerpt.setText(excerpt or "Open to review full AI summary, interactive transcript, and Ask VOX.")
            self.insp_linked_card.setVisible(True)
        else:
            self.insp_linked_card.setVisible(False)

        # Offline AI Pre-Meeting Carry-Over Brief + Recurring Series History
        db = getattr(self.controller, "db", None)
        db_path = getattr(db, "db_path", None) if db is not None else None
        has_real_db = bool(
            db is not None
            and hasattr(db, "list_meetings")
            and isinstance(db_path, (str, os.PathLike if hasattr(os, "PathLike") else str))
            and (":memory:" in str(db_path).lower() or Path(str(db_path)).exists())
        )
        if db is not None and hasattr(db, "list_meetings") and not has_real_db:
            try:
                sample = db.list_meetings(limit=1)
                has_real_db = isinstance(sample, list)
            except Exception:
                has_real_db = False

        if not has_real_db:
            self.lbl_insp_brief_meta.setText("Meeting history ready after your first recorded call.")
            self.txt_insp_brief.setText("Prior decisions and unresolved action items for matching calls will appear here.")
            self.btn_insp_copy_brief.setEnabled(False)
            return

        # Populate linked prior sessions in this series
        try:
            prior_sessions = find_series_history_for_event(
                meeting, db, exclude_meeting_id=self._inspected_recording_id, limit=3
            )
            if prior_sessions:
                lbl_sh = QLabel("PAST SESSIONS IN THIS SERIES")
                lbl_sh.setObjectName("calKpiLabel")
                self.series_history_lay.addWidget(lbl_sh)
                for ps in prior_sessions:
                    ps_mid = int(ps["meeting_id"])
                    ps_date = str(ps.get("created_at") or "")[:10]
                    ps_title = str(ps.get("title") or "Recorded Meeting")
                    if len(ps_title) > 28:
                        ps_title = ps_title[:26] + "…"
                    ps_btn = QPushButton(f"{ps_date} · {ps_title} →")
                    ps_btn.setObjectName("calSeriesLinkBtn")
                    ps_btn.setCursor(Qt.CursorShape.PointingHandCursor)
                    ps_btn.setToolTip("Open Summary & Transcript in Notetaker")
                    ps_btn.clicked.connect(
                        lambda _=False, mid=ps_mid: self.open_meeting_section_requested.emit(mid, "summary")
                    )
                    self.series_history_lay.addWidget(ps_btn)
                self.series_history_host.setVisible(True)
        except Exception as exc:
            logger.debug("Series history lookup skipped: %s", exc)

        try:
            from voxlocal.engine.meeting_intelligence import MeetingIntelligenceEngine

            brief = MeetingIntelligenceEngine(db).generate_pre_meeting_briefing(meeting.title or "")
            rel_mtgs = brief.get("relevant_meetings") or []
            decs = brief.get("key_decisions") or brief.get("prior_decisions") or []
            acts = brief.get("open_action_items") or []
            self._inspected_brief_md = str(brief.get("briefing_markdown") or "").strip()

            self.lbl_insp_brief_meta.setText(
                f"Matched {len(rel_mtgs)} prior meeting{'s' if len(rel_mtgs) != 1 else ''} · "
                f"{len(decs)} decision{'s' if len(decs) != 1 else ''} · "
                f"{len(acts)} open action{'s' if len(acts) != 1 else ''}"
            )
            lines: List[str] = []
            if decs:
                lines.append("Prior Decisions:")
                for d in decs[:3]:
                    lines.append(f"• {d.get('decision', '')}")
            if acts:
                lines.append("Open Action Items:")
                for a in acts[:4]:
                    owner = a.get("owner") or "Team"
                    lines.append(f"• [{owner}] {a.get('description', '')}")
            if not lines:
                lines.append("No prior decisions or open action items matched this meeting yet.")
            self.txt_insp_brief.setText("\n".join(lines))
            self.btn_insp_copy_brief.setEnabled(bool(self._inspected_brief_md))
        except Exception as exc:
            logger.debug("Inspector carry-over brief skipped: %s", exc)
            self.lbl_insp_brief_meta.setText("Pre-meeting brief unavailable.")
            self.txt_insp_brief.setText("Click 'Prepare Notetaker' to record this meeting locally.")
            self.btn_insp_copy_brief.setEnabled(False)

    def _copy_inspected_brief(self) -> None:
        txt = self._inspected_brief_md or (self.txt_insp_brief.text() if hasattr(self, "txt_insp_brief") else "")
        if not txt:
            return
        try:
            QGuiApplication.clipboard().setText(txt)
            ok = True
        except Exception:
            ok = copy_to_clipboard_win32(txt)
        if ok:
            self.status_toast.emit("Brief Copied", "Pre-Meeting Brief copied to clipboard.")
        else:
            self.status_toast.emit("Copy Failed", "Could not copy Pre-Meeting Brief to clipboard.")

    def _toggle_briefing(self) -> None:
        self._briefing_expanded = not self._briefing_expanded
        if hasattr(self, "pulse_container"):
            self.pulse_container.setVisible(self._briefing_expanded)
        if hasattr(self, "briefing_box"):
            self.briefing_box.setVisible(self._briefing_expanded)
        if hasattr(self, "btn_toggle_briefing"):
            self.btn_toggle_briefing.setChecked(self._briefing_expanded)

    def _copy_daily_summary(self) -> None:
        txt = self._daily_summary_text or getattr(self.lbl_briefing_content, "text", lambda: "")()
        ok = False
        try:
            QGuiApplication.clipboard().setText(txt)
            ok = True
        except Exception:
            ok = copy_to_clipboard_win32(txt)
        if ok:
            self.status_toast.emit("Calendar", "Copied Daily Executive Briefing to clipboard.")
        else:
            self.status_toast.emit("Calendar", "Failed copying briefing to clipboard.")

    def _on_account_filter_changed(self, _idx: int) -> None:
        self._selected_account_filter = str(self.cmb_account_filter.currentData() or "")
        self.refresh()

    def _on_search_changed(self, text: str) -> None:
        self._search_text = text.strip().lower()
        self._upcoming_limit = 35
        self._search_debounce_timer.start()

    # ------------------------------------------------------------------ Data & Render
    def _get_accounts(self) -> List[Dict[str, Any]]:
        if hasattr(self.controller, "list_connected_calendar_accounts"):
            try:
                return list(self.controller.list_connected_calendar_accounts() or [])
            except Exception as exc:
                logger.debug("list_connected_calendar_accounts error: %s", exc)
        return []

    def _get_sync_health(self) -> Dict[str, Any]:
        if hasattr(self.controller, "get_calendar_sync_health"):
            try:
                return dict(self.controller.get_calendar_sync_health() or {})
            except Exception as exc:
                logger.debug("get_calendar_sync_health error: %s", exc)
        return {}

    def _get_all_meetings(self) -> List[CalendarMeeting]:
        engine = getattr(self.controller, "calendar_engine", None)
        if engine is None:
            return []
        try:
            base = list(engine.get_upcoming_meetings() or [])
        except Exception as exc:
            logger.debug("calendar_engine.get_upcoming_meetings error: %s", exc)
            base = []

        # When browsing months/dates outside the default cached range, dynamically expand ICS range
        if hasattr(engine, "get_meetings_in_range"):
            anchor = self._anchor_date
            today = today_in_display_tz()
            if abs((anchor - today).days) > 35 or self._view_mode == "month":
                try:
                    start_dt = datetime(anchor.year, anchor.month, 1, tzinfo=timezone.utc) - timedelta(days=10)
                    end_dt = start_dt + timedelta(days=56)
                    ranged = list(engine.get_meetings_in_range(start_dt, end_dt) or [])
                    if ranged:
                        seen = {m.id for m in base}
                        for rm in ranged:
                            if rm.id not in seen:
                                base.append(rm)
                                seen.add(rm.id)
                        base.sort(key=lambda m: m.local_start_time)
                except Exception:
                    pass
        return base

    def _get_recording_map(self, meetings: Optional[List[CalendarMeeting]] = None) -> Tuple[Dict[str, int], Dict[str, Dict[str, Any]]]:
        db = getattr(self.controller, "db", None)
        id_map: Dict[str, int] = {}
        info_map: Dict[str, Dict[str, Any]] = {}
        if db is None:
            return id_map, info_map
        if hasattr(db, "list_meetings_by_calendar_event_ids"):
            try:
                user_id = getattr(getattr(self.controller, "config", None), "current_user_id", "default") or "default"
                id_map = dict(db.list_meetings_by_calendar_event_ids(user_id=user_id) or {})
            except Exception:
                id_map = {}
        if meetings:
            try:
                info_map = match_calendar_events_to_recordings(meetings, db)
                for ev_id, info in info_map.items():
                    id_map.setdefault(ev_id, int(info["meeting_id"]))
            except Exception as exc:
                logger.debug("Calendar meeting linker skipped: %s", exc)
        # Ensure any explicit id_map entry also gets a minimal info dict so grid badges render reliably
        for ev_id, mid in id_map.items():
            if ev_id not in info_map:
                info_map[ev_id] = {"meeting_id": int(mid), "has_summary": False, "brief_excerpt": ""}
        return id_map, info_map

    def _refresh_meetings_only(self) -> None:
        if getattr(self.controller, "_shutting_down", False):
            return
        accounts = self._get_accounts()
        meetings = self._get_all_meetings()
        recording_map, rec_info_map = self._get_recording_map(meetings)
        self._latest_recording_info_map = rec_info_map
        self._update_mini_month(meetings)
        self._render_meetings_panel(accounts, meetings, recording_map, rec_info_map)

    def refresh(self) -> None:
        if getattr(self.controller, "_shutting_down", False):
            return
        accounts = self._get_accounts()
        health = self._get_sync_health()
        meetings = self._get_all_meetings()
        recording_map, rec_info_map = self._get_recording_map(meetings)
        self._latest_recording_info_map = rec_info_map

        self._render_kpis_and_spotlight(accounts, health, meetings)
        self._render_daily_pulse(meetings)
        self._sync_account_dropdown(accounts)
        self._render_accounts_panel(accounts)
        self._update_mini_month(meetings)
        self._render_meetings_panel(accounts, meetings, recording_map, rec_info_map)

        if not self._user_pinned_right_mode:
            target_mode = "accounts" if (not accounts and not meetings) else "inspector"
            self.set_right_panel_mode(target_mode, user_initiated=False)

        target_insp = self._inspected_meeting
        preserved_rid = self._inspected_recording_id
        if self._inspected_meeting is not None:
            for m in meetings:
                if m.id == self._inspected_meeting.id:
                    target_insp = m
                    break
        if target_insp is None:
            target_insp = self._current_spotlight or (meetings[0] if meetings else None)
        resolved_rid = recording_map.get(target_insp.id) if target_insp else None
        if resolved_rid is None and target_insp is self._inspected_meeting and preserved_rid is not None:
            db = getattr(self.controller, "db", None)
            if db is None or not hasattr(db, "get_meeting") or db.get_meeting(int(preserved_rid)) is not None:
                resolved_rid = preserved_rid
        resolved_info = rec_info_map.get(target_insp.id) if target_insp else None
        self._populate_inspector(target_insp, resolved_rid, resolved_info)

    def _update_mini_month(self, meetings: List[CalendarMeeting]) -> None:
        if not hasattr(self, "mini_month"):
            return
        counts: Dict[date, int] = {}
        for m in meetings:
            if m.is_cancelled or not self._matches_account_and_search(m):
                continue
            for d in m.local_dates:
                counts[d] = counts.get(d, 0) + 1
        self.mini_month.set_state(self._anchor_date, counts)

    def _render_daily_pulse(self, meetings: List[CalendarMeeting]) -> None:
        if not hasattr(self, "pulse_container"):
            return
        today_m = [m for m in meetings if m.is_today and not m.is_cancelled]
        timed_today = sorted([m for m in today_m if not m.is_all_day], key=lambda m: m.local_start_time)
        now_local = now_in_display_tz()
        cur_hour = now_local.hour

        if not today_m:
            self.lbl_flow_time.setText("0h 0m Scheduled Today")
            self.lbl_focus_time.setText("Focus: Entire Day (Deep Work)")
            self.lbl_longest_chunk.setText("No meeting interruptions")
            self.lbl_buffer_status.setVisible(False)
            if hasattr(self, "lbl_quick_today_stat"):
                self.lbl_quick_today_stat.setText("Clear schedule today")
                self.lbl_quick_today_sub.setText("Full workday open for deep focus")
            self.lbl_briefing_title.setText("DAILY EXECUTIVE BRIEFING")
            self.lbl_briefing_content.setText("Your schedule is clear today — ideal for uninterrupted focus work.")
            self._daily_summary_text = f"Daily Briefing ({now_local.strftime('%A, %B %d, %Y')}): Clear day."
            return

        total_mins = sum(max(5, m.duration_minutes) for m in timed_today)
        dur_str = _fmt_duration(total_mins)
        self.lbl_flow_time.setText(f"{dur_str} Scheduled ({len(today_m)} event{'s' if len(today_m) != 1 else ''})")

        focus_mins = max(0, 480 - total_mins)
        self.lbl_focus_time.setText(f"Focus: {_fmt_duration(focus_mins)} Available")

        # Remaining open focus blocks between 9 AM and 6 PM
        day_start = now_local.replace(hour=9, minute=0, second=0, microsecond=0)
        day_end = now_local.replace(hour=18, minute=0, second=0, microsecond=0)
        free_intervals: List[Tuple[datetime, datetime]] = []
        cur_marker = day_start
        for m in timed_today:
            ms = max(day_start, m.local_start_time)
            me = min(day_end, m.local_end_time)
            if ms > cur_marker:
                free_intervals.append((cur_marker, ms))
            cur_marker = max(cur_marker, me)
        if cur_marker < day_end:
            free_intervals.append((cur_marker, day_end))

        longest_txt = "Longest Focus: Dense schedule today"
        if free_intervals:
            longest_span = max(free_intervals, key=lambda iv: (iv[1] - iv[0]).total_seconds())
            span_mins = int((longest_span[1] - longest_span[0]).total_seconds() // 60)
            longest_txt = (
                f"Longest Focus: {_fmt_duration(span_mins)} "
                f"({longest_span[0].strftime('%I:%M %p').lstrip('0')} – {longest_span[1].strftime('%I:%M %p').lstrip('0')})"
            )
        self.lbl_longest_chunk.setText(longest_txt)

        if hasattr(self, "lbl_quick_today_stat"):
            rem_cnt = sum(1 for m in today_m if not m.is_past)
            self.lbl_quick_today_stat.setText(f"{len(today_m)} today · {dur_str}")
            self.lbl_quick_today_sub.setText(
                f"{rem_cnt} remaining · {_fmt_duration(focus_mins)} focus time"
                if rem_cnt
                else "All meetings for today have ended"
            )

        b2b_alerts = []
        for i in range(len(timed_today) - 1):
            gap = (timed_today[i + 1].local_start_time - timed_today[i].local_end_time).total_seconds() / 60.0
            if 0 <= gap < 5:
                b2b_alerts.append(f"'{timed_today[i].title[:16]}' → '{timed_today[i + 1].title[:16]}'")
        if b2b_alerts:
            self.lbl_buffer_status.setText(f"Back-to-back: {', '.join(b2b_alerts[:2])}")
            self.lbl_buffer_status.setStyleSheet("color: #D93025; font-size: 11px; font-weight: 600;")
            self.lbl_buffer_status.setVisible(True)
        else:
            self.lbl_buffer_status.setVisible(False)

        phase_title = "MORNING BRIEFING" if cur_hour < 12 else ("MIDDAY FLOW" if cur_hour < 17 else "EVENING RECAP")
        self.lbl_briefing_title.setText(phase_title)
        brief_lines = [f"{len(today_m)} meeting{'s' if len(today_m) != 1 else ''} today ({dur_str})."]
        for m in today_m:
            t_str, _r = _format_time_window(m)
            brief_lines.append(f"• {t_str} — {m.title} ({m.meeting_platform_label})")
        self.lbl_briefing_content.setText("\n".join(brief_lines))
        self._daily_summary_text = "\n".join(brief_lines)

    def _render_kpis_and_spotlight(
        self,
        accounts: List[Dict[str, Any]],
        health: Dict[str, Any],
        meetings: List[CalendarMeeting],
    ) -> None:
        t = get_theme_tokens(self._theme)
        today_meetings = [m for m in meetings if m.is_today and not m.is_cancelled]
        self.lbl_kpi_today.setText(str(len(today_meetings)))
        if today_meetings:
            live_cnt = sum(1 for m in today_meetings if m.is_happening_now)
            self.lbl_kpi_today_sub.setText(
                f"{live_cnt} in progress right now"
                if live_cnt
                else f"First at {today_meetings[0].local_start_time.strftime('%I:%M %p').lstrip('0')}"
            )
        else:
            self.lbl_kpi_today_sub.setText("Clear schedule for today")

        total_accounts = len(accounts)
        active_accounts = [
            a for a in accounts
            if a.get("enabled", True)
            and (a.get("is_authenticated") or str(a.get("connection_state") or "").lower() in {"connected", "syncing", "offline_cached"})
        ]
        paused_accounts = [a for a in accounts if not a.get("enabled", True)]

        if total_accounts == 0:
            self.lbl_kpi_accounts.setText("0")
            self.lbl_kpi_accounts_sub.setText("Connect Outlook, Google, or Zoom")
        elif paused_accounts and not active_accounts:
            self.lbl_kpi_accounts.setText(f"{total_accounts} Paused")
            self.lbl_kpi_accounts_sub.setText("Sync paused by user")
        elif paused_accounts:
            self.lbl_kpi_accounts.setText(f"{len(active_accounts)} Active")
            self.lbl_kpi_accounts_sub.setText(f"{len(paused_accounts)} paused · {total_accounts} total")
        else:
            self.lbl_kpi_accounts.setText(str(len(active_accounts)))
            providers = []
            for a in accounts:
                _, p_name = _provider_display_info(str(a.get("provider_type", "")))
                if p_name not in providers:
                    providers.append(p_name)
            self.lbl_kpi_accounts_sub.setText(", ".join(providers[:3]))

        # Honest sync status mapping (NEVER report Healthy when last sync failed or offline!)
        state = str(health.get("state") or ("connected" if active_accounts else ("paused" if paused_accounts else "not_connected"))).lower()
        health_map = {
            "connected": "Healthy",
            "healthy": "Healthy",
            "offline_cached": "Offline (Cached)",
            "syncing": "Syncing...",
            "paused": "Paused",
            "partial": "Partial Sync Issue",
            "degraded": "Partial Sync Issue",
            "attention_needed": "Sync Failed",
            "expired": "Reconnect Needed",
            "failed": "Sync Failed",
            "disconnected": "Not Connected",
            "not_connected": "Not Connected",
        }
        health_label = health_map.get(state, state.replace("_", " ").title())
        self.lbl_kpi_health.setText(health_label)
        last_sync_txt = _format_last_sync(health.get("last_sync_at"))
        if state == "paused":
            self.lbl_kpi_health_sub.setText("Sync paused by user")
        elif state == "offline_cached":
            self.lbl_kpi_health_sub.setText(f"Offline · {last_sync_txt}")
        else:
            self.lbl_kpi_health_sub.setText(last_sync_txt)

        # Update top honest Sync Status Pill & Alert Banner
        if hasattr(self, "btn_sync_status_pill"):
            errors = list(health.get("errors") or [])
            if state in ("healthy", "connected"):
                p_txt = f"● {last_sync_txt}"
                p_bg, p_fg, p_bdr = t["accent_emerald_tint"], t["accent_emerald"], "transparent"
                self.sync_alert_banner.setVisible(False)
            elif state == "syncing":
                p_txt = "◌ Syncing calendars..."
                p_bg, p_fg, p_bdr = t["accent_dawn"], t["accent_dawn_text"], "transparent"
                self.sync_alert_banner.setVisible(False)
            elif state == "offline_cached":
                p_txt = f"○ Offline · {last_sync_txt}"
                p_bg, p_fg, p_bdr = t["status_warning_bg"], t["status_warning_text"], t["status_warning"]
                err_msg = (errors[0]["error"] if errors else "Unable to reach calendar server. Showing last synced schedule.")
                self.lbl_sync_alert_msg.setText(f"Calendar sync offline ({last_sync_txt}): {err_msg}")
                self.sync_alert_banner.setVisible(True)
            elif state in ("attention_needed", "failed", "expired", "partial", "degraded"):
                p_txt = f"! {health_label}"
                p_bg, p_fg, p_bdr = t["status_danger_bg"], t["status_danger_text"], t["status_danger"]
                err_msg = (errors[0]["error"] if errors else "Last calendar refresh failed. Click Retry or inspect Accounts.")
                self.lbl_sync_alert_msg.setText(f"{health_label} ({last_sync_txt}): {err_msg}")
                self.sync_alert_banner.setVisible(True)
            elif state == "paused":
                p_txt = "Paused"
                p_bg, p_fg, p_bdr = t["chip_bg"], t["text_muted"], t["outline_variant"]
                self.sync_alert_banner.setVisible(False)
            else:
                p_txt = "Not Connected"
                p_bg, p_fg, p_bdr = t["chip_bg"], t["text_muted"], t["outline_variant"]
                self.sync_alert_banner.setVisible(False)

            self.btn_sync_status_pill.setText(p_txt)
            self.btn_sync_status_pill.setToolTip(f"Calendar Sync Status: {health_label} ({last_sync_txt})")
            self.btn_sync_status_pill.setStyleSheet(
                f"QPushButton#calSyncPill {{ background: {p_bg}; color: {p_fg}; border: 1px solid {p_bdr}; "
                "border-radius: 15px; padding: 0px 12px; font-size: 11.5px; font-weight: 600; }"
                f"QPushButton#calSyncPill:hover {{ border-color: {p_fg}; }}"
            )

        # Spotlight true next upcoming or live meeting (never ended events)
        now_local = now_in_display_tz()
        candidates = [
            m for m in meetings
            if not m.is_cancelled and not m.is_all_day and _as_local(m.local_end_time) >= now_local
        ]
        nxt = candidates[0] if candidates else None
        self._current_spotlight = nxt

        if nxt is None:
            self.lbl_sp_eye.setText("UP NEXT")
            self.lbl_next_title.setText("No upcoming meetings")
            self.lbl_next_meta.setText(
                "Connect Outlook, Google, or Zoom to sync your schedule."
                if not accounts else "Your upcoming schedule is clear."
            )
            self.lbl_next_platform.setVisible(False)
            self.btn_next_join.setVisible(False)
            self.btn_next_prepare.setVisible(False)
            return

        plat_name, plat_acc, plat_bg, plat_fg = platform_palette(nxt.platform, self._theme)
        time_str, rel_str = _format_time_window(nxt)
        self.lbl_sp_eye.setText("HAPPENING NOW" if nxt.is_happening_now else "NEXT MEETING")
        self.lbl_next_title.setText(nxt.title or "Untitled Meeting")
        date_str = "Today" if nxt.is_today else ("Tomorrow" if nxt.is_tomorrow else nxt.local_start_time.strftime("%a, %b %d"))
        self.lbl_next_meta.setText(f"{date_str} · {time_str}")

        self.lbl_next_platform.setText(plat_name)
        self.lbl_next_platform.setStyleSheet(
            f"background: {plat_bg}; color: {plat_fg}; border-radius: 5px; padding: 1px 6px; font-size: 10px; font-weight: 700;"
        )
        self.lbl_next_platform.setVisible(True)
        self.btn_next_join.setVisible(bool(nxt.join_url))
        self.btn_next_prepare.setVisible(True)

    def _sync_account_dropdown(self, accounts: List[Dict[str, Any]]) -> None:
        current = self._selected_account_filter
        self.cmb_account_filter.blockSignals(True)
        self.cmb_account_filter.clear()
        self.cmb_account_filter.addItem("All Accounts", "")
        valid_ids = {""}
        for a in accounts:
            aid = str(a.get("account_id") or "")
            _, p_short = _provider_display_info(str(a.get("provider_type", "")))
            ident = str(a.get("account_email") or a.get("display_name") or aid)
            self.cmb_account_filter.addItem(f"{p_short}: {ident}", aid)
            valid_ids.add(aid)
        if current in valid_ids:
            idx = self.cmb_account_filter.findData(current)
            if idx >= 0:
                self.cmb_account_filter.setCurrentIndex(idx)
        else:
            self._selected_account_filter = ""
        self.cmb_account_filter.blockSignals(False)

    def _clear_layout(self, lay: Any) -> None:
        while lay.count():
            item = lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()
            elif item.layout() is not None:
                self._clear_layout(item.layout())

    def _render_account_health_pills(self, accounts: List[Dict[str, Any]], t: Dict[str, Any]) -> None:
        if not hasattr(self, "accounts_health_lay"):
            return
        self._clear_layout(self.accounts_health_lay)
        if hasattr(self, "btn_toggle_accounts_panel"):
            self.btn_toggle_accounts_panel.setText(f"Accounts ({len(accounts)})")

        if not accounts:
            lbl = QLabel("No calendars connected")
            lbl.setObjectName("calMutedText")
            self.accounts_health_lay.addWidget(lbl)
            btn_connect = QPushButton("Connect Outlook / Google / Zoom / ICS")
            btn_connect.setObjectName("calDawnBtn")
            btn_connect.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_connect.clicked.connect(lambda: self._open_connect_dialog(0))
            self.accounts_health_lay.addWidget(btn_connect)
            self.accounts_health_lay.addStretch(1)
            return

        for acc in accounts:
            aid = str(acc.get("account_id") or "")
            ptype = str(acc.get("provider_type") or "")
            _, p_label = _provider_display_info(ptype)
            p_short = {
                "ms_graph": "Outlook",
                "google": "Google",
                "zoom": "Zoom",
                "ics": "ICS Feed",
                "outlook_mapi": "Outlook MAPI",
                "local_mapi": "Outlook MAPI",
            }.get(ptype.lower(), p_label.split()[0])
            full_ident = str(acc.get("account_email") or acc.get("display_name") or p_label)
            ident = full_ident if len(full_ident) <= 26 else (full_ident[:23] + "...")
            enabled = bool(acc.get("enabled", True))
            state = str(acc.get("connection_state") or "connected").lower()
            raw_err = str(acc.get("last_error") or "")
            is_offline_msg = "offline" in raw_err.lower() or "internet" in raw_err.lower() or state in {"offline_cached", "network_offline"}
            needs_reauth = (
                state in {"expired", "admin_approval_required", "admin_blocked"}
                or (enabled and state in {"failed", "sync_error"} and not is_offline_msg)
                or (enabled and not acc.get("is_authenticated", True) and state not in {"connected", "syncing", "disabled", "offline_cached"})
            )

            if not enabled or state in {"disabled", "paused"}:
                icon_txt, suffix = "–", "Paused"
                bg, fg, bdr = t["chip_bg"], t["text_muted"], t["outline_variant"]
            elif needs_reauth:
                icon_txt, suffix = "!", "Reconnect"
                bg, fg, bdr = t["accent_coral_tint"], t["accent_crimson"], t["accent_crimson"]
            elif is_offline_msg:
                icon_txt, suffix = "○", "Offline"
                bg, fg, bdr = t["status_warning_bg"], t["status_warning_text"], t["status_warning"]
            else:
                icon_txt, suffix = "✓", p_short
                bg, fg, bdr = t["accent_emerald_tint"], t["accent_emerald"], "transparent"

            pill_label = f"{icon_txt} {p_short} · {ident}" + (f" · {suffix}" if suffix != p_short else "")
            pill = QPushButton(pill_label)
            pill.setObjectName("calHealthPillBtn")
            pill.setCursor(Qt.CursorShape.PointingHandCursor)
            pill.setStyleSheet(
                f"QPushButton#calHealthPillBtn {{ background: {bg}; color: {fg}; border: 1px solid {bdr}; "
                "border-radius: 13px; min-height: 24px; padding: 2px 10px; font-size: 11px; font-weight: 600; }"
                f"QPushButton#calHealthPillBtn:hover {{ border-color: {fg}; }}"
            )
            if needs_reauth:
                pill.setToolTip(f"Click to reconnect {p_label} ({full_ident})")
                pill.clicked.connect(lambda _=False, account_id=aid, pt=ptype: self._on_reconnect_account(account_id, pt))
            else:
                pill.setToolTip(f"Manage {p_label} ({full_ident}) · {_format_last_sync(acc.get('last_sync_at'))}")
                pill.clicked.connect(lambda: self.set_right_panel_mode("accounts", user_initiated=True))
            self.accounts_health_lay.addWidget(pill)
        self.accounts_health_lay.addStretch(1)

    def _render_accounts_panel(self, accounts: List[Dict[str, Any]]) -> None:
        self._clear_layout(self.accounts_lay)
        t = get_theme_tokens(self._theme)
        self._render_account_health_pills(accounts, t)

        if not accounts:
            empty = QFrame()
            empty.setObjectName("calCard")
            e_lay = QVBoxLayout(empty)
            e_lay.setContentsMargins(14, 14, 14, 14)
            e_lay.setSpacing(8)
            lbl = QLabel("No accounts connected")
            lbl.setFont(get_ui_font(14, 600))
            e_lay.addWidget(lbl)
            desc = QLabel("Connect Outlook (.ics or M365), Google Calendar, or Zoom. Access is read-only and local.")
            desc.setObjectName("calMutedText")
            desc.setWordWrap(True)
            e_lay.addWidget(desc)
            for tab_idx, label in (
                (0, "Connect Microsoft Outlook"),
                (1, "Connect Google Calendar"),
                (2, "Connect Zoom"),
                (3, "Add Calendar Feed (.ics)"),
            ):
                b = QPushButton(label)
                b.setObjectName("calSecondaryBtn")
                b.setCursor(Qt.CursorShape.PointingHandCursor)
                b.clicked.connect(lambda _=False, ti=tab_idx: self._open_connect_dialog(ti))
                e_lay.addWidget(b)
            self.accounts_lay.addWidget(empty)
            self.accounts_lay.addStretch(1)
            return

        for acc in accounts:
            self.accounts_lay.addWidget(self._build_account_card(acc, t))
        self.accounts_lay.addStretch(1)

    def _build_account_card(self, acc: Dict[str, Any], t: Dict[str, Any]) -> QFrame:
        aid = str(acc.get("account_id") or "")
        ptype = str(acc.get("provider_type") or "")
        badge_char, p_label = _provider_display_info(ptype)
        ident = str(acc.get("account_email") or acc.get("display_name") or p_label)
        display_name = str(acc.get("display_name") or "")
        kind_lbl = _account_kind_label(str(acc.get("account_kind") or ""))
        enabled = bool(acc.get("enabled", True))
        is_healthy = bool(acc.get("is_healthy", False))
        state = str(acc.get("connection_state") or "connected")
        state_lbl, state_kind = _state_display_info(state, is_healthy, enabled)
        sel_cals = list(acc.get("selected_calendars") or [])
        last_sync = _format_last_sync(acc.get("last_sync_at"))
        raw_err = str(acc.get("last_error") or "")
        friendly_err = sanitize_oauth_error_for_user(raw_err, provider=ptype)[1] if raw_err else ""
        is_offline_msg = (
            "offline" in friendly_err.lower()
            or "internet" in friendly_err.lower()
            or state in {"offline_cached", "network_offline"}
        )
        if is_offline_msg and enabled and acc.get("is_authenticated", True):
            state_lbl = "Offline (Cached)"
            state_kind = "muted"

        card = QFrame()
        card.setObjectName("calCard")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(8)

        top = QHBoxLayout()
        top.setSpacing(10)
        icon = QLabel(badge_char)
        icon.setFixedSize(30, 30)
        icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        icon.setStyleSheet(
            f"background: {t['accent_dawn']}; color: {t['accent_dawn_text']}; "
            "border-radius: 8px; font-weight: 700; font-size: 12px;"
        )
        top.addWidget(icon)

        id_col = QVBoxLayout()
        id_col.setSpacing(1)
        lbl_id = QLabel(ident)
        lbl_id.setFont(get_ui_font(12.5, 600))
        lbl_id.setWordWrap(True)
        id_col.addWidget(lbl_id)

        sub_parts = [p_label]
        if display_name and display_name != ident:
            sub_parts.insert(0, display_name)
        if kind_lbl:
            sub_parts.append(kind_lbl)
        lbl_sub = QLabel(" · ".join(sub_parts))
        lbl_sub.setObjectName("calMutedText")
        lbl_sub.setWordWrap(True)
        id_col.addWidget(lbl_sub)
        top.addLayout(id_col, 1)

        state_pill = QLabel(state_lbl)
        state_colors = {
            "ok": (t["accent_emerald_tint"], t["accent_emerald"]),
            "info": (t["accent_dawn"], t["accent_dawn_text"]),
            "warn": (t["status_warning_bg"], t["status_warning_text"]),
            "err": (t["status_danger_bg"], t["status_danger_text"]),
            "muted": (t["chip_bg"], t["text_muted"]),
        }
        s_bg, s_fg = state_colors.get(state_kind, state_colors["muted"])
        state_pill.setStyleSheet(
            f"background: {s_bg}; color: {s_fg}; border-radius: 6px; padding: 2px 8px; font-size: 10.5px; font-weight: 600;"
        )
        top.addWidget(state_pill, 0, Qt.AlignmentFlag.AlignTop)
        lay.addLayout(top)

        cal_txt = f"{len(sel_cals)} calendar(s)" if sel_cals else "Primary calendar"
        lbl_meta = QLabel(f"{cal_txt}  ·  {last_sync}")
        lbl_meta.setObjectName("calMutedText")
        lay.addWidget(lbl_meta)

        has_active_error = (
            bool(friendly_err)
            and enabled
            and (not is_healthy or state in {"expired", "failed", "admin_approval_required", "network_offline", "offline_cached"})
        )
        if has_active_error:
            err_box = QLabel(friendly_err)
            err_box.setWordWrap(True)
            err_box.setStyleSheet(
                f"background: {t['status_warning_bg'] if is_offline_msg else t['status_danger_bg']}; "
                f"color: {t['status_warning_text'] if is_offline_msg else t['status_danger_text']}; "
                "border-radius: 8px; padding: 6px 8px; font-size: 11px;"
            )
            lay.addWidget(err_box)

        act_row1 = QHBoxLayout()
        act_row1.setSpacing(6)
        if ptype in {"ms_graph", "google"}:
            btn_cals = QPushButton("Calendars")
            btn_cals.setObjectName("calMiniBtn")
            btn_cals.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_cals.clicked.connect(lambda _=False, a=acc: self._open_calendar_picker(a))
            act_row1.addWidget(btn_cals)

        btn_sync = QPushButton("Retry Sync" if (is_offline_msg or has_active_error) else "Sync")
        btn_sync.setObjectName("calMiniBtn")
        btn_sync.setEnabled(enabled)
        btn_sync.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_sync.clicked.connect(lambda _=False, account_id=aid: self._on_sync_account(account_id))
        act_row1.addWidget(btn_sync)

        needs_reauth = enabled and not is_offline_msg and (
            state in {"expired", "admin_approval_required", "failed"}
            or (not acc.get("is_authenticated") and state not in {"connected", "syncing", "disabled", "offline_cached"})
        )
        if needs_reauth:
            btn_reconn = QPushButton("Reconnect")
            btn_reconn.setObjectName("calDawnBtn")
            btn_reconn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_reconn.clicked.connect(lambda _=False, account_id=aid, pt=ptype: self._on_reconnect_account(account_id, pt))
            act_row1.addWidget(btn_reconn)
        act_row1.addStretch(1)
        lay.addLayout(act_row1)

        act_row2 = QHBoxLayout()
        act_row2.setSpacing(6)
        btn_toggle = QPushButton("Pause" if enabled else "Enable")
        btn_toggle.setObjectName("calMiniBtn")
        btn_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_toggle.clicked.connect(lambda _=False, account_id=aid, en=not enabled: self._on_toggle_account(account_id, en))
        act_row2.addWidget(btn_toggle)

        btn_disc = QPushButton("Remove")
        btn_disc.setObjectName("calMiniDangerBtn")
        btn_disc.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_disc.clicked.connect(lambda _=False, account_id=aid, name=ident: self._on_disconnect_account(account_id, name))
        act_row2.addWidget(btn_disc)
        act_row2.addStretch(1)
        lay.addLayout(act_row2)
        return card

    # ------------------------------------------------------------------ Filtering & View Dispatch
    def _matches_account_and_search(self, m: CalendarMeeting) -> bool:
        if self._selected_account_filter:
            src_match = (m.account_id == self._selected_account_filter) or (
                self._selected_account_filter in (m.source_accounts or [])
            )
            if not src_match and ":" in self._selected_account_filter:
                email_part = self._selected_account_filter.split(":", 1)[1].lower()
                src_match = any(email_part in s.lower() for s in (m.source_accounts or []))
            if not src_match:
                return False

        if self._search_text:
            haystack = " ".join([
                m.title or "",
                m.organizer or "",
                m.organizer_name or "",
                m.platform or "",
                m.meeting_platform_label,
                m.calendar_name or "",
                m.location or "",
                " ".join(m.attendees or []),
            ]).lower()
            if self._search_text not in haystack:
                return False
        return True

    def _filter_meetings(self, meetings: List[CalendarMeeting]) -> List[CalendarMeeting]:
        """Filter meetings by active focus lens, account filter, and search query."""
        today_d = today_in_display_tz()
        tomorrow_d = today_d + timedelta(days=1)
        week_start = self._anchor_date - timedelta(days=self._anchor_date.weekday())
        week_end = week_start + timedelta(days=6)
        now_local = now_in_display_tz()
        out: List[CalendarMeeting] = []
        for m in meetings:
            if m.is_cancelled or not self._matches_account_and_search(m):
                continue
            if self._active_filter == "today":
                if not m.occurs_on_date(today_d):
                    continue
            elif self._active_filter == "tomorrow":
                if not m.occurs_on_date(tomorrow_d):
                    continue
            elif self._active_filter == "week":
                if not any(week_start <= d <= week_end for d in m.local_dates):
                    continue
            else:
                if not (
                    m.is_today
                    or _as_local(m.local_end_time) >= now_local
                    or (m.is_all_day and m.local_dates and m.local_dates[-1] >= today_d)
                ):
                    continue
            out.append(m)
        return out

    def _render_meetings_panel(
        self,
        accounts: List[Dict[str, Any]],
        meetings: List[CalendarMeeting],
        recording_map: Dict[str, int],
        rec_info_map: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> None:
        info_map = rec_info_map if rec_info_map is not None else self._latest_recording_info_map
        self._week_day_columns = []
        self._update_timezone_pill()
        prim_tz_id, sec_tz_ids = self._get_timezone_config()
        t = get_theme_tokens(self._theme)
        matched = [m for m in meetings if not m.is_cancelled and self._matches_account_and_search(m)]
        sel_id = self._inspected_meeting.id if self._inspected_meeting else None

        # 1. MONTH VIEW (Full monthly calendar matrix)
        if self._view_mode == "month":
            self.center_stack.setCurrentIndex(2)
            self.lbl_nav_range.setText(self._anchor_date.strftime("%B %Y"))
            self.month_grid.set_data(
                self._anchor_date.year,
                self._anchor_date.month,
                matched,
                info_map,
                selected_meeting_id=sel_id,
            )
            return

        # 2. WEEK TIME-GRID VIEW (Proportional 5-day or 7-day hourly grid with multi-TZ gutters)
        if self._view_mode == "week" or (self._view_mode == "timeline" and self._active_filter == "week"):
            self.center_stack.setCurrentIndex(1)
            week_start = self._anchor_date - timedelta(days=self._anchor_date.weekday())
            week_end = week_start + timedelta(days=6)
            has_weekend_mtg = any(
                any(week_start <= d <= week_end and d.weekday() >= 5 for d in m.local_dates)
                for m in matched
            )
            num_days = 7 if (self._week_show_weekends or has_weekend_mtg) else 5
            days = [week_start + timedelta(days=i) for i in range(num_days)]
            self.lbl_nav_range.setText(f"{days[0].strftime('%b %d')} – {days[-1].strftime('%b %d, %Y')}")
            self.time_grid.set_data(
                days,
                matched,
                info_map,
                selected_meeting_id=sel_id,
                primary_tz_id=prim_tz_id,
                secondary_tz_ids=sec_tz_ids,
            )
            self._week_day_columns = list(self.time_grid.day_columns)
            return

        # 3. DAY TIME-GRID VIEW (Proportional single-day hourly timeline with multi-TZ gutters)
        if self._view_mode == "timeline":
            self.center_stack.setCurrentIndex(1)
            self.lbl_nav_range.setText(self._anchor_date.strftime("%a, %b %d, %Y"))
            self.time_grid.set_data(
                [self._anchor_date],
                matched,
                info_map,
                selected_meeting_id=sel_id,
                primary_tz_id=prim_tz_id,
                secondary_tz_ids=sec_tz_ids,
            )
            self._week_day_columns = list(self.time_grid.day_columns)
            return

        # 4. AGENDA / FOCUSED LENSES (Today | Tomorrow | This Week | Upcoming)
        self.center_stack.setCurrentIndex(0)
        self._clear_layout(self.meetings_lay)

        today_d = today_in_display_tz()
        tomorrow_d = today_d + timedelta(days=1)

        if self._active_filter == "today":
            self.lbl_nav_range.setText(f"Today · {today_d.strftime('%a, %b %d, %Y')}")
            self._render_today_view(accounts, matched, info_map, t, today_d)
            return

        if self._active_filter == "tomorrow":
            self.lbl_nav_range.setText(f"Tomorrow · {tomorrow_d.strftime('%a, %b %d, %Y')}")
            self._render_tomorrow_view(accounts, matched, info_map, t, tomorrow_d)
            return

        if self._active_filter == "week":
            week_start = self._anchor_date - timedelta(days=self._anchor_date.weekday())
            week_end = week_start + timedelta(days=6)
            self.lbl_nav_range.setText(f"{week_start.strftime('%b %d')} – {week_end.strftime('%b %d, %Y')}")
            self._render_this_week_view(accounts, matched, info_map, t, week_start, week_end)
            return

        # Default: Upcoming Intelligent Chronological Agenda
        self.lbl_nav_range.setText(f"Upcoming · {today_d.strftime('%B %Y')}")
        self._render_upcoming_agenda_view(accounts, matched, info_map, t, today_d, tomorrow_d)

    # ------------------------------------------------------------------ Distinct Focus Views
    def _add_empty_card(self, accounts: List[Dict[str, Any]], heading: str, body_text: str) -> None:
        empty = QFrame()
        empty.setObjectName("calCard")
        empty.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        e_lay = QVBoxLayout(empty)
        e_lay.setContentsMargins(24, 28, 24, 28)
        e_lay.setSpacing(10)
        if not accounts:
            lbl = QLabel("Bring your schedule into VOX")
            lbl.setFont(get_ui_font(17, 600))
            e_lay.addWidget(lbl)
            sub = QLabel(
                "Connect Outlook (.ics or M365), Google Calendar, or Zoom. Meetings sync automatically "
                "and link cleanly to your local VOX summaries & transcripts."
            )
            sub.setObjectName("calMutedText")
            sub.setWordWrap(True)
            e_lay.addWidget(sub)
            cta = QPushButton("Connect Your First Calendar")
            cta.setObjectName("calPrimaryBtn")
            cta.setCursor(Qt.CursorShape.PointingHandCursor)
            cta.clicked.connect(lambda: self._open_connect_dialog())
            e_lay.addWidget(cta, 0, Qt.AlignmentFlag.AlignLeft)
        else:
            lbl = QLabel(heading)
            lbl.setFont(get_ui_font(15, 600))
            e_lay.addWidget(lbl)
            sub = QLabel(body_text)
            sub.setObjectName("calMutedText")
            sub.setWordWrap(True)
            e_lay.addWidget(sub)
        self.meetings_lay.addWidget(empty)
        self.meetings_lay.addStretch(1)

    def _render_today_view(
        self,
        accounts: List[Dict[str, Any]],
        matched: List[CalendarMeeting],
        info_map: Dict[str, Dict[str, Any]],
        t: Dict[str, Any],
        today_d: date,
    ) -> None:
        today_all = sorted(
            [m for m in matched if m.occurs_on_date(today_d)],
            key=lambda x: (0 if x.is_all_day else 1, x.local_start_time),
        )
        all_day = [m for m in today_all if m.is_all_day]
        timed = [m for m in today_all if not m.is_all_day]

        # Focus & Remaining Availability summary banner
        total_mins = sum(max(5, m.duration_minutes) for m in timed)
        rem_timed = [m for m in timed if not m.is_past]
        ended_timed = [m for m in timed if m.is_past]
        focus_mins = max(0, 480 - total_mins)

        summary_bar = QFrame()
        summary_bar.setObjectName("calSummaryStrip")
        summary_bar.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        sb_lay = QHBoxLayout(summary_bar)
        sb_lay.setContentsMargins(16, 10, 16, 10)
        sb_lay.setSpacing(14)
        lbl_s1 = QLabel(f"{len(today_all)} meeting{'s' if len(today_all) != 1 else ''} · {_fmt_duration(total_mins)} booked")
        lbl_s1.setFont(get_ui_font(12.5, 600))
        sb_lay.addWidget(lbl_s1)
        lbl_s2 = QLabel(f"{len(rem_timed)} remaining · {_fmt_duration(focus_mins)} open focus")
        lbl_s2.setObjectName("calMutedText")
        sb_lay.addWidget(lbl_s2)
        sb_lay.addStretch(1)
        btn_day_tl = QPushButton("Open Hourly Day Grid →")
        btn_day_tl.setObjectName("calMiniBtn")
        btn_day_tl.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_day_tl.clicked.connect(lambda: self.set_view_mode("timeline"))
        sb_lay.addWidget(btn_day_tl)
        self.meetings_lay.addWidget(summary_bar)

        if not today_all:
            self._add_empty_card(
                accounts,
                "Clear schedule today",
                "You have no meetings remaining today — enjoy uninterrupted focus time or check Tomorrow / Upcoming.",
            )
            return

        if all_day:
            self._add_all_day_strip(all_day, info_map, t)

        # Prominent Next / Live Hero Card
        if rem_timed:
            hero = rem_timed[0]
            lbl_h = QLabel("HAPPENING NOW" if hero.is_happening_now else "NEXT UP TODAY")
            lbl_h.setObjectName("calSectionHeader")
            self.meetings_lay.addWidget(lbl_h)
            self.meetings_lay.addWidget(self._build_meeting_card(hero, info_map.get(hero.id), t, prominent=True))

            if len(rem_timed) > 1:
                lbl_l = QLabel("LATER TODAY")
                lbl_l.setObjectName("calSectionHeader")
                self.meetings_lay.addWidget(lbl_l)
                for m in rem_timed[1:]:
                    self.meetings_lay.addWidget(self._build_meeting_card(m, info_map.get(m.id), t))

        if ended_timed:
            lbl_e = QLabel(f"EARLIER TODAY ({len(ended_timed)} ENDED)")
            lbl_e.setObjectName("calSectionHeader")
            self.meetings_lay.addWidget(lbl_e)
            for m in ended_timed:
                self.meetings_lay.addWidget(self._build_meeting_card(m, info_map.get(m.id), t))

        self.meetings_lay.addStretch(1)

    def _render_tomorrow_view(
        self,
        accounts: List[Dict[str, Any]],
        matched: List[CalendarMeeting],
        info_map: Dict[str, Dict[str, Any]],
        t: Dict[str, Any],
        tomorrow_d: date,
    ) -> None:
        tom_all = sorted(
            [m for m in matched if m.occurs_on_date(tomorrow_d)],
            key=lambda x: (0 if x.is_all_day else 1, x.local_start_time),
        )
        all_day = [m for m in tom_all if m.is_all_day]
        timed = [m for m in tom_all if not m.is_all_day]
        total_mins = sum(max(5, m.duration_minutes) for m in timed)

        summary_bar = QFrame()
        summary_bar.setObjectName("calSummaryStrip")
        summary_bar.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        sb_lay = QHBoxLayout(summary_bar)
        sb_lay.setContentsMargins(16, 10, 16, 10)
        sb_lay.setSpacing(12)
        first_str = f"First at {timed[0].local_start_time.strftime('%I:%M %p').lstrip('0')}" if timed else "Open morning"
        lbl_s1 = QLabel(f"Tomorrow ({tomorrow_d.strftime('%a, %b %d')}): {len(tom_all)} event{'s' if len(tom_all) != 1 else ''} · {_fmt_duration(total_mins)}")
        lbl_s1.setFont(get_ui_font(12.5, 600))
        sb_lay.addWidget(lbl_s1)
        lbl_s2 = QLabel(first_str)
        lbl_s2.setObjectName("calMutedText")
        sb_lay.addWidget(lbl_s2)
        sb_lay.addStretch(1)
        btn_day = QPushButton("View Day Timeline →")
        btn_day.setObjectName("calMiniBtn")
        btn_day.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_day.clicked.connect(lambda: self._on_day_header_clicked(tomorrow_d))
        sb_lay.addWidget(btn_day)
        self.meetings_lay.addWidget(summary_bar)

        if not tom_all:
            self._add_empty_card(accounts, "Nothing scheduled for tomorrow", "Tomorrow is wide open for focus work.")
            return

        if all_day:
            self._add_all_day_strip(all_day, info_map, t)
        for m in timed:
            self.meetings_lay.addWidget(self._build_meeting_card(m, info_map.get(m.id), t))
        self.meetings_lay.addStretch(1)

    def _render_this_week_view(
        self,
        accounts: List[Dict[str, Any]],
        matched: List[CalendarMeeting],
        info_map: Dict[str, Dict[str, Any]],
        t: Dict[str, Any],
        week_start: date,
        week_end: date,
    ) -> None:
        # 7-Day visual distribution bar
        dist_bar = VoxWeekDistributionBar(theme=self._theme)
        dist_bar.set_week_data(week_start, matched, self._theme)
        dist_bar.day_selected.connect(self._on_day_header_clicked)
        self.meetings_lay.addWidget(dist_bar)

        week_mtgs = [
            m for m in matched
            if any(week_start <= d <= week_end for d in m.local_dates)
        ]
        if not week_mtgs:
            self._add_empty_card(accounts, "No meetings this week", "Use ← / → to browse other weeks or open Month View.")
            return

        today_d = today_in_display_tz()
        for i in range(7):
            d = week_start + timedelta(days=i)
            day_list = sorted(
                [m for m in week_mtgs if m.occurs_on_date(d)],
                key=lambda x: (0 if x.is_all_day else 1, x.local_start_time),
            )
            if not day_list:
                continue
            prefix = "TODAY · " if d == today_d else ("TOMORROW · " if d == today_d + timedelta(days=1) else "")
            hdr_row = QHBoxLayout()
            g_lbl = QLabel(f"{prefix}{d.strftime('%A, %b %d').upper()} ({len(day_list)})")
            g_lbl.setObjectName("calSectionHeader")
            hdr_row.addWidget(g_lbl)
            hdr_row.addStretch(1)
            btn_open_d = QPushButton("Day Grid")
            btn_open_d.setObjectName("calMiniBtn")
            btn_open_d.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_open_d.clicked.connect(lambda _=False, td=d: self._on_day_header_clicked(td))
            hdr_row.addWidget(btn_open_d)
            self.meetings_lay.addLayout(hdr_row)
            for m in day_list:
                self.meetings_lay.addWidget(self._build_meeting_card(m, info_map.get(m.id), t))

        self.meetings_lay.addStretch(1)

    def _render_upcoming_agenda_view(
        self,
        accounts: List[Dict[str, Any]],
        matched: List[CalendarMeeting],
        info_map: Dict[str, Dict[str, Any]],
        t: Dict[str, Any],
        today_d: date,
        tomorrow_d: date,
    ) -> None:
        now_local = now_in_display_tz()
        # Keep today's ended meetings (shown clearly at bottom of Today) + all upcoming events
        relevant = [
            m for m in matched
            if m.is_today or _as_local(m.local_end_time) >= now_local or (m.is_all_day and m.local_dates and m.local_dates[-1] >= today_d)
        ]
        relevant.sort(key=lambda x: (x.local_start_time.date(), 0 if x.is_all_day else 1, x.local_start_time))

        if not relevant:
            self._add_empty_card(
                accounts,
                "No upcoming meetings found",
                "Try clearing your search query, switching to Month View to browse past meetings, or clicking Sync.",
            )
            return

        # Paginate visible cards so 200+ recurring events NEVER overflow Qt's 32767px widget height cap
        total_relevant = len(relevant)
        page_limit = max(25, int(getattr(self, "_upcoming_limit", 35) or 35))
        visible_relevant = relevant[:page_limit]
        hidden_count = max(0, total_relevant - len(visible_relevant))

        # Highlight the single next upcoming / live timed meeting prominently at top
        next_hero: Optional[CalendarMeeting] = None
        for m in visible_relevant:
            if not m.is_all_day and not m.is_past:
                next_hero = m
                break

        if next_hero is not None:
            h_lbl = QLabel("HAPPENING NOW" if next_hero.is_happening_now else "NEXT SCHEDULED MEETING")
            h_lbl.setObjectName("calSectionHeader")
            self.meetings_lay.addWidget(h_lbl)
            self.meetings_lay.addWidget(self._build_meeting_card(next_hero, info_map.get(next_hero.id), t, prominent=True))

        # Group remaining items intelligently: Today, Tomorrow, Rest of This Week, Next Week, Later
        week_end = today_d + timedelta(days=(6 - today_d.weekday()))
        next_week_end = week_end + timedelta(days=7)

        buckets: List[Tuple[str, List[CalendarMeeting]]] = []
        bucket_map: Dict[str, List[CalendarMeeting]] = {}

        def _add_to_bucket(b_title: str, mtg: CalendarMeeting) -> None:
            if b_title not in bucket_map:
                bucket_map[b_title] = []
                buckets.append((b_title, bucket_map[b_title]))
            bucket_map[b_title].append(mtg)

        ended_today: List[CalendarMeeting] = []
        for m in visible_relevant:
            if next_hero is not None and m.id == next_hero.id:
                continue
            d = m.local_start_time.date()
            if m.is_today and m.is_past and not m.is_all_day:
                ended_today.append(m)
                continue
            if m.is_today:
                _add_to_bucket(f"TODAY · {today_d.strftime('%a, %b %d').upper()}", m)
            elif m.is_tomorrow:
                _add_to_bucket(f"TOMORROW · {tomorrow_d.strftime('%a, %b %d').upper()}", m)
            elif d <= week_end:
                _add_to_bucket(f"THIS WEEK · {d.strftime('%A, %b %d').upper()}", m)
            elif d <= next_week_end:
                _add_to_bucket(f"NEXT WEEK · {d.strftime('%a, %b %d').upper()}", m)
            else:
                _add_to_bucket(d.strftime("%a, %b %d, %Y").upper(), m)

        for grp_label, grp_items in buckets:
            g_lbl = QLabel(grp_label)
            g_lbl.setObjectName("calSectionHeader")
            self.meetings_lay.addWidget(g_lbl)
            for m in grp_items:
                self.meetings_lay.addWidget(self._build_meeting_card(m, info_map.get(m.id), t))

        if ended_today:
            g_lbl = QLabel(f"EARLIER TODAY · ENDED ({len(ended_today)})")
            g_lbl.setObjectName("calSectionHeader")
            self.meetings_lay.addWidget(g_lbl)
            for m in ended_today:
                self.meetings_lay.addWidget(self._build_meeting_card(m, info_map.get(m.id), t))

        if hidden_count > 0:
            btn_more = QPushButton(f"Show more upcoming meetings (+{hidden_count} more)")
            btn_more.setObjectName("calSecondaryBtn")
            btn_more.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_more.setFixedHeight(36)

            def _load_more_upcoming() -> None:
                self._upcoming_limit = int(getattr(self, "_upcoming_limit", 35) or 35) + 35
                self._refresh_meetings_only()

            btn_more.clicked.connect(_load_more_upcoming)
            self.meetings_lay.addWidget(btn_more)

        self.meetings_lay.addStretch(1)

    def _add_all_day_strip(
        self,
        all_day_events: List[CalendarMeeting],
        info_map: Dict[str, Dict[str, Any]],
        t: Dict[str, Any],
    ) -> None:
        strip = QFrame()
        strip.setObjectName("calAllDayBanner")
        strip.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        lay = QHBoxLayout(strip)
        lay.setContentsMargins(12, 8, 12, 8)
        lay.setSpacing(8)
        lbl = QLabel("ALL DAY")
        lbl.setObjectName("calKpiLabel")
        lay.addWidget(lbl)
        for m in all_day_events:
            rec_info = info_map.get(m.id)
            _pl, acc, soft_bg, fg = platform_palette(m.platform, self._theme)
            b = QPushButton(m.title or "All-day event")
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setStyleSheet(
                f"QPushButton {{ background: {soft_bg}; color: {fg}; border-left: 3px solid {acc}; "
                "border-radius: 7px; padding: 3px 10px; font-size: 12px; font-weight: 600; }}"
                f"QPushButton:hover {{ border: 1px solid {acc}; border-left: 3px solid {acc}; }}"
            )
            b.clicked.connect(lambda _=False, mt=m, ri=rec_info: self._on_grid_meeting_clicked(mt, ri))
            lay.addWidget(b)
        lay.addStretch(1)
        self.meetings_lay.addWidget(strip)

    def _build_meeting_card(
        self,
        m: CalendarMeeting,
        rec_info: Optional[Dict[str, Any]],
        t: Dict[str, Any],
        *,
        prominent: bool = False,
    ) -> QFrame:
        rec_id = int(rec_info["meeting_id"]) if rec_info and rec_info.get("meeting_id") else None
        plat_label, plat_acc, plat_bg, plat_fg = platform_palette(m.platform, self._theme)
        is_live = m.is_happening_now
        is_past = m.is_past and not is_live

        card = QFrame()
        card.setObjectName(
            "calMeetingCardProminent" if (prominent or is_live) else ("calMeetingCardPast" if is_past else "calMeetingCard")
        )
        card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        # Left platform accent bar via clean outer HBox
        outer_h = QHBoxLayout(card)
        outer_h.setContentsMargins(0, 0, 0, 0)
        outer_h.setSpacing(0)

        accent_bar = QFrame()
        accent_bar.setFixedWidth(4)
        accent_bar.setStyleSheet(
            f"background: {t['border'] if is_past else plat_acc}; "
            "border: none; border-top-left-radius: 13px; border-bottom-left-radius: 13px;"
        )
        outer_h.addWidget(accent_bar)

        lay = QVBoxLayout()
        lay.setContentsMargins(14, 11, 14, 11)
        lay.setSpacing(7)
        outer_h.addLayout(lay, 1)

        # Row 1: Time + status pill + Platform pill + Recorded pill
        top = QHBoxLayout()
        top.setSpacing(8)
        time_str, rel_str = _format_time_window(m)
        lbl_time = QLabel(time_str)
        lbl_time.setFont(get_ui_font(12.5, 600))
        if is_past:
            lbl_time.setStyleSheet(f"color: {t['text_muted']};")
        top.addWidget(lbl_time)

        if is_live:
            live_lbl = QLabel("● Live Now")
            live_lbl.setStyleSheet(
                f"background: {t['accent_emerald_tint']}; color: {t['accent_emerald']}; "
                "border-radius: 6px; padding: 1px 7px; font-size: 10.5px; font-weight: 700;"
            )
            top.addWidget(live_lbl)
        elif is_past:
            end_lbl = QLabel("Ended")
            end_lbl.setStyleSheet(
                f"background: {t['chip_bg']}; color: {t['text_muted']}; "
                "border-radius: 6px; padding: 1px 7px; font-size: 10.5px; font-weight: 600;"
            )
            top.addWidget(end_lbl)
        elif prominent and rel_str:
            rel_lbl = QLabel(rel_str)
            rel_lbl.setStyleSheet(
                f"background: {t['accent_dawn']}; color: {t['accent_dawn_text']}; "
                "border-radius: 6px; padding: 1px 7px; font-size: 10.5px; font-weight: 600;"
            )
            top.addWidget(rel_lbl)

        if rec_id:
            rec_badge = QLabel("✓ Summary Ready" if (rec_info and rec_info.get("has_summary")) else "✓ Recorded")
            rec_badge.setStyleSheet(
                f"background: {t['accent_emerald_tint']}; color: {t['accent_emerald']}; "
                "border-radius: 6px; padding: 1px 7px; font-size: 10.5px; font-weight: 700;"
            )
            top.addWidget(rec_badge)

        top.addStretch(1)

        if plat_label != "Calendar Event":
            lbl_plat = QLabel(plat_label)
            lbl_plat.setStyleSheet(
                f"background: {plat_bg}; color: {plat_fg}; border-radius: 6px; padding: 2px 8px; font-size: 10.5px; font-weight: 700;"
            )
            top.addWidget(lbl_plat)

        if m.is_recurring:
            rec_lbl = QLabel("Modified" if m.is_modified_occurrence else "Recurring")
            rec_lbl.setStyleSheet(
                f"background: {t['chip_bg']}; color: {t['text_muted']}; border-radius: 6px; padding: 2px 7px; font-size: 10px; font-weight: 600;"
            )
            top.addWidget(rec_lbl)
        lay.addLayout(top)

        # Row 2: Title
        lbl_title = QLabel(m.title or "Untitled Meeting")
        lbl_title.setFont(get_ui_font(14.5 if prominent else 14, 600))
        lbl_title.setWordWrap(True)
        if is_past:
            lbl_title.setStyleSheet(f"color: {t['text_secondary']};")
        lay.addWidget(lbl_title)

        # Row 3: Concise metadata (Host / Attendees / Location / Linked summary excerpt)
        meta_parts: List[str] = []
        org = m.organizer_name or m.organizer
        if org:
            meta_parts.append(f"Host: {org}")
        if m.attendees:
            meta_parts.append(f"{len(m.attendees)} attendee{'s' if len(m.attendees) != 1 else ''}")
        if m.location and not str(m.location).startswith("http") and m.location.lower() != "online meeting":
            meta_parts.append(m.location)
        if not meta_parts and rec_info and rec_info.get("brief_excerpt"):
            meta_parts.append(str(rec_info["brief_excerpt"])[:110])
        if meta_parts:
            lbl_meta = QLabel("  ·  ".join(meta_parts))
            lbl_meta.setObjectName("calMutedText")
            lbl_meta.setWordWrap(True)
            lay.addWidget(lbl_meta)

        # Row 4: Sensible contextual actions (Join / Prepare for upcoming; Summary / Transcript / Ask VOX for recorded)
        act = QHBoxLayout()
        act.setSpacing(6)
        if not is_past and m.join_url:
            btn_join = QPushButton("Join Meeting")
            btn_join.setObjectName("calFathomBtn")
            btn_join.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_join.clicked.connect(lambda _=False, mt=m: self._on_join_meeting(mt))
            act.addWidget(btn_join)

        if rec_id:
            btn_sum = QPushButton("Open Summary")
            btn_sum.setObjectName("calDawnBtn")
            btn_sum.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_sum.clicked.connect(lambda _=False, rid=rec_id: self.open_meeting_section_requested.emit(rid, "summary"))
            act.addWidget(btn_sum)

            btn_tr = QPushButton("Transcript")
            btn_tr.setObjectName("calMiniBtn")
            btn_tr.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_tr.clicked.connect(lambda _=False, rid=rec_id: self.open_meeting_section_requested.emit(rid, "transcript"))
            act.addWidget(btn_tr)
        elif not is_past:
            btn_prep = QPushButton("Prepare Notetaker")
            btn_prep.setObjectName("calDawnBtn")
            btn_prep.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_prep.clicked.connect(lambda _=False, mt=m: self._on_prepare_notetaker(mt))
            act.addWidget(btn_prep)

        act.addStretch(1)

        btn_inspect = QPushButton("Inspect")
        btn_inspect.setObjectName("calMiniBtn")
        btn_inspect.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_inspect.clicked.connect(lambda _=False, mt=m, rid=rec_id, ri=rec_info: self.inspect_meeting(mt, rid, ri))
        act.addWidget(btn_inspect)

        btn_details = QPushButton("Details")
        btn_details.setObjectName("calMiniBtn")
        btn_details.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_details.clicked.connect(lambda _=False, mt=m, rid=rec_id, ri=rec_info: self._open_meeting_details(mt, rid, ri))
        act.addWidget(btn_details)
        lay.addLayout(act)
        return card

    # ------------------------------------------------------------------ Actions
    def _open_connect_dialog(self, tab_index: int = 0) -> None:
        from voxlocal.ui.calendar_connect_dialog import VoxCalendarConnectDialog

        dlg = VoxCalendarConnectDialog(self.controller, theme=self._theme, parent=self)
        if hasattr(dlg, "_select_tab"):
            dlg._select_tab(tab_index)
        dlg.connected.connect(lambda msg: self._on_account_connected(msg))
        dlg.exec()
        self.refresh()

    def _on_account_connected(self, msg: str) -> None:
        self.status_toast.emit("Calendar Connected", msg or "Calendar connected.")
        self.refresh()

    def _open_calendar_picker(self, account: Dict[str, Any]) -> None:
        dlg = CalendarSelectionDialog(self.controller, account, theme=self._theme, parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self.status_toast.emit("Calendars Updated", "Calendar selection updated. Syncing events...")
            self.refresh()

    def _open_meeting_details(
        self,
        meeting: CalendarMeeting,
        recording_id: Optional[int],
        recording_info: Optional[Dict[str, Any]] = None,
    ) -> None:
        dlg = CalendarMeetingDetailsDialog(
            meeting,
            self.controller,
            recording_id=recording_id,
            recording_info=recording_info,
            theme=self._theme,
            parent=self,
        )
        dlg.prepare_notetaker_clicked.connect(self._on_prepare_notetaker)
        dlg.open_recording_clicked.connect(lambda rid: self.open_meeting_recording_requested.emit(rid))
        dlg.open_section_clicked.connect(lambda rid, sec: self.open_meeting_section_requested.emit(rid, sec))
        dlg.exec()

    def _on_sync_all_clicked(self) -> None:
        if hasattr(self.controller, "sync_all_calendars"):
            self.controller.sync_all_calendars(force=True)
            self.status_toast.emit("Calendar Sync", "Refreshing all connected calendars...")
            QTimer.singleShot(450, self.refresh)

    def _on_sync_account(self, account_id: str) -> None:
        if hasattr(self.controller, "sync_calendar_account"):
            self.controller.sync_calendar_account(account_id)
            self.status_toast.emit("Calendar Sync", "Refreshing calendar account...")
            QTimer.singleShot(450, self.refresh)

    def _on_reconnect_account(self, account_id: str, provider_type: str) -> None:
        tab_map = {"ms_graph": 0, "google": 1, "zoom": 2, "ics": 3, "outlook_mapi": 3, "local_mapi": 3}
        self._open_connect_dialog(tab_map.get((provider_type or "").lower(), 0))

    def _on_toggle_account(self, account_id: str, enabled: bool) -> None:
        if hasattr(self.controller, "set_calendar_account_enabled"):
            self.controller.set_calendar_account_enabled(account_id, enabled)
            self.status_toast.emit(
                "Calendar Account",
                "Account resumed and syncing." if enabled else "Account synchronization paused.",
            )
            self.refresh()

    def _on_disconnect_account(self, account_id: str, display_name: str) -> None:
        reply = QMessageBox.question(
            self,
            "Remove Calendar Account",
            f"Remove {display_name} from VOX? Local audio recordings and transcripts will remain untouched.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes and hasattr(self.controller, "disconnect_calendar_account"):
            self.controller.disconnect_calendar_account(account_id)
            self.status_toast.emit("Calendar Removed", f"Removed {display_name}.")
            self.refresh()

    def _on_join_meeting(self, meeting: CalendarMeeting) -> None:
        if hasattr(self.controller, "start_meeting_from_calendar"):
            ok, msg = self.controller.start_meeting_from_calendar(meeting)
            self.status_toast.emit("Join Meeting" if ok else "Calendar Join Error", msg)

    def _on_prepare_notetaker(self, meeting: CalendarMeeting) -> None:
        if hasattr(self.controller, "prepare_notetaker_for_meeting"):
            ok, msg = self.controller.prepare_notetaker_for_meeting(meeting, start_recording=False)
            self.status_toast.emit("Notetaker Ready" if ok else "Notetaker", msg)
        self.prepare_notetaker_requested.emit(meeting)

    def _on_spotlight_join(self) -> None:
        if self._current_spotlight is not None:
            self._on_join_meeting(self._current_spotlight)

    def _on_spotlight_prepare(self) -> None:
        if self._current_spotlight is not None:
            self._on_prepare_notetaker(self._current_spotlight)

    # ------------------------------------------------------------------ Theme
    def apply_theme(self, theme_name: str) -> None:
        self._theme = "dark" if (theme_name or "").lower() == "dark" else "light"
        t = get_theme_tokens(self._theme)
        if hasattr(self, "btn_cal_info"):
            self.btn_cal_info.set_theme(self._theme)
        if hasattr(self, "cmb_account_filter") and hasattr(self.cmb_account_filter, "set_theme"):
            self.cmb_account_filter.set_theme(self._theme)
        if hasattr(self, "mini_month"):
            self.mini_month.apply_theme(self._theme)
        if hasattr(self, "time_grid"):
            self.time_grid.apply_theme(self._theme)
        if hasattr(self, "month_grid"):
            self.month_grid.apply_theme(self._theme)
        self._update_timezone_pill()
        if hasattr(self, "btn_toggle_mini_rail"):
            self.btn_toggle_mini_rail.setIcon(get_icon("calendar", t["text_secondary"], 15))
        if hasattr(self, "btn_nav_prev"):
            self.btn_nav_prev.setIcon(get_icon("chevron_left", t["text_secondary"], 14))
        if hasattr(self, "btn_nav_next"):
            self.btn_nav_next.setIcon(get_icon("chevron_right", t["text_secondary"], 14))
        if hasattr(self, "btn_sync_now"):
            self.btn_sync_now.setIcon(get_icon("refresh", t["text_secondary"], 13))
        if hasattr(self, "btn_add_account"):
            self.btn_add_account.setIcon(get_icon("plus", t["primary_btn_text"], 13))
        if hasattr(self, "btn_toggle_briefing"):
            self.btn_toggle_briefing.setIcon(get_icon("sparkles", t["accent"], 13))
        if hasattr(self, "_cal_search_action"):
            self._cal_search_action.setIcon(get_icon("search", t["text_muted"], 13))

        self.setStyleSheet(
            f"""
            CalendarPage, QWidget#calScrollHost {{
                background: {t['background']};
                color: {t['text_primary']};
            }}
            CalendarPage QLabel {{
                color: {t['text_primary']};
                background: transparent;
                border: none;
            }}
            QLabel#calSub, QLabel#calMutedText {{
                color: {t['text_muted']};
                font-size: 12px;
            }}
            QLabel#calKpiLabel, QLabel#calSectionHeader {{
                color: {t['text_muted']};
                font-size: 10.5px;
                font-weight: 700;
                letter-spacing: 0.7px;
                padding-top: 2px;
            }}
            QLabel#calAgendaPreview {{
                background: {t['surface_container']};
                color: {t['text_secondary']};
                border-radius: 8px;
                padding: 8px 10px;
                font-size: 11.5px;
            }}
            QFrame#calRibbonSep {{
                background: {t['outline_variant']};
                border: none;
            }}
            QFrame#calNavInline {{
                background: transparent;
                border: none;
            }}
            QFrame#calCard, QFrame#calMeetingCard, QFrame#calSidePanel,
            QFrame#calHealthStrip, QFrame#calInspectorCard, QFrame#calSummaryStrip, QFrame#calAllDayBanner {{
                background: {t['surface']};
                border: 1px solid {t['outline_variant']};
                border-radius: 14px;
            }}
            QFrame#calMeetingCardProminent {{
                background: {t['surface']};
                border: 1.5px solid {t['primary_btn_bg']};
                border-radius: 14px;
            }}
            QFrame#calMeetingCardPast {{
                background: {t['surface_container']};
                border: 1px solid {t['outline_variant']};
                border-radius: 14px;
            }}
            QFrame#calSpotlightCard {{
                background: {t['surface']};
                border: 1px solid {t['dawn_btn_border'] if self._theme == 'light' else t['outline_variant']};
                border-radius: 14px;
            }}
            QFrame#calLinkedRecCard {{
                background: {t['surface']};
                border: 1px solid {t['accent_emerald']};
                border-radius: 14px;
            }}
            QFrame#calSyncAlertBanner {{
                background: {t['status_warning_bg']};
                color: {t['status_warning_text']};
                border: 1px solid {t['status_warning']};
                border-radius: 12px;
            }}
            QPushButton#calIconGhostBtn {{
                background: transparent;
                border: none;
                border-radius: 14px;
                padding: 0px;
            }}
            QPushButton#calIconGhostBtn:hover {{
                background: {t['surface_hover']};
            }}
            QPushButton#calPrimaryBtn {{
                background: {t['primary_btn_bg']};
                color: {t['primary_btn_text']};
                border: none;
                border-radius: 16px;
                padding: 5px 15px;
                font-weight: 600;
                font-size: 12.5px;
            }}
            QPushButton#calPrimaryBtn:hover {{
                background: {t['primary_btn_hover']};
            }}
            QPushButton#calFathomBtn {{
                background: {t['fathom_btn_bg']};
                color: {t['fathom_btn_text']};
                border: none;
                border-radius: 9px;
                padding: 5px 12px;
                min-height: 22px;
                font-weight: 600;
                font-size: 12px;
            }}
            QPushButton#calFathomBtn:hover {{
                background: {t['fathom_btn_hover']};
            }}
            QPushButton#calDawnBtn {{
                background: {t['dawn_btn_bg']};
                color: {t['dawn_btn_text']};
                border: 1px solid {t['dawn_btn_border']};
                border-radius: 9px;
                padding: 5px 12px;
                min-height: 22px;
                font-weight: 600;
                font-size: 12px;
            }}
            QPushButton#calDawnBtn:hover {{
                background: {t['accent_dawn_hover']};
            }}
            QPushButton#calSecondaryBtn {{
                background: {t['surface']};
                color: {t['text_primary']};
                border: 1px solid {t['outline_variant']};
                border-radius: 15px;
                padding: 4px 13px;
                min-height: 22px;
                font-weight: 500;
                font-size: 12px;
            }}
            QPushButton#calSecondaryBtn:hover {{
                background: {t['surface_hover']};
                border-color: {t['border']};
            }}
            QPushButton#calFilterBtn {{
                background: {t['surface']};
                color: {t['text_secondary']};
                border: 1px solid {t['outline_variant']};
                border-radius: 13px;
                min-height: 26px;
                padding: 2px 11px;
                font-size: 12px;
                font-weight: 500;
            }}
            QPushButton#calFilterBtn:hover {{
                background: {t['surface_hover']};
                color: {t['text_primary']};
                border-color: {t['border']};
            }}
            QPushButton#calFilterBtnActive {{
                background: {t['accent_dawn']};
                color: {t['accent_dawn_text']};
                border: 1px solid {t['dawn_btn_border']};
                border-radius: 13px;
                min-height: 26px;
                padding: 2px 11px;
                font-size: 12px;
                font-weight: 600;
            }}
            QPushButton#calPulseBtn {{
                background: {t['accent_dawn_tint']};
                color: {t['accent_dawn_text']};
                border: 1px solid {t['dawn_btn_border']};
                border-radius: 14px;
                min-height: 26px;
                padding: 2px 11px;
                font-size: 12px;
                font-weight: 600;
            }}
            QPushButton#calPulseBtn:hover {{
                background: {t['accent_dawn']};
            }}
            QPushButton#calPulseBtn:checked {{
                background: {t['primary_btn_bg']};
                color: {t['primary_btn_text']};
                border-color: {t['primary_btn_bg']};
            }}
            QPushButton#calMiniBtn {{
                background: {t['surface_container']};
                color: {t['text_secondary']};
                border: 1px solid {t['outline_variant']};
                border-radius: 8px;
                padding: 3px 9px;
                min-height: 20px;
                font-size: 11.5px;
                font-weight: 500;
            }}
            QPushButton#calMiniBtn:hover {{
                background: {t['surface_hover']};
                color: {t['text_primary']};
            }}
            QPushButton#calSeriesLinkBtn {{
                text-align: left;
                background: {t['surface_container']};
                color: {t['primary_btn_bg']};
                border: 1px solid {t['outline_variant']};
                border-radius: 8px;
                padding: 5px 10px;
                font-size: 11.5px;
                font-weight: 600;
            }}
            QPushButton#calSeriesLinkBtn:hover {{
                background: {t['accent_dawn']};
                border-color: {t['primary_btn_bg']};
            }}
            QPushButton#calMiniDangerBtn {{
                background: transparent;
                color: {t['accent_crimson']};
                border: 1px solid {t['outline_variant']};
                border-radius: 8px;
                padding: 3px 9px;
                min-height: 20px;
                font-size: 11.5px;
                font-weight: 500;
            }}
            QPushButton#calMiniDangerBtn:hover {{
                background: {t['accent_coral_tint']};
            }}
            QLineEdit#calSearchInput {{
                background: {t['surface']};
                color: {t['text_primary']};
                border: 1px solid {t['outline_variant']};
                border-radius: 15px;
                padding: 3px 10px;
                font-size: 12px;
            }}
            QLineEdit#calSearchInput:focus {{
                border: 1.5px solid {t['input_focus_border']};
            }}
            QScrollArea {{
                background: transparent;
                border: none;
            }}
            QScrollArea > QWidget > QWidget {{
                background: transparent;
            }}
            {get_scrollbar_qss(self._theme)}
            """
        )
        self.refresh()
