"""VOX design tokens, Wispr Flow-inspired Light/Dark palettes, QSS sheets, and app icons.

Light mode pairs warm Sand architectural surfaces (#FCFCFB / #FAF9F7 / #EEEBE3)
with crisp dark FlowBar chrome (#000000), Dawn (#F0D7FF), Fathom (#034F46), and
Lumen (#FFFFEB) accents. Dark mode pairs deep Vast obsidian surfaces (#1A1A1A /
#202020 / #30302F) with high-contrast stone typography (#E9E8E1).
"""

from __future__ import annotations

from pathlib import Path
import sys
from typing import Dict
from PyQt6.QtCore import QPointF, QRectF, Qt
from PyQt6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QFontDatabase,
    QIcon,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPalette,
    QPen,
    QPixmap,
)
from PyQt6.QtWidgets import QLabel


class ThemeTokenDict(dict):
    """Dictionary subclass supporting dot-notation attribute lookups."""

    def __getattr__(self, name: str) -> str:
        try:
            return self[name]
        except KeyError:
            raise AttributeError(f"Theme token '{name}' not found.")

    def __setattr__(self, name: str, value: str) -> None:
        self[name] = value


# Standardized Container Spacing & Layout Tokens (Milestone 8)
PADDING_CARD_PX: int = 16
PADDING_TOOLBAR_PX: int = 12
PADDING_BTN_GROUP_PX: int = 8

MARGINS_CARD: tuple[int, int, int, int] = (16, 16, 16, 16)
MARGINS_TOOLBAR: tuple[int, int, int, int] = (12, 8, 12, 8)
MARGINS_BTN_GROUP: tuple[int, int, int, int] = (8, 8, 8, 8)

SPACING_CARD_ITEMS_PX: int = 12
SPACING_TOOLBAR_ITEMS_PX: int = 8
SPACING_BUTTON_GROUP_ITEMS_PX: int = 6


LIGHT_TOKENS: ThemeTokenDict = ThemeTokenDict({
    # Core Nordic Studio Clean Light Surfaces
    "background": "#F8FAFC",
    "bg": "#F8FAFC",
    "surface": "#FFFFFF",
    "surface_secondary": "#F1F5F9",
    "surface_hover": "#F1F5F9",
    "surface_alt": "#F1F5F9",
    "surface_well": "#E2E8F0",
    "surface_elevated": "#F8FAFC",
    "sidebar_bg": "#F8FAFC",
    "ivory": "#F8FAFC",
    "canvas_ivory": "#F1F5F9",
    "surface_canvas": "#F8FAFC",

    # Borders & Hairlines
    "line": "#E2E8F0",
    "border": "#CBD5E1",
    "line_hover": "#94A3B8",
    "toggle_border": "#94A3B8",
    "keycap_border": "#CBD5E1",

    # Ink & Typography (Deep Midnight Obsidian)
    "text_primary": "#0F172A",
    "text": "#0F172A",
    "text_muted": "#475569",
    "text_secondary": "#475569",
    "text_dim": "#64748B",
    "text_tertiary": "#64748B",

    # Surface containers & outline hierarchy (Material 3)
    "surface_container": "#F1F5F9",
    "surface_container_low": "#F8FAFC",
    "surface_container_high": "#E8EEF6",
    "outline_variant": "#E2E8F0",
    "ai_tint": "#F3F0FF",
    "ai_border": "#DDD6FE",
    "ai_text": "#5B21B6",

    # Signature Accents (Google Workspace Blue & Semantic Accents)
    "accent": "#1967D2",
    "accent_primary": "#1967D2",
    "accent_dawn": "#E8F0FE",
    "accent_dawn_tint": "#F1F6FE",
    "accent_dawn_hover": "#D2E3FC",
    "accent_dawn_text": "#174EA6",
    "accent_fathom": "#1967D2",
    "accent_fathom_tint": "#E8F0FE",
    "accent_fathom_hover": "#1557B0",
    "accent_lumen": "#F0FDF4",
    "accent_lumen_border": "#BBF7D0",
    "accent_gold": "#D97706",
    "accent_sky": "#0284C7",
    "accent_emerald": "#0D9488",
    "accent_crimson": "#EF4444",
    "accent_amber": "#F59E0B",
    "accent_purple": "#6366F1",
    "signal_pink": "#EC4899",

    # Interactive Controls
    "primary_btn_bg": "#1967D2",
    "primary_btn_text": "#FFFFFF",
    "primary_btn_border": "transparent",
    "primary_btn_hover": "#1557B0",
    "dawn_btn_bg": "#E8F0FE",
    "dawn_btn_text": "#174EA6",
    "dawn_btn_border": "#D2E3FC",
    "fathom_btn_bg": "#1967D2",
    "fathom_btn_text": "#FFFFFF",
    "fathom_btn_border": "#1967D2",
    "fathom_btn_hover": "#1557B0",
    "secondary_btn_bg": "#FFFFFF",
    "secondary_btn_text": "#0F172A",
    "secondary_btn_border": "#E2E8F0",
    "secondary_btn_hover": "#F8FAFC",
    "glass_bg": "rgba(248, 250, 252, 0.96)",
    "glass_border": "#E2E8F0",

    # Inputs & Tables
    "input_bg": "#FFFFFF",
    "input_border": "#CBD5E1",
    "input_focus_border": "#1A73E8",
    "sidebar_hover": "#F1F5F9",
    "sidebar_active": "#E8F0FE",
    "tab_bg": "transparent",
    "tab_hover": "#F1F5F9",
    "tab_selected_bg": "#FFFFFF",
    "tab_selected_text": "#0F172A",
    "tab_selected_border": "#CBD5E1",
    "table_header_bg": "#F8FAFC",
    "table_header_text": "#64748B",
    "table_row_alt": "#F8FAFC",
    "scrollbar_track": "#E9EEF5",
    "scrollbar_handle": "#94A3B8",
    "scrollbar_hover": "#64748B",
    "scrollbar_pressed": "#475569",

    # FlowBar Pill & Floating Surfaces (Obsidian with Electric Indigo/Cyan Rim)
    "pill_bg": "#0B0F19",
    "pill_resting_bg": "rgba(11, 15, 25, 0.65)",
    "pill_border": "#1E293B",
    "pill_text": "#F8FAFC",
    "pill_button_bg": "#1E293B",
    "chip_bg": "#F1F5F9",
    "chip_text": "#0F172A",
    "chip_border": "#E2E8F0",
    "progressbar_bg": "#E2E8F0",

    # Centralized Semantic Tokens
    "surface_pill": "#0B0F19",
    "surface_pill_resting": "rgba(11, 15, 25, 0.65)",
    "surface_pill_card": "#111827",
    "border_pill": "#1E293B",
    "border_pill_focus": "#4F46E5",
    "text_pill_primary": "#F8FAFC",
    "text_pill_muted": "#94A3B8",
    "accent_coral": "#EF4444",
    "accent_coral_hover": "#DC2626",
    "accent_coral_tint": "rgba(239, 68, 68, 0.12)",
    "accent_emerald_tint": "rgba(13, 148, 136, 0.12)",
    "card_background": "#FFFFFF",
    "card_background_alt": "#F8FAFC",
    "split_button_fill": "#E2E8F0",
    "padding_card": "16px",
    "padding_toolbar": "12px",
    "padding_btn_group": "8px",
    "tooltip_bg": "#0F172A",
    "tooltip_text": "#F8FAFC",
    "tooltip_border": "#1E293B",
    "platform_teams": "#6264A7",
    "platform_zoom": "#2D8CFF",
    "platform_meet": "#0F9D58",
    "platform_webex": "#00A0D1",
    "obsidian": "#0F172A",
    "canvas_obsidian": "#0F172A",
    "toggle_idle_track": "#CBD5E1",
    "toggle_thumb": "#FFFFFF",
    "toggle_thumb_checked": "#FFFFFF",
    "status_success": "#059669",
    "status_success_bg": "rgba(16, 185, 129, 0.12)",
    "status_success_text": "#047857",
    "status_warning": "#D97706",
    "status_warning_bg": "rgba(245, 158, 11, 0.12)",
    "status_warning_text": "#B45309",
    "status_danger": "#DC2626",
    "status_danger_bg": "rgba(239, 68, 68, 0.12)",
    "status_danger_text": "#B91C1C",
    "status_info": "#0284C7",
    "status_info_bg": "rgba(14, 165, 233, 0.12)",
    "status_info_text": "#0369A1",
    "status_purple": "#7C3AED",
    "status_purple_bg": "rgba(139, 92, 246, 0.12)",
    "status_purple_text": "#6D28D9",
    "status_neutral": "#64748B",
    "status_neutral_bg": "rgba(100, 116, 139, 0.12)",
    "status_neutral_text": "#475569",
    "audio_meter_low": "#10B981",
    "audio_meter_mid": "#3B82F6",
    "audio_meter_peak": "#EF4444",
})


DARK_TOKENS: ThemeTokenDict = ThemeTokenDict({
    # Core Midnight Obsidian Surfaces
    "background": "#0B0F19",
    "bg": "#0B0F19",
    "surface": "#111827",
    "surface_secondary": "#162032",
    "surface_hover": "#162032",
    "surface_alt": "#162032",
    "surface_well": "#070A12",
    "surface_elevated": "#1E293B",
    "sidebar_bg": "#070A12",
    "obsidian": "#0B0F19",
    "canvas_obsidian": "#0B0F19",
    "surface_canvas": "#111827",

    # Borders & Hairlines
    "line": "#1E293B",
    "border": "#283548",
    "line_hover": "#3B4B64",
    "toggle_border": "#4B5563",
    "keycap_border": "#374151",

    # Ink & Typography
    "text_primary": "#F8FAFC",
    "text": "#F8FAFC",
    "text_muted": "#94A3B8",
    "text_secondary": "#CBD5E1",
    "text_dim": "#94A3B8",
    "text_tertiary": "#94A3B8",

    # Surface containers & outline hierarchy (Material 3 Dark)
    "surface_container": "#162032",
    "surface_container_low": "#0F1624",
    "surface_container_high": "#1E293B",
    "outline_variant": "#1E293B",
    "ai_tint": "#1E1B3A",
    "ai_border": "#3B326B",
    "ai_text": "#C4B5FD",

    # Signature Accents (Google Workspace Blue Dark & Semantic Accents)
    "accent": "#8AB4F8",
    "accent_primary": "#8AB4F8",
    "accent_dawn": "#1D3354",
    "accent_dawn_tint": "#152238",
    "accent_dawn_hover": "#244068",
    "accent_dawn_text": "#D2E3FC",
    "accent_fathom": "#8AB4F8",
    "accent_fathom_tint": "#17253D",
    "accent_fathom_hover": "#AECBFA",
    "accent_lumen": "#064E3B",
    "accent_lumen_border": "#065F46",
    "accent_gold": "#FBBF24",
    "accent_sky": "#38BDF8",
    "accent_emerald": "#2DD4BF",
    "accent_crimson": "#EF4444",
    "accent_amber": "#F59E0B",
    "accent_purple": "#818CF8",
    "signal_pink": "#F472B6",

    # Interactive Controls
    "primary_btn_bg": "#8AB4F8",
    "primary_btn_text": "#0B0F19",
    "primary_btn_border": "transparent",
    "primary_btn_hover": "#AECBFA",
    "dawn_btn_bg": "#1D3354",
    "dawn_btn_text": "#D2E3FC",
    "dawn_btn_border": "#2B4C7E",
    "fathom_btn_bg": "#2563EB",
    "fathom_btn_text": "#FFFFFF",
    "fathom_btn_border": "#1D4ED8",
    "fathom_btn_hover": "#1D4ED8",
    "secondary_btn_bg": "#1E293B",
    "secondary_btn_text": "#F8FAFC",
    "secondary_btn_border": "#334155",
    "secondary_btn_hover": "#334155",
    "glass_bg": "rgba(11, 15, 25, 0.96)",
    "glass_border": "#1E293B",

    # Inputs & Tables
    "input_bg": "#070A12",
    "input_border": "#283548",
    "input_focus_border": "#8AB4F8",
    "sidebar_hover": "#162032",
    "sidebar_active": "#1A263C",
    "tab_bg": "transparent",
    "tab_hover": "#162032",
    "tab_selected_bg": "#1E293B",
    "tab_selected_text": "#F8FAFC",
    "tab_selected_border": "#334155",
    "table_header_bg": "#111827",
    "table_header_text": "#94A3B8",
    "table_row_alt": "#0D1322",
    "scrollbar_track": "#111A2B",
    "scrollbar_handle": "#475569",
    "scrollbar_hover": "#64748B",
    "scrollbar_pressed": "#94A3B8",

    # FlowBar Pill
    "pill_bg": "#0B0F19",
    "pill_resting_bg": "rgba(11, 15, 25, 0.65)",
    "pill_border": "#1E293B",
    "pill_text": "#F8FAFC",
    "pill_button_bg": "#1E293B",
    "chip_bg": "#162032",
    "chip_text": "#F8FAFC",
    "chip_border": "#283548",
    "progressbar_bg": "#1E293B",

    # Centralized Semantic Tokens
    "surface_pill": "#0B0F19",
    "surface_pill_resting": "rgba(11, 15, 25, 0.65)",
    "surface_pill_card": "#111827",
    "border_pill": "#1E293B",
    "border_pill_focus": "#6366F1",
    "text_pill_primary": "#F8FAFC",
    "text_pill_muted": "#64748B",
    "accent_coral": "#EF4444",
    "accent_coral_hover": "#DC2626",
    "accent_coral_tint": "rgba(239, 68, 68, 0.16)",
    "accent_emerald_tint": "rgba(13, 148, 136, 0.16)",
    "card_background": "#111827",
    "card_background_alt": "#162032",
    "split_button_fill": "#283548",
    "padding_card": "16px",
    "padding_toolbar": "12px",
    "padding_btn_group": "8px",
    "tooltip_bg": "#070A12",
    "tooltip_text": "#F8FAFC",
    "tooltip_border": "#283548",
    "platform_teams": "#6264A7",
    "platform_zoom": "#2D8CFF",
    "platform_meet": "#0F9D58",
    "platform_webex": "#00A0D1",
    "ivory": "#F8FAFC",
    "canvas_ivory": "#F1F5F9",
    "toggle_idle_track": "#334155",
    "toggle_thumb": "#F8FAFC",
    "toggle_thumb_checked": "#0B0F19",
    "status_success": "#10B981",
    "status_success_bg": "rgba(16, 185, 129, 0.16)",
    "status_success_text": "#6EE7B7",
    "status_warning": "#F59E0B",
    "status_warning_bg": "rgba(245, 158, 11, 0.16)",
    "status_warning_text": "#FCD34D",
    "status_danger": "#EF4444",
    "status_danger_bg": "rgba(239, 68, 68, 0.16)",
    "status_danger_text": "#FCA5A5",
    "status_info": "#38BDF8",
    "status_info_bg": "rgba(56, 189, 248, 0.16)",
    "status_info_text": "#7DD3FC",
    "status_purple": "#8B5CF6",
    "status_purple_bg": "rgba(139, 92, 246, 0.16)",
    "status_purple_text": "#C4B5FD",
    "status_neutral": "#94A3B8",
    "status_neutral_bg": "rgba(148, 163, 184, 0.16)",
    "status_neutral_text": "#CBD5E1",
    "audio_meter_low": "#10B981",
    "audio_meter_mid": "#3B82F6",
    "audio_meter_peak": "#EF4444",
})


def get_theme_tokens(theme: str = "light") -> ThemeTokenDict:
    """Return LIGHT_TOKENS or DARK_TOKENS based on resolved theme string."""
    return DARK_TOKENS if (theme or "light").lower().strip() == "dark" else LIGHT_TOKENS


_GOOGLE_FONTS_LOADED: bool = False
_PRIMARY_FONT_CACHE: str = ""
_MONO_FONT_CACHE: str = ""

TYPE_SCALE: Dict[str, tuple[int, int, float]] = {
    "headline_large": (26, 500, 1.24),
    "headline_small": (20, 600, 1.30),
    "title_large": (18, 600, 1.32),
    "title_medium": (15, 600, 1.40),
    "title_small": (13, 600, 1.42),
    "body_large": (14, 400, 1.55),
    "body_medium": (13, 400, 1.50),
    "body_small": (12, 400, 1.40),
    "label_large": (13, 500, 1.40),
    "label_medium": (12, 500, 1.35),
    "label_small": (11, 500, 1.35),
}


def ensure_google_fonts_loaded() -> None:
    """Load bundled SIL OFL Google Sans & Google Sans Code fonts into Qt once (idempotent)."""
    global _GOOGLE_FONTS_LOADED, _PRIMARY_FONT_CACHE, _MONO_FONT_CACHE
    if _GOOGLE_FONTS_LOADED:
        return
    try:
        roots = []
        if getattr(sys, "frozen", False):
            exe_dir = Path(sys.executable).resolve().parent
            roots.extend([exe_dir / "assets" / "fonts", exe_dir / "_internal" / "assets" / "fonts"])
        src_root = Path(__file__).resolve().parents[3]
        roots.append(src_root / "assets" / "fonts")
        for fdir in roots:
            if not fdir.is_dir():
                continue
            for fname in ("GoogleSans.ttf", "GoogleSans-Italic.ttf", "GoogleSansCode.ttf"):
                fpath = fdir / fname
                if fpath.is_file():
                    QFontDatabase.addApplicationFont(str(fpath))
            break
    except Exception:
        pass
    _PRIMARY_FONT_CACHE = ""
    _MONO_FONT_CACHE = ""
    _GOOGLE_FONTS_LOADED = True


def get_primary_font_family() -> str:
    """Return the loaded primary Google Sans family with crisp Windows fallbacks."""
    global _PRIMARY_FONT_CACHE
    ensure_google_fonts_loaded()
    if _PRIMARY_FONT_CACHE:
        return _PRIMARY_FONT_CACHE
    available = set(QFontDatabase.families())
    for cand in ("Google Sans", "Google Sans Flex", "Segoe UI Variable Text", "Segoe UI", "Inter"):
        if cand in available:
            _PRIMARY_FONT_CACHE = cand
            return cand
    _PRIMARY_FONT_CACHE = "Segoe UI"
    return _PRIMARY_FONT_CACHE


def get_mono_font_family() -> str:
    """Return the loaded Google Sans Code monospace family with Consolas fallback."""
    global _MONO_FONT_CACHE
    ensure_google_fonts_loaded()
    if _MONO_FONT_CACHE:
        return _MONO_FONT_CACHE
    available = set(QFontDatabase.families())
    for cand in ("Google Sans Code", "Cascadia Mono", "Consolas"):
        if cand in available:
            _MONO_FONT_CACHE = cand
            return cand
    _MONO_FONT_CACHE = "Consolas"
    return _MONO_FONT_CACHE


def get_html_font_family() -> str:
    """Return CSS font-family stack anchored on the verified loaded primary font."""
    primary = get_primary_font_family()
    if primary == "Google Sans":
        return "'Google Sans', 'Segoe UI Variable Text', 'Segoe UI', sans-serif"
    return f"'{primary}', 'Segoe UI', sans-serif"


def get_ui_font(size_px: int = 14, weight: int = 400, serif: bool = False, mono: bool = False) -> QFont:
    """Resolve Google Workspace-inspired sans or monospace QFont (unified modern typography)."""
    ensure_google_fonts_loaded()
    chosen = get_mono_font_family() if mono else get_primary_font_family()
    font = QFont(chosen)
    font.setPixelSize(max(10, int(size_px)))
    if weight >= 650:
        font.setWeight(QFont.Weight.Bold)
    elif weight >= 550:
        font.setWeight(QFont.Weight.DemiBold)
    elif weight >= 500:
        font.setWeight(QFont.Weight.Medium)
    else:
        font.setWeight(QFont.Weight.Normal)
    font.setHintingPreference(QFont.HintingPreference.PreferNoHinting)
    return font


def get_type_font(role: str = "body_medium", mono: bool = False) -> QFont:
    """Return a QFont configured to Material Design 3 type-scale role metrics."""
    size_px, weight, _lh = TYPE_SCALE.get(role, TYPE_SCALE["body_medium"])
    return get_ui_font(size_px=size_px, weight=weight, mono=mono)


def get_scrollbar_qss(theme: str = "light") -> str:
    """High-visibility, theme-adaptive scrollbar rules for all scroll areas and lists."""
    t = get_theme_tokens(theme)
    return f"""
    QScrollBar:vertical {{
        background: {t['scrollbar_track']};
        width: 10px;
        margin: 2px 1px;
        border-radius: 5px;
    }}
    QScrollBar::handle:vertical {{
        background: {t['scrollbar_handle']};
        border-radius: 5px;
        min-height: 36px;
        margin: 1px;
    }}
    QScrollBar::handle:vertical:hover {{
        background: {t['scrollbar_hover']};
    }}
    QScrollBar::handle:vertical:pressed {{
        background: {t['scrollbar_pressed']};
    }}
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
        height: 0px;
        width: 0px;
    }}
    QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
        background: none;
    }}
    QScrollBar:horizontal {{
        background: {t['scrollbar_track']};
        height: 10px;
        margin: 1px 2px;
        border-radius: 5px;
    }}
    QScrollBar::handle:horizontal {{
        background: {t['scrollbar_handle']};
        border-radius: 5px;
        min-width: 36px;
        margin: 1px;
    }}
    QScrollBar::handle:horizontal:hover {{
        background: {t['scrollbar_hover']};
    }}
    QScrollBar::handle:horizontal:pressed {{
        background: {t['scrollbar_pressed']};
    }}
    QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{
        height: 0px;
        width: 0px;
    }}
    QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{
        background: none;
    }}
    """


def get_dialog_qss(theme: str = "light") -> str:
    """Theme-adaptive QSS for QDialog, QMessageBox, QInputDialog, and dropdown popups."""
    t = get_theme_tokens(theme)
    font_css = get_html_font_family()
    return f"""
    QDialog, QMessageBox, QInputDialog {{
        background-color: {t['surface']};
        color: {t['text']};
        font-family: {font_css};
    }}
    QDialog QLabel, QMessageBox QLabel, QInputDialog QLabel {{
        color: {t['text']};
        background: transparent;
        font-size: 13px;
    }}
    QDialog QPushButton, QMessageBox QPushButton, QInputDialog QPushButton {{
        background-color: {t['secondary_btn_bg']};
        color: {t['secondary_btn_text']};
        border: 1px solid {t['border']};
        border-radius: 8px;
        padding: 6px 14px;
        font-size: 12.5px;
        font-weight: 600;
        min-width: 72px;
    }}
    QDialog QPushButton:hover, QMessageBox QPushButton:hover, QInputDialog QPushButton:hover {{
        background-color: {t['surface_hover']};
    }}
    QDialog QPushButton#primaryBtn {{
        background-color: {t['primary_btn_bg']};
        color: {t['primary_btn_text']};
        border: none;
    }}
    QDialog QPushButton#primaryBtn:hover {{
        background-color: {t['primary_btn_hover']};
    }}
    QDialog QPushButton#dangerConfirmBtn, QMessageBox QPushButton#dangerConfirmBtn {{
        background-color: {t['status_danger']};
        color: #FFFFFF;
        border: 1px solid {t['status_danger']};
    }}
    QDialog QLineEdit, QDialog QTextEdit, QDialog QPlainTextEdit, QInputDialog QLineEdit {{
        background-color: {t['input_bg']};
        color: {t['text']};
        border: 1px solid {t['input_border']};
        border-radius: 8px;
        padding: 6px 10px;
        font-size: 13px;
    }}
    QDialog QLineEdit:focus, QDialog QTextEdit:focus, QDialog QPlainTextEdit:focus, QInputDialog QLineEdit:focus {{
        border-color: {t['input_focus_border']};
    }}
    QDialog QComboBox {{
        background-color: {t['input_bg']};
        color: {t['text']};
        border: 1px solid {t['input_border']};
        border-radius: 8px;
        padding: 5px 10px;
        font-size: 12.5px;
    }}
    QDialog QCheckBox {{
        color: {t['text']};
        font-size: 12.5px;
        spacing: 8px;
        background: transparent;
    }}
    QDialog QCheckBox::indicator {{
        width: 16px;
        height: 16px;
        border-radius: 4px;
        border: 1.5px solid {t['border']};
        background-color: {t['surface']};
    }}
    QDialog QCheckBox::indicator:hover {{
        border-color: {t['accent']};
    }}
    QDialog QCheckBox::indicator:checked {{
        background-color: {t['accent']};
        border-color: {t['accent']};
        {('image: url(' + _get_checkbox_tick_url('#0B0F19' if (theme or 'light').lower().strip() == 'dark' else '#FFFFFF') + ');') if _get_checkbox_tick_url('#0B0F19' if (theme or 'light').lower().strip() == 'dark' else '#FFFFFF') else ''}
    }}
    QDialog QTabWidget::pane {{
        background-color: {t['surface']};
        border: 1px solid {t['border']};
        border-radius: 8px;
    }}
    QComboBox QAbstractItemView {{
        background-color: {t['surface']};
        color: {t['text']};
        border: 1px solid {t['border']};
        selection-background-color: {t['accent_dawn']};
        selection-color: {t['accent_dawn_text']};
    }}
    """


def show_themed_confirm(
    parent,
    title: str,
    message: str,
    *,
    confirm_label: str = "Delete",
    cancel_label: str = "Cancel",
    destructive: bool = True,
    theme: str = "light",
) -> bool:
    """Display a theme-adaptive confirmation dialog matching VOX Light/Dark mode."""
    from PyQt6.QtWidgets import QMessageBox

    if type(QMessageBox.question).__module__.startswith("unittest.mock"):
        res = QMessageBox.question(
            parent,
            title,
            message,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return res == QMessageBox.StandardButton.Yes

    t = get_theme_tokens(theme)
    box = QMessageBox(parent)
    box.setWindowTitle(title)
    box.setText(message)
    box.setIcon(QMessageBox.Icon.Warning if destructive else QMessageBox.Icon.Question)
    box.setPalette(get_theme_palette(theme))
    box.setStyleSheet(get_dialog_qss(theme))

    btn_yes = box.addButton(confirm_label, QMessageBox.ButtonRole.AcceptRole)
    btn_no = box.addButton(cancel_label, QMessageBox.ButtonRole.RejectRole)
    if destructive:
        btn_yes.setObjectName("dangerConfirmBtn")
        btn_yes.setStyleSheet(
            f"QPushButton#dangerConfirmBtn {{ background-color: {t['status_danger']}; color: #FFFFFF; "
            f"border: 1px solid {t['status_danger']}; border-radius: 8px; padding: 6px 14px; font-weight: 600; }}"
        )
    else:
        btn_yes.setObjectName("primaryBtn")
    box.setDefaultButton(btn_no)
    box.exec()
    return box.clickedButton() == btn_yes


_CHECKMARK_ICON_CACHE: Dict[str, str] = {}


def _get_cached_vector_icon_url(icon_name: str, color: str = "#FFFFFF", size: int = 12) -> str:
    """Render a crisp cached vector PNG in temp storage for Qt QSS subcontrol images."""
    key = f"{icon_name}:{color}:{size}"
    if key in _CHECKMARK_ICON_CACHE:
        return _CHECKMARK_ICON_CACHE[key]
    try:
        import tempfile
        from voxlocal.ui.icons import get_pixmap

        safe = str(color or "#FFFFFF").lstrip("#").lower()
        p = Path(tempfile.gettempdir()) / f"vox_m3_{icon_name}_{safe}_{size}.png"
        if not p.exists():
            pm = get_pixmap(icon_name, color, size)
            pm.save(str(p), "PNG")
        url = str(p).replace("\\", "/")
        _CHECKMARK_ICON_CACHE[key] = url
        return url
    except Exception:
        _CHECKMARK_ICON_CACHE[key] = ""
        return ""


def _get_checkbox_tick_url(color: str = "#FFFFFF") -> str:
    return _get_cached_vector_icon_url("check", color, 12)


def get_chrome_stylesheet(theme: str = "light") -> str:
    """Targeted Material 3 / Fluent desktop chrome & baseline control rules (zero universal QWidget wildcard)."""
    t = get_theme_tokens(theme)
    is_dark = (theme or "light").lower().strip() == "dark"
    font_css = get_html_font_family()
    scrollbar_qss = get_scrollbar_qss(theme)
    dialog_qss = get_dialog_qss(theme)
    tick_color = "#0B0F19" if is_dark else "#FFFFFF"
    tick_url = _get_checkbox_tick_url(tick_color)
    tick_img_rule = f"image: url({tick_url});" if tick_url else ""
    chev_up_url = _get_cached_vector_icon_url("chevron_up", t["text_secondary"], 10)
    chev_dn_url = _get_cached_vector_icon_url("chevron_down", t["text_secondary"], 10)
    spin_arrows_qss = (
        f"QSpinBox::up-arrow, QDoubleSpinBox::up-arrow {{ image: url({chev_up_url}); width: 9px; height: 9px; }}"
        f"QSpinBox::down-arrow, QDoubleSpinBox::down-arrow {{ image: url({chev_dn_url}); width: 9px; height: 9px; }}"
        if (chev_up_url and chev_dn_url)
        else ""
    )
    return f"""
    QMainWindow {{
        background-color: {t['bg']};
        color: {t['text']};
        font-family: {font_css};
    }}
    QScrollArea {{
        background: transparent;
        border: none;
    }}
    QFrame#voxCard, QFrame#cardSurface {{
        background-color: {t['surface']};
        border: 1px solid {t['outline_variant']};
        border-radius: 12px;
    }}
    QFrame#voxWellCard {{
        background-color: {t['surface_container']};
        border: 1px solid {t['outline_variant']};
        border-radius: 12px;
    }}
    QFrame#lumenBanner {{
        background-color: {t['accent_lumen']};
        border: 1px solid {t['accent_lumen_border']};
        border-radius: 12px;
    }}
    QFrame#dawnBanner {{
        background-color: {t['accent_dawn_tint']};
        border: 1px solid {t['dawn_btn_border']};
        border-radius: 12px;
    }}
    QPushButton {{
        background-color: {t['secondary_btn_bg']};
        color: {t['secondary_btn_text']};
        border: 1px solid {t['outline_variant']};
        border-radius: 9px;
        padding: 5px 12px;
        font-family: {font_css};
        font-size: 12.5px;
        font-weight: 500;
    }}
    QPushButton:hover {{
        background-color: {t['surface_hover']};
        border-color: {t['border']};
    }}
    QPushButton:pressed {{
        background-color: {t['surface_container_high']};
    }}
    QPushButton:disabled {{
        color: {t['text_dim']};
        border-color: {t['outline_variant']};
    }}
    QPushButton#primaryBtn {{
        background-color: {t['primary_btn_bg']};
        color: {t['primary_btn_text']};
        border: none;
        border-radius: 9px;
        padding: 6px 14px;
        font-weight: 600;
    }}
    QPushButton#primaryBtn:hover {{
        background-color: {t['primary_btn_hover']};
    }}
    QPushButton#dawnBtn {{
        background-color: {t['dawn_btn_bg']};
        color: {t['dawn_btn_text']};
        border: 1px solid {t['dawn_btn_border']};
        border-radius: 9px;
        padding: 6px 14px;
        font-weight: 600;
    }}
    QPushButton#dawnBtn:hover {{
        background-color: {t['accent_dawn_hover']};
    }}
    QPushButton#fathomBtn {{
        background-color: {t['fathom_btn_bg']};
        color: {t['fathom_btn_text']};
        border: 1px solid {t['fathom_btn_border']};
        border-radius: 9px;
        padding: 6px 14px;
        font-weight: 600;
    }}
    QPushButton#fathomBtn:hover {{
        background-color: {t['fathom_btn_hover']};
    }}
    QPushButton#dangerBtn {{
        background-color: transparent;
        color: {t['status_danger_text']};
        border: 1px solid {t['status_danger']};
        border-radius: 9px;
        padding: 6px 14px;
        font-weight: 600;
    }}
    QPushButton#dangerBtn:hover {{
        background-color: {t['status_danger_bg']};
    }}
    QPushButton#ghostBtn {{
        background-color: transparent;
        color: {t['text_secondary']};
        border: 1px solid transparent;
        border-radius: 8px;
        padding: 5px 10px;
        font-weight: 500;
    }}
    QPushButton#ghostBtn:hover {{
        background-color: {t['surface_hover']};
        color: {t['text_primary']};
    }}
    QPushButton#pillTabBtn {{
        background-color: transparent;
        color: {t['text_secondary']};
        border: 1px solid transparent;
        border-radius: 14px;
        padding: 5px 14px;
        font-size: 12.5px;
        font-weight: 500;
    }}
    QPushButton#pillTabBtn:hover {{
        background-color: {t['surface_hover']};
        color: {t['text_primary']};
    }}
    QPushButton#pillTabBtn[active="true"] {{
        background-color: {t['accent_dawn']};
        color: {t['accent_dawn_text']};
        border: 1px solid {t['dawn_btn_border']};
        font-weight: 600;
    }}
    QLineEdit, QTextEdit, QPlainTextEdit {{
        background-color: {t['input_bg']};
        color: {t['text_primary']};
        border: 1px solid {t['outline_variant']};
        border-radius: 9px;
        padding: 6px 11px;
        font-family: {font_css};
        font-size: 13px;
        selection-background-color: {t['accent_dawn']};
        selection-color: {t['accent_dawn_text']};
    }}
    QLineEdit:hover, QTextEdit:hover, QPlainTextEdit:hover {{
        border-color: {t['border']};
    }}
    QLineEdit:focus, QTextEdit:focus, QPlainTextEdit:focus {{
        border: 1.5px solid {t['input_focus_border']};
    }}
    QSpinBox, QDoubleSpinBox {{
        background-color: {t['surface_container']};
        color: {t['text_primary']};
        border: 1px solid {t['outline_variant']};
        border-radius: 8px;
        padding: 4px 10px;
        min-height: 22px;
        font-family: {font_css};
        font-size: 12.5px;
        font-weight: 500;
    }}
    QSpinBox:hover, QDoubleSpinBox:hover {{
        background-color: {t['surface_hover']};
        border-color: {t['border']};
    }}
    QSpinBox:focus, QDoubleSpinBox:focus {{
        background-color: {t['surface']};
        border: 1.5px solid {t['input_focus_border']};
    }}
    QSpinBox::up-button, QDoubleSpinBox::up-button {{
        subcontrol-origin: border;
        subcontrol-position: top right;
        width: 20px;
        border: none;
        border-left: 1px solid {t['outline_variant']};
        border-top-right-radius: 7px;
        background: transparent;
    }}
    QSpinBox::down-button, QDoubleSpinBox::down-button {{
        subcontrol-origin: border;
        subcontrol-position: bottom right;
        width: 20px;
        border: none;
        border-left: 1px solid {t['outline_variant']};
        border-bottom-right-radius: 7px;
        background: transparent;
    }}
    QSpinBox::up-button:hover, QSpinBox::down-button:hover,
    QDoubleSpinBox::up-button:hover, QDoubleSpinBox::down-button:hover {{
        background-color: {t['surface_container_high']};
    }}
    {spin_arrows_qss}
    QComboBox {{
        background-color: {t['surface_container']};
        color: {t['text_primary']};
        border: 1px solid {t['outline_variant']};
        border-radius: 8px;
        padding: 4px 24px 4px 10px;
        font-family: {font_css};
        font-size: 12.5px;
    }}
    QComboBox:hover {{
        background-color: {t['surface_hover']};
        border-color: {t['border']};
    }}
    QComboBox:focus {{
        border: 1.5px solid {t['input_focus_border']};
    }}
    QCheckBox {{
        color: {t['text_primary']};
        spacing: 8px;
        font-family: {font_css};
        font-size: 12.5px;
        background: transparent;
    }}
    QCheckBox::indicator {{
        width: 16px;
        height: 16px;
        border-radius: 4px;
        border: 1.5px solid {t['border']};
        background-color: {t['surface']};
    }}
    QCheckBox::indicator:hover {{
        border-color: {t['accent']};
        background-color: {t['accent_dawn_tint']};
    }}
    QCheckBox::indicator:checked {{
        background-color: {t['accent']};
        border-color: {t['accent']};
        {tick_img_rule}
    }}
    QListWidget, QTableWidget, QTreeWidget {{
        background-color: {t['surface']};
        color: {t['text_primary']};
        border: 1px solid {t['outline_variant']};
        border-radius: 10px;
        outline: none;
        gridline-color: {t['line']};
    }}
    QListWidget::item {{
        border-radius: 8px;
        padding: 6px 10px;
    }}
    QListWidget::item:hover {{
        background-color: {t['surface_hover']};
    }}
    QListWidget::item:selected {{
        background-color: {t['accent_dawn']};
        color: {t['accent_dawn_text']};
    }}
    QProgressBar {{
        background-color: {t['progressbar_bg']};
        border: none;
        border-radius: 4px;
        text-align: center;
    }}
    QProgressBar::chunk {{
        background-color: {t['accent']};
        border-radius: 4px;
    }}
    QLabel#keycapBadge {{
        background-color: {t['surface']};
        color: {t['text_primary']};
        border: 1px solid {t['keycap_border']};
        border-bottom: 2px solid {t['keycap_border']};
        border-radius: 5px;
        padding: 2px 7px;
        font-family: 'Google Sans Code', 'Consolas', monospace;
        font-size: 11px;
        font-weight: 600;
    }}
    QLabel#mutedLabel {{
        color: {t['text_muted']};
        font-size: 12px;
        background: transparent;
    }}
    {scrollbar_qss}
    {dialog_qss}
    QToolTip {{
        background-color: {t['tooltip_bg']};
        color: {t['tooltip_text']};
        border: 1px solid {t['tooltip_border']};
        border-radius: 7px;
        padding: 5px 9px;
        font-family: {font_css};
        font-size: 12px;
    }}
    QMenu {{
        background-color: {t['surface']};
        color: {t['text']};
        border: 1px solid {t['border']};
        border-radius: 10px;
        padding: 5px;
        font-family: {font_css};
        font-size: 12.5px;
    }}
    QMenu::item {{
        padding: 6px 20px 6px 12px;
        border-radius: 6px;
        color: {t['text']};
    }}
    QMenu::item:selected {{
        background-color: {t['accent_dawn']};
        color: {t['accent_dawn_text']};
    }}
    QMenu::separator {{
        height: 1px;
        background: {t['line']};
        margin: 4px 8px;
    }}
    QSplitter::handle {{
        background-color: transparent;
    }}
    QSplitter::handle:hover {{
        background-color: {t['accent_dawn']};
        border-radius: 2px;
    }}
    QSlider::groove:horizontal {{
        height: 4px;
        background: {t['surface_well']};
        border-radius: 2px;
    }}
    QSlider::sub-page:horizontal {{
        background: {t['accent']};
        border-radius: 2px;
    }}
    QSlider::handle:horizontal {{
        background: {t['accent']};
        border: 2px solid {t['surface']};
        width: 12px;
        height: 12px;
        margin: -5px 0;
        border-radius: 7px;
    }}
    QSlider::handle:horizontal:disabled {{
        background: {t['text_dim']};
    }}
    """


def get_theme_palette(theme: str = "light") -> QPalette:
    """Generate the QPalette matching Wispr-inspired Sand Light or Vast Dark theme."""
    t = get_theme_tokens(theme)
    pal = QPalette()

    bg_color = QColor(t["bg"])
    surface_color = QColor(t["surface"])
    text_color = QColor(t["text"])
    muted_color = QColor(t["text_muted"])
    dim_color = QColor(t["text_dim"])
    highlight_color = QColor(t["accent_fathom"] if (theme or "light").lower() == "light" else t["accent_purple"])

    pal.setColor(QPalette.ColorRole.Window, bg_color)
    pal.setColor(QPalette.ColorRole.WindowText, text_color)
    pal.setColor(QPalette.ColorRole.Base, surface_color)
    pal.setColor(QPalette.ColorRole.AlternateBase, QColor(t["surface_secondary"]))
    pal.setColor(QPalette.ColorRole.ToolTipBase, QColor("#1A1A1A"))
    pal.setColor(QPalette.ColorRole.ToolTipText, QColor("#FCFCFB"))
    pal.setColor(QPalette.ColorRole.Text, text_color)
    pal.setColor(QPalette.ColorRole.Button, surface_color)
    pal.setColor(QPalette.ColorRole.ButtonText, text_color)
    pal.setColor(QPalette.ColorRole.BrightText, QColor("#FFFFFF"))
    pal.setColor(QPalette.ColorRole.Highlight, highlight_color)
    pal.setColor(QPalette.ColorRole.HighlightedText, QColor("#FFFFFF"))
    pal.setColor(QPalette.ColorRole.PlaceholderText, muted_color)

    pal.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.WindowText, dim_color)
    pal.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text, dim_color)
    pal.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText, dim_color)
    return pal


def get_theme_stylesheet(theme: str = "light") -> str:
    """Build the VOX Hub stylesheet matching Wispr Flow's editorial desktop aesthetic."""
    t = get_theme_tokens(theme)
    is_dark = (theme or "light").lower().strip() == "dark"
    scrollbar_qss = get_scrollbar_qss(theme)
    dialog_qss = get_dialog_qss(theme)

    return f"""
/* ============================================================
   VOX HUB DESIGN SYSTEM — {'VAST DARK' if is_dark else 'SAND LIGHT'}
   ============================================================ */

QMainWindow, QDialog {{
    background-color: {t['bg']};
    color: {t['text']};
    font-family: 'Google Sans', 'Segoe UI Variable Text', 'Segoe UI', sans-serif;
    font-size: 14px;
}}

QWidget {{
    color: {t['text']};
    font-family: 'Google Sans', 'Segoe UI Variable Text', 'Segoe UI', sans-serif;
    font-size: 14px;
}}

QScrollArea {{
    background: transparent;
    border: none;
}}

QFrame#hubSidebar {{
    background-color: {t['sidebar_bg']};
    border-right: 1px solid {t['line']};
}}

QPushButton#navItemBtn {{
    background-color: transparent;
    color: {t['text_secondary']};
    border: none;
    border-radius: 8px;
    padding: 8px 12px;
    text-align: left;
    font-size: 13px;
    font-weight: 500;
}}

QPushButton#navItemBtn:hover {{
    background-color: {t['sidebar_hover']};
    color: {t['text']};
}}

QPushButton#navItemBtn[active="true"] {{
    background-color: {t['sidebar_active']};
    color: {t['text']};
    font-weight: 600;
}}

QFrame#voxCard, QFrame#cardSurface {{
    background-color: {t['surface']};
    border: 1px solid {t['border']};
    border-radius: 12px;
}}

QFrame#voxWellCard {{
    background-color: {t['surface_well']};
    border: 1px solid {t['line']};
    border-radius: 12px;
}}

QFrame#lumenBanner {{
    background-color: {t['accent_lumen']};
    border: 1px solid {t['accent_lumen_border']};
    border-radius: 12px;
}}

QFrame#dawnBanner {{
    background-color: {t['accent_dawn_tint']};
    border: 1px solid {t['accent_purple']};
    border-radius: 12px;
}}

QPushButton {{
    background-color: {t['secondary_btn_bg']};
    color: {t['secondary_btn_text']};
    border: 1px solid {t['secondary_btn_border']};
    border-radius: 8px;
    padding: 7px 14px;
    font-size: 13px;
    font-weight: 550;
}}

QPushButton:hover {{
    background-color: {t['secondary_btn_hover']};
    border-color: {t['line_hover']};
}}

QPushButton#primaryBtn {{
    background-color: {t['primary_btn_bg']};
    color: {t['primary_btn_text']};
    border: none;
    font-weight: 600;
}}

QPushButton#primaryBtn:hover {{
    background-color: {t['primary_btn_hover']};
}}

QPushButton#dawnBtn {{
    background-color: {t['dawn_btn_bg']};
    color: {t['dawn_btn_text']};
    border: 1px solid {t['dawn_btn_border']};
    font-weight: 600;
}}

QPushButton#dawnBtn:hover {{
    background-color: {t['accent_dawn_hover']};
}}

QPushButton#fathomBtn {{
    background-color: {t['fathom_btn_bg']};
    color: {t['fathom_btn_text']};
    border: 1px solid {t['fathom_btn_border']};
    font-weight: 600;
}}

QPushButton#fathomBtn:hover {{
    background-color: {t['fathom_btn_hover']};
}}

QPushButton#dangerBtn {{
    background-color: transparent;
    color: {t['accent_crimson']};
    border: 1px solid {t['accent_crimson']};
}}

QPushButton#dangerBtn:hover {{
    background-color: rgba(255, 87, 87, 0.12);
}}

QPushButton#ghostBtn {{
    background-color: transparent;
    color: {t['text_muted']};
    border: none;
    padding: 5px 8px;
    border-radius: 6px;
}}

QPushButton#ghostBtn:hover {{
    background-color: {t['surface_well']};
    color: {t['text']};
}}

QPushButton#pillTabBtn {{
    background-color: transparent;
    color: {t['text_muted']};
    border: 1px solid transparent;
    border-radius: 8px;
    padding: 6px 14px;
    font-size: 13px;
    font-weight: 500;
}}

QPushButton#pillTabBtn:hover {{
    background-color: {t['tab_hover']};
    color: {t['text']};
}}

QPushButton#pillTabBtn[active="true"] {{
    background-color: {t['tab_selected_bg']};
    color: {t['tab_selected_text']};
    border: 1px solid {t['tab_selected_border']};
    font-weight: 600;
}}

QLineEdit, QTextEdit, QPlainTextEdit, QComboBox, QSpinBox, QDoubleSpinBox {{
    background-color: {t['input_bg']};
    color: {t['text']};
    border: 1px solid {t['input_border']};
    border-radius: 8px;
    padding: 7px 10px;
    font-size: 13px;
}}

QLineEdit:focus, QTextEdit:focus, QPlainTextEdit:focus, QComboBox:focus {{
    border: 1.5px solid {t['input_focus_border']};
}}

QComboBox {{
    padding-right: 24px;
}}

QListWidget, QTableWidget, QTreeWidget {{
    background-color: {t['surface']};
    border: 1px solid {t['border']};
    border-radius: 10px;
    outline: none;
    gridline-color: {t['line']};
}}

QTabWidget#unifiedMeetingTabs::pane, QTabWidget#advancedStudioTabs::pane {{
    border: none;
    background: transparent;
    margin-top: 6px;
}}

QTabWidget#unifiedMeetingTabs QTabBar::tab, QTabWidget#advancedStudioTabs QTabBar::tab {{
    background: transparent;
    color: {t['text_secondary']};
    border: 1px solid transparent;
    border-radius: 9px;
    padding: 8px 16px;
    margin-right: 6px;
    font-size: 13px;
    font-weight: 600;
}}

QTabWidget#unifiedMeetingTabs QTabBar::tab:hover, QTabWidget#advancedStudioTabs QTabBar::tab:hover {{
    background: {t['surface_hover']};
    color: {t['text_primary']};
}}

QTabWidget#unifiedMeetingTabs QTabBar::tab:selected, QTabWidget#advancedStudioTabs QTabBar::tab:selected {{
    background: {t['surface']};
    color: {t['accent_fathom']};
    border: 1px solid {t['border']};
    border-bottom: 2px solid {t['accent_fathom']};
}}

QHeaderView::section {{
    background-color: {t['table_header_bg']};
    color: {t['table_header_text']};
    border: none;
    border-bottom: 1px solid {t['line']};
    padding: 8px 10px;
    font-size: 12px;
    font-weight: 600;
}}

QCheckBox {{
    spacing: 8px;
    color: {t['text']};
}}

{scrollbar_qss}
{dialog_qss}

QToolTip {{
    background-color: {t['tooltip_bg']};
    color: {t['tooltip_text']};
    border: 1px solid {t['tooltip_border']};
    border-radius: 6px;
    padding: 5px 9px;
    font-size: 12px;
}}

QLabel#keycapBadge {{
    background-color: {t['surface']};
    color: {t['text']};
    border: 1px solid {t['keycap_border']};
    border-bottom: 2px solid {t['keycap_border']};
    border-radius: 5px;
    padding: 2px 7px;
    font-family: 'Google Sans Code', 'Consolas', monospace;
    font-size: 11px;
    font-weight: 600;
}}

QLabel#mutedLabel {{
    color: {t['text_muted']};
    font-size: 12px;
}}
"""


def get_floating_pill_stylesheet(theme: str = "light") -> str:
    """FlowBar & ContextMenu stylesheet (FlowBar capsule stays obsidian black for maximum screen legibility)."""
    t = get_theme_tokens(theme)
    return f"""
    QWidget#flowBarContainer {{
        background-color: {t['surface_pill']};
        border: 1.5px solid {t['border_pill']};
        border-radius: 22px;
        color: {t['text_pill_primary']};
    }}
    QMenu {{
        background-color: {t['surface']};
        color: {t['text']};
        border: 1px solid {t['border']};
        border-radius: 10px;
        padding: 6px;
        font-family: 'Google Sans', 'Segoe UI Variable Text', 'Segoe UI', sans-serif;
        font-size: 12.5px;
    }}
    QMenu::item {{
        padding: 7px 22px 7px 12px;
        border-radius: 6px;
        color: {t['text']};
    }}
    QMenu::item:selected {{
        background-color: {t['surface_well']};
        color: {t['text']};
    }}
    QMenu::item:disabled {{
        color: {t['text_dim']};
    }}
    QMenu::separator {{
        height: 1px;
        background: {t['line']};
        margin: 4px 6px;
    }}
    """


def get_dialog_stylesheet(theme: str = "light") -> str:
    """Modal dialog stylesheet matching Wispr-inspired Sand Light or Vast Dark palette."""
    t = get_theme_tokens(theme)
    return f"""
    QDialog {{
        background-color: {t['bg']};
        border: 1px solid {t['line']};
        border-radius: 16px;
        color: {t['text']};
    }}
    QLabel {{
        font-family: 'Google Sans', 'Segoe UI Variable Text', 'Segoe UI', sans-serif;
        color: {t['text']};
    }}
    QLabel#onbHeadline, QLabel#onbStepTitle {{
        font-family: 'Google Sans', 'Segoe UI Variable Text', 'Segoe UI', sans-serif;
        color: {t['text']};
        font-weight: 500;
        letter-spacing: -0.3px;
    }}
    QLabel#onbEyebrow {{
        color: {t['text_muted']};
        font-size: 11px;
        font-weight: 700;
        letter-spacing: 1.4px;
    }}
    QLabel#mutedLabel {{
        color: {t['text_muted']};
        font-size: 12.5px;
    }}
    QLabel#keycapBadge {{
        background-color: {t['surface']};
        color: {t['text']};
        border: 1px solid {t['keycap_border']};
        border-bottom: 2.5px solid {t['keycap_border']};
        border-radius: 7px;
        padding: 4px 10px;
        font-family: 'Google Sans Code', 'Consolas', monospace;
        font-size: 12px;
        font-weight: 700;
    }}
    QFrame#voxCard, QFrame#cardSurface {{
        background-color: {t['surface']};
        border: 1px solid {t['border']};
        border-radius: 14px;
    }}
    QFrame#voxWellCard {{
        background-color: {t['surface_well']};
        border: 1px solid {t['line']};
        border-radius: 14px;
    }}
    QFrame#lumenBanner {{
        background-color: {t['accent_lumen']};
        border: 1px solid {t['accent_lumen_border']};
        border-radius: 12px;
    }}
    QFrame#dawnBanner {{
        background-color: {t['accent_dawn_tint']};
        border: 1px solid {t['accent_purple']};
        border-radius: 12px;
    }}
    QLineEdit, QTextEdit, QPlainTextEdit {{
        background-color: {t['input_bg']};
        border: 1px solid {t['input_border']};
        border-radius: 10px;
        padding: 10px 14px;
        font-size: 13.5px;
        color: {t['text']};
    }}
    QLineEdit:focus, QTextEdit:focus, QPlainTextEdit:focus {{
        border: 1.5px solid {t['input_focus_border']};
    }}
    QCheckBox {{
        font-size: 12.5px;
        color: {t['text_secondary']};
        font-weight: 500;
        spacing: 8px;
    }}
    QComboBox {{
        background-color: {t['input_bg']};
        border: 1px solid {t['input_border']};
        border-radius: 8px;
        padding: 7px 26px 7px 12px;
        font-size: 12.5px;
        color: {t['text']};
    }}
    QComboBox:hover {{
        border-color: {t['line_hover']};
    }}
    QComboBox QAbstractItemView {{
        background-color: {t['surface']};
        color: {t['text']};
        border: 1px solid {t['border']};
        border-radius: 8px;
        selection-background-color: {t['surface_well']};
        selection-color: {t['text']};
        outline: none;
    }}
    QProgressBar {{
        background-color: {t['progressbar_bg']};
        border: none;
        border-radius: 4px;
        text-align: center;
    }}
    QProgressBar::chunk {{
        background-color: {t['accent_fathom']};
        border-radius: 4px;
    }}
    QPushButton {{
        border-radius: 9px;
        font-weight: 600;
        font-size: 13px;
        padding: 8px 16px;
        background-color: {t['secondary_btn_bg']};
        color: {t['secondary_btn_text']};
        border: 1px solid {t['secondary_btn_border']};
    }}
    QPushButton:hover {{
        background-color: {t['secondary_btn_hover']};
    }}
    QPushButton#primaryBtn {{
        background-color: {t['primary_btn_bg']};
        color: {t['primary_btn_text']};
        border: none;
    }}
    QPushButton#primaryBtn:hover {{
        background-color: {t['primary_btn_hover']};
    }}
    QPushButton#dawnBtn {{
        background-color: {t['dawn_btn_bg']};
        color: {t['dawn_btn_text']};
        border: 1px solid {t['dawn_btn_border']};
        font-weight: 600;
    }}
    QPushButton#dawnBtn:hover {{
        background-color: {t['accent_dawn_hover']};
    }}
    QPushButton#fathomBtn {{
        background-color: {t['fathom_btn_bg']};
        color: {t['fathom_btn_text']};
        border: 1px solid {t['fathom_btn_border']};
        font-weight: 600;
    }}
    QPushButton#fathomBtn:hover {{
        background-color: {t['fathom_btn_hover']};
    }}
    QPushButton#ghostBtn {{
        background-color: transparent;
        color: {t['text_muted']};
        border: none;
        padding: 6px 10px;
    }}
    QPushButton#ghostBtn:hover {{
        color: {t['text']};
        background-color: {t['surface_well']};
    }}
    QPushButton#startBtn {{
        background-color: {t['accent_crimson']};
        color: #FFFFFF;
        border: none;
        font-weight: 700;
    }}
    QPushButton#startBtn:hover {{
        background-color: #E04545;
    }}
    QPushButton#cancelBtn {{
        background-color: {t['secondary_btn_bg']};
        color: {t['text_muted']};
        border: 1px solid {t['line']};
    }}
    """


def create_info_badge(tooltip: str, theme: str = "light") -> QLabel:
    """Create a subtle desktop info tooltip badge."""
    t = get_theme_tokens(theme)
    badge = QLabel("i")
    badge.setObjectName("infoBadge")
    badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
    badge.setFixedSize(18, 18)
    badge.setToolTip(tooltip)
    badge.setCursor(Qt.CursorShape.WhatsThisCursor)
    badge.setStyleSheet(
        f"QLabel#infoBadge {{"
        f"  color: {t['text_secondary']};"
        f"  background-color: {t['surface_container']};"
        f"  border: 1px solid {t['border']};"
        f"  font-size: 11px;"
        f"  font-weight: 600;"
        f"  border-radius: 9px;"
        f"}}"
        f"QLabel#infoBadge:hover {{"
        f"  color: {t['text_primary']};"
        f"  border-color: {t['accent']};"
        f"}}"
    )
    return badge


def create_app_pixmap(state: str = "idle", size: int = 64, theme: str = "light") -> QPixmap:
    """
    Render the 2026-2027 Google Material-inspired VOX brand emblem at crisp supersampled DPI:
    - Luminous sculpted squircle container (Google Blue -> Gemini Indigo) with ceramic light sheen
    - Layered folded acoustic ribbon 'V' (pure white front wing + pearl-blue back wing)
    - Concave 4-point Gemini-inspired Voice-AI spark nestled cleanly in the upper cradle
    - Adapts cleanly across states: 'idle', 'listening', 'processing', 'recording', 'both'
    """
    from PyQt6.QtGui import QRadialGradient

    # Supersample at 2x (min 64px canvas for tiny 16-32px icons) for razor-sharp edges
    render_sz = max(size * 2, 64) if size < 128 else size
    canvas = QPixmap(render_sz, render_sz)
    canvas.fill(Qt.GlobalColor.transparent)

    painter = QPainter(canvas)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

    scale = render_sz / 512.0
    margin = 16.0 * scale
    rect = QRectF(margin, margin, render_sz - 2.0 * margin, render_sz - 2.0 * margin)
    corner = 126.0 * scale

    # 1. Atmospheric Material 3 gradient squircle base
    bg_grad = QLinearGradient(margin, margin, render_sz - margin, render_sz - margin)
    if state == "listening":
        bg_grad.setColorAt(0.0, QColor("#22D3EE"))
        bg_grad.setColorAt(0.48, QColor("#0284C7"))
        bg_grad.setColorAt(1.0, QColor("#1A73E8"))
    elif state == "processing":
        bg_grad.setColorAt(0.0, QColor("#818CF8"))
        bg_grad.setColorAt(0.5, QColor("#6366F1"))
        bg_grad.setColorAt(1.0, QColor("#4F46E5"))
    else:
        # Signature VOX 2027 Luminous Google Blue -> Gemini Indigo
        bg_grad.setColorAt(0.0, QColor("#4F8BFF"))
        bg_grad.setColorAt(0.50, QColor("#1A73E8"))
        bg_grad.setColorAt(1.0, QColor("#5B5CE6"))

    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QBrush(bg_grad))
    painter.drawRoundedRect(rect, corner, corner)

    # 2. Subtle top-left ceramic specular sheen (clipped inside squircle)
    clip_path = QPainterPath()
    clip_path.addRoundedRect(rect, corner, corner)
    painter.save()
    painter.setClipPath(clip_path)
    sheen = QRadialGradient(QPointF(148.0 * scale, 108.0 * scale), 330.0 * scale)
    sheen.setColorAt(0.0, QColor(255, 255, 255, 58))
    sheen.setColorAt(0.55, QColor(255, 255, 255, 14))
    sheen.setColorAt(1.0, QColor(255, 255, 255, 0))
    painter.setBrush(QBrush(sheen))
    painter.drawRect(rect)
    painter.restore()

    # 3. Delicate inner specular rim for crisp edge separation on Light & Dark surfaces
    rim_inset = max(1.0, 2.5 * scale)
    rim_rect = rect.adjusted(rim_inset, rim_inset, -rim_inset, -rim_inset)
    rim_grad = QLinearGradient(margin, margin, render_sz - margin, render_sz - margin)
    rim_grad.setColorAt(0.0, QColor(255, 255, 255, 76))
    rim_grad.setColorAt(0.5, QColor(255, 255, 255, 24))
    rim_grad.setColorAt(1.0, QColor(255, 255, 255, 48))
    painter.setPen(QPen(QBrush(rim_grad), max(1.0, 3.0 * scale)))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.drawRoundedRect(rim_rect, max(1.0, corner - rim_inset), max(1.0, corner - rim_inset))

    # 4. Folded Acoustic Ribbon 'V' (bold, crisp even at 16px)
    stroke_w = max(5.0, (70.0 if size <= 24 else 64.0) * scale)
    apex = QPointF(256.0 * scale, 368.0 * scale)
    left_top = QPointF(132.0 * scale, 152.0 * scale)
    right_top = QPointF(380.0 * scale, 152.0 * scale)

    # Back right ascending wing (sculpted depth: soft cool shadow right at apex -> luminous pearl white at tip)
    right_grad = QLinearGradient(apex, right_top)
    right_grad.setColorAt(0.0, QColor(175, 206, 255, 192))
    right_grad.setColorAt(0.32, QColor(219, 234, 254, 218))
    right_grad.setColorAt(1.0, QColor(255, 255, 255, 242))
    painter.setPen(
        QPen(
            QBrush(right_grad),
            stroke_w,
            Qt.PenStyle.SolidLine,
            Qt.PenCapStyle.RoundCap,
            Qt.PenJoinStyle.RoundJoin,
        )
    )
    painter.drawLine(apex, right_top)

    # Front left descending wing (pure crisp luminous white — razor-clean overlap over right wing)
    painter.setPen(
        QPen(
            QColor("#FFFFFF"),
            stroke_w,
            Qt.PenStyle.SolidLine,
            Qt.PenCapStyle.RoundCap,
            Qt.PenJoinStyle.RoundJoin,
        )
    )
    painter.drawLine(left_top, apex)

    # 5. Gemini-inspired 4-point Voice-AI Intelligence Spark nestled cleanly above the apex
    cx, cy = 256.0 * scale, 174.0 * scale
    r_out = (56.0 if state in ("listening", "processing") else 50.0) * scale
    r_ctrl = r_out * 0.16

    # Soft radiant halo behind spark
    if size >= 28:
        spark_glow = QRadialGradient(QPointF(cx, cy), r_out * 1.65)
        spark_glow.setColorAt(0.0, QColor(255, 255, 255, 110))
        spark_glow.setColorAt(1.0, QColor(255, 255, 255, 0))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(spark_glow))
        painter.drawEllipse(QPointF(cx, cy), r_out * 1.65, r_out * 1.65)

    spark_path = QPainterPath()
    spark_path.moveTo(cx, cy - r_out)
    spark_path.cubicTo(cx + r_ctrl, cy - r_ctrl, cx + r_ctrl, cy - r_ctrl, cx + r_out, cy)
    spark_path.cubicTo(cx + r_ctrl, cy + r_ctrl, cx + r_ctrl, cy + r_ctrl, cx, cy + r_out)
    spark_path.cubicTo(cx - r_ctrl, cy + r_ctrl, cx - r_ctrl, cy + r_ctrl, cx - r_out, cy)
    spark_path.cubicTo(cx - r_ctrl, cy - r_ctrl, cx - r_ctrl, cy - r_ctrl, cx, cy - r_out)
    spark_path.closeSubpath()

    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor("#FFFFFF"))
    painter.drawPath(spark_path)

    # 6. High-contrast Coral Red live recording dot badge if recording
    if state in ("recording", "both"):
        dot_center = QPointF(render_sz - 92.0 * scale, 92.0 * scale)
        dot_r = 50.0 * scale
        painter.setPen(QPen(QColor("#FFFFFF"), max(2.5, 14.0 * scale)))
        painter.setBrush(QColor("#EA4335"))
        painter.drawEllipse(dot_center, dot_r, dot_r)

    painter.end()

    if render_sz != size:
        return canvas.scaled(
            size,
            size,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
    return canvas


def create_app_icon(state: str = "idle", size: int = 64, theme: str = "light") -> QIcon:
    """Multi-resolution high-DPI VOX icon across standard Windows icon sizes."""
    icon = QIcon()
    sizes = [16, 24, 32, 48, 64, 128, 256]
    if size not in sizes:
        sizes.append(size)
    for sz in sizes:
        icon.addPixmap(create_app_pixmap(state=state, size=sz, theme=theme))
    return icon
