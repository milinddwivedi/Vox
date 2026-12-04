"""VOX Smart 2026 Pro Paywall & Upgrade Dialog."""

from __future__ import annotations

import datetime
import time
import urllib.parse
import webbrowser
from typing import Any, Optional

from PyQt6.QtCore import QSize, Qt, QUrl, pyqtSignal
from PyQt6.QtGui import QColor, QDesktopServices, QFont, QIcon, QPixmap
from PyQt6.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from voxlocal.core.logger import get_logger
from voxlocal.ui.icons import get_icon, get_pixmap
from voxlocal.ui.theme import (
    create_app_pixmap,
    get_dialog_stylesheet,
    get_theme_tokens,
    get_ui_font,
)

logger = get_logger("ui.pro_upgrade_dialog")

RAZORPAY_MONTHLY_LINK = "https://rzp.io/rzp/ugv7JBF2"
RAZORPAY_YEARLY_LINK = "https://rzp.io/rzp/fycKln1w"


class VoxProUpgradeDialog(QDialog):
    """
    Modern 2026-style Paywall & Pro Feature Upgrade Dialog for VOX.
    Features:
    - Context-aware trigger reasons (quota exhaustion, premium exports, Ask VOX queries).
    - Monthly vs. Annual plan cards with 33% discount highlighting.
    - Direct 1-click Razorpay checkout redirection.
    - Instant in-app Payment ID / License Key activation with DPAPI vault persistence.
    """

    upgraded = pyqtSignal(dict)  # Emitted when user upgrades / activates Pro

    def __init__(
        self,
        controller: Any,
        reason: str = "",
        theme: str = "light",
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.controller = controller
        self.reason_text = reason or "Unlock unlimited speech-to-text, meeting intelligence, and cross-meeting memory."
        self.current_theme = (theme or "light").lower()
        self.tokens = get_theme_tokens(self.current_theme)

        self.setWindowTitle("VOX Pro — Unlimited Intelligence")
        self.setMinimumSize(620, 680)
        self.resize(640, 740)
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowType.WindowContextHelpButtonHint)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)

        self._build_ui()
        t = self.tokens
        self.setStyleSheet(
            get_dialog_stylesheet(self.current_theme)
            + f"""
            QFrame#proAccountCard, QFrame#proReasonCard, QFrame#proSyncCard {{
                background-color: {t['surface_container']};
                border: 1px solid {t['outline_variant']};
                border-radius: 12px;
            }}
            QFrame#proFeaturesCard, QFrame#proMonthlyCard {{
                background-color: {t['surface']};
                border: 1px solid {t['outline_variant']};
                border-radius: 14px;
            }}
            QFrame#proAnnualCard {{
                background-color: {t['surface']};
                border: 2px solid {t['accent']};
                border-radius: 14px;
            }}
            QLabel {{
                border: none;
                background: transparent;
            }}
            """
        )

        if hasattr(self.controller, "entitlement_changed"):
            try:
                self.controller.entitlement_changed.connect(self._on_entitlement_changed)
            except Exception:
                pass
        if hasattr(self.controller, "auth_state_changed"):
            try:
                self.controller.auth_state_changed.connect(self._on_auth_state_changed_slot)
            except Exception:
                pass

    def _build_ui(self) -> None:
        t = self.tokens
        layout = QVBoxLayout(self)
        layout.setContentsMargins(26, 22, 26, 18)
        layout.setSpacing(12)

        # Header with Logo & Eyebrow Badge
        header_row = QHBoxLayout()
        header_row.setSpacing(14)

        logo_lbl = QLabel()
        logo_pix = create_app_pixmap(state="idle", size=48, theme=self.current_theme)
        logo_lbl.setPixmap(logo_pix)
        logo_lbl.setFixedSize(48, 48)
        header_row.addWidget(logo_lbl)

        header_text_lay = QVBoxLayout()
        header_text_lay.setSpacing(3)

        badge_row = QHBoxLayout()
        badge_lbl = QLabel("VOX PRO · UNLIMITED INTELLIGENCE")
        badge_lbl.setStyleSheet(
            f"background: {t['accent_dawn']}; color: {t['accent_dawn_text']}; "
            f"font-size: 10.5px; font-weight: 700; letter-spacing: 0.6px; "
            f"padding: 2px 10px; border-radius: 10px; min-height: 20px;"
        )
        badge_row.addWidget(badge_lbl)
        badge_row.addStretch()
        header_text_lay.addLayout(badge_row)

        headline_lbl = QLabel("Upgrade to VOX Pro")
        headline_lbl.setFont(get_ui_font(size_px=21, weight=600))
        headline_lbl.setStyleSheet(f"color: {t['text_primary']};")
        header_text_lay.addWidget(headline_lbl)

        header_row.addLayout(header_text_lay)
        header_row.addStretch()
        layout.addLayout(header_row)

        # User Account Context Card
        self.account_box = QFrame()
        self.account_box.setObjectName("proAccountCard")
        self.account_lay = QHBoxLayout(self.account_box)
        self.account_lay.setContentsMargins(14, 10, 14, 10)
        self.account_lay.setSpacing(10)

        self.lbl_user_icon = QLabel()
        self.lbl_user_icon.setFixedSize(28, 28)
        self.lbl_user_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.account_lay.addWidget(self.lbl_user_icon)

        self.lbl_user_info = QLabel("")
        self.lbl_user_info.setFont(get_ui_font(size_px=12, weight=500))
        self.lbl_user_info.setWordWrap(True)
        self.account_lay.addWidget(self.lbl_user_info, 1)

        self.btn_account_action = QPushButton("Sign In")
        self.btn_account_action.setObjectName("dawnBtn")
        self.btn_account_action.setFixedHeight(32)
        self.btn_account_action.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_account_action.clicked.connect(self._on_account_action_clicked)
        self.account_lay.addWidget(self.btn_account_action)

        self.btn_paste_auth = QPushButton("Paste URL")
        self.btn_paste_auth.setFixedHeight(32)
        self.btn_paste_auth.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_paste_auth.setToolTip("Paste browser authorization redirect URL if not redirected automatically")
        self.btn_paste_auth.clicked.connect(self._on_paste_auth_clicked)
        self.account_lay.addWidget(self.btn_paste_auth)

        layout.addWidget(self.account_box)
        self._refresh_user_account_bar()

        # Trigger Context / Notification Box
        if self.reason_text:
            reason_box = QFrame()
            reason_box.setObjectName("proReasonCard")
            reason_lay = QHBoxLayout(reason_box)
            reason_lay.setContentsMargins(14, 9, 14, 9)
            reason_lay.setSpacing(10)

            sparkle_lbl = QLabel()
            sparkle_lbl.setFixedSize(18, 18)
            sparkle_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            sparkle_lbl.setPixmap(get_pixmap("sparkles", t["accent"], 15))
            reason_lay.addWidget(sparkle_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

            self.reason_lbl = QLabel(self.reason_text)
            self.reason_lbl.setFont(get_ui_font(size_px=12, weight=500))
            self.reason_lbl.setStyleSheet(f"color: {t['text_secondary']};")
            self.reason_lbl.setWordWrap(True)
            reason_lay.addWidget(self.reason_lbl, 1)

            layout.addWidget(reason_box)

        # Feature Highlights Matrix (crisp vector icons, generous row breathing room)
        feats_frame = QFrame()
        feats_frame.setObjectName("proFeaturesCard")
        feats_lay = QVBoxLayout(feats_frame)
        feats_lay.setContentsMargins(16, 14, 16, 14)
        feats_lay.setSpacing(10)

        features = [
            ("sparkles", "Unlimited AI Meeting Summaries", "Executive MoM, decisions, action items, risks & follow-ups after your 10-day trial"),
            ("brain", "Unlimited Ask VOX Intelligence", "Cross-meeting conversational Q&A with grounded citations"),
            ("bolt", "Unlimited Voice Typing (Always Free)", "Fast offline dictation stays free forever on every account"),
            ("mic", "Unlimited Meeting Transcription (Always Free)", "Dual-track mic + system audio recording and transcripts remain free forever"),
            ("lock", "100% Local PC Privacy", "Zero audio uploads to cloud servers — runs offline on your machine"),
        ]

        for icon_name, title, desc in features:
            f_row = QHBoxLayout()
            f_row.setSpacing(12)

            ic_lbl = QLabel()
            ic_lbl.setFixedSize(28, 28)
            ic_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            ic_lbl.setPixmap(get_pixmap(icon_name, t["accent_dawn_text"], 14))
            ic_lbl.setStyleSheet(
                f"background-color: {t['accent_dawn']}; border-radius: 14px; border: none;"
            )
            f_row.addWidget(ic_lbl, 0, Qt.AlignmentFlag.AlignTop)

            tx_lay = QVBoxLayout()
            tx_lay.setSpacing(1)
            t_lbl = QLabel(title)
            t_lbl.setFont(get_ui_font(size_px=12.5, weight=600))
            t_lbl.setStyleSheet(f"color: {t['text_primary']};")
            tx_lay.addWidget(t_lbl)

            d_lbl = QLabel(desc)
            d_lbl.setFont(get_ui_font(size_px=11.5, weight=400))
            d_lbl.setStyleSheet(f"color: {t['text_muted']};")
            d_lbl.setWordWrap(True)
            tx_lay.addWidget(d_lbl)

            f_row.addLayout(tx_lay, 1)
            feats_lay.addLayout(f_row)

        layout.addWidget(feats_frame)

        # Plan Cards Side-by-Side (Monthly & Annual)
        plans_row = QHBoxLayout()
        plans_row.setSpacing(14)

        # Monthly Card
        self.card_monthly = QFrame()
        self.card_monthly.setObjectName("proMonthlyCard")
        m_lay = QVBoxLayout(self.card_monthly)
        m_lay.setContentsMargins(16, 14, 16, 14)
        m_lay.setSpacing(6)

        m_head = QLabel("VOX Pro Monthly")
        m_head.setFont(get_ui_font(size_px=13.5, weight=600))
        m_lay.addWidget(m_head)

        m_price = QLabel("₹199")
        m_price.setFont(get_ui_font(size_px=24, weight=700))
        m_price.setStyleSheet(f"color: {t['accent']};")
        m_sub = QLabel("per month, cancel anytime")
        m_sub.setFont(get_ui_font(size_px=11.5, weight=400))
        m_sub.setStyleSheet(f"color: {t['text_muted']};")
        m_lay.addWidget(m_price)
        m_lay.addWidget(m_sub)
        m_lay.addSpacing(4)

        self.btn_pay_monthly = QPushButton("Upgrade Monthly →")
        self.btn_pay_monthly.setFixedHeight(36)
        self.btn_pay_monthly.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_pay_monthly.setObjectName("dawnBtn")
        self.btn_pay_monthly.clicked.connect(self._open_monthly_checkout)
        m_lay.addWidget(self.btn_pay_monthly)
        plans_row.addWidget(self.card_monthly, 1)

        # Annual Card (Featured — scoped #proAnnualCard so border NEVER leaks to labels!)
        self.card_annual = QFrame()
        self.card_annual.setObjectName("proAnnualCard")
        a_lay = QVBoxLayout(self.card_annual)
        a_lay.setContentsMargins(16, 14, 16, 14)
        a_lay.setSpacing(6)

        a_top = QHBoxLayout()
        a_top.setSpacing(8)
        a_head = QLabel("VOX Pro Annual")
        a_head.setFont(get_ui_font(size_px=13.5, weight=600))
        a_top.addWidget(a_head)
        a_top.addStretch()
        a_badge = QLabel("SAVE 33%")
        a_badge.setStyleSheet(
            "background: #059669; color: #FFFFFF; font-size: 10px; font-weight: 700; "
            "padding: 2px 8px; border-radius: 9px; min-height: 18px;"
        )
        a_top.addWidget(a_badge)
        a_lay.addLayout(a_top)

        a_price = QLabel("₹1,599")
        a_price.setFont(get_ui_font(size_px=24, weight=700))
        a_price.setStyleSheet(f"color: {t['accent']};")
        a_sub = QLabel("per year (~₹133/month)")
        a_sub.setFont(get_ui_font(size_px=11.5, weight=400))
        a_sub.setStyleSheet(f"color: {t['text_muted']};")
        a_lay.addWidget(a_price)
        a_lay.addWidget(a_sub)
        a_lay.addSpacing(4)

        self.btn_pay_annual = QPushButton("Upgrade Annual →")
        self.btn_pay_annual.setFixedHeight(36)
        self.btn_pay_annual.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_pay_annual.setObjectName("primaryBtn")
        self.btn_pay_annual.clicked.connect(self._open_yearly_checkout)
        a_lay.addWidget(self.btn_pay_annual)
        plans_row.addWidget(self.card_annual, 1)

        layout.addLayout(plans_row)

        # Automatic Cloud Activation Card
        sync_box = QFrame()
        sync_box.setObjectName("proSyncCard")
        sync_lay = QHBoxLayout(sync_box)
        sync_lay.setContentsMargins(14, 10, 14, 10)
        sync_lay.setSpacing(12)

        sync_icon = QLabel()
        sync_icon.setFixedSize(22, 22)
        sync_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        sync_icon.setPixmap(get_pixmap("bolt", t["accent"], 15))
        sync_lay.addWidget(sync_icon, 0, Qt.AlignmentFlag.AlignVCenter)

        sync_txt_col = QVBoxLayout()
        sync_txt_col.setSpacing(2)
        sync_title = QLabel("Automatic Cloud Activation")
        sync_title.setFont(get_ui_font(size_px=12, weight=600))
        sync_title.setStyleSheet(f"color: {t['text_primary']};")
        sync_txt_col.addWidget(sync_title)

        sync_desc = QLabel("Activates automatically after checkout. Already paid? Refresh to sync immediately.")
        sync_desc.setFont(get_ui_font(size_px=11, weight=400))
        sync_desc.setStyleSheet(f"color: {t['text_secondary']};")
        sync_desc.setWordWrap(True)
        sync_txt_col.addWidget(sync_desc)

        self.lbl_act_status = QLabel("")
        self.lbl_act_status.setFont(get_ui_font(size_px=11, weight=600))
        self.lbl_act_status.setVisible(False)
        self.lbl_act_status.setWordWrap(True)
        sync_txt_col.addWidget(self.lbl_act_status)
        sync_lay.addLayout(sync_txt_col, 1)

        self.btn_sync = QPushButton(" Refresh Status")
        self.btn_sync.setIcon(get_icon("refresh", t["text_secondary"], 13))
        self.btn_sync.setIconSize(QSize(13, 13))
        self.btn_sync.setFixedHeight(32)
        self.btn_sync.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_sync.clicked.connect(self._on_sync_clicked)
        sync_lay.addWidget(self.btn_sync, 0, Qt.AlignmentFlag.AlignVCenter)

        layout.addWidget(sync_box)

        # Footer Actions (Maybe Later)
        footer_row = QHBoxLayout()
        footer_row.addStretch()

        self.btn_close = QPushButton("Maybe Later")
        self.btn_close.setObjectName("ghostBtn")
        self.btn_close.setFixedHeight(32)
        self.btn_close.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_close.clicked.connect(self.reject)
        footer_row.addWidget(self.btn_close)

        footer_row.addStretch()
        layout.addLayout(footer_row)

    def _refresh_user_account_bar(self) -> None:
        if not hasattr(self, "lbl_user_info"):
            return
        try:
            status = self.controller.get_account_status() if hasattr(self.controller, "get_account_status") else {}
        except Exception:
            status = {}
        if not isinstance(status, dict):
            status = {}
        is_signed_in = bool(status.get("signed_in"))
        email = status.get("email") or ""
        name = status.get("name") or "User"
        is_pro = bool(status.get("is_pro", False))
        plan_name = status.get("plan_name", "VOX Free")
        t = self.tokens

        if is_signed_in:
            if is_pro:
                self.lbl_user_icon.setPixmap(get_pixmap("crown", t["status_success"], 15))
                self.lbl_user_icon.setStyleSheet(
                    f"background-color: {t['status_success_bg']}; border-radius: 14px; border: none;"
                )
                self.lbl_user_info.setText(
                    f"<b>{name}</b> ({email})<br>"
                    f"<span style='color: {t['status_success_text']}; font-weight: 600;'>{plan_name} Active — Unlimited Access</span>"
                )
                self.btn_account_action.setText("Switch Account")
                self.btn_account_action.setEnabled(True)
                if hasattr(self, "btn_paste_auth"):
                    self.btn_paste_auth.setVisible(False)
            else:
                self.lbl_user_icon.setPixmap(get_pixmap("user", t["accent_dawn_text"], 15))
                self.lbl_user_icon.setStyleSheet(
                    f"background-color: {t['accent_dawn']}; border-radius: 14px; border: none;"
                )
                self.lbl_user_info.setText(
                    f"<b>{name}</b> ({email})<br>"
                    f"<span style='color: {t['text_muted']};'>Current Plan: {plan_name} · Account linked</span>"
                )
                self.btn_account_action.setText("Switch Account")
                self.btn_account_action.setEnabled(True)
                if hasattr(self, "btn_paste_auth"):
                    self.btn_paste_auth.setVisible(False)
        else:
            self.lbl_user_icon.setPixmap(get_pixmap("alert", t["status_warning"], 15))
            self.lbl_user_icon.setStyleSheet(
                f"background-color: {t['status_warning_bg']}; border-radius: 14px; border: none;"
            )
            self.lbl_user_info.setText(
                "<b>Guest Session (Not Signed In)</b><br>"
                f"<span style='color: {t['status_warning_text']};'>Sign in with Google so your subscription links to your account.</span>"
            )
            self.btn_account_action.setText("Sign In with Google")
            self.btn_account_action.setEnabled(True)
            if hasattr(self, "btn_paste_auth"):
                self.btn_paste_auth.setVisible(True)

    def _on_paste_auth_clicked(self) -> None:
        from PyQt6.QtWidgets import QInputDialog, QLineEdit
        url, ok = QInputDialog.getText(
            self,
            "Complete Sign-In",
            "Paste the redirect URL or access token from your browser:\n(e.g. http://localhost:3000/#access_token=...)",
            QLineEdit.EchoMode.Normal,
            "",
        )
        if ok and url.strip():
            if hasattr(self.controller, "complete_login_from_url"):
                success, msg = self.controller.complete_login_from_url(url.strip())
                self._show_status(msg, is_error=not success)
                self._refresh_user_account_bar()
            else:
                self._show_status("Manual login helper unavailable.", is_error=True)

    def _on_account_action_clicked(self) -> None:
        if hasattr(self.controller, "login_with_google"):
            self._show_status("Opening browser for Google sign-in...", is_error=False)
            self.controller.login_with_google(callback=lambda ok, msg: self._refresh_user_account_bar())

    def _open_checkout_url(self, url: str) -> None:
        """Safely open checkout link in the default browser without opening duplicate tabs, enforcing authentication."""
        try:
            status = self.controller.get_account_status() if hasattr(self.controller, "get_account_status") else {}
        except Exception:
            status = {}
        if not isinstance(status, dict):
            status = {}
        if not status.get("signed_in"):
            self._show_status("Please sign in with Google first so your VOX Pro subscription is securely linked to your account.", is_error=True)
            self._on_account_action_clicked()
            return

        if status.get("is_pro"):
            self._show_status("You already have VOX Pro active! All features are unlocked.", is_error=False)
            return

        now = time.monotonic()
        if now - getattr(self, "_last_checkout_open_time", 0.0) < 2.0:
            logger.info("Ignoring duplicate rapid checkout click within 2.0s")
            return
        self._last_checkout_open_time = now

        email = status.get("email") or ""
        name = status.get("name") or ""
        user_id = status.get("user_id") or ""
        checkout_url = url
        params = []
        if email:
            params.append(f"prefill[email]={urllib.parse.quote(email)}")
        if name:
            params.append(f"prefill[name]={urllib.parse.quote(name)}")
        if user_id:
            params.append(f"notes[user_id]={urllib.parse.quote(user_id)}")
        if params:
            separator = "&" if "?" in url else "?"
            checkout_url = f"{url}{separator}{'&'.join(params)}"

        logger.info("Opening Razorpay checkout link for %s: %s", email, checkout_url)
        try:
            # Open URL directly in default browser once
            webbrowser.open(checkout_url, new=2)
        except Exception as exc:
            logger.warning("webbrowser.open failed: %s, falling back to QDesktopServices", exc)
            try:
                QDesktopServices.openUrl(QUrl(checkout_url))
            except Exception as q_exc:
                logger.error("Failed to open checkout url: %s", q_exc)

    def _open_monthly_checkout(self) -> None:
        self._open_checkout_url(RAZORPAY_MONTHLY_LINK)

    def _open_yearly_checkout(self) -> None:
        self._open_checkout_url(RAZORPAY_YEARLY_LINK)

    def _on_sync_clicked(self) -> None:
        """Trigger cloud entitlement synchronization and verify active subscription."""
        # 1. Immediate check if controller is already Pro
        ent = getattr(self.controller, "entitlement", None)
        if ent and hasattr(ent, "get_state"):
            state = ent.get_state()
            if getattr(state, "is_pro", False):
                self._show_status("VOX Pro is active! Enjoy unlimited intelligence.", is_error=False)
                eff = ent.get_effective_entitlement() if hasattr(ent, "get_effective_entitlement") else {"is_pro": True}
                if not isinstance(eff, dict):
                    eff = {"is_pro": True}
                self.upgraded.emit(eff)
                self.btn_sync.setEnabled(False)
                return

        # 2. Trigger cloud sync via controller
        if hasattr(self.controller, "sync_entitlements_with_cloud"):
            self._show_status("Synchronizing with VOX Cloud... Please wait.", is_error=False)
            try:
                self.controller.sync_entitlements_with_cloud()
            except Exception as exc:
                logger.warning("Cloud sync error: %s", exc)
                self._show_status(f"Sync error: {exc}", is_error=True)
                return

            # Re-check state if updated synchronously
            if ent and hasattr(ent, "get_state") and getattr(ent.get_state(), "is_pro", False):
                self._show_status("VOX Pro is active! Enjoy unlimited intelligence.", is_error=False)
                eff = ent.get_effective_entitlement() if hasattr(ent, "get_effective_entitlement") else {"is_pro": True}
                if not isinstance(eff, dict):
                    eff = {"is_pro": True}
                self.upgraded.emit(eff)
                self.btn_sync.setEnabled(False)
            else:
                self._show_status(
                    "Checking cloud status... If checkout just finished, please wait a few seconds and click Refresh again.",
                    is_error=False,
                )
        else:
            self._show_status("Synchronization service unavailable.", is_error=True)

    def _on_auth_state_changed_slot(self, *_args) -> None:
        try:
            self._refresh_user_account_bar()
        except RuntimeError:
            pass

    def _on_entitlement_changed(self, ent_dict: dict) -> None:
        """Handle incoming entitlement update from background cloud sync."""
        if ent_dict and ent_dict.get("is_pro"):
            self._show_status("VOX Pro is active! Enjoy unlimited intelligence.", is_error=False)
            self.upgraded.emit(ent_dict)
            if hasattr(self, "btn_sync"):
                self.btn_sync.setEnabled(False)

    def _show_status(self, text: str, is_error: bool = False) -> None:
        self.lbl_act_status.setText(text)
        color = self.tokens["accent_crimson"] if is_error else self.tokens["accent_emerald"]
        self.lbl_act_status.setStyleSheet(f"color: {color}; font-size: 11px; font-weight: 600;")
        self.lbl_act_status.setVisible(True)
