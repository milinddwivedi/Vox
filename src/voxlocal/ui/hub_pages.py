"""VOX Hub Workspace Pages: Home, Dictionary, Snippets, Style, Scratchpad & Insights."""

from __future__ import annotations

import csv
import json
import weakref
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional

from PyQt6.QtCore import QRectF, QSize, Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QBrush, QColor, QDesktopServices, QFont, QPainter, QPainterPath, QPen
from PyQt6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from voxlocal.core.logger import get_logger
from voxlocal.engine.meeting_intelligence import MeetingIntelligenceEngine
from voxlocal.ui.components import VoxEmptyStateWidget, VoxPreMeetingBriefingDialog, VoxToggleSwitch
from voxlocal.ui.icons import get_icon
from voxlocal.ui.meeting_ui_helpers import VoxFlatComboBox, VoxInfoTooltipButton, VoxSegmentedControl
from voxlocal.ui.theme import (
    get_dialog_qss,
    get_scrollbar_qss,
    get_theme_palette,
    get_theme_tokens,
    get_ui_font,
)

if TYPE_CHECKING:
    from voxlocal.core.controller import AppController

logger = get_logger("ui.hub_pages")


def _safe_date_bucket(ts_str: str) -> str:
    """Group ISO or SQLite timestamp strings into Today / Yesterday / Earlier."""
    raw = str(ts_str or "").strip()
    if not raw:
        return "Earlier"
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        d = dt.date()
    except Exception:
        try:
            d = datetime.strptime(raw[:10], "%Y-%m-%d").date()
        except Exception:
            return "Earlier"
    today = datetime.now().date()
    if d == today:
        return "Today"
    if d == today - timedelta(days=1):
        return "Yesterday"
    return "Earlier"


# ==============================================================================
# 1. HOME PAGE (Meeting-First Executive Hub + Voice Dictation Companion)
# ==============================================================================
class HomePage(QWidget):
    """Meeting-first VOX Home workspace interconnecting Calendar, Summaries, Transcripts & Voice Dictation."""

    navigate_requested = pyqtSignal(str)
    status_toast = pyqtSignal(str, str)
    open_meeting_requested = pyqtSignal(int)
    open_meeting_section_requested = pyqtSignal(int, str)
    open_overall_requested = pyqtSignal(str)
    prepare_meeting_requested = pyqtSignal(object)

    def __init__(self, controller: AppController, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.controller = controller
        self._theme = getattr(controller, "theme", "light")
        self._theme_applied_once: bool = False
        self._dirty: bool = False
        self._kpi_cards: List[QFrame] = []
        self._next_meeting: Optional[Any] = None
        self._next_meeting_rec_id: Optional[int] = None
        self._last_feed_sig: Optional[Any] = None
        self._last_recent_meetings_sig: Optional[Any] = None
        self._last_schedule_sig: Optional[Any] = None
        self._feed_render_limit: int = 30
        self._active_home_tab: str = "meetings"  # meetings | dictation
        self._feed_search_timer = QTimer(self)
        self._feed_search_timer.setSingleShot(True)
        self._feed_search_timer.setInterval(200)
        self._feed_search_timer.timeout.connect(self.refresh_feed)
        self._build_ui()
        self.apply_theme(self._theme)

        self.controller.history_updated.connect(self._on_background_refresh_signal)
        self.controller.dictation_completed.connect(lambda *_: self._on_background_refresh_signal())
        if hasattr(self.controller, "calendar_upcoming_changed"):
            self.controller.calendar_upcoming_changed.connect(lambda *_: self._on_calendar_changed())
        if hasattr(self.controller, "timezone_changed"):
            self.controller.timezone_changed.connect(lambda *_: self._on_timezone_changed())
        if hasattr(self.controller, "meeting_saved_and_transcribed"):
            self.controller.meeting_saved_and_transcribed.connect(lambda *_: self._on_background_refresh_signal())
        if hasattr(self.controller, "meeting_saved"):
            self.controller.meeting_saved.connect(lambda *_: self._on_background_refresh_signal())

        self.refresh_all()

    def _on_calendar_changed(self) -> None:
        if self.isVisible():
            self._refresh_kpis()
            self._refresh_upcoming()
        else:
            self._dirty = True

    def _on_timezone_changed(self) -> None:
        self._last_schedule_sig = None
        if self.isVisible():
            self._refresh_upcoming()
            self._refresh_recent_meetings()
        else:
            self._dirty = True

    def _on_background_refresh_signal(self) -> None:
        if self.isVisible():
            self.refresh_all()
        else:
            self._dirty = True

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        if getattr(self, "_dirty", False):
            self._dirty = False
            self.refresh_all()

    def closeEvent(self, event: Any) -> None:
        if hasattr(self, "_feed_search_timer") and self._feed_search_timer.isActive():
            self._feed_search_timer.stop()
        super().closeEvent(event)

    def _greeting_title(self) -> str:
        hr = datetime.now().hour
        salute = "Good morning" if hr < 12 else ("Good afternoon" if hr < 17 else "Good evening")
        first = ""
        try:
            if hasattr(self.controller, "get_account_status"):
                acc = self.controller.get_account_status() or {}
                raw_name = str(acc.get("name") or "").strip()
                if raw_name:
                    first = raw_name.split()[0]
        except Exception:
            first = ""
        return f"{salute}, {first}" if first else f"{salute} — VOX Workspace"

    def _build_ui(self) -> None:
        self.setObjectName("homePageRoot")
        root = QVBoxLayout(self)
        root.setContentsMargins(28, 20, 28, 18)
        root.setSpacing(14)

        # ---- Top Header: Calm Greeting + Info Badge + Meeting-First Quick Actions ----
        hdr = QHBoxLayout()
        hdr.setSpacing(10)
        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        self.lbl_hero = QLabel(self._greeting_title())
        self.lbl_hero.setFont(get_ui_font(24, 500))
        title_row.addWidget(self.lbl_hero)

        self.btn_home_info = VoxInfoTooltipButton(
            "Your local-first Meeting Intelligence & Voice Workspace — jump straight into upcoming calls, "
            "AI summaries, transcripts, open action items, or universal voice dictation.",
            theme=self._theme,
            accessible_name="About VOX Home",
        )
        title_row.addWidget(self.btn_home_info, 0, Qt.AlignmentFlag.AlignVCenter)
        title_row.addStretch(1)

        self.lbl_hero_sub = QLabel("Meeting intelligence, calendar schedules, and voice dictation — 100% local.")
        self.lbl_hero_sub.setObjectName("hubMuted")
        self.lbl_hero_sub.setVisible(False)
        hdr.addLayout(title_row, 1)

        self.btn_quick_scratch = QPushButton(" Scratchpad")
        self.btn_quick_scratch.setObjectName("hubSecondaryBtn")
        self.btn_quick_scratch.setIconSize(QSize(14, 14))
        self.btn_quick_scratch.setFixedHeight(34)
        self.btn_quick_scratch.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_quick_scratch.clicked.connect(
            lambda: self.controller.open_scratchpad_requested.emit()
            if hasattr(self.controller, "open_scratchpad_requested")
            else self.navigate_requested.emit("scratchpad")
        )
        hdr.addWidget(self.btn_quick_scratch)

        self.btn_quick_dictate = QPushButton(" Dictate")
        self.btn_quick_dictate.setObjectName("hubSecondaryBtn")
        self.btn_quick_dictate.setIconSize(QSize(14, 14))
        self.btn_quick_dictate.setFixedHeight(34)
        self.btn_quick_dictate.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_quick_dictate.clicked.connect(self.controller.toggle_dictation)
        hdr.addWidget(self.btn_quick_dictate)

        self.btn_quick_notetaker = QPushButton(" Open Notetaker")
        self.btn_quick_notetaker.setObjectName("primaryBtn")
        self.btn_quick_notetaker.setIconSize(QSize(14, 14))
        self.btn_quick_notetaker.setFixedHeight(34)
        self.btn_quick_notetaker.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_quick_notetaker.clicked.connect(lambda: self.navigate_requested.emit("notetaker"))
        hdr.addWidget(self.btn_quick_notetaker)
        root.addLayout(hdr)

        # ---- Clickable KPI Row: Core Feature 2 Primary + Core Feature 1 Companion ----
        kpi_row = QHBoxLayout()
        kpi_row.setSpacing(12)
        self._kpi_today_val, self._kpi_today_sub, c1 = self._make_kpi_card(
            "TODAY'S MEETINGS", "0", "Open schedule", on_click=lambda: self.navigate_requested.emit("calendar")
        )
        self._kpi_recorded_val, self._kpi_recorded_sub, c2 = self._make_kpi_card(
            "RECORDED MEETINGS", "0", "Summaries & transcripts", on_click=lambda: self.navigate_requested.emit("notetaker")
        )
        self._kpi_actions_val, self._kpi_actions_sub, c3 = self._make_kpi_card(
            "OPEN ACTION ITEMS", "0", "Across all meetings", on_click=lambda: self.open_overall_requested.emit("actions")
        )
        self._kpi_words_val, self._kpi_words_sub, c4 = self._make_kpi_card(
            "VOICE DICTATION", "0", "0 WPM · 0d streak", on_click=lambda: self._switch_home_tab("dictation")
        )
        for card in (c1, c2, c3, c4):
            self._kpi_cards.append(card)
            kpi_row.addWidget(card, 1)
        root.addLayout(kpi_row)

        # Compatibility KPI labels kept in sync silently for any legacy tests/callers
        self._kpi_wpm_val = QLabel("0 WPM")
        self._kpi_wpm_sub = QLabel("")
        self._kpi_streak_val = QLabel("0 days")
        self._kpi_streak_sub = QLabel("")
        self._kpi_saved_val = QLabel("0 min")
        self._kpi_saved_sub = QLabel("")
        for _w in (self._kpi_wpm_val, self._kpi_wpm_sub, self._kpi_streak_val, self._kpi_streak_sub, self._kpi_saved_val, self._kpi_saved_sub):
            _w.setVisible(False)

        # ---- Next / Live Meeting Hero Card (Interconnected with Calendar & Notetaker) ----
        self.upcoming_card = QFrame()
        self.upcoming_card.setObjectName("hubSpotlightCard")
        u_outer = QVBoxLayout(self.upcoming_card)
        u_outer.setContentsMargins(16, 12, 16, 12)
        u_outer.setSpacing(6)

        u_top = QHBoxLayout()
        u_top.setSpacing(8)
        self.lbl_spotlight_badge = QLabel("NOTETAKER READY")
        self.lbl_spotlight_badge.setObjectName("hubSpotlightBadge")
        u_top.addWidget(self.lbl_spotlight_badge)

        self.lbl_spotlight_platform = QLabel("")
        self.lbl_spotlight_platform.setObjectName("hubPlatformPill")
        self.lbl_spotlight_platform.setVisible(False)
        u_top.addWidget(self.lbl_spotlight_platform)
        u_top.addStretch(1)

        self.btn_spotlight_join = QPushButton("Join Meeting")
        self.btn_spotlight_join.setObjectName("hubFathomBtn")
        self.btn_spotlight_join.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_spotlight_join.setVisible(False)
        self.btn_spotlight_join.clicked.connect(self._on_spotlight_join_clicked)
        u_top.addWidget(self.btn_spotlight_join)

        self.btn_spotlight_brief = QPushButton("AI Brief")
        self.btn_spotlight_brief.setObjectName("hubSecondaryBtn")
        self.btn_spotlight_brief.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_spotlight_brief.setVisible(False)
        self.btn_spotlight_brief.clicked.connect(self._open_spotlight_brief)
        u_top.addWidget(self.btn_spotlight_brief)

        self.btn_spotlight_record = QPushButton("Record Notetaker")
        self.btn_spotlight_record.setObjectName("dawnBtn")
        self.btn_spotlight_record.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_spotlight_record.setVisible(False)
        self.btn_spotlight_record.clicked.connect(self._on_spotlight_record_clicked)
        u_top.addWidget(self.btn_spotlight_record)

        self.btn_spotlight_summary = QPushButton("Open Summary")
        self.btn_spotlight_summary.setObjectName("dawnBtn")
        self.btn_spotlight_summary.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_spotlight_summary.setVisible(False)
        self.btn_spotlight_summary.clicked.connect(self._on_spotlight_summary_clicked)
        u_top.addWidget(self.btn_spotlight_summary)

        self.btn_open_calendar = QPushButton("Calendar")
        self.btn_open_calendar.setObjectName("hubSecondaryBtn")
        self.btn_open_calendar.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_open_calendar.clicked.connect(lambda: self.navigate_requested.emit("calendar"))
        u_top.addWidget(self.btn_open_calendar)

        self.btn_open_nt = QPushButton("All Meetings")
        self.btn_open_nt.setObjectName("hubSecondaryBtn")
        self.btn_open_nt.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_open_nt.clicked.connect(lambda: self.navigate_requested.emit("notetaker"))
        u_top.addWidget(self.btn_open_nt)
        u_outer.addLayout(u_top)

        self.lbl_upcoming = QLabel("Notetaker ready — detects Teams, Zoom & Meet automatically or start anytime.")
        self.lbl_upcoming.setFont(get_ui_font(13.5, 500))
        self.lbl_upcoming.setWordWrap(True)
        u_outer.addWidget(self.lbl_upcoming)
        root.addWidget(self.upcoming_card)

        # ---- Segmented Switcher: Meetings & Schedule (Primary) | Voice Dictations ----
        tab_row = QHBoxLayout()
        tab_row.setSpacing(10)
        self.home_mode_seg = VoxSegmentedControl(
            [("meetings", "Meetings && Schedule"), ("dictation", "Voice Dictations")],
            parent=self,
            theme=self._theme,
        )
        self.home_mode_seg.selection_changed.connect(self._switch_home_tab)
        tab_row.addWidget(self.home_mode_seg)
        tab_row.addStretch(1)

        self.txt_feed_search = QLineEdit()
        self.txt_feed_search.setObjectName("hubSearchInput")
        self.txt_feed_search.setPlaceholderText("Search dictations...")
        self.txt_feed_search.setClearButtonEnabled(True)
        self.txt_feed_search.setFixedHeight(32)
        self.txt_feed_search.setFixedWidth(250)
        self._feed_search_action = self.txt_feed_search.addAction(
            get_icon("search", "#64748B", 13), QLineEdit.ActionPosition.LeadingPosition
        )
        self.txt_feed_search.textChanged.connect(self._schedule_feed_search)
        self.txt_feed_search.setVisible(False)
        tab_row.addWidget(self.txt_feed_search)
        root.addLayout(tab_row)

        # ---- Main Content Stack (0 = Meetings & Schedule, 1 = Voice Dictations) ----
        self.home_stack = QStackedWidget()

        # Page 0: Meetings & Schedule Hub (Scrollable so both Schedule & Recent Notes breathe cleanly)
        meetings_scroll = QScrollArea()
        meetings_scroll.setWidgetResizable(True)
        meetings_scroll.setFrameShape(QFrame.Shape.NoFrame)
        meetings_host = QWidget()
        meetings_host.setObjectName("homeScrollHost")
        m_lay = QVBoxLayout(meetings_host)
        m_lay.setContentsMargins(0, 2, 6, 10)
        m_lay.setSpacing(14)

        # 0A. Upcoming Calendar Schedule Strip (Today & Tomorrow)
        self.schedule_strip_section = QWidget()
        ss_outer = QVBoxLayout(self.schedule_strip_section)
        ss_outer.setContentsMargins(0, 0, 0, 0)
        ss_outer.setSpacing(8)
        ss_hdr = QHBoxLayout()
        lbl_ss_title = QLabel("Upcoming Schedule")
        lbl_ss_title.setFont(get_ui_font(14.5, 600))
        ss_hdr.addWidget(lbl_ss_title)
        ss_hdr.addStretch(1)
        btn_full_cal = QPushButton("Full Calendar →")
        btn_full_cal.setObjectName("hubSecondaryBtn")
        btn_full_cal.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_full_cal.clicked.connect(lambda: self.navigate_requested.emit("calendar"))
        ss_hdr.addWidget(btn_full_cal)
        ss_outer.addLayout(ss_hdr)

        self.schedule_strip_lay = QVBoxLayout()
        self.schedule_strip_lay.setContentsMargins(0, 0, 0, 0)
        self.schedule_strip_lay.setSpacing(6)
        ss_outer.addLayout(self.schedule_strip_lay)
        self.schedule_strip_section.setVisible(False)
        m_lay.addWidget(self.schedule_strip_section)

        # 0B. Recent Recorded Meeting Summaries & Transcripts
        self.recent_meetings_section = QWidget()
        rm_outer = QVBoxLayout(self.recent_meetings_section)
        rm_outer.setContentsMargins(0, 0, 0, 0)
        rm_outer.setSpacing(8)
        rm_hdr = QHBoxLayout()
        rm_hdr.setSpacing(8)
        lbl_rm_title = QLabel("Recent Meeting Summaries & Transcripts")
        lbl_rm_title.setFont(get_ui_font(14.5, 600))
        rm_hdr.addWidget(lbl_rm_title)
        rm_hdr.addStretch(1)
        self.btn_view_all_meetings = QPushButton("View All →")
        self.btn_view_all_meetings.setObjectName("hubSecondaryBtn")
        self.btn_view_all_meetings.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_view_all_meetings.clicked.connect(lambda: self.navigate_requested.emit("notetaker"))
        rm_hdr.addWidget(self.btn_view_all_meetings)
        rm_outer.addLayout(rm_hdr)

        self.recent_meetings_lay = QGridLayout()
        self.recent_meetings_lay.setContentsMargins(0, 0, 0, 0)
        self.recent_meetings_lay.setSpacing(10)
        rm_outer.addLayout(self.recent_meetings_lay)
        self.recent_meetings_section.setVisible(False)
        m_lay.addWidget(self.recent_meetings_section)

        # Empty onboarding card when user has neither calendar events nor recorded meetings yet
        self.home_meetings_empty = QFrame()
        self.home_meetings_empty.setObjectName("hubCard")
        he_lay = QVBoxLayout(self.home_meetings_empty)
        he_lay.setContentsMargins(20, 22, 20, 22)
        he_lay.setSpacing(8)
        he_t = QLabel("Ready for your next meeting")
        he_t.setFont(get_ui_font(15, 600))
        he_lay.addWidget(he_t)
        he_s = QLabel(
            "Connect your Outlook, Google, or Zoom calendar to see your schedule here, or start recording any call "
            "in Notetaker to generate private local summaries, transcripts, and action items."
        )
        he_s.setObjectName("hubMuted")
        he_s.setWordWrap(True)
        he_lay.addWidget(he_s)
        he_btns = QHBoxLayout()
        he_btns.setSpacing(8)
        b_cal = QPushButton("Connect Calendar")
        b_cal.setObjectName("dawnBtn")
        b_cal.setCursor(Qt.CursorShape.PointingHandCursor)
        b_cal.clicked.connect(lambda: self.navigate_requested.emit("calendar"))
        he_btns.addWidget(b_cal)
        b_nt = QPushButton("Open Notetaker")
        b_nt.setObjectName("hubSecondaryBtn")
        b_nt.setCursor(Qt.CursorShape.PointingHandCursor)
        b_nt.clicked.connect(lambda: self.navigate_requested.emit("notetaker"))
        he_btns.addWidget(b_nt)
        he_btns.addStretch(1)
        he_lay.addLayout(he_btns)
        self.home_meetings_empty.setVisible(False)
        m_lay.addWidget(self.home_meetings_empty)

        m_lay.addStretch(1)
        meetings_scroll.setWidget(meetings_host)
        self.home_stack.addWidget(meetings_scroll)

        # Page 1: Scrollable Voice Dictation Feed (Core Feature 1 — fully preserved)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.feed_container = QWidget()
        self.feed_container.setObjectName("homeScrollHost")
        self.feed_layout = QVBoxLayout(self.feed_container)
        self.feed_layout.setContentsMargins(0, 2, 6, 12)
        self.feed_layout.setSpacing(10)
        self.scroll.setWidget(self.feed_container)
        self.home_stack.addWidget(self.scroll)

        root.addWidget(self.home_stack, 1)

    def _switch_home_tab(self, tab_key: str) -> None:
        key = "dictation" if str(tab_key).lower() == "dictation" else "meetings"
        self._active_home_tab = key
        if hasattr(self, "home_mode_seg") and hasattr(self.home_mode_seg, "set_selected"):
            self.home_mode_seg.blockSignals(True)
            self.home_mode_seg.set_selected(key)
            self.home_mode_seg.blockSignals(False)
        if hasattr(self, "home_stack"):
            self.home_stack.setCurrentIndex(1 if key == "dictation" else 0)
        if hasattr(self, "txt_feed_search"):
            self.txt_feed_search.setVisible(key == "dictation")

    def _make_kpi_card(
        self,
        label: str,
        val: str,
        sub: str,
        on_click: Optional[Callable[[], None]] = None,
    ) -> tuple[QLabel, QLabel, QFrame]:
        card = QFrame()
        card.setObjectName("hubCardClickable" if on_click else "hubCard")
        if on_click:
            card.setCursor(Qt.CursorShape.PointingHandCursor)

            def _mouse_press(ev: Any, cb=on_click) -> None:
                if ev.button() == Qt.MouseButton.LeftButton:
                    cb()

            card.mousePressEvent = _mouse_press  # type: ignore[method-assign]
        lay = QVBoxLayout(card)
        lay.setContentsMargins(16, 11, 16, 11)
        lay.setSpacing(3)
        lt = QLabel(label)
        lt.setStyleSheet("font-size: 10px; font-weight: 700; letter-spacing: 0.08em;")
        lt.setObjectName("hubMuted")
        lv = QLabel(val)
        lv.setStyleSheet("font-size: 21px; font-weight: 700;")
        ls = QLabel(sub)
        ls.setObjectName("hubMuted")
        lay.addWidget(lt)
        lay.addWidget(lv)
        lay.addWidget(ls)
        return lv, ls, card

    def refresh_all(self) -> None:
        if hasattr(self, "lbl_hero"):
            self.lbl_hero.setText(self._greeting_title())
        self._refresh_kpis()
        self._refresh_upcoming()
        self._refresh_recent_meetings()
        self.refresh_feed()
        if hasattr(self, "home_meetings_empty"):
            has_any = (not self.schedule_strip_section.isHidden()) or (not self.recent_meetings_section.isHidden())
            self.home_meetings_empty.setVisible(not has_any)

    def _schedule_feed_search(self, _text: str = "") -> None:
        self._feed_search_timer.start()

    def _get_calendar_meetings(self) -> List[Any]:
        for attr in ("calendar_engine", "calendar_manager"):
            mgr = getattr(self.controller, attr, None)
            if mgr is not None and hasattr(mgr, "get_upcoming_meetings"):
                try:
                    res = list(mgr.get_upcoming_meetings() or [])
                    if res:
                        return res
                except Exception:
                    pass
        return []

    def _refresh_kpis(self) -> None:
        # 1. Dictation stats (Core Feature 1 companion)
        stats = self.controller.db.get_dictation_stats()
        words = int(stats.get("total_words", 0))
        avg_wpm = int(round(float(stats.get("avg_wpm", 0.0))))
        streak = int(stats.get("day_streak", 0))
        saved_min = float(stats.get("minutes_saved", 0.0))

        self._kpi_words_val.setText(f"{words:,}")
        self._kpi_words_sub.setText(f"{avg_wpm} WPM · {streak}d streak" if avg_wpm > 0 else "Hold hotkey to speak")
        self._kpi_wpm_val.setText(f"{avg_wpm} WPM" if avg_wpm > 0 else "0 WPM")
        self._kpi_streak_val.setText(f"{streak} day" + ("" if streak == 1 else "s"))
        self._kpi_saved_val.setText(f"{int(round(saved_min))} min" if saved_min < 120 else f"{saved_min / 60.0:.1f} hr")

        # 2. Today's Calendar Schedule KPI (Core Feature 2)
        cal_mtgs = [m for m in self._get_calendar_meetings() if not getattr(m, "is_cancelled", False)]
        today_cal = [m for m in cal_mtgs if getattr(m, "is_today", False)]
        self._kpi_today_val.setText(str(len(today_cal)))
        if today_cal:
            live_cnt = sum(1 for m in today_cal if getattr(m, "is_happening_now", False))
            rem = [m for m in today_cal if not getattr(m, "is_past", False) and not getattr(m, "is_all_day", False)]
            if live_cnt:
                self._kpi_today_sub.setText(f"{live_cnt} happening now")
            elif rem:
                st = rem[0].local_start_time.strftime("%I:%M %p").lstrip("0")
                self._kpi_today_sub.setText(f"Next at {st} · {len(rem)} left")
            else:
                self._kpi_today_sub.setText("All meetings ended today")
        else:
            self._kpi_today_sub.setText("Clear calendar today")

        # 3. Recorded Meetings & Open Action Items KPIs (Core Feature 2)
        db = getattr(self.controller, "db", None)
        rec_count = 0
        open_actions = 0
        if db is not None and hasattr(db, "list_meetings"):
            try:
                all_rec = list(db.list_meetings(limit=500) or [])
                rec_count = len(all_rec)
                if hasattr(db, "list_action_items"):
                    acts = db.list_action_items() or []
                    open_actions = sum(
                        1 for a in acts if str(a.get("status") or "").strip().lower() not in ("completed", "done", "closed")
                    )
            except Exception:
                pass
        self._kpi_recorded_val.setText(str(rec_count))
        self._kpi_recorded_sub.setText("Summaries & transcripts" if rec_count else "Record your first call")
        self._kpi_actions_val.setText(str(open_actions))
        self._kpi_actions_sub.setText("Pending follow-ups" if open_actions else "All caught up")

    def _refresh_upcoming(self, meetings: Optional[List[Any]] = None) -> None:
        if getattr(self.controller, "_shutting_down", False):
            return
        if meetings is None:
            meetings = self._get_calendar_meetings()

        from voxlocal.core.timezone_service import (
            get_display_timezone_id,
            get_tz_short_label,
            now_in_display_tz,
        )

        now_local = now_in_display_tz()
        active_tz_id = get_display_timezone_id()
        tz_badge = get_tz_short_label(active_tz_id, ref_dt=now_local) if active_tz_id != "local" else ""
        db = getattr(self.controller, "db", None)
        linked_map: Dict[str, Dict[str, Any]] = {}
        try:
            from voxlocal.calendar.meeting_linker import match_calendar_events_to_recordings

            linked_map = match_calendar_events_to_recordings(list(meetings or []), db)
        except Exception:
            linked_map = {}

        chosen = None
        for m in meetings or []:
            if getattr(m, "is_cancelled", False) or getattr(m, "is_all_day", False):
                continue
            try:
                end_dt = getattr(m, "local_end_time", None) or getattr(m, "end_time", None)
                if end_dt is not None:
                    if end_dt.tzinfo is None:
                        end_dt = end_dt.replace(tzinfo=now_local.tzinfo)
                    if end_dt >= now_local:
                        chosen = m
                        break
            except Exception:
                pass

        self._next_meeting = chosen
        rec_info = linked_map.get(getattr(chosen, "id", "")) if chosen is not None else None
        self._next_meeting_rec_id = int(rec_info["meeting_id"]) if rec_info and rec_info.get("meeting_id") else None

        if chosen is None:
            self.lbl_spotlight_badge.setText("NOTETAKER READY")
            self.lbl_spotlight_platform.setVisible(False)
            self.btn_spotlight_join.setVisible(False)
            self.btn_spotlight_brief.setVisible(False)
            self.btn_spotlight_record.setVisible(False)
            self.btn_spotlight_summary.setVisible(False)
            self.lbl_upcoming.setText("Notetaker ready — auto-detects Teams, Zoom & Meet calls or start anytime.")
        else:
            title = str(getattr(chosen, "title", "") or "Upcoming Meeting")
            join_url = str(getattr(chosen, "join_url", "") or "").strip()
            plat = str(getattr(chosen, "meeting_platform_label", "") or getattr(chosen, "platform", "") or "").strip()
            org = str(getattr(chosen, "organizer_name", "") or getattr(chosen, "organizer", "") or "").strip()
            atts = list(getattr(chosen, "attendees", []) or [])

            badge_txt = "NEXT MEETING"
            time_str = ""
            try:
                st = getattr(chosen, "local_start_time", None) or getattr(chosen, "start_time", None)
                et = getattr(chosen, "local_end_time", None) or getattr(chosen, "end_time", None)
                if st is not None:
                    if st.tzinfo is None:
                        st = st.replace(tzinfo=now_local.tzinfo)
                    if et is not None and et.tzinfo is None:
                        et = et.replace(tzinfo=now_local.tzinfo)
                    if et is not None and st <= now_local <= et:
                        badge_txt = "● LIVE NOW"
                    elif getattr(chosen, "is_today", False):
                        badge_txt = f"TODAY · {st.strftime('%I:%M %p').lstrip('0')}"
                    elif getattr(chosen, "is_tomorrow", False):
                        badge_txt = f"TOMORROW · {st.strftime('%I:%M %p').lstrip('0')}"
                    else:
                        badge_txt = st.strftime("%a, %b %d").upper()
                    end_part = f" – {et.strftime('%I:%M %p').lstrip('0')}" if et is not None else ""
                    tz_suffix = f" {tz_badge}" if tz_badge else ""
                    time_str = f"{st.strftime('%I:%M %p').lstrip('0')}{end_part}{tz_suffix}"
            except Exception:
                pass

            self.lbl_spotlight_badge.setText(badge_txt)
            if plat and plat.lower() not in {"generic", "calendar event"}:
                self.lbl_spotlight_platform.setText(plat)
                self.lbl_spotlight_platform.setVisible(True)
            else:
                self.lbl_spotlight_platform.setVisible(False)

            self.btn_spotlight_join.setVisible(bool(join_url))
            self.btn_spotlight_brief.setVisible(True)
            self.btn_spotlight_record.setVisible(True)
            self.btn_spotlight_summary.setVisible(bool(self._next_meeting_rec_id))

            details: List[str] = [title]
            if time_str:
                details.append(time_str)
            if org:
                details.append(f"Host: {org}")
            if atts:
                details.append(f"{len(atts)} attendee{'s' if len(atts) != 1 else ''}")
            self.lbl_upcoming.setText(" · ".join(details))

        # Populate Upcoming Schedule Mini-Agenda (next 4 events today/tomorrow/upcoming)
        self._render_schedule_strip(list(meetings or []), linked_map)

    def _render_schedule_strip(
        self,
        meetings: List[Any],
        linked_map: Dict[str, Dict[str, Any]],
    ) -> None:
        if not hasattr(self, "schedule_strip_lay"):
            return
        from voxlocal.core.timezone_service import get_display_timezone_id, now_in_display_tz

        now_local = now_in_display_tz()
        upcoming_items = []
        for m in meetings:
            if getattr(m, "is_cancelled", False):
                continue
            try:
                et = getattr(m, "local_end_time", None) or getattr(m, "end_time", None)
                if et is not None and et.tzinfo is None:
                    et = et.replace(tzinfo=now_local.tzinfo)
                if getattr(m, "is_today", False) or (et is not None and et >= now_local):
                    upcoming_items.append(m)
            except Exception:
                pass
        upcoming_items = upcoming_items[:4]
        sig = (
            self._theme,
            get_display_timezone_id(),
            tuple((getattr(m, "id", ""), getattr(m, "title", ""), bool(linked_map.get(getattr(m, "id", "")))) for m in upcoming_items),
        )
        if self._last_schedule_sig == sig and self.schedule_strip_lay.count() > 0:
            self.schedule_strip_section.setVisible(bool(upcoming_items))
            return
        self._last_schedule_sig = sig
        self._clear_layout_widgets(self.schedule_strip_lay)

        if not upcoming_items:
            self.schedule_strip_section.setVisible(False)
            return

        t = get_theme_tokens(self._theme)
        from voxlocal.ui.calendar_views import platform_palette

        for m in upcoming_items:
            mid_info = linked_map.get(getattr(m, "id", ""))
            rec_id = int(mid_info["meeting_id"]) if mid_info and mid_info.get("meeting_id") else None
            plat_label, acc, soft_bg, fg = platform_palette(str(getattr(m, "platform", "generic")), self._theme)
            is_past = bool(getattr(m, "is_past", False)) and not bool(getattr(m, "is_happening_now", False))

            row_card = QFrame()
            row_card.setObjectName("hubCard")
            rl = QHBoxLayout(row_card)
            rl.setContentsMargins(12, 8, 12, 8)
            rl.setSpacing(10)

            bar = QFrame()
            bar.setFixedSize(4, 28)
            bar.setStyleSheet(f"background: {t['border'] if is_past else acc}; border-radius: 2px; border: none;")
            rl.addWidget(bar)

            # Time column
            day_tag = "Today" if getattr(m, "is_today", False) else ("Tomorrow" if getattr(m, "is_tomorrow", False) else m.local_start_time.strftime("%a %b %d"))
            t_str = "All day" if getattr(m, "is_all_day", False) else m.local_start_time.strftime("%I:%M %p").lstrip("0")
            lbl_tm = QLabel(f"{day_tag}\n{t_str}")
            lbl_tm.setFixedWidth(92)
            lbl_tm.setStyleSheet(f"color: {t['text_muted'] if is_past else t['text_secondary']}; font-size: 11px; font-weight: 600;")
            rl.addWidget(lbl_tm)

            lbl_tit = QLabel(str(getattr(m, "title", "Untitled Meeting")))
            lbl_tit.setFont(get_ui_font(13, 600))
            if is_past:
                lbl_tit.setStyleSheet(f"color: {t['text_muted']};")
            rl.addWidget(lbl_tit, 1)

            if plat_label != "Calendar Event":
                p_chip = QLabel(plat_label)
                p_chip.setStyleSheet(
                    f"background: {soft_bg}; color: {fg}; border-radius: 6px; padding: 2px 8px; font-size: 10.5px; font-weight: 700;"
                )
                rl.addWidget(p_chip)

            if rec_id:
                btn_sum = QPushButton("Summary →")
                btn_sum.setObjectName("dawnBtn")
                btn_sum.setCursor(Qt.CursorShape.PointingHandCursor)
                btn_sum.clicked.connect(lambda _=False, rid=rec_id: self.open_meeting_section_requested.emit(rid, "summary"))
                rl.addWidget(btn_sum)
            elif getattr(m, "join_url", None) and not is_past:
                btn_j = QPushButton("Join")
                btn_j.setObjectName("hubFathomBtn")
                btn_j.setCursor(Qt.CursorShape.PointingHandCursor)
                btn_j.clicked.connect(lambda _=False, mt=m: self._join_any_meeting(mt))
                rl.addWidget(btn_j)
            else:
                btn_cal = QPushButton("Calendar")
                btn_cal.setObjectName("hubSecondaryBtn")
                btn_cal.setCursor(Qt.CursorShape.PointingHandCursor)
                btn_cal.clicked.connect(lambda: self.navigate_requested.emit("calendar"))
                rl.addWidget(btn_cal)

            self.schedule_strip_lay.addWidget(row_card)
        self.schedule_strip_section.setVisible(True)

    def _join_any_meeting(self, m: Any) -> None:
        if hasattr(self.controller, "start_meeting_from_calendar"):
            ok, msg = self.controller.start_meeting_from_calendar(m)
            self.status_toast.emit("Joining Meeting" if ok else "Meeting Notice", msg or "Opening meeting...")
            return
        join_url = str(getattr(m, "join_url", "") or "").strip()
        if join_url:
            QDesktopServices.openUrl(QUrl(join_url))

    def _on_spotlight_join_clicked(self) -> None:
        if self._next_meeting is not None:
            self._join_any_meeting(self._next_meeting)

    def _on_spotlight_summary_clicked(self) -> None:
        if self._next_meeting_rec_id:
            self.open_meeting_section_requested.emit(int(self._next_meeting_rec_id), "summary")

    def _open_spotlight_brief(self) -> None:
        db = getattr(self.controller, "db", None)
        if db is None:
            return
        topic = str(getattr(self._next_meeting, "title", "") or "")
        engine = getattr(self.controller, "intelligence", None) or MeetingIntelligenceEngine(db)
        dlg = VoxPreMeetingBriefingDialog(db, engine, theme=self._theme, initial_topic=topic, parent=self)
        dlg.exec()

    def _on_spotlight_record_clicked(self) -> None:
        m = self._next_meeting
        if m is None:
            return
        self.prepare_meeting_requested.emit(m)

    def _clear_layout_widgets(self, lay: Any) -> None:
        while lay.count():
            it = lay.takeAt(0)
            w = it.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()
            elif it.layout() is not None:
                self._clear_layout_widgets(it.layout())

    def _clean_meeting_snippet(self, summary_raw: str) -> str:
        lines = []
        for raw_ln in str(summary_raw or "").splitlines():
            ln = raw_ln.strip()
            if not ln or set(ln) <= {"=", "-", "*"}:
                continue
            if ln.startswith("#"):
                ln = ln.lstrip("# ").strip()
                if ln.lower() in {"executive summary", "summary", "meeting summary", "brief summary"}:
                    continue
            if ln:
                lines.append(ln)
            if len(" ".join(lines)) >= 120:
                break
        txt = " ".join(lines).strip()
        if not txt:
            return "Open to review transcript, decisions & follow-ups."
        return txt[:120] + ("..." if len(txt) > 120 else "")

    def _refresh_recent_meetings(self) -> None:
        if not hasattr(self, "recent_meetings_lay"):
            return
        if getattr(self.controller, "_shutting_down", False):
            return
        db = getattr(self.controller, "db", None)
        db_path = getattr(db, "db_path", None) if db is not None else None
        if db is None or not hasattr(db, "list_meetings") or (
            db_path and ":memory:" not in str(db_path).lower() and not Path(str(db_path)).exists()
        ):
            self.recent_meetings_section.setVisible(False)
            return

        try:
            meetings = list(db.list_meetings(limit=4) or [])
        except Exception:
            meetings = []

        if not meetings:
            empty_sig = (self._theme, ())
            if self._last_recent_meetings_sig == empty_sig:
                self.recent_meetings_section.setVisible(False)
                return
            self._last_recent_meetings_sig = empty_sig
            self._clear_layout_widgets(self.recent_meetings_lay)
            self.recent_meetings_section.setVisible(False)
            return

        meeting_rows: List[tuple] = []
        for m in meetings[:4]:
            mid = int(m["id"])
            open_actions = 0
            decisions_cnt = 0
            if hasattr(db, "list_action_items"):
                try:
                    actions = db.list_action_items(meeting_id=mid) or []
                    open_actions = sum(1 for a in actions if str(a.get("status") or "").lower() not in ("completed", "done"))
                except Exception:
                    open_actions = 0
            if hasattr(db, "list_decisions"):
                try:
                    decisions_cnt = len(db.list_decisions(meeting_id=mid) or [])
                except Exception:
                    decisions_cnt = 0
            meeting_rows.append((m, open_actions, decisions_cnt))

        sig = (
            self._theme,
            tuple(
                (
                    int(m["id"]),
                    str(m.get("title") or ""),
                    str(m.get("status") or ""),
                    str(m.get("brief_summary") or m.get("summary") or "")[:120],
                    oa,
                    dc,
                )
                for m, oa, dc in meeting_rows
            ),
        )
        if self._last_recent_meetings_sig == sig and self.recent_meetings_lay.count() > 0:
            self.recent_meetings_section.setVisible(True)
            return
        self._last_recent_meetings_sig = sig
        self._clear_layout_widgets(self.recent_meetings_lay)

        t = get_theme_tokens(self._theme)
        for idx, (m, open_actions, decisions_cnt) in enumerate(meeting_rows):
            mid = int(m["id"])
            title = str(m.get("title") or "Untitled Meeting").strip()
            status = str(m.get("status") or "completed").lower()
            platform = str(m.get("source_platform") or m.get("platform") or "Local").strip()
            created_str = str(m.get("created_at") or m.get("started_at") or "")[:10]
            dur_sec = float(m.get("duration_sec") or 0.0)
            dur_lbl = f"{max(1, int(round(dur_sec / 60.0)))}m" if dur_sec >= 30 else ""
            snippet = self._clean_meeting_snippet(str(m.get("brief_summary") or m.get("summary") or ""))

            card = QFrame()
            card.setObjectName("hubMeetingCard")
            clay = QVBoxLayout(card)
            clay.setContentsMargins(14, 12, 14, 12)
            clay.setSpacing(6)

            top = QHBoxLayout()
            top.setSpacing(6)
            lbl_t = QLabel(title if len(title) <= 38 else (title[:35] + "..."))
            lbl_t.setToolTip(title)
            lbl_t.setStyleSheet("font-size: 13.5px; font-weight: 700;")
            top.addWidget(lbl_t, 1)

            if status == "interrupted":
                badge = QLabel("Interrupted")
                badge.setStyleSheet(
                    f"background: {t['status_warning_bg']}; color: {t['status_warning_text']}; "
                    f"border: 1px solid {t['status_warning']}; border-radius: 6px; padding: 1px 7px; "
                    "font-size: 10px; font-weight: 700;"
                )
            else:
                badge = QLabel(platform)
                badge.setStyleSheet(
                    f"background: {t['chip_bg']}; color: {t['text_secondary']}; border: 1px solid {t['chip_border']}; "
                    "border-radius: 6px; padding: 1px 7px; font-size: 10px; font-weight: 600;"
                )
            top.addWidget(badge)
            clay.addLayout(top)

            meta_bits = [b for b in (created_str, dur_lbl, f"{decisions_cnt} decision{'s' if decisions_cnt != 1 else ''}" if decisions_cnt else "") if b]
            if meta_bits:
                lbl_m = QLabel(" · ".join(meta_bits))
                lbl_m.setObjectName("hubMuted")
                clay.addWidget(lbl_m)

            lbl_snip = QLabel(snippet)
            lbl_snip.setObjectName("hubMuted")
            lbl_snip.setWordWrap(True)
            clay.addWidget(lbl_snip, 1)

            ftr = QHBoxLayout()
            ftr.setSpacing(6)
            act_txt = f"{open_actions} open action{'s' if open_actions != 1 else ''}" if open_actions else "No pending actions"
            lbl_act = QLabel(act_txt)
            lbl_act.setStyleSheet(
                f"color: {t['accent_fathom'] if open_actions else t['text_muted']}; font-size: 11px; font-weight: 600;"
            )
            ftr.addWidget(lbl_act, 1)

            btn_tr = QPushButton("Transcript")
            btn_tr.setObjectName("hubRowActionBtn")
            btn_tr.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_tr.clicked.connect(lambda _=False, target_id=mid: self.open_meeting_section_requested.emit(target_id, "transcript"))
            ftr.addWidget(btn_tr)

            btn_ask = QPushButton("Ask VOX")
            btn_ask.setObjectName("hubRowActionBtn")
            btn_ask.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_ask.clicked.connect(lambda _=False, target_id=mid: self.open_meeting_section_requested.emit(target_id, "ask_vox"))
            ftr.addWidget(btn_ask)

            btn_open = QPushButton("Open Notes →")
            btn_open.setObjectName("hubSecondaryBtn")
            btn_open.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_open.clicked.connect(lambda _=False, target_id=mid: self.open_meeting_requested.emit(target_id))
            ftr.addWidget(btn_open)
            clay.addLayout(ftr)

            self.recent_meetings_lay.addWidget(card, idx // 2, idx % 2)
            self.recent_meetings_lay.setColumnStretch(idx % 2, 1)

        self.recent_meetings_section.setVisible(True)

    def refresh_feed(self, force: bool = False) -> None:
        if getattr(self.controller, "_shutting_down", False):
            return
        db = getattr(self.controller, "db", None)
        db_path = getattr(db, "db_path", None) if db is not None else None
        if db is None or (db_path and ":memory:" not in str(db_path).lower() and not Path(str(db_path)).exists()):
            return
        q = self.txt_feed_search.text().strip()
        rows = self.controller.db.list_dictation_history(search_query=q, limit=120)
        limit_now = len(rows) if q else max(30, int(getattr(self, "_feed_render_limit", 30) or 30))
        sig = (
            self._theme,
            q,
            min(len(rows), limit_now),
            tuple(
                (
                    int(r["id"]),
                    str(r.get("edited_text") or ""),
                    str(r.get("final_text") or ""),
                    str(r.get("raw_text") or ""),
                    bool(r.get("undone")),
                    str(r.get("created_at") or ""),
                )
                for r in rows
            ),
        )
        if not force and self._last_feed_sig == sig and self.feed_layout.count() > 0:
            return
        self._last_feed_sig = sig

        while self.feed_layout.count():
            it = self.feed_layout.takeAt(0)
            w = it.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()
        if not rows:
            empty = QFrame()
            empty.setObjectName("hubCard")
            el = QVBoxLayout(empty)
            el.setContentsMargins(24, 28, 24, 28)
            el.setSpacing(6)
            t = QLabel("No dictations yet")
            t.setStyleSheet("font-size: 15px; font-weight: 700;")
            s = QLabel(
                f"Hold or tap {str(getattr(self.controller.config, 'ptt_hotkey', 'ctrl+win')).upper()} "
                "anywhere on your PC to speak your first note."
            )
            s.setObjectName("hubMuted")
            el.addWidget(t)
            el.addWidget(s)
            self.feed_layout.addWidget(empty)
            self.feed_layout.addStretch(1)
            return

        current_bucket = None
        visible_rows = rows[:limit_now]
        for row in visible_rows:
            bucket = _safe_date_bucket(str(row.get("created_at") or ""))
            if bucket != current_bucket:
                current_bucket = bucket
                hdr = QLabel(bucket)
                hdr.setStyleSheet("font-size: 11px; font-weight: 700; letter-spacing: 0.08em; padding-top: 6px;")
                hdr.setObjectName("hubMuted")
                self.feed_layout.addWidget(hdr)
            self.feed_layout.addWidget(self._build_feed_card(row))
        if len(rows) > len(visible_rows):
            remaining = len(rows) - len(visible_rows)
            btn_more = QPushButton(f"Show more dictations ({remaining} more)")
            btn_more.setObjectName("hubSecondaryBtn")
            btn_more.setCursor(Qt.CursorShape.PointingHandCursor)

            def _load_more() -> None:
                self._feed_render_limit = int(getattr(self, "_feed_render_limit", 30) or 30) + 30
                self.refresh_feed(force=True)

            btn_more.clicked.connect(_load_more)
            self.feed_layout.addWidget(btn_more)
        self.feed_layout.addStretch(1)

    def _build_feed_card(self, row: Dict[str, Any]) -> QFrame:
        t = get_theme_tokens(self._theme)
        entry_id = int(row["id"])
        final_text = str(row.get("edited_text") or row.get("final_text") or row.get("raw_text") or "").strip()
        app_cat = str(row.get("app_category") or "other").capitalize()
        proc = str(row.get("target_process") or row.get("target_window") or "").strip()
        wpm = int(round(float(row.get("wpm") or 0.0)))
        created = str(row.get("created_at") or "")[11:16] or "Recent"
        undone = bool(row.get("undone"))

        card = QFrame()
        card.setObjectName("hubCard")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(16, 12, 16, 12)
        lay.setSpacing(8)

        top = QHBoxLayout()
        top.setSpacing(8)
        meta_txt = f"{created}"
        if proc:
            meta_txt += f" · {proc[:28]}"
        lbl_meta = QLabel(meta_txt)
        lbl_meta.setObjectName("hubMuted")
        top.addWidget(lbl_meta)

        chip = QLabel(app_cat)
        chip.setStyleSheet(
            f"background: {t['chip_bg']}; color: {t['text_secondary']}; border: 1px solid {t['chip_border']}; "
            "border-radius: 6px; padding: 1px 8px; font-size: 10.5px; font-weight: 600;"
        )
        top.addWidget(chip)

        if wpm > 0:
            wchip = QLabel(f"{wpm} WPM")
            wchip.setStyleSheet(
                f"background: {t['accent_fathom_tint']}; color: {t['accent_fathom']}; "
                "border-radius: 6px; padding: 1px 8px; font-size: 10.5px; font-weight: 700;"
            )
            top.addWidget(wchip)

        if undone:
            uchip = QLabel("Original")
            uchip.setStyleSheet(
                f"background: {t['accent_lumen']}; color: {t['text']}; border: 1px solid {t['accent_lumen_border']}; "
                "border-radius: 6px; padding: 1px 8px; font-size: 10.5px;"
            )
            top.addWidget(uchip)

        top.addStretch(1)

        btn_copy = QPushButton(" Copy")
        btn_copy.setObjectName("hubRowActionBtn")
        btn_copy.setIcon(get_icon("copy", t["text_secondary"], 12))
        btn_copy.setIconSize(QSize(12, 12))
        btn_copy.setFixedHeight(28)
        btn_copy.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_copy.clicked.connect(lambda _=False, txt=final_text: self._copy_entry(txt))
        top.addWidget(btn_copy)

        btn_edit = QPushButton(" Edit")
        btn_edit.setObjectName("hubRowActionBtn")
        btn_edit.setIcon(get_icon("edit", t["text_secondary"], 12))
        btn_edit.setIconSize(QSize(12, 12))
        btn_edit.setFixedHeight(28)
        btn_edit.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_edit.clicked.connect(lambda _=False, eid=entry_id, txt=final_text: self._edit_entry(eid, txt))
        top.addWidget(btn_edit)

        btn_ai = QPushButton(" AI Polish")
        btn_ai.setObjectName("hubRowActionBtn")
        btn_ai.setIcon(get_icon("sparkles", t["accent"], 12))
        btn_ai.setIconSize(QSize(12, 12))
        btn_ai.setFixedHeight(28)
        btn_ai.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_ai_ref = weakref.ref(btn_ai)
        btn_ai.clicked.connect(lambda _=False, eid=entry_id, txt=final_text, bref=btn_ai_ref: self._transform_entry_menu(eid, txt, bref() or self))
        top.addWidget(btn_ai)

        if not undone and row.get("raw_text") and row.get("raw_text") != final_text:
            btn_undo = QPushButton("Undo AI")
            btn_undo.setObjectName("hubRowActionBtn")
            btn_undo.setFixedHeight(28)
            btn_undo.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_undo.clicked.connect(lambda _=False, eid=entry_id: self._undo_entry(eid))
            top.addWidget(btn_undo)

        btn_del = QPushButton("")
        btn_del.setObjectName("hubRowDangerBtn")
        btn_del.setIcon(get_icon("trash", t["text_muted"], 13))
        btn_del.setIconSize(QSize(13, 13))
        btn_del.setFixedSize(28, 28)
        btn_del.setToolTip("Delete dictation")
        btn_del.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_del.clicked.connect(lambda _=False, eid=entry_id: self._delete_entry(eid))
        top.addWidget(btn_del)
        lay.addLayout(top)

        body = QLabel(final_text)
        body.setWordWrap(True)
        body.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        body.setStyleSheet("font-size: 13.5px;")
        lay.addWidget(body)
        return card

    def _copy_entry(self, txt: str) -> None:
        QApplication.clipboard().setText(txt)
        self.status_toast.emit("Copied", "Dictation copied to clipboard.")

    def _edit_entry(self, entry_id: int, current_txt: str) -> None:
        dlg = QInputDialog(self)
        dlg.setWindowTitle("Edit & Teach VOX Dictionary")
        dlg.setLabelText("Correct any spelling or name — VOX will automatically learn corrections into your Dictionary:")
        dlg.setOption(QInputDialog.InputDialogOption.UsePlainTextEditForTextInput, True)
        dlg.setTextValue(current_txt)
        dlg.setPalette(get_theme_palette(self._theme))
        dlg.setStyleSheet(get_dialog_qss(self._theme))
        ok = dlg.exec() == QDialog.DialogCode.Accepted
        new_txt = dlg.textValue()
        if ok and new_txt.strip() and new_txt.strip() != current_txt:
            self.controller.apply_dictation_correction(entry_id, new_txt.strip())
            self.refresh_feed()
            self.status_toast.emit("Saved Correction", "Updated entry and checked Dictionary auto-learn.")

    def _transform_entry_menu(self, entry_id: int, txt: str, anchor: QPushButton) -> None:
        menu = QMenu(self)
        for label, inst in (
            ("Polish Clarity", "polish"),
            ("Clean Up Concise", "cleanup"),
            ("Format as Email", "email"),
            ("Format as Bullets", "bullets"),
            ("Casual Tone", "casual"),
            ("Formal Tone", "formal"),
        ):
            act = menu.addAction(label)
            act.triggered.connect(lambda _=False, i=inst: self._apply_transform(entry_id, txt, i))
        menu.exec(anchor.mapToGlobal(anchor.rect().bottomLeft()))

    def _apply_transform(self, entry_id: int, txt: str, instruction: str) -> None:
        out = self.controller.transform_text(txt, instruction=instruction)
        if out:
            self.controller.db.update_dictation_entry(entry_id, final_text=out)
            self.refresh_feed()
            self.status_toast.emit("AI Transformed", f"Applied '{instruction}' style cleanly.")

    def _undo_entry(self, entry_id: int) -> None:
        raw = self.controller.undo_ai_edit(entry_id)
        if raw is not None:
            self.refresh_feed()
            self.status_toast.emit("Reverted", "Restored original spoken transcript.")

    def _delete_entry(self, entry_id: int) -> None:
        self.controller.db.delete_dictation_entry(entry_id)
        self.refresh_all()

    def apply_theme(self, theme_name: str) -> None:
        self._theme = "dark" if (theme_name or "").lower() == "dark" else "light"
        t = get_theme_tokens(self._theme)
        if hasattr(self, "btn_home_info"):
            self.btn_home_info.set_theme(self._theme)
        if hasattr(self, "home_mode_seg") and hasattr(self.home_mode_seg, "set_theme"):
            self.home_mode_seg.set_theme(self._theme)
        if hasattr(self, "btn_quick_scratch"):
            self.btn_quick_scratch.setIcon(get_icon("scratchpad", t["text_secondary"], 14))
        if hasattr(self, "btn_quick_dictate"):
            self.btn_quick_dictate.setIcon(get_icon("mic", t["text_secondary"], 14))
        if hasattr(self, "btn_quick_notetaker"):
            self.btn_quick_notetaker.setIcon(get_icon("meetings", t["primary_btn_text"], 14))
        if hasattr(self, "_feed_search_action"):
            self._feed_search_action.setIcon(get_icon("search", t["text_muted"], 14))
        self.setStyleSheet(
            f"""
            QWidget#homePageRoot, QWidget#homeScrollHost, QStackedWidget {{ background-color: {t['bg']}; color: {t['text']}; }}
            QScrollArea {{ background: transparent; border: none; }}
            QScrollArea > QWidget > QWidget {{ background: transparent; }}
            QLabel {{ background: transparent; border: none; color: {t['text']}; }}
            QLabel#hubMuted {{ color: {t['text_muted']}; font-size: 11.5px; }}
            QLabel#hubSpotlightBadge {{
                color: {t['accent_dawn_text']};
                background-color: {t['accent_dawn']};
                border: none;
                border-radius: 9px;
                min-height: 18px;
                padding: 2px 9px;
                font-size: 10px;
                font-weight: 700;
                letter-spacing: 0.06em;
            }}
            QLabel#hubPlatformPill {{
                background: {t['accent_fathom_tint']};
                color: {t['accent_fathom']};
                border: 1px solid {t['dawn_btn_border']};
                border-radius: 9px;
                min-height: 18px;
                padding: 1px 8px;
                font-size: 10.5px;
                font-weight: 600;
            }}
            QFrame#hubCard, QFrame#hubMeetingCard {{
                background-color: {t['surface']};
                border: 1px solid {t['outline_variant']};
                border-radius: 14px;
            }}
            QFrame#hubCardClickable {{
                background-color: {t['surface']};
                border: 1px solid {t['outline_variant']};
                border-radius: 14px;
            }}
            QFrame#hubCardClickable:hover {{
                background-color: {t['surface_hover']};
                border-color: {t['primary_btn_bg']};
            }}
            QFrame#hubSpotlightCard {{
                background-color: {t['surface']};
                border: 1.5px solid {t['primary_btn_bg']};
                border-radius: 14px;
            }}
            QLineEdit#hubSearchInput {{
                background-color: {t['surface']};
                color: {t['text_primary']};
                border: 1px solid {t['outline_variant']};
                border-radius: 17px;
                padding: 4px 12px;
                font-size: 12.5px;
            }}
            QLineEdit#hubSearchInput:focus {{
                border: 1.5px solid {t['input_focus_border']};
            }}
            QPushButton#primaryBtn {{
                background-color: {t['primary_btn_bg']};
                color: {t['primary_btn_text']};
                border: none;
                border-radius: 17px;
                padding: 6px 16px;
                font-size: 12.5px;
                font-weight: 600;
            }}
            QPushButton#primaryBtn:hover {{
                background-color: {t['primary_btn_hover']};
            }}
            QPushButton#hubFathomBtn {{
                background-color: {t['fathom_btn_bg']};
                color: {t['fathom_btn_text']};
                border: none;
                border-radius: 9px;
                padding: 5px 12px;
                font-size: 12px;
                font-weight: 600;
            }}
            QPushButton#hubFathomBtn:hover {{
                background-color: {t['fathom_btn_hover']};
            }}
            QPushButton#hubSecondaryBtn {{
                background-color: {t['surface']};
                color: {t['text_primary']};
                border: 1px solid {t['outline_variant']};
                border-radius: 9px;
                padding: 5px 12px;
                font-size: 12px;
                font-weight: 500;
            }}
            QPushButton#hubSecondaryBtn:hover {{
                background-color: {t['surface_hover']};
                border-color: {t['border']};
            }}
            QPushButton#hubRowActionBtn {{
                background-color: {t['surface_container']};
                color: {t['text_secondary']};
                border: 1px solid transparent;
                border-radius: 8px;
                padding: 3px 10px;
                font-size: 11.5px;
                font-weight: 500;
            }}
            QPushButton#hubRowActionBtn:hover {{
                background-color: {t['surface_container_high']};
                color: {t['text_primary']};
                border-color: {t['outline_variant']};
            }}
            QPushButton#hubRowDangerBtn {{
                background-color: transparent;
                border: 1px solid transparent;
                border-radius: 8px;
                padding: 0px;
            }}
            QPushButton#hubRowDangerBtn:hover {{
                background-color: {t['status_danger_bg']};
            }}
            QPushButton#dawnBtn {{
                background-color: {t['dawn_btn_bg']};
                color: {t['dawn_btn_text']};
                border: 1px solid {t['dawn_btn_border']};
                border-radius: 9px;
                padding: 5px 13px;
                font-size: 12px;
                font-weight: 600;
            }}
            QPushButton#dawnBtn:hover {{
                background-color: {t['accent_dawn_hover']};
            }}
            {get_scrollbar_qss(self._theme)}
            """
        )
        self._refresh_recent_meetings()
        if not self._theme_applied_once:
            self._theme_applied_once = True
        elif self.isVisible():
            self.refresh_feed()
        else:
            self._dirty = True

    set_theme = apply_theme


# ==============================================================================
# 2. DICTIONARY PAGE
# ==============================================================================
class DictionaryPage(QWidget):
    """Custom vocabulary manager supporting auto-learned badges, search, sort & bulk delete."""

    status_toast = pyqtSignal(str, str)

    def __init__(self, controller: AppController, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.controller = controller
        self._theme = getattr(controller, "theme", "light")
        self._selected_ids: set[int] = set()
        self._build_ui()
        self.apply_theme(self._theme)
        if hasattr(self.controller, "vocabulary_updated"):
            self.controller.vocabulary_updated.connect(self.refresh)
        self.refresh()

    def _build_ui(self) -> None:
        self.setObjectName("dictionaryPageRoot")
        root = QVBoxLayout(self)
        root.setContentsMargins(32, 24, 32, 22)
        root.setSpacing(14)

        hdr = QHBoxLayout()
        hdr.setSpacing(10)
        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        lbl = QLabel("Dictionary")
        lbl.setFont(get_ui_font(26, 500))
        title_row.addWidget(lbl)
        self.btn_dict_info = VoxInfoTooltipButton(
            "Teach VOX names, jargon, acronyms, and spellings — or let VOX auto-learn when you edit text.",
            theme=self._theme,
            accessible_name="About Dictionary",
        )
        title_row.addWidget(self.btn_dict_info, 0, Qt.AlignmentFlag.AlignVCenter)
        title_row.addStretch(1)
        hdr.addLayout(title_row, 1)

        self.btn_import = QPushButton(" Import")
        self.btn_import.setObjectName("dictSecondaryBtn")
        self.btn_import.setIconSize(QSize(13, 13))
        self.btn_import.setFixedHeight(32)
        self.btn_import.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_import.clicked.connect(self._import_vocab)
        self.btn_export = QPushButton(" Export")
        self.btn_export.setObjectName("dictSecondaryBtn")
        self.btn_export.setIconSize(QSize(13, 13))
        self.btn_export.setFixedHeight(32)
        self.btn_export.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_export.clicked.connect(self._export_vocab)
        hdr.addWidget(self.btn_import)
        hdr.addWidget(self.btn_export)
        root.addLayout(hdr)

        # Quick add card
        add_card = QFrame()
        add_card.setObjectName("dictCard")
        al = QHBoxLayout(add_card)
        al.setContentsMargins(14, 12, 14, 12)
        al.setSpacing(8)
        self.txt_spoken = QLineEdit()
        self.txt_spoken.setFixedHeight(34)
        self.txt_spoken.setPlaceholderText("Spoken phrase or misspelling (e.g. gorjana, cogs)")
        self.txt_repl = QLineEdit()
        self.txt_repl.setFixedHeight(34)
        self.txt_repl.setPlaceholderText("Correct replacement (e.g. Gorjana, COGS)")
        self.combo_cat = VoxFlatComboBox(theme=self._theme, height=34, min_width=118)
        for c in ("General", "People", "Company", "Technical", "Hinglish"):
            self.combo_cat.addItem(c, c)
        self.btn_add = QPushButton(" Add Word")
        self.btn_add.setObjectName("dawnBtn")
        self.btn_add.setIconSize(QSize(13, 13))
        self.btn_add.setFixedHeight(34)
        self.btn_add.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_add.clicked.connect(self._add_word)
        al.addWidget(self.txt_spoken, 1)
        al.addWidget(QLabel("→"))
        al.addWidget(self.txt_repl, 1)
        al.addWidget(self.combo_cat)
        al.addWidget(self.btn_add)
        root.addWidget(add_card)

        # Filter + Sort + Bulk Delete bar
        bar = QHBoxLayout()
        bar.setSpacing(8)
        self.txt_search = QLineEdit()
        self.txt_search.setObjectName("dictSearchInput")
        self.txt_search.setPlaceholderText("Search dictionary...")
        self.txt_search.setClearButtonEnabled(True)
        self.txt_search.setFixedHeight(34)
        self._dict_search_action = self.txt_search.addAction(
            get_icon("search", "#64748B", 13), QLineEdit.ActionPosition.LeadingPosition
        )
        self.txt_search.textChanged.connect(self.refresh)
        bar.addWidget(self.txt_search, 1)

        self.combo_sort = VoxFlatComboBox(leading_icon_name="sort", theme=self._theme, height=34, min_width=136)
        for label, key in (
            ("A – Z", "az"),
            ("Starred First", "starred"),
            ("Most Used", "most_used"),
            ("Newest", "newest"),
            ("Oldest", "oldest"),
        ):
            self.combo_sort.addItem(label, key)
        self.combo_sort.currentIndexChanged.connect(self.refresh)
        bar.addWidget(self.combo_sort)

        self.btn_bulk_del = QPushButton("Delete Selected (0)")
        self.btn_bulk_del.setObjectName("dangerBtn")
        self.btn_bulk_del.setFixedHeight(34)
        self.btn_bulk_del.setVisible(False)
        self.btn_bulk_del.clicked.connect(self._bulk_delete)
        bar.addWidget(self.btn_bulk_del)
        root.addLayout(bar)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.list_wrap = QWidget()
        self.list_lay = QVBoxLayout(self.list_wrap)
        self.list_lay.setContentsMargins(0, 0, 6, 10)
        self.list_lay.setSpacing(8)
        self.scroll.setWidget(self.list_wrap)
        root.addWidget(self.scroll, 1)

    def refresh(self) -> None:
        while self.list_lay.count():
            it = self.list_lay.takeAt(0)
            w = it.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()

        q = self.txt_search.text().strip()
        sort_by = str(self.combo_sort.currentData() or "az")
        rows = self.controller.db.search_vocabulary(query=q, sort_by=sort_by, active_only=False)
        valid_ids = {int(r["id"]) for r in rows}
        self._selected_ids &= valid_ids
        self._update_bulk_btn()

        if not rows:
            empty = VoxEmptyStateWidget(
                icon="dictionary",
                title="Your Dictionary is Empty",
                subtitle="Add technical terms, brand names, acronyms, or Hinglish phrases so VOX spells them perfectly.",
                theme=self._theme,
                parent=self,
            )
            empty.add_starter_card("ChatGPT", "AI assistant spelling", "chatgpt", tag="Term")
            empty.add_starter_card("Kubernetes", "DevOps vocabulary", "k8s", tag="Tech")
            empty.add_starter_card("Hinglish", "Bilingual phrase", "hinglish", tag="Slang")

            def _apply_dict_starter(key: str) -> None:
                samples = {
                    "chatgpt": ("chat gpt", "ChatGPT", "Technical"),
                    "k8s": ("kube net ease", "Kubernetes", "Technical"),
                    "hinglish": ("acha", "Accha", "Hinglish"),
                }
                w, d, c = samples.get(key, ("", "", "General"))
                if w:
                    self.txt_spoken.setText(w)
                    self.txt_repl.setText(d)
                    self.combo_cat.setCurrentText(c)
                    self.txt_spoken.setFocus()

            empty.starter_clicked.connect(_apply_dict_starter)
            empty.btn_action.setText("Add New Word")
            empty.btn_action.clicked.connect(lambda: self.txt_spoken.setFocus())
            self.list_lay.addWidget(empty)
            self.list_lay.addStretch(1)
            return

        t = get_theme_tokens(self._theme)
        for row in rows:
            vid = int(row["id"])
            card = QFrame()
            card.setObjectName("dictCard")
            rl = QHBoxLayout(card)
            rl.setContentsMargins(12, 9, 12, 9)
            rl.setSpacing(10)

            cb = QCheckBox()
            cb.setChecked(vid in self._selected_ids)
            cb.toggled.connect(lambda checked, i=vid: self._toggle_select(i, checked))
            rl.addWidget(cb)

            is_starred = bool(row.get("is_starred"))
            star = QPushButton("")
            star.setObjectName("dictIconBtn")
            star.setIcon(get_icon("star", t["accent_amber"] if is_starred else t["text_muted"], 14, filled=is_starred))
            star.setIconSize(QSize(14, 14))
            star.setFixedSize(28, 28)
            star.setToolTip("Unstar word" if is_starred else "Star word")
            star.setCursor(Qt.CursorShape.PointingHandCursor)
            star.clicked.connect(lambda _=False, i=vid, cur=is_starred: self._toggle_star(i, not cur))
            rl.addWidget(star)

            phrase_lbl = QLabel(f"<b>{row.get('spoken_phrase')}</b>  →  {row.get('replacement')}")
            rl.addWidget(phrase_lbl, 1)

            if row.get("auto_learned"):
                b = QLabel("Auto-learned")
                b.setStyleSheet(
                    f"background: {t['accent_dawn']}; color: {t['accent_dawn_text']}; "
                    "border-radius: 9px; min-height: 18px; padding: 1px 8px; font-size: 10.5px; font-weight: 600;"
                )
                rl.addWidget(b)

            cat_lbl = QLabel(str(row.get("category") or "General"))
            cat_lbl.setStyleSheet(
                f"background: {t['surface_container']}; color: {t['text_secondary']}; "
                "border-radius: 9px; min-height: 18px; padding: 1px 8px; font-size: 10.5px; font-weight: 500;"
            )
            rl.addWidget(cat_lbl)

            btn_del = QPushButton("")
            btn_del.setObjectName("dictDangerIconBtn")
            btn_del.setIcon(get_icon("trash", t["text_muted"], 13))
            btn_del.setIconSize(QSize(13, 13))
            btn_del.setFixedSize(28, 28)
            btn_del.setToolTip("Delete word")
            btn_del.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_del.clicked.connect(lambda _=False, i=vid: self._delete_one(i))
            rl.addWidget(btn_del)
            self.list_lay.addWidget(card)
        self.list_lay.addStretch(1)

    def _add_word(self) -> None:
        sp = self.txt_spoken.text().strip()
        rep = self.txt_repl.text().strip() or sp
        if not sp:
            return
        self.controller.db.upsert_vocabulary(sp, rep, category=str(self.combo_cat.currentData() or "General"))
        self.txt_spoken.clear()
        self.txt_repl.clear()
        self.controller.vocabulary_updated.emit()

    def _toggle_star(self, vid: int, starred: bool) -> None:
        self.controller.db.set_vocabulary_starred(vid, starred)
        self.refresh()

    def _toggle_select(self, vid: int, checked: bool) -> None:
        if checked:
            self._selected_ids.add(vid)
        else:
            self._selected_ids.discard(vid)
        self._update_bulk_btn()

    def _update_bulk_btn(self) -> None:
        n = len(self._selected_ids)
        self.btn_bulk_del.setText(f"Delete Selected ({n})")
        self.btn_bulk_del.setVisible(n > 0)

    def _bulk_delete(self) -> None:
        if self._selected_ids:
            self.controller.db.delete_vocabulary_bulk(list(self._selected_ids))
            self._selected_ids.clear()
            self.controller.vocabulary_updated.emit()

    def _delete_one(self, vid: int) -> None:
        self.controller.db.delete_vocabulary(vid)
        self.controller.vocabulary_updated.emit()

    def _import_vocab(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Import Vocabulary", "", "CSV/TXT (*.csv *.txt *.json)")
        if not path:
            return
        p = Path(path)
        count = 0
        if p.suffix.lower() == ".json":
            data = json.loads(p.read_text(encoding="utf-8"))
            for item in (data if isinstance(data, list) else []):
                sp = str(item.get("spoken_phrase") or "").strip()
                rep = str(item.get("replacement") or sp).strip()
                if sp:
                    self.controller.db.upsert_vocabulary(sp, rep, str(item.get("category") or "General"))
                    count += 1
        else:
            for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
                parts = [s.strip() for s in (line.split(",") if "," in line else line.split("->"))]
                if parts and parts[0]:
                    self.controller.db.upsert_vocabulary(parts[0], parts[1] if len(parts) > 1 and parts[1] else parts[0])
                    count += 1
        self.controller.vocabulary_updated.emit()
        self.status_toast.emit("Dictionary Imported", f"Added or updated {count} entries.")

    def _export_vocab(self) -> None:
        path, _ = QFileDialog.getSaveFileName(self, "Export Dictionary", "vox_dictionary.csv", "CSV (*.csv);;JSON (*.json)")
        if not path:
            return
        rows = self.controller.db.list_vocabulary(active_only=False)
        p = Path(path)
        if p.suffix.lower() == ".json":
            p.write_text(json.dumps(rows, indent=2, default=str), encoding="utf-8")
        else:
            with p.open("w", newline="", encoding="utf-8") as fh:
                w = csv.writer(fh)
                w.writerow(["spoken_phrase", "replacement", "category"])
                for r in rows:
                    w.writerow([r.get("spoken_phrase", ""), r.get("replacement", ""), r.get("category", "General")])
        self.status_toast.emit("Dictionary Exported", f"Saved {len(rows)} words to {p.name}")

    def apply_theme(self, theme_name: str) -> None:
        self._theme = "dark" if (theme_name or "").lower() == "dark" else "light"
        t = get_theme_tokens(self._theme)
        if hasattr(self, "btn_dict_info"):
            self.btn_dict_info.set_theme(self._theme)
        if hasattr(self, "combo_cat") and hasattr(self.combo_cat, "set_theme"):
            self.combo_cat.set_theme(self._theme)
        if hasattr(self, "combo_sort") and hasattr(self.combo_sort, "set_theme"):
            self.combo_sort.set_theme(self._theme)
        if hasattr(self, "btn_import"):
            self.btn_import.setIcon(get_icon("import", t["text_secondary"], 13))
        if hasattr(self, "btn_export"):
            self.btn_export.setIcon(get_icon("export", t["text_secondary"], 13))
        if hasattr(self, "btn_add"):
            self.btn_add.setIcon(get_icon("plus", t["dawn_btn_text"], 13))
        if hasattr(self, "_dict_search_action"):
            self._dict_search_action.setIcon(get_icon("search", t["text_muted"], 13))
        self.setStyleSheet(
            f"""
            QWidget#dictionaryPageRoot {{ background-color: {t['bg']}; color: {t['text']}; }}
            QLabel {{ background: transparent; border: none; color: {t['text']}; }}
            QLabel#dictMuted {{ color: {t['text_muted']}; font-size: 12px; }}
            QFrame#dictCard {{
                background-color: {t['surface']};
                border: 1px solid {t['outline_variant']};
                border-radius: 12px;
            }}
            QLineEdit#dictSearchInput {{
                background-color: {t['surface']};
                color: {t['text_primary']};
                border: 1px solid {t['outline_variant']};
                border-radius: 17px;
                padding: 4px 12px;
                font-size: 12.5px;
            }}
            QLineEdit#dictSearchInput:focus {{
                border: 1.5px solid {t['input_focus_border']};
            }}
            QPushButton#dictSecondaryBtn {{
                background-color: {t['surface']};
                color: {t['text_primary']};
                border: 1px solid {t['outline_variant']};
                border-radius: 9px;
                padding: 5px 12px;
                font-size: 12px;
                font-weight: 500;
            }}
            QPushButton#dictSecondaryBtn:hover {{
                background-color: {t['surface_hover']};
                border-color: {t['border']};
            }}
            QPushButton#dictIconBtn {{
                background: transparent;
                border: none;
                border-radius: 8px;
                padding: 0px;
            }}
            QPushButton#dictIconBtn:hover {{
                background-color: {t['surface_hover']};
            }}
            QPushButton#dictDangerIconBtn {{
                background: transparent;
                border: none;
                border-radius: 8px;
                padding: 0px;
            }}
            QPushButton#dictDangerIconBtn:hover {{
                background-color: {t['status_danger_bg']};
            }}
            QPushButton#dawnBtn {{
                background-color: {t['dawn_btn_bg']};
                color: {t['dawn_btn_text']};
                border: 1px solid {t['dawn_btn_border']};
                border-radius: 9px;
                padding: 5px 14px;
                font-size: 12px;
                font-weight: 600;
            }}
            QPushButton#dawnBtn:hover {{
                background-color: {t['accent_dawn_hover']};
            }}
            {get_scrollbar_qss(self._theme)}
            """
        )
        self.refresh()

    set_theme = apply_theme


# ==============================================================================
# 3. SNIPPETS PAGE
# ==============================================================================
class SnippetsPage(QWidget):
    """Voice snippet expansion rules (say short trigger -> insert full template block)."""

    status_toast = pyqtSignal(str, str)

    def __init__(self, controller: AppController, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.controller = controller
        self._theme = getattr(controller, "theme", "light")
        self._selected_ids: set[int] = set()
        self._build_ui()
        self.apply_theme(self._theme)
        if hasattr(self.controller, "snippets_updated"):
            self.controller.snippets_updated.connect(self.refresh)
        self.refresh()

    def _build_ui(self) -> None:
        self.setObjectName("snippetsPageRoot")
        root = QVBoxLayout(self)
        root.setContentsMargins(32, 24, 32, 22)
        root.setSpacing(14)

        hdr = QHBoxLayout()
        hdr.setSpacing(8)
        lbl = QLabel("Snippets")
        lbl.setFont(get_ui_font(26, 500))
        hdr.addWidget(lbl)
        self.btn_snip_info = VoxInfoTooltipButton(
            "Speak a short voice trigger phrase to automatically insert boilerplate paragraphs, links, or replies.",
            theme=self._theme,
            accessible_name="About Snippets",
        )
        hdr.addWidget(self.btn_snip_info, 0, Qt.AlignmentFlag.AlignVCenter)
        hdr.addStretch(1)
        root.addLayout(hdr)

        add_card = QFrame()
        add_card.setObjectName("snipCard")
        al = QVBoxLayout(add_card)
        al.setContentsMargins(14, 12, 14, 12)
        al.setSpacing(8)
        top_r = QHBoxLayout()
        top_r.setSpacing(8)
        self.txt_trig = QLineEdit()
        self.txt_trig.setFixedHeight(34)
        self.txt_trig.setPlaceholderText("Spoken trigger phrase (e.g. my calendly, intro bio, zoom link)")
        self.btn_add = QPushButton(" Add Snippet")
        self.btn_add.setObjectName("dawnBtn")
        self.btn_add.setIconSize(QSize(13, 13))
        self.btn_add.setFixedHeight(34)
        self.btn_add.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_add.clicked.connect(self._add_snippet)
        top_r.addWidget(self.txt_trig, 1)
        top_r.addWidget(self.btn_add)
        al.addLayout(top_r)

        self.txt_exp = QTextEdit()
        self.txt_exp.setPlaceholderText("Expansion text inserted whenever you say the trigger phrase...")
        self.txt_exp.setFixedHeight(68)
        al.addWidget(self.txt_exp)
        root.addWidget(add_card)

        # Aliases for accessible text input bindings
        self.txt_trigger = self.txt_trig
        self.txt_content = self.txt_exp

        bar = QHBoxLayout()
        bar.setSpacing(8)
        self.txt_search = QLineEdit()
        self.txt_search.setObjectName("snipSearchInput")
        self.txt_search.setPlaceholderText("Search snippets...")
        self.txt_search.setClearButtonEnabled(True)
        self.txt_search.setFixedHeight(34)
        self._snip_search_action = self.txt_search.addAction(
            get_icon("search", "#64748B", 13), QLineEdit.ActionPosition.LeadingPosition
        )
        self.txt_search.textChanged.connect(self.refresh)
        bar.addWidget(self.txt_search, 1)

        self.combo_sort = VoxFlatComboBox(leading_icon_name="sort", theme=self._theme, height=34, min_width=130)
        for l_txt, k in (("Newest", "newest"), ("Most Used", "most_used"), ("Starred", "starred"), ("A – Z", "az")):
            self.combo_sort.addItem(l_txt, k)
        self.combo_sort.currentIndexChanged.connect(self.refresh)
        bar.addWidget(self.combo_sort)

        self.btn_bulk_del = QPushButton("Delete Selected (0)")
        self.btn_bulk_del.setObjectName("dangerBtn")
        self.btn_bulk_del.setFixedHeight(34)
        self.btn_bulk_del.setVisible(False)
        self.btn_bulk_del.clicked.connect(self._bulk_delete)
        bar.addWidget(self.btn_bulk_del)
        root.addLayout(bar)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.list_wrap = QWidget()
        self.list_lay = QVBoxLayout(self.list_wrap)
        self.list_lay.setContentsMargins(0, 0, 6, 10)
        self.list_lay.setSpacing(8)
        self.scroll.setWidget(self.list_wrap)
        root.addWidget(self.scroll, 1)

    def refresh(self) -> None:
        while self.list_lay.count():
            it = self.list_lay.takeAt(0)
            w = it.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()

        rows = self.controller.db.list_snippets(
            search_query=self.txt_search.text().strip(),
            sort_by=str(self.combo_sort.currentData() or "newest"),
        )
        valid_ids = {int(r["id"]) for r in rows}
        self._selected_ids &= valid_ids
        self.btn_bulk_del.setVisible(bool(self._selected_ids))
        self.btn_bulk_del.setText(f"Delete Selected ({len(self._selected_ids)})")

        if not rows:
            empty = VoxEmptyStateWidget(
                icon="snippets",
                title="No Voice Snippets Yet",
                subtitle="Create voice shortcuts that expand short spoken cues into paragraphs, links, or email templates.",
                theme=self._theme,
                parent=self,
            )
            empty.add_starter_card("Meeting Follow-up", "Quick minutes summary cue", "followup", tag="Template")
            empty.add_starter_card("Quick Sign-off", "Professional email closing", "signoff", tag="Email")
            empty.add_starter_card("Bug Report Template", "Structured QA defect report", "bugreport", tag="Dev")

            def _apply_snip_starter(key: str) -> None:
                samples = {
                    "followup": ("Thanks for meeting today. Here are our key takeaways and next steps.", ";followup"),
                    "signoff": ("Best regards,\nSent with VOX local voice intelligence.", ";signoff"),
                    "bugreport": ("**Steps to reproduce:**\n1. \n**Expected:** \n**Actual:** ", ";bug"),
                }
                body, cue = samples.get(key, ("", ""))
                if body:
                    self.txt_exp.setPlainText(body)
                    self.txt_trig.setText(cue)
                    self.txt_content.setPlainText(body)
                    self.txt_trigger.setText(cue)
                    self.controller.db.upsert_snippet(cue, body)
                    self.refresh()

            empty.starter_clicked.connect(_apply_snip_starter)
            empty.btn_action.setText("Create New Snippet")
            empty.btn_action.clicked.connect(lambda: self.txt_trig.setFocus())
            self.list_lay.addWidget(empty)
            self.list_lay.addStretch(1)
            return

        t = get_theme_tokens(self._theme)
        for row in rows:
            sid = int(row["id"])
            card = QFrame()
            card.setObjectName("snipCard")
            cl = QVBoxLayout(card)
            cl.setContentsMargins(14, 10, 14, 10)
            cl.setSpacing(6)

            top = QHBoxLayout()
            cb = QCheckBox()
            cb.setChecked(sid in self._selected_ids)
            cb.toggled.connect(lambda ch, i=sid: self._toggle_sel(i, ch))
            top.addWidget(cb)

            is_starred = bool(row.get("is_starred"))
            star = QPushButton("")
            star.setObjectName("snipIconBtn")
            star.setIcon(get_icon("star", t["accent_amber"] if is_starred else t["text_muted"], 14, filled=is_starred))
            star.setIconSize(QSize(14, 14))
            star.setFixedSize(28, 28)
            star.setCursor(Qt.CursorShape.PointingHandCursor)
            star.clicked.connect(lambda _=False, i=sid, s=not is_starred: self._toggle_star(i, s))
            top.addWidget(star)

            trig_lbl = QLabel(f"Say \"{row.get('trigger_phrase')}\"")
            trig_lbl.setStyleSheet("font-size: 13.5px; font-weight: 600;")
            top.addWidget(trig_lbl, 1)

            uses = QLabel(f"{int(row.get('use_count') or 0)} uses")
            uses.setObjectName("snipMuted")
            top.addWidget(uses)

            btn_edit = QPushButton(" Edit")
            btn_edit.setObjectName("snipRowBtn")
            btn_edit.setIcon(get_icon("edit", t["text_secondary"], 12))
            btn_edit.setIconSize(QSize(12, 12))
            btn_edit.setFixedHeight(28)
            btn_edit.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_edit.clicked.connect(lambda _=False, r=row: self._edit_snippet(r))
            btn_del = QPushButton("")
            btn_del.setObjectName("snipDangerIconBtn")
            btn_del.setIcon(get_icon("trash", t["text_muted"], 13))
            btn_del.setIconSize(QSize(13, 13))
            btn_del.setFixedSize(28, 28)
            btn_del.setToolTip("Delete snippet")
            btn_del.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_del.clicked.connect(lambda _=False, i=sid: self._delete_snippet(i))
            top.addWidget(btn_edit)
            top.addWidget(btn_del)
            cl.addLayout(top)

            exp_lbl = QLabel(str(row.get("expansion") or ""))
            exp_lbl.setWordWrap(True)
            exp_lbl.setObjectName("snipMuted")
            cl.addWidget(exp_lbl)
            self.list_lay.addWidget(card)
        self.list_lay.addStretch(1)

    def _add_snippet(self) -> None:
        trig = self.txt_trig.text().strip()
        exp = self.txt_exp.toPlainText().strip()
        if not trig or not exp:
            self.status_toast.emit("Incomplete Snippet", "Enter both a spoken trigger phrase and expansion text.")
            return
        self.controller.db.upsert_snippet(trig, exp)
        self.txt_trig.clear()
        self.txt_exp.clear()
        if hasattr(self.controller, "snippets_updated"):
            self.controller.snippets_updated.emit()

    def _edit_snippet(self, row: Dict[str, Any]) -> None:
        dlg = QInputDialog(self)
        dlg.setWindowTitle(f"Edit Snippet: {row.get('trigger_phrase')}")
        dlg.setLabelText("Expansion text:")
        dlg.setOption(QInputDialog.InputDialogOption.UsePlainTextEditForTextInput, True)
        dlg.setTextValue(str(row.get("expansion") or ""))
        dlg.setPalette(get_theme_palette(self._theme))
        dlg.setStyleSheet(get_dialog_qss(self._theme))
        ok = dlg.exec() == QDialog.DialogCode.Accepted
        new_exp = dlg.textValue()
        if ok and new_exp.strip():
            self.controller.db.upsert_snippet(
                str(row.get("trigger_phrase") or ""),
                new_exp.strip(),
                is_starred=int(row.get("is_starred") or 0),
                snippet_id=int(row["id"]),
            )
            self.refresh()

    def _toggle_star(self, sid: int, starred: bool) -> None:
        self.controller.db.set_snippet_starred(sid, starred)
        self.refresh()

    def _toggle_sel(self, sid: int, checked: bool) -> None:
        if checked:
            self._selected_ids.add(sid)
        else:
            self._selected_ids.discard(sid)
        self.btn_bulk_del.setVisible(bool(self._selected_ids))
        self.btn_bulk_del.setText(f"Delete Selected ({len(self._selected_ids)})")

    def _bulk_delete(self) -> None:
        if self._selected_ids:
            self.controller.db.delete_snippets_bulk(list(self._selected_ids))
            self._selected_ids.clear()
            self.refresh()

    def _delete_snippet(self, sid: int) -> None:
        self.controller.db.delete_snippet(sid)
        self.refresh()

    def apply_theme(self, theme_name: str) -> None:
        self._theme = "dark" if (theme_name or "").lower() == "dark" else "light"
        t = get_theme_tokens(self._theme)
        if hasattr(self, "btn_snip_info"):
            self.btn_snip_info.set_theme(self._theme)
        if hasattr(self, "combo_sort") and hasattr(self.combo_sort, "set_theme"):
            self.combo_sort.set_theme(self._theme)
        if hasattr(self, "btn_add"):
            self.btn_add.setIcon(get_icon("plus", t["dawn_btn_text"], 13))
        if hasattr(self, "_snip_search_action"):
            self._snip_search_action.setIcon(get_icon("search", t["text_muted"], 13))
        self.setStyleSheet(
            f"""
            QWidget#snippetsPageRoot {{ background-color: {t['bg']}; color: {t['text']}; }}
            QLabel {{ background: transparent; border: none; color: {t['text']}; }}
            QLabel#snipMuted {{ color: {t['text_muted']}; font-size: 12px; }}
            QFrame#snipCard {{
                background-color: {t['surface']};
                border: 1px solid {t['outline_variant']};
                border-radius: 12px;
            }}
            QLineEdit#snipSearchInput {{
                background-color: {t['surface']};
                color: {t['text_primary']};
                border: 1px solid {t['outline_variant']};
                border-radius: 17px;
                padding: 4px 12px;
                font-size: 12.5px;
            }}
            QLineEdit#snipSearchInput:focus {{
                border: 1.5px solid {t['input_focus_border']};
            }}
            QPushButton#snipRowBtn {{
                background-color: {t['surface_container']};
                color: {t['text_secondary']};
                border: none;
                border-radius: 8px;
                padding: 3px 10px;
                font-size: 11.5px;
                font-weight: 500;
            }}
            QPushButton#snipRowBtn:hover {{
                background-color: {t['surface_container_high']};
                color: {t['text_primary']};
            }}
            QPushButton#snipIconBtn, QPushButton#snipDangerIconBtn {{
                background: transparent;
                border: none;
                border-radius: 8px;
                padding: 0px;
            }}
            QPushButton#snipIconBtn:hover {{
                background-color: {t['surface_hover']};
            }}
            QPushButton#snipDangerIconBtn:hover {{
                background-color: {t['status_danger_bg']};
            }}
            QPushButton#dawnBtn {{
                background-color: {t['dawn_btn_bg']};
                color: {t['dawn_btn_text']};
                border: 1px solid {t['dawn_btn_border']};
                border-radius: 9px;
                padding: 5px 14px;
                font-size: 12px;
                font-weight: 600;
            }}
            QPushButton#dawnBtn:hover {{
                background-color: {t['accent_dawn_hover']};
            }}
            {get_scrollbar_qss(self._theme)}
            """
        )
        self.refresh()

    set_theme = apply_theme


# ==============================================================================
# 4. STYLE PAGE (App-Category Tone Cards + Auto Cleanup)
# ==============================================================================
class StylePage(QWidget):
    """Wispr Flow-inspired per-app tone cards and Auto Cleanup intensity picker."""

    status_toast = pyqtSignal(str, str)

    CATEGORIES = [
        ("style_personal", "Personal messages", "WhatsApp, Telegram, Messages, Instagram"),
        ("style_work", "Work messages", "Microsoft Teams, Discord, Linear"),
        ("style_email", "Email", "Outlook, Gmail, Superhuman"),
        ("style_other", "Other apps", "Notion, Docs, Browsers, Editors"),
    ]

    PRESET_CHOICES = [
        ("formal", "Formal.", "Capitalized, complete sentences with standard business punctuation.", "Hey Alex, just checking in on Thursday's review. Let me know when works!"),
        ("casual", "Casual", "Natural, friendly capitalization and relaxed end punctuation.", "Hey Alex, checking in on Thursday's review, let me know when works"),
        ("very_casual", "very casual", "Lowercase relaxed texting style without trailing periods.", "hey alex just checking in on thursday's review lmk when works"),
        ("excited", "Excited!", "Upbeat conversational energy with expressive punctuation.", "Hey Alex! Just checking in on Thursday's review — let me know when works!"),
    ]

    CLEANUP_LEVELS = [
        ("none", "None", "Keep speech verbatim with minimal edits (light spelling fixes only).", "Um yeah so basically we need to send the draft tomorrow morning."),
        ("light", "Light", "Remove filler words ('um', 'uh', 'like') while preserving your voice.", "Yeah, so basically we need to send the draft tomorrow morning."),
        ("medium", "Medium", "Remove fillers, false starts, and tighten casual phrasing.", "We need to send the draft tomorrow morning."),
        ("high", "High", "Polish grammar, structure lists, and tighten prose cleanly.", "We need to send the finalized draft tomorrow morning."),
    ]

    def __init__(self, controller: AppController, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.controller = controller
        self._theme = getattr(controller, "theme", "light")
        self._active_tab = 0
        self._tab_buttons: List[QPushButton] = []
        self._build_ui()
        self.apply_theme(self._theme)

    def _build_ui(self) -> None:
        self.setObjectName("stylePageRoot")
        root = QVBoxLayout(self)
        root.setContentsMargins(32, 24, 32, 22)
        root.setSpacing(14)

        hdr = QHBoxLayout()
        hdr.setSpacing(8)
        lbl = QLabel("Style")
        lbl.setFont(get_ui_font(26, 500))
        hdr.addWidget(lbl)
        self.btn_style_info = VoxInfoTooltipButton(
            "VOX automatically adapts formatting and tone to the app you're typing in.",
            theme=self._theme,
            accessible_name="About Style",
        )
        hdr.addWidget(self.btn_style_info, 0, Qt.AlignmentFlag.AlignVCenter)
        hdr.addStretch(1)
        root.addLayout(hdr)

        tab_row = QHBoxLayout()
        tab_row.setSpacing(6)
        for idx, (_field, label, _apps) in enumerate(self.CATEGORIES):
            btn = QPushButton(label)
            btn.setCheckable(True)
            btn.setFixedHeight(32)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _=False, i=idx: self.select_tab(i))
            self._tab_buttons.append(btn)
            tab_row.addWidget(btn)

        btn_clean = QPushButton("Auto cleanup")
        btn_clean.setCheckable(True)
        btn_clean.setFixedHeight(32)
        btn_clean.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_clean.clicked.connect(lambda: self.select_tab(len(self.CATEGORIES)))
        self._tab_buttons.append(btn_clean)
        tab_row.addWidget(btn_clean)
        tab_row.addStretch(1)
        root.addLayout(tab_row)

        self.cards_container = QWidget()
        self.cards_layout = QVBoxLayout(self.cards_container)
        self.cards_layout.setContentsMargins(0, 6, 0, 6)
        self.cards_layout.setSpacing(12)
        root.addWidget(self.cards_container, 1)

        self.select_tab(0)

    def select_tab(self, index: int) -> None:
        self._active_tab = index
        for i, b in enumerate(self._tab_buttons):
            b.setChecked(i == index)
        self._rebuild_cards()

    def _rebuild_cards(self) -> None:
        while self.cards_layout.count():
            it = self.cards_layout.takeAt(0)
            w = it.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()
            elif it.layout() is not None:
                while it.layout().count():
                    cit = it.layout().takeAt(0)
                    cw = cit.widget()
                    if cw is not None:
                        cw.hide()
                        cw.setParent(None)
                        cw.deleteLater()

        t = get_theme_tokens(self._theme)
        cfg = self.controller.config
        if self._active_tab < len(self.CATEGORIES):
            field_name, label, apps_desc = self.CATEGORIES[self._active_tab]
            lbl_ctx = QLabel(f"Applied automatically in: {apps_desc}")
            lbl_ctx.setObjectName("styleMuted")
            self.cards_layout.addWidget(lbl_ctx)

            selected = str(getattr(cfg, field_name, "formal") or "formal").lower()
            grid = QGridLayout()
            grid.setSpacing(12)
            for idx, (val, title, desc, sample) in enumerate(self.PRESET_CHOICES):
                is_sel = (selected == val)
                card = self._make_choice_card(
                    title=title,
                    desc=desc,
                    sample=sample,
                    is_selected=is_sel,
                    on_click=lambda v=val, fn=field_name, lb=label: self._pick_style(fn, v, lb),
                    tokens=t,
                )
                grid.addWidget(card, idx // 2, idx % 2)
            wrap = QWidget()
            wrap.setLayout(grid)
            self.cards_layout.addWidget(wrap)
        else:
            lbl_ctx = QLabel("Spoken filler cleanup and polish intensity across all dictations:")
            lbl_ctx.setObjectName("styleMuted")
            self.cards_layout.addWidget(lbl_ctx)

            selected = str(getattr(cfg, "auto_cleanup_level", "light") or "light").lower()
            grid = QGridLayout()
            grid.setSpacing(12)
            for idx, (val, title, desc, sample) in enumerate(self.CLEANUP_LEVELS):
                is_sel = (selected == val)
                card = self._make_choice_card(
                    title=title,
                    desc=desc,
                    sample=sample,
                    is_selected=is_sel,
                    on_click=lambda v=val: self._pick_cleanup(v),
                    tokens=t,
                )
                grid.addWidget(card, idx // 2, idx % 2)
            wrap = QWidget()
            wrap.setLayout(grid)
            self.cards_layout.addWidget(wrap)

        self.cards_layout.addStretch(1)

    def _make_choice_card(
        self,
        title: str,
        desc: str,
        sample: str,
        is_selected: bool,
        on_click: Callable[[], None],
        tokens: Dict[str, str],
    ) -> QFrame:
        card = QFrame()
        card.setObjectName("styleCard")
        card.setCursor(Qt.CursorShape.PointingHandCursor)
        border_c = tokens["accent"] if is_selected else tokens["outline_variant"]
        bg_c = tokens["accent_dawn_tint"] if is_selected else tokens["surface"]
        card.setStyleSheet(
            f"QFrame#styleCard {{ background-color: {bg_c}; border: {'1.5px' if is_selected else '1px'} solid {border_c}; "
            "border-radius: 14px; }"
        )
        lay = QVBoxLayout(card)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(10)

        head = QHBoxLayout()
        lt = QLabel(title)
        lt.setFont(get_ui_font(17, 600))
        head.addWidget(lt)
        head.addStretch(1)
        if is_selected:
            badge = QLabel("Active")
            badge.setStyleSheet(
                f"background: {tokens['accent_dawn']}; color: {tokens['accent_dawn_text']}; "
                "border: none; border-radius: 9px; min-height: 18px; padding: 1px 9px; font-size: 10.5px; font-weight: 700;"
            )
            head.addWidget(badge)
        lay.addLayout(head)

        ld = QLabel(desc)
        ld.setWordWrap(True)
        ld.setObjectName("styleMuted")
        lay.addWidget(ld)

        prev = QLabel(f"\"{sample}\"")
        prev.setWordWrap(True)
        prev.setStyleSheet(
            f"background: {tokens['surface_container']}; border: none; border-radius: 10px; padding: 10px 12px; "
            f"font-size: 12.5px; color: {tokens['text_primary']};"
        )
        lay.addWidget(prev, 1)

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 2, 0, 0)
        btn = QPushButton(" Selected" if is_selected else "Use This Style")
        btn.setFixedHeight(32)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        if is_selected:
            btn.setIcon(get_icon("check", tokens["accent_dawn_text"], 13))
            btn.setIconSize(QSize(13, 13))
            btn.setStyleSheet(
                f"QPushButton {{ background: {tokens['accent_dawn']}; color: {tokens['accent_dawn_text']}; "
                f"border: 1px solid {tokens['dawn_btn_border']}; border-radius: 16px; "
                "padding: 4px 16px; font-size: 12px; font-weight: 600; }"
            )
        else:
            btn.setStyleSheet(
                f"QPushButton {{ background: {tokens['surface']}; color: {tokens['text_primary']}; "
                f"border: 1px solid {tokens['outline_variant']}; border-radius: 16px; "
                "padding: 4px 16px; font-size: 12px; font-weight: 500; } "
                f"QPushButton:hover {{ background: {tokens['surface_hover']}; border-color: {tokens['accent']}; color: {tokens['accent']}; }}"
            )
        btn.clicked.connect(lambda: on_click())
        btn_row.addWidget(btn)
        btn_row.addStretch(1)
        lay.addLayout(btn_row)
        return card

    def _pick_style(self, field_name: str, val: str, category_label: str) -> None:
        setattr(self.controller.config, field_name, val)
        self.controller.config.save()
        self._rebuild_cards()
        self.status_toast.emit("Style Updated", f"{category_label} set to '{val.replace('_', ' ')}'.")

    def _pick_cleanup(self, level: str) -> None:
        self.controller.config.auto_cleanup_level = level
        self.controller.config.save()
        self._rebuild_cards()
        self.status_toast.emit("Auto Cleanup Updated", f"Cleanup level set to '{level.capitalize()}'.")

    def apply_theme(self, theme_name: str) -> None:
        self._theme = "dark" if (theme_name or "").lower() == "dark" else "light"
        t = get_theme_tokens(self._theme)
        if hasattr(self, "btn_style_info"):
            self.btn_style_info.set_theme(self._theme)
        self.setStyleSheet(
            f"""
            QWidget#stylePageRoot {{ background-color: {t['bg']}; color: {t['text']}; }}
            QLabel {{ background: transparent; border: none; color: {t['text']}; }}
            QLabel#styleMuted {{ color: {t['text_muted']}; font-size: 12px; }}
            {get_scrollbar_qss(self._theme)}
            """
        )
        tab_qss = (
            f"QPushButton {{ background: {t['surface']}; color: {t['text_secondary']}; border: 1px solid {t['outline_variant']}; "
            f"border-radius: 16px; min-height: 30px; padding: 2px 15px; font-size: 12.5px; font-weight: 500; }} "
            f"QPushButton:hover {{ background: {t['surface_hover']}; color: {t['text_primary']}; }} "
            f"QPushButton:checked {{ background: {t['accent_dawn']}; color: {t['accent_dawn_text']}; "
            f"border-color: {t['dawn_btn_border']}; font-weight: 600; }}"
        )
        for btn in self._tab_buttons:
            btn.setStyleSheet(tab_qss)
        self._rebuild_cards()

    set_theme = apply_theme


# ==============================================================================
# 5. SCRATCHPAD HUB PAGE
# ==============================================================================
class ScratchpadHubPage(QWidget):
    """Hub view for persistent Scratchpad notes synced with the Floating Scratchpad window."""

    status_toast = pyqtSignal(str, str)

    def __init__(self, controller: AppController, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.controller = controller
        self._theme = getattr(controller, "theme", "light")
        self._current_note_id: Optional[int] = None
        self._loading = False
        self._dirty = False
        self._emitting_notes_update = False
        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(450)
        self._save_timer.timeout.connect(self._persist_current)

        self._build_ui()
        self.apply_theme(self._theme)
        if hasattr(self.controller, "notes_updated"):
            self.controller.notes_updated.connect(self.refresh_notes)
        if hasattr(self.controller, "dictation_interim_updated"):
            self.controller.dictation_interim_updated.connect(self._on_dictation_interim_updated)
        if hasattr(self.controller, "dictation_state_changed"):
            self.controller.dictation_state_changed.connect(self._on_dictation_state)
        if hasattr(self.controller, "dictation_completed"):
            self.controller.dictation_completed.connect(self._on_dictation_completed)
        self.refresh_notes()

    def _build_ui(self) -> None:
        self.setObjectName("scratchpadPageRoot")
        root = QVBoxLayout(self)
        root.setContentsMargins(32, 24, 32, 22)
        root.setSpacing(14)

        hdr = QHBoxLayout()
        hdr.setSpacing(10)
        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        lbl = QLabel("Scratchpad")
        lbl.setFont(get_ui_font(26, 500))
        title_row.addWidget(lbl)
        self.btn_sp_info = VoxInfoTooltipButton(
            "Quick voice-first notes, drafts, and AI transformations synced with your floating Scratchpad window.",
            theme=self._theme,
            accessible_name="About Scratchpad",
        )
        title_row.addWidget(self.btn_sp_info, 0, Qt.AlignmentFlag.AlignVCenter)
        title_row.addStretch(1)
        hdr.addLayout(title_row, 1)

        self.sw_flow_btn = VoxToggleSwitch("Show in Flow Bar", theme=self._theme)
        self.sw_flow_btn.setChecked(bool(getattr(self.controller.config, "scratchpad_in_flow_bar", True)))
        self.sw_flow_btn.toggled.connect(self._on_flow_btn_toggled)
        hdr.addWidget(self.sw_flow_btn)

        self.btn_pop = QPushButton(" Pop-Out Window")
        self.btn_pop.setObjectName("dawnBtn")
        self.btn_pop.setIconSize(QSize(13, 13))
        self.btn_pop.setFixedHeight(32)
        self.btn_pop.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_pop.clicked.connect(
            lambda: self.controller.open_scratchpad_requested.emit()
            if hasattr(self.controller, "open_scratchpad_requested")
            else None
        )
        hdr.addWidget(self.btn_pop)
        root.addLayout(hdr)

        split = QSplitter(Qt.Orientation.Horizontal)
        split.setChildrenCollapsible(False)
        split.setHandleWidth(10)

        left_card = QFrame()
        left_card.setObjectName("spCard")
        left_card.setMinimumWidth(250)
        left_card.setMaximumWidth(330)
        ll = QVBoxLayout(left_card)
        ll.setContentsMargins(12, 12, 12, 12)
        ll.setSpacing(10)
        top_l = QHBoxLayout()
        top_l.setSpacing(6)
        self.txt_search = QLineEdit()
        self.txt_search.setObjectName("spSearchInput")
        self.txt_search.setPlaceholderText("Search notes...")
        self.txt_search.setClearButtonEnabled(True)
        self.txt_search.setFixedHeight(32)
        self._sp_search_action = self.txt_search.addAction(
            get_icon("search", "#64748B", 13), QLineEdit.ActionPosition.LeadingPosition
        )
        self.txt_search.textChanged.connect(self.refresh_notes)
        self.btn_new = QPushButton(" New")
        self.btn_new.setObjectName("dawnBtn")
        self.btn_new.setIconSize(QSize(13, 13))
        self.btn_new.setFixedHeight(32)
        self.btn_new.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_new.clicked.connect(self._create_note)
        top_l.addWidget(self.txt_search, 1)
        top_l.addWidget(self.btn_new)
        ll.addLayout(top_l)

        self.notes_list = QListWidget()
        self.notes_list.setObjectName("spNotesList")
        self.notes_list.setSpacing(2)
        self.notes_list.setIconSize(QSize(13, 13))
        self.notes_list.currentItemChanged.connect(self._on_note_selected)
        ll.addWidget(self.notes_list, 1)
        split.addWidget(left_card)

        right_card = QFrame()
        right_card.setObjectName("spCard")
        rl = QVBoxLayout(right_card)
        rl.setContentsMargins(22, 18, 22, 16)
        rl.setSpacing(10)

        t_row = QHBoxLayout()
        t_row.setSpacing(6)
        self.txt_title = QLineEdit()
        self.txt_title.setObjectName("spTitleInput")
        self.txt_title.setPlaceholderText("Note title...")
        self.txt_title.setFont(get_ui_font(18, 600))
        self.txt_title.textChanged.connect(lambda: self._schedule_save())
        t_row.addWidget(self.txt_title, 1)

        self.btn_pin = QPushButton(" Pin")
        self.btn_pin.setObjectName("spActionBtn")
        self.btn_pin.setIconSize(QSize(13, 13))
        self.btn_pin.setFixedHeight(30)
        self.btn_pin.setCheckable(True)
        self.btn_pin.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_pin.clicked.connect(self._toggle_pin)
        t_row.addWidget(self.btn_pin)

        self.btn_dictate = QPushButton(" Dictate")
        self.btn_dictate.setObjectName("dawnBtn")
        self.btn_dictate.setIconSize(QSize(13, 13))
        self.btn_dictate.setFixedHeight(30)
        self.btn_dictate.setCheckable(True)
        self.btn_dictate.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_dictate.setToolTip("Voice dictate directly into this Scratchpad note")
        self.btn_dictate.setAccessibleName("Dictate into Scratchpad")
        self.btn_dictate.clicked.connect(self._toggle_dictation_into_note)
        t_row.addWidget(self.btn_dictate)

        self.btn_transform = QPushButton(" AI Transform")
        self.btn_transform.setObjectName("spActionBtn")
        self.btn_transform.setIconSize(QSize(13, 13))
        self.btn_transform.setFixedHeight(30)
        self.btn_transform.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_transform.clicked.connect(self._show_transform_menu)
        t_row.addWidget(self.btn_transform)

        self.btn_del_note = QPushButton("")
        self.btn_del_note.setObjectName("spDangerIconBtn")
        self.btn_del_note.setIconSize(QSize(14, 14))
        self.btn_del_note.setFixedSize(30, 30)
        self.btn_del_note.setToolTip("Delete note")
        self.btn_del_note.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_del_note.clicked.connect(self._delete_current)
        t_row.addWidget(self.btn_del_note)
        rl.addLayout(t_row)

        div = QFrame()
        div.setObjectName("spDivider")
        div.setFixedHeight(1)
        rl.addWidget(div)

        self.lbl_live_interim = QLabel("")
        self.lbl_live_interim.setVisible(False)
        self.lbl_live_interim.setWordWrap(True)
        self.lbl_live_interim.setStyleSheet("color: #64748B; font-style: italic; font-size: 12px; padding: 2px 4px;")
        rl.addWidget(self.lbl_live_interim)

        self.editor = QTextEdit()
        self.editor.setObjectName("spEditor")
        self.editor.setPlaceholderText("Write or dictate notes here...")
        self.editor.setFont(get_ui_font(14, 400))
        self.editor.textChanged.connect(lambda: self._schedule_save())
        rl.addWidget(self.editor, 1)
        split.addWidget(right_card)
        split.setSizes([275, 740])
        root.addWidget(split, 1)

    def _on_flow_btn_toggled(self, checked: bool) -> None:
        self.controller.config.scratchpad_in_flow_bar = checked
        self.controller.config.save()

    def refresh_notes(self) -> None:
        if getattr(self, "_emitting_notes_update", False):
            return
        notes = self.controller.db.list_notes(search_query=self.txt_search.text().strip())
        valid_ids = {int(n["id"]) for n in notes}
        if self._current_note_id is not None and int(self._current_note_id) not in valid_ids and not self.txt_search.text().strip():
            self._current_note_id = None
        t = get_theme_tokens(self._theme)
        self.notes_list.blockSignals(True)
        self.notes_list.clear()
        for n in notes:
            title_txt = str(n.get("title") or "Untitled note").strip()
            item = QListWidgetItem(title_txt)
            if n.get("is_pinned"):
                item.setIcon(get_icon("pin", t["accent"], 12, filled=True))
            item.setData(Qt.ItemDataRole.UserRole, int(n["id"]))
            self.notes_list.addItem(item)
            if int(n["id"]) == self._current_note_id:
                self.notes_list.setCurrentItem(item)
        self.notes_list.blockSignals(False)

        if self._current_note_id is None:
            if self.notes_list.count() > 0:
                self.notes_list.blockSignals(True)
                self.notes_list.setCurrentRow(0)
                self.notes_list.blockSignals(False)
                nid = self.notes_list.item(0).data(Qt.ItemDataRole.UserRole)
                self._load_note(int(nid))
            else:
                self._loading = True
                self.txt_title.clear()
                self.editor.clear()
                self.btn_pin.setChecked(False)
                self._dirty = False
                self._loading = False

    def _flush_save(self) -> None:
        if self._save_timer.isActive():
            self._save_timer.stop()
        if getattr(self, "_dirty", False):
            self._persist_current()

    def _on_note_selected(self, curr: Optional[QListWidgetItem], _prev: Optional[QListWidgetItem]) -> None:
        if curr is not None:
            nid = curr.data(Qt.ItemDataRole.UserRole)
            if nid is not None and int(nid) != (self._current_note_id or -1):
                self._flush_save()
                self._load_note(int(nid))

    def _load_note(self, note_id: int) -> None:
        n = self.controller.db.get_note(note_id)
        if not n:
            return
        self._loading = True
        self._current_note_id = note_id
        self.txt_title.setText(str(n.get("title") or ""))
        content = str(n.get("content") or "")
        if content.lstrip().startswith("<"):
            self.editor.setHtml(content)
        else:
            self.editor.setPlainText(str(n.get("plain_text") or content))
        self.btn_pin.setChecked(bool(n.get("is_pinned")))
        self._dirty = False
        self._loading = False

    def _schedule_save(self) -> None:
        if self._loading:
            return
        if self._current_note_id is None:
            if self.editor.toPlainText().strip() or self.txt_title.text().strip():
                nid = self.controller.db.create_note(
                    self.txt_title.text().strip() or "Untitled note",
                    self.editor.toHtml(),
                    self.editor.toPlainText(),
                )
                self._current_note_id = int(nid)
                self._dirty = True
                self.refresh_notes()
            return
        self._dirty = True
        self._save_timer.start()

    def _persist_current(self) -> None:
        if self._current_note_id is None:
            return
        plain = self.editor.toPlainText()
        html_txt = self.editor.toHtml()
        title = self.txt_title.text().strip() or "Untitled note"
        updated = self.controller.db.update_note(
            self._current_note_id, title=title, content=html_txt, plain_text=plain
        )
        if not updated:
            self._current_note_id = int(
                self.controller.db.create_note(title=title, content=html_txt, plain_text=plain)
            )
        self._dirty = False
        t = get_theme_tokens(self._theme)
        for i in range(self.notes_list.count()):
            it = self.notes_list.item(i)
            if it and it.data(Qt.ItemDataRole.UserRole) == self._current_note_id:
                it.setText(title)
                if self.btn_pin.isChecked():
                    it.setIcon(get_icon("pin", t["accent"], 12, filled=True))
                break
        if hasattr(self.controller, "notes_updated"):
            self._emitting_notes_update = True
            try:
                self.controller.notes_updated.emit()
            finally:
                self._emitting_notes_update = False

    def _create_note(self) -> None:
        self._flush_save()
        nid = self.controller.db.create_note("Untitled note", "", "")
        self._current_note_id = nid
        self.refresh_notes()
        self._load_note(nid)
        if hasattr(self.controller, "notes_updated"):
            self._emitting_notes_update = True
            try:
                self.controller.notes_updated.emit()
            finally:
                self._emitting_notes_update = False

    def _toggle_pin(self) -> None:
        if self._current_note_id is None:
            return
        self.controller.db.update_note(self._current_note_id, is_pinned=1 if self.btn_pin.isChecked() else 0, save_version=False)
        self.refresh_notes()

    def _is_scratchpad_dictation_target(self) -> bool:
        if not self.isVisible() or not self.editor.isVisible():
            return False
        explicit = getattr(self.controller, "_explicit_in_app_widget_ref", None)
        if explicit is not None:
            return explicit is self.editor
        return bool(self.editor.hasFocus())

    def _toggle_dictation_into_note(self) -> None:
        if self._current_note_id is None:
            self._create_note()
        self.editor.setFocus()
        if hasattr(self.controller, "toggle_in_app_dictation"):
            self.controller.toggle_in_app_dictation(self.editor, title="VOX — Scratchpad")
        elif hasattr(self.controller, "toggle_dictation"):
            self.controller.toggle_dictation()

    def _on_dictation_state(self, state: str, _msg: str = "") -> None:
        s = (state or "").strip().lower()
        is_target = self._is_scratchpad_dictation_target()
        t = get_theme_tokens(self._theme)
        if is_target and s in ("starting", "listening", "speaking"):
            self.btn_dictate.blockSignals(True)
            self.btn_dictate.setChecked(True)
            self.btn_dictate.blockSignals(False)
            self.btn_dictate.setIcon(get_icon("stop", t["status_danger"], 12))
            self.btn_dictate.setText(" Stop Dictating")
        elif is_target and s in ("processing", "stopping"):
            self.btn_dictate.blockSignals(True)
            self.btn_dictate.setChecked(False)
            self.btn_dictate.blockSignals(False)
            self.btn_dictate.setIcon(get_icon("mic", t["dawn_btn_text"], 13))
            self.btn_dictate.setText(" Transcribing...")
        else:
            self.btn_dictate.blockSignals(True)
            self.btn_dictate.setChecked(False)
            self.btn_dictate.blockSignals(False)
            self.btn_dictate.setIcon(get_icon("mic", t["dawn_btn_text"], 13))
            self.btn_dictate.setText(" Dictate")
            self.lbl_live_interim.setText("")
            self.lbl_live_interim.setVisible(False)

    def _on_dictation_interim_updated(self, provisional: str, stable: str) -> None:
        if not self._is_scratchpad_dictation_target():
            self.lbl_live_interim.setText("")
            self.lbl_live_interim.setVisible(False)
            return
        combined = " ".join(x for x in (stable.strip(), provisional.strip()) if x).strip()
        if combined:
            self.lbl_live_interim.setText(f"Live: {combined}")
            self.lbl_live_interim.setVisible(True)
        else:
            self.lbl_live_interim.setText("")
            self.lbl_live_interim.setVisible(False)

    def _on_dictation_completed(self, text: str, _target: str = "", method: str = "") -> None:
        self.lbl_live_interim.setText("")
        self.lbl_live_interim.setVisible(False)
        if not self._is_scratchpad_dictation_target():
            return
        if text and text.strip() and "in_app" not in (method or ""):
            current = self.editor.toPlainText()
            tail = current[-max(40, len(text) + 10) :] if current else ""
            if text.strip() not in tail:
                self.editor.insertPlainText(text + " ")
        self._schedule_save()

    def hideEvent(self, event) -> None:
        self._flush_save()
        if hasattr(self.controller, "clear_in_app_dictation_target"):
            self.controller.clear_in_app_dictation_target(self.editor)
        super().hideEvent(event)

    def _show_transform_menu(self) -> None:
        if self._current_note_id is None:
            return
        menu = QMenu(self)
        for label, inst in (
            ("Polish", "polish"),
            ("Bullets", "bullets"),
            ("Action Items", "action_items"),
            ("Email Draft", "email"),
            ("Concise Cleanup", "cleanup"),
        ):
            act = menu.addAction(label)
            act.triggered.connect(lambda _=False, i=inst: self._apply_ai(i))
        menu.exec(self.btn_transform.mapToGlobal(self.btn_transform.rect().bottomLeft()))

    def _apply_ai(self, instruction: str) -> None:
        raw = self.editor.toPlainText().strip()
        if not raw:
            return
        out = self.controller.transform_text(raw, instruction=instruction)
        if out:
            self.editor.setPlainText(out)
            self._persist_current()
            self.status_toast.emit("Transformed", f"Updated note with '{instruction}'.")

    def _delete_current(self) -> None:
        if self._current_note_id is None:
            return
        if self._save_timer.isActive():
            self._save_timer.stop()
        self._dirty = False
        self.controller.db.delete_note(self._current_note_id)
        self._current_note_id = None
        self._loading = True
        self.txt_title.clear()
        self.editor.clear()
        self._loading = False
        self.refresh_notes()
        if hasattr(self.controller, "notes_updated"):
            self._emitting_notes_update = True
            try:
                self.controller.notes_updated.emit()
            finally:
                self._emitting_notes_update = False

    def apply_theme(self, theme_name: str) -> None:
        self._theme = "dark" if (theme_name or "").lower() == "dark" else "light"
        t = get_theme_tokens(self._theme)
        self.sw_flow_btn.set_theme(self._theme)
        if hasattr(self, "btn_sp_info"):
            self.btn_sp_info.set_theme(self._theme)
        if hasattr(self, "btn_pop"):
            self.btn_pop.setIcon(get_icon("external_link", t["dawn_btn_text"], 13))
        if hasattr(self, "btn_new"):
            self.btn_new.setIcon(get_icon("plus", t["dawn_btn_text"], 13))
        if hasattr(self, "_sp_search_action"):
            self._sp_search_action.setIcon(get_icon("search", t["text_muted"], 13))
        if hasattr(self, "btn_pin"):
            self.btn_pin.setIcon(get_icon("pin", t["accent"] if self.btn_pin.isChecked() else t["text_secondary"], 13))
        if hasattr(self, "btn_dictate"):
            self.btn_dictate.setIcon(get_icon("mic", t["dawn_btn_text"], 13))
        if hasattr(self, "btn_transform"):
            self.btn_transform.setIcon(get_icon("sparkles", t["accent"], 13))
        if hasattr(self, "btn_del_note"):
            self.btn_del_note.setIcon(get_icon("trash", t["text_muted"], 14))
        self.setStyleSheet(
            f"""
            QWidget#scratchpadPageRoot {{ background-color: {t['bg']}; color: {t['text']}; }}
            QLabel {{ background: transparent; border: none; color: {t['text']}; }}
            QLabel#spMuted {{ color: {t['text_muted']}; font-size: 12px; }}
            QFrame#spCard {{
                background-color: {t['surface']};
                border: 1px solid {t['outline_variant']};
                border-radius: 14px;
            }}
            QFrame#spDivider {{
                background-color: {t['outline_variant']};
                border: none;
            }}
            QLineEdit#spSearchInput {{
                background-color: {t['surface_container']};
                color: {t['text_primary']};
                border: 1px solid {t['outline_variant']};
                border-radius: 16px;
                padding: 4px 10px;
                font-size: 12.5px;
            }}
            QLineEdit#spSearchInput:focus {{
                background-color: {t['surface']};
                border: 1.5px solid {t['input_focus_border']};
            }}
            QListWidget#spNotesList {{
                background-color: transparent;
                border: none;
                outline: none;
                color: {t['text_primary']};
                font-size: 13px;
            }}
            QListWidget#spNotesList::item {{
                padding: 9px 12px;
                border-radius: 10px;
                color: {t['text_primary']};
                font-weight: 500;
            }}
            QListWidget#spNotesList::item:hover {{
                background-color: {t['surface_hover']};
            }}
            QListWidget#spNotesList::item:selected {{
                background-color: {t['accent_dawn']};
                color: {t['accent_dawn_text']};
                font-weight: 600;
            }}
            QLineEdit#spTitleInput {{
                background-color: transparent;
                color: {t['text_primary']};
                border: none;
                padding: 4px 2px;
                font-size: 18px;
                font-weight: 600;
            }}
            QTextEdit#spEditor {{
                background-color: transparent;
                color: {t['text_primary']};
                border: none;
                padding: 6px 2px;
                font-size: 14px;
            }}
            QPushButton#spActionBtn {{
                background-color: {t['surface_container']};
                color: {t['text_secondary']};
                border: 1px solid transparent;
                border-radius: 8px;
                padding: 4px 11px;
                font-size: 12px;
                font-weight: 500;
            }}
            QPushButton#spActionBtn:hover {{
                background-color: {t['surface_container_high']};
                color: {t['text_primary']};
            }}
            QPushButton#spActionBtn:checked {{
                background-color: {t['accent_dawn']};
                color: {t['accent_dawn_text']};
                border-color: {t['dawn_btn_border']};
                font-weight: 600;
            }}
            QPushButton#spDangerIconBtn {{
                background-color: transparent;
                border: 1px solid transparent;
                border-radius: 8px;
                padding: 0px;
            }}
            QPushButton#spDangerIconBtn:hover {{
                background-color: {t['status_danger_bg']};
            }}
            QPushButton#dawnBtn {{
                background-color: {t['dawn_btn_bg']};
                color: {t['dawn_btn_text']};
                border: 1px solid {t['dawn_btn_border']};
                border-radius: 9px;
                padding: 5px 12px;
                font-size: 12px;
                font-weight: 600;
            }}
            QPushButton#dawnBtn:hover {{
                background-color: {t['accent_dawn_hover']};
            }}
            {get_scrollbar_qss(self._theme)}
            """
        )

    set_theme = apply_theme


# ==============================================================================
# 6. INSIGHTS PAGE (Real SQLite Analytics & Painted Charts)
# ==============================================================================
class DailyWordsChartWidget(QWidget):
    """Material 3 custom-painted 14-day dictation volume chart with gridlines and value labels."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._series: List[Dict[str, Any]] = []
        self._theme = "light"
        self.setMinimumHeight(196)

    def set_data(self, series: List[Dict[str, Any]], theme: str) -> None:
        self._series = list(series or [])
        self._theme = theme
        self.update()

    def paintEvent(self, _event: Any) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        t = get_theme_tokens(self._theme)
        rect = self.rect().adjusted(42, 22, -14, -28)
        if not self._series:
            p.setFont(get_ui_font(12, 400))
            p.setPen(QColor(t["text_muted"]))
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "Dictate your first entries to populate 14-day analytics.")
            return

        max_words = max([int(d.get("words") or 0) for d in self._series] + [10])
        # Horizontal subtle M3 gridlines + Y-axis labels
        grid_pen = QPen(QColor(t["outline_variant"]), 1.0, Qt.PenStyle.DashLine)
        p.setFont(get_ui_font(10, 500))
        for frac in (0.0, 0.5, 1.0):
            gy = rect.bottom() - rect.height() * frac
            p.setPen(grid_pen)
            p.drawLine(int(rect.left()), int(gy), int(rect.right()), int(gy))
            val_lbl = str(int(round(max_words * frac)))
            p.setPen(QColor(t["text_dim"]))
            p.drawText(
                QRectF(0, gy - 8, rect.left() - 8, 16),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                val_lbl,
            )

        n = len(self._series)
        slot_w = rect.width() / max(1, n)
        bar_w = max(10.0, min(30.0, slot_w * 0.54))
        bar_color = QColor(t["accent"])
        idle_bar = QColor(t["outline_variant"])

        for i, item in enumerate(self._series):
            words = int(item.get("words") or 0)
            frac = min(1.0, words / float(max_words))
            bh = max(6.0, rect.height() * frac) if words > 0 else 3.0
            bx = rect.left() + (i * slot_w) + (slot_w - bar_w) / 2.0
            by = rect.bottom() - bh
            path = QPainterPath()
            path.addRoundedRect(QRectF(bx, by, bar_w, bh), 5.0, 5.0)
            p.fillPath(path, QBrush(bar_color if words > 0 else idle_bar))

            if words > 0:
                p.setFont(get_ui_font(10, 600))
                p.setPen(QColor(t["text_secondary"]))
                p.drawText(
                    QRectF(bx - 8, by - 17, bar_w + 16, 15),
                    Qt.AlignmentFlag.AlignCenter,
                    str(words),
                )

            date_lbl = str(item.get("date") or "")[-5:]
            p.setFont(get_ui_font(10, 500))
            p.setPen(QColor(t["text_dim"]))
            p.drawText(
                QRectF(bx - 8, rect.bottom() + 6, bar_w + 16, 18),
                Qt.AlignmentFlag.AlignCenter,
                date_lbl,
            )


class InsightsPage(QWidget):
    """Productivity analytics combining Voice Dictation + Meeting Intelligence local metrics."""

    def __init__(self, controller: AppController, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.controller = controller
        self._theme = getattr(controller, "theme", "light")
        self._build_ui()
        self.apply_theme(self._theme)
        self.controller.history_updated.connect(self.refresh)
        self.controller.meeting_saved_and_transcribed.connect(self._on_meeting_saved_refresh)
        self.refresh()

    def _on_meeting_saved_refresh(self, *args: Any) -> None:
        try:
            self.refresh()
        except Exception:
            pass

    def _build_ui(self) -> None:
        self.setObjectName("insightsPageRoot")
        root = QVBoxLayout(self)
        root.setContentsMargins(32, 24, 32, 22)
        root.setSpacing(14)

        hdr = QHBoxLayout()
        hdr.setSpacing(8)
        lbl = QLabel("Insights")
        lbl.setFont(get_ui_font(26, 500))
        hdr.addWidget(lbl)
        self.btn_ins_info = VoxInfoTooltipButton(
            "Local speech velocity, words spoken, time saved, and meeting action tracking.",
            theme=self._theme,
            accessible_name="About Insights",
        )
        hdr.addWidget(self.btn_ins_info, 0, Qt.AlignmentFlag.AlignVCenter)
        hdr.addStretch(1)
        root.addLayout(hdr)

        kpi_grid = QGridLayout()
        kpi_grid.setSpacing(12)
        self._m_words = self._add_stat(kpi_grid, 0, 0, "TOTAL WORDS DICTATED", "0")
        self._m_wpm = self._add_stat(kpi_grid, 0, 1, "AVERAGE / PEAK WPM", "0 / 0")
        self._m_saved = self._add_stat(kpi_grid, 0, 2, "ESTIMATED TIME SAVED", "0 min")
        self._m_meetings = self._add_stat(kpi_grid, 1, 0, "COMPLETED MEETINGS", "0")
        self._m_actions = self._add_stat(kpi_grid, 1, 1, "OPEN ACTION ITEMS", "0")
        self._m_decisions = self._add_stat(kpi_grid, 1, 2, "CONFIRMED DECISIONS", "0")
        root.addLayout(kpi_grid)

        chart_card = QFrame()
        chart_card.setObjectName("insCard")
        cl = QVBoxLayout(chart_card)
        cl.setContentsMargins(18, 16, 18, 14)
        cl.setSpacing(8)
        ct = QLabel("14-Day Dictation Output")
        ct.setStyleSheet("font-size: 14px; font-weight: 600;")
        cl.addWidget(ct)
        self.chart = DailyWordsChartWidget(chart_card)
        cl.addWidget(self.chart)
        root.addWidget(chart_card)

        apps_card = QFrame()
        apps_card.setObjectName("insCard")
        al = QVBoxLayout(apps_card)
        al.setContentsMargins(18, 16, 18, 16)
        al.setSpacing(10)
        at = QLabel("Top Applications Dictated Into")
        at.setStyleSheet("font-size: 14px; font-weight: 600;")
        al.addWidget(at)
        self.apps_bars_lay = QVBoxLayout()
        self.apps_bars_lay.setContentsMargins(0, 0, 0, 0)
        self.apps_bars_lay.setSpacing(8)
        al.addLayout(self.apps_bars_lay)
        self.lbl_top_apps = QLabel("No app usage recorded yet.")
        self.lbl_top_apps.setObjectName("insMuted")
        self.lbl_top_apps.setWordWrap(True)
        al.addWidget(self.lbl_top_apps)
        root.addWidget(apps_card)
        root.addStretch(1)

    def _add_stat(self, grid: QGridLayout, r: int, c: int, title: str, val: str) -> QLabel:
        card = QFrame()
        card.setObjectName("insCard")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(18, 14, 18, 14)
        lay.setSpacing(4)
        lt = QLabel(title)
        lt.setObjectName("insMuted")
        lt.setStyleSheet("font-size: 10px; font-weight: 700; letter-spacing: 0.08em;")
        lv = QLabel(val)
        lv.setStyleSheet("font-size: 22px; font-weight: 600;")
        lay.addWidget(lt)
        lay.addWidget(lv)
        grid.addWidget(card, r, c)
        return lv

    def refresh(self) -> None:
        ds = self.controller.db.get_dictation_stats()
        ms = self.controller.db.get_analytics_summary()

        self._m_words.setText(f"{int(ds.get('total_words', 0)):,}")
        self._m_wpm.setText(f"{int(round(ds.get('avg_wpm', 0)))} / {int(round(ds.get('peak_wpm', 0)))}")
        mins = float(ds.get("minutes_saved", 0.0))
        self._m_saved.setText(f"{int(round(mins))} min" if mins < 120 else f"{mins / 60.0:.1f} hr")
        self._m_meetings.setText(str(int(ms.get("total_meetings", 0))))
        self._m_actions.setText(str(int(ms.get("open_action_items", 0))))
        self._m_decisions.setText(str(int(ms.get("confirmed_decisions", 0))))

        self.chart.set_data(ds.get("daily_series", []), self._theme)
        top_apps = ds.get("top_apps") or []
        while self.apps_bars_lay.count():
            it = self.apps_bars_lay.takeAt(0)
            w = it.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()
        if top_apps:
            t = get_theme_tokens(self._theme)
            parts = [f"{a.get('app')} ({a.get('words', 0)} words, {a.get('count', 0)}x)" for a in top_apps[:6]]
            self.lbl_top_apps.setText("  ·  ".join(parts))
            self.lbl_top_apps.setVisible(False)
            max_w = max([int(a.get("words") or 0) for a in top_apps[:6]] + [1])
            for a in top_apps[:6]:
                row_w = QWidget()
                rl = QHBoxLayout(row_w)
                rl.setContentsMargins(0, 0, 0, 0)
                rl.setSpacing(12)
                app_name = str(a.get("app") or "Unknown")
                w_cnt = int(a.get("words") or 0)
                uses = int(a.get("count") or 0)
                lbl_a = QLabel(app_name)
                lbl_a.setFixedWidth(160)
                lbl_a.setStyleSheet(f"font-size: 12.5px; font-weight: 500; color: {t['text_primary']};")
                rl.addWidget(lbl_a)

                bar = QProgressBar()
                bar.setFixedHeight(8)
                bar.setTextVisible(False)
                bar.setRange(0, max_w)
                bar.setValue(w_cnt)
                bar.setStyleSheet(
                    f"QProgressBar {{ background: {t['surface_container']}; border: none; border-radius: 4px; }} "
                    f"QProgressBar::chunk {{ background: {t['accent']}; border-radius: 4px; }}"
                )
                rl.addWidget(bar, 1)

                lbl_v = QLabel(f"{w_cnt:,} words · {uses}×")
                lbl_v.setFixedWidth(115)
                lbl_v.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                lbl_v.setStyleSheet(f"font-size: 11.5px; font-weight: 600; color: {t['text_secondary']};")
                rl.addWidget(lbl_v)
                self.apps_bars_lay.addWidget(row_w)
        else:
            self.lbl_top_apps.setText("Dictate into Teams, Outlook, or VS Code to see per-app distribution.")
            self.lbl_top_apps.setVisible(True)

    def apply_theme(self, theme_name: str) -> None:
        self._theme = "dark" if (theme_name or "").lower() == "dark" else "light"
        t = get_theme_tokens(self._theme)
        if hasattr(self, "btn_ins_info"):
            self.btn_ins_info.set_theme(self._theme)
        self.setStyleSheet(
            f"""
            QWidget#insightsPageRoot {{ background-color: {t['bg']}; color: {t['text']}; }}
            QLabel {{ background: transparent; border: none; color: {t['text']}; }}
            QLabel#insMuted {{ color: {t['text_muted']}; font-size: 12px; }}
            QFrame#insCard {{
                background-color: {t['surface']};
                border: 1px solid {t['outline_variant']};
                border-radius: 14px;
            }}
            {get_scrollbar_qss(self._theme)}
            """
        )
        self.refresh()

    set_theme = apply_theme
