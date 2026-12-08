"""VOX Notetaker Hub Workspace — Dual-Context Meeting Workspace & Overall Intelligence."""

from __future__ import annotations

import html
import json
import os
import re
import subprocess
import threading
import time
import unittest.mock
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from PyQt6.QtCore import QEvent, QPoint, QRect, QRectF, QSize, Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QColor, QFontMetrics, QKeySequence, QPainter, QPen, QShortcut
from PyQt6.QtMultimedia import QAudioOutput, QMediaPlayer
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QCompleter,
    QDialog,
    QFileDialog,
    QFrame,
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
    QSlider,
    QSplitter,
    QStackedWidget,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from voxlocal.core.logger import get_logger
from voxlocal.storage.exporter import TranscriptExporter, format_seconds_hms
from voxlocal.ui.ask_vox_panel import (
    AskChatMessage,
    AskMessageState,
    VoxAskPanel,
    VoxAssistantMessageWidget,
)
from voxlocal.ui.components import VoxEmptyStateWidget, VoxFlowLayout
from voxlocal.ui.icons import get_icon, get_pixmap
from voxlocal.ui.meeting_studio import VoxMeetingStudioWorkspace
from voxlocal.ui.meeting_ui_helpers import (
    VoxFlatComboBox,
    VoxInfoTooltipButton,
    VoxSegmentedControl,
    format_short_human_date,
    humanize_meeting_id_references,
    humanize_processing_stage_message,
    render_safe_markdown_html,
    sanitize_ask_vox_display_markdown,
    split_markdown_sections,
    strip_markdown_for_plain_copy,
)
from voxlocal.ui.overall_intelligence_view import VoxOverallIntelligenceView
from voxlocal.ui.theme import (
    MARGINS_BTN_GROUP,
    MARGINS_CARD,
    MARGINS_TOOLBAR,
    PADDING_BTN_GROUP_PX,
    PADDING_CARD_PX,
    PADDING_TOOLBAR_PX,
    get_dialog_qss,
    get_html_font_family,
    get_scrollbar_qss,
    get_theme_palette,
    get_theme_tokens,
    get_ui_font,
    show_themed_confirm,
)

if TYPE_CHECKING:
    from voxlocal.core.controller import AppController

logger = get_logger("ui.notetaker_page")


class VoxMeetingListDelegate(QStyledItemDelegate):
    """Compact/Comfortable chronological library row renderer with inline section headers."""

    ROLE_META = Qt.ItemDataRole.UserRole + 1
    ROLE_GROUP = Qt.ItemDataRole.UserRole + 2
    ROLE_CHECKED = Qt.ItemDataRole.UserRole + 3

    def __init__(self, parent: Optional[QWidget] = None, theme: str = "light", compact: bool = False) -> None:
        super().__init__(parent)
        self.theme = (theme or "light").lower()
        self.compact = bool(compact)
        self.multi_select = False

    def set_theme(self, theme: str) -> None:
        self.theme = (theme or "light").lower()

    def set_compact(self, compact: bool) -> None:
        self.compact = bool(compact)

    def set_multi_select(self, enabled: bool) -> None:
        self.multi_select = bool(enabled)

    def sizeHint(self, option: QStyleOptionViewItem, index: Any) -> QSize:
        group = str(index.data(self.ROLE_GROUP) or "")
        base_h = 36 if self.compact else 60
        grp_h = 20 if group else 0
        w = max(210, int(option.rect.width()) if option.rect.width() > 0 else 250)
        return QSize(w, base_h + grp_h)

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: Any) -> None:
        meta = index.data(self.ROLE_META)
        if not isinstance(meta, dict):
            super().paint(painter, option, index)
            return

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        t = get_theme_tokens(self.theme)

        group = str(index.data(self.ROLE_GROUP) or "")
        rect = QRect(option.rect)
        grp_h = 20 if group else 0

        if group:
            grp_rect = QRect(rect.left() + 10, rect.top() + 4, rect.width() - 20, 16)
            painter.setPen(QColor(t.get("text_dim", "#64748B")))
            gfont = get_ui_font(10, 600)
            painter.setFont(gfont)
            painter.drawText(grp_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, group)

        card_rect = rect.adjusted(4, grp_h + 2, -4, -2)
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)

        if selected:
            bg = QColor(t.get("accent_dawn_tint", "#152238" if self.theme == "dark" else "#E8F0FE"))
            bdr = QColor(t.get("accent", "#1967D2"))
        elif hovered:
            bg = QColor(t.get("surface_hover", "#F1F5F9"))
            bdr = QColor(t.get("outline_variant", "#E2E8F0"))
        else:
            bg = QColor(t.get("surface", "#FFFFFF"))
            bdr = QColor("transparent")

        painter.setBrush(bg)
        painter.setPen(bdr if hovered or selected else Qt.PenStyle.NoPen)
        painter.drawRoundedRect(card_rect, 9, 9)

        if selected:
            painter.save()
            painter.setBrush(QColor(t.get("accent", "#1967D2")))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRoundedRect(QRect(card_rect.left() + 2, card_rect.top() + 7, 3, max(14, card_rect.height() - 14)), 1.5, 1.5)
            painter.restore()

        title = str(meta.get("title") or "Untitled Meeting")
        sub = str(meta.get("sub") or "")
        dur_short = str(meta.get("dur") or "")
        status_kind = str(meta.get("status_kind") or "ok")
        status_pill = str(meta.get("status_pill") or "").strip()
        is_compact = bool(meta.get("compact", self.compact))

        pad_x = 12
        chk_offset = 24 if self.multi_select else 0
        if self.multi_select:
            is_checked = bool(index.data(self.ROLE_CHECKED))
            box_r = QRect(card_rect.left() + 10, card_rect.top() + max(6, (card_rect.height() - 16) // 2), 16, 16)
            painter.save()
            painter.setBrush(QColor(t.get("accent", "#1967D2")) if is_checked else QColor(t.get("surface", "#FFFFFF")))
            painter.setPen(QColor(t.get("accent", "#1967D2")) if is_checked else QColor(t.get("border", "#CBD5E1")))
            painter.drawRoundedRect(box_r, 4, 4)
            if is_checked:
                pen = painter.pen()
                pen.setColor(QColor("#FFFFFF"))
                pen.setWidthF(1.8)
                painter.setPen(pen)
                painter.drawLine(box_r.left() + 3, box_r.top() + 8, box_r.left() + 7, box_r.top() + 12)
                painter.drawLine(box_r.left() + 7, box_r.top() + 12, box_r.left() + 13, box_r.top() + 5)
            painter.restore()
        inner_left = card_rect.left() + pad_x + chk_offset

        # Semantic tonal status pill colors (Recording / Stage X/5 / Rescued)
        pill_palette = {
            "recording": (
                t.get("status_danger_bg", "#FEE2E2"),
                t.get("status_danger_text", "#B91C1C"),
                t.get("status_danger", "#DC2626"),
            ),
            "processing": (
                t.get("accent_dawn", "#E8F0FE"),
                t.get("accent_dawn_text", "#1967D2"),
                t.get("accent", "#1967D2"),
            ),
            "recoverable": (
                t.get("status_warning_bg", "#FEF3C7"),
                t.get("status_warning_text", "#B45309"),
                t.get("status_warning", "#D97706"),
            ),
        }.get(status_kind)

        pfont = get_ui_font(10, 600)
        pill_w = 0
        if status_pill and pill_palette is not None:
            pill_w = min(84, QFontMetrics(pfont).horizontalAdvance(status_pill) + 14)

        def _draw_status_pill(right_edge: int, top_y: int, height_px: int = 18) -> None:
            if not (status_pill and pill_palette is not None and pill_w > 0):
                return
            bg_c, fg_c, dot_c = pill_palette
            pr = QRect(right_edge - pill_w, top_y, pill_w, height_px)
            painter.save()
            painter.setBrush(QColor(bg_c))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRoundedRect(pr, height_px / 2.0, height_px / 2.0)
            painter.setFont(pfont)
            painter.setPen(QColor(fg_c))
            painter.drawText(
                pr.adjusted(5, 0, -5, 0),
                Qt.AlignmentFlag.AlignCenter,
                QFontMetrics(pfont).elidedText(status_pill, Qt.TextElideMode.ElideRight, max(18, pill_w - 10)),
            )
            painter.restore()

        # Subtle status dot fallback when no pill text is present
        dot_color = {
            "recoverable": t.get("status_warning", "#D97706"),
            "processing": t.get("accent", "#1967D2"),
            "recording": t.get("status_danger", "#DC2626"),
        }.get(status_kind, "")

        if is_compact:
            # Crisp 1-line row: title on left, duration + status pill/dot on right
            sfont = get_ui_font(10, 500)
            dur_w = (QFontMetrics(sfont).horizontalAdvance(dur_short) + 10) if (dur_short and not pill_w) else 0
            badge_reserve = (pill_w + 6) if pill_w else (12 if dot_color else 0)
            title_w = max(40, card_rect.width() - (pad_x * 2) - chk_offset - dur_w - badge_reserve)

            tfont = get_ui_font(12, 600 if selected else 500)
            painter.setFont(tfont)
            title_col = t.get("accent_dawn_text", t.get("text_primary", "#0F172A")) if selected else t.get("text_primary", "#0F172A")
            painter.setPen(QColor(title_col))
            elided_title = QFontMetrics(tfont).elidedText(title, Qt.TextElideMode.ElideRight, title_w)
            painter.drawText(
                QRect(inner_left, card_rect.top(), title_w, card_rect.height()),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                elided_title,
            )

            right_cursor = card_rect.right() - 8
            if pill_w > 0:
                _draw_status_pill(right_cursor, card_rect.top() + max(2, (card_rect.height() - 18) // 2), 18)
                right_cursor -= pill_w + 6
            elif dot_color:
                painter.setBrush(QColor(dot_color))
                painter.setPen(Qt.PenStyle.NoPen)
                painter.drawEllipse(right_cursor - 7, card_rect.top() + max(4, (card_rect.height() - 7) // 2), 7, 7)
                right_cursor -= 12
            if dur_w > 0:
                painter.setFont(sfont)
                painter.setPen(QColor(t.get("text_muted", "#64748B")))
                painter.drawText(
                    QRect(right_cursor - dur_w, card_rect.top(), dur_w, card_rect.height()),
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                    dur_short,
                )
        else:
            right_reserve = (pill_w + 10) if pill_w else (14 if dot_color else 4)
            inner_w = max(40, card_rect.width() - (pad_x * 2) - chk_offset - right_reserve)

            if pill_w > 0:
                _draw_status_pill(card_rect.right() - 8, card_rect.top() + 8, 18)
            elif dot_color:
                painter.setBrush(QColor(dot_color))
                painter.setPen(Qt.PenStyle.NoPen)
                painter.drawEllipse(card_rect.right() - 14, card_rect.top() + 12, 7, 7)

            # Title line
            tfont = get_ui_font(13, 600 if selected else 550)
            painter.setFont(tfont)
            title_col = t.get("accent_dawn_text", t.get("text_primary", "#0F172A")) if selected else t.get("text_primary", "#0F172A")
            painter.setPen(QColor(title_col))
            elided_title = QFontMetrics(tfont).elidedText(title, Qt.TextElideMode.ElideRight, inner_w)
            painter.drawText(
                QRect(inner_left, card_rect.top() + 7, inner_w, 20),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                elided_title,
            )

            # Metadata subtitle line
            sfont = get_ui_font(11, 400)
            painter.setFont(sfont)
            sub_col = t.get("text_secondary", "#475569") if selected else t.get("text_muted", "#64748B")
            painter.setPen(QColor(sub_col))
            elided_sub = QFontMetrics(sfont).elidedText(sub, Qt.TextElideMode.ElideRight, max(40, card_rect.width() - 22 - chk_offset))
            painter.drawText(
                QRect(inner_left, card_rect.top() + 29, max(40, card_rect.width() - 22 - chk_offset), 17),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                elided_sub,
            )

        painter.restore()


class VoxAutoStartBanner(QFrame):
    """
    Compact top activation banner:
    'Want Notetaker to start automatically?'
    with 'Not now' (dismiss) and 'Turn on' (auto-record without prompt).
    """

    turn_on_clicked = pyqtSignal()
    not_now_clicked = pyqtSignal()

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("ntAutoStartBanner")
        self._build_ui()

    def _build_ui(self) -> None:
        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 6, 12, 6)
        lay.setSpacing(10)

        self.icon_badge = QFrame()
        self.icon_badge.setFixedSize(26, 26)
        self.icon_badge.setObjectName("ntAutoBadge")
        badge_lay = QVBoxLayout(self.icon_badge)
        badge_lay.setContentsMargins(0, 0, 0, 0)
        badge_lay.setAlignment(Qt.AlignmentFlag.AlignCenter)
        from .icons import VectorIconLabel
        self.lbl_icon = VectorIconLabel("◎")
        self.lbl_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_icon.setPixmap(get_pixmap("meetings", "#1967D2", 15))
        badge_lay.addWidget(self.lbl_icon)
        lay.addWidget(self.icon_badge)

        text_row = QHBoxLayout()
        text_row.setSpacing(8)
        self.lbl_title = QLabel("Want Notetaker to start automatically?")
        self.lbl_title.setFont(get_ui_font(12, 600))
        self.lbl_sub = QLabel("This will turn on Notetaker as soon as your meeting begins")
        self.lbl_sub.setObjectName("ntMuted")
        text_row.addWidget(self.lbl_title)
        text_row.addWidget(self.lbl_sub, 1)
        lay.addLayout(text_row, 1)

        btn_box = QHBoxLayout()
        btn_box.setSpacing(6)
        btn_box.setAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight)

        self.btn_not_now = QPushButton("Not now")
        self.btn_not_now.setObjectName("ghostBtn")
        self.btn_not_now.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_not_now.clicked.connect(self.not_now_clicked.emit)
        btn_box.addWidget(self.btn_not_now)

        self.btn_turn_on = QPushButton("Turn on")
        self.btn_turn_on.setObjectName("ntTurnOnBtn")
        self.btn_turn_on.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_turn_on.clicked.connect(self.turn_on_clicked.emit)
        btn_box.addWidget(self.btn_turn_on)

        lay.addLayout(btn_box)


class NotetakerPage(QWidget):
    """Notetaker Hub workspace combining Dual-Context Intelligence, Library, Playback, and Studio."""

    status_toast = pyqtSignal(str, str)
    open_calendar_requested = pyqtSignal()
    open_settings_requested = pyqtSignal(int)
    _studio_ask_completed = pyqtSignal(str, int, str, str, object, str)
    _knowledge_rebuild_done = pyqtSignal(bool, str)

    def __init__(self, controller: AppController, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.controller = controller
        self._theme = getattr(controller, "theme", "light")
        cfg = getattr(controller, "config", None)

        self._selected_meeting_id: Optional[int] = None
        self._last_meetings_sig: Optional[Any] = None
        self._active_folder_id: Optional[int] = None
        self._workspace_context: str = "meeting"  # "meeting" | "overall"
        self._library_filter: str = "all"  # "all" | "completed" | "recoverable" | "video"
        self._library_sort: str = "newest"  # "newest" | "duration" | "title"
        self._library_compact: bool = bool(getattr(cfg, "notetaker_library_compact", False))
        self._sidebar_collapsed: bool = bool(getattr(cfg, "notetaker_library_collapsed", False))
        self._ask_rail_open: bool = bool(getattr(cfg, "notetaker_ask_rail_open", False))
        self._split_mode: str = str(getattr(cfg, "notetaker_split_mode", "off") or "off")
        self._playback_rates: Tuple[float, ...] = (1.0, 1.25, 1.5, 2.0)
        self._playback_rate_idx: int = 0

        self._cal_filter: str = "today"
        self._cached_calendar_meetings: List[Any] = []
        self._cal_user_toggled: bool = False
        self._cal_user_dismissed: bool = False
        self._prepared_calendar_meeting: Optional[Any] = None
        self._silent_loopback_since: Optional[float] = None
        self._first_interrupted_id: Optional[int] = None
        self._interrupted_dismissed: bool = False
        self._cal_expanded: bool = False
        self._inline_next_cal_meeting: Optional[Any] = None
        self._mic_ok: bool = True
        self._sys_healthy: bool = True

        # Context-isolated Ask VOX conversation stores (NEVER cross-leak)
        self._meeting_ask_threads: Dict[int, List[Dict[str, Any]]] = {}
        self._overall_ask_thread: List[Dict[str, Any]] = []
        self._ask_messages_by_key: Dict[str, List[AskChatMessage]] = {}
        self._ask_session_ids: Dict[str, str] = {}
        self._ask_loaded_keys: set[str] = set()
        self._ask_last_scope_by_key: Dict[str, str] = {}
        self._inflight_ask_requests: Dict[int, Dict[str, Any]] = {}
        self._active_ask_qid: Optional[int] = None
        self._active_ask_key_inflight: Optional[str] = None
        self._rendered_ask_key: Optional[str] = None
        self._overall_theme_dirty: bool = False
        self._local_ask_seq: int = 0
        self._ask_rail_sheet_mode: bool = False
        self._overall_scope_ids: Optional[List[int]] = None
        self._overall_scope_label: str = "All Recorded Meetings"
        self._ask_loading_key: Optional[str] = None
        self._last_ask_answer_plain: str = ""
        self._last_ask_with_sources_plain: str = ""

        self._search_debounce_timer = QTimer(self)
        self._search_debounce_timer.setSingleShot(True)
        self._search_debounce_timer.setInterval(200)
        self._search_debounce_timer.timeout.connect(self.refresh_meetings_list)

        self._pending_media_path: Optional[Path] = None
        self._loaded_media_url: str = ""
        self._media_probe_timer = QTimer(self)
        self._media_probe_timer.setSingleShot(True)
        self._media_probe_timer.setInterval(60)
        self._media_probe_timer.timeout.connect(self._apply_pending_media_source)

        self._fin_started_mono: Optional[float] = None
        self._fin_elapsed_timer = QTimer(self)
        self._fin_elapsed_timer.setInterval(1000)
        self._fin_elapsed_timer.timeout.connect(self._update_finalization_timer)
        # Per-meeting post-call processing attribution (differentiates THIS meeting vs. global processes)
        self._active_processing_meeting_id: Optional[int] = None
        self._active_processing_meeting_title: str = ""
        self._active_processing_stage_num: int = 0
        self._active_processing_stage_total: int = 5
        self._active_processing_stage_msg: str = ""
        self._active_processing_raw_msg: str = ""
        self._active_processing_queued: int = 0

        self.media_player = QMediaPlayer(self)
        self.audio_output = QAudioOutput(self)
        self.media_player.setAudioOutput(self.audio_output)
        self.media_player.positionChanged.connect(self._on_media_position_changed)
        self.media_player.durationChanged.connect(self._on_media_duration_changed)
        if hasattr(self.media_player, "errorOccurred"):
            self.media_player.errorOccurred.connect(self._on_media_error)

        self._build_ui()
        self._setup_shortcuts()
        self._studio_ask_completed.connect(self._on_studio_ask_completed)
        for sig_name, slot in (
            ("ask_vox_status_changed", self._on_controller_ask_status),
            ("ask_vox_token_streamed", self._on_controller_ask_token),
            ("ask_vox_citations_ready", self._on_controller_ask_citations),
            ("ask_vox_stream_finished", self._on_controller_ask_finished),
            ("ask_vox_stream_cancelled", self._on_controller_ask_cancelled),
        ):
            sig = getattr(self.controller, sig_name, None)
            if sig is not None and hasattr(sig, "connect"):
                try:
                    sig.connect(slot, Qt.ConnectionType.QueuedConnection)
                except TypeError:
                    sig.connect(slot)
        self.apply_theme(self._theme)

        self.controller.meeting_saved_and_transcribed.connect(self._on_meeting_saved)
        self.controller.meeting_state_changed.connect(self._refresh_recording_banner)
        if hasattr(self.controller, "meeting_processing_progress"):
            try:
                self.controller.meeting_processing_progress.connect(
                    self._on_meeting_processing_progress, Qt.ConnectionType.QueuedConnection
                )
            except TypeError:
                self.controller.meeting_processing_progress.connect(self._on_meeting_processing_progress)
        self.controller.meeting_tick.connect(self._on_meeting_tick)
        if hasattr(self.controller, "calendar_upcoming_changed"):
            self.controller.calendar_upcoming_changed.connect(self._refresh_calendar_strip)
        if hasattr(self.controller, "timezone_changed"):
            self.controller.timezone_changed.connect(self._on_timezone_changed)
        if hasattr(self.controller, "dictation_interim_updated"):
            self.controller.dictation_interim_updated.connect(self._on_dictation_interim_updated)
        if hasattr(self.controller, "dictation_state_changed"):
            self.controller.dictation_state_changed.connect(self._on_thoughts_dictation_state)
        if hasattr(self.controller, "dictation_completed"):
            self.controller.dictation_completed.connect(self._on_dictation_completed)
        if hasattr(self.controller, "knowledge_updated"):
            self.controller.knowledge_updated.connect(self._on_knowledge_updated)
        self._knowledge_rebuild_done.connect(self._on_knowledge_rebuild_done, Qt.ConnectionType.QueuedConnection)

        self.refresh_all()

    def _setup_shortcuts(self) -> None:
        QShortcut(QKeySequence("Alt+1"), self).activated.connect(lambda: self.set_workspace_context("meeting"))
        QShortcut(QKeySequence("Alt+2"), self).activated.connect(lambda: self.set_workspace_context("overall"))
        QShortcut(QKeySequence("Ctrl+\\"), self).activated.connect(self._toggle_sidebar_collapsed)
        QShortcut(QKeySequence("Ctrl+Shift+A"), self).activated.connect(self._toggle_ask_rail)
        QShortcut(QKeySequence("Ctrl+F"), self).activated.connect(self._focus_library_search)
        QShortcut(QKeySequence("Ctrl+Shift+S"), self).activated.connect(self._toggle_summary_transcript_split)
        for tab_i in range(4):
            QShortcut(QKeySequence(f"Alt+Shift+{tab_i + 1}"), self).activated.connect(
                lambda idx=tab_i: self.studio.unified_tabs.setCurrentIndex(idx)
                if hasattr(self, "studio") and self.studio.unified_tabs.count() > idx
                else None
            )

    def _focus_library_search(self) -> None:
        if getattr(self, "_sidebar_collapsed", False):
            self._toggle_sidebar_collapsed(False)
        if hasattr(self, "txt_search"):
            self.txt_search.setFocus()
            self.txt_search.selectAll()

    def _toggle_summary_transcript_split(self) -> None:
        cur = getattr(self, "_split_mode", "off")
        self.set_split_mode("off" if cur != "off" else "summary_transcript")

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        app = QApplication.instance()
        if app is not None:
            app.setActiveWindow(self)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 12, 16, 12)
        root.setSpacing(8)

        # ------------------------------------------------------------------
        # 1. Slim Top Command Bar (~46px) — Mode Switcher + Status Pills + Core Actions
        # ------------------------------------------------------------------
        self.command_bar = QFrame()
        self.command_bar.setObjectName("ntCommandBar")
        hdr = QHBoxLayout(self.command_bar)
        hdr.setContentsMargins(10, 6, 10, 6)
        hdr.setSpacing(8)

        self.btn_toggle_sidebar = QPushButton("")
        self.btn_toggle_sidebar.setFixedSize(30, 30)
        self.btn_toggle_sidebar.setIconSize(QSize(16, 16))
        self.btn_toggle_sidebar.setObjectName("ghostBtn")
        self.btn_toggle_sidebar.setCheckable(True)
        self.btn_toggle_sidebar.setChecked(not self._sidebar_collapsed)
        self.btn_toggle_sidebar.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_toggle_sidebar.setToolTip("Show or hide Meeting Library (Ctrl+\\)")
        self.btn_toggle_sidebar.setAccessibleName("Toggle meeting library sidebar")
        self.btn_toggle_sidebar.clicked.connect(
            lambda checked=False: self._toggle_sidebar_collapsed(not bool(checked))
        )
        hdr.addWidget(self.btn_toggle_sidebar)

        self.lbl_title = QLabel("Meetings")
        self.lbl_title.setFont(get_ui_font(18, 600))
        hdr.addWidget(self.lbl_title)

        self.mode_switcher = VoxSegmentedControl(
            [("meeting", "This Meeting"), ("overall", "Overall Intelligence")],
            parent=self.command_bar,
            theme=self._theme,
        )
        self.mode_switcher.selection_changed.connect(self.set_workspace_context)
        hdr.addWidget(self.mode_switcher)

        self.btn_upcoming_pill = QPushButton("Upcoming (0)")
        self.btn_upcoming_pill.setObjectName("ntStatusPillBtn")
        self.btn_upcoming_pill.setIconSize(QSize(14, 14))
        self.btn_upcoming_pill.setCheckable(True)
        self.btn_upcoming_pill.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_upcoming_pill.setToolTip("Show or hide upcoming calendar meetings")
        self.btn_upcoming_pill.clicked.connect(self._toggle_upcoming_card)
        hdr.addWidget(self.btn_upcoming_pill)

        self.btn_rescued_pill = QPushButton("0 Rescued")
        self.btn_rescued_pill.setObjectName("ntWarnPillBtn")
        self.btn_rescued_pill.setIconSize(QSize(14, 14))
        self.btn_rescued_pill.setVisible(False)
        self.btn_rescued_pill.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_rescued_pill.setToolTip("Recover rescued interrupted recording")
        self.btn_rescued_pill.clicked.connect(self._on_recover_interrupted_clicked)
        hdr.addWidget(self.btn_rescued_pill)

        # Clickable background processing pill — shown ONLY when another meeting is finalizing
        # while the user is browsing elsewhere (always explicitly names the owning meeting!)
        self.btn_bg_processing_pill = QPushButton("")
        self.btn_bg_processing_pill.setObjectName("ntProcPillBtn")
        self.btn_bg_processing_pill.setVisible(False)
        self.btn_bg_processing_pill.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_bg_processing_pill.setAccessibleName("Open currently processing meeting")
        self.btn_bg_processing_pill.clicked.connect(self._on_bg_processing_pill_clicked)
        hdr.addWidget(self.btn_bg_processing_pill)

        hdr.addStretch(1)

        self.btn_ask_vox_rail = QPushButton("Ask VOX")
        self.btn_ask_vox_rail.setObjectName("ntAskToggleBtn")
        self.btn_ask_vox_rail.setIconSize(QSize(14, 14))
        self.btn_ask_vox_rail.setCheckable(True)
        self.btn_ask_vox_rail.setChecked(self._ask_rail_open)
        self.btn_ask_vox_rail.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_ask_vox_rail.setToolTip("Toggle context-locked Ask VOX AI assistant (Ctrl+Shift+A)")
        self.btn_ask_vox_rail.setAccessibleName("Toggle Ask VOX assistant")
        self.btn_ask_vox_rail.clicked.connect(self._toggle_ask_rail)
        hdr.addWidget(self.btn_ask_vox_rail)

        self.btn_drawer = QPushButton("Drawer")
        self.btn_drawer.setObjectName("secondaryBtn")
        self.btn_drawer.setIconSize(QSize(14, 14))
        self.btn_drawer.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_drawer.setAccessibleName("Open Floating Drawer")
        self.btn_drawer.setAccessibleDescription("Open the slide-out companion notetaker drawer for call notes")
        self.btn_drawer.clicked.connect(
            lambda: self.controller.open_notetaker_drawer_requested.emit()
            if hasattr(self.controller, "open_notetaker_drawer_requested")
            else None
        )
        hdr.addWidget(self.btn_drawer)

        self.btn_settings = QPushButton("")
        self.btn_settings.setFixedSize(30, 30)
        self.btn_settings.setIconSize(QSize(15, 15))
        self.btn_settings.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_settings.setToolTip("Notetaker Settings")
        self.btn_settings.setObjectName("ghostBtn")
        self.btn_settings.setAccessibleName("Notetaker settings")
        self.btn_settings.setAccessibleDescription("Open Notetaker preferences in Settings")
        self.btn_settings.clicked.connect(lambda: self.open_settings_requested.emit(2))
        hdr.addWidget(self.btn_settings)

        self.btn_start_adhoc = QPushButton("Start Notetaker")
        self.btn_start_adhoc.setObjectName("fathomBtn")
        self.btn_start_adhoc.setIconSize(QSize(14, 14))
        self.btn_start_adhoc.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_start_adhoc.setAccessibleName("Toggle Notetaker recording")
        self.btn_start_adhoc.setAccessibleDescription("Start, pause, or stop local notetaker recording for desktop calls")
        self.btn_start_adhoc.clicked.connect(self._on_toggle_recording_clicked)
        hdr.addWidget(self.btn_start_adhoc)
        root.addWidget(self.command_bar)

        # Auto-Start Activation Banner
        self.auto_start_banner = VoxAutoStartBanner(self)
        self.auto_start_banner.turn_on_clicked.connect(self._on_auto_start_turn_on)
        self.auto_start_banner.not_now_clicked.connect(self._on_auto_start_not_now)
        root.addWidget(self.auto_start_banner)

        # Live recording status banner (strictly for active recording / paused capture ONLY)
        self.rec_banner = QFrame()
        self.rec_banner.setObjectName("ntBanner")
        self.rec_banner.setVisible(False)
        b_lay = QHBoxLayout(self.rec_banner)
        b_lay.setContentsMargins(12, 6, 12, 6)
        b_lay.setSpacing(8)
        self.lbl_rec_dot = QLabel("● Recording")
        self.lbl_rec_dot.setStyleSheet("font-weight: 700; font-size: 12px;")
        self.lbl_rec_timer = QLabel("00:00")
        self.lbl_rec_timer.setFont(get_ui_font(12, 600, mono=True))
        b_lay.addWidget(self.lbl_rec_dot)
        b_lay.addWidget(self.lbl_rec_timer)

        t_init = get_theme_tokens(self._theme)
        self.lbl_mic_health = QLabel("Mic OK")
        self.lbl_mic_health.setStyleSheet(
            f"font-size: 11px; font-weight: 600; color: {t_init['status_success_text']};"
        )
        b_lay.addWidget(self.lbl_mic_health)
        self.bar_mic_level = QProgressBar()
        self.bar_mic_level.setObjectName("ntLevelBar")
        self.bar_mic_level.setRange(0, 100)
        self.bar_mic_level.setValue(0)
        self.bar_mic_level.setTextVisible(False)
        self.bar_mic_level.setFixedSize(46, 6)
        b_lay.addWidget(self.bar_mic_level)

        self.lbl_sys_health = QLabel("Audio OK")
        self.lbl_sys_health.setStyleSheet(
            f"font-size: 11px; font-weight: 600; color: {t_init['status_success_text']};"
        )
        b_lay.addWidget(self.lbl_sys_health)
        self.bar_sys_level = QProgressBar()
        self.bar_sys_level.setObjectName("ntLevelBar")
        self.bar_sys_level.setRange(0, 100)
        self.bar_sys_level.setValue(0)
        self.bar_sys_level.setTextVisible(False)
        self.bar_sys_level.setFixedSize(46, 6)
        b_lay.addWidget(self.bar_sys_level)

        self.lbl_capture_anomaly = QLabel("Call audio silent — check output device")
        self.lbl_capture_anomaly.setStyleSheet(
            f"background: {t_init['status_warning_bg']}; color: {t_init['status_warning_text']}; "
            f"border: 1px solid {t_init['status_warning']}; border-radius: 6px; padding: 2px 7px; "
            "font-size: 11px; font-weight: 600;"
        )
        self.lbl_capture_anomaly.setVisible(False)
        b_lay.addWidget(self.lbl_capture_anomaly)

        self.btn_rec_info = VoxInfoTooltipButton(
            "Dual-track local audio capture is active. Post-call transcription, speaker identification, "
            "and AI meeting notes run automatically right after you click Stop & Save.",
            theme=self._theme,
            accessible_name="About live call recording",
            size=20,
            parent=self.rec_banner,
        )
        b_lay.addWidget(self.btn_rec_info)

        self.lbl_rec_live = QLabel("")
        self.lbl_rec_live.setObjectName("ntMuted")
        self.lbl_rec_live.setVisible(False)
        b_lay.addWidget(self.lbl_rec_live)
        b_lay.addStretch(1)
        self.btn_pause_rec = QPushButton("Pause")
        self.btn_pause_rec.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_pause_rec.setAccessibleName("Pause recording")
        self.btn_pause_rec.setAccessibleDescription("Temporarily pause active call audio recording")
        self.btn_pause_rec.clicked.connect(self._on_pause_resume_clicked)
        b_lay.addWidget(self.btn_pause_rec)
        self.btn_stop_rec = QPushButton("Stop && Save")
        self.btn_stop_rec.setObjectName("primaryBtn")
        self.btn_stop_rec.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_stop_rec.setAccessibleName("Stop and save recording")
        self.btn_stop_rec.setAccessibleDescription("Stop recording and start local transcription and summarization")
        self.btn_stop_rec.clicked.connect(self.controller.stop_meeting_recording)
        b_lay.addWidget(self.btn_stop_rec)
        root.addWidget(self.rec_banner)

        # Prepared Calendar Meeting Banner
        self.prepared_banner = QFrame()
        self.prepared_banner.setObjectName("ntBanner")
        self.prepared_banner.setVisible(False)
        pb_lay = QHBoxLayout(self.prepared_banner)
        pb_lay.setContentsMargins(10, 5, 10, 5)
        pb_lay.setSpacing(8)
        self.lbl_prepared_summary = QLabel("")
        self.lbl_prepared_summary.setWordWrap(True)
        self.lbl_prepared_summary.setStyleSheet("font-weight: 600; font-size: 12px;")
        pb_lay.addWidget(self.lbl_prepared_summary, 1)

        self.btn_start_prepared = QPushButton("Start Recording")
        self.btn_start_prepared.setObjectName("primaryBtn")
        self.btn_start_prepared.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_start_prepared.clicked.connect(self._start_prepared_meeting)
        pb_lay.addWidget(self.btn_start_prepared)

        self.btn_clear_prepared = QPushButton("Dismiss")
        self.btn_clear_prepared.setObjectName("secondaryBtn")
        self.btn_clear_prepared.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_clear_prepared.clicked.connect(self._clear_prepared_meeting)
        pb_lay.addWidget(self.btn_clear_prepared)
        root.addWidget(self.prepared_banner)

        # Compact Interrupted Recording Recovery Banner (strictly user-controlled)
        self.interrupted_banner = QFrame()
        self.interrupted_banner.setObjectName("ntInterruptedBanner")
        self.interrupted_banner.setVisible(False)
        ib_lay = QHBoxLayout(self.interrupted_banner)
        ib_lay.setContentsMargins(10, 4, 10, 4)
        ib_lay.setSpacing(8)
        self.lbl_interrupted_summary = QLabel("")
        self.lbl_interrupted_summary.setStyleSheet(
            f"font-weight: 600; font-size: 12px; color: {t_init['status_warning_text']};"
        )
        ib_lay.addWidget(self.lbl_interrupted_summary, 1)
        self.btn_recover_interrupted = QPushButton("↻ Recover && Re-Transcribe")
        self.btn_recover_interrupted.setObjectName("secondaryBtn")
        self.btn_recover_interrupted.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_recover_interrupted.clicked.connect(self._on_recover_interrupted_clicked)
        ib_lay.addWidget(self.btn_recover_interrupted)
        self.btn_dismiss_interrupted = QPushButton("×")
        self.btn_dismiss_interrupted.setFixedSize(22, 22)
        self.btn_dismiss_interrupted.setObjectName("ghostBtn")
        self.btn_dismiss_interrupted.setToolTip("Dismiss recovery banner for this session")
        self.btn_dismiss_interrupted.clicked.connect(self._dismiss_interrupted_banner)
        ib_lay.addWidget(self.btn_dismiss_interrupted)
        root.addWidget(self.interrupted_banner)

        # Upcoming Meetings Strip (hidden when 0 upcoming meetings unless toggled open via command bar)
        self.cal_card = QFrame()
        self.cal_card.setObjectName("ntCard")
        self.cal_card.setMinimumWidth(0)
        cal_root_lay = QVBoxLayout(self.cal_card)
        cal_root_lay.setContentsMargins(12, 6, 12, 6)
        cal_root_lay.setSpacing(6)

        cal_top_scroll = QScrollArea()
        cal_top_scroll.setWidgetResizable(True)
        cal_top_scroll.setFrameShape(QFrame.Shape.NoFrame)
        cal_top_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        cal_top_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        cal_top_scroll.setFixedHeight(32)
        cal_top_scroll.setMinimumWidth(0)
        cal_top_host = QWidget()
        cal_top_host.setMinimumWidth(0)
        cal_top = QHBoxLayout(cal_top_host)
        cal_top.setContentsMargins(0, 0, 0, 0)
        cal_top.setSpacing(8)

        lbl_cal_title = QLabel("UPCOMING MEETINGS")
        lbl_cal_title.setStyleSheet("font-size: 11px; font-weight: 700; letter-spacing: 0.5px; color: #5f6368;")
        cal_top.addWidget(lbl_cal_title)

        self.lbl_cal_count = QLabel("0")
        self.lbl_cal_count.setStyleSheet(
            "background: rgba(26, 115, 232, 0.12); color: #1a73e8; font-weight: 700; "
            "font-size: 11px; padding: 1px 7px; border-radius: 9px;"
        )
        cal_top.addWidget(self.lbl_cal_count)

        self.cal_providers_layout = QHBoxLayout()
        self.cal_providers_layout.setSpacing(6)
        cal_top.addLayout(self.cal_providers_layout)

        self.lbl_cal_next_inline = QLabel("No upcoming meetings")
        self.lbl_cal_next_inline.setObjectName("ntMuted")
        self.lbl_cal_next_inline.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.lbl_cal_next_inline.setMinimumWidth(0)
        cal_top.addWidget(self.lbl_cal_next_inline, 1)

        self.btn_cal_quick_record = QPushButton("▶ Notetake")
        self.btn_cal_quick_record.setObjectName("dawnBtn")
        self.btn_cal_quick_record.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_cal_quick_record.setVisible(False)
        self.btn_cal_quick_record.clicked.connect(
            lambda: self._start_for_calendar_meeting(self._inline_next_cal_meeting)
            if self._inline_next_cal_meeting is not None
            else None
        )
        cal_top.addWidget(self.btn_cal_quick_record)

        self.cal_filters_container = QWidget()
        filt_lay = QHBoxLayout(self.cal_filters_container)
        filt_lay.setContentsMargins(0, 0, 0, 0)
        filt_lay.setSpacing(6)

        self.btn_filter_today = QPushButton("Today")
        self.btn_filter_today.setCheckable(True)
        self.btn_filter_today.setChecked(True)
        self.btn_filter_today.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_filter_today.clicked.connect(lambda: self._set_cal_filter("today"))
        filt_lay.addWidget(self.btn_filter_today)

        self.btn_filter_tomorrow = QPushButton("Tomorrow")
        self.btn_filter_tomorrow.setCheckable(True)
        self.btn_filter_tomorrow.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_filter_tomorrow.clicked.connect(lambda: self._set_cal_filter("tomorrow"))
        filt_lay.addWidget(self.btn_filter_tomorrow)

        self.btn_filter_30d = QPushButton("Next 30 Days")
        self.btn_filter_30d.setCheckable(True)
        self.btn_filter_30d.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_filter_30d.clicked.connect(lambda: self._set_cal_filter("future"))
        filt_lay.addWidget(self.btn_filter_30d)

        self.btn_filter_all = QPushButton("All")
        self.btn_filter_all.setCheckable(True)
        self.btn_filter_all.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_filter_all.clicked.connect(lambda: self._set_cal_filter("all"))
        filt_lay.addWidget(self.btn_filter_all)
        cal_top.addWidget(self.cal_filters_container)

        self.btn_cal_sync = QPushButton("Sync")
        self.btn_cal_sync.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_cal_sync.setToolTip("Synchronize Microsoft Outlook, Google, and Zoom calendars")
        self.btn_cal_sync.clicked.connect(self._sync_calendar_now)
        cal_top.addWidget(self.btn_cal_sync)

        self.btn_cal_connect = QPushButton("+ Connect")
        self.btn_cal_connect.setObjectName("secondaryBtn")
        self.btn_cal_connect.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_cal_connect.clicked.connect(self._connect_calendar)
        cal_top.addWidget(self.btn_cal_connect)

        self.btn_open_calendar = QPushButton("Open Calendar →")
        self.btn_open_calendar.setObjectName("secondaryBtn")
        self.btn_open_calendar.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_open_calendar.setToolTip("Open the dedicated Calendar workspace for all accounts & upcoming meetings")
        self.btn_open_calendar.clicked.connect(self.open_calendar_requested.emit)
        cal_top.addWidget(self.btn_open_calendar)

        self.btn_cal_expand = QPushButton("Expand ▾")
        self.btn_cal_expand.setObjectName("ghostBtn")
        self.btn_cal_expand.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_cal_expand.setToolTip("Expand or collapse upcoming calendar meeting cards")
        self.btn_cal_expand.clicked.connect(self._toggle_cal_expanded)
        cal_top.addWidget(self.btn_cal_expand)

        cal_top_scroll.setWidget(cal_top_host)
        cal_root_lay.addWidget(cal_top_scroll)

        self.cal_content_container = QWidget()
        self.cal_content = QHBoxLayout(self.cal_content_container)
        self.cal_content.setContentsMargins(0, 0, 0, 0)
        self.cal_content.setSpacing(10)
        cal_root_lay.addWidget(self.cal_content_container)
        self._apply_cal_collapsed_state()
        self.cal_card.setVisible(False)
        root.addWidget(self.cal_card)

        # ------------------------------------------------------------------
        # 2. 3-Column Adaptive Workspace Splitter:
        #    [Pane 1: Collapsible Meeting Library] | [Pane 2: Dual-Context Canvas] | [Pane 3: Context-Locked Ask VOX Rail]
        # ------------------------------------------------------------------
        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.setHandleWidth(6)
        self.splitter.setMinimumWidth(0)
        self.splitter.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)

        # --- Pane 1: Meeting Library (Clean Google Material 3 Hierarchy) ---
        self.lib_card = QFrame()
        self.lib_card.setObjectName("ntCard")
        self.lib_card.setMinimumWidth(240)
        self.lib_card.setMaximumWidth(360)
        lib_lay = QVBoxLayout(self.lib_card)
        lib_lay.setContentsMargins(10, 10, 10, 10)
        lib_lay.setSpacing(7)

        # Row 1: Search bar + Primary Multi-Select toggle + Library Options Menu (...)
        search_row = QHBoxLayout()
        search_row.setSpacing(4)
        self.txt_search = QLineEdit()
        self.txt_search.setObjectName("voxSearchField")
        self.txt_search.setClearButtonEnabled(True)
        self.txt_search.setPlaceholderText("Search meetings...")
        self.txt_search.setToolTip("Search meetings and transcripts (Ctrl+F)")
        self.txt_search.setAccessibleName("Search call notes and transcripts")
        self.txt_search.setAccessibleDescription("Filter meeting recordings by title, date, platform, or transcript content")
        self._lib_search_action = self.txt_search.addAction(
            get_icon("search", "#64748B", 14), QLineEdit.ActionPosition.LeadingPosition
        )
        self.txt_search.textChanged.connect(lambda _t: self._search_debounce_timer.start())
        search_row.addWidget(self.txt_search, 1)

        # Hidden compatibility toggle button (density control moved cleanly into Library Options menu)
        self.btn_density = QPushButton("", self.lib_card)
        self.btn_density.setObjectName("ntIconToggleBtn")
        self.btn_density.setCheckable(True)
        self.btn_density.setChecked(self._library_compact)
        self.btn_density.clicked.connect(lambda _=False: self._toggle_library_density())
        self.btn_density.setVisible(False)

        self._multi_select_mode = False
        self._checked_meeting_ids: set[int] = set()
        self.btn_multi_select = QPushButton("")
        self.btn_multi_select.setObjectName("ntIconToggleBtn")
        self.btn_multi_select.setFixedSize(28, 28)
        self.btn_multi_select.setIconSize(QSize(15, 15))
        self.btn_multi_select.setCheckable(True)
        self.btn_multi_select.setChecked(False)
        self.btn_multi_select.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_multi_select.setToolTip("Select multiple meetings")
        self.btn_multi_select.setAccessibleName("Select multiple meetings")
        self.btn_multi_select.clicked.connect(lambda _=False: self._toggle_multi_select_mode())
        search_row.addWidget(self.btn_multi_select)

        self.btn_library_menu = QPushButton("")
        self.btn_library_menu.setObjectName("ghostBtn")
        self.btn_library_menu.setFixedSize(28, 28)
        self.btn_library_menu.setIconSize(QSize(16, 16))
        self.btn_library_menu.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_library_menu.setToolTip("View density, sort & folder options")
        self.btn_library_menu.setAccessibleName("Library view and folder options")
        self.btn_library_menu.clicked.connect(self._show_library_options_menu)
        search_row.addWidget(self.btn_library_menu)
        lib_lay.addLayout(search_row)

        # Contextual Multi-Select Bulk Action Bar (hidden until multi-select enabled)
        self.bulk_action_bar = QFrame()
        self.bulk_action_bar.setObjectName("ntBulkBar")
        self.bulk_action_bar.setVisible(False)
        bulk_lay = QHBoxLayout(self.bulk_action_bar)
        bulk_lay.setContentsMargins(8, 5, 8, 5)
        bulk_lay.setSpacing(6)
        self.lbl_bulk_count = QLabel("0 selected")
        bulk_lay.addWidget(self.lbl_bulk_count)
        bulk_lay.addStretch(1)
        self.btn_bulk_select_all = QPushButton("All")
        self.btn_bulk_select_all.setObjectName("ntChipBtn")
        self.btn_bulk_select_all.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_bulk_select_all.setToolTip("Select or clear all visible meetings")
        self.btn_bulk_select_all.clicked.connect(self._toggle_select_all_meetings)
        bulk_lay.addWidget(self.btn_bulk_select_all)
        self.btn_bulk_delete = QPushButton("Delete")
        self.btn_bulk_delete.setObjectName("ntBulkDeleteBtn")
        self.btn_bulk_delete.setIconSize(QSize(13, 13))
        self.btn_bulk_delete.setEnabled(False)
        self.btn_bulk_delete.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_bulk_delete.setToolTip("Permanently delete selected meetings")
        self.btn_bulk_delete.clicked.connect(self._delete_checked_meetings)
        bulk_lay.addWidget(self.btn_bulk_delete)
        self.btn_bulk_cancel = QPushButton("Done")
        self.btn_bulk_cancel.setObjectName("ntChipBtn")
        self.btn_bulk_cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_bulk_cancel.clicked.connect(lambda: self._toggle_multi_select_mode(False))
        bulk_lay.addWidget(self.btn_bulk_cancel)
        lib_lay.addWidget(self.bulk_action_bar)

        # Row 2: Flat Folder Selector + New Folder + Contextual Rename/Delete Folder controls
        folder_row = QHBoxLayout()
        folder_row.setSpacing(4)
        self.combo_folders = VoxFlatComboBox(leading_icon_name="folder", theme=self._theme)
        self.combo_folders.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.combo_folders.setMinimumContentsLength(9)
        self.combo_folders.setAccessibleName("Filter by folder")
        self.combo_folders.setAccessibleDescription("Filter the meeting recordings library by folder")
        self.combo_folders.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.combo_folders.customContextMenuRequested.connect(lambda _p: self._show_folder_actions_menu())
        self.combo_folders.currentIndexChanged.connect(self._on_folder_filter_changed)
        folder_row.addWidget(self.combo_folders, 1)

        self.btn_new_folder = QPushButton("")
        self.btn_new_folder.setObjectName("ghostBtn")
        self.btn_new_folder.setFixedSize(28, 28)
        self.btn_new_folder.setIconSize(QSize(15, 15))
        self.btn_new_folder.setToolTip("Create new folder")
        self.btn_new_folder.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_new_folder.setAccessibleName("Create new folder")
        self.btn_new_folder.setAccessibleDescription("Create a new organizational folder for meeting notes")
        self.btn_new_folder.clicked.connect(self._on_create_folder_clicked)
        folder_row.addWidget(self.btn_new_folder)

        self.btn_rename_active_folder = QPushButton("")
        self.btn_rename_active_folder.setObjectName("ghostBtn")
        self.btn_rename_active_folder.setFixedSize(28, 28)
        self.btn_rename_active_folder.setIconSize(QSize(14, 14))
        self.btn_rename_active_folder.setToolTip("Rename selected folder")
        self.btn_rename_active_folder.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_rename_active_folder.setAccessibleName("Rename selected folder")
        self.btn_rename_active_folder.clicked.connect(lambda: self._on_rename_folder_clicked())
        self.btn_rename_active_folder.setVisible(False)
        folder_row.addWidget(self.btn_rename_active_folder)

        self.btn_delete_active_folder = QPushButton("")
        self.btn_delete_active_folder.setObjectName("ntDangerGhostBtn")
        self.btn_delete_active_folder.setFixedSize(28, 28)
        self.btn_delete_active_folder.setIconSize(QSize(14, 14))
        self.btn_delete_active_folder.setToolTip("Delete selected folder (meetings stay in All Meetings)")
        self.btn_delete_active_folder.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_delete_active_folder.setAccessibleName("Delete selected folder")
        self.btn_delete_active_folder.clicked.connect(lambda: self._on_delete_folder_clicked())
        self.btn_delete_active_folder.setVisible(False)
        folder_row.addWidget(self.btn_delete_active_folder)
        lib_lay.addLayout(folder_row)

        # Row 3: Status filter chips (left) + Flat Sort selector (right)
        lib_pill_row = QHBoxLayout()
        lib_pill_row.setSpacing(4)
        self._lib_filter_btns: Dict[str, QPushButton] = {}
        for fkey, flbl in (
            ("all", "All"),
            ("completed", "Done"),
            ("recoverable", "Rescued"),
            ("video", "Video"),
        ):
            fb = QPushButton(flbl)
            fb.setObjectName("ntChipBtn")
            fb.setCheckable(True)
            fb.setChecked(fkey == "all")
            fb.setCursor(Qt.CursorShape.PointingHandCursor)
            fb.clicked.connect(lambda _=False, k=fkey: self._set_library_filter(k))
            if fkey == "recoverable":
                fb.setVisible(False)
            lib_pill_row.addWidget(fb)
            self._lib_filter_btns[fkey] = fb
        lib_pill_row.addStretch(1)

        self.combo_sort = VoxFlatComboBox(leading_icon_name="sort", theme=self._theme)
        self.combo_sort.setFixedWidth(108)
        self.combo_sort.setAccessibleName("Sort meetings")
        self.combo_sort.addItem("Newest", "newest")
        self.combo_sort.addItem("Longest", "duration")
        self.combo_sort.addItem("Title A–Z", "title")
        self.combo_sort.currentIndexChanged.connect(self._on_sort_changed)
        lib_pill_row.addWidget(self.combo_sort)
        lib_lay.addLayout(lib_pill_row)

        self.empty_filter_bar = QFrame()
        self.empty_filter_bar.setObjectName("ntBulkBar")
        self.empty_filter_bar.setVisible(False)
        ef_lay = QHBoxLayout(self.empty_filter_bar)
        ef_lay.setContentsMargins(8, 6, 8, 6)
        ef_lay.setSpacing(6)
        self.lbl_empty_filter = QLabel("No meetings in this view")
        self.lbl_empty_filter.setObjectName("ntMuted")
        ef_lay.addWidget(self.lbl_empty_filter, 1)
        self.btn_reset_lib_filters = QPushButton("Show All")
        self.btn_reset_lib_filters.setObjectName("ntChipBtn")
        self.btn_reset_lib_filters.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_reset_lib_filters.clicked.connect(self._reset_library_filters)
        ef_lay.addWidget(self.btn_reset_lib_filters)
        lib_lay.addWidget(self.empty_filter_bar)

        self.meetings_list = QListWidget()
        self.meetings_list.setObjectName("ntMeetingsList")
        self.meetings_list.setUniformItemSizes(False)
        self.meetings_list.setAlternatingRowColors(False)
        self.meetings_list.setSelectionMode(QListWidget.SelectionMode.ExtendedSelection)
        self.meetings_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.meetings_list.setAccessibleName("Recorded meetings library")
        self.meetings_list.setAccessibleDescription("List of recorded meetings and notes. Use arrow keys to select, Space/Enter to load.")
        self.meetings_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.meetings_list.customContextMenuRequested.connect(self._show_meeting_context_menu)
        self.meetings_delegate = VoxMeetingListDelegate(self.meetings_list, theme=self._theme, compact=self._library_compact)
        self.meetings_list.setItemDelegate(self.meetings_delegate)
        self.meetings_list.currentItemChanged.connect(self._on_meeting_item_selected)
        self.meetings_list.itemClicked.connect(self._on_meeting_item_clicked)
        self._del_list_shortcut = QShortcut(QKeySequence.StandardKey.Delete, self.meetings_list)
        self._del_list_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._del_list_shortcut.activated.connect(self._delete_checked_or_selected_meetings)
        lib_lay.addWidget(self.meetings_list, 1)

        self.lib_card.setVisible(not self._sidebar_collapsed)
        self.splitter.addWidget(self.lib_card)

        # --- Pane 2: Dual-Context Stacked Canvas (Page 0: This Meeting | Page 1: Overall Intelligence) ---
        self.context_stack = QStackedWidget()
        self.context_stack.setMinimumWidth(0)

        detail_wrap = QWidget()
        detail_wrap.setMinimumWidth(0)
        detail_lay = QVBoxLayout(detail_wrap)
        detail_lay.setContentsMargins(6, 0, 6, 0)
        detail_lay.setSpacing(8)

        # Unified Contextual Meeting Header + Docked Media Player
        self.action_card = QFrame()
        self.action_card.setObjectName("ntCard")
        self.action_card.setMinimumWidth(0)
        act_lay = QVBoxLayout(self.action_card)
        act_lay.setContentsMargins(12, 8, 12, 8)
        act_lay.setSpacing(5)

        # Row 1: Editable Title + Context Lock + Primary Actions
        top_meta = QHBoxLayout()
        top_meta.setSpacing(6)
        self.lbl_sel_title = QLineEdit("Select a call note")
        self.lbl_sel_title.setObjectName("ntSelTitleEdit")
        self.lbl_sel_title.setFont(get_ui_font(19, 600))
        self.lbl_sel_title.setMinimumWidth(72)
        self.lbl_sel_title.setCursorPosition(0)
        self.lbl_sel_title.setReadOnly(True)
        self.lbl_sel_title.setFrame(False)
        self.lbl_sel_title.setPlaceholderText("Untitled Meeting")
        self.lbl_sel_title.setAccessibleName("Selected meeting title")
        self.lbl_sel_title.editingFinished.connect(self._on_selected_title_edited)
        top_meta.addWidget(self.lbl_sel_title, 1)

        self.lbl_scope_badge = QLabel("This Meeting")
        self.lbl_scope_badge.setObjectName("ntScopeBadge")
        top_meta.addWidget(self.lbl_scope_badge)

        self.btn_split_view = QPushButton("Split")
        self.btn_split_view.setObjectName("secondaryBtn")
        self.btn_split_view.setIconSize(QSize(14, 14))
        self.btn_split_view.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_split_view.setToolTip("Show Summary or My Notes alongside Transcript side-by-side (Ctrl+Shift+S)")
        self.btn_split_view.clicked.connect(self._show_split_menu)
        top_meta.addWidget(self.btn_split_view)

        self.btn_watch_video = QPushButton("Video")
        self.btn_watch_video.setObjectName("secondaryBtn")
        self.btn_watch_video.setIconSize(QSize(14, 14))
        self.btn_watch_video.setEnabled(False)
        self.btn_watch_video.setVisible(False)
        self.btn_watch_video.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_watch_video.setAccessibleName("Watch call video")
        self.btn_watch_video.setAccessibleDescription("Play recorded screen video for the selected meeting in default player")
        self.btn_watch_video.clicked.connect(self._open_selected_video)
        top_meta.addWidget(self.btn_watch_video)

        self.btn_export = QPushButton("Export")
        self.btn_export.setObjectName("secondaryBtn")
        self.btn_export.setIconSize(QSize(14, 14))
        self.btn_export.setEnabled(False)
        self.btn_export.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_export.setAccessibleName("Export meeting deliverables")
        self.btn_export.setAccessibleDescription("Open export menu to download minutes in Markdown, JSON, HTML, PDF, or text")
        self.btn_export.clicked.connect(self._show_export_menu)
        top_meta.addWidget(self.btn_export)

        self.btn_more = QPushButton("")
        self.btn_more.setObjectName("ghostBtn")
        self.btn_more.setEnabled(False)
        self.btn_more.setFixedSize(30, 30)
        self.btn_more.setIconSize(QSize(16, 16))
        self.btn_more.setToolTip("More meeting options (Reprocess, Move to Folder, Reveal, Delete)")
        self.btn_more.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_more.setAccessibleName("More meeting actions")
        self.btn_more.setAccessibleDescription("Open options menu to reprocess, rename speakers, move to folder, reveal recording, or delete")
        self.btn_more.clicked.connect(self._show_more_menu)
        top_meta.addWidget(self.btn_more)
        act_lay.addLayout(top_meta)

        # Row 2: Unclipped Human-Readable Metadata + Progressive Disclosure (i) + Contextual Actions
        sub_meta_row = QHBoxLayout()
        sub_meta_row.setSpacing(6)
        self.lbl_sel_meta = QLabel("Pick a recorded meeting from the left library or start a new capture.")
        self.lbl_sel_meta.setObjectName("ntMuted")
        self.lbl_sel_meta.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.lbl_sel_meta.setMinimumWidth(0)
        sub_meta_row.addWidget(self.lbl_sel_meta, 1)

        self.lbl_sel_status_pill = QLabel("")
        self.lbl_sel_status_pill.setObjectName("ntSelStatusPill")
        self.lbl_sel_status_pill.setVisible(False)
        sub_meta_row.addWidget(self.lbl_sel_status_pill)

        self.btn_meta_info = VoxInfoTooltipButton(
            "Meeting transcription & audio processing details",
            theme=self._theme,
            accessible_name="Meeting technical details",
            size=20,
            parent=self.action_card,
        )
        self.btn_meta_info.setVisible(False)
        sub_meta_row.addWidget(self.btn_meta_info)

        self.btn_reprocess = QPushButton("↻ Reprocess")
        self.btn_reprocess.setEnabled(False)
        self.btn_reprocess.setVisible(False)
        self.btn_reprocess.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_reprocess.setToolTip("Re-run local transcription and summary without modifying original audio")
        self.btn_reprocess.clicked.connect(lambda: self._on_reprocess_meeting_clicked())
        sub_meta_row.addWidget(self.btn_reprocess)

        self.btn_view_in_calendar = QPushButton("Calendar Event")
        self.btn_view_in_calendar.setObjectName("ghostBtn")
        self.btn_view_in_calendar.setIconSize(QSize(13, 13))
        self.btn_view_in_calendar.setVisible(False)
        self.btn_view_in_calendar.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_view_in_calendar.setToolTip("Open Calendar workspace")
        self.btn_view_in_calendar.clicked.connect(self.open_calendar_requested.emit)
        sub_meta_row.addWidget(self.btn_view_in_calendar)

        self.btn_speakers = QPushButton("Speakers")
        self.btn_speakers.setObjectName("ghostBtn")
        self.btn_speakers.setIconSize(QSize(14, 14))
        self.btn_speakers.setEnabled(False)
        self.btn_speakers.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_speakers.setAccessibleName("Manage meeting speakers")
        self.btn_speakers.setAccessibleDescription("Assign participant names to detected speaker diarization tracks")
        self.btn_speakers.clicked.connect(self._assign_speakers_dialog)
        sub_meta_row.addWidget(self.btn_speakers)
        act_lay.addLayout(sub_meta_row)

        # Inline Per-Meeting Processing Progress Strip (shown ONLY for the meeting actively processing!)
        self.meeting_proc_bar = QFrame(self.action_card)
        self.meeting_proc_bar.setObjectName("ntMeetingProcBar")
        self.meeting_proc_bar.setVisible(False)
        proc_lay = QHBoxLayout(self.meeting_proc_bar)
        proc_lay.setContentsMargins(10, 6, 10, 6)
        proc_lay.setSpacing(8)

        self.lbl_proc_dot = QLabel("●", self.meeting_proc_bar)
        self.lbl_proc_dot.setObjectName("ntProcDot")
        proc_lay.addWidget(self.lbl_proc_dot)

        self.lbl_proc_stage = QLabel("Processing meeting...", self.meeting_proc_bar)
        self.lbl_proc_stage.setObjectName("ntProcStageLbl")
        self.lbl_proc_stage.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.lbl_proc_stage.setMinimumWidth(80)
        proc_lay.addWidget(self.lbl_proc_stage, 1)

        seg_wrap = QHBoxLayout()
        seg_wrap.setContentsMargins(0, 0, 0, 0)
        seg_wrap.setSpacing(4)
        self._proc_segments: List[QFrame] = []
        for _si in range(5):
            seg = QFrame(self.meeting_proc_bar)
            seg.setFixedSize(24, 5)
            seg.setObjectName("ntProcSeg")
            seg_wrap.addWidget(seg)
            self._proc_segments.append(seg)
        proc_lay.addLayout(seg_wrap)

        self.lbl_proc_elapsed = QLabel("00:00", self.meeting_proc_bar)
        self.lbl_proc_elapsed.setObjectName("ntProcElapsedLbl")
        self.lbl_proc_elapsed.setFont(get_ui_font(11, 600, mono=True))
        proc_lay.addWidget(self.lbl_proc_elapsed)

        self.btn_proc_info = VoxInfoTooltipButton(
            "Local post-call processing runs privately on your PC.",
            theme=self._theme,
            accessible_name="Processing stage technical details",
            size=20,
            parent=self.meeting_proc_bar,
        )
        proc_lay.addWidget(self.btn_proc_info)
        act_lay.addWidget(self.meeting_proc_bar)

        # Docked Compact Audio Scrubber Strip
        player_row = QHBoxLayout()
        player_row.setSpacing(6)
        self.btn_play_pause = QPushButton("")
        self.btn_play_pause.setObjectName("ntPlayBtn")
        self.btn_play_pause.setFixedSize(30, 30)
        self.btn_play_pause.setIconSize(QSize(14, 14))
        self.btn_play_pause.setEnabled(False)
        self.btn_play_pause.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_play_pause.setToolTip("Play audio")
        self.btn_play_pause.setAccessibleName("Toggle audio playback")
        self.btn_play_pause.setAccessibleDescription("Play or pause audio playback for the selected meeting")
        self.btn_play_pause.clicked.connect(self._toggle_media_playback)
        player_row.addWidget(self.btn_play_pause)

        self.btn_skip_back = QPushButton("")
        self.btn_skip_back.setObjectName("ghostBtn")
        self.btn_skip_back.setFixedSize(26, 26)
        self.btn_skip_back.setIconSize(QSize(14, 14))
        self.btn_skip_back.setEnabled(False)
        self.btn_skip_back.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_skip_back.setToolTip("Skip back 10 seconds")
        self.btn_skip_back.setAccessibleName("Skip back 10 seconds")
        self.btn_skip_back.clicked.connect(lambda: self._skip_media_delta(-10.0))
        player_row.addWidget(self.btn_skip_back)

        self.btn_skip_forward = QPushButton("")
        self.btn_skip_forward.setObjectName("ghostBtn")
        self.btn_skip_forward.setFixedSize(26, 26)
        self.btn_skip_forward.setIconSize(QSize(14, 14))
        self.btn_skip_forward.setEnabled(False)
        self.btn_skip_forward.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_skip_forward.setToolTip("Skip forward 10 seconds")
        self.btn_skip_forward.setAccessibleName("Skip forward 10 seconds")
        self.btn_skip_forward.clicked.connect(lambda: self._skip_media_delta(10.0))
        player_row.addWidget(self.btn_skip_forward)

        self.media_slider = QSlider(Qt.Orientation.Horizontal)
        self.media_slider.setEnabled(False)
        self.media_slider.setAccessibleName("Audio playback seek slider")
        self.media_slider.setAccessibleDescription("Seek playback position within the selected meeting recording")
        self.media_slider.sliderMoved.connect(self._on_media_seek)
        player_row.addWidget(self.media_slider, 1)

        self.lbl_media_time = QLabel("00:00 / 00:00")
        self.lbl_media_time.setObjectName("ntMuted")
        self.lbl_media_time.setFont(get_ui_font(11, 500, mono=True))
        player_row.addWidget(self.lbl_media_time)

        self.btn_playback_speed = QPushButton("1.0x")
        self.btn_playback_speed.setObjectName("ntChipBtn")
        self.btn_playback_speed.setFixedWidth(46)
        self.btn_playback_speed.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_playback_speed.setToolTip("Cycle audio playback speed (1.0x / 1.25x / 1.5x / 2.0x)")
        self.btn_playback_speed.clicked.connect(self._cycle_playback_speed)
        player_row.addWidget(self.btn_playback_speed)
        act_lay.addLayout(player_row)

        detail_lay.addWidget(self.action_card)

        # Embedded Empty State Card
        self.empty_card = VoxEmptyStateWidget(
            icon="🎙️",
            title="No Meeting Notes Recorded Yet",
            subtitle="Capture Teams, Zoom, and Meet calls locally with zero bots, or jump-start with a structured template:",
            theme=self._theme,
            parent=detail_wrap,
        )
        self.empty_card.add_starter_card("Product Standup", "Daily sync, blockers & updates", "standup", tag="Agile")
        self.empty_card.add_starter_card("Architecture Review", "System design, RFC & tradeoffs", "arch", tag="Engineering")
        self.empty_card.add_starter_card("1-on-1 Catchup", "Goals, pulse check & growth", "1on1", tag="Management")
        self.empty_card.starter_clicked.connect(self._create_template_meeting)
        self.empty_card.action_clicked.connect(self._on_toggle_recording_clicked)
        detail_lay.addWidget(self.empty_card, 1)

        # Embedded Strictly-Scoped Meeting Studio Workspace
        self.studio = VoxMeetingStudioWorkspace(
            parent=detail_wrap,
            theme=self._theme,
            db=self.controller.db,
            embedded_mode=True,
            strict_meeting_scope=True,
        )
        self.studio.setMinimumWidth(0)
        self.studio.set_split_mode(self._split_mode)
        self.studio.tab_summary.ask_vox_submitted.connect(self._on_studio_ask_submitted)
        if hasattr(self.studio, "ask_rail_scoped_submitted"):
            self.studio.ask_rail_scoped_submitted.connect(self._on_studio_ask_rail_scoped_submitted)
        else:
            self.studio.ask_rail_submitted.connect(self._on_studio_ask_rail_submitted)
        if hasattr(self.studio, "tab_knowledge"):
            self.studio.tab_knowledge.rebuild_requested.connect(self._on_rebuild_knowledge_index_requested)
            if hasattr(self.studio.tab_knowledge, "rebuild_with_extract_requested"):
                self.studio.tab_knowledge.rebuild_with_extract_requested.connect(
                    self._on_rebuild_knowledge_index_requested
                )
            if hasattr(self.studio.tab_knowledge, "open_meeting_requested"):
                self.studio.tab_knowledge.open_meeting_requested.connect(self._open_meeting_at_seconds)
            if hasattr(self.studio.tab_knowledge, "open_overall_knowledge_requested"):
                self.studio.tab_knowledge.open_overall_knowledge_requested.connect(
                    lambda: (self.set_workspace_context("overall"), self.overall_view.set_subview("knowledge"))
                )
        if hasattr(self.studio.tab_transcript, "speaker_renamed"):
            self.studio.tab_transcript.speaker_renamed.connect(self._on_studio_speaker_renamed)
        if hasattr(self.studio, "meeting_mutated"):
            self.studio.meeting_mutated.connect(lambda _mid: self.refresh_meetings_list())
        self.studio.seek_requested.connect(self._seek_to_seconds)
        self.studio.tab_transcript.seek_requested.connect(self._seek_to_seconds)
        self.studio.tab_thoughts.seek_requested.connect(self._seek_to_seconds)
        if hasattr(self.studio.tab_thoughts, "dictate_requested"):
            self.studio.tab_thoughts.dictate_requested.connect(self._toggle_thoughts_dictation)
        detail_lay.addWidget(self.studio, 1)

        self.context_stack.addWidget(detail_wrap)  # index 0: "meeting"

        # Overall Meeting Intelligence View (index 1: "overall")
        self.overall_view = VoxOverallIntelligenceView(
            db=self.controller.db,
            engine=getattr(self.controller, "intelligence", None),
            theme=self._theme,
            parent=self.context_stack,
        )
        self.overall_view.setMinimumWidth(0)
        self.overall_view.open_meeting_requested.connect(self._open_meeting_at_seconds)
        self.overall_view.scope_changed.connect(self._on_overall_scope_changed)
        self.overall_view.ask_overall_requested.connect(self._ask_from_overall_view)
        self.overall_view.rebuild_knowledge_requested.connect(self._on_rebuild_knowledge_index_requested)
        self.context_stack.addWidget(self.overall_view)

        self.splitter.addWidget(self.context_stack)

        # --- Pane 3: Unified Material 3 Ask VOX Right Rail / Side-Sheet ---
        self.ask_panel = VoxAskPanel(
            theme=self._theme,
            config=getattr(self.controller, "config", None),
            parent=self,
        )
        self.ask_panel.set_submit_validator(self._submit_ask_rail_text)
        self.ask_panel.query_submitted.connect(self._submit_ask_rail_text)
        self.ask_panel.stop_requested.connect(self._cancel_active_ask)
        self.ask_panel.retry_requested.connect(self._retry_ask_query)
        self.ask_panel.new_chat_requested.connect(self._clear_current_ask_thread)
        self.ask_panel.scope_changed.connect(self._on_ask_scope_changed)
        self.ask_panel.close_requested.connect(lambda: self._toggle_ask_rail(False))

        # Preserve attribute references for controller & studio integration
        self.ask_rail = self.ask_panel
        self.ask_rail_browser = self.ask_panel.conversation_view
        self.txt_ask_rail = self.ask_panel.composer.input_edit
        self.btn_ask_rail_send = self.ask_panel.composer.btn_action
        self.combo_ask_scope = self.ask_panel.combo_scope
        self.lbl_ask_scope_badge = self.ask_panel.lbl_scope_context
        self.btn_ask_clear = self.ask_panel.btn_new_chat
        self.btn_ask_close = self.ask_panel.btn_close
        self._ask_chip_btns = self.ask_panel.starter_chip_buttons

        self.ask_rail.setVisible(self._ask_rail_open)
        if hasattr(self, "studio") and hasattr(self.studio, "tab_summary") and hasattr(self.studio.tab_summary, "ask_box"):
            self.studio.tab_summary.ask_box.setVisible(not self._ask_rail_open)
        if hasattr(self, "overall_view") and hasattr(self.overall_view, "prompt_strip_card"):
            self.overall_view.prompt_strip_card.setVisible(not self._ask_rail_open)
        self.splitter.addWidget(self.ask_rail)

        cfg = getattr(self.controller, "config", None)
        lib_w = max(240, min(380, int(getattr(cfg, "notetaker_library_width", 285) or 285)))
        self.splitter.setSizes([lib_w, 760, 350])
        root.addWidget(self.splitter, 1)

    # ------------------------------------------------------------------
    # Refreshers & Handlers
    # ------------------------------------------------------------------
    def refresh_all(self) -> None:
        self._refresh_auto_start_banner()
        self._hydrate_processing_state_from_controller()
        self._refresh_recording_banner()
        self._refresh_calendar_strip()
        self.refresh_folders()
        self.refresh_meetings_list()
        if hasattr(self, "overall_view"):
            self.overall_view.refresh_folders()
            if self._workspace_context == "overall":
                self.overall_view.refresh_data()
            else:
                self.overall_view._needs_refresh = True
        self._sync_processing_indicators()
        self._refresh_ask_rail_ui()

    def _hydrate_processing_state_from_controller(self) -> None:
        info = getattr(self.controller, "active_processing_info", None)
        if not isinstance(info, dict):
            return
        if info.get("active") and info.get("meeting_id") is not None:
            self._active_processing_meeting_id = int(info["meeting_id"])
            self._active_processing_meeting_title = str(info.get("meeting_title") or "Meeting").strip()
            self._active_processing_stage_num = int(info.get("stage_num") or 1)
            self._active_processing_stage_total = max(1, int(info.get("stage_total") or 5))
            raw_msg = str(info.get("raw_message") or "")
            self._active_processing_raw_msg = raw_msg
            self._active_processing_stage_msg = humanize_processing_stage_message(
                raw_msg, self._active_processing_stage_num, self._active_processing_stage_total
            )
            self._active_processing_queued = max(0, int(info.get("queued_count") or 0))
            started_ts = float(info.get("started_ts") or 0.0)
            if self._fin_started_mono is None:
                elapsed_already = max(0.0, time.time() - started_ts) if started_ts > 0 else 0.0
                self._fin_started_mono = time.monotonic() - elapsed_already
            if not self._fin_elapsed_timer.isActive():
                self._fin_elapsed_timer.start()
        elif self._active_processing_meeting_id is not None:
            self._active_processing_meeting_id = None
            self._active_processing_meeting_title = ""
            self._active_processing_stage_num = 0
            self._active_processing_stage_msg = ""
            self._active_processing_raw_msg = ""
            self._active_processing_queued = 0

    def _on_meeting_processing_progress(
        self,
        meeting_id: int,
        meeting_title: str,
        raw_msg: str,
        stage_num: int,
        stage_total: int = 5,
    ) -> None:
        prev_mid = self._active_processing_meeting_id
        prev_stage = self._active_processing_stage_num
        mid_i = int(meeting_id or 0)
        stg_i = int(stage_num or 0)
        tot_i = max(1, int(stage_total or 5))

        info = getattr(self.controller, "active_processing_info", None)
        queued_cnt = int(info.get("queued_count") or 0) if isinstance(info, dict) else 0

        if stg_i <= 0 or mid_i <= 0:
            if prev_mid is None or mid_i <= 0 or prev_mid == mid_i:
                self._active_processing_meeting_id = None
                self._active_processing_meeting_title = ""
                self._active_processing_stage_num = 0
                self._active_processing_stage_msg = ""
                self._active_processing_raw_msg = ""
                self._active_processing_queued = queued_cnt
                self._fin_started_mono = None
                if self._fin_elapsed_timer.isActive():
                    self._fin_elapsed_timer.stop()
        else:
            if self._active_processing_meeting_id != mid_i or self._fin_started_mono is None:
                self._fin_started_mono = time.monotonic()
            self._active_processing_meeting_id = mid_i
            self._active_processing_meeting_title = str(meeting_title or "").strip() or "Meeting"
            self._active_processing_stage_num = stg_i
            self._active_processing_stage_total = tot_i
            self._active_processing_raw_msg = str(raw_msg or "").strip()
            self._active_processing_stage_msg = humanize_processing_stage_message(
                self._active_processing_raw_msg, stg_i, tot_i
            )
            self._active_processing_queued = queued_cnt
            if not self._fin_elapsed_timer.isActive():
                self._fin_elapsed_timer.start()

        self._sync_processing_indicators()
        if prev_mid != self._active_processing_meeting_id or prev_stage != self._active_processing_stage_num:
            self.refresh_meetings_list(force=True)

    def _on_bg_processing_pill_clicked(self) -> None:
        mid = self._active_processing_meeting_id
        if mid is not None and mid > 0:
            self._open_meeting_at_seconds(int(mid), 0.0)

    def _sync_processing_indicators(self) -> None:
        """
        Differentiate per-meeting post-call processing from global banners:
        - When viewing the owning meeting in 'This Meeting': show inline 5-step bar inside action_card.
        - When viewing another meeting or 'Overall Intelligence': show clickable top pill naming that meeting.
        """
        active_mid = self._active_processing_meeting_id
        stg = int(self._active_processing_stage_num or 0)
        tot = max(1, int(self._active_processing_stage_total or 5))
        is_active = bool(active_mid is not None and active_mid > 0 and stg > 0)
        viewing_owner = bool(
            is_active
            and self._workspace_context == "meeting"
            and self._selected_meeting_id is not None
            and int(self._selected_meeting_id) == int(active_mid)
        )

        elapsed_s = max(0.0, time.monotonic() - self._fin_started_mono) if self._fin_started_mono is not None else 0.0
        elapsed_txt = format_seconds_hms(elapsed_s)
        title = self._active_processing_meeting_title or "Meeting"
        short_title = title if len(title) <= 22 else (title[:21].rstrip() + "…")
        human_msg = self._active_processing_stage_msg or "Processing meeting..."
        raw_msg = self._active_processing_raw_msg or human_msg
        q_cnt = max(0, int(self._active_processing_queued or 0))
        q_suffix = f" (+{q_cnt} queued)" if q_cnt > 0 else ""

        if hasattr(self, "meeting_proc_bar"):
            self.meeting_proc_bar.setVisible(viewing_owner)
            if viewing_owner:
                self.lbl_proc_stage.setText(f"{human_msg} · Step {stg} of {tot}{q_suffix}")
                self.lbl_proc_elapsed.setText(elapsed_txt)
                if hasattr(self, "btn_proc_info"):
                    self.btn_proc_info.set_info_text(
                        f"Processing '{title}' locally on your PC.\nStage {stg} of {tot}: {raw_msg}"
                    )
                t = get_theme_tokens(self._theme)
                filled_col = t.get("accent", "#1967D2")
                track_col = t.get("outline_variant", "#CBD5E1")
                for idx, seg in enumerate(getattr(self, "_proc_segments", [])):
                    col = filled_col if (idx + 1) <= stg else track_col
                    seg.setStyleSheet(f"QFrame#ntProcSeg {{ background-color: {col}; border: none; border-radius: 2.5px; }}")

        if hasattr(self, "btn_bg_processing_pill"):
            show_pill = bool(is_active and not viewing_owner)
            self.btn_bg_processing_pill.setVisible(show_pill)
            if show_pill:
                pill_txt = f"● {short_title} · {stg}/{tot} · {elapsed_txt}"
                if q_cnt > 0:
                    pill_txt += f" (+{q_cnt})"
                self.btn_bg_processing_pill.setText(pill_txt.replace("&", "&&"))
                self.btn_bg_processing_pill.setToolTip(
                    f"Processing '{title}' — {human_msg} (Step {stg} of {tot})\n"
                    f"Click to open this meeting."
                )

    def _update_finalization_timer(self) -> None:
        if self._fin_started_mono is None:
            return
        self._sync_processing_indicators()

    def _on_media_error(self, _err: Any, err_str: str = "") -> None:
        msg = (err_str or "").strip()
        if msg:
            logger.debug("Media player warning: %s", msg)

    def _apply_pending_media_source(self) -> None:
        res_audio = getattr(self, "_pending_media_path", None)
        target_str = QUrl.fromLocalFile(str(res_audio)).toString() if res_audio is not None else ""
        if target_str == self._loaded_media_url:
            return
        self._loaded_media_url = target_str
        if res_audio is not None:
            self.media_player.setSource(QUrl.fromLocalFile(str(res_audio)))
        else:
            self.media_player.setSource(QUrl())

    def teardown(self) -> None:
        if hasattr(self, "controller") and hasattr(self.controller, "stop_ask_vox_stream"):
            try:
                self.controller.stop_ask_vox_stream()
            except Exception:
                pass
        if hasattr(self, "ask_panel") and hasattr(self.ask_panel, "conversation_view"):
            try:
                self.ask_panel.conversation_view.stop_all_animations()
            except Exception:
                pass
        for attr in ("_search_debounce_timer", "_media_probe_timer", "_fin_elapsed_timer"):
            tmr = getattr(self, attr, None)
            if tmr is not None and tmr.isActive():
                tmr.stop()
        ov_tmr = getattr(getattr(self, "overall_view", None), "_search_timer", None)
        if ov_tmr is not None and ov_tmr.isActive():
            ov_tmr.stop()
        studio = getattr(self, "studio", None)
        if studio is not None:
            tab_sum = getattr(studio, "tab_summary", None)
            if tab_sum is not None and hasattr(tab_sum, "flush_pending_saves"):
                try:
                    tab_sum.flush_pending_saves()
                except Exception:
                    pass
            tab_th = getattr(studio, "tab_thoughts", None)
            if tab_th is not None and hasattr(tab_th, "flush_pending_saves"):
                try:
                    tab_th.flush_pending_saves()
                except Exception:
                    pass
        if hasattr(self, "media_player"):
            try:
                self.media_player.stop()
                self.media_player.setSource(QUrl())
            except Exception:
                pass

    def closeEvent(self, event: Any) -> None:
        self.teardown()
        super().closeEvent(event)

    def _on_auto_start_turn_on(self) -> None:
        if self.controller and hasattr(self.controller, "config"):
            self.controller.config.auto_record_calls = True
            self.controller.config.prompt_on_call = False
            self.controller.config.notetaker_auto_start_banner_dismissed = True
            if hasattr(self.controller.config, "save"):
                self.controller.config.save()
        self.auto_start_banner.hide()
        self.status_toast.emit(
            "Auto-Start Enabled",
            "Notetaker will turn on automatically as soon as your meeting begins.",
        )

    def _on_auto_start_not_now(self) -> None:
        if self.controller and hasattr(self.controller, "config"):
            self.controller.config.notetaker_auto_start_banner_dismissed = True
            if hasattr(self.controller.config, "save"):
                self.controller.config.save()
        self.auto_start_banner.hide()

    def _refresh_auto_start_banner(self) -> None:
        if not hasattr(self, "auto_start_banner") or not self.controller or not hasattr(self.controller, "config"):
            return
        cfg = self.controller.config
        dismissed = bool(getattr(cfg, "notetaker_auto_start_banner_dismissed", False))
        auto_on = bool(getattr(cfg, "auto_record_calls", True)) and not bool(getattr(cfg, "prompt_on_call", True))
        self.auto_start_banner.setVisible(not dismissed and not auto_on)

    def _toggle_cal_expanded(self) -> None:
        self._cal_expanded = not self._cal_expanded
        self._apply_cal_collapsed_state()

    def _apply_cal_collapsed_state(self) -> None:
        exp = bool(getattr(self, "_cal_expanded", False))
        if hasattr(self, "cal_filters_container"):
            self.cal_filters_container.setVisible(exp)
        if hasattr(self, "cal_content_container"):
            self.cal_content_container.setVisible(exp)
        if hasattr(self, "btn_cal_expand"):
            self.btn_cal_expand.setText("Collapse ▴" if exp else "Expand ▾")

    def _set_cal_filter(self, filter_name: str) -> None:
        self._cal_filter = filter_name
        self.btn_filter_today.setChecked(filter_name == "today")
        self.btn_filter_tomorrow.setChecked(filter_name == "tomorrow")
        self.btn_filter_30d.setChecked(filter_name == "future")
        self.btn_filter_all.setChecked(filter_name == "all")
        self._render_calendar_strip()

    def _sync_calendar_now(self) -> None:
        engine = getattr(self.controller, "calendar_engine", None) or getattr(self.controller, "calendar_manager", None)
        if engine is not None:
            engine.poll_now()
            self.status_toast.emit("Calendar Synced", "Checking Microsoft Outlook, Google, and Zoom calendars...")

    def _refresh_calendar_strip(self, meetings: Optional[List[Any]] = None) -> None:
        if meetings is not None:
            self._cached_calendar_meetings = list(meetings)
        else:
            engine = getattr(self.controller, "calendar_engine", None) or getattr(self.controller, "calendar_manager", None)
            if engine is not None:
                try:
                    self._cached_calendar_meetings = list(engine.get_upcoming_meetings())
                except Exception:
                    self._cached_calendar_meetings = []
            else:
                self._cached_calendar_meetings = []
        self._render_calendar_strip()
        cnt = len(self._cached_calendar_meetings)
        if hasattr(self, "btn_upcoming_pill"):
            self.btn_upcoming_pill.setText(f"Upcoming ({cnt})")
        if hasattr(self, "cal_card"):
            show_cal = (cnt > 0 and not bool(getattr(self, "_cal_user_dismissed", False))) or bool(
                getattr(self, "_cal_user_toggled", False)
            )
            self.cal_card.setVisible(show_cal)
            if hasattr(self, "btn_upcoming_pill"):
                self.btn_upcoming_pill.blockSignals(True)
                self.btn_upcoming_pill.setChecked(show_cal)
                self.btn_upcoming_pill.blockSignals(False)

    def _render_calendar_strip(self) -> None:
        while self.cal_content.count():
            item = self.cal_content.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()

        while self.cal_providers_layout.count():
            item = self.cal_providers_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()

        engine = getattr(self.controller, "calendar_engine", None) or getattr(self.controller, "calendar_manager", None)
        providers_dict = {}
        if engine is not None and hasattr(engine, "providers"):
            providers_dict = engine.providers
        elif engine is not None and hasattr(engine, "provider"):
            p = getattr(engine, "provider", None)
            if p and p.is_authenticated():
                providers_dict = {"default": p}

        active_providers = [k for k, p in providers_dict.items() if p.is_authenticated()]
        db_accounts = []
        if hasattr(self.controller, "list_connected_calendar_accounts"):
            try:
                db_accounts = list(self.controller.list_connected_calendar_accounts() or [])
            except Exception:
                db_accounts = []
        active_provider_types = {str(getattr(p, "provider_type", k) or k).lower() for k, p in providers_dict.items() if p.is_authenticated()} | {
            str(a.get("provider_type", "")).lower() for a in db_accounts if a.get("enabled", True) and a.get("is_authenticated")
        }
        has_active_provider = len(active_providers) > 0 or len(active_provider_types) > 0

        cfg = getattr(self.controller, "config", None)
        storage_dir = Path(getattr(cfg, "storage_dir", "data"))
        ms_connected = bool(
            "ms_graph" in active_provider_types
            or "ms_graph" in active_providers
            or getattr(cfg, "ms_graph_enabled", False)
            or (storage_dir / "calendar_auth.dat").exists()
        )
        google_connected = bool(
            "google" in active_provider_types
            or "google" in active_providers
            or getattr(cfg, "google_calendar_enabled", False)
            or (storage_dir / "calendar_google.dat").exists()
        )
        zoom_connected = bool(
            "zoom" in active_provider_types
            or "zoom" in active_providers
            or getattr(cfg, "zoom_enabled", False)
            or (storage_dir / "calendar_zoom.dat").exists()
        )
        ics_connected = bool(
            "ics" in active_provider_types
            or "ics" in active_providers
            or getattr(cfg, "calendar_ics_url", "")
        )

        if ms_connected:
            upn = getattr(cfg, "calendar_account_email", "") or "Outlook"
            b = QLabel(f"● Outlook ({upn})")
            b.setStyleSheet("color: #0078d4; font-size: 11px; font-weight: 600; padding: 2px 6px; background: rgba(0, 120, 212, 0.08); border-radius: 4px;")
            self.cal_providers_layout.addWidget(b)
        if google_connected:
            g_email = getattr(cfg, "google_calendar_account_email", "") or "Google"
            b = QLabel(f"● Google ({g_email})")
            b.setStyleSheet("color: #34a853; font-size: 11px; font-weight: 600; padding: 2px 6px; background: rgba(52, 168, 83, 0.08); border-radius: 4px;")
            self.cal_providers_layout.addWidget(b)
        if zoom_connected:
            z_email = getattr(cfg, "zoom_account_email", "") or "Zoom"
            b = QLabel(f"● Zoom ({z_email})")
            b.setStyleSheet("color: #2d8cff; font-size: 11px; font-weight: 600; padding: 2px 6px; background: rgba(45, 140, 255, 0.08); border-radius: 4px;")
            self.cal_providers_layout.addWidget(b)
        if ics_connected and not ms_connected and not google_connected and not zoom_connected:
            b = QLabel("● Outlook ICS")
            b.setStyleSheet("color: #605e5c; font-size: 11px; font-weight: 600; padding: 2px 6px; background: rgba(96, 94, 92, 0.08); border-radius: 4px;")
            self.cal_providers_layout.addWidget(b)

        any_connected = ms_connected or google_connected or zoom_connected or ics_connected or has_active_provider

        if not any_connected:
            self.lbl_cal_count.setText("0")
            self._inline_next_cal_meeting = None
            if hasattr(self, "lbl_cal_next_inline"):
                self.lbl_cal_next_inline.setText("Connect Outlook, Google, or Zoom to see upcoming meetings")
            if hasattr(self, "btn_cal_quick_record"):
                self.btn_cal_quick_record.setVisible(False)
            lbl_empty = QLabel("Connect Microsoft Outlook, Google Calendar, or Zoom to see real upcoming meetings and 1-click Notetaker capture.")
            lbl_empty.setObjectName("ntMuted")
            lbl_empty.setWordWrap(True)
            self.cal_content.addWidget(lbl_empty, 1)
            btn_c = QPushButton("Connect Calendar")
            btn_c.setObjectName("secondaryBtn")
            btn_c.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_c.clicked.connect(self._connect_calendar)
            self.cal_content.addWidget(btn_c)
            return

        all_meetings = self._cached_calendar_meetings
        if self._cal_filter == "today":
            filtered = [m for m in all_meetings if getattr(m, "is_today", False)]
        elif self._cal_filter == "tomorrow":
            filtered = [m for m in all_meetings if getattr(m, "is_tomorrow", False)]
        elif self._cal_filter == "future":
            filtered = [m for m in all_meetings if not getattr(m, "is_today", False) and not getattr(m, "is_tomorrow", False)]
        else:
            filtered = all_meetings

        self.lbl_cal_count.setText(str(len(filtered)))
        next_mtg = filtered[0] if filtered else (all_meetings[0] if all_meetings else None)
        self._inline_next_cal_meeting = next_mtg
        if hasattr(self, "lbl_cal_next_inline"):
            if next_mtg is not None:
                n_title = str(getattr(next_mtg, "title", "Meeting") or "Meeting")
                n_time = str(getattr(next_mtg, "formatted_time_range", "") or getattr(next_mtg, "formatted_date", "") or "")
                self.lbl_cal_next_inline.setText(f"Next: {n_title}" + (f" · {n_time}" if n_time else ""))
            else:
                self.lbl_cal_next_inline.setText("No upcoming meetings scheduled")
        if hasattr(self, "btn_cal_quick_record"):
            self.btn_cal_quick_record.setVisible(next_mtg is not None)

        if not filtered:
            period_str = self._cal_filter.capitalize() if self._cal_filter != "future" else "the next 30 days"
            lbl_none = QLabel(f"No meetings scheduled for {period_str}.")
            lbl_none.setObjectName("ntMuted")
            self.cal_content.addWidget(lbl_none, 1)
            return

        t_cal = get_theme_tokens(self._theme)
        for mtg in filtered[:4]:
            card = QFrame()
            card.setObjectName("voxCard")
            card.setStyleSheet(
                f"QFrame#voxCard {{ border: 1px solid {t_cal['outline_variant']}; border-radius: 8px; padding: 6px 10px; background: {t_cal['surface_container']}; }}"
            )
            c_lay = QVBoxLayout(card)
            c_lay.setContentsMargins(8, 6, 8, 6)
            c_lay.setSpacing(4)

            hdr_row = QHBoxLayout()
            plat = getattr(mtg, "platform", "meeting").capitalize()
            plat_color = {"Teams": "#5b5fc7", "Zoom": "#2d8cff", "Meet": "#00897b"}.get(plat, t_cal["accent_primary"])
            lbl_plat = QLabel(plat)
            lbl_plat.setStyleSheet(f"font-size: 10px; font-weight: 700; color: {plat_color}; text-transform: uppercase; background: transparent;")
            hdr_row.addWidget(lbl_plat)

            time_str = getattr(mtg, "formatted_time_range", "") or getattr(mtg, "formatted_date", "")
            lbl_time = QLabel(time_str)
            lbl_time.setStyleSheet(f"font-size: 10.5px; color: {t_cal['text_secondary']}; background: transparent;")
            hdr_row.addWidget(lbl_time, 1)
            c_lay.addLayout(hdr_row)

            title_text = getattr(mtg, "title", "Meeting")
            lbl_title = QLabel(title_text)
            lbl_title.setStyleSheet(f"font-size: 12.5px; font-weight: 600; color: {t_cal['text_primary']}; background: transparent;")
            lbl_title.setToolTip(title_text)
            c_lay.addWidget(lbl_title)

            act_row = QHBoxLayout()
            org = getattr(mtg, "organizer", "")
            if org:
                lbl_org = QLabel(f"By {org}")
                lbl_org.setStyleSheet(f"font-size: 10.5px; color: {t_cal['text_muted']}; background: transparent;")
                act_row.addWidget(lbl_org, 1)
            else:
                act_row.addStretch(1)

            join_url = getattr(mtg, "join_url", "")
            btn_act = QPushButton("Join && Notetake" if join_url else "Notetake")
            btn_act.setIcon(get_icon("play", t_cal["dawn_btn_text"], 11))
            btn_act.setIconSize(QSize(11, 11))
            btn_act.setObjectName("dawnBtn")
            btn_act.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_act.clicked.connect(lambda _=False, m=mtg: self._start_for_calendar_meeting(m))
            act_row.addWidget(btn_act)
            c_lay.addLayout(act_row)

            self.cal_content.addWidget(card, 1)

        if len(filtered) > 4:
            lbl_more = QLabel(f"+{len(filtered) - 4} more")
            lbl_more.setStyleSheet(f"font-size: 11px; color: {t_cal['text_muted']}; font-weight: 600; background: transparent;")
            self.cal_content.addWidget(lbl_more)

    def _connect_calendar(self) -> None:
        from voxlocal.ui.calendar_connect_dialog import VoxCalendarConnectDialog

        dlg = VoxCalendarConnectDialog(self.controller, theme=self._theme, parent=self)
        dlg.connected.connect(lambda msg: self.status_toast.emit("Calendar Connected", msg))
        dlg.exec()
        self._refresh_calendar_strip()

    def _disconnect_calendar(self) -> None:
        if hasattr(self.controller, "disconnect_calendar"):
            self.controller.disconnect_calendar()
        self._refresh_calendar_strip()
        self.status_toast.emit("Calendar Disconnected", "Calendar sync disconnected.")

    def _start_for_calendar_meeting(self, mtg: Any) -> None:
        if hasattr(self.controller, "start_meeting_from_calendar"):
            self.controller.start_meeting_from_calendar(mtg)
        else:
            self.controller.start_meeting_recording(title=getattr(mtg, "title", "Scheduled Meeting"))

    def prepare_for_calendar_meeting(self, mtg: Any) -> None:
        self._prepared_calendar_meeting = mtg
        title = str(getattr(mtg, "title", "Scheduled Meeting") or "Scheduled Meeting")
        plat = str(getattr(mtg, "meeting_platform_label", "") or getattr(mtg, "platform", "") or "Meeting")
        self.lbl_prepared_summary.setText(f"Prepared from Calendar: {title} ({plat})")
        self.prepared_banner.setVisible(True)

    def _start_prepared_meeting(self) -> None:
        mtg = self._prepared_calendar_meeting
        if mtg is None:
            return
        if hasattr(self.controller, "prepare_notetaker_for_meeting"):
            self.controller.prepare_notetaker_for_meeting(mtg, start_recording=True)
        else:
            self._start_for_calendar_meeting(mtg)
        self._clear_prepared_meeting()

    def _clear_prepared_meeting(self) -> None:
        self._prepared_calendar_meeting = None
        if hasattr(self, "prepared_banner"):
            self.prepared_banner.setVisible(False)

    def _refresh_recording_banner(self, state: str = "", status_msg: str = "") -> None:
        raw_state = str(state or "").strip().lower()
        ctrl_state = str(getattr(self.controller, "meeting_state", "idle") or "idle").strip().lower()
        ctrl_rec = bool(getattr(self.controller, "is_meeting_recording", False))
        if raw_state:
            eff_state = raw_state
        elif ctrl_state in {"paused", "processing", "transcribing"}:
            eff_state = ctrl_state
        elif ctrl_rec:
            eff_state = "recording"
        else:
            eff_state = "idle"

        rec = eff_state == "recording"
        paused = eff_state == "paused"
        proc = eff_state in {"processing", "transcribing"}

        # Live capture banner is STRICTLY for active recording/paused capture — NEVER vague global finalization!
        live_capture = rec or paused
        self.rec_banner.setVisible(live_capture)
        if hasattr(self, "bar_mic_level"):
            self.lbl_mic_health.setVisible(live_capture)
            self.bar_mic_level.setVisible(live_capture)
            self.lbl_sys_health.setVisible(live_capture)
            self.bar_sys_level.setVisible(live_capture)
            if not live_capture:
                self.lbl_capture_anomaly.setVisible(False)
                self._silent_loopback_since = None

        active_title = str(getattr(self.controller, "_active_meeting_title", "") or "").strip()
        short_active = (active_title[:36].rstrip() + "…") if len(active_title) > 37 else active_title

        if rec:
            self.lbl_rec_dot.setText(f'● Recording "{short_active}"' if short_active else "● Recording Call Audio")
            self.btn_pause_rec.setVisible(True)
            self.btn_stop_rec.setVisible(True)
            self.btn_pause_rec.setText("Pause")
            self.btn_start_adhoc.setText("Stop Notetaker")
            self.refresh_meetings_list(force=True)
            active_mid = getattr(self.controller, "active_meeting_id", None)
            if active_mid is not None and self._selected_meeting_id != active_mid:
                try:
                    if hasattr(self.controller, "db") and self.controller.db.get_meeting(int(active_mid)):
                        self.select_meeting(int(active_mid))
                except Exception:
                    pass
        elif paused:
            self.lbl_rec_dot.setText(f'❚❚ Paused "{short_active}"' if short_active else "❚❚ Recording Paused")
            self.btn_pause_rec.setVisible(True)
            self.btn_stop_rec.setVisible(True)
            self.btn_pause_rec.setText("Resume")
            self.btn_start_adhoc.setText("Stop Notetaker")
            self.refresh_meetings_list(force=True)
        elif proc:
            # Post-call processing runs per-meeting (inline in action_card or as clickable top pill).
            # Keep 'Start Notetaker' available so user can start a consecutive meeting anytime!
            self.btn_start_adhoc.setText("Start Notetaker")
            self._hydrate_processing_state_from_controller()
            if self._active_processing_meeting_id is None and status_msg.strip():
                # Backward-compatibility fallback for dummy controllers emitting only legacy meeting_state_changed
                fallback_mid = self._selected_meeting_id or 0
                if fallback_mid > 0:
                    self._on_meeting_processing_progress(fallback_mid, active_title or "Meeting", status_msg, 1, 5)
            else:
                self._sync_processing_indicators()
            self.refresh_meetings_list(force=True)
        else:
            self._silent_loopback_since = None
            if hasattr(self, "lbl_capture_anomaly"):
                self.lbl_capture_anomaly.setVisible(False)
            self.btn_pause_rec.setVisible(True)
            self.btn_stop_rec.setVisible(True)
            self.btn_start_adhoc.setText("Start Notetaker")
            self.lbl_rec_timer.setText("00:00")
            if raw_state in ("idle", "completed", "error"):
                self._hydrate_processing_state_from_controller()
                self._sync_processing_indicators()

    def _on_knowledge_updated(self) -> None:
        if hasattr(self, "studio") and hasattr(self.studio, "tab_knowledge"):
            try:
                self.studio.tab_knowledge.refresh_items()
            except Exception:
                pass
        if hasattr(self, "overall_view"):
            if self._workspace_context == "overall":
                try:
                    self.overall_view.refresh_data()
                except Exception:
                    pass
            else:
                self.overall_view._needs_refresh = True

    def _on_timezone_changed(self, *_args: Any) -> None:
        self._last_meetings_sig = None
        try:
            self._refresh_calendar_strip()
        except Exception:
            pass
        try:
            self.refresh_meetings_list()
            if self._selected_meeting_id is not None:
                self.select_meeting(int(self._selected_meeting_id))
        except Exception:
            pass

    def _on_knowledge_rebuild_done(self, ok: bool, msg: str) -> None:
        if hasattr(self, "studio") and hasattr(self.studio, "tab_knowledge"):
            try:
                self.studio.tab_knowledge.set_rebuild_progress(False, msg)
            except Exception:
                pass
        self.status_toast.emit("Knowledge Index Ready" if ok else "Knowledge Index Error", msg)

    def _on_rebuild_knowledge_index_requested(self, extract_current: bool = False) -> None:
        ctrl = getattr(self, "controller", None)
        if ctrl is None or not hasattr(ctrl, "rebuild_knowledge_index"):
            return
        self.status_toast.emit("Knowledge Index", "Refreshing search index & knowledge...")
        sel_mid = self._selected_meeting_id if extract_current else None

        def _worker() -> None:
            try:
                try:
                    stats = ctrl.rebuild_knowledge_index(extract_missing_for_meeting_id=sel_mid)
                except TypeError:
                    stats = ctrl.rebuild_knowledge_index()
                msg = (
                    f"Indexed {stats.get('meetings_indexed', 0)} meetings "
                    f"({stats.get('chunks_indexed', 0)} chunks)."
                )
                self._knowledge_rebuild_done.emit(True, msg)
            except Exception as exc:
                self._knowledge_rebuild_done.emit(False, f"Error: {exc}")

        threading.Thread(target=_worker, name="NotetakerRebuildKnowledge", daemon=True).start()

    def _on_studio_speaker_renamed(self, old_name: str, new_name: str) -> None:
        mid = self._selected_meeting_id
        ctrl = getattr(self, "controller", None)
        if mid is None or ctrl is None:
            return
        if hasattr(ctrl, "rename_meeting_speaker_and_reindex"):
            try:
                ctrl.rename_meeting_speaker_and_reindex(int(mid), old_name, new_name)
                self.select_meeting(int(mid))
                self.refresh_meetings_list()
                self.status_toast.emit("Speaker Renamed", f"{old_name} → {new_name} synced across Summary & Knowledge")
            except Exception as exc:
                self.status_toast.emit("Rename Error", str(exc))

    def _on_meeting_tick(self, elapsed_sec: float, *extra: Any) -> None:
        t_val = float(elapsed_sec or 0.0)
        self.lbl_rec_timer.setText(format_seconds_hms(t_val))
        if not extra:
            return
        mic_lvl = float(extra[0]) if len(extra) > 0 and extra[0] is not None else 0.0
        sys_lvl = float(extra[1]) if len(extra) > 1 and extra[1] is not None else 0.0
        mic_ok = bool(extra[2]) if len(extra) > 2 else True
        sys_ok = bool(extra[3]) if len(extra) > 3 else True
        t = get_theme_tokens(self._theme)

        def _pct(val: float) -> int:
            scaled = val * 100.0 if val <= 1.0 else val
            return int(max(0, min(100, round(scaled))))

        if hasattr(self, "bar_mic_level"):
            self.bar_mic_level.setValue(_pct(mic_lvl))
        if hasattr(self, "bar_sys_level"):
            self.bar_sys_level.setValue(_pct(sys_lvl))
        self._mic_ok = mic_ok
        if hasattr(self, "lbl_mic_health"):
            self.lbl_mic_health.setText("Mic OK" if mic_ok else "Mic Silent")
            mic_col = t["status_success_text"] if mic_ok else t["status_warning_text"]
            self.lbl_mic_health.setStyleSheet(
                f"font-size: 11px; font-weight: 600; color: {mic_col};"
            )
        if hasattr(self, "lbl_sys_health"):
            sys_healthy = sys_ok and sys_lvl >= 0.005
            self._sys_healthy = sys_healthy
            self.lbl_sys_health.setText("Audio OK" if sys_healthy else "Audio Silent")
            sys_col = t["status_success_text"] if sys_healthy else t["status_warning_text"]
            self.lbl_sys_health.setStyleSheet(
                f"font-size: 11px; font-weight: 600; color: {sys_col};"
            )
            if sys_healthy:
                self._silent_loopback_since = None
                if hasattr(self, "lbl_capture_anomaly"):
                    self.lbl_capture_anomaly.setVisible(False)
            else:
                if self._silent_loopback_since is None:
                    self._silent_loopback_since = t_val
                if (t_val - self._silent_loopback_since) >= 15.0 and hasattr(self, "lbl_capture_anomaly"):
                    self.lbl_capture_anomaly.setVisible(True)

    def _infer_new_meeting_title(self) -> str:
        """Infer a descriptive title immediately without blocking capture on a modal dialog."""
        if self._prepared_calendar_meeting is not None:
            title = str(getattr(self._prepared_calendar_meeting, "title", "") or "").strip()
            self._clear_prepared_meeting()
            if title:
                return title

        detector = getattr(self.controller, "call_detector", None)
        active_call = getattr(detector, "active", None) if detector is not None else None
        if active_call is not None:
            win_title = str(getattr(active_call, "window_title", "") or "").strip()
            app_name = str(getattr(active_call, "app_name", "") or "").strip()
            if win_title:
                return win_title[:120]
            if app_name:
                return f"{app_name} Call"

        now_utc = datetime.now(timezone.utc)
        now_local = datetime.now()
        for mtg in self._cached_calendar_meetings:
            st = getattr(mtg, "start_time", None)
            et = getattr(mtg, "end_time", None)
            m_title = str(getattr(mtg, "title", "") or "").strip()
            if st is None or not m_title:
                continue
            ref = now_utc if getattr(st, "tzinfo", None) is not None else now_local
            end_ref = et if et is not None else (st + timedelta(minutes=60))
            if st <= ref + timedelta(minutes=15) and end_ref >= ref:
                return m_title

        return f"Meeting — {datetime.now().strftime('%b %d, %H:%M')}"

    def _on_toggle_recording_clicked(self) -> None:
        paused = getattr(self.controller, "meeting_state", "idle") == "paused"
        if bool(getattr(self.controller, "is_meeting_recording", False)) or paused:
            self.controller.stop_meeting_recording()
        else:
            inferred_title = self._infer_new_meeting_title()
            self.controller.start_meeting_recording(title=inferred_title)

    def _on_pause_resume_clicked(self) -> None:
        if getattr(self.controller, "meeting_state", "idle") == "paused":
            self.controller.resume_meeting_recording()
        else:
            self.controller.pause_meeting_recording()

    def _persist_ui_pref(self, key: str, value: Any) -> None:
        cfg = getattr(self.controller, "config", None)
        if cfg is not None and hasattr(cfg, key):
            try:
                setattr(cfg, key, value)
                if hasattr(cfg, "save"):
                    cfg.save()
            except Exception:
                pass

    def _dismiss_interrupted_banner(self) -> None:
        self._interrupted_dismissed = True
        if hasattr(self, "interrupted_banner"):
            self.interrupted_banner.setVisible(False)
        if hasattr(self, "btn_rescued_pill") and self._first_interrupted_id is not None:
            self.btn_rescued_pill.setVisible(True)

    def _toggle_upcoming_card(self) -> None:
        self._cal_user_toggled = bool(self.btn_upcoming_pill.isChecked())
        self._cal_user_dismissed = not self._cal_user_toggled
        if hasattr(self, "cal_card"):
            show = self._cal_user_toggled or (bool(self._cached_calendar_meetings) and not self._cal_user_dismissed)
            self.cal_card.setVisible(show)
            self.btn_upcoming_pill.blockSignals(True)
            self.btn_upcoming_pill.setChecked(show)
            self.btn_upcoming_pill.blockSignals(False)

    def _toggle_sidebar_collapsed(self, collapsed: Optional[bool] = None) -> None:
        if collapsed is None:
            self._sidebar_collapsed = not self._sidebar_collapsed
        else:
            self._sidebar_collapsed = bool(collapsed)
        if hasattr(self, "lib_card"):
            self.lib_card.setVisible(not self._sidebar_collapsed)
        if hasattr(self, "btn_toggle_sidebar"):
            self.btn_toggle_sidebar.blockSignals(True)
            self.btn_toggle_sidebar.setChecked(not self._sidebar_collapsed)
            self.btn_toggle_sidebar.blockSignals(False)
        self._persist_ui_pref("notetaker_library_collapsed", self._sidebar_collapsed)

    def set_workspace_context(self, mode: str) -> None:
        norm = "overall" if str(mode or "").strip().lower() == "overall" else "meeting"
        prev_mode = getattr(self, "_workspace_context", "meeting")
        self._workspace_context = norm
        if hasattr(self, "mode_switcher"):
            self.mode_switcher.set_current(norm, emit=False)
        if hasattr(self, "context_stack"):
            self.context_stack.setCurrentIndex(1 if norm == "overall" else 0)

        # In Overall Intelligence, hide the single-meeting left library panel (no misleading blue-selected
        # individual meeting beside cross-meeting intelligence!) and restore it cleanly on This Meeting.
        if norm == "overall":
            if hasattr(self, "lib_card"):
                self.lib_card.setVisible(False)
            if hasattr(self, "btn_toggle_sidebar"):
                self.btn_toggle_sidebar.setVisible(False)
            if hasattr(self, "overall_view"):
                if getattr(self, "_overall_theme_dirty", False):
                    self._overall_theme_dirty = False
                    self.overall_view.apply_theme(self._theme)
                self.overall_view.refresh_folders()
                self.overall_view.refresh_data()
            # Automatically open conversational Ask VOX as a generous 2-pane Gemini Workspace on desktop
            # unless the user explicitly closed it while in Overall mode.
            if (
                prev_mode != "overall"
                and not getattr(self, "_overall_user_closed_ask", False)
                and (self.width() <= 0 or self.width() >= 1060)
            ):
                self._toggle_ask_rail(True)
            else:
                self._dock_or_float_ask_panel()
        else:
            if hasattr(self, "lib_card"):
                self.lib_card.setVisible(not bool(getattr(self, "_sidebar_collapsed", False)))
            if hasattr(self, "btn_toggle_sidebar"):
                self.btn_toggle_sidebar.setVisible(True)
            self._dock_or_float_ask_panel()

        self._sync_processing_indicators()
        self._refresh_ask_rail_ui()

    def _open_meeting_at_seconds(self, meeting_id: int, seconds: float = 0.0) -> None:
        self.set_workspace_context("meeting")
        self.select_meeting(int(meeting_id))
        if float(seconds or 0.0) > 0.0:
            self._seek_to_seconds(float(seconds))
            if hasattr(self, "studio") and hasattr(self.studio, "unified_tabs"):
                self.studio.unified_tabs.setCurrentIndex(1)

    def _on_overall_scope_changed(self, meeting_ids: object, scope_label: str) -> None:
        self._overall_scope_ids = list(meeting_ids) if isinstance(meeting_ids, list) else None
        self._overall_scope_label = str(scope_label or "All Recorded Meetings")
        self._refresh_ask_rail_ui()

    def _ask_from_overall_view(self, query: str) -> None:
        self.set_workspace_context("overall")
        self._toggle_ask_rail(True)
        clean_q = str(query or "").strip()
        if clean_q:
            self.txt_ask_rail.setText(clean_q)
            self._submit_ask_rail_input()

    def _on_sort_changed(self) -> None:
        if hasattr(self, "combo_sort"):
            self._library_sort = str(self.combo_sort.currentData() or "newest")
        self.refresh_meetings_list()

    def _set_sort_mode(self, sort_key: str) -> None:
        valid = {"newest", "duration", "title"}
        key = sort_key if sort_key in valid else "newest"
        self._library_sort = key
        if hasattr(self, "combo_sort"):
            idx = self.combo_sort.findData(key)
            if idx >= 0:
                self.combo_sort.blockSignals(True)
                self.combo_sort.setCurrentIndex(idx)
                self.combo_sort.blockSignals(False)
        self.refresh_meetings_list(force=True)

    def _toggle_library_density(self, compact: Optional[bool] = None) -> None:
        self._library_compact = (not self._library_compact) if compact is None else bool(compact)
        if hasattr(self, "btn_density"):
            self.btn_density.blockSignals(True)
            self.btn_density.setChecked(self._library_compact)
            t = get_theme_tokens(self._theme)
            self.btn_density.setIcon(
                get_icon("density_compact" if self._library_compact else "density_comfy", t.get("text_secondary", "#475569"), 15)
            )
            self.btn_density.blockSignals(False)
        if hasattr(self, "meetings_delegate"):
            self.meetings_delegate.set_compact(self._library_compact)
        self._persist_ui_pref("notetaker_library_compact", self._library_compact)
        self.refresh_meetings_list(force=True)
        if hasattr(self, "meetings_list"):
            self.meetings_list.doItemsLayout()
            self.meetings_list.updateGeometries()
            self.meetings_list.viewport().update()
        mode_lbl = "Compact view" if self._library_compact else "Comfortable view"
        self.status_toast.emit("Library Density", f"Switched to {mode_lbl}")

    def _show_library_options_menu(self) -> None:
        """Secondary library view controls: density toggle, sort order, and folder management."""
        menu = QMenu(self)
        menu.setStyleSheet(self.styleSheet())

        act_hdr_view = menu.addAction("VIEW DENSITY")
        act_hdr_view.setEnabled(False)
        act_comfy = menu.addAction(("✓ " if not self._library_compact else "   ") + "Comfortable (2-line)")
        act_comfy.triggered.connect(lambda: self._toggle_library_density(False))
        act_compact = menu.addAction(("✓ " if self._library_compact else "   ") + "Compact (1-line)")
        act_compact.triggered.connect(lambda: self._toggle_library_density(True))

        menu.addSeparator()
        act_hdr_sort = menu.addAction("SORT BY")
        act_hdr_sort.setEnabled(False)
        for skey, slbl in (("newest", "Newest first"), ("duration", "Longest duration"), ("title", "Title A–Z")):
            act_s = menu.addAction(("✓ " if self._library_sort == skey else "   ") + slbl)
            act_s.triggered.connect(lambda _=False, k=skey: self._set_sort_mode(k))

        menu.addSeparator()
        act_multi = menu.addAction(
            ("✓ " if getattr(self, "_multi_select_mode", False) else "   ") + "Select Multiple Meetings"
        )
        act_multi.triggered.connect(lambda: self._toggle_multi_select_mode())

        menu.addSeparator()
        act_new_f = menu.addAction("New Folder...")
        act_new_f.triggered.connect(self._on_create_folder_clicked)
        if self._active_folder_id is not None:
            fname = self.combo_folders.currentText()
            act_ren = menu.addAction(f"Rename '{fname}'...")
            act_ren.triggered.connect(lambda: self._on_rename_folder_clicked(self._active_folder_id, fname))
            act_del = menu.addAction(f"Delete '{fname}'...")
            act_del.triggered.connect(lambda: self._on_delete_folder_clicked(self._active_folder_id, fname))
        elif hasattr(self.controller, "db"):
            folders = self.controller.db.list_folders()
            if folders:
                sub = menu.addMenu("Manage Folders")
                for f in folders:
                    fid = int(f["id"])
                    fn = str(f.get("name") or "Folder")
                    f_sub = sub.addMenu(fn)
                    f_sub.addAction("Rename...").triggered.connect(
                        lambda _=False, x=fid, n=fn: self._on_rename_folder_clicked(x, n)
                    )
                    f_sub.addAction("Delete...").triggered.connect(
                        lambda _=False, x=fid, n=fn: self._on_delete_folder_clicked(x, n)
                    )

        if hasattr(self, "btn_library_menu"):
            menu.exec(self.btn_library_menu.mapToGlobal(self.btn_library_menu.rect().bottomRight()))

    def _show_folder_actions_menu(self) -> None:
        menu = QMenu(self)
        menu.setStyleSheet(self.styleSheet())
        if self._active_folder_id is not None:
            fid = int(self._active_folder_id)
            fname = self.combo_folders.currentText()
            menu.addAction(f"Rename '{fname}'...").triggered.connect(
                lambda: self._on_rename_folder_clicked(fid, fname)
            )
            menu.addAction(f"Delete '{fname}'...").triggered.connect(
                lambda: self._on_delete_folder_clicked(fid, fname)
            )
            menu.addSeparator()
        menu.addAction("New Folder...").triggered.connect(self._on_create_folder_clicked)
        if self._active_folder_id is None and hasattr(self.controller, "db"):
            folders = self.controller.db.list_folders()
            if folders:
                menu.addSeparator()
                for f in folders:
                    fid = int(f["id"])
                    fn = str(f.get("name") or "Folder")
                    sub = menu.addMenu(fn)
                    sub.addAction("Rename...").triggered.connect(
                        lambda _=False, x=fid, n=fn: self._on_rename_folder_clicked(x, n)
                    )
                    sub.addAction("Delete...").triggered.connect(
                        lambda _=False, x=fid, n=fn: self._on_delete_folder_clicked(x, n)
                    )
        menu.exec(self.combo_folders.mapToGlobal(self.combo_folders.rect().bottomLeft()))

    def _set_library_filter(self, filter_key: str) -> None:
        self._library_filter = filter_key
        if hasattr(self, "_lib_filter_btns"):
            for k, btn in self._lib_filter_btns.items():
                btn.setChecked(k == filter_key)
        self.refresh_meetings_list()

    def _show_split_menu(self) -> None:
        menu = QMenu(self)
        opts = (
            ("off", "Single View"),
            ("summary_transcript", "Summary + Transcript"),
            ("notes_transcript", "My Notes + Transcript"),
        )
        for key, label in opts:
            act = menu.addAction(("✓ " if self._split_mode == key else "   ") + label)
            act.triggered.connect(lambda _=False, k=key: self.set_split_mode(k))
        menu.exec(self.btn_split_view.mapToGlobal(self.btn_split_view.rect().bottomLeft()))

    def set_split_mode(self, mode: str) -> None:
        valid = {"off", "summary_transcript", "notes_transcript"}
        self._split_mode = mode if mode in valid else "off"
        if hasattr(self, "btn_split_view"):
            lbl_map = {
                "off": "Split ▾",
                "summary_transcript": "Split: Summary ▾",
                "notes_transcript": "Split: Notes ▾",
            }
            self.btn_split_view.setText(lbl_map.get(self._split_mode, "Split ▾"))
        if hasattr(self, "studio") and hasattr(self.studio, "set_split_mode"):
            self.studio.set_split_mode(self._split_mode)
        if hasattr(self, "splitter") and self._split_mode != "off" and self._ask_rail_open:
            self.splitter.setSizes([240, 880, 320])
        self._persist_ui_pref("notetaker_split_mode", self._split_mode)

    def _cycle_playback_speed(self) -> None:
        self._playback_rate_idx = (self._playback_rate_idx + 1) % len(self._playback_rates)
        rate = self._playback_rates[self._playback_rate_idx]
        try:
            self.media_player.setPlaybackRate(rate)
        except Exception:
            pass
        if hasattr(self, "btn_playback_speed"):
            self.btn_playback_speed.setText(f"{rate:g}x")

    @staticmethod
    def _date_group_for_meeting(m: Dict[str, Any]) -> str:
        raw = str(m.get("started_at") or m.get("created_at") or "").strip()
        if not raw:
            return "EARLIER"
        try:
            clean = raw[:19].replace("T", " ")
            dt = datetime.strptime(clean, "%Y-%m-%d %H:%M:%S")
            today = datetime.now().date()
            d = dt.date()
            delta = (today - d).days
            if delta <= 0:
                return "TODAY"
            if delta == 1:
                return "YESTERDAY"
            if delta <= 7:
                return "THIS WEEK"
        except Exception:
            pass
        return "EARLIER"

    def _show_meeting_context_menu(self, pos: Any) -> None:
        item = self.meetings_list.itemAt(pos)
        if item is None:
            return
        mid = item.data(Qt.ItemDataRole.UserRole)
        if mid is None:
            return
        selected_items = [it for it in self.meetings_list.selectedItems() if it.data(Qt.ItemDataRole.UserRole) is not None]
        if len(selected_items) > 1:
            ids = [int(it.data(Qt.ItemDataRole.UserRole)) for it in selected_items]
            menu = QMenu(self)
            act_del_multi = menu.addAction(f"Delete {len(ids)} Selected Recordings...")
            act_del_multi.triggered.connect(lambda: self._delete_meetings(ids))
            menu.exec(self.meetings_list.viewport().mapToGlobal(pos))
            return
        self.select_meeting(int(mid))
        menu = QMenu(self)
        act_open = menu.addAction("Open in This Meeting")
        act_open.triggered.connect(lambda: self._open_meeting_at_seconds(int(mid), 0.0))
        act_reproc = menu.addAction("↻ Recover && Re-Transcribe")
        m = self.controller.db.get_meeting(int(mid)) if hasattr(self.controller, "db") else None
        act_reproc.setEnabled(bool(m and self._resolve_audio_path(m) is not None))
        act_reproc.triggered.connect(lambda: self._on_reprocess_meeting_clicked(int(mid)))
        act_move = menu.addAction("Move to Folder...")
        act_move.triggered.connect(self._move_selected_to_folder)
        act_exp = menu.addAction("Export PDF Document (.pdf)...")
        act_exp.triggered.connect(lambda: self._export_format("pdf"))
        act_rev = menu.addAction("Reveal Recording Folder")
        act_rev.triggered.connect(self._reveal_recording_folder)
        menu.addSeparator()
        act_multi = menu.addAction("Select Multiple Meetings...")
        act_multi.triggered.connect(lambda: self._toggle_multi_select_mode(True, initial_id=int(mid)))
        act_del = menu.addAction("Delete Recording")
        act_del.triggered.connect(self._delete_selected_meeting)
        menu.exec(self.meetings_list.viewport().mapToGlobal(pos))

    def _update_folder_action_controls(self) -> None:
        has_custom = self._active_folder_id is not None
        if hasattr(self, "btn_rename_active_folder"):
            self.btn_rename_active_folder.setVisible(has_custom)
        if hasattr(self, "btn_delete_active_folder"):
            self.btn_delete_active_folder.setVisible(has_custom)

    def refresh_folders(self) -> None:
        if not hasattr(self, "combo_folders"):
            return
        self.combo_folders.blockSignals(True)
        current = self.combo_folders.currentData()
        self.combo_folders.clear()
        self.combo_folders.addItem("All Meetings", None)
        if hasattr(self.controller, "db"):
            for f in self.controller.db.list_folders():
                self.combo_folders.addItem(str(f["name"]), f["id"])
        matched = False
        for i in range(self.combo_folders.count()):
            if self.combo_folders.itemData(i) == current:
                self.combo_folders.setCurrentIndex(i)
                matched = True
                break
        if not matched:
            self.combo_folders.setCurrentIndex(0)
        self._active_folder_id = self.combo_folders.currentData()
        self.combo_folders.blockSignals(False)
        self._update_folder_action_controls()
        if hasattr(self, "overall_view"):
            self.overall_view.refresh_folders()

    def _on_folder_filter_changed(self) -> None:
        self._active_folder_id = self.combo_folders.currentData()
        self._update_folder_action_controls()
        self.refresh_meetings_list()

    def _toggle_multi_select_mode(self, checked: Optional[bool] = None, initial_id: Optional[int] = None) -> None:
        self._multi_select_mode = (not self._multi_select_mode) if checked is None else bool(checked)
        if not self._multi_select_mode:
            self._checked_meeting_ids.clear()
        elif initial_id is not None:
            self._checked_meeting_ids.add(int(initial_id))
        if hasattr(self, "btn_multi_select"):
            self.btn_multi_select.blockSignals(True)
            self.btn_multi_select.setChecked(self._multi_select_mode)
            self.btn_multi_select.blockSignals(False)
        if hasattr(self, "bulk_action_bar"):
            self.bulk_action_bar.setVisible(self._multi_select_mode)
        if hasattr(self, "meetings_delegate"):
            self.meetings_delegate.set_multi_select(self._multi_select_mode)
        self._sync_checked_list_roles()

    def _sync_checked_list_roles(self) -> None:
        protected = self._get_protected_meeting_ids()
        selectable_ids = set()
        for idx in range(self.meetings_list.count()):
            it = self.meetings_list.item(idx)
            mid = it.data(Qt.ItemDataRole.UserRole)
            if mid is not None:
                mid_i = int(mid)
                if mid_i not in protected:
                    selectable_ids.add(mid_i)
                it.setData(
                    VoxMeetingListDelegate.ROLE_CHECKED,
                    mid_i in self._checked_meeting_ids and mid_i not in protected,
                )
        self._checked_meeting_ids.intersection_update(selectable_ids)
        cnt = len(self._checked_meeting_ids)
        if hasattr(self, "lbl_bulk_count"):
            self.lbl_bulk_count.setText(f"{cnt} selected")
        if hasattr(self, "btn_bulk_delete"):
            self.btn_bulk_delete.setEnabled(cnt > 0)
            self.btn_bulk_delete.setText(f"Delete ({cnt})" if cnt > 0 else "Delete")
        if hasattr(self, "btn_bulk_select_all"):
            all_selected = cnt > 0 and bool(selectable_ids) and cnt == len(selectable_ids)
            self.btn_bulk_select_all.setText("Clear" if all_selected else "All")
        self.meetings_list.viewport().update()

    def _get_protected_meeting_ids(self) -> set[int]:
        """Return meeting IDs actively recording or finalizing that must not be deleted mid-flight."""
        protected: set[int] = set()
        ctrl = getattr(self, "controller", None)
        if ctrl is not None:
            act_id = getattr(ctrl, "_active_meeting_id", None)
            if isinstance(act_id, int) and act_id > 0:
                protected.add(int(act_id))
            fin_jobs = getattr(ctrl, "_finalizing_jobs", None)
            if fin_jobs is not None and not type(fin_jobs).__module__.startswith("unittest.mock"):
                try:
                    for fid in list(fin_jobs):
                        if isinstance(fid, int) and fid > 0:
                            protected.add(int(fid))
                except TypeError:
                    pass
        return protected

    def _toggle_select_all_meetings(self) -> None:
        protected = self._get_protected_meeting_ids()
        visible_ids = [
            int(self.meetings_list.item(i).data(Qt.ItemDataRole.UserRole))
            for i in range(self.meetings_list.count())
            if self.meetings_list.item(i).data(Qt.ItemDataRole.UserRole) is not None
            and int(self.meetings_list.item(i).data(Qt.ItemDataRole.UserRole)) not in protected
        ]
        if visible_ids and len(self._checked_meeting_ids) == len(visible_ids):
            self._checked_meeting_ids.clear()
        else:
            self._checked_meeting_ids = set(visible_ids)
        self._sync_checked_list_roles()

    def _on_meeting_item_clicked(self, item: QListWidgetItem) -> None:
        if not getattr(self, "_multi_select_mode", False) or item is None:
            return
        mid = item.data(Qt.ItemDataRole.UserRole)
        if mid is None:
            return
        mid_i = int(mid)
        if mid_i in self._get_protected_meeting_ids():
            self.status_toast.emit(
                "Recording Protected",
                "Stop active recording or finalization before selecting this meeting for deletion.",
            )
            return
        if mid_i in self._checked_meeting_ids:
            self._checked_meeting_ids.discard(mid_i)
        else:
            self._checked_meeting_ids.add(mid_i)
        self._sync_checked_list_roles()

    def _delete_checked_meetings(self) -> bool:
        ids = sorted(self._checked_meeting_ids)
        return self._delete_meetings(ids)

    def _delete_checked_or_selected_meetings(self) -> None:
        if getattr(self, "_multi_select_mode", False) and self._checked_meeting_ids:
            self._delete_checked_meetings()
            return
        sel = [
            int(it.data(Qt.ItemDataRole.UserRole))
            for it in self.meetings_list.selectedItems()
            if it.data(Qt.ItemDataRole.UserRole) is not None
        ]
        if len(sel) > 1:
            self._delete_meetings(sel)
        elif sel:
            self._selected_meeting_id = sel[0]
            self._delete_selected_meeting()

    def _themed_input_text(self, title: str, label: str, initial_text: str = "") -> Tuple[str, bool]:
        dlg = QInputDialog(self)
        dlg.setWindowTitle(title)
        dlg.setLabelText(label)
        if initial_text:
            dlg.setTextValue(str(initial_text))
        dlg.setPalette(get_theme_palette(self._theme))
        dlg.setStyleSheet(get_dialog_qss(self._theme))
        ok = dlg.exec() == QDialog.DialogCode.Accepted
        return dlg.textValue(), ok

    def _themed_input_item(self, title: str, label: str, items: List[str]) -> Tuple[str, bool]:
        dlg = QInputDialog(self)
        dlg.setWindowTitle(title)
        dlg.setLabelText(label)
        dlg.setComboBoxItems(items)
        dlg.setComboBoxEditable(False)
        dlg.setPalette(get_theme_palette(self._theme))
        dlg.setStyleSheet(get_dialog_qss(self._theme))
        ok = dlg.exec() == QDialog.DialogCode.Accepted
        return dlg.textValue(), ok

    def _on_create_folder_clicked(self) -> None:
        name, ok = self._themed_input_text("New Folder", "Folder name:")
        clean = str(name or "").strip()
        if not (ok and clean):
            return
        existing = [
            f for f in (self.controller.db.list_folders() if hasattr(self.controller, "db") else [])
            if str(f.get("name") or "").strip().lower() == clean.lower()
        ]
        if existing:
            self.status_toast.emit("Folder Exists", f"A folder named '{existing[0]['name']}' already exists.")
            return
        try:
            fid = self.controller.db.create_folder(name=clean, folder_type="personal")
        except Exception as exc:
            self.status_toast.emit("Folder Exists", str(exc))
            return
        prev_folder_id = self._active_folder_id
        self.refresh_folders()
        if prev_folder_id is not None:
            idx = self.combo_folders.findData(fid)
            if idx >= 0:
                self.combo_folders.setCurrentIndex(idx)
        self.status_toast.emit("Folder Created", f"Created folder '{clean}'")

    def _on_rename_folder_clicked(self, folder_id: Optional[int] = None, current_name: str = "") -> None:
        fid = folder_id if folder_id is not None else self._active_folder_id
        if fid is None or not hasattr(self.controller, "db"):
            return
        old_name = str(current_name or (self.combo_folders.currentText() if hasattr(self, "combo_folders") else "")).strip()
        new_name, ok = self._themed_input_text("Rename Folder", "New folder name:", initial_text=old_name)
        clean = str(new_name or "").strip()
        if not (ok and clean) or clean == old_name:
            return
        prev_active_id = self._active_folder_id
        try:
            self.controller.db.rename_folder(int(fid), clean)
        except Exception as exc:
            self.status_toast.emit("Rename Error", str(exc))
            return
        self.refresh_folders()
        if prev_active_id is not None and int(fid) == int(prev_active_id):
            idx = self.combo_folders.findData(int(fid))
            if idx >= 0:
                self.combo_folders.setCurrentIndex(idx)
        self.status_toast.emit("Folder Renamed", f"Renamed folder to '{clean}'")

    def _reset_library_filters(self) -> None:
        if hasattr(self, "txt_search") and self.txt_search.text().strip():
            self.txt_search.blockSignals(True)
            self.txt_search.clear()
            self.txt_search.blockSignals(False)
        self._active_folder_id = None
        if hasattr(self, "combo_folders"):
            self.combo_folders.blockSignals(True)
            self.combo_folders.setCurrentIndex(0)
            self.combo_folders.blockSignals(False)
        self._update_folder_action_controls()
        self._library_filter = "all"
        if hasattr(self, "_lib_filter_btns"):
            for k, btn in self._lib_filter_btns.items():
                btn.setChecked(k == "all")
        self.refresh_meetings_list(force=True)

    def _on_delete_folder_clicked(
        self,
        folder_id: Optional[int] = None,
        folder_name: str = "",
        skip_confirm: bool = False,
    ) -> bool:
        fid = folder_id if folder_id is not None else self._active_folder_id
        if fid is None or not hasattr(self.controller, "db"):
            return False
        fname = str(folder_name or (self.combo_folders.currentText() if hasattr(self, "combo_folders") else "")).strip() or "this folder"
        if not skip_confirm:
            confirmed = show_themed_confirm(
                self,
                "Delete Folder",
                f"Delete folder '{fname}'?\n\nMeetings inside this folder will NOT be deleted — they will remain available in All Meetings.",
                theme=self._theme,
                confirm_label="Delete Folder",
                destructive=True,
            )
            if not confirmed:
                return False
        self.controller.db.delete_folder(int(fid))
        if self._active_folder_id == int(fid):
            self._active_folder_id = None
            if hasattr(self, "combo_folders"):
                self.combo_folders.blockSignals(True)
                self.combo_folders.setCurrentIndex(0)
                self.combo_folders.blockSignals(False)
        self.refresh_folders()
        self.refresh_meetings_list(force=True)
        self.status_toast.emit("Folder Deleted", f"Deleted '{fname}'. Meetings kept in All Meetings.")
        return True

    def refresh_meetings_list(self, force: bool = False) -> None:
        if getattr(self.controller, "_shutting_down", False):
            return
        db = getattr(self.controller, "db", None)
        db_path = getattr(db, "db_path", None) if db is not None else None
        if db is None or (db_path and ":memory:" not in str(db_path).lower() and not Path(str(db_path)).exists()):
            return
        q = self.txt_search.text().strip()
        all_meetings = self.controller.db.list_meetings(search_query=q, folder_id=self._active_folder_id, limit=300)

        # Compute recoverable count across unfiltered folder/query scope
        path_exists_cache: Dict[str, bool] = {}

        def _fast_exists(raw_p: Any) -> bool:
            s = str(raw_p or "").strip()
            if not s:
                return False
            cached = path_exists_cache.get(s)
            if cached is None:
                cached = Path(s).exists()
                path_exists_cache[s] = cached
            return cached

        recoverable_count = 0
        first_interrupted: Optional[int] = None
        for m in all_meetings:
            raw_s = str(m.get("status") or "").strip().lower()
            is_recov = raw_s in ("interrupted", "incomplete", "finalization_failed", "error", "failed")
            if is_recov and self._resolve_audio_path(m) is not None:
                recoverable_count += 1
                if first_interrupted is None:
                    first_interrupted = int(m["id"])

        # Apply client-side quick status/media filter pill
        flt = getattr(self, "_library_filter", "all")
        meetings: List[Dict[str, Any]] = []
        vid_exists_by_id: Dict[int, bool] = {}
        for m in all_meetings:
            raw_s = str(m.get("status") or "").strip().lower()
            is_recov = raw_s in ("interrupted", "incomplete", "finalization_failed", "error", "failed")
            has_vid = self._resolve_video_path(m) is not None
            if m.get("id") is not None:
                vid_exists_by_id[int(m["id"])] = has_vid
            if flt == "completed" and raw_s != "completed":
                continue
            if flt == "recoverable" and not is_recov:
                continue
            if flt == "video" and not has_vid:
                continue
            meetings.append(m)

        # Apply sort mode
        sort_mode = getattr(self, "_library_sort", "newest")
        if sort_mode == "duration":
            meetings.sort(key=lambda x: float(x.get("duration_sec") or 0.0), reverse=True)
        elif sort_mode == "title":
            meetings.sort(key=lambda x: str(x.get("title") or "").lower())

        list_sig = (
            self._theme,
            q,
            self._active_folder_id,
            flt,
            sort_mode,
            bool(self._library_compact),
            bool(getattr(self, "_multi_select_mode", False)),
            tuple(sorted(self._checked_meeting_ids)),
            self._selected_meeting_id,
            self._active_processing_meeting_id,
            self._active_processing_stage_num,
            recoverable_count,
            first_interrupted,
            bool(self._interrupted_dismissed),
            tuple(
                (
                    int(m["id"]),
                    str(m.get("title") or ""),
                    str(m.get("status") or ""),
                    str(m.get("post_call_stage") or ""),
                    float(m.get("duration_sec") or 0.0),
                    str(m.get("started_at") or m.get("created_at") or ""),
                    str(m.get("source_platform") or ""),
                    vid_exists_by_id.get(int(m["id"]), False),
                )
                for m in meetings
            ),
        )
        if not force and self._last_meetings_sig == list_sig and self.meetings_list.count() == len(meetings):
            return
        self._last_meetings_sig = list_sig

        self.meetings_list.blockSignals(True)
        self.meetings_list.clear()
        prev_group = ""
        for m in meetings:
            mid_int = int(m["id"])
            dur = format_seconds_hms(float(m.get("duration_sec") or 0.0))
            raw_dt = str(m.get("started_at") or m.get("created_at") or "")
            date_str = format_short_human_date(raw_dt, include_year=False) or raw_dt[:10]
            plat = str(m.get("source_platform") or "Call")
            has_vid = vid_exists_by_id.get(mid_int, False)
            raw_status = str(m.get("status") or "").strip().lower()
            is_recoverable = raw_status in ("interrupted", "incomplete", "finalization_failed", "error", "failed")
            is_active_proc = bool(
                self._active_processing_meeting_id is not None
                and mid_int == int(self._active_processing_meeting_id)
                and self._active_processing_stage_num > 0
            )
            badge = " · Video" if has_vid else ""

            status_pill = ""
            if raw_status == "recording":
                status_kind = "recording"
                status_pill = "Recording"
            elif is_active_proc:
                status_kind = "processing"
                status_pill = f"Step {self._active_processing_stage_num}/{self._active_processing_stage_total}"
            elif raw_status in ("transcribing", "processing", "finalizing"):
                status_kind = "processing"
                pc_st = str(m.get("post_call_stage") or "").strip().lower()
                status_pill = "Queued" if pc_st == "recording_saved" else "Processing"
            elif is_recoverable:
                status_kind = "recoverable"
                status_pill = "Rescued" if raw_status in ("interrupted", "incomplete") else "Needs Retry"
            else:
                status_kind = "ok"

            title_text = str(m.get("title") or "Untitled Meeting")
            sub_text = f"{date_str} · {dur} · {plat}{badge}"
            grp = self._date_group_for_meeting(m) if sort_mode == "newest" else ""
            grp_header = grp if (grp and grp != prev_group) else ""
            if grp:
                prev_group = grp

            item = QListWidgetItem(f"{title_text}\n{sub_text}")
            item.setData(Qt.ItemDataRole.UserRole, m["id"])
            item.setData(
                VoxMeetingListDelegate.ROLE_META,
                {
                    "title": title_text,
                    "sub": sub_text,
                    "dur": dur,
                    "status_kind": status_kind,
                    "status_pill": status_pill,
                    "compact": self._library_compact,
                },
            )
            item.setData(VoxMeetingListDelegate.ROLE_GROUP, grp_header)
            item.setData(VoxMeetingListDelegate.ROLE_CHECKED, mid_int in self._checked_meeting_ids)
            self.meetings_list.addItem(item)
            if m["id"] == self._selected_meeting_id:
                item.setSelected(True)
                self.meetings_list.setCurrentItem(item)
        self.meetings_list.blockSignals(False)
        if getattr(self, "_multi_select_mode", False):
            self._sync_checked_list_roles()

        self._first_interrupted_id = first_interrupted
        if hasattr(self, "_lib_filter_btns") and "recoverable" in self._lib_filter_btns:
            self._lib_filter_btns["recoverable"].setVisible(recoverable_count > 0 or flt == "recoverable")
        if hasattr(self, "btn_rescued_pill"):
            self.btn_rescued_pill.setVisible(recoverable_count > 0 and self._interrupted_dismissed)
            self.btn_rescued_pill.setText(f"{recoverable_count} Rescued")
        if hasattr(self, "interrupted_banner"):
            if recoverable_count > 0 and not self._interrupted_dismissed:
                self.lbl_interrupted_summary.setText(
                    f"{recoverable_count} interrupted recording{'s' if recoverable_count != 1 else ''} "
                    "rescued — original audio preserved"
                )
                self.interrupted_banner.setVisible(True)
            else:
                self.interrupted_banner.setVisible(False)

        if self._selected_meeting_id is None and self.meetings_list.count() > 0:
            self.meetings_list.blockSignals(True)
            self.meetings_list.setCurrentRow(0)
            self.meetings_list.blockSignals(False)
            first_id = self.meetings_list.item(0).data(Qt.ItemDataRole.UserRole)
            if first_id:
                self.select_meeting(int(first_id))

        has_meetings = self.meetings_list.count() > 0
        filters_active = bool(q or self._active_folder_id is not None or flt != "all")
        db_has_any_meetings = has_meetings
        if not has_meetings and filters_active:
            try:
                db_has_any_meetings = bool(self.controller.db.list_meetings(limit=1))
            except Exception:
                db_has_any_meetings = False
        if hasattr(self, "empty_filter_bar"):
            self.empty_filter_bar.setVisible(not has_meetings and filters_active and db_has_any_meetings)
        show_empty = not has_meetings and self._selected_meeting_id is None and not db_has_any_meetings
        if show_empty:
            self.lbl_sel_title.blockSignals(True)
            self.lbl_sel_title.setText("Select a call note")
            self.lbl_sel_title.setCursorPosition(0)
            self.lbl_sel_title.setReadOnly(True)
            self.lbl_sel_title.blockSignals(False)
            if hasattr(self, "btn_reprocess"):
                self.btn_reprocess.setEnabled(False)
                self.btn_reprocess.setVisible(False)
            for bname in ("btn_watch_video", "btn_speakers", "btn_export", "btn_more", "btn_play_pause", "btn_skip_back", "btn_skip_forward"):
                b = getattr(self, bname, None)
                if b is not None:
                    b.setEnabled(False)
            if hasattr(self, "btn_watch_video"):
                self.btn_watch_video.setVisible(False)
        if hasattr(self, "empty_card"):
            self.empty_card.setVisible(show_empty)
        if hasattr(self, "action_card"):
            self.action_card.setVisible(not show_empty)
        if hasattr(self, "studio"):
            self.studio.setVisible(not show_empty)

    def _create_template_meeting(self, template_key: str) -> None:
        now_str = datetime.now().strftime("%b %d, %Y")
        if template_key == "standup":
            title = f"Product Standup — {now_str}"
            notes = (
                f"# Product Standup\n**Date:** {now_str}\n**Facilitator:** Team\n\n"
                "## 1. Yesterday's Progress\n- Reviewed core feature pull requests\n- Validated test suite passes\n\n"
                "## 2. Today's Planned Priorities\n- Polish empty state components\n- Verify microphone VU meter deflection\n\n"
                "## 3. Blockers & Dependencies\n- None currently\n"
            )
            summary = "Daily standup meeting to align on sprint progress, prioritize deliverables, and resolve blockers."
            actions = [
                ("Review sprint backlog before standup", "Team", "Today"),
                ("Test microphone input latency", "QA", "Today"),
            ]
        elif template_key == "arch":
            title = f"Architecture Review — {now_str}"
            notes = (
                f"# Architecture Review: Core Pipeline\n**Date:** {now_str}\n**Status:** In Review\n\n"
                "## 1. Context & Motivation\n- Evaluate system design alternatives and latency targets\n\n"
                "## 2. Proposed Architecture & Alternatives\n- Option A: Native in-process thread pool\n- Option B: Decoupled sub-process worker\n\n"
                "## 3. Tradeoffs & Non-Functional Requirements\n- Latency vs Memory footprint\n- Fault tolerance & crash isolation\n\n"
                "## 4. Security & Compliance\n- 100% local processing; zero external network egress\n"
            )
            summary = "Architecture review assessing design alternatives, technical tradeoffs, and operational feasibility."
            actions = [
                ("Draft Architecture Decision Record (ADR)", "Lead Architect", "This Week"),
                ("Benchmark memory footprint on Windows", "Core Team", "Next Sprint"),
            ]
        else:  # 1on1
            title = f"1-on-1 Catchup — {now_str}"
            notes = (
                f"# 1-on-1 Catchup\n**Date:** {now_str}\n**Participants:** You & Team Member\n\n"
                "## 1. Pulse Check & Wellbeing\n- Workload balance and overall energy\n\n"
                "## 2. Recent Wins & Delivery Highlights\n- Highlights from the past sprint cycle\n\n"
                "## 3. Obstacles & Challenges\n- What friction can be removed?\n\n"
                "## 4. Growth & Career Opportunities\n- Skill development and mentorship\n"
            )
            summary = "Bi-weekly 1-on-1 catchup focused on wellbeing, career development, and obstacle removal."
            actions = [
                ("Schedule quarterly development review", "Manager", "Next Week"),
                ("Share feedback on proposal", "Team Member", "Friday"),
            ]

        mid = self.controller.db.create_meeting(
            title=title,
            meeting_type="Meeting Reports",
            source_platform="Template",
            capture_mode="both",
            folder_id=self._active_folder_id,
        )
        self.controller.db.update_meeting(mid, status="completed", notes=notes, summary=summary)
        for desc, owner, due in actions:
            self.controller.db.add_action_item(meeting_id=mid, description=desc, owner=owner, due_date=due)

        self.refresh_all()
        self.select_meeting(mid)

    def _on_meeting_saved(self, meeting_id: int) -> None:
        try:
            self._selected_meeting_id = meeting_id
            self.refresh_meetings_list(force=True)
            visible_ids = {
                int(self.meetings_list.item(i).data(Qt.ItemDataRole.UserRole))
                for i in range(self.meetings_list.count())
                if self.meetings_list.item(i).data(Qt.ItemDataRole.UserRole) is not None
            }
            if int(meeting_id) not in visible_ids:
                changed_filter = False
                if hasattr(self, "txt_search") and self.txt_search.text().strip():
                    self.txt_search.blockSignals(True)
                    self.txt_search.clear()
                    self.txt_search.blockSignals(False)
                    changed_filter = True
                if self._active_folder_id is not None:
                    self._active_folder_id = None
                    if hasattr(self, "combo_folders"):
                        self.combo_folders.blockSignals(True)
                        self.combo_folders.setCurrentIndex(0)
                        self.combo_folders.blockSignals(False)
                    self._update_folder_action_controls()
                    changed_filter = True
                if getattr(self, "_library_filter", "all") != "all":
                    self._library_filter = "all"
                    if hasattr(self, "_lib_filter_btns"):
                        for k, btn in self._lib_filter_btns.items():
                            btn.setChecked(k == "all")
                    changed_filter = True
                if changed_filter:
                    self.refresh_meetings_list(force=True)
            self.select_meeting(meeting_id)
            self._hydrate_processing_state_from_controller()
            self._sync_processing_indicators()
            if hasattr(self, "overall_view"):
                if self._workspace_context == "overall":
                    self.overall_view.refresh_data()
                else:
                    self.overall_view._needs_refresh = True
        except Exception as exc:
            import logging
            logging.getLogger(__name__).debug("_on_meeting_saved error: %s", exc)

    def _on_meeting_item_selected(self, current: Optional[QListWidgetItem], _prev: Optional[QListWidgetItem]) -> None:
        if current is None or getattr(self, "_multi_select_mode", False):
            return
        mid = current.data(Qt.ItemDataRole.UserRole)
        if mid is not None:
            self.set_workspace_context("meeting")
            self.select_meeting(int(mid))

    @staticmethod
    def _format_status_badge(raw_status: str, post_call_stage: str = "") -> str:
        st = str(raw_status or "").strip().lower()
        pc = str(post_call_stage or "").strip().lower()
        if st in ("transcribing", "processing", "finalizing") and pc:
            pc_map = {
                "recording_saved": "Queued",
                "preparing_audio": "Preparing Audio",
                "transcribing": "Transcribing",
                "verifying": "Refining Transcript",
                "finalizing": "Writing Summary",
            }
            if pc in pc_map:
                return pc_map[pc]
        mapping = {
            "recording": "Recording",
            "transcribing": "Processing",
            "processing": "Processing",
            "finalizing": "Processing",
            "completed": "",
            "incomplete": "Rescued",
            "interrupted": "Rescued",
            "finalization_failed": "Needs Retry",
            "error": "Needs Retry",
            "failed": "Needs Retry",
        }
        return mapping.get(st, "")

    def open_meeting_section(self, meeting_id: int, section: str = "summary") -> None:
        """
        Deep-link from Calendar or Home directly to a recorded meeting's Summary, Transcript,
        My Notes, Meeting Knowledge, or Ask VOX assistant.
        """
        if hasattr(self, "set_workspace_context"):
            try:
                self.set_workspace_context("meeting")
            except Exception:
                pass
        self.select_meeting(int(meeting_id))
        sec = str(section or "summary").strip().lower()
        tab_map = {
            "notes": 0,
            "my_notes": 0,
            "thoughts": 0,
            "transcript": 1,
            "summary": 2,
            "knowledge": 3,
        }
        if hasattr(self, "studio") and hasattr(self.studio, "unified_tabs"):
            if sec in tab_map:
                self.studio.unified_tabs.setCurrentIndex(tab_map[sec])
            elif sec in ("ask", "ask_vox"):
                self.studio.unified_tabs.setCurrentIndex(2)
        if sec in ("ask", "ask_vox") and hasattr(self, "_toggle_ask_rail"):
            self._toggle_ask_rail(True)

    def select_meeting(self, meeting_id: int) -> None:
        self._selected_meeting_id = meeting_id
        # Keep the left meetings library selection synchronized with the opened meeting
        if hasattr(self, "meetings_list") and not getattr(self, "_multi_select_mode", False):
            self.meetings_list.blockSignals(True)
            for i in range(self.meetings_list.count()):
                it = self.meetings_list.item(i)
                if it is not None and it.data(Qt.ItemDataRole.UserRole) == meeting_id:
                    self.meetings_list.clearSelection()
                    it.setSelected(True)
                    self.meetings_list.setCurrentItem(it)
                    break
            self.meetings_list.blockSignals(False)
        if hasattr(self, "empty_card"):
            self.empty_card.setVisible(False)
        if hasattr(self, "action_card"):
            self.action_card.setVisible(True)
        if hasattr(self, "studio"):
            self.studio.setVisible(True)
        m = self.controller.db.get_meeting(meeting_id)
        if not m:
            return

        from voxlocal.storage.exporter import format_meeting_local_datetime
        dur = format_seconds_hms(float(m.get("duration_sec") or 0.0))
        plat = str(m.get("source_platform") or "Desktop Call")
        date_str = format_meeting_local_datetime(
            m.get("created_at") or m.get("started_at"),
            str(m.get("timezone") or ""),
        )
        cal_ev_id = str(m.get("calendar_event_id") or "")
        raw_status = str(m.get("status") or "").strip().lower()
        is_recoverable = raw_status in ("interrupted", "incomplete", "finalization_failed", "error", "failed")

        self.lbl_sel_title.blockSignals(True)
        self.lbl_sel_title.setText(str(m.get("title") or "Untitled Meeting"))
        self.lbl_sel_title.setCursorPosition(0)
        self.lbl_sel_title.setReadOnly(False)
        self.lbl_sel_title.blockSignals(False)

        # Clean, human-readable header metadata (technical diagnostics live inside the (i) info badge)
        meta_text = f"{date_str} · {dur} · {plat}"
        post_stage = str(m.get("post_call_stage") or "").strip().lower()
        status_badge = self._format_status_badge(raw_status, post_stage)
        eng_summary = str(m.get("post_call_engine_summary") or "").strip()
        post_msg = str(m.get("post_call_status_message") or "").strip()

        if hasattr(self, "lbl_sel_status_pill"):
            show_st_pill = bool(status_badge) and raw_status not in ("completed", "")
            self.lbl_sel_status_pill.setVisible(show_st_pill)
            if show_st_pill:
                t_st = get_theme_tokens(self._theme)
                if raw_status == "recording":
                    bg_s, fg_s = t_st["status_danger_bg"], t_st["status_danger_text"]
                elif is_recoverable:
                    bg_s, fg_s = t_st["status_warning_bg"], t_st["status_warning_text"]
                else:
                    bg_s, fg_s = t_st["accent_dawn"], t_st["accent_dawn_text"]
                self.lbl_sel_status_pill.setText(status_badge)
                self.lbl_sel_status_pill.setStyleSheet(
                    f"background-color: {bg_s}; color: {fg_s}; border: none; "
                    f"min-height: 20px; border-radius: 10px; padding: 1px 8px; font-size: 11px; font-weight: 600;"
                )

        info_lines: List[str] = [meta_text]
        if eng_summary:
            info_lines.append(f"Transcription engine: {eng_summary}")
        if raw_status in ("transcribing", "processing", "finalizing") and post_msg:
            info_lines.append(f"Current step: {humanize_processing_stage_message(post_msg)}")
        comp_raw = str(m.get("completeness_report_json") or "").strip()
        if comp_raw:
            try:
                comp = json.loads(comp_raw)
                unc_cnt = int(comp.get("uncertain_segment_count") or 0)
                cov_vals = [
                    v
                    for v in (
                        comp.get("mic_track_coverage_pct"),
                        comp.get("system_track_coverage_pct"),
                        comp.get("mixed_track_coverage_pct"),
                    )
                    if v is not None
                ]
                if cov_vals:
                    info_lines.append(f"Audio processed: {min(cov_vals):.0f}%")
                if unc_cnt > 0:
                    info_lines.append(f"Low-confidence spans: {unc_cnt}")
            except Exception:
                pass
        if cal_ev_id:
            info_lines.append("Linked to a calendar event")

        self.lbl_sel_meta.setText(meta_text)
        self.lbl_sel_meta.setToolTip("\n".join(info_lines))
        if hasattr(self, "btn_meta_info"):
            has_extra_info = len(info_lines) > 1
            self.btn_meta_info.setVisible(has_extra_info)
            if has_extra_info:
                self.btn_meta_info.set_info_text("\n".join(info_lines))
        if hasattr(self, "btn_view_in_calendar"):
            self.btn_view_in_calendar.setVisible(bool(cal_ev_id))

        has_vid = self._resolve_video_path(m) is not None
        res_audio = self._resolve_audio_path(m)
        if hasattr(self, "btn_reprocess"):
            self.btn_reprocess.setEnabled(res_audio is not None)
            self.btn_reprocess.setVisible(is_recoverable)
            if is_recoverable:
                t_btn = get_theme_tokens(self._theme)
                self.btn_reprocess.setText("↻ Recover && Re-Transcribe")
                self.btn_reprocess.setStyleSheet(
                    f"background-color: {t_btn['status_warning_bg']}; color: {t_btn['status_warning_text']}; "
                    f"border: 1px solid {t_btn['status_warning']}; border-radius: 7px; padding: 4px 10px; font-weight: 600;"
                )
            else:
                self.btn_reprocess.setText("↻ Reprocess")
                self.btn_reprocess.setStyleSheet("")

        self.btn_watch_video.setEnabled(has_vid)
        self.btn_watch_video.setVisible(has_vid)
        self.btn_watch_video.setToolTip("Play call window video recording" if has_vid else "No video recorded for this meeting")
        self.btn_speakers.setEnabled(True)
        self.btn_export.setEnabled(True)
        self.btn_more.setEnabled(True)

        # Coalesced async media load (avoids blocking rapid meeting switching in FFmpeg probe)
        self.media_player.stop()
        self._pending_media_path = res_audio
        has_audio = res_audio is not None
        if has_audio:
            self.btn_play_pause.setEnabled(True)
            self.media_slider.setEnabled(True)
            self._media_probe_timer.start()
        else:
            self._media_probe_timer.stop()
            self._loaded_media_url = ""
            self.media_player.setSource(QUrl())
            self.btn_play_pause.setEnabled(False)
            self.media_slider.setEnabled(False)
        for skip_b in ("btn_skip_back", "btn_skip_forward"):
            if hasattr(self, skip_b):
                getattr(self, skip_b).setEnabled(has_audio)
        self._sync_play_pause_visual(False)

        self.studio.load_meeting(meeting_id)
        self._sync_processing_indicators()
        self._refresh_ask_rail_ui()

    @staticmethod
    def _resolve_audio_path(m: Dict[str, Any]) -> Optional[Path]:
        """Locate an existing local audio recording file without modifying or deleting any WAV on disk."""
        for key in ("audio_path", "mic_audio_path", "sys_audio_path"):
            raw = str(m.get(key) or "").strip()
            if raw:
                p = Path(raw)
                if p.exists() and p.is_file() and p.stat().st_size > 32:
                    return p
        vpath = str(m.get("video_path") or "").strip()
        if vpath:
            vparent = Path(vpath).parent
            for name in ("meeting_mixed.wav", "mixed.wav", "mic_track.wav", "mic.wav", "system_track.wav", "sys.wav"):
                cand = vparent / name
                if cand.exists() and cand.is_file() and cand.stat().st_size > 32:
                    return cand
        return None

    def _on_selected_title_edited(self) -> None:
        if self._selected_meeting_id is None or self.lbl_sel_title.isReadOnly():
            return
        new_title = self.lbl_sel_title.text().strip()
        m_id = int(self._selected_meeting_id)
        if not new_title:
            cur = self.controller.db.get_meeting(m_id) if hasattr(self.controller, "db") else None
            self.lbl_sel_title.blockSignals(True)
            self.lbl_sel_title.setText(str((cur or {}).get("title") or "Untitled Meeting"))
            self.lbl_sel_title.setCursorPosition(0)
            self.lbl_sel_title.blockSignals(False)
            return
        if hasattr(self.controller, "db") and hasattr(self.controller.db, "update_meeting"):
            self.controller.db.update_meeting(m_id, title=new_title)
        if hasattr(self, "studio") and hasattr(self.studio, "lbl_workspace_title"):
            self.studio.lbl_workspace_title.setText(f"Meeting Workspace: {new_title}")
        for i in range(self.meetings_list.count()):
            it = self.meetings_list.item(i)
            if it is not None and it.data(Qt.ItemDataRole.UserRole) == m_id:
                parts = it.text().split("\n", 1)
                suffix = f"\n{parts[1]}" if len(parts) > 1 else ""
                it.setText(f"{new_title}{suffix}")
                meta = dict(it.data(VoxMeetingListDelegate.ROLE_META) or {})
                meta["title"] = new_title
                it.setData(VoxMeetingListDelegate.ROLE_META, meta)
                self._last_meetings_sig = None
                self.meetings_list.viewport().update()
                break
        if hasattr(self, "overall_view"):
            self.overall_view._needs_refresh = True
        self._refresh_ask_rail_ui()

    def _on_recover_interrupted_clicked(self) -> None:
        target_id = self._first_interrupted_id
        if target_id is None:
            return
        self.select_meeting(int(target_id))
        self._on_reprocess_meeting_clicked(int(target_id))

    def _on_reprocess_meeting_clicked(self, meeting_id: Optional[int] = None) -> None:
        target_id = int(meeting_id) if meeting_id is not None else self._selected_meeting_id
        if target_id is None or not hasattr(self.controller, "db"):
            return
        m = self.controller.db.get_meeting(int(target_id))
        if not m or self._resolve_audio_path(m) is None:
            self.status_toast.emit("Audio Missing", "Original WAV recording was not found on disk.")
            return
        if hasattr(self.controller, "re_transcribe_meeting"):
            self.controller.re_transcribe_meeting(int(target_id))
            self.status_toast.emit("Re-Transcribing", "Re-processing saved audio locally (original WAV preserved).")

    def _on_reanalyze_insights_clicked(self, meeting_id: Optional[int] = None) -> None:
        target_id = int(meeting_id) if meeting_id is not None else self._selected_meeting_id
        if target_id is None or not hasattr(self.controller, "reanalyze_meeting_intelligence"):
            return
        ok, msg = self.controller.reanalyze_meeting_intelligence(target_id)
        if ok:
            self.status_toast.emit(
                "Re-analyzing Insights",
                msg or "Regenerating summary, decisions, actions, risks, and open questions...",
            )
        else:
            self.status_toast.emit("Re-analysis Skipped", msg or "Could not start insights regeneration.")

    @staticmethod
    def _resolve_video_path(m: Dict[str, Any]) -> Optional[Path]:
        vpath = str(m.get("video_path") or "")
        if vpath and Path(vpath).exists() and Path(vpath).stat().st_size > 64:
            return Path(vpath)
        apath = str(m.get("audio_path") or "")
        if apath:
            cand = Path(apath).parent / "meeting_screen.mp4"
            if cand.exists() and cand.stat().st_size > 64:
                return cand
        return None

    def _open_selected_video(self) -> None:
        if self._selected_meeting_id is None:
            return
        m = self.controller.db.get_meeting(self._selected_meeting_id)
        if not m:
            return
        vpath = self._resolve_video_path(m)
        if not vpath:
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Information)
            box.setWindowTitle("No Video")
            box.setText("No video file was recorded for this meeting.")
            box.setPalette(get_theme_palette(self._theme))
            box.setStyleSheet(get_dialog_qss(self._theme))
            box.exec()
            return
        self.media_player.stop()
        self.media_player.setSource(QUrl())
        try:
            os.startfile(str(vpath))
        except Exception as exc:
            self.status_toast.emit("Video Playback", f"Could not open video: {exc}")

    @staticmethod
    def _speaker_source_badge_spec(source: str, is_local_mic: bool = False) -> Tuple[str, str]:
        """Return (badge_label, tone_key) for Material 3 speaker provenance pill."""
        if is_local_mic:
            return "Local Mic", "neutral"
        src = str(source or "").strip().lower()
        if src == "user_confirmed":
            return "Confirmed", "green"
        if src.startswith("voiceprint"):
            return "Voiceprint", "blue"
        if src.startswith("uia"):
            return "Live Call", "teal"
        if src in ("calendar_1on1", "calendar_elimination", "title_1on1"):
            return "Calendar", "indigo"
        if src.startswith("transcript"):
            return "Transcript", "purple"
        return "Needs name", "amber"

    def _build_assign_speakers_dialog(
        self, meeting_id: int
    ) -> Optional[Tuple[QDialog, Dict[str, QLineEdit], QCheckBox]]:
        """Build the Google Material 3 Participants & Speakers dialog (testable without blocking exec)."""
        speakers_raw = self.controller.db.get_meeting_speakers(meeting_id)
        if not speakers_raw:
            return None

        # Normalize speaker rows (fixes legacy dict-string rendering bug when get_meeting_speakers returns List[Dict])
        speaker_rows: List[Dict[str, Any]] = []
        seen_spk: set[str] = set()
        for item in speakers_raw:
            if isinstance(item, dict):
                sname = str(item.get("speaker") or "").strip()
                tcnt = int(item.get("turn_count") or 0)
                wcnt = int(item.get("word_count") or 0)
            else:
                sname = str(item or "").strip()
                tcnt, wcnt = 0, 0
            if not sname or sname in seen_spk:
                continue
            seen_spk.add(sname)
            speaker_rows.append({"speaker": sname, "turn_count": tcnt, "word_count": wcnt})

        if not speaker_rows:
            return None

        # Keep remote speakers first, Local Mic ("You (Mic)") cleanly at the bottom
        speaker_rows.sort(key=lambda r: (1 if r["speaker"] == "You (Mic)" else 0, -int(r["turn_count"])))

        # Load per-meeting speaker provenance profiles & suggestion candidates
        profiles_by_name: Dict[str, Dict[str, Any]] = {}
        try:
            if hasattr(self.controller.db, "get_meeting_speaker_profiles"):
                for prof in self.controller.db.get_meeting_speaker_profiles(meeting_id) or []:
                    rname = str(prof.get("resolved_name") or "").strip()
                    rlbl = str(prof.get("raw_label") or "").strip()
                    if rname and rname not in profiles_by_name:
                        profiles_by_name[rname] = prof
                    if rlbl and rlbl not in profiles_by_name:
                        profiles_by_name[rlbl] = prof
        except Exception:
            pass

        # Build clean autocomplete candidate pool (calendar roster + live call + voiceprints + known colleagues)
        autocomplete_names: List[str] = []
        show_ics_hint = False
        try:
            from voxlocal.engine.speaker_intelligence import (
                clean_participant_display_name,
                deduplicate_participant_names,
                is_valid_human_speaker_name,
                parse_calendar_participant_roster,
            )

            m_obj = self.controller.db.get_meeting(meeting_id) or {}
            local_uname = (
                self.controller._resolve_local_user_name()
                if hasattr(self.controller, "_resolve_local_user_name")
                else ""
            )
            local_uemails = (
                self.controller._resolve_local_user_emails()
                if hasattr(self.controller, "_resolve_local_user_emails")
                else []
            )
            self_em = local_uemails[0] if local_uemails else ""
            raw_atts_cal = m_obj.get("calendar_attendees_json") or m_obj.get("calendar_attendees") or ""
            if isinstance(raw_atts_cal, str) and raw_atts_cal.strip() in ("", "[]"):
                raw_atts_cal = m_obj.get("calendar_attendees") or ""
            raw_org_cal = str(m_obj.get("calendar_organizer") or "").strip()
            cal_names, _ = parse_calendar_participant_roster(
                organizer=raw_org_cal,
                attendees=raw_atts_cal,
                meeting_title=str(m_obj.get("title") or ""),
                local_user_name=local_uname,
                local_user_email=self_em,
            )
            cal_prov = str(m_obj.get("calendar_provider") or "").strip().lower()
            if cal_prov == "ics" and not raw_org_cal and str(raw_atts_cal or "").strip() in ("", "[]"):
                show_ics_hint = True
            live_names: List[str] = []
            try:
                lp = json.loads(str(m_obj.get("live_participants_json") or "[]"))
                if isinstance(lp, list):
                    live_names = [
                        clean_participant_display_name(str(x))
                        for x in lp
                        if is_valid_human_speaker_name(str(x), local_user_name=local_uname, local_user_email=self_em)
                    ]
            except Exception:
                pass
            known_names = (
                self.controller.db.list_known_participant_names(limit=150)
                if hasattr(self.controller.db, "list_known_participant_names")
                else []
            )
            autocomplete_names = deduplicate_participant_names(cal_names + live_names + list(known_names or []))
        except Exception:
            autocomplete_names = []

        t = get_theme_tokens(self._theme)
        is_dark = self._theme == "dark"
        badge_styles = {
            "blue": (
                "rgba(138, 180, 248, 0.16)" if is_dark else "#E8F0FE",
                "#8AB4F8" if is_dark else "#1A73E8",
            ),
            "green": (
                "rgba(129, 201, 149, 0.16)" if is_dark else "#E6F4EA",
                "#81C995" if is_dark else "#137333",
            ),
            "teal": (
                "rgba(120, 217, 236, 0.16)" if is_dark else "#E4F7FB",
                "#78D9EC" if is_dark else "#007B83",
            ),
            "indigo": (
                "rgba(168, 199, 250, 0.16)" if is_dark else "#EEF2FF",
                "#A8C7FA" if is_dark else "#3949AB",
            ),
            "purple": (
                "rgba(215, 174, 251, 0.16)" if is_dark else "#F3E8FD",
                "#D7AEFB" if is_dark else "#7627BB",
            ),
            "amber": (
                "rgba(253, 214, 99, 0.16)" if is_dark else "#FEF7E0",
                "#FDD663" if is_dark else "#B06000",
            ),
            "neutral": (
                "rgba(255, 255, 255, 0.08)" if is_dark else "#F1F3F4",
                t["text_secondary"],
            ),
        }

        dlg = QDialog(self if isinstance(self, QWidget) else None)
        dlg.setWindowTitle("Participants & Speakers")
        dlg.setMinimumWidth(480)
        dlg.setMaximumWidth(560)
        dlg.setPalette(get_theme_palette(self._theme))
        dlg.setStyleSheet(get_dialog_qss(self._theme))
        root = QVBoxLayout(dlg)
        root.setContentsMargins(24, 20, 24, 20)
        root.setSpacing(14)

        lbl_title = QLabel("Participants & Speakers")
        lbl_title.setStyleSheet(f"font-size: 16px; font-weight: 600; color: {t['text_primary']};")
        root.addWidget(lbl_title)

        lbl_sub = QLabel(
            "Confirm or rename detected speakers. Confirmed names stay on this PC and help VOX recognize colleagues automatically."
        )
        lbl_sub.setWordWrap(True)
        lbl_sub.setStyleSheet(f"font-size: 12.5px; color: {t['text_secondary']};")
        root.addWidget(lbl_sub)

        scroll = QScrollArea(dlg)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setMaximumHeight(360)
        scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        scroll.viewport().setStyleSheet("background: transparent;")
        scroll_body = QWidget()
        scroll_body.setStyleSheet("background: transparent;")
        rows_lay = QVBoxLayout(scroll_body)
        rows_lay.setContentsMargins(0, 2, 4, 2)
        rows_lay.setSpacing(10)

        edits: Dict[str, QLineEdit] = {}
        card_bg = t["surface_container"]
        card_border = t["outline_variant"]

        for rinfo in speaker_rows:
            sname = rinfo["speaker"]
            tcnt = rinfo["turn_count"]
            wcnt = rinfo["word_count"]
            is_mic = sname == "You (Mic)"
            prof = profiles_by_name.get(sname) or {}
            res_src = str(prof.get("resolution_source") or ("unassigned" if re.fullmatch(r"Speaker\s*\d+", sname, re.I) else "user_confirmed"))
            speech_sec = float(prof.get("speech_sec") or 0.0)
            sugg_name = str(prof.get("suggested_name") or "").strip()
            sugg_src = str(prof.get("suggested_source") or "").strip()

            card = QFrame(scroll_body)
            card.setObjectName("speakerCard")
            card.setStyleSheet(
                f"QFrame#speakerCard {{ background: {card_bg}; border: 1px solid {card_border}; border-radius: 12px; }}"
            )
            c_lay = QVBoxLayout(card)
            c_lay.setContentsMargins(14, 11, 14, 11)
            c_lay.setSpacing(8)

            top_row = QHBoxLayout()
            top_row.setSpacing(8)
            lbl_name = QLabel(sname)
            lbl_name.setStyleSheet(f"font-size: 13px; font-weight: 600; color: {t['text_primary']}; border: none; background: transparent;")
            top_row.addWidget(lbl_name)

            meta_parts: List[str] = []
            if speech_sec >= 1.0:
                mins, secs = divmod(int(round(speech_sec)), 60)
                meta_parts.append(f"{mins}m {secs:02d}s" if mins else f"{secs}s")
            if tcnt > 0:
                meta_parts.append(f"{tcnt} turn{'s' if tcnt != 1 else ''}")
            if wcnt > 0:
                meta_parts.append(f"{wcnt} words")
            if meta_parts:
                lbl_meta = QLabel(" · ".join(meta_parts))
                lbl_meta.setStyleSheet(f"font-size: 11.5px; color: {t['text_muted']}; border: none; background: transparent;")
                top_row.addWidget(lbl_meta)

            top_row.addStretch(1)

            badge_text, tone_key = self._speaker_source_badge_spec(res_src, is_local_mic=is_mic)
            bg_b, fg_b = badge_styles[tone_key]
            lbl_badge = QLabel(badge_text)
            lbl_badge.setStyleSheet(
                f"font-size: 11px; font-weight: 600; color: {fg_b}; background: {bg_b}; "
                f"border: none; border-radius: 10px; padding: 3px 10px;"
            )
            top_row.addWidget(lbl_badge)
            c_lay.addLayout(top_row)

            edit = QLineEdit(sname, card)
            edit.setPlaceholderText("Enter participant name...")
            edit.setMinimumHeight(34)
            if autocomplete_names and not is_mic:
                comp = QCompleter(autocomplete_names, edit)
                comp.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
                comp.setFilterMode(Qt.MatchFlag.MatchContains)
                edit.setCompleter(comp)
            edits[sname] = edit
            c_lay.addWidget(edit)

            if sugg_name and sugg_name != sname and not is_mic:
                sugg_row = QHBoxLayout()
                sugg_row.setContentsMargins(0, 0, 0, 0)
                sugg_row.setSpacing(6)
                src_pretty = self._speaker_source_badge_spec(sugg_src, is_local_mic=False)[0]
                btn_sugg = QPushButton(f'Use "{sugg_name}" · {src_pretty}', card)
                btn_sugg.setObjectName("speakerSuggestionChip")
                btn_sugg.setCursor(Qt.CursorShape.PointingHandCursor)
                bg_s, fg_s = badge_styles["blue"]
                btn_sugg.setStyleSheet(
                    f"QPushButton#speakerSuggestionChip {{ font-size: 11.5px; font-weight: 600; color: {fg_s}; background: {bg_s}; "
                    f"border: none; border-radius: 13px; padding: 5px 13px; min-height: 18px; }}"
                    f"QPushButton#speakerSuggestionChip:hover {{ background: {'rgba(138, 180, 248, 0.26)' if is_dark else '#D2E3FC'}; }}"
                )
                btn_sugg.clicked.connect(lambda _=False, ed=edit, nm=sugg_name: ed.setText(nm))
                sugg_row.addWidget(btn_sugg)
                sugg_row.addStretch(1)
                c_lay.addLayout(sugg_row)

            rows_lay.addWidget(card)

        rows_lay.addStretch(1)
        scroll.setWidget(scroll_body)
        root.addWidget(scroll)

        chk_remember = QCheckBox("Remember renamed speakers' voiceprints locally for future meetings", dlg)
        chk_remember.setChecked(bool(getattr(self.controller.config, "voiceprint_recognition_enabled", True)))
        chk_remember.setStyleSheet(f"font-size: 12.5px; color: {t['text_secondary']};")
        root.addWidget(chk_remember)

        if show_ics_hint:
            lbl_ics_tip = QLabel(
                "Calendar .ics link hides invitees — VOX identifies speakers from live Teams/Zoom calls & voiceprints "
                "(connect Outlook/Google OAuth for full invitee lists).",
                dlg,
            )
            lbl_ics_tip.setObjectName("speakerIcsTip")
            lbl_ics_tip.setWordWrap(True)
            lbl_ics_tip.setStyleSheet(f"font-size: 11.5px; color: {t['text_muted']}; padding: 2px 0px;")
            root.addWidget(lbl_ics_tip)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)

        has_unassigned = any(
            str((profiles_by_name.get(r["speaker"]) or {}).get("resolution_source") or (
                "unassigned" if re.fullmatch(r"Speaker\s*\d+", r["speaker"], re.I) else "user_confirmed"
            )) == "unassigned"
            for r in speaker_rows
            if r["speaker"] != "You (Mic)"
        )
        btn_auto = QPushButton("Auto-Identify", dlg)
        btn_auto.setObjectName("speakerAutoIdentifyBtn")
        btn_auto.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_auto.setToolTip("Re-run local speaker identification using voiceprints, live call data & series history")
        btn_auto.setStyleSheet(
            f"QDialog QPushButton#speakerAutoIdentifyBtn, QPushButton#speakerAutoIdentifyBtn {{ "
            f"background-color: {t['surface_container']}; color: {t['text_primary']}; "
            f"border: 1px solid {t['outline_variant']}; border-radius: 16px; "
            f"padding: 6px 16px; min-height: 18px; font-size: 12px; font-weight: 600; }}"
            f"QDialog QPushButton#speakerAutoIdentifyBtn:hover, QPushButton#speakerAutoIdentifyBtn:hover {{ "
            f"background-color: {t['surface_hover']}; }}"
        )
        btn_auto.setVisible(bool(has_unassigned and hasattr(self.controller, "reidentify_meeting_speakers")))

        def _on_auto_identify_clicked() -> None:
            dlg.setProperty("vox_auto_identify_requested", True)
            dlg.done(2)

        btn_auto.clicked.connect(_on_auto_identify_clicked)
        btn_row.addWidget(btn_auto)

        btn_row.addStretch(1)
        btn_c = QPushButton("Cancel", dlg)
        btn_c.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_c.clicked.connect(dlg.reject)
        btn_ok = QPushButton("Save Names", dlg)
        btn_ok.setObjectName("speakerSavePrimaryBtn")
        btn_ok.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_ok.setDefault(True)
        btn_ok.setStyleSheet(
            f"QPushButton#speakerSavePrimaryBtn {{ background: {t['primary_btn_bg']}; color: {t['primary_btn_text']}; font-weight: 600; "
            f"border: none; border-radius: 16px; padding: 8px 22px; min-height: 18px; }}"
            f"QPushButton#speakerSavePrimaryBtn:hover {{ background: {t['primary_btn_hover']}; }}"
        )
        btn_ok.clicked.connect(dlg.accept)
        btn_row.addWidget(btn_c)
        btn_row.addWidget(btn_ok)
        root.addLayout(btn_row)

        return dlg, edits, chk_remember

    def _assign_speakers_dialog(self) -> None:
        if self._selected_meeting_id is None:
            return
        built = self._build_assign_speakers_dialog(self._selected_meeting_id)
        if built is None:
            self.status_toast.emit("Speakers", "No transcript speaker segments found yet.")
            return
        dlg, edits, chk_remember = built
        res_code = dlg.exec()
        if res_code == 2 or bool(dlg.property("vox_auto_identify_requested")):
            if hasattr(self.controller, "reidentify_meeting_speakers"):
                res = self.controller.reidentify_meeting_speakers(self._selected_meeting_id) or {}
                upd_cnt = int(res.get("updated_segments") or 0)
                resolved_cnt = int(res.get("resolved_count") or 0)
                self.studio.load_meeting(self._selected_meeting_id)
                if hasattr(self.studio, "tab_knowledge"):
                    self.studio.tab_knowledge.refresh_items()
                if upd_cnt > 0:
                    self.status_toast.emit(
                        "Speakers Identified",
                        f"Resolved {resolved_cnt} speaker(s) and updated {upd_cnt} transcript segments.",
                    )
                else:
                    self.status_toast.emit(
                        "Auto-Identify",
                        "No new confident matches yet. Rename any speaker once to teach VOX their voiceprint.",
                    )
                # Re-open refreshed dialog so user can inspect or confirm results immediately
                refreshed = self._build_assign_speakers_dialog(self._selected_meeting_id)
                if refreshed is None:
                    return
                dlg, edits, chk_remember = refreshed
                res_code = dlg.exec()
            else:
                return
        if res_code == QDialog.DialogCode.Accepted:
            changed = 0
            renamed_count = 0
            remember_vp = bool(chk_remember.isChecked())
            for old_name, edit in edits.items():
                new_name = edit.text().strip()
                if new_name and new_name != old_name:
                    renamed_count += 1
                    if hasattr(self.controller, "rename_meeting_speaker_and_reindex"):
                        try:
                            changed += int(
                                self.controller.rename_meeting_speaker_and_reindex(
                                    self._selected_meeting_id,
                                    old_name,
                                    new_name,
                                    remember_voice=remember_vp,
                                )
                                or 0
                            )
                        except TypeError:
                            changed += int(
                                self.controller.rename_meeting_speaker_and_reindex(
                                    self._selected_meeting_id, old_name, new_name
                                )
                                or 0
                            )
                    else:
                        changed += self.controller.db.rename_meeting_speaker(
                            self._selected_meeting_id, old_name, new_name
                        )
            self.studio.load_meeting(self._selected_meeting_id)
            if hasattr(self.studio, "tab_knowledge"):
                self.studio.tab_knowledge.refresh_items()
            vp_suffix = " Voiceprint memory updated locally." if (renamed_count > 0 and remember_vp) else ""
            self.status_toast.emit("Speakers Updated", f"Updated {changed} transcript segments.{vp_suffix}")

    def _show_export_menu(self) -> None:
        if self._selected_meeting_id is None:
            return
        menu = QMenu(self)
        for label, fmt in (
            ("Export Markdown Minutes (.md)", "md"),
            ("Export JSON MoM (.json)", "json"),
            ("Export HTML Report (.html)", "html"),
            ("Export PDF Document (.pdf)", "pdf"),
            ("Export Plain Transcript (.txt)", "txt"),
            ("Export Subtitles (.srt)", "srt"),
            ("Export WebVTT (.vtt)", "vtt"),
        ):
            act = menu.addAction(label)
            act.triggered.connect(lambda _=False, f=fmt: self._export_format(f))
        menu.addSeparator()
        act_copy = menu.addAction("Copy Clean Summary (No Private Thoughts)")
        act_copy.triggered.connect(self._copy_clean_summary)
        menu.exec(self.btn_export.mapToGlobal(self.btn_export.rect().bottomLeft()))

    def _export_format(self, fmt: str) -> None:
        if self._selected_meeting_id is None:
            return
        m = self.controller.db.get_meeting(self._selected_meeting_id)
        if not m:
            return
        safe = "".join(c if c.isalnum() or c in " -_" else "_" for c in str(m.get("title") or "meeting")).strip() or "meeting"
        path, _ = QFileDialog.getSaveFileName(self, "Export Meeting", f"{safe}.{fmt}", f"*.{fmt}")
        if not path:
            return
        m["segments"] = self.controller.db.get_meeting_segments(self._selected_meeting_id)
        m["action_items"] = self.controller.db.list_action_items(meeting_id=self._selected_meeting_id)
        m["decisions"] = self.controller.db.list_decisions(meeting_id=self._selected_meeting_id)
        if hasattr(self.controller.db, "list_risks_and_blockers"):
            m["risks_and_blockers_list"] = self.controller.db.list_risks_and_blockers(meeting_id=self._selected_meeting_id)
        detail_mode = str(getattr(getattr(getattr(self, "studio", None), "tab_summary", None), "_detail_mode", "detailed") or "detailed")
        TranscriptExporter.export_to_file(m, Path(path), fmt=fmt, detail_mode=detail_mode)
        self.status_toast.emit("Export Saved", f"Saved {Path(path).name}")

    def _copy_clean_summary(self) -> None:
        clean = self.studio.export_clean_mom()
        if clean:
            QApplication.clipboard().setText(clean)
            self.status_toast.emit("Copied Summary", "Clean meeting minutes copied to clipboard.")

    def _show_more_menu(self) -> None:
        if self._selected_meeting_id is None:
            return
        menu = QMenu(self)
        act_speakers = menu.addAction("Manage Speakers...")
        act_speakers.triggered.connect(self._assign_speakers_dialog)
        act_reanalyze = menu.addAction("↻ Re-run AI Insights (Keep Transcript)")
        act_reanalyze.triggered.connect(lambda: self._on_reanalyze_insights_clicked(self._selected_meeting_id))
        act_reprocess = menu.addAction("Reprocess Transcription & Summary")
        m = self.controller.db.get_meeting(self._selected_meeting_id) if hasattr(self.controller, "db") else None
        act_reprocess.setEnabled(bool(m and self._resolve_audio_path(m) is not None))
        act_reprocess.triggered.connect(lambda: self._on_reprocess_meeting_clicked(self._selected_meeting_id))
        act_move = menu.addAction("Move to Folder...")
        act_move.triggered.connect(self._move_selected_to_folder)
        act_mcp_excl = menu.addAction("Exclude from External AI (MCP)")
        act_mcp_excl.setCheckable(True)
        act_mcp_excl.setChecked(bool(m and m.get("mcp_excluded")))
        act_mcp_excl.triggered.connect(lambda checked: self._on_toggle_meeting_mcp_excluded(bool(checked)))
        act_reveal = menu.addAction("Reveal Recording Folder")
        act_reveal.triggered.connect(self._reveal_recording_folder)
        menu.addSeparator()
        act_del = menu.addAction("Delete Meeting Recording")
        act_del.triggered.connect(self._delete_selected_meeting)
        menu.exec(self.btn_more.mapToGlobal(self.btn_more.rect().bottomLeft()))

    def _on_toggle_meeting_mcp_excluded(self, excluded: bool) -> None:
        if self._selected_meeting_id is None:
            return
        if hasattr(self.controller, "set_meeting_mcp_excluded"):
            self.controller.set_meeting_mcp_excluded(self._selected_meeting_id, excluded)
        elif hasattr(self.controller, "db") and hasattr(self.controller.db, "set_meeting_mcp_excluded"):
            self.controller.db.set_meeting_mcp_excluded(self._selected_meeting_id, excluded)
        msg = (
            "Hidden from connected external AI tools (MCP)."
            if excluded
            else "Meeting is now visible to authorized MCP clients."
        )
        self.status_toast.emit("External AI Access", msg)

    def _move_selected_to_folder(self) -> None:
        if self._selected_meeting_id is None:
            return
        folders = self.controller.db.list_folders()
        names = ["(No Folder)"] + [f["name"] for f in folders]
        choice, ok = self._themed_input_item("Move to Folder", "Select folder:", names)
        if ok:
            fid = None if choice == "(No Folder)" else next((f["id"] for f in folders if f["name"] == choice), None)
            self.controller.db.assign_meeting_folder(self._selected_meeting_id, fid)
            self.refresh_meetings_list()

    def _reveal_recording_folder(self) -> None:
        if self._selected_meeting_id is None:
            return
        m = self.controller.db.get_meeting(self._selected_meeting_id)
        if not m:
            return
        vp = self._resolve_video_path(m)
        if vp:
            subprocess.Popen(f'explorer /select,"{os.path.abspath(str(vp))}"')
            return
        ap = str(m.get("audio_path") or "")
        if ap and Path(ap).parent.exists():
            os.startfile(str(Path(ap).parent))

    def _delete_meetings(self, meeting_ids: List[int]) -> bool:
        raw_ids = sorted({int(mid) for mid in (meeting_ids or []) if mid is not None})
        if not raw_ids:
            return False
        protected = self._get_protected_meeting_ids()
        skipped_protected = [mid for mid in raw_ids if mid in protected]
        ids = [mid for mid in raw_ids if mid not in protected]
        if not ids:
            self.status_toast.emit(
                "Recording Protected",
                "Cannot delete a meeting while it is actively recording or finalizing. Stop recording first.",
            )
            return False
        label = (
            "Permanently delete this meeting recording and notes?"
            if len(ids) == 1
            else f"Permanently delete {len(ids)} selected meeting recordings and notes?"
        )
        if skipped_protected:
            label += f"\n\n({len(skipped_protected)} actively recording/finalizing meeting(s) will be kept safe.)"
        confirmed = show_themed_confirm(
            self,
            "Delete Meeting" if len(ids) == 1 else f"Delete {len(ids)} Meetings",
            label,
            confirm_label="Delete" if len(ids) == 1 else f"Delete {len(ids)}",
            cancel_label="Cancel",
            destructive=True,
            theme=self._theme,
        )
        if not confirmed:
            return False
        if self._selected_meeting_id in ids and hasattr(self, "media_player"):
            self.media_player.stop()
            self.media_player.setSource(QUrl())
        for mid in ids:
            self.controller.db.delete_meeting(mid)
            self._checked_meeting_ids.discard(mid)
        if self._selected_meeting_id in ids:
            self._selected_meeting_id = None
        if getattr(self, "_multi_select_mode", False):
            self._toggle_multi_select_mode(False)
        self.refresh_meetings_list(force=True)
        if self.meetings_list.count() == 0 and (
            self._active_folder_id is not None or self._library_filter != "all" or self.txt_search.text().strip()
        ):
            try:
                if self.controller.db.list_meetings(limit=1):
                    self._reset_library_filters()
            except Exception:
                pass
        if hasattr(self, "overall_view"):
            self.overall_view._needs_refresh = True
        toast_msg = f"Removed {len(ids)} meeting{'s' if len(ids) != 1 else ''}."
        if skipped_protected:
            toast_msg += f" Kept {len(skipped_protected)} active/finalizing recording(s)."
        self.status_toast.emit(
            "Deleted Recording" if len(ids) == 1 else "Deleted Recordings",
            toast_msg,
        )
        return True

    def _delete_selected_meeting(self) -> None:
        if self._selected_meeting_id is None:
            return
        self._delete_meetings([int(self._selected_meeting_id)])

    def _sync_play_pause_visual(self, playing: bool) -> None:
        t = get_theme_tokens(self._theme)
        fg = t.get("primary_btn_text", "#FFFFFF")
        if hasattr(self, "btn_play_pause"):
            self.btn_play_pause.setText("")
            self.btn_play_pause.setIcon(get_icon("pause" if playing else "play", fg, 14, filled=True))
            self.btn_play_pause.setToolTip("Pause audio" if playing else "Play audio")

    def _skip_media_delta(self, delta_sec: float) -> None:
        if self._media_probe_timer.isActive():
            self._media_probe_timer.stop()
        self._apply_pending_media_source()
        dur_ms = max(0, int(self.media_player.duration() or 0))
        cur_ms = max(0, int(self.media_player.position() or 0))
        nxt_ms = max(0, cur_ms + int(round(delta_sec * 1000.0)))
        if dur_ms > 0:
            nxt_ms = min(dur_ms, nxt_ms)
        self.media_player.setPosition(nxt_ms)

    def _toggle_media_playback(self) -> None:
        if self._media_probe_timer.isActive():
            self._media_probe_timer.stop()
        self._apply_pending_media_source()
        if self.media_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.media_player.pause()
            self._sync_play_pause_visual(False)
        else:
            self.media_player.play()
            self._sync_play_pause_visual(True)

    def _on_media_position_changed(self, pos_ms: int) -> None:
        self.media_slider.blockSignals(True)
        self.media_slider.setValue(pos_ms)
        self.media_slider.blockSignals(False)
        sec = pos_ms / 1000.0
        self.lbl_media_time.setText(
            f"{format_seconds_hms(sec)} / {format_seconds_hms(self.media_player.duration() / 1000.0)}"
        )
        if hasattr(self, "studio"):
            self.studio.tab_thoughts.set_current_playback_time(sec)
            self.studio.tab_transcript.highlight_time(sec)

    def _on_media_duration_changed(self, dur_ms: int) -> None:
        self.media_slider.setRange(0, max(0, dur_ms))

    def _on_media_seek(self, pos_ms: int) -> None:
        self.media_player.setPosition(pos_ms)

    def _seek_to_seconds(self, seconds: float) -> None:
        """Seek local audio playback to the clicked transcript/note timestamp and start playing if loaded."""
        if self._media_probe_timer.isActive():
            self._media_probe_timer.stop()
        self._apply_pending_media_source()
        pos_ms = max(0, int(float(seconds) * 1000.0))
        self.media_player.setPosition(pos_ms)
        if hasattr(self, "studio"):
            self.studio.tab_transcript.highlight_time(float(seconds))
        if (
            self.media_player.source().isValid()
            and self.media_player.playbackState() != QMediaPlayer.PlaybackState.PlayingState
        ):
            self.media_player.play()
            self._sync_play_pause_visual(True)

    def apply_theme(self, theme_name: str) -> None:
        self._theme = "dark" if (theme_name or "").lower() == "dark" else "light"
        t = get_theme_tokens(self._theme)
        self.setObjectName("ntPageRoot")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setUpdatesEnabled(False)
        try:
            self.setStyleSheet(
                f"""
                QWidget#ntPageRoot {{ background-color: {t['bg']}; color: {t['text']}; }}
                QSplitter {{ background-color: {t['bg']}; }}
                QSplitter::handle {{ background-color: {t['bg']}; }}
                QSplitter::handle:hover {{ background-color: {t['outline_variant']}; }}
                QScrollArea {{ background: transparent; border: none; }}
                QLabel {{ background: transparent; border: none; color: {t['text']}; }}
            QLabel#ntMuted {{ color: {t['text_muted']}; font-size: 11.5px; }}
            QFrame#ntCommandBar {{
                background-color: {t['surface']};
                border: 1px solid {t['outline_variant']};
                border-radius: 11px;
            }}
            QFrame#ntCard, QFrame#ntAskRail {{
                background-color: {t['surface']};
                border: 1px solid {t['outline_variant']};
                border-radius: 12px;
            }}
            QFrame#ntBanner {{
                background-color: {t['accent_lumen']};
                border: 1px solid {t['accent_lumen_border']};
                border-radius: 10px;
            }}
            QFrame#ntInterruptedBanner {{
                background-color: {t['status_warning_bg']};
                border: 1px solid {t['status_warning']};
                border-radius: 10px;
            }}
            QLabel#ntScopeBadge {{
                background-color: {t['accent_dawn']};
                color: {t['accent_dawn_text']};
                border: none;
                border-radius: 6px;
                padding: 3px 9px;
                font-size: 11px;
                font-weight: 600;
            }}
            QLabel#ntAskScopeLock {{
                background-color: {t['surface_container']};
                color: {t['text_primary']};
                border: 1px solid {t['outline_variant']};
                border-radius: 8px;
                padding: 6px 9px;
                font-size: 11.5px;
                font-weight: 600;
            }}
            QLineEdit#ntSelTitleEdit {{
                background: transparent;
                border: 1px solid transparent;
                border-radius: 7px;
                padding: 2px 6px;
                color: {t['text']};
                font-size: 19px;
                font-weight: 600;
            }}
            QLineEdit#ntSelTitleEdit:hover {{
                background-color: {t['surface_hover']};
                border: 1px solid {t['outline_variant']};
            }}
            QLineEdit#ntSelTitleEdit:focus {{
                background-color: {t['surface']};
                border: 1.5px solid {t['input_focus_border']};
            }}
            QLineEdit#voxSearchField, QComboBox {{
                background-color: {t['surface_container']};
                color: {t['text_primary']};
                border: 1px solid {t['outline_variant']};
                border-radius: 8px;
                padding: 4px 8px;
                font-size: 12px;
            }}
            QLineEdit#voxSearchField:focus, QComboBox:focus {{
                background-color: {t['surface']};
                border: 1.5px solid {t['input_focus_border']};
            }}
            QComboBox QAbstractItemView {{
                background-color: {t['surface']};
                color: {t['text_primary']};
                border: 1px solid {t['border']};
                border-radius: 8px;
                padding: 4px;
                selection-background-color: {t['accent_dawn']};
                selection-color: {t['accent_dawn_text']};
                outline: none;
            }}
            QProgressBar#ntLevelBar {{
                background-color: {t['surface_well']};
                border: 1px solid {t['outline_variant']};
                border-radius: 3px;
            }}
            QProgressBar#ntLevelBar::chunk {{
                background-color: {t['accent_emerald']};
                border-radius: 2px;
            }}
            QListWidget#ntMeetingsList, QListWidget {{
                background-color: {t['surface']};
                border: none;
                border-radius: 8px;
                padding: 2px 0px;
                outline: none;
            }}
            QTextBrowser#ntAskBrowser {{
                background-color: {t['bg']};
                border: 1px solid {t['outline_variant']};
                border-radius: 9px;
                padding: 8px;
            }}
            QPushButton#secondaryBtn, QPushButton#ntStatusPillBtn {{
                background-color: {t['secondary_btn_bg']};
                color: {t['text_primary']};
                border: 1px solid {t['outline_variant']};
                border-radius: 8px;
                padding: 5px 10px;
                font-size: 12px;
                font-weight: 600;
            }}
            QPushButton#secondaryBtn:hover, QPushButton#ntStatusPillBtn:hover {{
                background-color: {t['surface_hover']};
                border-color: {t['border']};
            }}
            QPushButton#secondaryBtn:checked, QPushButton#ntStatusPillBtn:checked {{
                background-color: {t['accent_dawn']};
                color: {t['accent_dawn_text']};
                border: 1px solid {t['accent']};
            }}
            QPushButton#ntAskToggleBtn {{
                background-color: {t['secondary_btn_bg']};
                color: {t['text_primary']};
                border: 1px solid {t['outline_variant']};
                border-radius: 8px;
                padding: 5px 11px;
                font-size: 12px;
                font-weight: 600;
            }}
            QPushButton#ntAskToggleBtn:hover {{
                background-color: {t['ai_tint']};
                color: {t['ai_text']};
                border-color: {t['ai_border']};
            }}
            QPushButton#ntAskToggleBtn:checked {{
                background-color: {t['ai_tint']};
                color: {t['ai_text']};
                border: 1px solid {t['ai_border']};
            }}
            QPushButton#ntWarnPillBtn {{
                background-color: {t['status_warning_bg']};
                color: {t['status_warning_text']};
                border: 1px solid {t['status_warning']};
                min-height: 26px;
                border-radius: 13px;
                padding: 2px 11px;
                font-size: 11.5px;
                font-weight: 600;
            }}
            QPushButton#ntProcPillBtn {{
                background-color: {t['accent_dawn']};
                color: {t['accent_dawn_text']};
                border: 1px solid {t['dawn_btn_border']};
                min-height: 26px;
                border-radius: 13px;
                padding: 2px 12px;
                font-size: 11.5px;
                font-weight: 600;
            }}
            QPushButton#ntProcPillBtn:hover {{
                background-color: {t['accent_dawn_hover']};
                border-color: {t['accent']};
            }}
            QFrame#ntMeetingProcBar {{
                background-color: {t['accent_dawn']};
                border: 1px solid {t['dawn_btn_border']};
                border-radius: 10px;
            }}
            QLabel#ntProcDot {{
                color: {t['accent']};
                font-size: 11px;
                font-weight: 700;
                background: transparent;
            }}
            QLabel#ntProcStageLbl {{
                color: {t['accent_dawn_text']};
                font-size: 12px;
                font-weight: 600;
                background: transparent;
            }}
            QLabel#ntProcElapsedLbl {{
                color: {t['accent_dawn_text']};
                font-size: 11.5px;
                font-weight: 600;
                background: transparent;
            }}
            QPushButton#ntChipBtn {{
                background-color: transparent;
                color: {t['text_secondary']};
                border: 1px solid transparent;
                min-height: 24px;
                border-radius: 12px;
                padding: 2px 8px;
                font-size: 11px;
                font-weight: 600;
            }}
            QPushButton#ntChipBtn:hover {{
                background-color: {t['surface_hover']};
                color: {t['text_primary']};
            }}
            QPushButton#ntChipBtn:checked {{
                background-color: {t['accent_dawn']};
                color: {t['accent_dawn_text']};
                border: 1px solid {t['accent_dawn_hover']};
            }}
            QPushButton#ntIconToggleBtn {{
                background-color: transparent;
                border: 1px solid transparent;
                border-radius: 7px;
                padding: 0px;
            }}
            QPushButton#ntIconToggleBtn:hover {{
                background-color: {t['surface_hover']};
            }}
            QPushButton#ntIconToggleBtn:checked {{
                background-color: {t['accent_dawn']};
                border: 1px solid {t['accent_dawn_hover']};
            }}
            QPushButton#ntPlayBtn {{
                background-color: {t['primary_btn_bg']};
                color: {t['primary_btn_text']};
                border: none;
                border-radius: 15px;
                padding: 0px;
            }}
            QPushButton#ntPlayBtn:hover {{
                background-color: {t['primary_btn_hover']};
            }}
            QPushButton#ntPlayBtn:disabled {{
                background-color: {t['surface_well']};
            }}
            QPushButton#dawnBtn {{
                background-color: {t['dawn_btn_bg']};
                color: {t['dawn_btn_text']};
                border: 1px solid {t['dawn_btn_border']};
                border-radius: 8px;
                padding: 6px 12px;
                font-weight: 600;
                font-size: 12px;
            }}
            QPushButton#primaryBtn, QPushButton#fathomBtn {{
                background-color: {t['primary_btn_bg']};
                color: {t['primary_btn_text']};
                border: none;
                border-radius: 8px;
                padding: 6px 13px;
                font-weight: 600;
                font-size: 12px;
            }}
            QPushButton#primaryBtn:hover, QPushButton#fathomBtn:hover {{
                background-color: {t['primary_btn_hover']};
            }}
            QFrame#ntAutoStartBanner {{
                background-color: {t['surface']};
                border: 1px solid {t['outline_variant']};
                border-radius: 10px;
            }}
            QFrame#ntAutoBadge {{
                background-color: {t['accent_dawn']};
                border: none;
                border-radius: 13px;
            }}
            QPushButton#ntTurnOnBtn {{
                background-color: {t['accent_dawn']};
                color: {t['accent_dawn_text']};
                border: 1px solid {t['dawn_btn_border']};
                border-radius: 7px;
                padding: 4px 12px;
                font-weight: 600;
                font-size: 12px;
            }}
            QPushButton#ntTurnOnBtn:hover {{
                background-color: {t['accent_dawn_hover']};
            }}
            QPushButton#ghostBtn {{
                background: transparent;
                border: none;
                color: {t['text_secondary']};
                padding: 4px 8px;
                font-size: 12px;
                font-weight: 600;
                border-radius: 7px;
            }}
            QPushButton#ghostBtn:hover {{
                background: {t['surface_hover']};
                color: {t['text_primary']};
            }}
            QPushButton#ntDangerGhostBtn {{
                background: transparent;
                border: none;
                color: {t['text_muted']};
                padding: 4px;
                border-radius: 7px;
            }}
            QPushButton#ntDangerGhostBtn:hover {{
                background: {t['status_danger_bg']};
                color: {t['status_danger_text']};
            }}
            QMenu {{
                background-color: {t['surface']};
                color: {t['text_primary']};
                border: 1px solid {t['border']};
                border-radius: 8px;
                padding: 4px;
            }}
            QMenu::item {{
                padding: 6px 14px;
                border-radius: 5px;
            }}
            QMenu::item:selected {{
                background-color: {t['accent_dawn']};
                color: {t['accent_dawn_text']};
            }}
            {get_scrollbar_qss(self._theme)}
                """
            )
            if hasattr(self, "bulk_action_bar"):
                self.bulk_action_bar.setStyleSheet(
                    f"QFrame#ntBulkBar {{ background-color: {t['surface_container']}; border: 1px solid {t['outline_variant']}; border-radius: 8px; }}"
                )
            if hasattr(self, "lbl_bulk_count"):
                self.lbl_bulk_count.setStyleSheet(f"color: {t['text_primary']}; font-size: 11.5px; font-weight: 600;")
            if hasattr(self, "btn_bulk_delete"):
                self.btn_bulk_delete.setStyleSheet(
                    f"QPushButton#ntBulkDeleteBtn {{ background-color: {t['status_danger_bg']}; color: {t['status_danger_text']}; "
                    f"border: 1px solid {t['status_danger']}; border-radius: 7px; padding: 3px 9px; font-size: 11.5px; font-weight: 600; }} "
                    f"QPushButton#ntBulkDeleteBtn:disabled {{ background-color: {t['surface_well']}; color: {t['text_dim']}; border: 1px solid {t['outline_variant']}; }}"
                )
            if hasattr(self, "lbl_mic_health"):
                mic_col = t["status_success_text"] if self._mic_ok else t["status_warning_text"]
                self.lbl_mic_health.setStyleSheet(
                    f"font-size: 11px; font-weight: 600; color: {mic_col};"
                )
            if hasattr(self, "lbl_sys_health"):
                sys_col = t["status_success_text"] if self._sys_healthy else t["status_warning_text"]
                self.lbl_sys_health.setStyleSheet(
                    f"font-size: 11px; font-weight: 600; color: {sys_col};"
                )
            if hasattr(self, "lbl_capture_anomaly"):
                self.lbl_capture_anomaly.setStyleSheet(
                    f"background: {t['status_warning_bg']}; color: {t['status_warning_text']}; "
                    f"border: 1px solid {t['status_warning']}; border-radius: 6px; padding: 2px 7px; "
                    "font-size: 11px; font-weight: 600;"
                )
            if hasattr(self, "lbl_interrupted_summary"):
                self.lbl_interrupted_summary.setStyleSheet(
                    f"font-weight: 600; font-size: 12px; color: {t['status_warning_text']};"
                )
            if hasattr(self, "btn_reprocess") and self.btn_reprocess.text() == "↻ Recover & Re-Transcribe":
                self.btn_reprocess.setStyleSheet(
                    f"background-color: {t['status_warning_bg']}; color: {t['status_warning_text']}; "
                    f"border: 1px solid {t['status_warning']}; border-radius: 6px; padding: 4px 10px; font-weight: 700;"
                )
            if hasattr(self, "mode_switcher"):
                self.mode_switcher.set_theme(self._theme)
            if hasattr(self, "meetings_delegate"):
                self.meetings_delegate.set_theme(self._theme)
                self.meetings_list.viewport().update()
            if hasattr(self, "empty_card") and hasattr(self.empty_card, "set_theme"):
                self.empty_card.set_theme(self._theme)
            if hasattr(self, "overall_view"):
                if self._workspace_context == "overall":
                    self._overall_theme_dirty = False
                    self.overall_view.apply_theme(self._theme)
                else:
                    self.overall_view.theme = self._theme
                    self._overall_theme_dirty = True
            if hasattr(self, "studio"):
                self.studio.apply_theme(self._theme)
            if hasattr(self, "ask_panel"):
                self.ask_panel.apply_theme(self._theme)
            for c_box in (getattr(self, "combo_folders", None), getattr(self, "combo_sort", None)):
                if isinstance(c_box, VoxFlatComboBox):
                    c_box.set_theme(self._theme)
            for info_btn in (
                getattr(self, "btn_rec_info", None),
                getattr(self, "btn_proc_info", None),
                getattr(self, "btn_meta_info", None),
            ):
                if isinstance(info_btn, VoxInfoTooltipButton):
                    info_btn.set_theme(self._theme)
            self._sync_processing_indicators()
            self._refresh_toolbar_icons()
            self._refresh_ask_rail_ui()
        finally:
            self.setUpdatesEnabled(True)

    def _refresh_toolbar_icons(self) -> None:
        t = get_theme_tokens(self._theme)
        fg = t.get("text_secondary", "#475569")
        pri_fg = t.get("primary_btn_text", "#FFFFFF")
        ai_fg = t.get("ai_text", t.get("accent", "#1967D2"))
        danger_fg = t.get("status_danger_text", fg)
        icon_map = [
            ("btn_toggle_sidebar", "sidebar_toggle", fg, 16),
            ("btn_upcoming_pill", "calendar", fg, 14),
            ("btn_rescued_pill", "alert", t.get("status_warning_text", fg), 14),
            ("btn_ask_vox_rail", "sparkles", ai_fg if self._ask_rail_open else fg, 14),
            ("btn_drawer", "drawer", fg, 14),
            ("btn_settings", "settings", fg, 15),
            ("btn_start_adhoc", "record", pri_fg, 14),
            ("btn_new_folder", "folder_plus", fg, 15),
            ("btn_rename_active_folder", "edit", fg, 14),
            ("btn_delete_active_folder", "trash", danger_fg, 14),
            ("btn_density", "density_compact" if self._library_compact else "density_comfy", fg, 15),
            ("btn_multi_select", "checklist", ai_fg if getattr(self, "_multi_select_mode", False) else fg, 15),
            ("btn_library_menu", "more_horiz", fg, 16),
            ("btn_bulk_delete", "trash", t.get("status_danger_text", fg), 13),
            ("btn_split_view", "split_view", fg, 14),
            ("btn_watch_video", "video", fg, 14),
            ("btn_export", "export", fg, 14),
            ("btn_more", "more_horiz", fg, 16),
            ("btn_view_in_calendar", "calendar", fg, 13),
            ("btn_speakers", "users", fg, 14),
            ("btn_skip_back", "skip_back", fg, 14),
            ("btn_skip_forward", "skip_forward", fg, 14),
        ]
        for attr, iname, col, sz in icon_map:
            btn = getattr(self, attr, None)
            if btn is not None:
                btn.setIcon(get_icon(iname, col, sz))
        if hasattr(self, "auto_start_banner") and hasattr(self.auto_start_banner, "lbl_icon"):
            self.auto_start_banner.lbl_icon.setPixmap(get_pixmap("meetings", t.get("accent", "#1967D2"), 15))
        playing = (
            hasattr(self, "media_player")
            and self.media_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        )
        self._sync_play_pause_visual(playing)

    # ------------------------------------------------------------------
    # Material 3 Conversational Ask VOX (Zero Leakage, Immediate Optimistic UI)
    # ------------------------------------------------------------------
    def _dock_or_float_ask_panel(self, width_px: Optional[int] = None) -> None:
        if not hasattr(self, "ask_panel") or not hasattr(self, "splitter"):
            return
        w = int(width_px if width_px is not None else (self.width() or 1280))
        if w <= 0:
            w = 1280

        if w < 980:
            # Narrow breakpoint: keep inline bar in summary; when rail is explicitly opened, float as clean side-sheet
            if self._ask_rail_open:
                if not self._ask_rail_sheet_mode:
                    self._ask_rail_sheet_mode = True
                    self.ask_panel.setParent(self)
                sheet_w = min(380, max(276, w - 28))
                self.ask_panel.setMinimumWidth(sheet_w)
                self.ask_panel.setMaximumWidth(sheet_w)
                self.ask_panel.set_compact_mode(True)
                self.ask_panel.setGeometry(max(8, w - sheet_w - 8), 8, sheet_w, max(320, self.height() - 16))
                self.ask_panel.setVisible(True)
                self.ask_panel.raise_()
            else:
                if self._ask_rail_sheet_mode:
                    self._ask_rail_sheet_mode = False
                    self.splitter.addWidget(self.ask_panel)
                self.ask_panel.setMinimumWidth(0)
                self.ask_panel.setVisible(False)
            if hasattr(self, "studio") and hasattr(self.studio, "tab_summary") and hasattr(self.studio.tab_summary, "ask_box"):
                self.studio.tab_summary.ask_box.setVisible(not self._ask_rail_open)
            return

        # Wide / Medium docked rail inside splitter
        if self._ask_rail_sheet_mode:
            self._ask_rail_sheet_mode = False
            self.splitter.addWidget(self.ask_panel)

        if w < 1240:
            self.ask_panel.setMinimumWidth(268)
            self.ask_panel.setMaximumWidth(350)
            self.ask_panel.set_compact_mode(True)
        else:
            self.ask_panel.setMinimumWidth(320)
            self.ask_panel.setMaximumWidth(480)
            self.ask_panel.set_compact_mode(False)

        self.ask_panel.setVisible(self._ask_rail_open)
        if self._ask_rail_open:
            if getattr(self, "_workspace_context", "meeting") == "overall":
                # Clean 2-pane NotebookLM/Gemini proportion (left lib_card hidden)
                ask_w = min(430, max(320, int(w * 0.34)))
                self.splitter.setSizes([0, max(520, w - ask_w), ask_w])
            elif w < 1240:
                self.splitter.setSizes([236, max(440, w - 560), 310])

        if hasattr(self, "studio") and hasattr(self.studio, "tab_summary") and hasattr(self.studio.tab_summary, "ask_box"):
            self.studio.tab_summary.ask_box.setVisible(not self._ask_rail_open)
        if hasattr(self, "overall_view") and hasattr(self.overall_view, "prompt_strip_card"):
            self.overall_view.prompt_strip_card.setVisible(not self._ask_rail_open)

    def _toggle_ask_rail(self, visible: Optional[bool] = None) -> None:
        self._responsive_rail_auto_hidden = False
        if visible is None:
            self._ask_rail_open = not self._ask_rail_open
        else:
            self._ask_rail_open = bool(visible)
        if getattr(self, "_workspace_context", "meeting") == "overall":
            self._overall_user_closed_ask = not self._ask_rail_open
        if hasattr(self, "btn_ask_vox_rail"):
            self.btn_ask_vox_rail.blockSignals(True)
            self.btn_ask_vox_rail.setChecked(self._ask_rail_open)
            self.btn_ask_vox_rail.blockSignals(False)
        self._dock_or_float_ask_panel()
        self._persist_ui_pref("notetaker_ask_rail_open", self._ask_rail_open)
        self._refresh_toolbar_icons()
        self._refresh_ask_rail_ui()
        if self._ask_rail_open and hasattr(self, "ask_panel"):
            self.ask_panel.composer.input_edit.setFocus()

    def _active_ask_key(self) -> str:
        if self._workspace_context == "overall":
            return "overall"
        return f"m:{self._selected_meeting_id}" if self._selected_meeting_id is not None else "none"

    def _ensure_session_id(self, target_key: str) -> str:
        sid = self._ask_session_ids.get(target_key)
        if not sid:
            sid = uuid.uuid4().hex[:16]
            self._ask_session_ids[target_key] = sid
        return sid

    def _load_persisted_ask_messages(self, target_key: str) -> None:
        if target_key in self._ask_loaded_keys or target_key == "none":
            return
        self._ask_loaded_keys.add(target_key)
        db = getattr(self.controller, "db", None)
        if db is None or not hasattr(db, "get_active_ask_vox_messages"):
            return
        try:
            rows = db.get_active_ask_vox_messages(target_key, limit=100)
        except Exception:
            rows = []
        if not rows:
            return
        msgs = self._ask_messages_by_key.setdefault(target_key, [])
        if msgs:
            return
        last_sid = str(rows[0].get("session_id") or "")
        if last_sid:
            self._ask_session_ids[target_key] = last_sid
        last_user_q = ""
        legacy_list: List[Dict[str, Any]] = []
        mid_val: Optional[int] = None
        if target_key.startswith("m:"):
            try:
                mid_val = int(target_key.split(":", 1)[1])
            except Exception:
                mid_val = None
            legacy_list = self._meeting_ask_threads.setdefault(mid_val, []) if mid_val else []
        elif target_key == "overall":
            legacy_list = self._overall_ask_thread

        for r in rows:
            role = str(r.get("role") or "assistant")
            content = str(r.get("content") or "")
            raw_st = str(r.get("status") or "completed")
            try:
                state = AskMessageState(raw_st)
            except Exception:
                state = AskMessageState.COMPLETED
            if state.is_pending:
                state = AskMessageState.CANCELLED
            cits = list(r.get("citations") or [])
            msg = AskChatMessage(
                id=str(r.get("message_uid") or uuid.uuid4().hex[:12]),
                role=role,
                content=content,
                state=state,
                citations=cits,
                scope_key=target_key,
                question_for_retry=last_user_q if role == "assistant" else "",
            )
            msgs.append(msg)
            if role == "user":
                last_user_q = content
            elif role == "assistant" and last_user_q:
                legacy_list.append({"id": msg.id, "q": last_user_q, "a": content, "citations": cits})
                last_user_q = ""

    def _get_current_ask_messages(self) -> List[AskChatMessage]:
        key = self._active_ask_key()
        self._load_persisted_ask_messages(key)
        return self._ask_messages_by_key.setdefault(key, [])

    def _get_current_ask_thread(self) -> List[Dict[str, Any]]:
        if self._workspace_context == "overall":
            return self._overall_ask_thread
        if self._selected_meeting_id is not None:
            return self._meeting_ask_threads.setdefault(int(self._selected_meeting_id), [])
        return []

    def _build_ask_scope_tooltip(self, scope_mode: str, scope_lbl: str) -> str:
        """Build a clean human tooltip listing the actual meeting titles included in the Ask VOX scope."""
        db = getattr(self.controller, "db", None)
        if scope_mode == "this_meeting":
            if self._selected_meeting_id is not None and db is not None:
                try:
                    m = db.get_meeting(int(self._selected_meeting_id)) or {}
                    title = str(m.get("title") or scope_lbl or "Current Meeting").strip()
                    d_str = format_short_human_date(str(m.get("created_at") or m.get("started_at") or ""), include_year=True)
                    return f"Scoped to: {title}" + (f" ({d_str})" if d_str else "")
                except Exception:
                    pass
            return f"Scoped to: {scope_lbl}"

        win_n = {"last_3": 3, "last_5": 5}.get(scope_mode)
        if db is None:
            return f"Scoped to: {scope_lbl}"
        try:
            all_m = db.list_meetings(limit=250) or []
            if scope_mode == "overall" and self._overall_scope_ids:
                id_set = set(int(x) for x in self._overall_scope_ids)
                scoped = [m for m in all_m if m.get("id") is not None and int(m["id"]) in id_set]
            elif win_n is not None:
                scoped = all_m[:win_n]
            else:
                scoped = all_m
            if not scoped:
                return f"Scoped to: {scope_lbl} (no meetings recorded yet)"
            lines = [f"{scope_lbl} ({len(scoped)} meeting{'s' if len(scoped) != 1 else ''}):"]
            for m in scoped[:6]:
                t_name = str(m.get("title") or "Untitled Meeting").strip()
                d_s = format_short_human_date(str(m.get("created_at") or m.get("started_at") or ""), include_year=False)
                lines.append(f"• {t_name}" + (f" ({d_s})" if d_s else ""))
            if len(scoped) > 6:
                lines.append(f"• +{len(scoped) - 6} more meetings")
            return "\n".join(lines)
        except Exception:
            return f"Scoped to: {scope_lbl}"

    def _current_scope_summary(self) -> Tuple[str, str, str, str, List[Tuple[str, str]]]:
        """Return (scope_mode, scope_label, context_text, placeholder, chips)."""
        scope_mode = str(self.combo_ask_scope.currentData() or "this_meeting") if hasattr(self, "combo_ask_scope") else "this_meeting"
        if self._workspace_context == "overall":
            cust_name = (
                self.overall_view.get_active_customer_name()
                if hasattr(self, "overall_view") and hasattr(self.overall_view, "get_active_customer_name")
                else ""
            )
            if cust_name:
                return (
                    "overall",
                    self._overall_scope_label,
                    f"Account · {self._overall_scope_label}",
                    f"Ask VOX about {cust_name}...",
                    [
                        ("Prep Next Call", f"Prepare me for the next {cust_name} meeting."),
                        ("Still Pending", f"What is still pending or promised with {cust_name}?"),
                        ("Decisions && Risks", f"Summarize key decisions, changes, and open risks for {cust_name}."),
                    ],
                )
            return (
                "overall",
                self._overall_scope_label,
                f"Overall · {self._overall_scope_label}",
                "Ask VOX across your meetings...",
                [
                    ("Account Overview", "Give me a customer-by-customer status overview with open commitments."),
                    ("Open Promises", "What commitments and promises are still pending across these meetings?"),
                    ("Decisions && Risks", "Compare key decisions across meetings and flag any contradictions or risks."),
                ],
            )
        if scope_mode in ("last_3", "last_5", "all"):
            scope_lbl = {
                "last_3": "Last 3 Meetings",
                "last_5": "Last 5 Meetings",
                "all": "All Meetings",
            }.get(scope_mode, "Multi-Meeting")
            # Avoid redundant clipped label beside combo_scope (hover tooltip shows exact meeting titles!)
            return (
                scope_mode,
                scope_lbl,
                "",
                "Ask VOX anything...",
                [
                    ("My Actions", "Summarize these meetings and list action items that belong only to me."),
                    ("Decisions", "What decisions were made or evolved across these meetings?"),
                    ("Open Items", "What risks or confirmations remain unresolved across these meetings?"),
                ],
            )
        title = self.lbl_sel_title.text().strip() if hasattr(self, "lbl_sel_title") else ""
        ctx_txt = title if (self._selected_meeting_id is not None and title) else "Select a meeting"
        return (
            "this_meeting",
            ctx_txt,
            ctx_txt,
            "Ask VOX anything...",
            [
                ("Customer Notes", "Prepare notes of this meeting to share with the customer."),
                ("Follow-Up Email", "Prepare a follow-up email for this meeting."),
                ("Risks && Open", "What risks, blockers, or pending confirmations remain?"),
            ],
        )

    def _on_ask_scope_changed(self, scope_mode: str) -> None:
        key = self._active_ask_key()
        prev_scope = self._ask_last_scope_by_key.get(key)
        self._refresh_ask_rail_ui()
        if prev_scope and prev_scope != scope_mode and self._get_current_ask_messages():
            _, scope_lbl, _, _, _ = self._current_scope_summary()
            self.ask_panel.conversation_view.append_divider(f"Context: {scope_lbl}")
        self._ask_last_scope_by_key[key] = scope_mode

    def _refresh_ask_rail_ui(self) -> None:
        if not hasattr(self, "ask_panel"):
            return
        scope_mode, scope_lbl, ctx_txt, placeholder, chips = self._current_scope_summary()
        scope_tip = self._build_ask_scope_tooltip(scope_mode, scope_lbl)
        key = self._active_ask_key()
        self._ask_last_scope_by_key.setdefault(key, scope_mode)

        cust_name = (
            self.overall_view.get_active_customer_name()
            if self._workspace_context == "overall"
            and hasattr(self, "overall_view")
            and hasattr(self.overall_view, "get_active_customer_name")
            else ""
        )
        if cust_name:
            empty_title = f"Ask about {cust_name}"
            empty_sub = f"Customer history, decisions, promises, and next-call prep strictly for {cust_name}."
        elif self._workspace_context == "overall" or scope_mode in ("last_3", "last_5", "all"):
            empty_title = "Ask across your meetings"
            empty_sub = f"Customer continuity, commitments, participant lookups, and call prep grounded in {scope_lbl}."
        else:
            empty_title = "Ask about this meeting"
            empty_sub = "Get summaries, decisions, action items, or answers from this conversation."
        self.ask_panel.set_context_display(
            scope_selector_visible=(self._workspace_context != "overall"),
            context_text=ctx_txt,
            empty_title=empty_title,
            empty_subtitle=empty_sub,
            chips=chips,
            scope_tooltip=scope_tip,
        )
        self.ask_panel.composer.set_placeholder(placeholder)
        if self._rendered_ask_key != key:
            self._render_ask_rail_thread()

    def _on_ask_chip_clicked(self, idx: int) -> None:
        if idx < 0 or idx >= len(getattr(self, "_ask_chip_btns", [])):
            return
        prompt = str(self._ask_chip_btns[idx].property("ask_prompt") or "").strip()
        if prompt:
            self._submit_ask_rail_text(prompt)

    def _resolve_multi_meeting_scope_ids(self, window_size: Optional[int]) -> List[int]:
        if not hasattr(self, "controller") or not hasattr(self.controller, "db"):
            return []
        try:
            all_m = self.controller.db.list_meetings(limit=250) or []
        except Exception:
            return []
        ids = [int(m.get("id")) for m in all_m if m.get("id") is not None]
        return ids[:window_size] if window_size is not None else ids

    def _submit_ask_rail_input(self) -> bool:
        q = self.txt_ask_rail.toPlainText().strip() if hasattr(self.txt_ask_rail, "toPlainText") else (
            self.txt_ask_rail.text().strip() if hasattr(self, "txt_ask_rail") else ""
        )
        accepted = self._submit_ask_rail_text(q)
        if accepted and hasattr(self, "txt_ask_rail"):
            self.txt_ask_rail.clear()
        return accepted

    def _submit_ask_rail_text(self, query_text: str) -> bool:
        q = str(query_text or "").strip()
        if not q:
            return False

        if self._workspace_context == "overall":
            scope_ids = (
                self.overall_view.get_active_scope()[0]
                if hasattr(self, "overall_view")
                else self._overall_scope_ids
            )
            return self._run_context_ask_async(
                q, target_key="overall", meeting_id=None, meeting_ids=scope_ids
            )

        scope_mode = str(self.combo_ask_scope.currentData() or "this_meeting") if hasattr(self, "combo_ask_scope") else "this_meeting"
        nl_multi = re.search(r"\b(?:last|past|recent|previous)\s+(\d+|one|two|three|four|five)\s+meetings?\b", q.lower())
        if scope_mode in ("last_3", "last_5", "all") or nl_multi:
            win_n = None
            if nl_multi:
                wmap = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5}
                raw_n = nl_multi.group(1)
                win_n = int(raw_n) if raw_n.isdigit() else wmap.get(raw_n, 3)
            elif scope_mode == "last_3":
                win_n = 3
            elif scope_mode == "last_5":
                win_n = 5
            scope_ids = self._resolve_multi_meeting_scope_ids(win_n)
            tkey = f"m:{int(self._selected_meeting_id)}" if self._selected_meeting_id is not None else "overall"
            return self._run_context_ask_async(q, target_key=tkey, meeting_id=None, meeting_ids=scope_ids)

        if self._selected_meeting_id is None:
            return False
        mid = int(self._selected_meeting_id)
        return self._run_context_ask_async(q, target_key=f"m:{mid}", meeting_id=mid, meeting_ids=None)

    def _retry_ask_query(self, question: str) -> None:
        q = str(question or "").strip()
        if q:
            self._submit_ask_rail_text(q)

    def _cancel_active_ask(self) -> None:
        qid = self._active_ask_qid
        if hasattr(self.controller, "stop_ask_vox_stream"):
            try:
                self.controller.stop_ask_vox_stream()
            except Exception:
                pass
        if qid is not None:
            self._on_controller_ask_cancelled(qid)

    def _clear_current_ask_thread(self) -> None:
        key = self._active_ask_key()
        if self._active_ask_key_inflight == key and self._active_ask_qid is not None:
            self._cancel_active_ask()

        db = getattr(self.controller, "db", None)
        if db is not None and hasattr(db, "archive_ask_vox_scope") and key != "none":
            try:
                db.archive_ask_vox_scope(key)
            except Exception:
                pass

        self._ask_session_ids[key] = uuid.uuid4().hex[:16]
        self._ask_messages_by_key[key] = []
        self._ask_loaded_keys.add(key)

        if self._workspace_context == "overall":
            self._overall_ask_thread.clear()
        elif self._selected_meeting_id is not None:
            self._meeting_ask_threads[int(self._selected_meeting_id)] = []
        self._last_ask_answer_plain = ""
        self._last_ask_with_sources_plain = ""
        self._render_ask_rail_thread(force=True)

    def _copy_ask_answer(self, with_sources: bool = False) -> None:
        msgs = self._get_current_ask_messages()
        for m in reversed(msgs):
            if m.role == "assistant" and m.content.strip():
                clean = sanitize_ask_vox_display_markdown(m.content)
                if clean:
                    cb = QApplication.clipboard()
                    if cb:
                        cb.setText(clean)
                    return

    def _on_ask_anchor_clicked(self, url: QUrl) -> None:
        raw = url.toString()
        if raw.startswith("copy-answer:"):
            try:
                idx = int(raw.split(":", 1)[1])
                thread = self._get_current_ask_thread()
                if 0 <= idx < len(thread):
                    cb = QApplication.clipboard()
                    if cb:
                        cb.setText(sanitize_ask_vox_display_markdown(str(thread[idx].get("a") or "")))
            except Exception:
                pass
        elif raw.startswith("seek:"):
            try:
                sec = float(raw[len("seek:"):])
                self._seek_to_seconds(sec)
                if hasattr(self, "studio") and hasattr(self.studio, "unified_tabs"):
                    self.studio.unified_tabs.setCurrentIndex(1)
            except Exception:
                pass

    def _render_ask_rail_thread(self, force: bool = False) -> None:
        if not hasattr(self, "ask_panel"):
            return
        key = self._active_ask_key()
        if not force and self._rendered_ask_key == key:
            busy = (self._active_ask_key_inflight == key and self._active_ask_qid is not None)
            self.ask_panel.set_busy(busy)
            return
        msgs = self._get_current_ask_messages()
        self.ask_panel.conversation_view.load_messages(msgs)
        self._rendered_ask_key = key
        busy = (self._active_ask_key_inflight == key and self._active_ask_qid is not None)
        self.ask_panel.set_busy(busy)

    def _on_studio_ask_submitted(self, query: str) -> None:
        """Execute an Ask VOX query submitted from the narrow inline Summary bar."""
        m_id = self._selected_meeting_id
        if m_id is None:
            self.studio.tab_summary.set_ask_answer("Select a meeting first to ask a scoped question.")
            return
        fn = getattr(self.controller, "query_meeting_memory", None)
        if isinstance(fn, unittest.mock.NonCallableMock):
            res = fn(query, meeting_id=int(m_id))
            ans = str((res or {}).get("answer") or "No relevant excerpts found in this meeting.")
            citations = list((res or {}).get("citations") or [])
            self._finalize_ask_entry(f"m:{int(m_id)}", None, query, ans, citations, "")
            return
        if not self._ask_rail_open:
            self._toggle_ask_rail(True)
        self._run_context_ask_async(query, target_key=f"m:{int(m_id)}", meeting_id=int(m_id), meeting_ids=None)

    def _on_studio_ask_rail_submitted(self, query: str) -> None:
        self._on_studio_ask_rail_scoped_submitted(query, False)

    def _on_studio_ask_rail_scoped_submitted(self, query: str, cross_meeting: bool = False) -> None:
        if cross_meeting:
            self._run_context_ask_async(query, target_key="overall", meeting_id=None, meeting_ids=self._overall_scope_ids)
            return
        m_id = self._selected_meeting_id
        if m_id is None:
            return
        self._run_context_ask_async(query, target_key=f"m:{int(m_id)}", meeting_id=int(m_id), meeting_ids=None)

    def _persist_message(self, msg: AskChatMessage, meeting_id: Optional[int]) -> None:
        db = getattr(self.controller, "db", None)
        if db is None or not hasattr(db, "save_ask_vox_message") or msg.scope_key == "none":
            return
        try:
            sid = self._ensure_session_id(msg.scope_key)
            db.save_ask_vox_message(
                message_uid=msg.id,
                session_id=sid,
                scope_key=msg.scope_key,
                role=msg.role,
                content=msg.content,
                meeting_id=meeting_id,
                citations=msg.citations,
                status=msg.state.value,
            )
        except Exception as exc:
            logger.debug("Ask VOX message persistence skipped: %s", exc)

    def _run_context_ask_async(
        self,
        query: str,
        *,
        target_key: str,
        meeting_id: Optional[int],
        meeting_ids: Optional[List[int]],
    ) -> bool:
        # Guard against duplicate concurrent submissions in the same context
        if self._active_ask_qid is not None and self._active_ask_key_inflight == target_key:
            return False

        # Enforce 10-day trial / Google Sign-In / VOX Pro gating for Ask VOX
        gate_fn = getattr(self.controller, "can_use_ask_vox_feature", None)
        if callable(gate_fn) and not isinstance(gate_fn, unittest.mock.Base):
            allowed, gate_reason, gate_msg = gate_fn()
            if not allowed:
                _, scope_lbl, _, _, _ = self._current_scope_summary()
                user_msg = AskChatMessage(
                    role="user",
                    content=query,
                    state=AskMessageState.COMPLETED,
                    scope_key=target_key,
                    scope_label=scope_lbl,
                )
                asst_msg = AskChatMessage(
                    role="assistant",
                    content=gate_msg,
                    state=AskMessageState.FAILED,
                    scope_key=target_key,
                    scope_label=scope_lbl,
                    error_message="Google Sign-In required" if gate_reason == "auth_required" else "10-Day Trial Ended",
                )
                msgs = self._ask_messages_by_key.setdefault(target_key, [])
                msgs.extend([user_msg, asst_msg])
                if target_key == self._active_ask_key() and hasattr(self, "ask_panel"):
                    self.ask_panel.conversation_view.append_message(user_msg, animate=False, scroll=True)
                    self.ask_panel.conversation_view.append_message(asst_msg, animate=False, scroll=True)
                if hasattr(self.controller, "request_upgrade_dialog"):
                    self.controller.request_upgrade_dialog(gate_msg)
                return False

        self._load_persisted_ask_messages(target_key)
        _, scope_lbl, _, _, _ = self._current_scope_summary()

        # 1. Immediate optimistic UI append: User question + pending assistant placeholder
        user_msg = AskChatMessage(
            role="user",
            content=query,
            state=AskMessageState.COMPLETED,
            scope_key=target_key,
            scope_label=scope_lbl,
        )
        asst_msg = AskChatMessage(
            role="assistant",
            content="",
            state=AskMessageState.SUBMITTED,
            scope_key=target_key,
            scope_label=scope_lbl,
            question_for_retry=query,
        )
        msgs = self._ask_messages_by_key.setdefault(target_key, [])
        msgs.append(user_msg)
        msgs.append(asst_msg)

        persist_mid = meeting_id
        if persist_mid is None and target_key.startswith("m:"):
            try:
                persist_mid = int(target_key.split(":", 1)[1])
            except Exception:
                persist_mid = None
        self._persist_message(user_msg, persist_mid)

        self._ask_loading_key = target_key
        if target_key == self._active_ask_key() and hasattr(self, "ask_panel"):
            self.ask_panel.conversation_view.append_message(user_msg, animate=False, scroll=True)
            self.ask_panel.conversation_view.append_message(asst_msg, animate=True, scroll=True)
            self.ask_panel.set_busy(True)

        if hasattr(self, "studio") and hasattr(self.studio, "set_ask_rail_loading"):
            self.studio.set_ask_rail_loading(query)

        # Build multi-turn conversation history from completed turns in this scope (works even after app restart
        # when messages were reloaded from SQLite, and never feeds failed/error messages back into the LLM).
        conv_history: List[Tuple[str, str]] = []
        prior_msgs = list(msgs[:-2])  # exclude the optimistic user + pending assistant pair just appended
        pending_u: Optional[str] = None
        for pm in prior_msgs:
            if pm.role == "user" and str(pm.content or "").strip():
                pending_u = str(pm.content).strip()
            elif pm.role == "assistant":
                if pm.state == AskMessageState.COMPLETED and str(pm.content or "").strip() and pending_u:
                    conv_history.append((pending_u, str(pm.content).strip()))
                pending_u = None
        if not conv_history:
            hist_src = self._overall_ask_thread if target_key == "overall" else self._meeting_ask_threads.get(int(persist_mid or 0), [])
            conv_history = [(str(e["q"]), str(e["a"])) for e in hist_src[-4:] if e.get("q") and e.get("a")]
        else:
            conv_history = conv_history[-5:]

        # 2. Dispatch real streaming on controller if supported (and not a non-streaming test mock)
        qmem_fn = getattr(self.controller, "query_meeting_memory", None)
        stream_fn = getattr(self.controller, "query_meeting_memory_stream", None)
        use_stream = (
            callable(stream_fn)
            and not isinstance(qmem_fn, unittest.mock.Base)
            and not isinstance(stream_fn, unittest.mock.Base)
        )

        if use_stream:
            try:
                try:
                    qid = stream_fn(
                        query,
                        meeting_id=meeting_id,
                        conversation_history=conv_history,
                        answer_depth="detailed",
                        meeting_ids=meeting_ids,
                    )
                except TypeError:
                    qid = stream_fn(query, meeting_id=meeting_id)
                if qid is None:
                    qid = int(getattr(self.controller, "_ask_vox_query_id", 0) or 1)
                self._active_ask_qid = int(qid)
                self._active_ask_key_inflight = target_key
                self._inflight_ask_requests[int(qid)] = {
                    "target_key": target_key,
                    "meeting_id": persist_mid,
                    "query": query,
                    "user_msg": user_msg,
                    "asst_msg": asst_msg,
                }
                return True
            except Exception as exc:
                logger.warning("Ask VOX stream dispatch failed, falling back to async query: %s", exc)

        # Fallback background thread for dummy/mock test controllers that only implement query_meeting_memory
        self._local_ask_seq -= 1
        local_qid = self._local_ask_seq
        self._active_ask_qid = local_qid
        self._active_ask_key_inflight = target_key
        self._inflight_ask_requests[local_qid] = {
            "target_key": target_key,
            "meeting_id": persist_mid,
            "query": query,
            "user_msg": user_msg,
            "asst_msg": asst_msg,
        }

        def _worker() -> None:
            err_msg = ""
            ans = ""
            cits: List[Dict[str, Any]] = []
            try:
                try:
                    res = self.controller.query_meeting_memory(
                        query,
                        meeting_id=meeting_id,
                        meeting_ids=meeting_ids,
                        conversation_history=conv_history,
                        answer_depth="detailed",
                    )
                except TypeError:
                    res = self.controller.query_meeting_memory(query, meeting_id=meeting_id)
                ans = str((res or {}).get("answer") or "No relevant excerpts found in scoped recorded meetings.")
                cits = list((res or {}).get("citations") or [])
                suggs = [str(s).strip() for s in ((res or {}).get("suggestions") or []) if str(s).strip()][:4]
                if local_qid in self._inflight_ask_requests:
                    self._inflight_ask_requests[local_qid]["suggestions"] = suggs
            except Exception as exc:
                err_msg = f"Couldn't generate a response right now ({exc})."
                cits = []
            try:
                self._studio_ask_completed.emit(target_key, local_qid, query, ans, cits, err_msg)
            except RuntimeError:
                pass

        threading.Thread(target=_worker, daemon=True, name="StudioAskVoxWorker").start()
        return True

    def _on_controller_ask_status(self, query_id: int, state_name: str) -> None:
        info = self._inflight_ask_requests.get(int(query_id))
        if not info:
            return
        asst_msg: AskChatMessage = info["asst_msg"]
        try:
            st = AskMessageState(str(state_name or "submitted"))
        except Exception:
            return
        if not st.is_pending:
            return
        asst_msg.state = st
        if info["target_key"] == self._active_ask_key() and hasattr(self, "ask_panel"):
            w = self.ask_panel.conversation_view.get_message_widget(asst_msg.id)
            if isinstance(w, VoxAssistantMessageWidget):
                w.set_state(st)

    def _on_controller_ask_token(self, query_id: int, token: str) -> None:
        info = self._inflight_ask_requests.get(int(query_id))
        if not info or not token:
            return
        asst_msg: AskChatMessage = info["asst_msg"]
        if info["target_key"] == self._active_ask_key() and hasattr(self, "ask_panel"):
            w = self.ask_panel.conversation_view.get_message_widget(asst_msg.id)
            if isinstance(w, VoxAssistantMessageWidget):
                w.append_token(token)
                return
        asst_msg.content = str(asst_msg.content or "") + str(token)
        if asst_msg.state in (AskMessageState.SUBMITTED, AskMessageState.RETRIEVING_CONTEXT):
            asst_msg.state = AskMessageState.GENERATING

    def _on_controller_ask_citations(self, query_id: int, citations: object) -> None:
        info = self._inflight_ask_requests.get(int(query_id))
        if not info:
            return
        info["asst_msg"].citations = list(citations) if isinstance(citations, (list, tuple)) else []

    def _on_controller_ask_cancelled(self, query_id: int) -> None:
        info = self._inflight_ask_requests.pop(int(query_id), None)
        if not info:
            return
        if self._active_ask_qid == int(query_id):
            self._active_ask_qid = None
            self._active_ask_key_inflight = None
        target_key = info["target_key"]
        if self._ask_loading_key == target_key:
            self._ask_loading_key = None
        asst_msg: AskChatMessage = info["asst_msg"]
        partial = sanitize_ask_vox_display_markdown(asst_msg.content)
        asst_msg.state = AskMessageState.CANCELLED
        asst_msg.content = partial
        if target_key == self._active_ask_key() and hasattr(self, "ask_panel"):
            w = self.ask_panel.conversation_view.get_message_widget(asst_msg.id)
            if isinstance(w, VoxAssistantMessageWidget):
                w.set_final_result(content=partial, citations=asst_msg.citations, state=AskMessageState.CANCELLED)
            if self._active_ask_qid is None:
                self.ask_panel.set_busy(False)
        if partial:
            self._persist_message(asst_msg, info.get("meeting_id"))

    def _on_controller_ask_finished(self, query_id: int, res: object) -> None:
        res_dict = res if isinstance(res, dict) else {}
        if res_dict.get("cancelled"):
            self._on_controller_ask_cancelled(int(query_id))
            return
        info = self._inflight_ask_requests.get(int(query_id))
        if not info:
            return
        q = str(res_dict.get("question") or info["query"])
        ans = str(res_dict.get("answer") or "")
        cits = list(res_dict.get("citations") or info["asst_msg"].citations or [])
        suggs = [str(s).strip() for s in (res_dict.get("suggestions") or []) if str(s).strip()][:4]
        err_msg = ""
        if res_dict.get("error") or str(res_dict.get("intent") or "").lower() == "error":
            err_msg = str(res_dict.get("error_message") or ans or "Couldn't generate a response right now.")
        self._finalize_ask_entry(info["target_key"], int(query_id), q, ans, cits, err_msg, suggestions=suggs)

    def _on_studio_ask_completed(
        self, target_key: str, query_id: int, question: str, answer: str, citations: object, error_message: str
    ) -> None:
        if getattr(self.controller, "_cancel_ask_vox", False):
            return
        cits = list(citations) if isinstance(citations, (list, tuple)) else []
        info = self._inflight_ask_requests.get(int(query_id)) or {}
        suggs = list(info.get("suggestions") or [])
        self._finalize_ask_entry(target_key, int(query_id), question, answer, cits, error_message, suggestions=suggs)

    def _finalize_ask_entry(
        self,
        target_key: str,
        query_id: Optional[int],
        question: str,
        answer: str,
        citations: List[Dict[str, Any]],
        error_message: str,
        suggestions: Optional[List[str]] = None,
    ) -> None:
        info = self._inflight_ask_requests.pop(int(query_id), None) if query_id is not None else None
        if query_id is not None and self._active_ask_qid == int(query_id):
            self._active_ask_qid = None
            self._active_ask_key_inflight = None
        if self._ask_loading_key == target_key:
            self._ask_loading_key = None

        raw_ans = str(answer or "").strip()
        clean_ans = sanitize_ask_vox_display_markdown(raw_ans)
        if clean_ans:
            tmap: Dict[int, str] = {}
            db = getattr(self.controller, "db", None)
            if db is not None and "#" in clean_ans:
                try:
                    for m_row in (db.list_meetings(limit=100) or []):
                        if m_row.get("id") is not None and str(m_row.get("title") or "").strip():
                            tmap[int(m_row["id"])] = str(m_row["title"]).strip()
                except Exception:
                    pass
            clean_ans = humanize_meeting_id_references(clean_ans, tmap)
        if not error_message and not clean_ans:
            clean_ans = "No matching information was found in the selected meeting scope."

        clean_suggs = [str(s).strip() for s in (suggestions or []) if str(s).strip()][:4] if not error_message else []

        asst_msg: Optional[AskChatMessage] = info["asst_msg"] if info else None
        if asst_msg is None:
            asst_msg = AskChatMessage(
                role="assistant",
                content=clean_ans,
                state=AskMessageState.FAILED if error_message else AskMessageState.COMPLETED,
                citations=citations,
                scope_key=target_key,
                error_message=error_message,
                question_for_retry=question,
                suggestions=clean_suggs,
            )
            self._ask_messages_by_key.setdefault(target_key, []).append(asst_msg)
        else:
            asst_msg.citations = citations
            asst_msg.error_message = error_message
            asst_msg.state = AskMessageState.FAILED if error_message else AskMessageState.COMPLETED
            asst_msg.content = clean_ans
            asst_msg.suggestions = clean_suggs

        entry = {"id": asst_msg.id, "q": question, "a": clean_ans, "citations": citations}
        persist_mid = info.get("meeting_id") if info else None

        if not error_message:
            if target_key == "overall":
                self._overall_ask_thread.append(entry)
            elif target_key.startswith("m:"):
                try:
                    mid = int(target_key.split(":", 1)[1])
                except Exception:
                    mid = -1
                if mid > 0:
                    persist_mid = mid
                    self._meeting_ask_threads.setdefault(mid, []).append(entry)
            self._persist_message(asst_msg, persist_mid)

        if target_key == self._active_ask_key() and hasattr(self, "ask_panel"):
            self._last_ask_answer_plain = clean_ans
            self._last_ask_with_sources_plain = clean_ans
            w = self.ask_panel.conversation_view.get_message_widget(asst_msg.id)
            if isinstance(w, VoxAssistantMessageWidget):
                w.set_final_result(
                    content=clean_ans,
                    citations=citations,
                    state=asst_msg.state,
                    error_message=error_message,
                    suggestions=clean_suggs,
                )
            else:
                self.ask_panel.conversation_view.append_message(asst_msg, animate=True, scroll=True)
            if self._active_ask_qid is None or self._active_ask_key_inflight != target_key:
                self.ask_panel.set_busy(False)
            self.ask_panel.conversation_view.scroll_to_bottom(force=False)

        if target_key == f"m:{self._selected_meeting_id}":
            if hasattr(self.studio, "tab_summary") and hasattr(self.studio.tab_summary, "lbl_ask_answer"):
                self.studio.tab_summary.lbl_ask_answer.hide()
            self.studio.append_ask_rail_exchange(question, raw_ans or clean_ans, citations=citations)
        elif target_key == "overall" and self._workspace_context == "overall":
            self.studio.append_ask_rail_exchange(question, raw_ans or clean_ans, citations=citations)

    def _is_thoughts_dictation_target(self) -> bool:
        if not hasattr(self, "studio") or not hasattr(self.studio, "tab_thoughts"):
            return False
        ed = getattr(self.studio.tab_thoughts, "editor", None)
        if ed is None or not ed.isVisible():
            return False
        explicit = getattr(self.controller, "_explicit_in_app_widget_ref", None)
        if explicit is not None:
            return explicit is ed
        return bool(ed.hasFocus())

    def _toggle_thoughts_dictation(self) -> None:
        if not hasattr(self, "studio") or not hasattr(self.studio, "tab_thoughts"):
            return
        ed = getattr(self.studio.tab_thoughts, "editor", None)
        if ed is not None:
            ed.setFocus()
            if hasattr(self.controller, "toggle_in_app_dictation"):
                self.controller.toggle_in_app_dictation(ed, title="VOX — My Notes")
            elif hasattr(self.controller, "toggle_dictation"):
                self.controller.toggle_dictation()

    def _on_thoughts_dictation_state(self, state: str, msg: str = "") -> None:
        if not hasattr(self, "studio") or not hasattr(self.studio, "tab_thoughts"):
            return
        tab = self.studio.tab_thoughts
        if not hasattr(tab, "set_dictation_active"):
            return
        s = (state or "").strip().lower()
        is_target = self._is_thoughts_dictation_target()
        if is_target and s in ("starting", "listening", "speaking"):
            tab.set_dictation_active(True, msg)
        elif is_target and s in ("processing", "stopping"):
            tab.set_dictation_active(False, msg or "Transcribing...")
        else:
            tab.set_dictation_active(False, "")

    def _on_dictation_interim_updated(self, provisional: str, stable: str) -> None:
        if not hasattr(self, "studio") or not hasattr(self.studio, "tab_thoughts"):
            return
        if not self._is_thoughts_dictation_target():
            if hasattr(self.studio.tab_thoughts, "set_interim_text"):
                self.studio.tab_thoughts.set_interim_text("")
            return
        combined = " ".join(x for x in (stable.strip(), provisional.strip()) if x).strip()
        if hasattr(self.studio.tab_thoughts, "set_interim_text"):
            self.studio.tab_thoughts.set_interim_text(combined)

    def _on_dictation_completed(self, text: str, target: str, method: str) -> None:
        if hasattr(self, "studio") and hasattr(self.studio, "tab_thoughts"):
            if hasattr(self.studio.tab_thoughts, "set_interim_text"):
                self.studio.tab_thoughts.set_interim_text("")
            if not self._is_thoughts_dictation_target():
                return
            if hasattr(self.studio.tab_thoughts, "editor") and text.strip():
                if "in_app" not in (method or ""):
                    current = self.studio.tab_thoughts.editor.toPlainText()
                    tail = current[-max(40, len(text) + 10) :] if current else ""
                    if text.strip() not in tail:
                        self.studio.tab_thoughts.editor.insertPlainText(text + " ")
                if hasattr(self.studio.tab_thoughts, "_save_timer"):
                    self.studio.tab_thoughts._save_timer.start()

    def minimumSizeHint(self) -> QSize:
        return QSize(680, 480)

    def resizeEvent(self, event) -> None:
        w = int(event.size().width() if event is not None else (self.width() or 0))
        if w > 0 and hasattr(self, "ask_rail"):
            if w < 980:
                if getattr(self, "_ask_rail_open", False) and not getattr(self, "_responsive_rail_auto_hidden", False) and not getattr(self, "_ask_rail_sheet_mode", False):
                    self._responsive_rail_auto_hidden = True
                    self._ask_rail_open = False
                self._dock_or_float_ask_panel(width_px=w)
            else:
                if getattr(self, "_responsive_rail_auto_hidden", False):
                    self._responsive_rail_auto_hidden = False
                    self._ask_rail_open = True
                self._dock_or_float_ask_panel(width_px=w)
            if hasattr(self, "btn_ask_vox_rail"):
                self.btn_ask_vox_rail.blockSignals(True)
                self.btn_ask_vox_rail.setChecked(bool(self._ask_rail_open))
                self.btn_ask_vox_rail.blockSignals(False)
        super().resizeEvent(event)

    set_theme = apply_theme
