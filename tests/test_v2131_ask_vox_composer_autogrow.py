"""VOX v2.13.1 Ask VOX Composer Soft-Wrap Auto-Grow & Responsive UX Regression Suite."""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

import pytest
from PyQt6.QtCore import QPointF, Qt
from PyQt6.QtGui import QKeyEvent, QMouseEvent
from PyQt6.QtWidgets import QApplication

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from voxlocal.core.config import AppConfig
from voxlocal.engine.meeting_intelligence import MeetingIntelligenceEngine
from voxlocal.storage.database import LocalDatabase
from voxlocal.ui import theme
from voxlocal.ui.ask_vox_panel import VoxAskPanel, VoxChatInputComposer, VoxChatTextEdit
from voxlocal.ui.meeting_studio import VoxSummaryDeliverablesTab


def _ensure_qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _apply_real_app_qss(app: QApplication, mode: str = "light") -> None:
    app.setStyleSheet(theme.get_theme_stylesheet(mode) + "\n" + theme.get_chrome_stylesheet(mode))


def _pump(app: QApplication, ticks: int = 4) -> None:
    for _ in range(ticks):
        app.processEvents()


@pytest.mark.parametrize("mode", ["light", "dark"])
def test_empty_composer_zero_qss_bleed_and_zero_ghost_scrollbar(mode: str) -> None:
    app = _ensure_qapp()
    prev_qss = app.styleSheet()
    _apply_real_app_qss(app, mode)
    panel = VoxAskPanel(mode)
    try:
        panel.resize(330, 680)
        panel.show()
        _pump(app)

        ed = panel.composer.input_edit
        ed.setFocus()
        _pump(app)

        cm = ed.contentsMargins()
        assert (cm.left(), cm.top(), cm.right(), cm.bottom()) == (0, 0, 0, 0)
        assert ed.verticalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        assert ed.verticalScrollBar().maximum() == 0
        assert ed.verticalScrollBar().value() == 0
        assert ed.verticalScrollBar().isVisible() is False
        assert ed.height() == ed._min_height
    finally:
        panel.close()
        app.setStyleSheet(prev_qss)
        _pump(app)


def test_continuous_soft_wrap_typing_without_shift_enter_grows_and_keeps_line_1_visible() -> None:
    app = _ensure_qapp()
    prev_qss = app.styleSheet()
    _apply_real_app_qss(app, "light")
    panel = VoxAskPanel("light")
    try:
        panel.resize(330, 720)
        panel.show()
        _pump(app)

        ed = panel.composer.input_edit
        comp = panel.composer
        ed.setFocus()
        _pump(app)

        h_empty = ed.height()
        comp_empty = comp.height()

        # Type a continuous 4-5 line paragraph WITHOUT any newline or Shift+Enter
        long_prompt = (
            "What were all the key decisions made for Skims and La Ligne during the "
            "account management call and who owns the NetSuite sandbox reconfiguration follow-up?"
        )
        assert "\n" not in long_prompt

        seen_heights = [h_empty]
        for ch in long_prompt:
            ev = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_A, Qt.KeyboardModifier.NoModifier, ch)
            ed.keyPressEvent(ev)
            app.processEvents()
            if ed.height() != seen_heights[-1]:
                seen_heights.append(ed.height())

        _pump(app)

        # Must have grown smoothly across multiple soft-wrapped lines
        assert len(seen_heights) >= 4, f"Expected multi-step auto-grow, got heights={seen_heights}"
        assert ed.height() > h_empty + 45
        assert comp.height() > comp_empty + 40

        # Line 1 MUST stay 100% visible (zero vertical scroll offset and zero scrollbar!)
        assert ed.verticalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        assert ed.verticalScrollBar().value() == 0
        assert ed.verticalScrollBar().maximum() == 0
        assert ed.verticalScrollBar().isVisible() is False

        # Submitting via Enter clears text and immediately collapses back to 1-line height
        submitted: list[str] = []
        panel.query_submitted.connect(submitted.append)
        enter_ev = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier)
        ed.keyPressEvent(enter_ev)
        _pump(app)

        assert submitted == [long_prompt]
        assert ed.toPlainText() == ""
        assert ed.height() == h_empty
        assert comp.height() == comp_empty
        assert ed.verticalScrollBar().value() == 0
    finally:
        panel.close()
        app.setStyleSheet(prev_qss)
        _pump(app)


def test_shift_enter_long_unbroken_token_resize_and_overflow_scroll() -> None:
    app = _ensure_qapp()
    prev_qss = app.styleSheet()
    _apply_real_app_qss(app, "dark")
    panel = VoxAskPanel("dark")
    try:
        panel.resize(330, 720)
        panel.show()
        _pump(app)

        ed = panel.composer.input_edit
        h_1line = ed.height()

        # 1. Long unbroken URL wraps across lines with zero horizontal scrollbar
        url_prompt = "Check https://vox-voice-assistant.vercel.app/meetings/strata-wfx-implementation-planning-2026-q4-notes"
        ed.setPlainText(url_prompt)
        _pump(app)
        assert ed.height() > h_1line + 14
        assert ed.horizontalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        assert ed.verticalScrollBar().value() == 0

        # 2. Responsive resize narrower -> taller, wider -> shorter
        ed.setPlainText(
            "Summarize all action items, risks, customer follow-ups, and timeline changes agreed during this meeting."
        )
        panel.resize(460, 720)
        _pump(app)
        h_wide = ed.height()

        panel.resize(260, 720)
        _pump(app)
        h_narrow = ed.height()
        assert h_narrow > h_wide, f"Narrowing panel must grow wrapped height ({h_narrow} <= {h_wide})"

        panel.resize(460, 720)
        _pump(app)
        assert ed.height() == h_wide
        assert ed.verticalScrollBar().value() == 0

        # 3. Overflow > 7 lines caps cleanly at _max_height and activates vertical scrolling
        ed.setPlainText(" ".join(["Compare every customer deliverable and deadline across all recent meetings."] * 10))
        _pump(app)
        assert ed.height() == ed._max_height
        assert ed.verticalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAsNeeded
        assert ed.verticalScrollBar().maximum() > 0

        # 4. Clear collapses cleanly back to 1-line min height with zero scrollbar
        ed.clear()
        _pump(app)
        assert ed.height() == h_1line
        assert ed.verticalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        assert ed.verticalScrollBar().value() == 0

        # 5. Clicking composer left padding focuses input_edit cleanly
        panel.btn_new_chat.setFocus()
        _pump(app)
        click_ev = QMouseEvent(
            QMouseEvent.Type.MouseButtonPress,
            QPointF(6.0, 14.0),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        panel.composer.mousePressEvent(click_ev)
        _pump(app)
        assert ed.hasFocus() is True
    finally:
        panel.close()
        app.setStyleSheet(prev_qss)
        _pump(app)


def test_collapsed_summary_tab_ask_vox_bar_autogrows_on_soft_wrap() -> None:
    app = _ensure_qapp()
    prev_qss = app.styleSheet()
    _apply_real_app_qss(app, "light")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        db = LocalDatabase(Path(td) / "studio_ask.db")
        engine = MeetingIntelligenceEngine(db=db, llm_engine=None)
        tab = VoxSummaryDeliverablesTab(db=db, engine=engine, theme="light")
        try:
            tab.resize(420, 640)
            tab.show()
            _pump(app)

            assert isinstance(tab.txt_ask_input, VoxChatTextEdit)
            h_empty = tab.txt_ask_input.height()

            long_q = (
                "What were all the customer deliverables, timeline changes, and blockers "
                "discussed for Strata and Everlane during this meeting?"
            )
            tab.txt_ask_input.setText(long_q)
            _pump(app)

            assert tab.txt_ask_input.text() == long_q
            assert tab.txt_ask_input.height() > h_empty + 14
            assert tab.txt_ask_input.verticalScrollBar().value() == 0

            submitted: list[str] = []
            tab.ask_vox_submitted.connect(submitted.append)
            tab._on_ask_submitted()
            _pump(app)

            assert submitted == [long_q]
            assert tab.txt_ask_input.text() == ""
            assert tab.txt_ask_input.height() == h_empty
        finally:
            tab.close()
            app.setStyleSheet(prev_qss)
            _pump(app)
            db.close()
