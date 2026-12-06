"""VOX Overall Meeting Intelligence View — Google Material 3 Customer-Aware Cross-Meeting Hub."""

from __future__ import annotations

import html
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from PyQt6.QtCore import Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from voxlocal.core.logger import get_logger
from voxlocal.engine.customer_context import (
    CustomerWorkspace,
    build_customer_continuity_briefing,
    build_customer_workspace_index,
    build_participant_directory,
    infer_customer_from_meeting,
    is_real_person_name,
    is_verified_decision_evolution,
)
from voxlocal.engine.meeting_intelligence import MeetingIntelligenceEngine
from voxlocal.storage.exporter import format_meeting_local_datetime, format_seconds_hms
from voxlocal.ui.components import VoxFlowLayout, VoxSearchField
from voxlocal.ui.meeting_studio import VoxKnowledgeBaseTab
from voxlocal.ui.meeting_ui_helpers import (
    VoxFlatComboBox,
    VoxInfoTooltipButton,
    VoxSegmentedControl,
    format_short_human_date,
    humanize_meeting_id_references,
    render_safe_markdown_html,
)
from voxlocal.ui.theme import (
    get_scrollbar_qss,
    get_theme_palette,
    get_theme_tokens,
    get_ui_font,
)

logger = get_logger("ui.overall_intelligence")

# Harmonious Google Material 3 avatar palette for Customer / Account badges
_ACCOUNT_PALETTE_LIGHT = (
    ("#E8F0FE", "#1967D2"),
    ("#E6F4EA", "#137333"),
    ("#FEF7E0", "#B06000"),
    ("#F3E8FD", "#7627BB"),
    ("#FCE8E6", "#C5221F"),
    ("#E4F7FB", "#007B83"),
)
_ACCOUNT_PALETTE_DARK = (
    ("#1E3A5F", "#8AB4F8"),
    ("#133B27", "#81C995"),
    ("#422D0C", "#FDD663"),
    ("#321F47", "#D7AEFB"),
    ("#471E1D", "#F28B82"),
    ("#123840", "#78D9EC"),
)


def _account_colors(name: str, theme: str) -> Tuple[str, str]:
    pal = _ACCOUNT_PALETTE_DARK if theme == "dark" else _ACCOUNT_PALETTE_LIGHT
    h = sum(ord(ch) for ch in (name or "V"))
    return pal[h % len(pal)]


def _account_initials(name: str) -> str:
    words = [w for w in str(name or "").split() if w and w[0].isalnum()]
    if not words:
        return "V"
    if len(words) == 1:
        return words[0][:2].upper()
    return (words[0][0] + words[1][0]).upper()


def _clear_layout_widgets(layout: QVBoxLayout, keep_trailing_stretch: bool = True) -> None:
    min_cnt = 1 if keep_trailing_stretch else 0
    while layout.count() > min_cnt:
        item = layout.takeAt(0)
        w = item.widget()
        if w is not None:
            w.hide()
            w.setParent(None)
            w.deleteLater()
        elif item.layout() is not None:
            sub = item.layout()
            while sub.count():
                sub_it = sub.takeAt(0)
                if sub_it.widget() is not None:
                    sub_it.widget().hide()
                    sub_it.widget().setParent(None)
                    sub_it.widget().deleteLater()


class _ClickableKpiCard(QFrame):
    """Material 3 interactive KPI summary tile that navigates to its matching subview when clicked."""

    clicked = pyqtSignal()

    def __init__(self, parent: Optional[QWidget] = None, *, clickable: bool = True) -> None:
        super().__init__(parent)
        self._clickable = bool(clickable)
        self.setObjectName("overallKpiCard")
        self.setProperty("clickable", "true" if self._clickable else "false")
        if self._clickable:
            self.setCursor(Qt.CursorShape.PointingHandCursor)

    def mouseReleaseEvent(self, event: Any) -> None:
        if self._clickable and event is not None and event.button() == Qt.MouseButton.LeftButton:
            if self.rect().contains(event.pos()):
                self.clicked.emit()
        super().mouseReleaseEvent(event)


class VoxOverallIntelligenceView(QWidget):
    """
    Google Material 3 Overall Meeting Intelligence Studio operating strictly across the user's
    filtered local meeting library with automatic Customer / Account context isolation,
    verified cross-meeting decisions & actions, real participant discovery, and continuity briefings.
    """

    open_meeting_requested = pyqtSignal(int, float)
    ask_overall_requested = pyqtSignal(str)
    scope_changed = pyqtSignal(object, str)  # (Optional[List[int]], scope_summary_text)
    rebuild_knowledge_requested = pyqtSignal(bool)

    SUBVIEWS = (
        ("overview", "Overview"),
        ("actions", "Actions"),
        ("decisions", "Decisions"),
        ("knowledge", "Knowledge"),
        ("compare", "Brief && Compare"),
    )

    def __init__(
        self,
        db: Any = None,
        engine: Optional[MeetingIntelligenceEngine] = None,
        theme: str = "light",
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.db = db
        self.engine = engine or (MeetingIntelligenceEngine(db) if db is not None else None)
        self.theme = (theme or "light").lower()
        self._all_unfiltered_meetings: List[Dict[str, Any]] = []
        self._filtered_meetings: List[Dict[str, Any]] = []
        self._filtered_ids: Optional[List[int]] = None
        self._customer_workspaces: Dict[str, CustomerWorkspace] = {}
        self._active_customer_key: Optional[str] = None
        self._active_customer_name: str = ""
        self._scope_label: str = "All Meetings"
        self._actions_filter: str = "open"
        self._decisions_filter: str = "all"
        self._has_compared: bool = False
        self._needs_refresh: bool = False
        self._dirty_subviews: set[int] = set()
        self._actions_render_limit: int = 40
        self._decisions_render_limit: int = 60
        self._snap_cache: Dict[str, Any] = {}
        self._last_query: str = ""

        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(200)
        self._search_timer.timeout.connect(self.refresh_data)

        self._build_ui()
        self.apply_theme(self.theme)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(10)

        # 1. Clean Google Material 3 Workspace Header & Scope Controls
        self.header_card = QFrame()
        self.header_card.setObjectName("overallHeaderCard")
        self.header_card.setMinimumWidth(0)
        hc_lay = QVBoxLayout(self.header_card)
        hc_lay.setContentsMargins(16, 12, 16, 12)
        hc_lay.setSpacing(10)

        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        self.lbl_title = QLabel("Overall Meeting Intelligence")
        title_row.addWidget(self.lbl_title)

        _overall_info_desc = (
            "Cross-meeting discovery across your local meetings. Contexts are grouped automatically "
            "from meeting titles and calendar attendee domains into Customer Accounts, 1:1 & People, "
            "and Internal Syncs so customer discussions never mix."
        )
        self.btn_info = VoxInfoTooltipButton(
            _overall_info_desc,
            theme=self.theme,
            accessible_name="About Overall Meeting Intelligence",
            size=20,
            parent=self.header_card,
        )
        title_row.addWidget(self.btn_info)

        self.lbl_subtitle = QLabel(_overall_info_desc, self.header_card)
        self.lbl_subtitle.setVisible(False)

        title_row.addStretch(1)

        self.lbl_scope_pill = QLabel("All Recorded Meetings")
        self.lbl_scope_pill.setObjectName("overallScopePill")
        self.lbl_scope_pill.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.lbl_scope_pill.setMaximumWidth(420)
        title_row.addWidget(self.lbl_scope_pill)
        hc_lay.addLayout(title_row)

        # Filter Strip: Customer / Account + Time + Folder + Platform + Pill Search + Reset
        filter_row = QHBoxLayout()
        filter_row.setSpacing(7)

        self.combo_customer = VoxFlatComboBox(
            self.header_card, leading_icon_name="users", theme=self.theme, height=32, radius=16.0, min_width=136
        )
        self.combo_customer.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.combo_customer.setMinimumContentsLength(10)
        self.combo_customer.setMaxVisibleItems(16)
        self.combo_customer.addItem("All Contexts", None)
        self.combo_customer.setToolTip(
            "Filter meetings, insights, and Ask VOX by Customer Account, 1:1 Contact, or Internal Sync"
        )
        self.combo_customer.currentIndexChanged.connect(self.refresh_data)
        filter_row.addWidget(self.combo_customer)

        self.combo_date = VoxFlatComboBox(self.header_card, theme=self.theme, height=32, radius=16.0, min_width=94)
        self.combo_date.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.combo_date.setMinimumContentsLength(8)
        for label, val in (
            ("All Time", "Anytime"),
            ("Today", "Today"),
            ("Last 7 Days", "Last 7 Days"),
            ("Last 30 Days", "Last 30 Days"),
            ("Last 90 Days", "Last 90 Days"),
        ):
            self.combo_date.addItem(label, val)
        self.combo_date.currentIndexChanged.connect(self.refresh_data)
        filter_row.addWidget(self.combo_date)

        self.combo_folder = VoxFlatComboBox(
            self.header_card, leading_icon_name="folder", theme=self.theme, height=32, radius=16.0, min_width=116
        )
        self.combo_folder.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.combo_folder.setMinimumContentsLength(9)
        self.combo_folder.addItem("All Folders", None)
        self.combo_folder.currentIndexChanged.connect(self.refresh_data)
        filter_row.addWidget(self.combo_folder)

        self.combo_platform = VoxFlatComboBox(self.header_card, theme=self.theme, height=32, radius=16.0, min_width=112)
        self.combo_platform.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.combo_platform.setMinimumContentsLength(9)
        for label, val in (
            ("All Platforms", "All Sources"),
            ("Microsoft Teams", "Microsoft Teams"),
            ("Zoom", "Zoom"),
            ("Google Meet", "Google Meet"),
            ("Desktop App", "Desktop App"),
            ("Ad-hoc Meeting", "Meeting"),
        ):
            self.combo_platform.addItem(label, val)
        self.combo_platform.currentIndexChanged.connect(self.refresh_data)
        filter_row.addWidget(self.combo_platform)

        self.search_input = VoxSearchField("Search accounts, meetings, decisions, people...")
        self.search_input.setMinimumWidth(140)
        self.search_input.setFixedHeight(32)
        self.search_input.textChanged.connect(lambda _t: self._search_timer.start())
        filter_row.addWidget(self.search_input, 1)

        self.btn_reset_filters = QPushButton("Reset")
        self.btn_reset_filters.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_reset_filters.setFixedHeight(32)
        self.btn_reset_filters.setToolTip("Clear active account, date, folder, platform, and search filters")
        self.btn_reset_filters.setVisible(False)
        self.btn_reset_filters.clicked.connect(self.reset_filters)
        filter_row.addWidget(self.btn_reset_filters)
        hc_lay.addLayout(filter_row)

        # Sub-navigation Material 3 segmented pill bar
        nav_row = QHBoxLayout()
        nav_row.setSpacing(8)
        self.subnav = VoxSegmentedControl(list(self.SUBVIEWS), parent=self.header_card, theme=self.theme)
        self.subnav.selection_changed.connect(self._on_subnav_changed)
        nav_row.addWidget(self.subnav)
        nav_row.addStretch(1)
        hc_lay.addLayout(nav_row)

        root.addWidget(self.header_card)

        # 2. Stacked Subviews (indices 0..4 preserved strictly)
        self.stack = QStackedWidget()
        self.stack.setMinimumWidth(0)

        # Page 0: Overview & Native Material 3 Customer Workspaces (single smooth outer scroll — ZERO nested scrollbars!)
        self.overview_scroll = QScrollArea()
        self.overview_scroll.setWidgetResizable(True)
        self.overview_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.overview_scroll.setFrameShape(QFrame.Shape.NoFrame)
        ov_host = QWidget()
        ov_host.setMinimumWidth(0)
        ov_lay = QVBoxLayout(ov_host)
        ov_lay.setContentsMargins(0, 2, 6, 14)
        ov_lay.setSpacing(12)

        # Material 3 Tonal KPI Strip
        self.kpi_row = QHBoxLayout()
        self.kpi_row.setSpacing(10)
        self._kpi_cards: Dict[str, Tuple[QFrame, QLabel, QLabel]] = {}
        kpi_specs = (
            ("meetings", "Meetings", "", "Total meetings matching your active scope"),
            ("duration", "Recorded Hours", "", "Total recorded duration in scope"),
            ("decisions", "Decisions", "decisions", "Inspect decisions across these meetings"),
            ("actions", "Open Actions", "actions", "Inspect open commitments and owners"),
            ("knowledge", "Memory Items", "knowledge", "Browse remembered people, clients, and facts"),
        )
        for key, label, target_subview, tip in kpi_specs:
            card = _ClickableKpiCard(clickable=bool(target_subview))
            card.setMinimumWidth(0)
            card.setToolTip(tip)
            if target_subview:
                card.clicked.connect(lambda sv=target_subview: self.set_subview(sv))
            cl = QVBoxLayout(card)
            cl.setContentsMargins(14, 11, 14, 11)
            cl.setSpacing(3)
            val_lbl = QLabel("0")
            val_lbl.setObjectName("overallKpiVal")
            cap_lbl = QLabel(label)
            cap_lbl.setObjectName("overallKpiCap")
            cl.addWidget(val_lbl)
            cl.addWidget(cap_lbl)
            self.kpi_row.addWidget(card, 1)
            self._kpi_cards[key] = (card, val_lbl, cap_lbl)
        ov_lay.addLayout(self.kpi_row)

        # Quick Conversational Prompt Strip (shown when Ask VOX rail is hidden)
        prompt_card = QFrame()
        prompt_card.setObjectName("overallSectionCard")
        prompt_card.setMinimumWidth(0)
        self.prompt_strip_card = prompt_card
        pl = QHBoxLayout(prompt_card)
        pl.setContentsMargins(14, 9, 14, 9)
        pl.setSpacing(8)
        self.lbl_ask_strip = QLabel("Ask VOX:")
        pl.addWidget(self.lbl_ask_strip)
        self._prompt_buttons: List[QPushButton] = []
        for lbl, q in (
            ("Account Status", "Give me a customer-by-customer status overview with open commitments and risks."),
            ("Open Promises", "What commitments or promises are still pending across these meetings?"),
            ("Decisions", "Summarize confirmed vs proposed decisions across recent meetings and note any changes."),
            ("Prep Next Call", "Prepare me for the next meeting based on recent discussions and open issues."),
        ):
            b = QPushButton(lbl)
            b.setObjectName("overallChipBtn")
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda _=False, qq=q: self.ask_overall_requested.emit(qq))
            pl.addWidget(b)
            self._prompt_buttons.append(b)
        pl.addStretch(1)
        ov_lay.addWidget(prompt_card)

        # Native Material 3 Overview Sections Host (Customer Workspaces + People/Themes + Meetings)
        self.overview_cards_host = QWidget(ov_host)
        self.overview_cards_host.setMinimumWidth(0)
        self.overview_cards_layout = QVBoxLayout(self.overview_cards_host)
        self.overview_cards_layout.setContentsMargins(0, 0, 0, 0)
        self.overview_cards_layout.setSpacing(12)
        self.overview_cards_layout.addStretch(1)
        ov_lay.addWidget(self.overview_cards_host, 1)

        # Hidden compatibility QTextBrowser (kept synced for any caller inspecting overview_browser)
        self.overview_browser = QTextBrowser(ov_host)
        self.overview_browser.setVisible(False)

        self.overview_scroll.setWidget(ov_host)
        self.stack.addWidget(self.overview_scroll)

        # Page 1: Commitments & Actions across meetings
        act_page = QWidget()
        act_page.setMinimumWidth(0)
        act_lay = QVBoxLayout(act_page)
        act_lay.setContentsMargins(0, 2, 0, 0)
        act_lay.setSpacing(10)
        act_flt = QHBoxLayout()
        act_flt.setSpacing(6)
        self._action_filter_btns: Dict[str, QPushButton] = {}
        for fk, flbl in (
            ("open", "Open"),
            ("all", "All"),
            ("completed", "Completed"),
            ("blocked", "Blocked"),
            ("unassigned", "Unassigned Owner"),
        ):
            btn = QPushButton(flbl)
            btn.setCheckable(True)
            btn.setChecked(fk == "open")
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _=False, k=fk: self._set_action_filter(k))
            act_flt.addWidget(btn)
            self._action_filter_btns[fk] = btn
        act_flt.addStretch(1)
        self.lbl_actions_count = QLabel("0 action items")
        act_flt.addWidget(self.lbl_actions_count)
        act_lay.addLayout(act_flt)

        self.actions_scroll = QScrollArea()
        self.actions_scroll.setWidgetResizable(True)
        self.actions_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.actions_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.actions_list_host = QWidget()
        self.actions_list_host.setMinimumWidth(0)
        self.actions_list_layout = QVBoxLayout(self.actions_list_host)
        self.actions_list_layout.setContentsMargins(0, 0, 6, 12)
        self.actions_list_layout.setSpacing(8)
        self.actions_list_layout.addStretch(1)
        self.actions_scroll.setWidget(self.actions_list_host)
        act_lay.addWidget(self.actions_scroll, 1)
        self.stack.addWidget(act_page)

        # Page 2: Decisions & Evolution across meetings (Real Native Material 3 Cards — ZERO false REVERSED noise!)
        dec_page = QWidget()
        dec_page.setMinimumWidth(0)
        dec_lay = QVBoxLayout(dec_page)
        dec_lay.setContentsMargins(0, 2, 0, 0)
        dec_lay.setSpacing(10)
        dec_flt = QHBoxLayout()
        dec_flt.setSpacing(6)
        self._decision_filter_btns: Dict[str, QPushButton] = {}
        for dk, dlbl in (
            ("all", "All"),
            ("confirmed", "Confirmed"),
            ("proposed", "Proposed"),
            ("unresolved", "Unresolved"),
        ):
            btn = QPushButton(dlbl)
            btn.setCheckable(True)
            btn.setChecked(dk == "all")
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _=False, k=dk: self._set_decision_filter(k))
            dec_flt.addWidget(btn)
            self._decision_filter_btns[dk] = btn
        dec_flt.addStretch(1)
        self.lbl_decisions_count = QLabel("0 decisions")
        dec_flt.addWidget(self.lbl_decisions_count)
        dec_lay.addLayout(dec_flt)

        self.decisions_scroll = QScrollArea()
        self.decisions_scroll.setWidgetResizable(True)
        self.decisions_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.decisions_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.decisions_list_host = QWidget()
        self.decisions_list_host.setMinimumWidth(0)
        self.decisions_list_layout = QVBoxLayout(self.decisions_list_host)
        self.decisions_list_layout.setContentsMargins(0, 0, 6, 12)
        self.decisions_list_layout.setSpacing(8)
        self.decisions_list_layout.addStretch(1)
        self.decisions_scroll.setWidget(self.decisions_list_host)
        dec_lay.addWidget(self.decisions_scroll, 1)

        # Hidden compatibility QTextBrowser synced on every decisions render
        self.decisions_browser = QTextBrowser(dec_page)
        self.decisions_browser.setVisible(False)
        self.stack.addWidget(dec_page)

        # Page 3: Global Knowledge Library
        self.global_knowledge_tab = VoxKnowledgeBaseTab(
            parent=self,
            theme=self.theme,
            db=self.db,
            strict_meeting_scope=False,
        )
        self.global_knowledge_tab.open_meeting_requested.connect(self.open_meeting_requested.emit)
        self.global_knowledge_tab.rebuild_requested.connect(lambda: self.rebuild_knowledge_requested.emit(False))
        self.global_knowledge_tab.rebuild_with_extract_requested.connect(self.rebuild_knowledge_requested.emit)
        self.stack.addWidget(self.global_knowledge_tab)

        # Page 4: Customer Continuity Briefings & Side-by-Side Meeting Comparison
        cmp_page = QWidget()
        cmp_page.setMinimumWidth(0)
        cmp_lay = QVBoxLayout(cmp_page)
        cmp_lay.setContentsMargins(0, 2, 0, 0)
        cmp_lay.setSpacing(10)

        cmp_bar = QFrame()
        cmp_bar.setObjectName("overallSectionCard")
        cmp_bar.setMinimumWidth(0)
        self.compare_controls_card = cmp_bar
        cb_lay = QVBoxLayout(cmp_bar)
        cb_lay.setContentsMargins(14, 12, 14, 12)
        cb_lay.setSpacing(10)

        row_brief = QHBoxLayout()
        row_brief.setSpacing(8)
        self.lbl_brief_hdr = QLabel("Continuity Briefing:")
        row_brief.addWidget(self.lbl_brief_hdr)
        self.combo_brief_customer = VoxFlatComboBox(cmp_bar, theme=self.theme, height=32, radius=10.0, min_width=162)
        self.combo_brief_customer.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.combo_brief_customer.setMinimumContentsLength(12)
        self.combo_brief_customer.setMaxVisibleItems(16)
        self.combo_brief_customer.addItem("Pick account or 1:1...", "")
        self.combo_brief_customer.currentIndexChanged.connect(self._on_brief_customer_picked)
        row_brief.addWidget(self.combo_brief_customer)
        self.txt_briefing_topic = VoxSearchField("Or enter customer, project, or topic (e.g. Strata, Avara)...")
        self.txt_briefing_topic.setFixedHeight(32)
        self.txt_briefing_topic.returnPressed.connect(self._run_briefing)
        row_brief.addWidget(self.txt_briefing_topic, 1)
        self.btn_run_briefing = QPushButton("Generate Briefing")
        self.btn_run_briefing.setObjectName("overallPrimaryBtn")
        self.btn_run_briefing.setFixedHeight(32)
        self.btn_run_briefing.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_run_briefing.clicked.connect(self._run_briefing)
        row_brief.addWidget(self.btn_run_briefing)
        cb_lay.addLayout(row_brief)

        row_cmp = QHBoxLayout()
        row_cmp.setSpacing(8)
        self.lbl_cmp_hdr = QLabel("Compare Two Calls:")
        row_cmp.addWidget(self.lbl_cmp_hdr)
        self.btn_cmp_info = VoxInfoTooltipButton(
            "Compare two recorded meetings side by side to review topic evolution, decision changes, and carry-over commitments.",
            theme=self.theme,
            accessible_name="About meeting comparison",
            size=20,
            parent=cmp_bar,
        )
        row_cmp.addWidget(self.btn_cmp_info)
        self.combo_cmp_a = VoxFlatComboBox(cmp_bar, theme=self.theme, height=32, radius=10.0)
        self.combo_cmp_a.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.combo_cmp_a.setMinimumContentsLength(12)
        self.combo_cmp_b = VoxFlatComboBox(cmp_bar, theme=self.theme, height=32, radius=10.0)
        self.combo_cmp_b.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.combo_cmp_b.setMinimumContentsLength(12)
        row_cmp.addWidget(self.combo_cmp_a, 1)
        lbl_vs = QLabel("vs")
        lbl_vs.setObjectName("overallVsLabel")
        row_cmp.addWidget(lbl_vs)
        row_cmp.addWidget(self.combo_cmp_b, 1)
        self.btn_run_compare = QPushButton("Compare")
        self.btn_run_compare.setObjectName("overallSecondaryBtn")
        self.btn_run_compare.setFixedHeight(32)
        self.btn_run_compare.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_run_compare.clicked.connect(self._run_compare)
        row_cmp.addWidget(self.btn_run_compare)
        cb_lay.addLayout(row_cmp)

        cmp_lay.addWidget(cmp_bar)

        # Rounded Material 3 Output Card for Briefings & Comparisons
        self.compare_output_card = QFrame()
        self.compare_output_card.setObjectName("overallOutputCard")
        coc_lay = QVBoxLayout(self.compare_output_card)
        coc_lay.setContentsMargins(16, 14, 14, 14)
        coc_lay.setSpacing(0)

        self.compare_browser = QTextBrowser()
        self.compare_browser.setObjectName("overallOutputBrowser")
        self.compare_browser.setOpenExternalLinks(False)
        self.compare_browser.setFrameShape(QFrame.Shape.NoFrame)
        self.compare_browser.anchorClicked.connect(self._on_anchor_clicked)
        coc_lay.addWidget(self.compare_browser, 1)
        cmp_lay.addWidget(self.compare_output_card, 1)
        self.stack.addWidget(cmp_page)

        root.addWidget(self.stack, 1)

    def _on_brief_customer_picked(self, _idx: int) -> None:
        val = str(self.combo_brief_customer.currentData() or "").strip()
        if val and val != "__section_header__":
            self.txt_briefing_topic.setText(val)
            self._run_briefing()

    def _on_subnav_changed(self, key: str) -> None:
        idx_map = {k: i for i, (k, _) in enumerate(self.SUBVIEWS)}
        idx = idx_map.get(key, 0)
        self.stack.setCurrentIndex(idx)
        self._render_subview_if_dirty(idx)

    def _render_subview_if_dirty(self, idx: int) -> None:
        if idx not in self._dirty_subviews and idx != 3:
            return
        self._dirty_subviews.discard(idx)
        if idx == 0:
            self._render_overview(self._snap_cache, query=self._last_query)
        elif idx == 1:
            self._render_actions()
        elif idx == 2:
            self._render_decisions()
        elif idx == 3 and hasattr(self, "global_knowledge_tab"):
            if hasattr(self.global_knowledge_tab, "set_scope_meeting_ids"):
                self.global_knowledge_tab.set_scope_meeting_ids(self._filtered_ids)
            self.global_knowledge_tab.refresh_items()

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        if getattr(self, "_needs_refresh", False):
            self._needs_refresh = False
            self.refresh_data()

    def set_subview(self, key: str) -> None:
        if hasattr(self, "subnav"):
            self.subnav.set_current(key, emit=False)
        self._on_subnav_changed(key)

    def set_db(self, db: Any, engine: Optional[MeetingIntelligenceEngine] = None) -> None:
        self.db = db
        if engine is not None:
            self.engine = engine
        elif db is not None and self.engine is None:
            self.engine = MeetingIntelligenceEngine(db)
        if hasattr(self, "global_knowledge_tab"):
            self.global_knowledge_tab.db = db
        self.refresh_folders()
        self.refresh_data()

    def get_active_customer_name(self) -> str:
        return self._active_customer_name

    def focus_customer(self, customer_key: Optional[str]) -> None:
        """Select a specific customer/account in combo_customer (or None for All Accounts)."""
        if not hasattr(self, "combo_customer"):
            return
        idx = self.combo_customer.findData(customer_key)
        if idx >= 0:
            self.combo_customer.setCurrentIndex(idx)
        elif customer_key is None:
            self.combo_customer.setCurrentIndex(0)

    def open_customer_briefing(self, customer_name: str) -> None:
        """Jump straight to Brief & Compare and generate an instant continuity briefing for `customer_name`."""
        self.set_subview("compare")
        self.txt_briefing_topic.setText(str(customer_name or "").strip())
        self._run_briefing()

    def refresh_folders(self) -> None:
        if not hasattr(self, "combo_folder") or self.db is None or not hasattr(self.db, "list_folders"):
            return
        cur = self.combo_folder.currentData()
        self.combo_folder.blockSignals(True)
        self.combo_folder.clear()
        self.combo_folder.addItem("All Folders", None)
        try:
            folders = self.db.list_folders()
            if isinstance(folders, (list, tuple)):
                for f in folders:
                    if isinstance(f, dict) and "id" in f and "name" in f:
                        self.combo_folder.addItem(str(f["name"]).strip(), f["id"])
        except Exception:
            pass
        matched = False
        for i in range(self.combo_folder.count()):
            if self.combo_folder.itemData(i) == cur:
                self.combo_folder.setCurrentIndex(i)
                matched = True
                break
        if not matched:
            self.combo_folder.setCurrentIndex(0)
        self.combo_folder.blockSignals(False)
        if cur is not None and not matched:
            if self.isVisible():
                self.refresh_data()
            else:
                self._needs_refresh = True

    def _partition_workspaces(
        self, workspaces: Dict[str, CustomerWorkspace]
    ) -> Tuple[List[CustomerWorkspace], List[CustomerWorkspace], List[CustomerWorkspace]]:
        """Partition workspaces cleanly into (Customer Accounts, 1:1 & People, Internal & General)."""
        customers = sorted(
            [w for w in workspaces.values() if w.kind == "customer"],
            key=lambda w: (-len(w.meeting_ids), w.display_name.lower()),
        )
        people_1on1 = sorted(
            [w for w in workspaces.values() if w.kind == "person_1on1"],
            key=lambda w: (-len(w.meeting_ids), w.display_name.lower()),
        )
        internals = sorted(
            [w for w in workspaces.values() if w.kind not in ("customer", "person_1on1")],
            key=lambda w: (0 if w.key == "internal_syncs" else 1, -len(w.meeting_ids), w.display_name.lower()),
        )
        return customers, people_1on1, internals

    def _refresh_customer_combos(self, workspaces: Dict[str, CustomerWorkspace]) -> None:
        customers, people_1on1, internals = self._partition_workspaces(workspaces)
        groups = (
            ("Customer Accounts", customers),
            ("1:1 & People", people_1on1),
            ("Internal & General", internals),
        )
        if hasattr(self, "combo_customer"):
            cur_key = self.combo_customer.currentData()
            if cur_key == "__section_header__":
                cur_key = None
            self.combo_customer.blockSignals(True)
            self.combo_customer.clear()
            self.combo_customer.addItem("All Contexts", None)
            for grp_label, grp_items in groups:
                if not grp_items:
                    continue
                self.combo_customer.add_section_header(grp_label)
                for ws in grp_items:
                    cnt = len(ws.meeting_ids)
                    self.combo_customer.addItem(f"{ws.display_name} ({cnt})", ws.key)
            idx = self.combo_customer.findData(cur_key) if cur_key else 0
            self.combo_customer.setCurrentIndex(idx if idx >= 0 else 0)
            self.combo_customer.blockSignals(False)

        if hasattr(self, "combo_brief_customer"):
            cur_b = self.combo_brief_customer.currentData()
            if cur_b == "__section_header__":
                cur_b = ""
            self.combo_brief_customer.blockSignals(True)
            self.combo_brief_customer.clear()
            self.combo_brief_customer.addItem("Pick account or 1:1...", "")
            for grp_label, grp_items in groups:
                if not grp_items:
                    continue
                self.combo_brief_customer.add_section_header(grp_label)
                for ws in grp_items:
                    self.combo_brief_customer.addItem(ws.display_name, ws.display_name)
            idx_b = self.combo_brief_customer.findData(cur_b) if cur_b else 0
            self.combo_brief_customer.setCurrentIndex(idx_b if idx_b >= 0 else 0)
            self.combo_brief_customer.blockSignals(False)

    def reset_filters(self) -> None:
        for cb in (self.combo_customer, self.combo_date, self.combo_folder, self.combo_platform):
            cb.blockSignals(True)
            cb.setCurrentIndex(0)
            cb.blockSignals(False)
        self.search_input.blockSignals(True)
        self.search_input.setText("")
        self.search_input.blockSignals(False)
        self.refresh_data()

    def get_active_scope(self) -> Tuple[Optional[List[int]], str]:
        return self._filtered_ids, self._scope_label

    def refresh_data(self) -> None:
        if self.db is None or not hasattr(self.db, "list_meetings"):
            return
        db_path = getattr(self.db, "db_path", None)
        if db_path and ":memory:" not in str(db_path).lower() and not Path(str(db_path)).exists():
            return

        date_val = str(self.combo_date.currentData() or "Anytime")
        date_lbl = self.combo_date.currentText()
        folder_id = self.combo_folder.currentData()
        folder_lbl = self.combo_folder.currentText()
        plat_val = str(self.combo_platform.currentData() or "All Sources")
        plat_lbl = self.combo_platform.currentText()
        query = self.search_input.text().strip()

        raw_meetings = self.db.list_meetings(
            search_query=query,
            folder_id=folder_id,
            source_platform=plat_val,
            timeframe=date_val,
            limit=400,
        )
        base_meetings = [m for m in raw_meetings if isinstance(m, dict)] if isinstance(raw_meetings, (list, tuple)) else []
        self._all_unfiltered_meetings = list(base_meetings)

        all_ws = build_customer_workspace_index(self.db, meetings=base_meetings)
        self._refresh_customer_combos(all_ws)

        cust_key = self.combo_customer.currentData() if hasattr(self, "combo_customer") else None
        if cust_key == "__section_header__":
            cust_key = None
        self._active_customer_key = str(cust_key) if cust_key else None
        active_ws = all_ws.get(self._active_customer_key) if self._active_customer_key else None
        self._active_customer_name = active_ws.display_name if active_ws is not None else ""

        if active_ws is not None:
            cust_mid_set = set(active_ws.meeting_ids)
            meetings = [m for m in base_meetings if m.get("id") in cust_mid_set]
            self._customer_workspaces = {active_ws.key: active_ws}
        else:
            meetings = base_meetings
            self._customer_workspaces = all_ws

        self._filtered_meetings = list(meetings)

        is_filtered = bool(
            active_ws is not None
            or date_val != "Anytime"
            or folder_id is not None
            or plat_val != "All Sources"
            or query
        )
        self._filtered_ids = [int(m["id"]) for m in meetings] if is_filtered else None
        if hasattr(self, "btn_reset_filters"):
            self.btn_reset_filters.setVisible(is_filtered)

        done_cnt = sum(1 for m in meetings if str(m.get("status") or "").lower() == "completed")
        short_parts: List[str] = []
        if active_ws is not None:
            short_parts.append(active_ws.display_name)
        short_parts.append(f"{len(meetings)} meeting{'s' if len(meetings) != 1 else ''}")
        if date_val != "Anytime":
            short_parts.append(date_lbl)
        if folder_id is not None:
            short_parts.append(folder_lbl)
        if plat_val != "All Sources":
            short_parts.append(plat_lbl)
        if query:
            short_parts.append(f'"{query[:22]}"')
        self._scope_label = " · ".join(short_parts)
        self.lbl_scope_pill.setText(self._scope_label)
        self.lbl_scope_pill.setToolTip(
            f"{len(meetings)} meeting{'s' if len(meetings) != 1 else ''} in scope ({done_cnt} completed) · {date_lbl}"
        )
        self.scope_changed.emit(self._filtered_ids, self._scope_label)

        raw_snap = (
            self.db.get_library_intelligence_snapshot(meeting_ids=self._filtered_ids)
            if hasattr(self.db, "get_library_intelligence_snapshot")
            else {}
        )
        snap = raw_snap if isinstance(raw_snap, dict) else {}
        self._snap_cache = snap
        self._last_query = query
        self._needs_refresh = False
        self._actions_render_limit = 40
        self._decisions_render_limit = 60
        self._update_kpis(snap)
        self._populate_compare_combos(meetings)
        self._dirty_subviews = {0, 1, 2, 3}
        cur_idx = self.stack.currentIndex() if hasattr(self, "stack") else 0
        self._dirty_subviews.discard(cur_idx)
        if cur_idx == 0:
            self._render_overview(snap, query=query)
        elif cur_idx == 1:
            self._render_actions()
        elif cur_idx == 2:
            self._render_decisions()
        elif cur_idx == 3 and hasattr(self, "global_knowledge_tab"):
            if hasattr(self.global_knowledge_tab, "set_scope_meeting_ids"):
                self.global_knowledge_tab.set_scope_meeting_ids(self._filtered_ids)
            self.global_knowledge_tab.refresh_items()

    def _update_kpis(self, snap: Dict[str, Any]) -> None:
        dur_hrs = float(snap.get("total_duration_sec") or 0.0) / 3600.0
        vals = {
            "meetings": str(int(snap.get("total_meetings") or 0)),
            "duration": f"{dur_hrs:.1f}h",
            "decisions": str(int(snap.get("decisions_count") or 0)),
            "actions": str(int(snap.get("open_actions") or 0)),
            "knowledge": str(int(snap.get("knowledge_count") or 0)),
        }
        for key, txt in vals.items():
            if key in self._kpi_cards:
                self._kpi_cards[key][1].setText(txt)

    def _make_section_card(self, title: str, right_widget: Optional[QWidget] = None) -> Tuple[QFrame, QVBoxLayout]:
        t = get_theme_tokens(self.theme)
        card = QFrame()
        card.setObjectName("overallNativeSection")
        card.setStyleSheet(
            f"QFrame#overallNativeSection {{ background: {t['surface']}; border: 1px solid {t['outline_variant']}; border-radius: 14px; }}"
        )
        lay = QVBoxLayout(card)
        lay.setContentsMargins(16, 13, 16, 14)
        lay.setSpacing(10)

        hdr = QHBoxLayout()
        hdr.setSpacing(8)
        lbl = QLabel(title)
        lbl.setStyleSheet(f"font-size: 14px; font-weight: 600; color: {t['text_primary']}; background: transparent;")
        hdr.addWidget(lbl)
        hdr.addStretch(1)
        if right_widget is not None:
            hdr.addWidget(right_widget)
        lay.addLayout(hdr)
        return card, lay

    def _make_pill_label(self, text: str, bg: str, fg: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setStyleSheet(
            f"background: {bg}; color: {fg}; border: none; border-radius: 9px; "
            f"padding: 2px 9px; font-size: 11px; font-weight: 600;"
        )
        return lbl

    def _make_action_pill_btn(self, text: str, *, primary: bool = False) -> QPushButton:
        t = get_theme_tokens(self.theme)
        btn = QPushButton(text.replace("&", "&&"))
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setFixedHeight(26)
        if primary:
            btn.setStyleSheet(
                f"QPushButton {{ background: {t['accent_dawn']}; color: {t['accent_dawn_text']}; border: none; "
                f"border-radius: 13px; padding: 2px 11px; font-size: 11.5px; font-weight: 600; }} "
                f"QPushButton:hover {{ background: {t['primary_btn_bg']}; color: {t['primary_btn_text']}; }}"
            )
        else:
            btn.setStyleSheet(
                f"QPushButton {{ background: {t['surface_container']}; color: {t['text_secondary']}; "
                f"border: 1px solid {t['outline_variant']}; border-radius: 13px; padding: 2px 10px; "
                f"font-size: 11.5px; font-weight: 600; }} "
                f"QPushButton:hover {{ background: {t['surface_hover']}; color: {t['text_primary']}; border-color: {t['border']}; }}"
            )
        return btn

    def _render_overview(self, snap: Dict[str, Any], query: str = "") -> None:
        _clear_layout_widgets(self.overview_cards_layout, keep_trailing_stretch=True)
        t = get_theme_tokens(self.theme)
        insert_idx = 0

        # 1. Instant Cross-Meeting Search Matches when user searched
        if query and hasattr(self.db, "search_meeting_memory"):
            hits = self.db.search_meeting_memory(query, limit=14, meeting_ids=self._filtered_ids)
            scard, slay = self._make_section_card(f"Search Matches ({len(hits)})")
            if hits:
                for h in hits[:8]:
                    mid = int(h.get("meeting_id") or 0)
                    st = max(0.0, float(h.get("start_time") or 0.0))
                    mtitle = str(h.get("meeting_title") or "Untitled Meeting")
                    spk_raw = str(h.get("speaker") or "").strip()
                    snip = " ".join(str(h.get("text") or "").split())[:210]

                    row_f = QFrame()
                    row_f.setObjectName("overallSearchRow")
                    row_f.setStyleSheet(
                        f"QFrame#overallSearchRow {{ background: {t['surface_container_low']}; border: 1px solid {t['outline_variant']}; border-radius: 11px; }}"
                    )
                    rl = QVBoxLayout(row_f)
                    rl.setContentsMargins(12, 9, 12, 9)
                    rl.setSpacing(4)
                    top_r = QHBoxLayout()
                    btn_jump = self._make_action_pill_btn(f"{mtitle[:32]} · {format_seconds_hms(st)} →", primary=True)
                    btn_jump.clicked.connect(lambda _=False, m_id=mid, sec=st: self.open_meeting_requested.emit(m_id, sec))
                    top_r.addWidget(btn_jump)
                    if is_real_person_name(spk_raw):
                        spk_lbl = QLabel(spk_raw)
                        spk_lbl.setStyleSheet(f"font-size: 11.5px; font-weight: 600; color: {t['text_secondary']}; background: transparent;")
                        top_r.addWidget(spk_lbl)
                    top_r.addStretch(1)
                    rl.addLayout(top_r)

                    lbl_s = QLabel(snip)
                    lbl_s.setWordWrap(True)
                    lbl_s.setStyleSheet(f"font-size: 12.5px; color: {t['text_primary']}; background: transparent;")
                    rl.addWidget(lbl_s)
                    slay.addWidget(row_f)
            else:
                empty_lbl = QLabel(f'No excerpts matched "{query}" in the active scope.')
                empty_lbl.setStyleSheet(f"color: {t['text_muted']}; font-style: italic; background: transparent;")
                slay.addWidget(empty_lbl)
            self.overview_cards_layout.insertWidget(insert_idx, scard)
            insert_idx += 1

        # 2. Workspaces & Contexts (Grouped cleanly into Customer Accounts, 1:1 & People, Internal & General)
        customers_ws, people_ws, internal_ws = self._partition_workspaces(self._customer_workspaces)
        all_grouped_sections = [
            ("CUSTOMER ACCOUNTS", customers_ws),
            ("1:1 & PEOPLE", people_ws),
            ("INTERNAL & GENERAL", internal_ws),
        ]
        total_ws = len(customers_ws) + len(people_ws) + len(internal_ws)
        if total_ws > 0:
            right_w: Optional[QWidget] = None
            if self._active_customer_name:
                clear_btn = self._make_action_pill_btn("Show all contexts")
                clear_btn.clicked.connect(lambda: self.focus_customer(None))
                right_w = clear_btn
                active_ws_obj = next(iter(self._customer_workspaces.values()), None)
                if active_ws_obj is not None and active_ws_obj.kind == "person_1on1":
                    hdr_title = f"Focused 1:1 — {self._active_customer_name}"
                elif active_ws_obj is not None and active_ws_obj.kind != "customer":
                    hdr_title = f"Focused Internal — {self._active_customer_name}"
                else:
                    hdr_title = f"Focused Customer — {self._active_customer_name}"
            else:
                hdr_title = "Workspaces & Contexts"
                sum_parts: List[str] = []
                if customers_ws:
                    sum_parts.append(f"{len(customers_ws)} Customer{'s' if len(customers_ws) != 1 else ''}")
                if people_ws:
                    sum_parts.append(f"{len(people_ws)} 1:1{'s' if len(people_ws) != 1 else ''}")
                if internal_ws:
                    sum_parts.append(f"{len(internal_ws)} Internal")
                if sum_parts:
                    right_w = self._make_pill_label(" · ".join(sum_parts), t["surface_container"], t["text_secondary"])

            c_card, c_lay = self._make_section_card(hdr_title, right_widget=right_w)
            is_dark = self.theme == "dark"
            badge_styles = {
                "customer": ("#1E3A5F", "#8AB4F8") if is_dark else ("#E8F0FE", "#1967D2"),
                "person_1on1": ("#321F47", "#D7AEFB") if is_dark else ("#F3E8FD", "#7627BB"),
                "internal": (t["surface_container"], t["text_secondary"]),
            }

            rendered_cnt = 0
            multi_groups = sum(1 for _, grp in all_grouped_sections if grp) > 1
            for grp_idx, (grp_heading, grp_items) in enumerate(all_grouped_sections):
                if not grp_items:
                    continue
                if multi_groups and not self._active_customer_name:
                    lbl_grp = QLabel(grp_heading)
                    top_m = "6px" if rendered_cnt > 0 else "0px"
                    lbl_grp.setStyleSheet(
                        f"font-size: 10.5px; font-weight: 700; color: {t['text_muted']}; "
                        f"letter-spacing: 0.5px; margin-top: {top_m}; background: transparent;"
                    )
                    c_lay.addWidget(lbl_grp)

                for ws in grp_items:
                    if rendered_cnt >= 16:
                        break
                    rendered_cnt += 1
                    av_bg, av_fg = _account_colors(ws.display_name, self.theme)
                    initials = _account_initials(ws.display_name)
                    m_cnt = len(ws.meeting_ids)
                    last_dt = format_short_human_date(ws.last_meeting_date, include_year=False) or ""
                    if ws.kind == "customer":
                        badge_txt = "Customer"
                        b_bg, b_fg = badge_styles["customer"]
                    elif ws.kind == "person_1on1":
                        badge_txt = "1:1 Call"
                        b_bg, b_fg = badge_styles["person_1on1"]
                    elif ws.key == "general":
                        badge_txt = "General"
                        b_bg, b_fg = badge_styles["internal"]
                    else:
                        badge_txt = "Internal Sync"
                        b_bg, b_fg = badge_styles["internal"]

                    dur_h = format_seconds_hms(ws.total_duration_sec)
                    meta_txt = (
                        f"{m_cnt} call{'s' if m_cnt != 1 else ''}"
                        + (f" · Last {last_dt}" if last_dt else "")
                        + f" · {dur_h}"
                    )

                    row_card = QFrame()
                    row_card.setObjectName("overallCustomerRow")
                    row_card.setStyleSheet(
                        f"QFrame#overallCustomerRow {{ background: {t['surface_container_low']}; "
                        f"border: 1px solid {t['outline_variant']}; border-radius: 12px; }}"
                    )
                    rl = QHBoxLayout(row_card)
                    rl.setContentsMargins(12, 11, 12, 11)
                    rl.setSpacing(12)

                    # Crisp 36x36 rounded avatar badge (never stretches vertically!)
                    av_lbl = QLabel(initials)
                    av_lbl.setFixedSize(36, 36)
                    av_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
                    av_lbl.setStyleSheet(
                        f"background: {av_bg}; color: {av_fg}; border: none; border-radius: 10px; "
                        f"font-size: 13px; font-weight: 700;"
                    )
                    rl.addWidget(av_lbl, 0, Qt.AlignmentFlag.AlignTop)

                    info_col = QVBoxLayout()
                    info_col.setSpacing(4)

                    # Title + Kind Badge + Metric Pills Row
                    top_line = QHBoxLayout()
                    top_line.setSpacing(6)
                    lbl_name = QLabel(ws.display_name)
                    lbl_name.setStyleSheet(f"font-size: 13.5px; font-weight: 600; color: {t['text_primary']}; background: transparent;")
                    top_line.addWidget(lbl_name)
                    top_line.addWidget(self._make_pill_label(badge_txt, b_bg, b_fg))
                    if ws.open_actions_count > 0:
                        top_line.addWidget(
                            self._make_pill_label(f"{ws.open_actions_count} open", t["status_warning_bg"], t["status_warning_text"])
                        )
                    else:
                        top_line.addWidget(
                            self._make_pill_label("All clear", t["status_success_bg"], t["status_success_text"])
                        )
                    if ws.decisions_count > 0:
                        top_line.addWidget(
                            self._make_pill_label(
                                f"{ws.decisions_count} decision{'s' if ws.decisions_count != 1 else ''}",
                                t["surface_container"],
                                t["text_secondary"],
                            )
                        )
                    top_line.addStretch(1)
                    info_col.addLayout(top_line)

                    lbl_meta = QLabel(meta_txt)
                    lbl_meta.setStyleSheet(f"font-size: 11.5px; color: {t['text_muted']}; background: transparent;")
                    info_col.addWidget(lbl_meta)

                    real_people = [p for p in ws.participants if is_real_person_name(p)][:5]
                    if real_people:
                        lbl_ppl = QLabel("People: " + ", ".join(real_people))
                        lbl_ppl.setWordWrap(True)
                        lbl_ppl.setStyleSheet(f"font-size: 11.5px; color: {t['text_secondary']}; background: transparent;")
                        info_col.addWidget(lbl_ppl)

                    # Tactile Google Material 3 Action Buttons Row
                    act_row = QHBoxLayout()
                    act_row.setSpacing(6)
                    act_row.setContentsMargins(0, 3, 0, 0)
                    if self._active_customer_key != ws.key:
                        btn_focus = self._make_action_pill_btn("Filter scope")
                        btn_focus.clicked.connect(lambda _=False, ck=ws.key: self.focus_customer(ck))
                        act_row.addWidget(btn_focus)

                    btn_brief = self._make_action_pill_btn("Prep briefing")
                    btn_brief.clicked.connect(lambda _=False, cn=ws.display_name: self.open_customer_briefing(cn))
                    act_row.addWidget(btn_brief)

                    btn_ask = self._make_action_pill_btn("Ask VOX →", primary=True)
                    btn_ask.setToolTip(f"Ask VOX about {ws.display_name}'s history, promises, and next-call prep")
                    btn_ask.clicked.connect(
                        lambda _=False, ck=ws.key, cn=ws.display_name: (
                            self.focus_customer(ck),
                            self.ask_overall_requested.emit(
                                f"Prepare me for the next {cn} meeting: what did we last discuss, what is still pending, and what decisions or risks remain?"
                            ),
                        )
                    )
                    act_row.addWidget(btn_ask)
                    act_row.addStretch(1)
                    info_col.addLayout(act_row)

                    rl.addLayout(info_col, 1)
                    c_lay.addWidget(row_card)

            self.overview_cards_layout.insertWidget(insert_idx, c_card)
            insert_idx += 1

        # 3. Key People & Discussion Themes Card (ZERO 'Speaker 1 / Speaker 2' noise, wrapping FlowLayout!)
        participants = build_participant_directory(self.db, self._filtered_meetings, self._customer_workspaces)
        real_people_dir = [p for p in participants if is_real_person_name(p.canonical_name)][:12]
        raw_topics = snap.get("recurring_topics") or []
        topics = [
            tp for tp in raw_topics
            if str(tp.get("topic") or "").strip().lower() not in ("empty meeting", "untitled", "untitled meeting", "general discussion")
        ]
        platforms = snap.get("platforms") or []

        if real_people_dir or topics:
            pt_card, pt_lay = self._make_section_card("Key People & Discussion Themes")

            if real_people_dir:
                lbl_p = QLabel("IDENTIFIED PARTICIPANTS")
                lbl_p.setStyleSheet(f"font-size: 10.5px; font-weight: 700; color: {t['text_muted']}; letter-spacing: 0.4px; background: transparent;")
                pt_lay.addWidget(lbl_p)

                p_host = QWidget()
                p_host.setStyleSheet("background: transparent;")
                p_flow = VoxFlowLayout(p_host, margin=0, h_spacing=6, v_spacing=6)
                for p in real_people_dir:
                    cust_tag = f" · {p.customer_names[0]}" if p.customer_names else ""
                    p_btn = QPushButton(f"{p.canonical_name}{cust_tag}".replace("&", "&&"))
                    p_btn.setCursor(Qt.CursorShape.PointingHandCursor)
                    p_btn.setFixedHeight(26)
                    p_btn.setToolTip(f"Ask VOX what {p.canonical_name} discussed or committed to")
                    p_btn.setStyleSheet(
                        f"QPushButton {{ background: {t['surface_container']}; color: {t['text_primary']}; "
                        f"border: 1px solid {t['outline_variant']}; border-radius: 13px; padding: 2px 10px; "
                        f"font-size: 11.5px; font-weight: 500; }} "
                        f"QPushButton:hover {{ background: {t['accent_dawn']}; color: {t['accent_dawn_text']}; border-color: {t['accent']}; }}"
                    )
                    q_person = (
                        f"What did {p.canonical_name} ({p.customer_names[0]}) say, decide, or commit to?"
                        if p.customer_names
                        else f"What did {p.canonical_name} say, decide, or commit to?"
                    )
                    p_btn.clicked.connect(lambda _=False, qq=q_person: self.ask_overall_requested.emit(qq))
                    p_flow.addWidget(p_btn)
                pt_lay.addWidget(p_host)

            if topics:
                lbl_t = QLabel("KEY THEMES")
                lbl_t.setStyleSheet(f"font-size: 10.5px; font-weight: 700; color: {t['text_muted']}; letter-spacing: 0.4px; margin-top: 4px; background: transparent;")
                pt_lay.addWidget(lbl_t)

                t_host = QWidget()
                t_host.setStyleSheet("background: transparent;")
                t_flow = VoxFlowLayout(t_host, margin=0, h_spacing=6, v_spacing=6)
                for tp in topics[:10]:
                    t_txt = str(tp["topic"])[:44]
                    cnt = int(tp.get("count") or 1)
                    disp = f"{t_txt} ({cnt})" if cnt > 1 else t_txt
                    t_btn = self._make_action_pill_btn(disp, primary=True)
                    t_btn.clicked.connect(
                        lambda _=False, tn=t_txt: self.ask_overall_requested.emit(
                            f"Summarize what was discussed and decided about {tn} across these meetings."
                        )
                    )
                    t_flow.addWidget(t_btn)
                pt_lay.addWidget(t_host)

            if platforms:
                p_txt = "  ·  ".join(f"{p['platform']} ({p['count']})" for p in platforms)
                lbl_ch = QLabel(f"Channels: {p_txt}")
                lbl_ch.setStyleSheet(f"font-size: 11.5px; color: {t['text_muted']}; margin-top: 2px; background: transparent;")
                pt_lay.addWidget(lbl_ch)

            self.overview_cards_layout.insertWidget(insert_idx, pt_card)
            insert_idx += 1

        # 4. Meetings in Scope Directory (Native Material 3 Cards)
        m_card, m_lay = self._make_section_card(f"Meetings in Scope ({len(self._filtered_meetings)})")
        if not self._filtered_meetings:
            empty_m = QLabel("No meetings match the current filters.")
            empty_m.setStyleSheet(f"color: {t['text_muted']}; font-style: italic; background: transparent;")
            m_lay.addWidget(empty_m)
        else:
            for m in self._filtered_meetings[:25]:
                mid = int(m["id"])
                title = str(m.get("title") or "Untitled Meeting")
                _, cust_disp, _ = infer_customer_from_meeting(m)
                dt = format_meeting_local_datetime(m.get("created_at") or m.get("started_at"), str(m.get("timezone") or ""))
                dur = format_seconds_hms(float(m.get("duration_sec") or 0.0))
                plat = str(m.get("source_platform") or "Call")
                raw_sum = str(m.get("brief_summary") or m.get("summary") or "").strip()
                clean_lines = [
                    ln.strip()
                    for ln in raw_sum.splitlines()
                    if ln.strip()
                    and not ln.strip().startswith("📋")
                    and not set(ln.strip()).issubset({"=", "-", "_"})
                    and not ln.strip().upper().startswith("1. MEETING DETAILS")
                ]
                raw_sum = " ".join(clean_lines).strip()
                if len(raw_sum) > 200:
                    raw_sum = raw_sum[:200].rsplit(" ", 1)[0].rstrip(" ,;:-") + "…"

                mrow = QFrame()
                mrow.setObjectName("overallMeetingRow")
                mrow.setStyleSheet(
                    f"QFrame#overallMeetingRow {{ background: {t['surface_container_low']}; border: 1px solid {t['outline_variant']}; border-radius: 11px; }}"
                )
                ml = QVBoxLayout(mrow)
                ml.setContentsMargins(12, 9, 12, 10)
                ml.setSpacing(3)

                mtop = QHBoxLayout()
                mtop.setSpacing(6)
                btn_open = QPushButton(title.replace("&", "&&"))
                btn_open.setCursor(Qt.CursorShape.PointingHandCursor)
                btn_open.setStyleSheet(
                    f"QPushButton {{ background: transparent; color: {t['accent']}; border: none; padding: 0px; "
                    f"font-size: 13px; font-weight: 600; text-align: left; }} "
                    f"QPushButton:hover {{ text-decoration: underline; }}"
                )
                btn_open.clicked.connect(lambda _=False, m_id=mid: self.open_meeting_requested.emit(m_id, 0.0))
                mtop.addWidget(btn_open)
                if cust_disp and cust_disp.lower() != title.strip().lower():
                    mtop.addWidget(self._make_pill_label(cust_disp, t["surface_container"], t["text_secondary"]))
                mtop.addStretch(1)
                ml.addLayout(mtop)

                lbl_mdt = QLabel(f"{dt} · {dur} · {plat}")
                lbl_mdt.setStyleSheet(f"font-size: 11.5px; color: {t['text_muted']}; background: transparent;")
                ml.addWidget(lbl_mdt)

                if raw_sum:
                    lbl_msum = QLabel(raw_sum)
                    lbl_msum.setWordWrap(True)
                    lbl_msum.setStyleSheet(f"font-size: 12px; color: {t['text_secondary']}; background: transparent;")
                    ml.addWidget(lbl_msum)

                m_lay.addWidget(mrow)

        self.overview_cards_layout.insertWidget(insert_idx, m_card)

    def _set_action_filter(self, key: str) -> None:
        self._actions_filter = key
        for k, b in self._action_filter_btns.items():
            b.blockSignals(True)
            b.setChecked(k == key)
            b.blockSignals(False)
        self._render_actions()

    def _render_actions(self) -> None:
        _clear_layout_widgets(self.actions_list_layout, keep_trailing_stretch=True)

        if self.db is None or not hasattr(self.db, "list_action_items"):
            return

        status_arg = self._actions_filter if self._actions_filter in ("open", "completed", "blocked") else None
        try:
            raw_rows = self.db.list_action_items(status=status_arg, limit=250, meeting_ids=self._filtered_ids)
        except TypeError:
            raw_rows = self.db.list_action_items(status=status_arg, limit=250)
            if self._filtered_ids is not None and isinstance(raw_rows, (list, tuple)):
                allowed = set(self._filtered_ids)
                raw_rows = [r for r in raw_rows if isinstance(r, dict) and int(r.get("meeting_id") or 0) in allowed]
        rows = [r for r in raw_rows if isinstance(r, dict)] if isinstance(raw_rows, (list, tuple)) else []

        if self._actions_filter == "unassigned":
            rows = [r for r in rows if not str(r.get("owner") or "").strip()]

        self.lbl_actions_count.setText(f"{len(rows)} action item{'s' if len(rows) != 1 else ''}")
        t = get_theme_tokens(self.theme)

        if not rows:
            empty = QLabel("No action items match the selected filter and scope.")
            empty.setStyleSheet(f"color: {t['text_muted']}; font-style: italic; padding: 18px;")
            self.actions_list_layout.insertWidget(0, empty)
            return

        render_cap = max(40, int(getattr(self, "_actions_render_limit", 40) or 40))
        visible_rows = rows[:render_cap]
        for idx, a in enumerate(visible_rows):
            card = QFrame()
            card.setObjectName("overallActionRow")
            card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.MinimumExpanding)
            card.setStyleSheet(
                f"QFrame#overallActionRow {{ background: {t['surface']}; border: 1px solid {t['outline_variant']}; border-radius: 12px; }}"
            )
            rl = QHBoxLayout(card)
            rl.setContentsMargins(14, 10, 12, 10)
            rl.setSpacing(10)

            chk = QCheckBox()
            chk.setChecked(str(a.get("status") or "").lower() == "completed")
            aid = int(a["id"])
            chk.toggled.connect(lambda checked, item_id=aid: self._toggle_action(item_id, checked))
            rl.addWidget(chk, 0, Qt.AlignmentFlag.AlignTop)

            txt_col = QVBoxLayout()
            txt_col.setSpacing(4)
            clean_desc = " ".join(str(a.get("description") or "").split())
            est_lines = max(1, (len(clean_desc) + 78) // 80)
            card.setMinimumHeight(56 + (est_lines - 1) * 18)
            desc = QLabel(clean_desc)
            desc.setWordWrap(True)
            desc.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.MinimumExpanding)
            desc.setMinimumWidth(0)
            desc.setStyleSheet(f"font-size: 13px; font-weight: 600; color: {t['text_primary']}; background: transparent;")
            txt_col.addWidget(desc)

            raw_owner = str(a.get("owner") or "").strip()
            owner_lbl = raw_owner if raw_owner else "Unassigned"
            raw_due = str(a.get("due_date") or "").strip()
            has_real_due = bool(raw_due and raw_due.lower() not in ("—", "-", "none", "pending", "tbd", "n/a"))
            pri = str(a.get("priority") or "").strip().title()
            st = str(a.get("status") or "pending").strip().title()

            meta_bits = [f"Owner: {owner_lbl}"]
            if has_real_due:
                meta_bits.append(f"Due: {raw_due}")
            if pri in ("High", "Medium", "Low"):
                meta_bits.append(f"{pri} priority")
            if st.lower() not in ("pending",):
                meta_bits.append(st)
            meta = QLabel("  ·  ".join(meta_bits))
            meta.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
            meta.setMinimumWidth(0)
            pri_color = t["status_danger_text"] if pri == "High" else t["text_secondary"]
            meta.setStyleSheet(f"font-size: 11.5px; color: {pri_color}; background: transparent;")
            txt_col.addWidget(meta)
            rl.addLayout(txt_col, 1)

            mid = int(a.get("meeting_id") or 0)
            ts = float(a.get("timestamp_sec") or 0.0)
            m_title = str(a.get("meeting_title") or "Untitled Meeting")
            short_title = m_title if len(m_title) <= 26 else m_title[:25].rstrip() + "…"
            btn_src = self._make_action_pill_btn(f"{short_title} · {format_seconds_hms(ts)} →", primary=True)
            btn_src.setToolTip(f"Open {m_title} at {format_seconds_hms(ts)}")
            btn_src.clicked.connect(lambda _=False, m_id=mid, sec=ts: self.open_meeting_requested.emit(m_id, sec))
            rl.addWidget(btn_src, 0, Qt.AlignmentFlag.AlignVCenter)

            self.actions_list_layout.insertWidget(idx, card)

        if len(rows) > len(visible_rows):
            rem = len(rows) - len(visible_rows)
            btn_more = QPushButton(f"Show more actions ({rem} remaining)")
            btn_more.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_more.setStyleSheet(
                f"QPushButton {{ background: {t['secondary_btn_bg']}; color: {t['text_primary']}; border: 1px solid {t['outline_variant']}; "
                f"border-radius: 10px; padding: 7px 14px; font-size: 12px; font-weight: 600; }}"
            )

            def _load_more_actions() -> None:
                self._actions_render_limit += 60
                self._render_actions()

            btn_more.clicked.connect(_load_more_actions)
            self.actions_list_layout.insertWidget(len(visible_rows), btn_more)

    def _toggle_action(self, item_id: int, checked: Optional[bool] = None) -> None:
        if self.db and hasattr(self.db, "toggle_action_item_status"):
            if checked is None:
                self.db.toggle_action_item_status(item_id)
            else:
                self.db.toggle_action_item_status(item_id, new_status=("completed" if checked else "pending"))
            self.refresh_data()

    def _set_decision_filter(self, key: str) -> None:
        self._decisions_filter = key
        for k, b in self._decision_filter_btns.items():
            b.blockSignals(True)
            b.setChecked(k == key)
            b.blockSignals(False)
        self._render_decisions()

    def _render_decisions(self) -> None:
        _clear_layout_widgets(self.decisions_list_layout, keep_trailing_stretch=True)

        if self.db is None or not hasattr(self.db, "list_decisions"):
            return
        st_arg = self._decisions_filter if self._decisions_filter != "all" else None
        try:
            raw_rows = self.db.list_decisions(status=st_arg, limit=250, meeting_ids=self._filtered_ids)
        except TypeError:
            raw_rows = self.db.list_decisions(status=st_arg, limit=250)
            if self._filtered_ids is not None and isinstance(raw_rows, (list, tuple)):
                allowed = set(self._filtered_ids)
                raw_rows = [r for r in raw_rows if isinstance(r, dict) and int(r.get("meeting_id") or 0) in allowed]
        rows = [r for r in raw_rows if isinstance(r, dict)] if isinstance(raw_rows, (list, tuple)) else []

        self.lbl_decisions_count.setText(f"{len(rows)} decision{'s' if len(rows) != 1 else ''}")
        t = get_theme_tokens(self.theme)
        compat_lines: List[str] = []

        if not rows:
            empty = QLabel("No decisions match the active filter and scope.")
            empty.setStyleSheet(f"color: {t['text_muted']}; font-style: italic; padding: 18px;")
            self.decisions_list_layout.insertWidget(0, empty)
            self.decisions_browser.setPlainText("")
            return

        render_cap = max(60, int(getattr(self, "_decisions_render_limit", 60) or 60))
        visible_rows = rows[:render_cap]
        for idx, d in enumerate(visible_rows):
            mid = int(d.get("meeting_id") or 0)
            ts = float(d.get("timestamp_sec") or 0.0)
            mtitle = str(d.get("meeting_title") or "Untitled Meeting")
            dec = str(d.get("decision") or "").strip()
            raw_st_low = str(d.get("status") or "confirmed").strip().lower()
            st_lbl = raw_st_low.title()
            if raw_st_low in ("confirmed", "agreed", "approved", "final"):
                st_bg, st_fg = t["status_success_bg"], t["status_success_text"]
            elif raw_st_low in ("proposed", "exploring", "tentative"):
                st_bg, st_fg = t["accent_dawn"], t["accent_dawn_text"]
            elif raw_st_low in ("unresolved", "pending", "deferred", "open"):
                st_bg, st_fg = t["status_warning_bg"], t["status_warning_text"]
            else:
                st_bg, st_fg = t["chip_bg"], t["chip_text"]
            cat = str(d.get("category") or "General")
            raw_spk = str(d.get("speaker") or "").strip()
            evo = str(d.get("evolution_relationship") or "new").lower()
            is_verified_evo = is_verified_decision_evolution(d)

            compat_lines.append(f"{dec} [{st_lbl}]" + (f" {evo.upper()}" if is_verified_evo else ""))

            card = QFrame()
            card.setObjectName("overallDecisionCard")
            card.setStyleSheet(
                f"QFrame#overallDecisionCard {{ background: {t['surface']}; border: 1px solid {t['outline_variant']}; border-radius: 12px; }}"
            )
            cl = QVBoxLayout(card)
            cl.setContentsMargins(15, 12, 14, 12)
            cl.setSpacing(6)

            lbl_dec = QLabel(dec)
            lbl_dec.setWordWrap(True)
            lbl_dec.setStyleSheet(f"font-size: 13.5px; font-weight: 600; color: {t['text_primary']}; background: transparent;")
            cl.addWidget(lbl_dec)

            meta_row = QHBoxLayout()
            meta_row.setSpacing(7)
            meta_row.addWidget(self._make_pill_label(f"{st_lbl} · {cat}", st_bg, st_fg))
            if is_verified_evo:
                meta_row.addWidget(self._make_pill_label(evo.upper(), t["status_warning_bg"], t["status_warning_text"]))
            if is_real_person_name(raw_spk):
                lbl_sp = QLabel(f"By {raw_spk}")
                lbl_sp.setStyleSheet(f"font-size: 11.5px; font-weight: 600; color: {t['text_secondary']}; background: transparent;")
                meta_row.addWidget(lbl_sp)
            meta_row.addStretch(1)

            short_mt = mtitle if len(mtitle) <= 30 else mtitle[:29].rstrip() + "…"
            btn_src = self._make_action_pill_btn(f"{short_mt} · {format_seconds_hms(ts)} →", primary=True)
            btn_src.setToolTip(f"Open {mtitle} at {format_seconds_hms(ts)}")
            btn_src.clicked.connect(lambda _=False, m_id=mid, sec=ts: self.open_meeting_requested.emit(m_id, sec))
            meta_row.addWidget(btn_src)
            cl.addLayout(meta_row)

            rat = str(d.get("rationale") or "").strip()
            if rat and rat.lower() != dec.lower():
                lbl_rat = QLabel(f"Context: {rat}")
                lbl_rat.setWordWrap(True)
                lbl_rat.setStyleSheet(f"font-size: 12px; color: {t['text_secondary']}; background: transparent;")
                cl.addWidget(lbl_rat)

            ev = str(d.get("evidence_quote") or "").strip()
            if ev:
                quote_box = QFrame()
                quote_box.setObjectName("decisionQuoteBar")
                quote_box.setStyleSheet(
                    f"QFrame#decisionQuoteBar {{ background: transparent; border: none; border-left: 2px solid {t['outline_variant']}; }}"
                )
                ql = QVBoxLayout(quote_box)
                ql.setContentsMargins(9, 1, 2, 1)
                lbl_ev = QLabel(f'"{ev}"')
                lbl_ev.setWordWrap(True)
                lbl_ev.setStyleSheet(f"font-size: 11.5px; font-style: italic; color: {t['text_muted']}; background: transparent;")
                ql.addWidget(lbl_ev)
                cl.addWidget(quote_box)

            self.decisions_list_layout.insertWidget(idx, card)

        if len(rows) > len(visible_rows):
            rem = len(rows) - len(visible_rows)
            btn_more = QPushButton(f"Show more decisions ({rem} remaining)")
            btn_more.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_more.setStyleSheet(
                f"QPushButton {{ background: {t['secondary_btn_bg']}; color: {t['text_primary']}; border: 1px solid {t['outline_variant']}; "
                f"border-radius: 10px; padding: 7px 14px; font-size: 12px; font-weight: 600; }}"
            )

            def _load_more_decisions() -> None:
                self._decisions_render_limit += 60
                self._render_decisions()

            btn_more.clicked.connect(_load_more_decisions)
            self.decisions_list_layout.insertWidget(len(visible_rows), btn_more)

        self.decisions_browser.setPlainText("\n".join(compat_lines))

    def _populate_compare_combos(self, meetings: List[Dict[str, Any]]) -> None:
        if not hasattr(self, "combo_cmp_a"):
            return
        cur_a = self.combo_cmp_a.currentData()
        cur_b = self.combo_cmp_b.currentData()
        self.combo_cmp_a.blockSignals(True)
        self.combo_cmp_b.blockSignals(True)
        self.combo_cmp_a.clear()
        self.combo_cmp_b.clear()
        for m in meetings[:80]:
            raw_dt = str(m.get("started_at") or m.get("created_at") or "")
            dt_str = format_short_human_date(raw_dt, include_year=False) or raw_dt[:10]
            lbl = f"{m.get('title') or 'Untitled Meeting'}" + (f" ({dt_str})" if dt_str else "")
            self.combo_cmp_a.addItem(lbl, int(m["id"]))
            self.combo_cmp_b.addItem(lbl, int(m["id"]))
        for idx, combo, val in ((0, self.combo_cmp_a, cur_a), (1, self.combo_cmp_b, cur_b)):
            i = combo.findData(val)
            if i >= 0:
                combo.setCurrentIndex(i)
            elif combo.count() > idx:
                combo.setCurrentIndex(idx)
        self.combo_cmp_a.blockSignals(False)
        self.combo_cmp_b.blockSignals(False)

    def _run_compare(self) -> None:
        if self.engine is None or not hasattr(self.engine, "compare_meetings"):
            return
        id_a = self.combo_cmp_a.currentData()
        id_b = self.combo_cmp_b.currentData()
        if id_a is None or id_b is None or id_a == id_b:
            self.compare_browser.setHtml(
                f'<div style="color:{get_theme_tokens(self.theme)["text_secondary"]};padding:12px;">Select two distinct meetings above to compare topics, decision evolution, and carry-over commitments.</div>'
            )
            return
        try:
            self._has_compared = True
            res = self.engine.compare_meetings(int(id_a), int(id_b))
            md = str(res.get("comparison_markdown") or res.get("markdown") or res.get("summary") or "Comparison complete.")
            t = get_theme_tokens(self.theme)
            title_a = self.combo_cmp_a.currentText() or "First Meeting"
            title_b = self.combo_cmp_b.currentText() or "Second Meeting"
            md = humanize_meeting_id_references(md, {int(id_a): title_a, int(id_b): title_b})
            lbl_a = html.escape(title_a)
            lbl_b = html.escape(title_b)
            hdr = (
                f'<div style="margin-bottom:10px;padding-bottom:8px;border-bottom:1px solid {t["outline_variant"]};">'
                f'<a href="meeting:{int(id_a)}:0.0" style="color:{t["accent"]};font-weight:600;text-decoration:none;">Open {lbl_a} →</a>'
                f' &nbsp;&nbsp;·&nbsp;&nbsp; '
                f'<a href="meeting:{int(id_b)}:0.0" style="color:{t["accent"]};font-weight:600;text-decoration:none;">Open {lbl_b} →</a>'
                f'</div>'
            )
            self.compare_browser.setHtml(hdr + render_safe_markdown_html(md, theme=self.theme))
        except Exception as exc:
            self.compare_browser.setPlainText(f"Could not compare meetings: {exc}")

    def _run_briefing(self) -> None:
        topic = self.txt_briefing_topic.text().strip()
        if not topic:
            topic = str(self.combo_brief_customer.currentData() or "").strip()
        if not topic:
            return
        try:
            if self.engine is not None and hasattr(self.engine, "generate_pre_meeting_briefing"):
                res = self.engine.generate_pre_meeting_briefing(topic)
            else:
                res = build_customer_continuity_briefing(self.db, topic)
            md = str(res.get("briefing_markdown") or "No historical context found for this customer or topic.")
            self.compare_browser.setHtml(render_safe_markdown_html(md, theme=self.theme))
        except Exception as exc:
            self.compare_browser.setPlainText(f"Could not generate briefing: {exc}")

    def _on_anchor_clicked(self, url: QUrl) -> None:
        raw = url.toString().strip()
        if raw.startswith("meeting:"):
            parts = raw.split(":")
            if len(parts) >= 2:
                try:
                    mid = int(parts[1])
                    sec = float(parts[2]) if len(parts) >= 3 else 0.0
                    self.open_meeting_requested.emit(mid, sec)
                except Exception:
                    pass

    def apply_theme(self, theme_name: str) -> None:
        self.theme = "dark" if (theme_name or "").lower() == "dark" else "light"
        t = get_theme_tokens(self.theme)
        self.header_card.setStyleSheet(
            f"QFrame#overallHeaderCard {{ background: {t['surface']}; border: 1px solid {t['outline_variant']}; border-radius: 14px; }}"
        )
        self.lbl_title.setStyleSheet(f"font-size: 16.5px; font-weight: 600; color: {t['text_primary']};")
        self.lbl_subtitle.setStyleSheet(f"font-size: 11.5px; color: {t['text_secondary']};")
        if hasattr(self, "btn_info"):
            self.btn_info.set_theme(self.theme)
        if hasattr(self, "btn_cmp_info"):
            self.btn_cmp_info.set_theme(self.theme)
        self.lbl_scope_pill.setStyleSheet(
            f"QLabel#overallScopePill {{ background: {t['accent_dawn']}; color: {t['accent_dawn_text']}; "
            f"border: none; min-height: 26px; border-radius: 13px; padding: 2px 12px; font-size: 11.5px; font-weight: 600; }}"
        )
        for cb in (
            self.combo_customer,
            self.combo_date,
            self.combo_folder,
            self.combo_platform,
            self.combo_brief_customer,
            self.combo_cmp_a,
            self.combo_cmp_b,
        ):
            if hasattr(cb, "set_theme"):
                cb.set_theme(self.theme)
        for sf in (self.search_input, self.txt_briefing_topic):
            sf.setStyleSheet(
                f"QLineEdit#voxSearchField {{ background: {t['surface_container']}; color: {t['text_primary']}; "
                f"border: 1px solid {t['outline_variant']}; border-radius: 16px; padding: 4px 12px; font-size: 12px; }} "
                f"QLineEdit#voxSearchField:focus {{ background: {t['surface']}; border: 1.5px solid {t['input_focus_border']}; }}"
            )
        sec_btn = (
            f"QPushButton {{ background: {t['secondary_btn_bg']}; color: {t['text_primary']}; "
            f"border: 1px solid {t['outline_variant']}; border-radius: 16px; padding: 4px 14px; font-size: 11.5px; font-weight: 600; }} "
            f"QPushButton:hover {{ background: {t['surface_hover']}; border-color: {t['border']}; }}"
        )
        pri_btn = (
            f"QPushButton {{ background: {t['primary_btn_bg']}; color: {t['primary_btn_text']}; "
            f"border: none; border-radius: 16px; padding: 4px 16px; font-size: 12px; font-weight: 600; }} "
            f"QPushButton:hover {{ background: {t['primary_btn_hover']}; }}"
        )
        self.btn_reset_filters.setStyleSheet(sec_btn)
        self.btn_run_compare.setStyleSheet(sec_btn)
        self.btn_run_briefing.setStyleSheet(pri_btn)
        self.subnav.set_theme(self.theme)

        for card, val_lbl, cap_lbl in self._kpi_cards.values():
            card.setStyleSheet(
                f"QFrame#overallKpiCard {{ background: {t['surface']}; border: 1px solid {t['outline_variant']}; border-radius: 14px; }} "
                f"QFrame#overallKpiCard[clickable='true']:hover {{ background: {t['surface_hover']}; border-color: {t['accent']}; }}"
            )
            val_lbl.setFont(get_ui_font(20, 600))
            val_lbl.setStyleSheet(f"font-size: 20px; font-weight: 600; color: {t['text_primary']}; background: transparent;")
            cap_lbl.setStyleSheet(f"font-size: 11.5px; font-weight: 500; color: {t['text_secondary']}; background: transparent;")

        for sc in (self.prompt_strip_card, self.compare_controls_card):
            sc.setStyleSheet(
                f"QFrame#overallSectionCard {{ background: {t['surface']}; border: 1px solid {t['outline_variant']}; border-radius: 14px; }}"
            )
        self.compare_output_card.setStyleSheet(
            f"QFrame#overallOutputCard {{ background: {t['surface']}; border: 1px solid {t['outline_variant']}; border-radius: 14px; }}"
        )
        self.compare_browser.setStyleSheet(
            f"QTextBrowser#overallOutputBrowser {{ background: {t['surface']}; color: {t['text_primary']}; border: none; }} "
            f"{get_scrollbar_qss(self.theme)}"
        )

        self.lbl_ask_strip.setStyleSheet(f"font-size: 12px; font-weight: 600; color: {t['text_secondary']};")
        self.lbl_cmp_hdr.setStyleSheet(f"font-size: 12px; font-weight: 600; color: {t['text_primary']};")
        self.lbl_brief_hdr.setStyleSheet(f"font-size: 12px; font-weight: 600; color: {t['text_primary']};")
        chip_css = (
            f"QPushButton {{ background: {t['surface_container']}; color: {t['text_secondary']}; border: 1px solid {t['outline_variant']}; "
            f"min-height: 28px; border-radius: 14px; padding: 2px 13px; font-size: 11.5px; font-weight: 600; }} "
            f"QPushButton:checked {{ background: {t['accent_dawn']}; color: {t['accent_dawn_text']}; border-color: {t['accent']}; font-weight: 600; }} "
            f"QPushButton:hover {{ background: {t['surface_hover']}; color: {t['text_primary']}; }}"
        )
        for b in [*self._prompt_buttons, *self._action_filter_btns.values(), *self._decision_filter_btns.values()]:
            b.setStyleSheet(chip_css)

        self.lbl_actions_count.setStyleSheet(f"font-size: 11.5px; font-weight: 600; color: {t['text_secondary']};")
        self.lbl_decisions_count.setStyleSheet(f"font-size: 11.5px; font-weight: 600; color: {t['text_secondary']};")

        scroll_qss = get_scrollbar_qss(self.theme)
        for sa in (self.overview_scroll, self.actions_scroll, self.decisions_scroll):
            sa.setPalette(get_theme_palette(self.theme))
            sa.setStyleSheet(
                f"QScrollArea {{ background: {t['bg']}; border: none; }} "
                f"QScrollArea > QWidget > QWidget {{ background: {t['bg']}; }} "
                f"{scroll_qss}"
            )
            if sa.viewport() is not None:
                sa.viewport().setStyleSheet(f"background: {t['bg']}; border: none;")
        if hasattr(self, "global_knowledge_tab"):
            self.global_knowledge_tab.apply_theme(self.theme)
        if self.isVisible():
            self.refresh_data()
            if getattr(self, "_has_compared", False):
                self._run_compare()
        else:
            self._needs_refresh = True
            self._dirty_subviews = {0, 1, 2, 3}

    set_theme = apply_theme
