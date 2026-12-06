"""
Regression tests for VOX v2.13.0:
1. 2026-2027 Google Material-inspired VOX brand logo suite (SVG, multi-DPI PNGs, multi-size ICO,
   state-adaptive tray icons, and synced docs/assets web files).
2. Redesigned Material 3 sidebar header: 30x30 crisp logo mark, modern bold wordmark,
   compact 30x30 circular ThemeToggleCapsule (preserving `.text()` compat), structured
   tonal Search pill with elevated `Ctrl K` keycap badge, and rounded 15px nav pills.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from PIL import Image
from PyQt6.QtWidgets import QApplication

from voxlocal.core.config import AppConfig
from voxlocal.storage.database import LocalDatabase
from voxlocal.ui.animations import ThemeToggleCapsule
from voxlocal.ui.main_window import MainWindow
from voxlocal.ui.theme import create_app_icon, create_app_pixmap

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def qapp():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def test_new_2027_logo_asset_suite_and_web_sync(qapp):
    svg_app = (ROOT / "assets" / "vox_logo.svg").read_text(encoding="utf-8")
    svg_web = (ROOT / "docs" / "assets" / "vox_logo.svg").read_text(encoding="utf-8")
    assert svg_app == svg_web, "Desktop and website SVG brand logos must stay byte-identical!"
    assert "#1A73E8" in svg_app and "#5B5CE6" in svg_app
    assert "#0B0F19" not in svg_app, "Old dark-box SVG palette must be fully replaced!"

    # Verify all standard PNG dimensions
    for sz in (16, 32, 48, 64, 128, 256, 512):
        p = ROOT / "assets" / f"vox_logo_{sz}.png"
        assert p.is_file()
        with Image.open(p) as im:
            assert im.size == (sz, sz)
            # Sample center-top luminous blue pixel (never old pitch-black #0B0F19)
            r, g, b, a = im.convert("RGBA").getpixel((sz // 2, max(1, sz // 6)))
            assert a > 200 and b > 150, f"Logo {sz}px should have luminous blue squircle, got RGBA={(r,g,b,a)}"

    # Verify brandmark header + state icons + synced docs PNG
    assert (ROOT / "assets" / "vox_brandmark_header.png").is_file()
    for st in ("listening", "processing", "recording"):
        assert (ROOT / "assets" / f"vox_icon_{st}_128.png").is_file()
    assert (ROOT / "assets" / "vox_logo_128.png").read_bytes() == (ROOT / "docs" / "assets" / "vox_logo_128.png").read_bytes()

    # Verify multi-resolution favicon.ico in both assets/ and docs/assets/
    ico_app = ROOT / "assets" / "favicon.ico"
    ico_web = ROOT / "docs" / "assets" / "favicon.ico"
    assert ico_app.read_bytes() == ico_web.read_bytes()
    with Image.open(ico_app) as ico_im:
        sizes = set(ico_im.info.get("sizes") or ())
        assert (16, 16) in sizes and (32, 32) in sizes and (256, 256) in sizes

    # Verify runtime create_app_pixmap / create_app_icon across all states
    for st in ("idle", "listening", "processing", "recording", "both"):
        px = create_app_pixmap(state=st, size=64)
        assert not px.isNull() and px.width() == 64 and px.height() == 64
        icon = create_app_icon(state=st, size=64)
        assert len(icon.availableSizes()) >= 5


def test_compact_theme_toggle_and_redesigned_sidebar_header(qapp):
    # Compact icon-only toggle preserves `.text()` contract & crisp icon
    cap = ThemeToggleCapsule(current_theme="light", compact=True)
    assert cap.width() == 30 and cap.height() == 30
    assert cap.text() == "Light"
    assert not cap.icon().isNull()
    cap.set_theme("dark")
    assert cap.text() == "Dark"
    assert not cap.icon().isNull()
    cap.close()

    # Default non-compact capsule still renders text label cleanly
    full_cap = ThemeToggleCapsule(current_theme="light", compact=False)
    assert "Light" in full_cap.text()
    full_cap.close()

    class _Sig:
        def connect(self, *_a, **_kw): pass
        def disconnect(self, *_a, **_kw): pass

    with tempfile.TemporaryDirectory() as td:
        db = LocalDatabase(Path(td) / "sb.db")
        try:
            ctrl = MagicMock()
            ctrl.config = AppConfig(theme="light", show_floating_icon=False)
            ctrl.db = db
            for s in (
                "dictation_state_changed", "dictation_completed", "history_updated", "usage_updated",
                "auth_state_changed", "login_completed_signal", "toast_requested", "update_check_completed",
                "model_status_changed", "calendar_upcoming_changed", "calendar_accounts_changed",
                "calendar_status_changed", "timezone_changed", "meeting_state_changed",
                "meeting_lifecycle_changed", "meeting_saved_and_transcribed", "meeting_tick",
                "theme_changed", "flow_bar_edge_changed",
            ):
                setattr(ctrl, s, _Sig())
            ctrl.get_account_status.return_value = {"signed_in": True, "is_pro": True, "email": "a@b.com", "name": "Milind"}
            ctrl.get_calendar_status.return_value = {"connected": False, "ics_connected": False, "event_count": 0}
            ctrl.get_upcoming_meetings.return_value = []
            ctrl.list_speaker_voiceprints.return_value = []
            ctrl.get_meeting_models_status.return_value = {}

            win = MainWindow(ctrl)
            assert win.lbl_logo_mark.width() == 30 and win.lbl_logo_mark.height() == 30
            assert win.lbl_brand.text() == "VOX"
            assert win.theme_toggle._compact is True
            assert win.lbl_search_text.text() == "Search VOX..."
            assert win.lbl_search_kbd.text() == "Ctrl K"
            assert win.lbl_search_icon.pixmap() is not None and not win.lbl_search_icon.pixmap().isNull()
            assert "border-radius: 15px;" in win.sidebar.styleSheet()
            win.apply_theme("dark")
            assert win.theme_toggle.text() == "Dark"
            win.close()
        finally:
            db.close()
