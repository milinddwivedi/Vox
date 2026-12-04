"""
VOX 2027 Calendar Visual Views (Material 3):
- compute_overlap_layout: interval-graph column packing for overlapping meetings
- VoxMiniMonthWidget: compact clickable mini-calendar with meeting indicator dots
- VoxTimeGridWidget: proportional hourly Day View & 5/7-Day Week Grid with current-time hairline & all-day pin bar
- VoxMonthGridWidget: responsive full-month calendar matrix with color-coded event pills & +N overflow
- VoxWeekDistributionBar: 7-day workload & focus-time distribution chart for This Week view
"""

from __future__ import annotations

import calendar
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from PyQt6.QtCore import QRect, QRectF, QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QBrush, QColor, QFont, QFontMetrics, QPainter, QPainterPath, QPen
from PyQt6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from voxlocal.calendar.base import CalendarMeeting
from voxlocal.core.timezone_service import (
    canonicalize_timezone_id,
    get_display_timezone_id,
    get_tz_city_label,
    get_tz_display_name,
    get_tz_short_label,
    normalize_secondary_timezones,
    now_in_display_tz,
    resolve_tzinfo,
    today_in_display_tz,
)
from voxlocal.ui.icons import get_icon
from voxlocal.ui.theme import get_scrollbar_qss, get_theme_tokens, get_ui_font


def platform_palette(platform: str, theme: str = "light") -> Tuple[str, str, str, str]:
    """
    Return (label, accent_hex, soft_bg_rgba, text_hex) tailored for crisp Light & Dark Material 3 legibility.
    """
    p = (platform or "generic").lower()
    is_dark = (theme or "").lower() == "dark"
    if p == "teams":
        return (
            "Microsoft Teams",
            "#7B83EB" if is_dark else "#5B5FC7",
            "rgba(123, 131, 235, 0.20)" if is_dark else "rgba(91, 95, 199, 0.11)",
            "#E0E3FF" if is_dark else "#2B2E7A",
        )
    if p == "zoom":
        return (
            "Zoom",
            "#60A5FA" if is_dark else "#1D74F5",
            "rgba(96, 165, 250, 0.20)" if is_dark else "rgba(29, 116, 245, 0.10)",
            "#DBEAFE" if is_dark else "#13479B",
        )
    if p == "meet":
        return (
            "Google Meet",
            "#34D399" if is_dark else "#0F9D58",
            "rgba(52, 211, 153, 0.18)" if is_dark else "rgba(15, 157, 88, 0.10)",
            "#D1FAE5" if is_dark else "#0A5D35",
        )
    if p == "webex":
        return (
            "Cisco Webex",
            "#38BDF8" if is_dark else "#0284C7",
            "rgba(56, 189, 248, 0.18)" if is_dark else "rgba(2, 132, 199, 0.10)",
            "#E0F2FE" if is_dark else "#0C4A6E",
        )
    if p == "in_person":
        return (
            "In Person",
            "#FBBF24" if is_dark else "#B45309",
            "rgba(251, 191, 36, 0.16)" if is_dark else "rgba(180, 83, 9, 0.09)",
            "#FEF3C7" if is_dark else "#78350F",
        )
    return (
        "Calendar Event",
        "#8AB4F8" if is_dark else "#1967D2",
        "rgba(138, 180, 248, 0.18)" if is_dark else "rgba(25, 103, 210, 0.09)",
        "#D2E3FC" if is_dark else "#174EA6",
    )


def _short_time(dt: datetime) -> str:
    h = dt.hour % 12 or 12
    suf = "a" if dt.hour < 12 else "p"
    if dt.minute == 0:
        return f"{h}{suf}"
    return f"{h}:{dt.minute:02d}{suf}"


def _short_tz_label(tz_id: Optional[str] = None, ref_dt: Optional[datetime] = None) -> str:
    """Return a crisp 3-5 char timezone badge (e.g. IST, PST, PDT, EST, UTC) that never clips."""
    try:
        return get_tz_short_label(tz_id, ref_dt=ref_dt)
    except Exception:
        return "Local"


def _event_day_minutes(m: CalendarMeeting, target_date: date) -> Tuple[float, float]:
    """Return clamped (start_min, end_min) in [0, 1440] for timed event `m` on `target_date`."""
    ls = m.local_start_time
    le = m.local_end_time
    if ls.date() < target_date:
        s_min = 0.0
    else:
        s_min = ls.hour * 60.0 + ls.minute + ls.second / 60.0
    if le.date() > target_date:
        e_min = 1440.0
    else:
        e_min = le.hour * 60.0 + le.minute + le.second / 60.0
    if e_min <= s_min:
        e_min = min(1440.0, s_min + 30.0)
    return max(0.0, min(1435.0, s_min)), max(s_min + 15.0, min(1440.0, e_min))


def compute_overlap_layout(
    events: List[CalendarMeeting],
    target_date: date,
) -> List[Tuple[CalendarMeeting, float, float, int, int]]:
    """
    Google Calendar-style interval-graph column packing.
    Returns list of (meeting, start_min, end_min, col_index, total_cols_in_cluster)
    so overlapping meetings split width evenly side-by-side and NEVER hide each other.
    """
    if not events:
        return []

    spans: List[Tuple[CalendarMeeting, float, float]] = []
    for m in events:
        s_min, e_min = _event_day_minutes(m, target_date)
        spans.append((m, s_min, e_min))
    spans.sort(key=lambda it: (it[1], -(it[2] - it[1]), (it[0].title or "").lower()))

    # Partition into connected overlap clusters
    clusters: List[List[Tuple[CalendarMeeting, float, float]]] = []
    cur_cluster: List[Tuple[CalendarMeeting, float, float]] = []
    cur_cluster_end = -1.0
    for item in spans:
        _m, s_min, e_min = item
        if not cur_cluster or s_min < cur_cluster_end:
            cur_cluster.append(item)
            cur_cluster_end = max(cur_cluster_end, e_min)
        else:
            clusters.append(cur_cluster)
            cur_cluster = [item]
            cur_cluster_end = e_min
    if cur_cluster:
        clusters.append(cur_cluster)

    laid_out: List[Tuple[CalendarMeeting, float, float, int, int]] = []
    for cluster in clusters:
        col_ends: List[float] = []
        placed: List[Tuple[CalendarMeeting, float, float, int]] = []
        for m, s_min, e_min in cluster:
            chosen_col = -1
            for c_idx, c_end in enumerate(col_ends):
                if c_end <= s_min:
                    chosen_col = c_idx
                    col_ends[c_idx] = e_min
                    break
            if chosen_col < 0:
                chosen_col = len(col_ends)
                col_ends.append(e_min)
            placed.append((m, s_min, e_min, chosen_col))
        total_cols = max(1, len(col_ends))
        for m, s_min, e_min, c_idx in placed:
            laid_out.append((m, s_min, e_min, c_idx, total_cols))
    return laid_out


# ==============================================================================
# 1. MINI-MONTH NAVIGATOR WIDGET
# ==============================================================================
class VoxMiniMonthWidget(QFrame):
    """Compact Google Calendar mini-month picker with meeting indicator dots."""

    date_selected = pyqtSignal(object)  # date

    def __init__(self, theme: str = "light", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("calMiniMonthCard")
        self._theme = "dark" if (theme or "").lower() == "dark" else "light"
        today = datetime.now().astimezone().date()
        self._display_year = today.year
        self._display_month = today.month
        self._selected_date = today
        self._event_counts: Dict[date, int] = {}
        self._day_buttons: List[Tuple[QPushButton, QLabel]] = []
        self._build_ui()
        self.apply_theme(self._theme)

    def _build_ui(self) -> None:
        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 10, 12, 10)
        lay.setSpacing(6)

        hdr = QHBoxLayout()
        hdr.setSpacing(4)
        self.lbl_month = QLabel("")
        self.lbl_month.setFont(get_ui_font(12.5, 600))
        hdr.addWidget(self.lbl_month, 1)

        self.btn_prev = QPushButton("")
        self.btn_prev.setObjectName("calMiniIconBtn")
        self.btn_prev.setFixedSize(24, 24)
        self.btn_prev.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_prev.setToolTip("Previous month")
        self.btn_prev.clicked.connect(lambda: self._shift_month(-1))
        hdr.addWidget(self.btn_prev)

        self.btn_next = QPushButton("")
        self.btn_next.setObjectName("calMiniIconBtn")
        self.btn_next.setFixedSize(24, 24)
        self.btn_next.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_next.setToolTip("Next month")
        self.btn_next.clicked.connect(lambda: self._shift_month(1))
        hdr.addWidget(self.btn_next)
        lay.addLayout(hdr)

        grid = QGridLayout()
        grid.setContentsMargins(0, 2, 0, 0)
        grid.setHorizontalSpacing(2)
        grid.setVerticalSpacing(2)
        for col, wd in enumerate(("M", "T", "W", "T", "F", "S", "S")):
            lbl = QLabel(wd)
            lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            lbl.setObjectName("calMiniWeekday")
            lbl.setFixedHeight(18)
            grid.addWidget(lbl, 0, col)

        self._cells: List[Tuple[QWidget, QPushButton, QLabel]] = []
        for row in range(6):
            for col in range(7):
                cell = QWidget()
                c_lay = QVBoxLayout(cell)
                c_lay.setContentsMargins(0, 0, 0, 0)
                c_lay.setSpacing(0)
                c_lay.setAlignment(Qt.AlignmentFlag.AlignCenter)
                btn = QPushButton("")
                btn.setFixedSize(26, 24)
                btn.setCursor(Qt.CursorShape.PointingHandCursor)
                dot = QLabel("")
                dot.setFixedHeight(5)
                dot.setAlignment(Qt.AlignmentFlag.AlignCenter)
                c_lay.addWidget(btn, 0, Qt.AlignmentFlag.AlignCenter)
                c_lay.addWidget(dot, 0, Qt.AlignmentFlag.AlignCenter)
                grid.addWidget(cell, row + 1, col)
                self._cells.append((cell, btn, dot))
        lay.addLayout(grid)

    def _shift_month(self, delta: int) -> None:
        total = self._display_year * 12 + (self._display_month - 1) + delta
        self._display_year, m0 = divmod(total, 12)
        self._display_month = m0 + 1
        self._render_grid()

    def set_state(self, selected_date: date, event_counts: Dict[date, int]) -> None:
        self._selected_date = selected_date
        self._display_year = selected_date.year
        self._display_month = selected_date.month
        self._event_counts = dict(event_counts or {})
        self._render_grid()

    def _render_grid(self) -> None:
        t = get_theme_tokens(self._theme)
        today = today_in_display_tz()
        first_day = date(self._display_year, self._display_month, 1)
        self.lbl_month.setText(first_day.strftime("%B %Y"))

        start_offset = first_day.weekday()  # Monday = 0
        grid_start = first_day - timedelta(days=start_offset)

        for i, (_cell, btn, dot) in enumerate(self._cells):
            d = grid_start + timedelta(days=i)
            in_month = (d.month == self._display_month)
            is_today = (d == today)
            is_sel = (d == self._selected_date)
            cnt = int(self._event_counts.get(d, 0))

            btn.setText(str(d.day))
            try:
                btn.clicked.disconnect()
            except Exception:
                pass
            btn.clicked.connect(lambda _=False, target_d=d: self._on_day_clicked(target_d))
            btn.setToolTip(f"{d.strftime('%a, %b %d, %Y')}" + (f" · {cnt} event{'s' if cnt != 1 else ''}" if cnt else ""))

            if is_today:
                btn.setStyleSheet(
                    f"QPushButton {{ background: {t['primary_btn_bg']}; color: {t['primary_btn_text']}; "
                    f"border: none; border-radius: 12px; font-size: 11px; font-weight: 700; padding: 0px; }}"
                    f"QPushButton:hover {{ background: {t['primary_btn_hover']}; }}"
                )
            elif is_sel:
                btn.setStyleSheet(
                    f"QPushButton {{ background: {t['accent_dawn']}; color: {t['accent_dawn_text']}; "
                    f"border: 1px solid {t['primary_btn_bg']}; border-radius: 12px; font-size: 11px; font-weight: 700; padding: 0px; }}"
                )
            else:
                fg = t["text_primary"] if in_month else t["text_muted"]
                btn.setStyleSheet(
                    f"QPushButton {{ background: transparent; color: {fg}; border: none; "
                    f"border-radius: 12px; font-size: 11px; font-weight: {'500' if in_month else '400'}; padding: 0px; }}"
                    f"QPushButton:hover {{ background: {t['surface_hover']}; }}"
                )

            if cnt > 0:
                dot_color = t["primary_btn_bg"] if in_month else t["text_muted"]
                dot.setText("•" if cnt == 1 else "••")
                dot.setStyleSheet(f"color: {dot_color}; font-size: 8px; background: transparent; border: none;")
            else:
                dot.setText("")

    def _on_day_clicked(self, target_d: date) -> None:
        self._selected_date = target_d
        self._render_grid()
        self.date_selected.emit(target_d)

    def apply_theme(self, theme: str) -> None:
        self._theme = "dark" if (theme or "").lower() == "dark" else "light"
        t = get_theme_tokens(self._theme)
        self.btn_prev.setIcon(get_icon("chevron_left", t["text_secondary"], 12))
        self.btn_next.setIcon(get_icon("chevron_right", t["text_secondary"], 12))
        self.setStyleSheet(
            f"""
            QFrame#calMiniMonthCard {{
                background: {t['surface']};
                border: 1px solid {t['outline_variant']};
                border-radius: 14px;
            }}
            VoxMiniMonthWidget QLabel {{
                color: {t['text_primary']};
                background: transparent;
                border: none;
            }}
            QLabel#calMiniWeekday {{
                color: {t['text_muted']};
                font-size: 10px;
                font-weight: 700;
            }}
            QPushButton#calMiniIconBtn {{
                background: transparent;
                border: none;
                border-radius: 12px;
                padding: 0px;
            }}
            QPushButton#calMiniIconBtn:hover {{
                background: {t['surface_hover']};
            }}
            """
        )
        self._render_grid()


# ==============================================================================
# 2. PROPORTIONAL HOURLY DAY & WEEK TIME-GRID CANVAS
# ==============================================================================
class _TimeGutterWidget(QWidget):
    """
    Left hourly axis supporting 1 Primary + up to 3 Secondary parallel timezone columns.
    Projects every secondary timezone's whole hours using exact UTC instants so half-hour
    (e.g. IST UTC+5:30) and 45-min (NPT UTC+5:45) offsets align mathematically on sub-hour lines,
    with crisp +1d/-1d midnight-crossing pills and synchronized live current-time indicators.
    """

    SINGLE_COL_WIDTH = 58
    MULTI_COL_WIDTH = 56

    def __init__(self, hour_height: int, theme: str, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._hour_height = hour_height
        self._theme = theme
        self._show_now = False
        self._primary_tz_id: str = "local"
        self._secondary_tz_ids: List[str] = []
        self._anchor_date: date = today_in_display_tz()
        self.setFixedWidth(self.SINGLE_COL_WIDTH)
        self.setFixedHeight(hour_height * 24)

    def column_width(self) -> int:
        return self.MULTI_COL_WIDTH if self._secondary_tz_ids else self.SINGLE_COL_WIDTH

    def total_columns(self) -> int:
        return 1 + len(self._secondary_tz_ids)

    def total_width(self) -> int:
        return self.column_width() * self.total_columns()

    def set_options(
        self,
        theme: str,
        show_now: bool,
        *,
        primary_tz_id: Optional[str] = None,
        secondary_tz_ids: Optional[List[str]] = None,
        anchor_date: Optional[date] = None,
    ) -> None:
        self._theme = theme
        self._show_now = show_now
        self._primary_tz_id = canonicalize_timezone_id(
            primary_tz_id if primary_tz_id is not None else get_display_timezone_id()
        )
        self._secondary_tz_ids = normalize_secondary_timezones(
            secondary_tz_ids if secondary_tz_ids is not None else [],
            primary_tz_id=self._primary_tz_id,
            max_secondary=3,
        )
        self._anchor_date = anchor_date if anchor_date is not None else today_in_display_tz()
        self.setFixedWidth(self.total_width())
        self.update()

    def paintEvent(self, event: Any) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        t = get_theme_tokens(self._theme)
        is_dark = self._theme == "dark"
        col_w = self.column_width()
        all_tzs = [self._primary_tz_id] + list(self._secondary_tz_ids)
        multi_mode = len(all_tzs) > 1

        # Anchor 00:00:00 of the displayed anchor_date in Primary timezone -> exact UTC instant
        prim_tz = resolve_tzinfo(self._primary_tz_id)
        t0_prim = datetime(
            self._anchor_date.year, self._anchor_date.month, self._anchor_date.day, 0, 0, 0, tzinfo=prim_tz
        )
        t0_utc = t0_prim.astimezone(timezone.utc)

        div_col = QColor(t["outline_variant"])
        div_col.setAlpha(155 if is_dark else 135)
        prim_text_col = QColor(t["text_secondary"] if multi_mode else t["text_muted"])
        sec_text_col = QColor(t["text_muted"])
        prim_bg_tint = QColor(138, 180, 248, 10) if is_dark else QColor(25, 103, 210, 7)

        # Precompute y_now so regular hour labels within ±15px never collide with the live current-time pill
        y_now_guard: Optional[int] = None
        now_utc = datetime.now(timezone.utc)
        if self._show_now:
            now_prim = now_utc.astimezone(prim_tz)
            now_min = now_prim.hour * 60.0 + now_prim.minute
            y_now_guard = int((now_min / 60.0) * self._hour_height)

        for col_idx, tz_id in enumerate(all_tzs):
            x0 = col_idx * col_w
            is_prim = (col_idx == 0)

            # Subtle M3 tonal tint on Primary column when multi-TZ is active + crisp vertical divider
            if multi_mode and is_prim:
                p.fillRect(QRect(x0, 0, col_w, self.height()), prim_bg_tint)
            if col_idx > 0:
                p.setPen(QPen(div_col, 1))
                p.drawLine(x0, 0, x0, self.height())

            col_tz = resolve_tzinfo(tz_id)
            if is_prim:
                # Primary column: whole hours 1..23 aligned cleanly on solid horizontal gridlines
                p.setPen(prim_text_col)
                p.setFont(get_ui_font(9.5 if multi_mode else 10.0, 600 if multi_mode else 500))
                for h in range(1, 24):
                    y = h * self._hour_height
                    if y_now_guard is not None and abs(y - y_now_guard) < 16:
                        continue
                    label = f"{h % 12 or 12} {'AM' if h < 12 else 'PM'}"
                    p.drawText(
                        QRect(x0 + 2, y - 8, col_w - 8, 16),
                        Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                        label,
                    )
            else:
                # Secondary column: enumerate every exact whole hour in col_tz inside (t0_utc, t0_utc+24h)
                start_in_col = t0_utc.astimezone(col_tz)
                cursor_col = start_in_col.replace(minute=0, second=0, microsecond=0)
                for _step in range(27):
                    cand_utc = cursor_col.astimezone(timezone.utc)
                    delta_sec = (cand_utc - t0_utc).total_seconds()
                    if 600.0 <= delta_sec <= (24.0 * 3600.0 - 600.0):
                        y = int(round((delta_sec / 3600.0) * self._hour_height))
                        if y_now_guard is not None and abs(y - y_now_guard) < 16:
                            cursor_col = (cand_utc + timedelta(hours=1)).astimezone(col_tz).replace(minute=0, second=0, microsecond=0)
                            continue
                        h_col = cursor_col.hour
                        day_diff = (cursor_col.date() - self._anchor_date).days
                        if h_col == 0 and day_diff != 0:
                            # Crisp midnight day-rollover badge (+1d / -1d)
                            tag = f"{day_diff:+d}d"
                            badge_r = QRectF(x0 + 6, y - 8, col_w - 12, 16)
                            p.setPen(Qt.PenStyle.NoPen)
                            p.setBrush(QColor(t["accent_dawn"]))
                            p.drawRoundedRect(badge_r, 8, 8)
                            p.setPen(QColor(t["accent_dawn_text"]))
                            p.setFont(get_ui_font(8.5, 700))
                            p.drawText(badge_r, Qt.AlignmentFlag.AlignCenter, tag)
                        else:
                            lbl = "12 AM" if h_col == 0 else f"{h_col % 12 or 12} {'AM' if h_col < 12 else 'PM'}"
                            p.setPen(sec_text_col)
                            p.setFont(get_ui_font(9.2, 500))
                            p.drawText(
                                QRect(x0 + 2, y - 8, col_w - 8, 16),
                                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                                lbl,
                            )
                    cursor_col = (cand_utc + timedelta(hours=1)).astimezone(col_tz).replace(minute=0, second=0, microsecond=0)

        # Synchronized live current-time pills across Primary (crimson) & Secondary (muted tonal)
        if self._show_now and y_now_guard is not None:
            y_now = y_now_guard
            for col_idx, tz_id in enumerate(all_tzs):
                x0 = col_idx * col_w
                col_now = now_utc.astimezone(resolve_tzinfo(tz_id))
                pill_rect = QRectF(x0 + 4, max(2, y_now - 9), col_w - 8, 18)
                p.setPen(Qt.PenStyle.NoPen)
                if col_idx == 0:
                    p.setBrush(QColor("#D93025" if not is_dark else "#F28B82"))
                    p.drawRoundedRect(pill_rect, 9, 9)
                    p.setPen(QColor("#FFFFFF" if not is_dark else "#1F1F1F"))
                    p.setFont(get_ui_font(9.2, 700))
                else:
                    p.setBrush(QColor(t["surface_container_high"] if is_dark else t["chip_bg"]))
                    p.drawRoundedRect(pill_rect, 9, 9)
                    p.setPen(QColor(t["text_secondary"]))
                    p.setFont(get_ui_font(8.8, 600))
                p.drawText(pill_rect, Qt.AlignmentFlag.AlignCenter, col_now.strftime("%I:%M").lstrip("0"))


def _parse_css_color(spec: str) -> QColor:
    """Parse hex (#RRGGBB) or rgba(r, g, b, a) into a QColor cleanly."""
    s = (spec or "").strip()
    if s.startswith("rgba(") and s.endswith(")"):
        parts = [p.strip() for p in s[5:-1].split(",")]
        if len(parts) == 4:
            try:
                r, g, b = int(float(parts[0])), int(float(parts[1])), int(float(parts[2]))
                a = float(parts[3])
                alpha = int(round(a * 255)) if a <= 1.0 else int(a)
                return QColor(r, g, b, max(0, min(255, alpha)))
            except Exception:
                pass
    c = QColor(s)
    return c if c.isValid() else QColor(25, 103, 210, 28)


class _CalEventBlockButton(QPushButton):
    """
    Material 3 proportional time-grid event block.
    Preserves full untruncated `text()` for accessibility/tests while custom-painting
    razor-sharp left accent bar, soft hover elevation, and pixel-perfect elided typography.
    """

    def __init__(
        self,
        lines: List[str],
        *,
        bg_color: QColor,
        fg_color: QColor,
        accent_color: QColor,
        outline_color: Optional[QColor] = None,
        emphasized: bool = False,
        compact: bool = False,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__("\n".join(lines), parent)
        self._lines = list(lines)
        self._bg_color = bg_color
        self._fg_color = fg_color
        self._accent_color = accent_color
        self._outline_color = outline_color
        self._emphasized = emphasized
        self._compact = compact
        self._hovered = False
        self.setObjectName("calGridEventBtn")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFlat(True)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)

    def enterEvent(self, event: Any) -> None:
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event: Any) -> None:
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event: Any) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(0.5, 0.5, max(1.0, self.width() - 1.0), max(1.0, self.height() - 1.0))

        # 1. Soft rounded card fill
        bg = QColor(self._bg_color)
        if self._hovered:
            bg.setAlpha(min(255, int(bg.alpha() + 26)))
        path = QPainterPath()
        path.addRoundedRect(rect, 7.0, 7.0)
        p.fillPath(path, QBrush(bg))

        # 2. Crisp outline on selected/live/hover or past events
        if self._emphasized or self._hovered:
            p.setPen(QPen(self._accent_color, 1.5))
            p.drawPath(path)
        elif self._outline_color is not None:
            p.setPen(QPen(self._outline_color, 1.0))
            p.drawPath(path)

        # 3. Sharp vertical left platform accent strip clipped inside card
        p.save()
        p.setClipPath(path)
        p.fillRect(QRectF(0.5, 0.5, 4.0, rect.height()), self._accent_color)
        p.restore()

        # 4. Crisp multi-line elided typography
        pad_l = 10
        pad_r = 6
        avail_w = max(16, int(self.width()) - pad_l - pad_r)
        h = int(self.height())
        if not self._lines:
            return

        title_font = get_ui_font(10.5 if self._compact else 11.0, 600)
        meta_font = get_ui_font(9.5, 500)
        sub_font = get_ui_font(9.0, 500)

        if h < 42 or len(self._lines) == 1:
            p.setFont(title_font)
            p.setPen(self._fg_color)
            fm = QFontMetrics(title_font)
            txt = fm.elidedText(self._lines[0], Qt.TextElideMode.ElideRight, avail_w)
            p.drawText(QRect(pad_l, 0, avail_w, h), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, txt)
            return

        y = 5
        # Line 1: Bold meeting title
        p.setFont(title_font)
        p.setPen(self._fg_color)
        fm1 = QFontMetrics(title_font)
        lh1 = max(15, fm1.height())
        p.drawText(
            QRect(pad_l, y, avail_w, lh1),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            fm1.elidedText(self._lines[0], Qt.TextElideMode.ElideRight, avail_w),
        )
        y += lh1 + 1

        # Line 2: Time & status
        if len(self._lines) >= 2 and y + 13 <= h - 3:
            p.setFont(meta_font)
            c2 = QColor(self._fg_color)
            c2.setAlpha(215)
            p.setPen(c2)
            fm2 = QFontMetrics(meta_font)
            lh2 = max(13, fm2.height())
            p.drawText(
                QRect(pad_l, y, avail_w, lh2),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                fm2.elidedText(self._lines[1], Qt.TextElideMode.ElideRight, avail_w),
            )
            y += lh2 + 1

        # Line 3: Platform label (only on >=60m tall blocks)
        if len(self._lines) >= 3 and y + 12 <= h - 4:
            p.setFont(sub_font)
            c3 = QColor(self._fg_color)
            c3.setAlpha(175)
            p.setPen(c3)
            fm3 = QFontMetrics(sub_font)
            lh3 = max(12, fm3.height())
            p.drawText(
                QRect(pad_l, y, avail_w, lh3),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                fm3.elidedText(self._lines[2], Qt.TextElideMode.ElideRight, avail_w),
            )


class _DayColumnCanvas(QFrame):
    """
    Single day column inside Day View or Week Grid.
    Paints hourly & half-hour gridlines + live crimson current-time indicator,
    and positions overlapping meeting QPushButton blocks proportionally with zero hiding.
    """

    meeting_clicked = pyqtSignal(object, object)  # (CalendarMeeting, Optional[dict])

    def __init__(
        self,
        day_date: date,
        hour_height: int,
        theme: str,
        is_today: bool,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.day_date = day_date
        self._hour_height = hour_height
        self._theme = theme
        self._is_today = is_today
        self._placed_items: List[Tuple[QPushButton, float, float, int, int]] = []
        self.setObjectName("calTimeColToday" if is_today else "calTimeCol")
        self.setFixedHeight(hour_height * 24)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def set_events(
        self,
        events: List[CalendarMeeting],
        recording_info_map: Dict[str, Dict[str, Any]],
        selected_meeting_id: Optional[str],
        theme: str,
    ) -> None:
        self._theme = theme
        for btn, *_ in self._placed_items:
            btn.hide()
            btn.setParent(None)
            btn.deleteLater()
        self._placed_items.clear()

        t = get_theme_tokens(theme)
        layout_items = compute_overlap_layout(events, self.day_date)

        for m, s_min, e_min, col_idx, total_cols in layout_items:
            rec_info = recording_info_map.get(m.id)
            plat_label, accent, soft_bg, fg_col = platform_palette(m.platform, theme)
            is_live = m.is_happening_now
            is_past = m.is_past and not is_live
            is_sel = bool(selected_meeting_id and m.id == selected_meeting_id)

            dur_mins = max(15, int(e_min - s_min))
            start_lbl = m.local_start_time.strftime("%I:%M %p").lstrip("0")
            end_lbl = m.local_end_time.strftime("%I:%M %p").lstrip("0")
            title_txt = (m.title or "Untitled Meeting").strip()

            lines: List[str] = []
            if dur_mins <= 35:
                lines.append(f"{start_lbl} · {title_txt}")
                if rec_info:
                    lines[0] += " · ✓ Recorded"
            else:
                lines.append(title_txt)
                meta = f"{start_lbl} – {end_lbl}"
                if rec_info:
                    meta += " · ✓ Recorded"
                elif is_live:
                    meta += " · Live"
                lines.append(meta)
                if dur_mins >= 60 and plat_label != "Calendar Event":
                    lines.append(plat_label)

            if is_past:
                bg_q = _parse_css_color(t["surface_container"])
                fg_q = _parse_css_color(t["text_muted"])
                acc_q = _parse_css_color(t["border"])
                out_q = _parse_css_color(t["outline_variant"])
                emph = is_sel
            else:
                bg_q = _parse_css_color(soft_bg)
                fg_q = _parse_css_color(fg_col)
                acc_q = _parse_css_color(accent)
                out_q = None
                emph = is_sel or is_live

            btn = _CalEventBlockButton(
                lines,
                bg_color=bg_q,
                fg_color=fg_q,
                accent_color=acc_q,
                outline_color=out_q,
                emphasized=emph,
                compact=(dur_mins <= 35 or total_cols > 1),
                parent=self,
            )
            tip_parts = [f"{title_txt}", f"{start_lbl} – {end_lbl} ({plat_label})"]
            if rec_info:
                tip_parts.append("Recorded in VOX — click to view Summary & Transcript")
            btn.setToolTip("\n".join(tip_parts))
            btn.clicked.connect(lambda _=False, mt=m, ri=rec_info: self.meeting_clicked.emit(mt, ri))
            btn.show()
            self._placed_items.append((btn, s_min, e_min, col_idx, total_cols))

        self._reposition_events()
        self.update()

    def _reposition_events(self) -> None:
        w = max(80, self.width())
        pad_x = 3
        usable_w = max(40, w - pad_x * 2)
        for btn, s_min, e_min, col_idx, total_cols in self._placed_items:
            y = int((s_min / 60.0) * self._hour_height) + 1
            h = max(26, int(((e_min - s_min) / 60.0) * self._hour_height) - 2)
            gap = 3 if total_cols > 1 else 0
            col_w = max(28, (usable_w - gap * (total_cols - 1)) // total_cols)
            x = pad_x + col_idx * (col_w + gap)
            btn.setGeometry(x, y, col_w, h)

    def resizeEvent(self, event: Any) -> None:
        super().resizeEvent(event)
        self._reposition_events()

    def paintEvent(self, event: Any) -> None:
        super().paintEvent(event)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        t = get_theme_tokens(self._theme)
        is_dark = self._theme == "dark"

        # Subtle background tint for Today column & off-hours (<8 AM or >=7 PM)
        if self._is_today:
            today_tint = QColor(138, 180, 248, 12) if is_dark else QColor(25, 103, 210, 9)
            p.fillRect(self.rect(), today_tint)
        off_tint = QColor(255, 255, 255, 5) if is_dark else QColor(15, 23, 42, 6)
        p.fillRect(QRect(0, 0, self.width(), 8 * self._hour_height), off_tint)
        p.fillRect(QRect(0, 19 * self._hour_height, self.width(), 5 * self._hour_height), off_tint)

        # Left column vertical divider
        div_col = QColor(t["outline_variant"])
        p.setPen(QPen(div_col, 1))
        p.drawLine(0, 0, 0, self.height())

        # Hourly solid lines + half-hour subtle dashed lines
        half_col = QColor(div_col)
        half_col.setAlpha(90 if is_dark else 75)
        for h in range(24):
            y = h * self._hour_height
            p.setPen(QPen(div_col, 1))
            p.drawLine(0, y, self.width(), y)
            y_half = y + self._hour_height // 2
            p.setPen(QPen(half_col, 1, Qt.PenStyle.DotLine))
            p.drawLine(0, y_half, self.width(), y_half)

        # Live current-time indicator (Google Calendar red dot + hairline in active display timezone)
        if self._is_today:
            now = now_in_display_tz()
            now_min = now.hour * 60.0 + now.minute
            y_now = int((now_min / 60.0) * self._hour_height)
            now_color = QColor("#D93025" if not is_dark else "#F28B82")
            p.setPen(QPen(now_color, 2))
            p.drawLine(4, y_now, self.width(), y_now)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(now_color)
            p.drawEllipse(QRectF(0, y_now - 4.5, 9, 9))


class VoxTimeGridWidget(QFrame):
    """
    Reusable proportional hourly timeline for BOTH Day View (1 column) and Week View (5 or 7 columns).
    Features sticky day headers, pinned All-Day strip, live current-time line, overlap column packing,
    and smart auto-scroll to working hours / earliest event.
    """

    meeting_clicked = pyqtSignal(object, object)  # (CalendarMeeting, Optional[dict])
    day_header_clicked = pyqtSignal(object)       # date
    timezone_promoted = pyqtSignal(str)           # secondary tz_id clicked -> promote to Primary
    timezone_manage_requested = pyqtSignal()      # primary tz header clicked -> open TZ switcher popover

    HOUR_HEIGHT = 60

    def __init__(self, theme: str = "light", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("calTimeGridShell")
        self._theme = "dark" if (theme or "").lower() == "dark" else "light"
        self.day_columns: List[Tuple[date, _DayColumnCanvas]] = []
        self.tz_header_buttons: List[Tuple[str, QPushButton]] = []
        self._days: List[date] = []
        self._primary_tz_id: str = get_display_timezone_id()
        self._secondary_tz_ids: List[str] = []
        self._has_scrolled_initial = False
        self._last_scroll_scope_key: Any = None
        self._build_ui()
        self.apply_theme(self._theme)

        self._now_timer = QTimer(self)
        self._now_timer.setInterval(60000)
        self._now_timer.timeout.connect(self._tick_now_line)
        if self.isVisible():
            self._now_timer.start()

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        if hasattr(self, "_now_timer") and not self._now_timer.isActive():
            self._now_timer.start()
        self._tick_now_line()

    def hideEvent(self, event: Any) -> None:
        if hasattr(self, "_now_timer") and self._now_timer.isActive():
            self._now_timer.stop()
        super().hideEvent(event)

    def closeEvent(self, event: Any) -> None:
        if self._now_timer.isActive():
            self._now_timer.stop()
        super().closeEvent(event)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Sticky Day Headers row
        self.header_bar = QFrame()
        self.header_bar.setObjectName("calGridHeaderBar")
        self.header_lay = QHBoxLayout(self.header_bar)
        self.header_lay.setContentsMargins(0, 8, 12, 8)
        self.header_lay.setSpacing(0)
        root.addWidget(self.header_bar)

        # Pinned All-Day row (auto-hidden when no all-day events in visible days)
        self.allday_bar = QFrame()
        self.allday_bar.setObjectName("calGridAllDayBar")
        self.allday_bar.setVisible(False)
        self.allday_lay = QHBoxLayout(self.allday_bar)
        self.allday_lay.setContentsMargins(0, 6, 12, 6)
        self.allday_lay.setSpacing(0)
        root.addWidget(self.allday_bar)

        # Scrollable 24-hour body
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.canvas_host = QWidget()
        self.canvas_host.setObjectName("calGridCanvasHost")
        self.canvas_lay = QHBoxLayout(self.canvas_host)
        self.canvas_lay.setContentsMargins(0, 0, 0, 0)
        self.canvas_lay.setSpacing(0)

        self.gutter = _TimeGutterWidget(self.HOUR_HEIGHT, self._theme)
        self.canvas_lay.addWidget(self.gutter)

        self.cols_wrap = QWidget()
        self.cols_lay = QHBoxLayout(self.cols_wrap)
        self.cols_lay.setContentsMargins(0, 0, 0, 0)
        self.cols_lay.setSpacing(0)
        self.canvas_lay.addWidget(self.cols_wrap, 1)

        self.scroll.setWidget(self.canvas_host)
        root.addWidget(self.scroll, 1)

    def _clear_lay(self, lay: Any) -> None:
        while lay.count():
            it = lay.takeAt(0)
            w = it.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()
            elif it.layout() is not None:
                self._clear_lay(it.layout())

    def set_data(
        self,
        days: List[date],
        meetings: List[CalendarMeeting],
        recording_info_map: Dict[str, Dict[str, Any]],
        selected_meeting_id: Optional[str] = None,
        *,
        primary_tz_id: Optional[str] = None,
        secondary_tz_ids: Optional[List[str]] = None,
    ) -> None:
        self._days = list(days)
        t = get_theme_tokens(self._theme)
        today = today_in_display_tz()
        prim_id = canonicalize_timezone_id(primary_tz_id if primary_tz_id is not None else get_display_timezone_id())
        sec_ids = normalize_secondary_timezones(
            secondary_tz_ids if secondary_tz_ids is not None else self._secondary_tz_ids,
            primary_tz_id=prim_id,
            max_secondary=3,
        )
        self._primary_tz_id = prim_id
        self._secondary_tz_ids = sec_ids

        self._clear_lay(self.header_lay)
        self._clear_lay(self.allday_lay)
        self._clear_lay(self.cols_lay)
        self.day_columns.clear()
        self.tz_header_buttons.clear()

        ref_anchor_d = days[0] if days else today
        ref_dt = datetime(ref_anchor_d.year, ref_anchor_d.month, ref_anchor_d.day, 12, 0, 0, tzinfo=resolve_tzinfo(prim_id))
        has_today = today in days
        self.gutter.set_options(
            self._theme,
            has_today,
            primary_tz_id=prim_id,
            secondary_tz_ids=sec_ids,
            anchor_date=ref_anchor_d,
        )
        col_w = self.gutter.column_width()
        total_gutter_w = self.gutter.total_width()

        # Multi-Timezone Clickable Column Header Strip (aligned pixel-for-pixel above gutter)
        tz_hdr_wrap = QWidget()
        tz_hdr_wrap.setFixedWidth(total_gutter_w)
        tz_hdr_wrap.setStyleSheet("background: transparent;")
        tz_hdr_lay = QHBoxLayout(tz_hdr_wrap)
        tz_hdr_lay.setContentsMargins(0, 0, 0, 0)
        tz_hdr_lay.setSpacing(0)

        all_tzs = [prim_id] + list(sec_ids)
        multi_mode = len(all_tzs) > 1
        for idx_tz, tid in enumerate(all_tzs):
            is_prim = (idx_tz == 0)
            abbr = _short_tz_label(tid, ref_dt=ref_dt)
            city = get_tz_city_label(tid)
            full_name = get_tz_display_name(tid, ref_dt=ref_dt)
            short_city = city if len(city) <= 7 else city[:6] + "."

            tz_btn = QPushButton()
            tz_btn.setFixedWidth(col_w)
            tz_btn.setFixedHeight(50)
            tz_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            tz_btn.setObjectName("calTzHdrPrimary" if is_prim else "calTzHdrSecondary")
            tz_btn.setAccessibleName(f"{'Primary' if is_prim else 'Secondary'} time zone {city} ({abbr})")
            if is_prim:
                tz_btn.setToolTip(f"Primary: {full_name}\nClick to switch or add time zones")
                tz_btn.clicked.connect(self.timezone_manage_requested.emit)
                tz_btn.setStyleSheet(
                    f"QPushButton#calTzHdrPrimary {{ background: transparent; border: none; border-radius: 8px; }}"
                    f"QPushButton#calTzHdrPrimary:hover {{ background: {t['surface_hover']}; }}"
                )
            else:
                tz_btn.setToolTip(f"{full_name}\nClick to make Primary time zone")
                tz_btn.clicked.connect(lambda _=False, target_tz=tid: self.timezone_promoted.emit(target_tz))
                tz_btn.setStyleSheet(
                    f"QPushButton#calTzHdrSecondary {{ background: transparent; border: none; "
                    f"border-left: 1px solid {t['outline_variant']}; border-radius: 0px; }}"
                    f"QPushButton#calTzHdrSecondary:hover {{ background: {t['accent_dawn']}; }}"
                )

            bl = QVBoxLayout(tz_btn)
            bl.setContentsMargins(2, 4, 2, 4)
            bl.setSpacing(1)
            bl.setAlignment(Qt.AlignmentFlag.AlignCenter)

            code_lbl = QLabel(abbr)
            code_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            if is_prim:
                code_lbl.setStyleSheet(
                    f"background: {t['accent_dawn'] if multi_mode else 'transparent'}; "
                    f"color: {t['accent_dawn_text'] if multi_mode else t['text_muted']}; "
                    f"border-radius: 6px; padding: 1px 5px; font-size: 9.5px; font-weight: 700; letter-spacing: 0.3px;"
                )
            else:
                code_lbl.setStyleSheet(
                    f"background: transparent; color: {t['text_secondary']}; "
                    "font-size: 9.5px; font-weight: 700; letter-spacing: 0.3px; border: none;"
                )
            bl.addWidget(code_lbl)

            if multi_mode:
                city_lbl = QLabel(short_city)
                city_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
                city_lbl.setStyleSheet(
                    f"background: transparent; color: {t['primary_btn_bg'] if is_prim else t['text_muted']}; "
                    "font-size: 8.5px; font-weight: 600; border: none;"
                )
                bl.addWidget(city_lbl)

            tz_hdr_lay.addWidget(tz_btn)
            self.tz_header_buttons.append((tid, tz_btn))

        self.header_lay.addWidget(tz_hdr_wrap)

        ad_lbl = QLabel("All day")
        ad_lbl.setFixedWidth(total_gutter_w)
        ad_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        ad_lbl.setStyleSheet(f"color: {t['text_muted']}; font-size: 10px; font-weight: 600; padding-right: 8px;")
        self.allday_lay.addWidget(ad_lbl)

        any_all_day = False
        earliest_timed_hour = 24

        for d in days:
            is_today = (d == today)
            day_all = [m for m in meetings if not m.is_cancelled and m.occurs_on_date(d)]
            all_day_evts = [m for m in day_all if m.is_all_day]
            timed_evts = sorted([m for m in day_all if not m.is_all_day], key=lambda x: x.local_start_time)
            if all_day_evts:
                any_all_day = True
            for tm in timed_evts:
                h_s = tm.local_start_time.hour if tm.local_start_time.date() == d else 0
                earliest_timed_hour = min(earliest_timed_hour, h_s)

            # Day Header Cell
            hdr_btn = QPushButton()
            hdr_btn.setObjectName("calDayHdrBtn")
            hdr_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            hdr_btn.setToolTip(f"Open Day View for {d.strftime('%A, %b %d, %Y')}")
            hdr_btn.clicked.connect(lambda _=False, td=d: self.day_header_clicked.emit(td))
            h_inner = QVBoxLayout(hdr_btn)
            h_inner.setContentsMargins(6, 2, 6, 2)
            h_inner.setSpacing(2)
            h_inner.setAlignment(Qt.AlignmentFlag.AlignCenter)

            lbl_dow = QLabel(d.strftime("%a").upper())
            lbl_dow.setAlignment(Qt.AlignmentFlag.AlignCenter)
            lbl_dow.setStyleSheet(
                f"color: {t['primary_btn_bg'] if is_today else t['text_muted']}; "
                "font-size: 10px; font-weight: 700; letter-spacing: 0.6px; background: transparent; border: none;"
            )
            h_inner.addWidget(lbl_dow)

            num_row = QHBoxLayout()
            num_row.setSpacing(4)
            num_row.setAlignment(Qt.AlignmentFlag.AlignCenter)
            lbl_num = QLabel(str(d.day) if len(days) > 1 else d.strftime("%b %d"))
            lbl_num.setAlignment(Qt.AlignmentFlag.AlignCenter)
            if is_today:
                lbl_num.setFixedHeight(26)
                lbl_num.setMinimumWidth(26 if len(days) > 1 else 66)
                lbl_num.setStyleSheet(
                    f"background: {t['primary_btn_bg']}; color: {t['primary_btn_text']}; "
                    "border-radius: 13px; padding: 0px 8px; font-size: 13px; font-weight: 700;"
                )
            else:
                lbl_num.setFixedHeight(26)
                lbl_num.setStyleSheet(
                    f"color: {t['text_primary']}; font-size: 14px; font-weight: 600; background: transparent; border: none;"
                )
            num_row.addWidget(lbl_num)

            if day_all:
                cnt_lbl = QLabel(f"{len(day_all)}")
                cnt_lbl.setStyleSheet(
                    f"background: {t['chip_bg']}; color: {t['text_muted']}; "
                    "border-radius: 8px; padding: 1px 5px; font-size: 9.5px; font-weight: 600;"
                )
                num_row.addWidget(cnt_lbl)
            h_inner.addLayout(num_row)
            hdr_btn.setFixedHeight(50)
            hdr_btn.setStyleSheet(
                f"QPushButton#calDayHdrBtn {{ background: transparent; border: none; border-radius: 10px; }}"
                f"QPushButton#calDayHdrBtn:hover {{ background: {t['surface_hover']}; }}"
            )
            self.header_lay.addWidget(hdr_btn, 1)

            # All-day column cell
            ad_col = QWidget()
            ad_col_lay = QVBoxLayout(ad_col)
            ad_col_lay.setContentsMargins(3, 0, 3, 0)
            ad_col_lay.setSpacing(3)
            for am in all_day_evts[:3]:
                rec_info = recording_info_map.get(am.id)
                _pl, acc, soft_bg, fg = platform_palette(am.platform, self._theme)
                pill = QPushButton(am.title or "All-day event")
                pill.setObjectName("calAllDayChip")
                pill.setFixedHeight(22)
                pill.setCursor(Qt.CursorShape.PointingHandCursor)
                pill.setToolTip(f"{am.title or 'All-day event'} (All day)")
                pill.setStyleSheet(
                    f"QPushButton#calAllDayChip {{ text-align: left; background: {acc}; color: #FFFFFF; "
                    f"border: 1px solid transparent; border-radius: 5px; padding: 1px 7px; font-size: 10.5px; font-weight: 600; }}"
                    f"QPushButton#calAllDayChip:hover {{ border: 1px solid #FFFFFF; }}"
                )
                pill.clicked.connect(lambda _=False, mt=am, ri=rec_info: self.meeting_clicked.emit(mt, ri))
                ad_col_lay.addWidget(pill)
            ad_col_lay.addStretch(1)
            self.allday_lay.addWidget(ad_col, 1)

            # Timed Column Canvas
            col_canvas = _DayColumnCanvas(d, self.HOUR_HEIGHT, self._theme, is_today)
            col_canvas.meeting_clicked.connect(self.meeting_clicked.emit)
            col_canvas.set_events(timed_evts, recording_info_map, selected_meeting_id, self._theme)
            self.cols_lay.addWidget(col_canvas, 1)
            self.day_columns.append((d, col_canvas))

        self.allday_bar.setVisible(any_all_day)

        # Smart auto-scroll on initial load, date-range change, or Primary TZ switch (never yank scroll on 60s ticks)
        scope_key = (tuple(days), prim_id)
        if not self._has_scrolled_initial or scope_key != self._last_scroll_scope_key:
            self._has_scrolled_initial = True
            self._last_scroll_scope_key = scope_key
            now_h = now_in_display_tz().hour
            target_h = min(earliest_timed_hour - 1, 8) if earliest_timed_hour < 24 else max(7, min(now_h - 1, 8))
            target_h = max(0, min(16, target_h))
            QTimer.singleShot(0, lambda y=target_h * self.HOUR_HEIGHT: self.scroll.verticalScrollBar().setValue(y))

    def _tick_now_line(self) -> None:
        self.gutter.update()
        for _d, col in self.day_columns:
            if col._is_today:
                col.update()

    def apply_theme(self, theme: str) -> None:
        self._theme = "dark" if (theme or "").lower() == "dark" else "light"
        t = get_theme_tokens(self._theme)
        self.setStyleSheet(
            f"""
            QFrame#calTimeGridShell {{
                background: {t['surface']};
                border: 1px solid {t['outline_variant']};
                border-radius: 16px;
            }}
            QFrame#calGridHeaderBar {{
                background: {t['surface']};
                border: none;
                border-bottom: 1px solid {t['outline_variant']};
                border-top-left-radius: 16px;
                border-top-right-radius: 16px;
            }}
            QFrame#calGridAllDayBar {{
                background: {t['surface_container']};
                border: none;
                border-bottom: 1px solid {t['outline_variant']};
            }}
            QWidget#calGridCanvasHost {{
                background: {t['surface']};
            }}
            QScrollArea {{
                background: transparent;
                border: none;
            }}
            {get_scrollbar_qss(self._theme)}
            """
        )


# ==============================================================================
# 3. FULL MONTH VIEW MATRIX
# ==============================================================================
class VoxMonthGridWidget(QFrame):
    """Full Google Calendar 2027 Month View with clickable date cells, color-coded pills & +N overflow."""

    meeting_clicked = pyqtSignal(object, object)  # (CalendarMeeting, Optional[dict])
    day_clicked = pyqtSignal(object)              # date

    def __init__(self, theme: str = "light", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("calMonthShell")
        self._theme = "dark" if (theme or "").lower() == "dark" else "light"
        self.day_cells: List[Tuple[date, QFrame]] = []
        self._build_ui()
        self.apply_theme(self._theme)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.dow_bar = QFrame()
        self.dow_bar.setObjectName("calMonthDowBar")
        dow_lay = QHBoxLayout(self.dow_bar)
        dow_lay.setContentsMargins(0, 8, 0, 8)
        dow_lay.setSpacing(0)
        for wd in ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"):
            lbl = QLabel(wd)
            lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            lbl.setObjectName("calMonthDowLbl")
            dow_lay.addWidget(lbl, 1)
        root.addWidget(self.dow_bar)

        self.grid_host = QWidget()
        self.grid_lay = QGridLayout(self.grid_host)
        self.grid_lay.setContentsMargins(0, 0, 0, 0)
        self.grid_lay.setSpacing(0)
        root.addWidget(self.grid_host, 1)

    def _clear_grid(self) -> None:
        while self.grid_lay.count():
            it = self.grid_lay.takeAt(0)
            w = it.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()

    def set_data(
        self,
        year: int,
        month: int,
        meetings: List[CalendarMeeting],
        recording_info_map: Dict[str, Dict[str, Any]],
        selected_meeting_id: Optional[str] = None,
    ) -> None:
        self._clear_grid()
        self.day_cells.clear()
        t = get_theme_tokens(self._theme)
        today = today_in_display_tz()

        first_day = date(year, month, 1)
        days_in_month = calendar.monthrange(year, month)[1]
        last_day = date(year, month, days_in_month)
        grid_start = first_day - timedelta(days=first_day.weekday())
        total_cells = ((last_day - grid_start).days + 1)
        num_weeks = 5 if total_cells <= 35 else 6

        # Pre-index meetings by local date
        by_day: Dict[date, List[CalendarMeeting]] = {}
        for m in meetings:
            if m.is_cancelled:
                continue
            for d in m.local_dates:
                by_day.setdefault(d, []).append(m)

        for week_idx in range(num_weeks):
            self.grid_lay.setRowStretch(week_idx, 1)
            for col_idx in range(7):
                self.grid_lay.setColumnStretch(col_idx, 1)
                d = grid_start + timedelta(days=week_idx * 7 + col_idx)
                in_month = (d.month == month)
                is_today = (d == today)
                day_mtgs = sorted(
                    by_day.get(d, []),
                    key=lambda x: (0 if x.is_all_day else 1, x.local_start_time),
                )

                cell = QFrame()
                cell.setObjectName("calMonthCellToday" if is_today else ("calMonthCell" if in_month else "calMonthCellOut"))
                cell.setMinimumHeight(94)
                c_lay = QVBoxLayout(cell)
                c_lay.setContentsMargins(6, 5, 6, 5)
                c_lay.setSpacing(3)

                # Top row: Day number button + count badge
                top = QHBoxLayout()
                top.setSpacing(4)
                day_txt = str(d.day) if (d.day != 1 or in_month) else d.strftime("%b %d")
                btn_day = QPushButton(day_txt)
                btn_day.setCursor(Qt.CursorShape.PointingHandCursor)
                btn_day.setFixedHeight(22)
                if is_today:
                    btn_day.setFixedWidth(22)
                    btn_day.setStyleSheet(
                        f"QPushButton {{ background: {t['primary_btn_bg']}; color: {t['primary_btn_text']}; "
                        "border: none; border-radius: 11px; font-size: 11px; font-weight: 700; padding: 0px; }}"
                    )
                else:
                    btn_day.setStyleSheet(
                        f"QPushButton {{ background: transparent; color: {t['text_primary'] if in_month else t['text_muted']}; "
                        f"border: none; border-radius: 10px; padding: 0px 5px; font-size: 11.5px; font-weight: {'600' if in_month else '400'}; }}"
                        f"QPushButton:hover {{ background: {t['surface_hover']}; }}"
                    )
                btn_day.clicked.connect(lambda _=False, td=d: self.day_clicked.emit(td))
                top.addWidget(btn_day)
                top.addStretch(1)

                if len(day_mtgs) >= 3:
                    busy_dot = QLabel(f"{len(day_mtgs)}")
                    busy_dot.setStyleSheet(
                        f"color: {t['text_muted']}; font-size: 9.5px; font-weight: 600; background: transparent; border: none;"
                    )
                    top.addWidget(busy_dot)
                c_lay.addLayout(top)

                # Event pills (up to 3 visible, +N more chip if overflow)
                max_visible = 3 if len(day_mtgs) <= 3 else 2
                for m in day_mtgs[:max_visible]:
                    rec_info = recording_info_map.get(m.id)
                    _pl, acc, soft_bg, fg = platform_palette(m.platform, self._theme)
                    is_past = m.is_past and not m.is_happening_now
                    is_sel = bool(selected_meeting_id and m.id == selected_meeting_id)
                    t_short = "" if m.is_all_day else f"{_short_time(m.local_start_time)} "
                    raw_title = (m.title or "Untitled").strip()
                    label = f"{t_short}{raw_title}"
                    if rec_info:
                        label = f"✓ {label}"
                    if len(label) > 22:
                        label = label[:20] + "…"

                    pill = QPushButton(label)
                    pill.setObjectName("calMonthEventPill")
                    pill.setFixedHeight(20)
                    pill.setMinimumWidth(0)
                    pill.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
                    pill.setCursor(Qt.CursorShape.PointingHandCursor)
                    pill.setToolTip(f"{m.title or 'Meeting'} · {m.formatted_time_range}")

                    if m.is_all_day:
                        bg_use = acc if not is_past else t["chip_bg"]
                        fg_use = "#FFFFFF" if not is_past else t["text_muted"]
                        bdr_css = f"border: 1px solid {acc};" if is_sel else "border: none;"
                        rad_css = "border-radius: 5px;"
                    elif is_past:
                        bg_use = t["surface_container"]
                        fg_use = t["text_muted"]
                        bdr_css = (
                            f"border: 1px solid {acc}; border-left: 3px solid {t['border']};"
                            if is_sel
                            else f"border: 1px solid transparent; border-left: 3px solid {t['border']};"
                        )
                        rad_css = "border-top-left-radius: 2px; border-bottom-left-radius: 2px; border-top-right-radius: 5px; border-bottom-right-radius: 5px;"
                    else:
                        bg_use = soft_bg
                        fg_use = fg
                        bdr_css = (
                            f"border: 1.5px solid {acc}; border-left: 3px solid {acc};"
                            if is_sel
                            else f"border: 1px solid transparent; border-left: 3px solid {acc};"
                        )
                        rad_css = "border-top-left-radius: 2px; border-bottom-left-radius: 2px; border-top-right-radius: 5px; border-bottom-right-radius: 5px;"

                    pill.setStyleSheet(
                        f"QPushButton#calMonthEventPill {{ text-align: left; background: {bg_use}; color: {fg_use}; "
                        f"{bdr_css} {rad_css} padding: 0px 5px; font-size: 10.5px; font-weight: 600; }}"
                        f"QPushButton#calMonthEventPill:hover {{ border: 1px solid {acc}; border-left: 3px solid {acc}; }}"
                    )
                    pill.clicked.connect(lambda _=False, mt=m, ri=rec_info: self.meeting_clicked.emit(mt, ri))
                    c_lay.addWidget(pill)

                if len(day_mtgs) > max_visible:
                    rem = len(day_mtgs) - max_visible
                    more_btn = QPushButton(f"+{rem} more")
                    more_btn.setObjectName("calMonthMoreBtn")
                    more_btn.setFixedHeight(18)
                    more_btn.setCursor(Qt.CursorShape.PointingHandCursor)
                    more_btn.setStyleSheet(
                        f"QPushButton#calMonthMoreBtn {{ text-align: left; background: transparent; color: {t['primary_btn_bg']}; "
                        "border: none; padding: 0px 4px; font-size: 10px; font-weight: 700; }"
                        f"QPushButton#calMonthMoreBtn:hover {{ text-decoration: underline; }}"
                    )
                    more_btn.clicked.connect(lambda _=False, td=d: self.day_clicked.emit(td))
                    c_lay.addWidget(more_btn)

                c_lay.addStretch(1)
                self.grid_lay.addWidget(cell, week_idx, col_idx)
                self.day_cells.append((d, cell))

    def apply_theme(self, theme: str) -> None:
        self._theme = "dark" if (theme or "").lower() == "dark" else "light"
        t = get_theme_tokens(self._theme)
        is_dark = self._theme == "dark"
        out_bg = t["background"]
        today_bg = "rgba(138, 180, 248, 0.08)" if is_dark else "rgba(25, 103, 210, 0.04)"
        self.setStyleSheet(
            f"""
            QFrame#calMonthShell {{
                background: {t['surface']};
                border: 1px solid {t['outline_variant']};
                border-radius: 16px;
            }}
            QFrame#calMonthDowBar {{
                background: {t['surface']};
                border: none;
                border-bottom: 1px solid {t['outline_variant']};
                border-top-left-radius: 16px;
                border-top-right-radius: 16px;
            }}
            QLabel#calMonthDowLbl {{
                color: {t['text_muted']};
                font-size: 10.5px;
                font-weight: 700;
                letter-spacing: 0.7px;
            }}
            QFrame#calMonthCell {{
                background: {t['surface']};
                border-right: 1px solid {t['outline_variant']};
                border-bottom: 1px solid {t['outline_variant']};
            }}
            QFrame#calMonthCellOut {{
                background: {out_bg};
                border-right: 1px solid {t['outline_variant']};
                border-bottom: 1px solid {t['outline_variant']};
            }}
            QFrame#calMonthCellToday {{
                background: {today_bg};
                border-right: 1px solid {t['outline_variant']};
                border-bottom: 1px solid {t['outline_variant']};
            }}
            """
        )


# ==============================================================================
# 4. THIS WEEK WORKLOAD DISTRIBUTION BAR
# ==============================================================================
class VoxWeekDistributionBar(QFrame):
    """Visual 7-day meeting-load bar strip for the 'This Week' executive overview."""

    day_selected = pyqtSignal(object)  # date

    def __init__(self, theme: str = "light", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("calCard")
        self._theme = "dark" if (theme or "").lower() == "dark" else "light"
        self.setFixedHeight(114)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._lay = QHBoxLayout(self)
        self._lay.setContentsMargins(14, 12, 14, 12)
        self._lay.setSpacing(8)

    def set_week_data(self, week_start: date, meetings: List[CalendarMeeting], theme: str) -> None:
        self._theme = "dark" if (theme or "").lower() == "dark" else "light"
        t = get_theme_tokens(self._theme)
        while self._lay.count():
            it = self._lay.takeAt(0)
            w = it.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()

        today = today_in_display_tz()
        day_stats: List[Tuple[date, int, int]] = []
        max_mins = 60
        for i in range(7):
            d = week_start + timedelta(days=i)
            d_mtgs = [m for m in meetings if not m.is_cancelled and m.occurs_on_date(d)]
            mins = sum(0 if m.is_all_day else max(15, m.duration_minutes) for m in d_mtgs)
            max_mins = max(max_mins, mins)
            day_stats.append((d, len(d_mtgs), mins))

        for d, cnt, mins in day_stats:
            is_today = (d == today)
            btn = QPushButton()
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setObjectName("calWeekDistBtn")
            btn.setToolTip(f"Open {d.strftime('%A, %b %d')} in Day View")
            btn.clicked.connect(lambda _=False, td=d: self.day_selected.emit(td))

            v = QVBoxLayout(btn)
            v.setContentsMargins(8, 8, 8, 8)
            v.setSpacing(4)

            lbl_d = QLabel(d.strftime("%a %d"))
            lbl_d.setAlignment(Qt.AlignmentFlag.AlignCenter)
            lbl_d.setStyleSheet(
                f"color: {t['primary_btn_bg'] if is_today else t['text_primary']}; "
                "font-size: 11px; font-weight: 700; background: transparent; border: none;"
            )
            v.addWidget(lbl_d)

            # Proportional rounded vertical load bar
            bar_host = QFrame()
            bar_host.setFixedHeight(36)
            bar_host.setStyleSheet("background: transparent; border: none;")
            bh_lay = QVBoxLayout(bar_host)
            bh_lay.setContentsMargins(14, 0, 14, 0)
            bh_lay.setSpacing(0)
            bh_lay.addStretch(1)
            fill_h = 4 if cnt == 0 else max(8, int(34 * (mins / float(max_mins))))
            bar = QFrame()
            bar.setFixedHeight(fill_h)
            bar_col = t["primary_btn_bg"] if is_today else (t["accent_fathom"] if cnt > 0 else t["outline_variant"])
            bar.setStyleSheet(f"background: {bar_col}; border-radius: 4px; border: none;")
            bh_lay.addWidget(bar)
            v.addWidget(bar_host)

            hrs = mins / 60.0
            meta_txt = "Focus" if cnt == 0 else f"{cnt} · {hrs:.1f}h" if mins >= 60 else f"{cnt} · {mins}m"
            lbl_m = QLabel(meta_txt)
            lbl_m.setAlignment(Qt.AlignmentFlag.AlignCenter)
            lbl_m.setStyleSheet(f"color: {t['text_muted']}; font-size: 10px; font-weight: 600; background: transparent; border: none;")
            v.addWidget(lbl_m)

            bdr = f"1.5px solid {t['primary_btn_bg']}" if is_today else f"1px solid {t['outline_variant']}"
            bg = t["accent_dawn"] if is_today else t["background"]
            btn.setStyleSheet(
                f"QPushButton#calWeekDistBtn {{ background: {bg}; border: {bdr}; border-radius: 10px; }}"
                f"QPushButton#calWeekDistBtn:hover {{ background: {t['surface_hover']}; border-color: {t['primary_btn_bg']}; }}"
            )
            btn.setFixedHeight(90)
            self._lay.addWidget(btn, 1)
