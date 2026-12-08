"""
VOX Connect (Settings -> MCP) — Google Material Design 3 Settings Panel & Dialogs.

Provides:
- Clean, calm connection cards for Claude, ChatGPT, Gemini, and Other MCP Apps
  (Antigravity, Gemini CLI, Cursor, VS Code, Windsurf, Custom).
- Live local MCP status pill (`127.0.0.1:<port>/mcp` + `vox-mcp.exe` stdio ready)
  and global Active/Paused kill switch.
- Connected Applications registry with last access time, query counts, Pause/Resume,
  individual Revoke, and Recent Activity Audit Log viewer.
- Opt-In Secure Remote Bridge dialog (OAuth 2.1 + PKCE + Cloudflare Quick Tunnel or
  Custom HTTPS / Tailscale Funnel URL) for ChatGPT Web, Claude.ai Web, and Gemini Web.
- Granular Folder-Level & Optional Scope privacy controls with explicit read-only and
  dictation quarantine guarantees.
"""

from __future__ import annotations

import math
from datetime import datetime
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from PyQt6.QtCore import QPointF, QRectF, QSize, Qt, pyqtSignal
from PyQt6.QtGui import (
    QColor,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PyQt6.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from voxlocal.core.logger import get_logger
from voxlocal.extensions.mcp_client_config import (
    build_claude_code_cli_command,
    build_config_snippet_json,
    get_client_config_targets,
)
from voxlocal.ui.components import VoxToggleSwitch
from voxlocal.ui.icons import get_icon, get_pixmap
from voxlocal.ui.theme import get_scrollbar_qss, get_theme_tokens, get_ui_font

if TYPE_CHECKING:
    from voxlocal.core.controller import AppController

logger = get_logger("ui.mcp_settings")


# ----------------------------------------------------------------------
# Crisp 2x-DPI Vector Brand Badges (Zero External PNG Dependencies)
# ----------------------------------------------------------------------

def _make_brand_badge_pixmap(brand: str, theme: str = "light", size: int = 40) -> QPixmap:
    dpr = 2.0
    px = int(size * dpr)
    pm = QPixmap(px, px)
    pm.setDevicePixelRatio(dpr)
    pm.fill(Qt.GlobalColor.transparent)

    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    rect = QRectF(0.5, 0.5, size - 1.0, size - 1.0)
    radius = 10.5
    b = (brand or "").lower()
    is_dark = (theme or "").lower() == "dark"

    if b == "claude":
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor("#D97757"))
        p.drawRoundedRect(rect, radius, radius)
        # Clean 8-ray starburst mark
        cx, cy = size / 2.0, size / 2.0
        pen = QPen(QColor("#FFF8F5"), 2.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        for i in range(8):
            ang = math.radians(i * 45.0 + 12.0)
            r_in = 2.6 if i % 2 == 0 else 3.2
            r_out = 10.8 if i % 2 == 0 else 8.8
            p.drawLine(
                QPointF(cx + math.cos(ang) * r_in, cy + math.sin(ang) * r_in),
                QPointF(cx + math.cos(ang) * r_out, cy + math.sin(ang) * r_out),
            )
    elif b == "chatgpt":
        bg = QColor("#282A2C") if is_dark else QColor("#F1F5F9")
        border = QColor("#3C4043") if is_dark else QColor("#DCE2EC")
        fg = QColor("#F8FAFC") if is_dark else QColor("#111827")
        p.setPen(QPen(border, 1.0))
        p.setBrush(bg)
        p.drawRoundedRect(rect, radius, radius)
        # Clean geometric 6-petal rosette mark
        cx, cy = size / 2.0, size / 2.0
        p.setPen(QPen(fg, 1.7, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.setBrush(Qt.BrushStyle.NoBrush)
        for i in range(6):
            ang = math.radians(i * 60.0)
            px_c = cx + math.cos(ang) * 4.4
            py_c = cy + math.sin(ang) * 4.4
            p.drawEllipse(QPointF(px_c, py_c), 5.0, 5.0)
    elif b == "gemini":
        bg = QColor("#222632") if is_dark else QColor("#EEF4FF")
        border = QColor("#334155") if is_dark else QColor("#D2E3FC")
        p.setPen(QPen(border, 1.0))
        p.setBrush(bg)
        p.drawRoundedRect(rect, radius, radius)
        # 4-point Gemini sparkle with smooth Google blue-indigo-cyan gradient
        cx, cy = size / 2.0, size / 2.0
        r = 10.5
        c_in = 2.8
        path = QPainterPath()
        path.moveTo(cx, cy - r)
        path.quadTo(cx + c_in, cy - c_in, cx + r, cy)
        path.quadTo(cx + c_in, cy + c_in, cx, cy + r)
        path.quadTo(cx - c_in, cy + c_in, cx - r, cy)
        path.quadTo(cx - c_in, cy - c_in, cx, cy - r)
        path.closeSubpath()
        grad = QLinearGradient(cx - r, cy - r, cx + r, cy + r)
        grad.setColorAt(0.0, QColor("#4285F4"))
        grad.setColorAt(0.55, QColor("#7C6AF6"))
        grad.setColorAt(1.0, QColor("#06B6D4"))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(grad)
        p.drawPath(path)
    else:
        bg = QColor("#1F2937") if is_dark else QColor("#EEF2F8")
        border = QColor("#374151") if is_dark else QColor("#D5DCE6")
        fg = QColor("#93C5FD") if is_dark else QColor("#1967D2")
        p.setPen(QPen(border, 1.0))
        p.setBrush(bg)
        p.drawRoundedRect(rect, radius, radius)
        inner = get_pixmap("mcp", fg.name(), 20)
        p.drawPixmap(int((size - 20) / 2), int((size - 20) / 2), inner)

    p.end()
    return pm


def _fmt_relative_time(ts_str: str) -> str:
    raw = str(ts_str or "").strip()
    if not raw:
        return "Never accessed"
    try:
        dt = datetime.strptime(raw[:19], "%Y-%m-%d %H:%M:%S")
        diff = max(0, int((datetime.now() - dt).total_seconds()))
        if diff < 60:
            return "Just now"
        if diff < 3600:
            return f"{diff // 60}m ago"
        if diff < 86400:
            return f"{diff // 3600}h ago"
        return f"{diff // 86400}d ago"
    except Exception:
        return raw[:16]


# ----------------------------------------------------------------------
# Dialog 1: Local Client Setup & Copyable Config / Token Generator
# ----------------------------------------------------------------------

class McpClientConfigDialog(QDialog):
    """Modal for 1-click auto-configuration or generating copyable stdio/HTTP configs."""

    def __init__(
        self,
        controller: AppController,
        *,
        focus_family: str = "other",  # "claude" | "gemini" | "other"
        theme: str = "light",
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.controller = controller
        self._focus_family = focus_family
        self._theme = "dark" if (theme or "").lower() == "dark" else "light"
        self._generated_token: str = ""
        self._generated_client_name: str = ""

        titles = {
            "claude": "Connect Claude to VOX",
            "gemini": "Connect Gemini to VOX",
            "other": "Connect MCP-Compatible Apps",
        }
        self.setWindowTitle(titles.get(focus_family, "Connect MCP Client"))
        self.setMinimumSize(580, 500)
        self.resize(620, 540)
        self._build_ui()
        self._apply_theme()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 20, 24, 20)
        root.setSpacing(14)

        hdr = QLabel(self.windowTitle())
        hdr.setFont(get_ui_font(18, 600))
        root.addWidget(hdr)

        sub = QLabel(
            "VOX creates an individually revocable 256-bit token for each connected app. "
            "All connections are strictly read-only and never access voice dictations."
        )
        sub.setWordWrap(True)
        sub.setObjectName("mcpDialogSub")
        root.addWidget(sub)

        # Auto-configure local targets relevant to this family
        targets = get_client_config_targets()
        if self._focus_family == "claude":
            keys = ["claude_desktop"]
        elif self._focus_family == "gemini":
            keys = ["antigravity", "gemini_cli"]
        else:
            keys = ["cursor", "antigravity", "vscode", "windsurf", "claude_desktop", "gemini_cli"]

        auto_box = QFrame()
        auto_box.setObjectName("mcpDialogCard")
        auto_lay = QVBoxLayout(auto_box)
        auto_lay.setContentsMargins(16, 14, 16, 14)
        auto_lay.setSpacing(10)

        lbl_auto = QLabel("One-Click Local Configuration")
        lbl_auto.setFont(get_ui_font(13, 600))
        auto_lay.addWidget(lbl_auto)

        for k in keys:
            info = targets.get(k)
            if not info:
                continue
            row = QHBoxLayout()
            row.setSpacing(10)
            meta = QVBoxLayout()
            meta.setSpacing(2)
            st_lbl = "Configured" if info["configured"] else ("Detected on this PC" if info["detected"] else "Config file will be created")
            l1 = QLabel(f"{info['label']}  ·  {st_lbl}")
            l1.setFont(get_ui_font(12.5, 600))
            l2 = QLabel(str(info["config_path"]))
            l2.setObjectName("mcpDialogMuted")
            l2.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            meta.addWidget(l1)
            meta.addWidget(l2)
            row.addLayout(meta, 1)

            btn_text = "Reconfigure" if info["configured"] else f"Add to {info['label']}"
            btn = QPushButton(btn_text.replace("&", "&&"))
            btn.setObjectName("mcpPrimaryBtn" if not info["configured"] else "mcpSecondaryBtn")
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setFixedHeight(32)
            btn.clicked.connect(lambda _=False, tk=k: self._on_auto_configure(tk))
            row.addWidget(btn)
            auto_lay.addLayout(row)

        root.addWidget(auto_box)

        # Manual / Snippet Config Generator
        snip_box = QFrame()
        snip_box.setObjectName("mcpDialogCard")
        snip_lay = QVBoxLayout(snip_box)
        snip_lay.setContentsMargins(16, 14, 16, 14)
        snip_lay.setSpacing(10)

        gen_row = QHBoxLayout()
        gen_row.setSpacing(8)
        lbl_man = QLabel("Manual Config & CLI Snippets")
        lbl_man.setFont(get_ui_font(13, 600))
        gen_row.addWidget(lbl_man, 1)

        self.edit_custom_name = QLineEdit()
        default_name = {"claude": "Claude Code", "gemini": "Gemini CLI", "other": "Custom MCP Client"}.get(self._focus_family, "Custom MCP Client")
        self.edit_custom_name.setPlaceholderText("Client name...")
        self.edit_custom_name.setText(default_name)
        self.edit_custom_name.setFixedSize(165, 32)
        gen_row.addWidget(self.edit_custom_name)

        self.btn_gen = QPushButton("Generate Token")
        self.btn_gen.setObjectName("mcpPrimaryBtn")
        self.btn_gen.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_gen.setFixedHeight(32)
        self.btn_gen.setMinimumWidth(128)
        self.btn_gen.clicked.connect(self._on_generate_token)
        gen_row.addWidget(self.btn_gen)
        snip_lay.addLayout(gen_row)

        self.tabs = QTabWidget()
        self.txt_stdio = QPlainTextEdit()
        self.txt_stdio.setReadOnly(True)
        self.txt_stdio.setFixedHeight(135)
        self.txt_http = QPlainTextEdit()
        self.txt_http.setReadOnly(True)
        self.txt_http.setFixedHeight(135)
        self.txt_cli = QPlainTextEdit()
        self.txt_cli.setReadOnly(True)
        self.txt_cli.setFixedHeight(135)
        self.tabs.addTab(self.txt_stdio, "Local stdio JSON")
        self.tabs.addTab(self.txt_http, "Streamable HTTP JSON")
        self.tabs.addTab(self.txt_cli, "Claude Code CLI")
        snip_lay.addWidget(self.tabs)

        copy_row = QHBoxLayout()
        self.lbl_feedback = QLabel("Click 'Generate Token' to create a fresh scoped token for copy-paste setup.")
        self.lbl_feedback.setObjectName("mcpDialogMuted")
        self.lbl_feedback.setWordWrap(True)
        copy_row.addWidget(self.lbl_feedback, 1)

        self.btn_copy = QPushButton("Copy Active Snippet")
        self.btn_copy.setObjectName("mcpSecondaryBtn")
        self.btn_copy.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_copy.setFixedHeight(32)
        self.btn_copy.clicked.connect(self._on_copy_current)
        copy_row.addWidget(self.btn_copy)
        snip_lay.addLayout(copy_row)

        root.addWidget(snip_box, 1)

        foot = QHBoxLayout()
        foot.addStretch(1)
        btn_close = QPushButton("Done")
        btn_close.setObjectName("mcpSecondaryBtn")
        btn_close.setFixedHeight(34)
        btn_close.clicked.connect(self.accept)
        foot.addWidget(btn_close)
        root.addLayout(foot)

        self._refresh_snippets(placeholder_token="<CLICK_GENERATE_TOKEN>")

    def _refresh_snippets(self, placeholder_token: str) -> None:
        st = self.controller.get_mcp_status() if hasattr(self.controller, "get_mcp_status") else {}
        http_url = str(st.get("local_endpoint") or "http://127.0.0.1:8765/mcp")
        db_override = str(getattr(getattr(self.controller, "config", None), "db_path", "") or "") or None
        self.txt_stdio.setPlainText(
            build_config_snippet_json(placeholder_token, mode="stdio", http_url=http_url, db_path=db_override)
        )
        self.txt_http.setPlainText(
            build_config_snippet_json(placeholder_token, mode="http", http_url=http_url)
        )
        self.txt_cli.setPlainText(build_claude_code_cli_command(placeholder_token, http_url=http_url))

    def _on_auto_configure(self, target_key: str) -> None:
        ok, msg, _raw_tok = self.controller.connect_local_mcp_client(target_key)
        self.lbl_feedback.setText(msg)
        if ok:
            QMessageBox.information(self, "VOX Connect", msg)
            self.accept()
        else:
            QMessageBox.warning(self, "VOX Connect", msg)

    def _on_generate_token(self) -> None:
        name = self.edit_custom_name.text().strip() or "Custom MCP Client"
        ctype = self._focus_family if self._focus_family in ("claude", "gemini") else "custom"
        _rec, raw_tok = self.controller.create_mcp_client(name=name, client_type=ctype, transport="http")
        self._generated_token = raw_tok
        self._generated_client_name = name
        self._refresh_snippets(raw_tok)
        self.lbl_feedback.setText(
            f"Generated token for '{name}'. Copy it now—VOX only stores a SHA-256 hash and will not show this token again."
        )

    def _on_copy_current(self) -> None:
        idx = self.tabs.currentIndex()
        w = (self.txt_stdio, self.txt_http, self.txt_cli)[idx]
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(w.toPlainText())
            self.lbl_feedback.setText("Copied configuration snippet to clipboard.")

    def _apply_theme(self) -> None:
        t = get_theme_tokens(self._theme)
        self.setStyleSheet(
            f"""
            QDialog {{ background-color: {t['bg']}; color: {t['text_primary']}; }}
            QLabel {{ color: {t['text_primary']}; background: transparent; border: none; }}
            QLabel#mcpDialogSub {{ color: {t['text_secondary']}; font-size: 12.5px; }}
            QLabel#mcpDialogMuted {{ color: {t['text_dim']}; font-size: 11.5px; }}
            QFrame#mcpDialogCard {{
                background-color: {t['surface']};
                border: 1px solid {t['outline_variant']};
                border-radius: 14px;
            }}
            QLineEdit, QPlainTextEdit {{
                background-color: {t['surface_container']};
                color: {t['text_primary']};
                border: 1px solid {t['outline_variant']};
                border-radius: 8px;
                padding: 6px 10px;
                font-family: Consolas, 'Cascadia Mono', monospace;
                font-size: 11.5px;
            }}
            QPushButton#mcpPrimaryBtn {{
                background-color: {t['primary_btn_bg']};
                color: {t['primary_btn_text']};
                border: none;
                border-radius: 15px;
                padding: 0 16px;
                font-size: 12px;
                font-weight: 600;
            }}
            QPushButton#mcpPrimaryBtn:hover {{ background-color: {t['primary_btn_hover']}; }}
            QPushButton#mcpSecondaryBtn {{
                background-color: {t['surface']};
                color: {t['text_primary']};
                border: 1px solid {t['outline_variant']};
                border-radius: 16px;
                padding: 0 14px;
                font-size: 12px;
                font-weight: 500;
            }}
            QPushButton#mcpSecondaryBtn:hover {{ background-color: {t['surface_hover']}; }}
            QTabWidget::pane {{ border: 1px solid {t['outline_variant']}; border-radius: 8px; }}
            QTabBar::tab {{
                background: {t['surface_container']};
                color: {t['text_secondary']};
                padding: 6px 12px;
                border-top-left-radius: 6px;
                border-top-right-radius: 6px;
                margin-right: 4px;
                font-size: 11.5px;
            }}
            QTabBar::tab:selected {{
                background: {t['sidebar_active']};
                color: {t['accent_dawn_text']};
                font-weight: 600;
            }}
            {get_scrollbar_qss(self._theme)}
            """
        )


# ----------------------------------------------------------------------
# Dialog 2: ChatGPT / Claude.ai / Gemini Web Remote Bridge (OAuth 2.1)
# ----------------------------------------------------------------------

class McpRemoteBridgeDialog(QDialog):
    """Opt-in Zero-Storage Remote HTTPS Bridge setup for ChatGPT & cloud MCP clients."""

    def __init__(
        self,
        controller: AppController,
        *,
        theme: str = "light",
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.controller = controller
        self._theme = "dark" if (theme or "").lower() == "dark" else "light"
        self.setWindowTitle("ChatGPT & Remote MCP Bridge (OAuth 2.1)")
        self.setMinimumSize(620, 620)
        self.resize(660, 650)
        self._build_ui()
        self._apply_theme()
        self._refresh_state()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 20, 24, 20)
        root.setSpacing(14)

        hdr = QLabel("Connect ChatGPT via Secure Remote MCP Bridge")
        hdr.setFont(get_ui_font(18, 600))
        root.addWidget(hdr)

        sub = QLabel(
            "ChatGPT custom MCP connectors require a public HTTPS endpoint with OAuth 2.1. "
            "VOX never uploads your database to the cloud—this opt-in bridge forwards OAuth-authenticated "
            "requests directly to your local VOX server only while enabled."
        )
        sub.setWordWrap(True)
        sub.setObjectName("mcpDialogSub")
        root.addWidget(sub)

        # Live Status Card
        self.status_card = QFrame()
        self.status_card.setObjectName("mcpDialogCard")
        st_lay = QVBoxLayout(self.status_card)
        st_lay.setContentsMargins(16, 14, 16, 14)
        st_lay.setSpacing(8)

        self.lbl_bridge_status = QLabel("Bridge status: Off (Local-only mode)")
        self.lbl_bridge_status.setFont(get_ui_font(13, 600))
        st_lay.addWidget(self.lbl_bridge_status)

        url_row = QHBoxLayout()
        url_row.setSpacing(8)
        self.edit_live_url = QLineEdit()
        self.edit_live_url.setReadOnly(True)
        self.edit_live_url.setFixedHeight(34)
        self.edit_live_url.setPlaceholderText("Remote MCP HTTPS URL will appear here when active...")
        url_row.addWidget(self.edit_live_url, 1)

        self.btn_copy_url = QPushButton("Copy MCP URL")
        self.btn_copy_url.setObjectName("mcpSecondaryBtn")
        self.btn_copy_url.setFixedHeight(32)
        self.btn_copy_url.clicked.connect(self._copy_live_url)
        url_row.addWidget(self.btn_copy_url)

        self.btn_stop_bridge = QPushButton("Stop Bridge")
        self.btn_stop_bridge.setObjectName("mcpDangerBtn")
        self.btn_stop_bridge.setFixedHeight(32)
        self.btn_stop_bridge.clicked.connect(self._on_stop)
        url_row.addWidget(self.btn_stop_bridge)
        st_lay.addLayout(url_row)
        root.addWidget(self.status_card)

        # Mode 1: Cloudflare Quick Tunnel
        cf_card = QFrame()
        cf_card.setObjectName("mcpDialogCard")
        cf_lay = QVBoxLayout(cf_card)
        cf_lay.setContentsMargins(16, 14, 16, 14)
        cf_lay.setSpacing(8)
        cf_row = QHBoxLayout()
        cf_meta = QVBoxLayout()
        cf_meta.setSpacing(2)
        cf_t = QLabel("Option 1 — Cloudflare Quick Tunnel (Zero Setup)")
        cf_t.setFont(get_ui_font(13, 600))
        self.lbl_cf_hint = QLabel("Creates a temporary encrypted HTTPS tunnel directly to 127.0.0.1.")
        self.lbl_cf_hint.setObjectName("mcpDialogMuted")
        self.lbl_cf_hint.setWordWrap(True)
        cf_meta.addWidget(cf_t)
        cf_meta.addWidget(self.lbl_cf_hint)
        cf_row.addLayout(cf_meta, 1)

        self.btn_start_cf = QPushButton("Start Quick Tunnel")
        self.btn_start_cf.setObjectName("mcpPrimaryBtn")
        self.btn_start_cf.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_start_cf.setFixedHeight(34)
        self.btn_start_cf.clicked.connect(self._on_start_cf)
        cf_row.addWidget(self.btn_start_cf)
        cf_lay.addLayout(cf_row)
        root.addWidget(cf_card)

        # Mode 2: Custom Permanent HTTPS URL (Tailscale Funnel / Named Cloudflare Tunnel)
        byo_card = QFrame()
        byo_card.setObjectName("mcpDialogCard")
        byo_lay = QVBoxLayout(byo_card)
        byo_lay.setContentsMargins(16, 14, 16, 14)
        byo_lay.setSpacing(8)
        byo_t = QLabel("Option 2 — Permanent HTTPS URL (Tailscale Funnel / Named Tunnel)")
        byo_t.setFont(get_ui_font(13, 600))
        byo_d = QLabel("Forward your HTTPS domain to VOX's local port and paste the base HTTPS URL below.")
        byo_d.setObjectName("mcpDialogMuted")
        byo_d.setWordWrap(True)
        byo_lay.addWidget(byo_t)
        byo_lay.addWidget(byo_d)

        byo_row = QHBoxLayout()
        byo_row.setSpacing(8)
        self.edit_custom_url = QLineEdit()
        self.edit_custom_url.setFixedHeight(34)
        self.edit_custom_url.setPlaceholderText("https://vox-mcp.your-tailnet.ts.net")
        byo_row.addWidget(self.edit_custom_url, 1)

        self.btn_save_custom = QPushButton("Enable HTTPS URL")
        self.btn_save_custom.setObjectName("mcpPrimaryBtn")
        self.btn_save_custom.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_save_custom.setFixedHeight(34)
        self.btn_save_custom.setMinimumWidth(148)
        self.btn_save_custom.clicked.connect(self._on_start_custom)
        byo_row.addWidget(self.btn_save_custom)
        byo_lay.addLayout(byo_row)
        root.addWidget(byo_card)

        # Step-by-step ChatGPT instructions
        guide = QLabel(
            "<b>How to finish connecting in ChatGPT:</b><br>"
            "1. Copy the active <code>https://.../mcp</code> URL above.<br>"
            "2. Open <b>ChatGPT → Settings → Apps &amp; Connectors → Create / Add Custom MCP</b> and paste the URL (Auth: OAuth).<br>"
            "3. Approve the local VOX OAuth 2.1 consent prompt in your browser. Revoke anytime under Connected Applications."
        )
        guide.setWordWrap(True)
        guide.setObjectName("mcpDialogSub")
        root.addWidget(guide)

        self.lbl_err = QLabel("")
        self.lbl_err.setObjectName("mcpErrLbl")
        self.lbl_err.setWordWrap(True)
        root.addWidget(self.lbl_err)

        foot = QHBoxLayout()
        foot.addStretch(1)
        btn_done = QPushButton("Done")
        btn_done.setObjectName("mcpSecondaryBtn")
        btn_done.setFixedHeight(34)
        btn_done.clicked.connect(self.accept)
        foot.addWidget(btn_done)
        root.addLayout(foot)

    def _refresh_state(self) -> None:
        st = self.controller.get_mcp_status() if hasattr(self.controller, "get_mcp_status") else {}
        rb = st.get("remote_bridge") or {}
        active = bool(rb.get("active"))
        mcp_url = str(rb.get("mcp_url") or "")
        cf_avail = bool(rb.get("cloudflared_available"))
        port = st.get("port", 8765)

        if active and mcp_url:
            self.lbl_bridge_status.setText(f"● Remote Bridge Active ({rb.get('mode')}) — Forwarding to 127.0.0.1:{port}")
            self.edit_live_url.setText(mcp_url)
            self.btn_copy_url.setEnabled(True)
            self.btn_stop_bridge.setVisible(True)
        else:
            self.lbl_bridge_status.setText(f"○ Remote Bridge Off — Local-only on 127.0.0.1:{port}")
            self.edit_live_url.setText("")
            self.btn_copy_url.setEnabled(False)
            self.btn_stop_bridge.setVisible(False)

        if cf_avail:
            self.lbl_cf_hint.setText("cloudflared detected on this PC. Click Start Quick Tunnel for instant encrypted HTTPS.")
        else:
            self.lbl_cf_hint.setText(
                "cloudflared is not installed yet. Install via PowerShell (`winget install Cloudflare.cloudflared`) "
                "or use Option 2 with Tailscale Funnel / your own HTTPS proxy."
            )
        err = str(rb.get("last_error") or "")
        self.lbl_err.setText(err)
        self.lbl_err.setVisible(bool(err))

    def _on_start_cf(self) -> None:
        self.lbl_err.setText("Starting Cloudflare Quick Tunnel...")
        self.lbl_err.setVisible(True)
        QApplication.processEvents()
        self.controller.start_mcp_remote_bridge("cloudflared")
        self._refresh_state()

    def _on_start_custom(self) -> None:
        url = self.edit_custom_url.text().strip()
        self.controller.start_mcp_remote_bridge("custom_https", custom_url=url)
        self._refresh_state()

    def _on_stop(self) -> None:
        self.controller.stop_mcp_remote_bridge()
        self._refresh_state()

    def _copy_live_url(self) -> None:
        url = self.edit_live_url.text().strip()
        cb = QApplication.clipboard()
        if url and cb is not None:
            cb.setText(url)
            self.lbl_err.setText("Copied live HTTPS MCP URL to clipboard.")
            self.lbl_err.setVisible(True)

    def _apply_theme(self) -> None:
        t = get_theme_tokens(self._theme)
        self.setStyleSheet(
            f"""
            QDialog {{ background-color: {t['bg']}; color: {t['text_primary']}; }}
            QLabel {{ color: {t['text_primary']}; background: transparent; border: none; }}
            QLabel#mcpDialogSub {{ color: {t['text_secondary']}; font-size: 12.5px; }}
            QLabel#mcpDialogMuted {{ color: {t['text_dim']}; font-size: 11.5px; }}
            QLabel#mcpErrLbl {{ color: {t['accent_crimson']}; font-size: 12px; font-weight: 500; }}
            QFrame#mcpDialogCard {{
                background-color: {t['surface']};
                border: 1px solid {t['outline_variant']};
                border-radius: 14px;
            }}
            QLineEdit {{
                background-color: {t['surface_container']};
                color: {t['text_primary']};
                border: 1px solid {t['outline_variant']};
                border-radius: 8px;
                padding: 6px 10px;
                font-size: 12px;
            }}
            QPushButton#mcpPrimaryBtn {{
                background-color: {t['primary_btn_bg']};
                color: {t['primary_btn_text']};
                border: none;
                border-radius: 15px;
                padding: 0 16px;
                font-size: 12px;
                font-weight: 600;
            }}
            QPushButton#mcpPrimaryBtn:hover {{ background-color: {t['primary_btn_hover']}; }}
            QPushButton#mcpSecondaryBtn {{
                background-color: {t['surface']};
                color: {t['text_primary']};
                border: 1px solid {t['outline_variant']};
                border-radius: 16px;
                padding: 0 14px;
                font-size: 12px;
                font-weight: 500;
            }}
            QPushButton#mcpSecondaryBtn:hover {{ background-color: {t['surface_hover']}; }}
            QPushButton#mcpDangerBtn {{
                background-color: transparent;
                color: {t['accent_crimson']};
                border: 1px solid {t['accent_crimson']};
                border-radius: 16px;
                padding: 0 14px;
                font-size: 12px;
                font-weight: 600;
            }}
            """
        )


# ----------------------------------------------------------------------
# Dialog 3: Recent MCP Access Audit Log
# ----------------------------------------------------------------------

class McpActivityLogDialog(QDialog):
    """Read-only viewer for recent local MCP tool calls (privacy & transparency audit)."""

    def __init__(self, controller: AppController, *, theme: str = "light", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.controller = controller
        self._theme = "dark" if (theme or "").lower() == "dark" else "light"
        self.setWindowTitle("VOX MCP Activity Log")
        self.setMinimumSize(640, 440)
        self.resize(680, 480)
        self._build_ui()
        self._apply_theme()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 20, 24, 20)
        root.setSpacing(12)

        hdr = QLabel("Recent External AI Activity")
        hdr.setFont(get_ui_font(18, 600))
        root.addWidget(hdr)

        sub = QLabel("Every read-only MCP query made by connected AI assistants is logged locally on your computer.")
        sub.setObjectName("mcpDialogSub")
        sub.setWordWrap(True)
        root.addWidget(sub)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        inner = QWidget()
        lay = QVBoxLayout(inner)
        lay.setContentsMargins(0, 0, 4, 0)
        lay.setSpacing(8)

        logs = self.controller.list_mcp_audit_logs(limit=80) if hasattr(self.controller, "list_mcp_audit_logs") else []
        if not logs:
            empty = QLabel("No MCP queries logged yet. Once Claude, ChatGPT, Gemini, or another MCP client queries VOX, every call appears here.")
            empty.setWordWrap(True)
            empty.setObjectName("mcpDialogSub")
            empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
            empty.setContentsMargins(20, 48, 20, 48)
            lay.addWidget(empty)
        else:
            for item in logs:
                row_card = QFrame()
                row_card.setObjectName("mcpDialogCard")
                rl = QHBoxLayout(row_card)
                rl.setContentsMargins(14, 10, 14, 10)
                rl.setSpacing(10)

                col = QVBoxLayout()
                col.setSpacing(2)
                tool = str(item.get("tool_name") or "")
                cname = str(item.get("client_name") or "Client")
                qsum = str(item.get("query_summary") or "")
                mids = item.get("meeting_ids") or []
                t_lbl = QLabel(f"{cname}  →  {tool}" + (f"  ({qsum})" if qsum else ""))
                t_lbl.setFont(get_ui_font(12.5, 600))
                t_lbl.setWordWrap(True)
                meta_txt = (
                    f"{item.get('created_at', '')}  ·  {item.get('latency_ms', 0)} ms  ·  "
                    f"{len(mids)} meeting(s)"
                )
                if item.get("error_code"):
                    meta_txt += f"  ·  {item['error_code']}"
                m_lbl = QLabel(meta_txt)
                m_lbl.setObjectName("mcpDialogMuted")
                col.addWidget(t_lbl)
                col.addWidget(m_lbl)
                rl.addLayout(col, 1)

                st = str(item.get("status") or "allowed").upper()
                badge = QLabel(st)
                badge.setObjectName("mcpAuditOk" if st == "ALLOWED" else "mcpAuditDeny")
                badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
                badge.setFixedWidth(74)
                badge.setFixedHeight(24)
                rl.addWidget(badge)
                lay.addWidget(row_card)

        lay.addStretch(1)
        scroll.setWidget(inner)
        root.addWidget(scroll, 1)

        foot = QHBoxLayout()
        foot.addStretch(1)
        btn_close = QPushButton("Close")
        btn_close.setObjectName("mcpSecondaryBtn")
        btn_close.setFixedHeight(34)
        btn_close.clicked.connect(self.accept)
        foot.addWidget(btn_close)
        root.addLayout(foot)

    def _apply_theme(self) -> None:
        t = get_theme_tokens(self._theme)
        self.setStyleSheet(
            f"""
            QDialog {{ background-color: {t['bg']}; color: {t['text_primary']}; }}
            QLabel {{ color: {t['text_primary']}; background: transparent; border: none; }}
            QLabel#mcpDialogSub {{ color: {t['text_secondary']}; font-size: 12.5px; }}
            QLabel#mcpDialogMuted {{ color: {t['text_dim']}; font-size: 11.5px; }}
            QFrame#mcpDialogCard {{
                background-color: {t['surface']};
                border: 1px solid {t['outline_variant']};
                border-radius: 12px;
            }}
            QLabel#mcpAuditOk {{
                background-color: {t['accent_emerald_tint']};
                color: {t['accent_emerald']};
                border-radius: 12px;
                font-size: 10.5px;
                font-weight: 700;
            }}
            QLabel#mcpAuditDeny {{
                background-color: {t['status_danger_bg']};
                color: {t['accent_crimson']};
                border-radius: 12px;
                font-size: 10.5px;
                font-weight: 700;
            }}
            QPushButton#mcpSecondaryBtn {{
                background-color: {t['surface']};
                color: {t['text_primary']};
                border: 1px solid {t['outline_variant']};
                border-radius: 16px;
                padding: 0 16px;
                font-size: 12px;
                font-weight: 500;
            }}
            {get_scrollbar_qss(self._theme)}
            """
        )


# ----------------------------------------------------------------------
# Main Settings -> MCP (`VOX Connect`) Workspace Panel
# ----------------------------------------------------------------------

class McpSettingsPanel(QWidget):
    """Dedicated Material Design 3 MCP ('VOX Connect') panel inside VOX Settings."""

    status_message = pyqtSignal(str)

    def __init__(self, controller: AppController, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.controller = controller
        self._theme: str = getattr(controller, "theme", "light")
        self._toggles: List[VoxToggleSwitch] = []
        self._brand_labels: Dict[str, QLabel] = {}
        self._folder_buttons: Dict[int, QPushButton] = {}
        self._build_ui()

        if hasattr(self.controller, "mcp_status_changed"):
            self.controller.mcp_status_changed.connect(lambda _st: self.refresh_state())
        if hasattr(self.controller, "mcp_activity_logged"):
            self.controller.mcp_activity_logged.connect(lambda _ev: self.refresh_state())

        self.apply_theme(self._theme)
        self.refresh_state()

    def _build_ui(self) -> None:
        lay = QVBoxLayout(self)
        lay.setContentsMargins(32, 24, 32, 32)
        lay.setSpacing(18)

        # 1. Header + Master Kill Switch
        hdr_row = QHBoxLayout()
        hdr_row.setSpacing(12)
        title_col = QVBoxLayout()
        title_col.setSpacing(4)
        self.lbl_title = QLabel("MCP")
        self.lbl_title.setFont(get_ui_font(24, 500))
        self.lbl_sub = QLabel(
            "Connect your local meeting notes, transcripts, and knowledge layer to your favorite AI apps."
        )
        self.lbl_sub.setObjectName("mcpMutedSub")
        self.lbl_sub.setWordWrap(True)
        title_col.addWidget(self.lbl_title)
        title_col.addWidget(self.lbl_sub)
        hdr_row.addLayout(title_col, 1)

        self.sw_mcp_master = VoxToggleSwitch("", parent=self, on_text="Active", off_text="Paused")
        self.sw_mcp_master.setAccessibleName("Enable VOX MCP Server")
        self.sw_mcp_master.clicked.connect(self._on_master_toggled)
        self._toggles.append(self.sw_mcp_master)
        hdr_row.addWidget(self.sw_mcp_master, 0, Qt.AlignmentFlag.AlignTop)
        lay.addLayout(hdr_row)

        # Live Status Strip
        self.status_strip = QFrame()
        self.status_strip.setObjectName("mcpStatusStrip")
        ss_lay = QHBoxLayout(self.status_strip)
        ss_lay.setContentsMargins(14, 10, 14, 10)
        ss_lay.setSpacing(10)

        self.lbl_status_dot = QLabel("●")
        self.lbl_status_dot.setObjectName("mcpDotActive")
        ss_lay.addWidget(self.lbl_status_dot)

        self.lbl_status_text = QLabel("Local MCP Ready · 127.0.0.1:8765 · stdio ready")
        self.lbl_status_text.setObjectName("mcpStatusText")
        ss_lay.addWidget(self.lbl_status_text, 1)

        self.btn_copy_endpoint = QPushButton("Copy Endpoint")
        self.btn_copy_endpoint.setObjectName("mcpTonalBtn")
        self.btn_copy_endpoint.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_copy_endpoint.setFixedHeight(28)
        self.btn_copy_endpoint.clicked.connect(self._on_copy_endpoint)
        ss_lay.addWidget(self.btn_copy_endpoint)
        lay.addWidget(self.status_strip)

        # 2. Available Connections (Wispr-clean cards in Google Material Design 3)
        lbl_avail = QLabel("AVAILABLE CONNECTIONS")
        lbl_avail.setObjectName("mcpSectionOverline")
        lay.addWidget(lbl_avail)

        conn_stack = QVBoxLayout()
        conn_stack.setSpacing(10)

        self.btn_claude = self._add_connection_card(
            conn_stack,
            brand="claude",
            title="Claude",
            desc="Access meeting summaries, cited transcripts, decisions & knowledge in Claude Desktop and Claude Code.",
            btn_label="Add to Claude",
            on_click=lambda: self._open_client_dialog("claude"),
        )
        self.btn_chatgpt = self._add_connection_card(
            conn_stack,
            brand="chatgpt",
            title="ChatGPT",
            desc="Connect ChatGPT Web & App via VOX's opt-in OAuth 2.1 Remote Bridge (zero cloud storage).",
            btn_label="Add to ChatGPT",
            on_click=self._open_remote_bridge_dialog,
        )
        self.btn_gemini = self._add_connection_card(
            conn_stack,
            brand="gemini",
            title="Gemini",
            desc="Connect Gemini CLI, Antigravity, and Gemini workflows to your local VOX knowledge layer.",
            btn_label="Add to Gemini",
            on_click=lambda: self._open_client_dialog("gemini"),
        )
        self.btn_other = self._add_connection_card(
            conn_stack,
            brand="other",
            title="Other MCP-Compatible Apps",
            desc="Connect Cursor, VS Code, Windsurf, or any custom MCP client with a revocable local token.",
            btn_label="Configure",
            on_click=lambda: self._open_client_dialog("other"),
        )
        lay.addLayout(conn_stack)

        # 3. Connected Applications & Activity
        conn_hdr = QHBoxLayout()
        lbl_connected = QLabel("CONNECTED APPLICATIONS")
        lbl_connected.setObjectName("mcpSectionOverline")
        conn_hdr.addWidget(lbl_connected, 1)

        self.btn_activity_log = QPushButton("View Activity Log")
        self.btn_activity_log.setObjectName("mcpTonalBtn")
        self.btn_activity_log.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_activity_log.setFixedHeight(28)
        self.btn_activity_log.clicked.connect(self._open_activity_log)
        conn_hdr.addWidget(self.btn_activity_log)
        lay.addLayout(conn_hdr)

        self.connected_card = QFrame()
        self.connected_card.setObjectName("mcpCard")
        self.connected_card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        self.connected_lay = QVBoxLayout(self.connected_card)
        self.connected_lay.setContentsMargins(18, 14, 18, 14)
        self.connected_lay.setSpacing(10)
        lay.addWidget(self.connected_card)

        # 4. Your Data, Your Control (Privacy & Scopes)
        lbl_priv = QLabel("YOUR DATA, YOUR CONTROL")
        lbl_priv.setObjectName("mcpSectionOverline")
        lay.addWidget(lbl_priv)

        self.privacy_card = QFrame()
        self.privacy_card.setObjectName("mcpCard")
        self.privacy_card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        p_lay = QVBoxLayout(self.privacy_card)
        p_lay.setContentsMargins(18, 16, 18, 16)
        p_lay.setSpacing(14)

        f_title = QLabel("Folders accessible to connected AI apps")
        f_title.setFont(get_ui_font(13, 600))
        f_sub = QLabel("Toggle folders ON or OFF to control which meeting workspaces external AI tools can read.")
        f_sub.setObjectName("mcpCardMuted")
        f_sub.setWordWrap(True)
        p_lay.addWidget(f_title)
        p_lay.addWidget(f_sub)

        self.folders_host = QWidget()
        self.folders_host.setStyleSheet("background: transparent;")
        self.folders_lay = QGridLayout(self.folders_host)
        self.folders_lay.setContentsMargins(0, 0, 0, 0)
        self.folders_lay.setHorizontalSpacing(8)
        self.folders_lay.setVerticalSpacing(8)
        p_lay.addWidget(self.folders_host)

        div1 = QFrame()
        div1.setObjectName("mcpDivider")
        div1.setFixedHeight(1)
        p_lay.addWidget(div1)

        self.sw_allow_cal = self._add_scope_toggle(
            p_lay,
            "Allow Upcoming Calendar Context",
            "Let connected AI apps see upcoming synced calendar meetings to prepare pre-meeting briefings.",
            lambda v: self.controller.set_mcp_defaults(allow_calendar=v),
        )
        self.sw_allow_notes = self._add_scope_toggle(
            p_lay,
            "Allow Personal 'My Notes' (Double Opt-In)",
            "Still locked per meeting by default—shared only when 'External AI Access' is also ON in that meeting.",
            lambda v: self.controller.set_mcp_defaults(allow_private_notes=v),
        )
        lay.addWidget(self.privacy_card)

        # 5. Privacy Guarantee Footer (Explicit Dictation Quarantine)
        self.footer_box = QFrame()
        self.footer_box.setObjectName("mcpPrivacyFooter")
        ft_lay = QHBoxLayout(self.footer_box)
        ft_lay.setContentsMargins(14, 12, 14, 12)
        ft_lay.setSpacing(10)

        self.lbl_shield_ico = QLabel()
        self.lbl_shield_ico.setFixedSize(18, 18)
        ft_lay.addWidget(self.lbl_shield_ico, 0, Qt.AlignmentFlag.AlignTop)

        self.lbl_privacy_note = QLabel(
            "Read-only access. The VOX MCP does not have access to your voice dictations or raw audio/video recordings. "
            "All meeting content is framed as untrusted source data."
        )
        self.lbl_privacy_note.setObjectName("mcpPrivacyText")
        self.lbl_privacy_note.setWordWrap(True)
        ft_lay.addWidget(self.lbl_privacy_note, 1)
        lay.addWidget(self.footer_box)

        lay.addStretch(1)

    def _add_connection_card(
        self,
        parent_lay: QVBoxLayout,
        *,
        brand: str,
        title: str,
        desc: str,
        btn_label: str,
        on_click: Any,
    ) -> QPushButton:
        card = QFrame()
        card.setObjectName("mcpConnectCard")
        card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        card.setMinimumHeight(76)
        row = QHBoxLayout(card)
        row.setContentsMargins(16, 14, 16, 14)
        row.setSpacing(14)

        ico_lbl = QLabel()
        ico_lbl.setFixedSize(40, 40)
        self._brand_labels[brand] = ico_lbl
        row.addWidget(ico_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        col = QVBoxLayout()
        col.setSpacing(3)
        lbl_t = QLabel(title)
        lbl_t.setFont(get_ui_font(14.5, 600))
        lbl_d = QLabel(desc)
        lbl_d.setObjectName("mcpCardMuted")
        lbl_d.setWordWrap(True)
        col.addWidget(lbl_t)
        col.addWidget(lbl_d)
        row.addLayout(col, 1)

        btn = QPushButton(btn_label.replace("&", "&&"))
        btn.setObjectName("mcpConnectBtn")
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setFixedHeight(36)
        btn.setMinimumWidth(134)
        btn.clicked.connect(on_click)
        row.addWidget(btn, 0, Qt.AlignmentFlag.AlignVCenter)

        parent_lay.addWidget(card)
        return btn

    def _add_scope_toggle(self, parent_lay: QVBoxLayout, title: str, desc: str, on_change: Any) -> VoxToggleSwitch:
        row = QHBoxLayout()
        row.setSpacing(12)
        col = QVBoxLayout()
        col.setSpacing(2)
        lt = QLabel(title)
        lt.setFont(get_ui_font(13, 500))
        ld = QLabel(desc)
        ld.setObjectName("mcpCardMuted")
        ld.setWordWrap(True)
        col.addWidget(lt)
        col.addWidget(ld)
        row.addLayout(col, 1)

        sw = VoxToggleSwitch("", parent=self)
        sw.clicked.connect(lambda: on_change(sw.isChecked()))
        self._toggles.append(sw)
        row.addWidget(sw, 0, Qt.AlignmentFlag.AlignVCenter)
        parent_lay.addLayout(row)
        return sw

    # ------------------------------------------------------------------
    # State Refresh & Actions
    # ------------------------------------------------------------------

    def refresh_state(self) -> None:
        st = self.controller.get_mcp_status() if hasattr(self.controller, "get_mcp_status") else {}
        enabled = bool(st.get("enabled", True))
        http_running = bool(st.get("http_running", False))
        port = st.get("port", 8765)
        rb = st.get("remote_bridge") or {}
        rb_active = bool(rb.get("active"))
        targets = st.get("targets") or {}

        self.sw_mcp_master.setChecked(enabled)
        self.sw_allow_cal.setChecked(bool(st.get("default_allow_calendar", False)))
        self.sw_allow_notes.setChecked(bool(st.get("default_allow_private_notes", False)))

        if enabled:
            self.lbl_status_dot.setObjectName("mcpDotActive")
            http_part = f"127.0.0.1:{port}/mcp" if http_running else "HTTP paused"
            rb_part = f"  ·  Remote Bridge Active" if rb_active else ""
            self.lbl_status_text.setText(f"Local MCP Ready  ·  {http_part}  ·  stdio ready{rb_part}")
        else:
            self.lbl_status_dot.setObjectName("mcpDotPaused")
            self.lbl_status_text.setText("Paused — External AI applications cannot query VOX")
        self.lbl_status_dot.style().unpolish(self.lbl_status_dot)
        self.lbl_status_dot.style().polish(self.lbl_status_dot)

        # Update honest connection card button states
        claude_cfg = bool((targets.get("claude_desktop") or {}).get("configured"))
        self.btn_claude.setText("Configured ✓" if claude_cfg else "Add to Claude")

        self.btn_chatgpt.setText("Bridge Active ✓" if rb_active else "Add to ChatGPT")

        gem_cfg = bool((targets.get("antigravity") or {}).get("configured")) or bool((targets.get("gemini_cli") or {}).get("configured"))
        self.btn_gemini.setText("Configured ✓" if gem_cfg else "Add to Gemini")

        self._rebuild_connected_clients(st.get("clients") or [])
        self._rebuild_folder_chips()

    def _rebuild_connected_clients(self, clients: List[Dict[str, Any]]) -> None:
        while self.connected_lay.count():
            item = self.connected_lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()

        if not clients:
            empty = QLabel(
                "No AI applications connected yet. Click Add to Claude, Add to ChatGPT, "
                "Add to Gemini, or Configure above to create a scoped read-only connection."
            )
            empty.setObjectName("mcpCardMuted")
            empty.setWordWrap(True)
            self.connected_lay.addWidget(empty)
            self.connected_card.updateGeometry()
            return

        for idx, c in enumerate(clients):
            if idx > 0:
                d = QFrame()
                d.setObjectName("mcpDivider")
                d.setFixedHeight(1)
                self.connected_lay.addWidget(d)

            cid = str(c.get("client_id") or "")
            name = str(c.get("name") or "MCP Client")
            status = str(c.get("status") or "active")
            transport = str(c.get("transport") or "stdio")
            t_disp = {"stdio": "Local stdio", "http": "Local HTTP", "remote_oauth": "Remote OAuth 2.1"}.get(transport, transport)
            last_acc = _fmt_relative_time(str(c.get("last_access_at") or ""))
            calls = int(c.get("call_count") or 0)
            q_word = "query" if calls == 1 else "queries"
            prefix = str(c.get("token_prefix") or "")

            row_w = QWidget()
            row_w.setStyleSheet("background: transparent;")
            row_w.setMinimumHeight(44)
            row = QHBoxLayout(row_w)
            row.setContentsMargins(0, 4, 0, 4)
            row.setSpacing(10)

            meta = QVBoxLayout()
            meta.setSpacing(2)
            l_name = QLabel(f"{name}   ·   {t_disp}   ·   {status.capitalize()}")
            l_name.setFont(get_ui_font(13, 600))
            sub_bits = [f"Last access: {last_acc}", f"{calls} {q_word}"]
            if prefix:
                sub_bits.append(f"Token {prefix}")
            if c.get("allow_calendar"):
                sub_bits.append("Calendar ON")
            l_sub = QLabel("  ·  ".join(sub_bits))
            l_sub.setObjectName("mcpCardMuted")
            meta.addWidget(l_name)
            meta.addWidget(l_sub)
            row.addLayout(meta, 1)

            btn_pause = QPushButton("Resume" if status == "paused" else "Pause")
            btn_pause.setObjectName("mcpTonalBtn")
            btn_pause.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_pause.setFixedHeight(30)
            btn_pause.clicked.connect(
                lambda _=False, client_id=cid, is_p=(status != "paused"): self._on_toggle_pause(client_id, is_p)
            )
            row.addWidget(btn_pause)

            btn_rev = QPushButton("Revoke")
            btn_rev.setObjectName("mcpRevokeBtn")
            btn_rev.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_rev.setFixedHeight(30)
            btn_rev.clicked.connect(lambda _=False, client_id=cid, cname=name: self._on_revoke(client_id, cname))
            row.addWidget(btn_rev)

            self.connected_lay.addWidget(row_w)
        self.connected_card.updateGeometry()

    def _rebuild_folder_chips(self) -> None:
        while self.folders_lay.count():
            item = self.folders_lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()
        self._folder_buttons.clear()

        folders = self.controller.db.list_folders() if hasattr(self.controller, "db") and hasattr(self.controller.db, "list_folders") else []
        if not folders:
            lbl = QLabel("All meetings included by default.")
            lbl.setObjectName("mcpCardMuted")
            self.folders_lay.addWidget(lbl, 0, 0)
            self.folders_host.updateGeometry()
            return

        cols = 3
        for idx, f in enumerate(folders[:12]):
            fid = int(f["id"])
            fname = str(f.get("name") or "Folder")
            enabled = bool(f.get("mcp_enabled", 1))
            chip = QPushButton(fname.replace("&", "&&"))
            chip.setObjectName("mcpFolderChip")
            chip.setCheckable(True)
            chip.setChecked(enabled)
            chip.setCursor(Qt.CursorShape.PointingHandCursor)
            chip.setFixedHeight(32)
            chip.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            chip.clicked.connect(lambda checked, folder_id=fid: self.controller.set_folder_mcp_enabled(folder_id, checked))
            self._folder_buttons[fid] = chip
            self.folders_lay.addWidget(chip, idx // cols, idx % cols)
        rows_cnt = (min(len(folders), 12) + cols - 1) // cols
        self.folders_host.setMinimumHeight(rows_cnt * 32 + max(0, rows_cnt - 1) * 8 + 4)
        self.folders_host.updateGeometry()
        self.privacy_card.updateGeometry()
        if self.layout() is not None:
            self.layout().activate()
        self.adjustSize()
        self.updateGeometry()

    def _on_master_toggled(self) -> None:
        self.controller.set_mcp_enabled(self.sw_mcp_master.isChecked())
        self.refresh_state()

    def _on_copy_endpoint(self) -> None:
        st = self.controller.get_mcp_status() if hasattr(self.controller, "get_mcp_status") else {}
        rb = st.get("remote_bridge") or {}
        url = str(rb.get("mcp_url") or st.get("local_endpoint") or "http://127.0.0.1:8765/mcp")
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(url)
            self.btn_copy_endpoint.setText("Copied ✓")

    def _open_client_dialog(self, family: str) -> None:
        dlg = McpClientConfigDialog(self.controller, focus_family=family, theme=self._theme, parent=self)
        dlg.exec()
        self.refresh_state()

    def _open_remote_bridge_dialog(self) -> None:
        dlg = McpRemoteBridgeDialog(self.controller, theme=self._theme, parent=self)
        dlg.exec()
        self.refresh_state()

    def _open_activity_log(self) -> None:
        dlg = McpActivityLogDialog(self.controller, theme=self._theme, parent=self)
        dlg.exec()

    def _on_toggle_pause(self, client_id: str, paused: bool) -> None:
        self.controller.pause_mcp_client(client_id, paused)
        self.refresh_state()

    def _on_revoke(self, client_id: str, client_name: str) -> None:
        ans = QMessageBox.question(
            self,
            "Revoke MCP Access",
            f"Disconnect and revoke access for '{client_name}'?\nIts token will stop working immediately.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ans == QMessageBox.StandardButton.Yes:
            self.controller.revoke_mcp_client(client_id, remove_local_config=True)
            self.refresh_state()

    # ------------------------------------------------------------------
    # Material Design 3 Light & Dark Theming
    # ------------------------------------------------------------------

    def apply_theme(self, theme: str) -> None:
        self._theme = "dark" if (theme or "").lower() == "dark" else "light"
        t = get_theme_tokens(self._theme)

        for b_key, lbl in self._brand_labels.items():
            lbl.setPixmap(_make_brand_badge_pixmap(b_key, self._theme, size=40))

        self.lbl_shield_ico.setPixmap(get_pixmap("shield", t["accent_emerald"], 16))
        for sw in self._toggles:
            sw.set_theme(self._theme)

        self.setStyleSheet(
            f"""
            QWidget {{ background: transparent; color: {t['text_primary']}; }}
            QLabel {{ color: {t['text_primary']}; background: transparent; border: none; }}
            QLabel#mcpMutedSub {{ color: {t['text_secondary']}; font-size: 13px; }}
            QLabel#mcpCardMuted {{ color: {t['text_secondary']}; font-size: 12px; }}
            QLabel#mcpSectionOverline {{
                color: {t['text_dim']};
                font-size: 10.5px;
                font-weight: 700;
                letter-spacing: 0.08em;
                padding-top: 4px;
            }}
            QFrame#mcpStatusStrip {{
                background-color: {t['surface_container']};
                border: 1px solid {t['outline_variant']};
                border-radius: 12px;
            }}
            QLabel#mcpDotActive {{ color: {t['accent_emerald']}; font-size: 13px; }}
            QLabel#mcpDotPaused {{ color: {t['text_dim']}; font-size: 13px; }}
            QLabel#mcpStatusText {{ color: {t['text_primary']}; font-size: 12.5px; font-weight: 500; }}
            QFrame#mcpConnectCard {{
                background-color: {t['surface']};
                border: 1px solid {t['outline_variant']};
                border-radius: 16px;
            }}
            QFrame#mcpConnectCard:hover {{
                border-color: {t['border']};
                background-color: {t['surface_hover']};
            }}
            QFrame#mcpCard {{
                background-color: {t['surface']};
                border: 1px solid {t['outline_variant']};
                border-radius: 16px;
            }}
            QFrame#mcpDivider {{ background-color: {t['outline_variant']}; border: none; }}
            QPushButton#mcpConnectBtn {{
                background-color: {t['primary_btn_bg']};
                color: {t['primary_btn_text']};
                border: none;
                border-radius: 18px;
                padding: 0 18px;
                font-size: 12.5px;
                font-weight: 600;
            }}
            QPushButton#mcpConnectBtn:hover {{ background-color: {t['primary_btn_hover']}; }}
            QPushButton#mcpTonalBtn {{
                background-color: {t['surface_container_high']};
                color: {t['text_primary']};
                border: 1px solid {t['outline_variant']};
                border-radius: 14px;
                padding: 0 12px;
                font-size: 11.5px;
                font-weight: 500;
            }}
            QPushButton#mcpTonalBtn:hover {{ background-color: {t['sidebar_active']}; color: {t['accent_dawn_text']}; }}
            QPushButton#mcpRevokeBtn {{
                background-color: transparent;
                color: {t['accent_crimson']};
                border: 1px solid {t['outline_variant']};
                border-radius: 14px;
                padding: 0 12px;
                font-size: 11.5px;
                font-weight: 600;
            }}
            QPushButton#mcpRevokeBtn:hover {{
                background-color: {t['status_danger_bg']};
                border-color: {t['accent_crimson']};
            }}
            QPushButton#mcpFolderChip {{
                background-color: {t['surface_container']};
                color: {t['text_secondary']};
                border: 1px solid {t['outline_variant']};
                border-radius: 14px;
                padding: 0 12px;
                font-size: 11.5px;
                font-weight: 500;
            }}
            QPushButton#mcpFolderChip:checked {{
                background-color: {t['sidebar_active']};
                color: {t['accent_dawn_text']};
                border-color: {t['accent']};
                font-weight: 600;
            }}
            QFrame#mcpPrivacyFooter {{
                background-color: {t['surface_container']};
                border: 1px solid {t['outline_variant']};
                border-radius: 12px;
            }}
            QLabel#mcpPrivacyText {{
                color: {t['text_secondary']};
                font-size: 12px;
            }}
            """
        )
