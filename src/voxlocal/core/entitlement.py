"""
VOX Entitlement Engine & Feature Restriction Manager.

Consumes asymmetric Ed25519-signed entitlement tokens issued by the serverless backend,
verifies cryptographic signatures with embedded public key, stores cached credentials
via Windows DPAPI, enforces bounded 72-hour offline operation, and gates Pro functionality
without risking user data during subscription downgrades.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
import datetime
import json
import logging
import math
import os
from pathlib import Path
import sys
import threading
from typing import Any, Dict, List, Optional, Tuple

try:
    from cryptography.hazmat.primitives.asymmetric import ed25519 as _crypto_ed25519
    _HAS_CRYPTOGRAPHY = True
except ImportError:
    _HAS_CRYPTOGRAPHY = False

from voxlocal.calendar.auth_service import dpapi_decrypt, dpapi_encrypt
from voxlocal.core.ed25519_rfc8032 import (
    ed25519_public_key,
    ed25519_verify,
)
from voxlocal.core.logger import get_app_root, get_logger

logger = get_logger("entitlement")

# Default production Ed25519 public key (32-byte raw hex)
# Corresponds to DEFAULT_PUBLIC_KEY_HEX from api/_lib/token.js (private key in Vercel Secrets only)
DEFAULT_ENTITLEMENT_PUBLIC_KEY = "05de27f30f315a3eab09b1168993e32ce9b89b4c1fb596608c258ff302fb9e36"
DEFAULT_ENTITLEMENT_VERIFY_KEY = DEFAULT_ENTITLEMENT_PUBLIC_KEY  # Backward compatibility alias

MAX_OFFLINE_GRACE_HOURS = 72.0

FREE_DEFAULT_LIMITS = {
    "dictation_words_weekly": None,
    "meeting_minutes_weekly": None,
    "meeting_sessions_weekly": None,
    "meeting_session_cap_min": None,
    "ask_vox_queries_weekly": 0,
    "allow_meeting_overrun": True,
    "allow_ai_summary_and_ask": False,
    "trial_days": 10,
}

PRO_DEFAULT_LIMITS: Dict[str, Any] = {
    "dictation_words_weekly": None,
    "meeting_minutes_weekly": None,
    "meeting_sessions_weekly": None,
    "meeting_session_cap_min": None,
    "ask_vox_queries_weekly": None,
    "allow_meeting_overrun": True,
    "allow_ai_summary_and_ask": True,
    "trial_days": 10,
}

FREE_DEFAULT_FEATURES = [
    "dictation",
    "unlimited_words",
    "dual_track_recording",
    "unlimited_meetings",
    "meeting_transcription",
    "local_vocabulary",
    "grey_text_preview",
]

PRO_DEFAULT_FEATURES = [
    "dictation",
    "dual_track_recording",
    "meeting_summaries",
    "local_vocabulary",
    "grey_text_preview",
    "unlimited_words",
    "unlimited_meetings",
    "ask_vox_unlimited",
    "executive_export",
]


@dataclass
class EntitlementState:
    user_id: str = "default"
    plan_code: str = "free"               # "free", "trial_10d", "free_expired", "pro_monthly", "pro_annual"
    status: str = "active"                # "active", "past_due", "expired", "offline_grace", "trial"
    is_pro: bool = False
    enabled_features: List[str] = field(default_factory=lambda: list(FREE_DEFAULT_FEATURES))
    usage_limits: Dict[str, Any] = field(default_factory=lambda: dict(FREE_DEFAULT_LIMITS))
    period_start_utc: str = ""
    period_end_utc: str = ""
    last_verified_at_utc: str = ""
    offline_hours_remaining: float = MAX_OFFLINE_GRACE_HOURS
    is_offline_expired: bool = False
    trial_started_at_utc: str = ""
    trial_ends_at_utc: str = ""
    trial_active: bool = False
    trial_days_remaining: int = 0
    allow_ai_summary_and_ask: bool = False
    has_verified_token: bool = False
    max_seen_utc: str = ""


def normalize_public_key(key_input: str | bytes) -> bytes:
    """Normalizes public key from hex string, base64, raw bytes, or SPKI PEM to 32 bytes."""
    if isinstance(key_input, bytes):
        if len(key_input) == 32:
            return key_input
        try:
            key_input = key_input.decode("utf-8")
        except Exception:
            return key_input[-32:] if len(key_input) >= 32 else key_input

    key_str = str(key_input).strip()

    # Check for PEM formatting
    if "-----BEGIN PUBLIC KEY-----" in key_str:
        b64 = "".join(line.strip() for line in key_str.splitlines() if not line.startswith("-----"))
        try:
            der = base64.b64decode(b64)
            return der[-32:]
        except Exception:
            pass

    # Check for 64-character hex string
    if len(key_str) == 64:
        try:
            return bytes.fromhex(key_str)
        except ValueError:
            pass

    # Check for base64 / base64url string
    try:
        padded = key_str + "=" * ((4 - len(key_str) % 4) % 4)
        raw = base64.urlsafe_b64decode(padded)
        if len(raw) == 32:
            return raw
        if len(raw) == 44:  # SPKI DER (12 bytes prefix + 32 bytes raw key)
            return raw[-32:]
    except Exception:
        pass

    # Fallback derivation for arbitrary string seeds (e.g. testing)
    return ed25519_public_key(key_str.encode("utf-8"))


def verify_and_decode_entitlement_token(
    token: str,
    verify_key: str | bytes = DEFAULT_ENTITLEMENT_PUBLIC_KEY,
    expected_user_id: Optional[str] = None,
) -> Tuple[bool, Optional[Dict[str, Any]], str]:
    """
    Verify Ed25519 cryptographic signature and decode entitlement claims.
    Strictly rejects tampered tokens, mismatched signatures, or non-matching user IDs.
    """
    if not token or "." not in token:
        return False, None, "Invalid token format: missing delimiter"

    parts = token.strip().split(".")
    if len(parts) != 2:
        return False, None, "Invalid token structure: expected <payload>.<signature>"

    b64_payload, b64_sig = parts[0], parts[1]

    # Decode signature bytes
    rem_sig = len(b64_sig) % 4
    padded_sig = b64_sig + ("=" * (4 - rem_sig) if rem_sig else "")
    try:
        sig_bytes = base64.urlsafe_b64decode(padded_sig.encode("ascii"))
    except Exception as exc:
        return False, None, f"Malformed signature base64: {exc}"

    if len(sig_bytes) != 64:
        return False, None, f"Invalid signature length: {len(sig_bytes)} bytes (expected 64)"

    if verify_key == DEFAULT_ENTITLEMENT_PUBLIC_KEY:
        env_key = os.environ.get("VOX_ENTITLEMENT_PUBLIC_KEY", os.environ.get("VOX_ENTITLEMENT_VERIFY_KEY"))
        if env_key:
            verify_key = env_key

    pub_key_bytes = normalize_public_key(verify_key)

    # Verify signature over b64_payload bytes
    message_bytes = b64_payload.encode("ascii")
    is_valid = False

    if _HAS_CRYPTOGRAPHY:
        try:
            verifier = _crypto_ed25519.Ed25519PublicKey.from_public_bytes(pub_key_bytes)
            verifier.verify(sig_bytes, message_bytes)
            is_valid = True
        except Exception:
            is_valid = False
    else:
        is_valid = ed25519_verify(sig_bytes, message_bytes, pub_key_bytes)

    if not is_valid:
        return False, None, "Invalid Ed25519 entitlement token signature"

    # Decode payload
    rem_pay = len(b64_payload) % 4
    padded_pay = b64_payload + ("=" * (4 - rem_pay) if rem_pay else "")
    try:
        raw_json = base64.urlsafe_b64decode(padded_pay.encode("ascii")).decode("utf-8")
        payload = json.loads(raw_json)
    except Exception as exc:
        return False, None, f"Failed decoding payload JSON: {exc}"

    # Verify user_id isolation if expected_user_id is supplied
    if expected_user_id and payload.get("user_id"):
        if str(payload["user_id"]) != str(expected_user_id):
            return (
                False,
                None,
                f"Token belongs to user '{payload['user_id']}', not current user '{expected_user_id}'",
            )

    return True, payload, ""


MASTER_DEVELOPER_EMAILS = {
    "milinddwivedi0@gmail.com",
    "amar.vohra3@gmail.com",
    "hemanthwfx@gmail.com",
    "rumjhum.singh003@gmail.com",
}
MASTER_DEVELOPER_USER_IDS = {
    "50d9a219-b06d-4fe9-acb3-7e32bf7cec2f",
    "09039fd3-2e18-4aaf-a93b-fdd5ef9f0cc9",
    "029cf21a-9fd2-45a3-af3c-70d0fdea5002",
    "ccb6a5b7-246f-4050-832e-bf520c077dc2",
    "milinddwivedi0@gmail.com",
}


def is_master_developer(user_id: Optional[str] = None, email: Optional[str] = None) -> bool:
    """
    Check if the given user ID or email belongs to Founder (Milind) or an authorized
    corporate domain user of World Fashion Exchange (worldfashionexchange.com).
    Only exact emails, exact UUIDs, or exact @worldfashionexchange.com domain qualify.
    """
    if user_id and str(user_id).strip().lower() in MASTER_DEVELOPER_USER_IDS:
        return True
    if not email:
        return False
    em = str(email).strip().lower()
    if em in MASTER_DEVELOPER_EMAILS:
        return True
    if "@" in em and em.split("@", 1)[1] == "worldfashionexchange.com":
        return True
    return False


class EntitlementManager:
    """
    Manages local entitlement lifecycle, DPAPI-cached token storage,
    72-hour bounded offline grace, and feature query interfaces.
    """

    def __init__(
        self,
        cache_file: Optional[Path] = None,
        verify_key: str | bytes = DEFAULT_ENTITLEMENT_PUBLIC_KEY,
    ) -> None:
        self.lock = threading.RLock()
        # Security: only allow public-key env override in unfrozen dev/test builds
        env_key = (
            os.environ.get("VOX_ENTITLEMENT_PUBLIC_KEY", os.environ.get("VOX_ENTITLEMENT_VERIFY_KEY"))
            if not getattr(sys, "frozen", False)
            else None
        )
        self.verify_key = env_key if (env_key and verify_key == DEFAULT_ENTITLEMENT_PUBLIC_KEY) else verify_key

        if cache_file is None:
            root = get_app_root()
            self.cache_file = root / "data" / "entitlement.vault"
            self._use_system_clock_anchor = True
        else:
            self.cache_file = Path(cache_file)
            try:
                resolved_low = str(self.cache_file.resolve()).lower()
                local_app_low = os.environ.get("LOCALAPPDATA", "").strip().lower()
                is_temp_path = any(seg in resolved_low for seg in ("\\temp\\", "/temp/", "\\tmp\\", "/tmp/", "pytest"))
                in_local_vox = bool(local_app_low) and resolved_low.startswith(
                    str((Path(local_app_low) / "VOX").resolve()).lower()
                )
                self._use_system_clock_anchor = in_local_vox and not is_temp_path
            except Exception:
                self._use_system_clock_anchor = False

        self._active_user_id: str = "default"
        self._active_email: str = ""
        self._max_seen_utc: str = self._read_registry_clock_anchor() if self._use_system_clock_anchor else ""
        self._current_state = EntitlementState()
        self._load_cached_entitlement()

    @staticmethod
    def _parse_iso_utc(raw: Optional[str]) -> Optional[datetime.datetime]:
        s = (raw or "").strip()
        if not s:
            return None
        try:
            if s.endswith("Z"):
                s = s[:-1] + "+00:00"
            dt = datetime.datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.timezone.utc)
            return dt.astimezone(datetime.timezone.utc)
        except Exception:
            return None

    @staticmethod
    def _read_registry_clock_anchor() -> str:
        if os.name != "nt":
            return ""
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\VOXLocal", 0, winreg.KEY_READ) as key:
                val, _ = winreg.QueryValueEx(key, "ClockAnchor")
                return str(val or "").strip()
        except Exception:
            return ""

    @staticmethod
    def _write_registry_clock_anchor(iso_utc: str) -> None:
        if os.name != "nt" or not iso_utc:
            return
        try:
            import winreg
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\VOXLocal") as key:
                winreg.SetValueEx(key, "ClockAnchor", 0, winreg.REG_SZ, str(iso_utc))
        except Exception:
            pass

    def _record_clock_observation(self, *candidates: Optional[datetime.datetime]) -> datetime.datetime:
        best = self._parse_iso_utc(self._max_seen_utc)
        for cand in candidates:
            if cand is not None:
                c = cand.astimezone(datetime.timezone.utc) if cand.tzinfo else cand.replace(tzinfo=datetime.timezone.utc)
                if best is None or c > best:
                    best = c
        if best is None:
            best = datetime.datetime.now(datetime.timezone.utc)
        self._max_seen_utc = best.isoformat()
        if self._use_system_clock_anchor:
            self._write_registry_clock_anchor(self._max_seen_utc)
        return best

    def _is_clock_tampered(self, now_dt: Optional[datetime.datetime] = None) -> bool:
        now = now_dt or datetime.datetime.now(datetime.timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=datetime.timezone.utc)
        else:
            now = now.astimezone(datetime.timezone.utc)
        anchor = self._parse_iso_utc(self._max_seen_utc or self._current_state.max_seen_utc)
        if anchor is not None and (now - anchor).total_seconds() < -3600.0:
            return True
        last_ver = self._parse_iso_utc(self._current_state.last_verified_at_utc)
        if last_ver is not None and (now - last_ver).total_seconds() < -3600.0:
            return True
        return False

    def _load_cached_entitlement(self) -> None:
        with self.lock:
            if not self.cache_file.exists():
                self._current_state = EntitlementState(plan_code="free", is_pro=False)
                return

            try:
                encrypted_blob = self.cache_file.read_bytes()
                decrypted = dpapi_decrypt(encrypted_blob)
                data = json.loads(decrypted.decode("utf-8"))
                token = data.get("token", "")
                last_verified_str = data.get("last_verified_at_utc", "")
                if data.get("max_seen_utc"):
                    self._record_clock_observation(self._parse_iso_utc(data.get("max_seen_utc")))

                valid, payload, err = verify_and_decode_entitlement_token(token, self.verify_key)
                if not valid or not payload:
                    logger.warning("Cached entitlement signature invalid (%s); falling back to Free", err)
                    self._current_state = EntitlementState(plan_code="free", is_pro=False)
                    return

                self._apply_payload(payload, last_verified_str)
            except Exception as exc:
                logger.error("Error reading cached entitlement vault: %s", exc)
                self._current_state = EntitlementState(plan_code="free", is_pro=False)

    def _apply_payload(self, payload: Dict[str, Any], last_verified_str: str) -> None:
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        user_id = str(payload.get("user_id", "default"))
        plan = str(payload.get("plan_code", payload.get("plan", "free"))).lower()

        features_raw = payload.get("enabled_features")
        if features_raw is not None and isinstance(features_raw, list):
            features = list(features_raw)
        elif isinstance(payload.get("features"), dict):
            features = [k for k, v in payload["features"].items() if v]
        else:
            features = list(FREE_DEFAULT_FEATURES)

        limits_raw = payload.get("usage_limits", payload.get("limits", {}))
        limits = dict(limits_raw) if isinstance(limits_raw, dict) else dict(FREE_DEFAULT_LIMITS)

        exp_str = payload.get("expires_at_utc", "")
        if not exp_str and payload.get("exp"):
            try:
                exp_dt = datetime.datetime.fromtimestamp(int(payload["exp"]), tz=datetime.timezone.utc)
                exp_str = exp_dt.isoformat()
            except Exception:
                pass

        last_ver_dt = self._parse_iso_utc(last_verified_str) or now_utc
        server_now_dt = self._parse_iso_utc(payload.get("server_now_utc") or payload.get("issued_at_utc"))
        prior_anchor = self._parse_iso_utc(self._max_seen_utc)
        clock_tampered = bool(
            (prior_anchor is not None and (now_utc - prior_anchor).total_seconds() < -3600.0)
            or (now_utc - last_ver_dt).total_seconds() < -3600.0
        )
        max_dt = self._record_clock_observation(now_utc, last_ver_dt, server_now_dt)

        hours_since_online = (now_utc - last_ver_dt).total_seconds() / 3600.0
        if clock_tampered or hours_since_online < -1.0:
            logger.warning("System clock rollback detected (%.1f h). Revoking offline grace & AI trial.", hours_since_online)
            is_offline_exp = True
            offline_hours_rem = 0.0
        else:
            is_offline_exp = hours_since_online > MAX_OFFLINE_GRACE_HOURS
            offline_hours_rem = max(0.0, MAX_OFFLINE_GRACE_HOURS - hours_since_online)

        sub_expired = False
        exp_dt = self._parse_iso_utc(exp_str)
        if exp_dt is not None and now_utc > exp_dt:
            sub_expired = True

        is_pro = (plan in ("pro_monthly", "pro_annual", "pro")) and not sub_expired and not is_offline_exp and not clock_tampered

        trial_start_str = str(payload.get("trial_started_at") or payload.get("trial_started_at_utc") or "")
        trial_end_str = str(payload.get("trial_ends_at") or payload.get("trial_ends_at_utc") or "")
        trial_end_dt = self._parse_iso_utc(trial_end_str)
        if trial_end_dt is None:
            ts_dt = self._parse_iso_utc(trial_start_str)
            if ts_dt is not None:
                trial_end_dt = ts_dt + datetime.timedelta(days=10)
                trial_end_str = trial_end_dt.isoformat()

        trial_active = False
        trial_days_rem = 0
        if not is_pro and not clock_tampered and not is_offline_exp:
            if trial_end_dt is not None:
                trial_active = now_utc < trial_end_dt
                if trial_active:
                    trial_days_rem = max(1, int(math.ceil((trial_end_dt - now_utc).total_seconds() / 86400.0)))
            elif bool(payload.get("trial_active", False)):
                trial_active = True
                trial_days_rem = max(0, int(payload.get("trial_days_remaining", 10) or 0))

        allow_ai = bool(is_pro or trial_active)
        if not allow_ai:
            features = [f for f in features if f not in ("meeting_summaries", "ask_vox_unlimited", "executive_export")]
        elif is_pro:
            features = list(PRO_DEFAULT_FEATURES) if not features else features

        effective_plan = (
            ("free_expired" if (sub_expired or is_offline_exp or clock_tampered) else plan)
            if (is_pro or trial_active or plan in ("free_expired", "trial_10d"))
            else ("trial_10d" if trial_active else "free_expired")
        )
        status = (
            "expired"
            if (clock_tampered or sub_expired or is_offline_exp)
            else ("trial" if trial_active else ("offline_grace" if hours_since_online > 0 else "active"))
        )

        self._current_state = EntitlementState(
            user_id=user_id,
            plan_code=effective_plan if not is_pro else plan,
            status=status,
            is_pro=is_pro,
            enabled_features=features if allow_ai else list(FREE_DEFAULT_FEATURES),
            usage_limits=limits if allow_ai else dict(FREE_DEFAULT_LIMITS),
            period_start_utc=payload.get("period_start_utc", payload.get("issued_at_utc", "")),
            period_end_utc=exp_str,
            last_verified_at_utc=last_ver_dt.isoformat(),
            offline_hours_remaining=offline_hours_rem,
            is_offline_expired=is_offline_exp,
            trial_started_at_utc=trial_start_str,
            trial_ends_at_utc=trial_end_str,
            trial_active=trial_active,
            trial_days_remaining=trial_days_rem,
            allow_ai_summary_and_ask=allow_ai,
            has_verified_token=True,
            max_seen_utc=max_dt.isoformat(),
        )

    def is_offline_expired(self, now_dt: Optional[datetime.datetime] = None) -> bool:
        """Determines dynamically if offline grace (72 hours) has lapsed since last verified online timestamp."""
        with self.lock:
            if self._current_state.is_offline_expired:
                return True
            if self._current_state.offline_hours_remaining <= 0.0 and self._current_state.last_verified_at_utc:
                return True

            last_ver_str = self._current_state.last_verified_at_utc
            if not last_ver_str:
                return False

            now = now_dt or datetime.datetime.now(datetime.timezone.utc)
            if now.tzinfo is None:
                now = now.replace(tzinfo=datetime.timezone.utc)

            try:
                last_ver_dt = datetime.datetime.fromisoformat(last_ver_str)
                if last_ver_dt.tzinfo is None:
                    last_ver_dt = last_ver_dt.replace(tzinfo=datetime.timezone.utc)
                hours_offline = (now - last_ver_dt).total_seconds() / 3600.0
                if hours_offline < -1.0:
                    return True  # Clock tampering detected
                return hours_offline > MAX_OFFLINE_GRACE_HOURS
            except Exception:
                return False

    def is_subscription_expired(self, now_dt: Optional[datetime.datetime] = None) -> bool:
        """Checks dynamically if the subscription period has elapsed."""
        with self.lock:
            exp_str = self._current_state.period_end_utc
            if not exp_str:
                return False
            now = now_dt or datetime.datetime.now(datetime.timezone.utc)
            if now.tzinfo is None:
                now = now.replace(tzinfo=datetime.timezone.utc)
            try:
                exp_dt = datetime.datetime.fromisoformat(exp_str)
                if exp_dt.tzinfo is None:
                    exp_dt = exp_dt.replace(tzinfo=datetime.timezone.utc)
                return now > exp_dt
            except Exception:
                return False

    def set_user_context(
        self,
        user_id: Optional[str],
        email: Optional[str] = None,
        plan_code: Optional[str] = None,
    ) -> None:
        """Sets the active user ID and email context and validates current entitlement against it."""
        with self.lock:
            uid_clean = str(user_id).strip() if user_id is not None else ""
            em_clean = str(email).strip().lower() if email else ""
            norm_plan = str(plan_code).strip().lower() if plan_code else ""

            if not uid_clean or (uid_clean == "default" and not em_clean):
                self._active_user_id = "default"
                self._active_email = ""
                self._current_state = EntitlementState(
                    user_id="default",
                    plan_code="free",
                    is_pro=False,
                    enabled_features=list(FREE_DEFAULT_FEATURES),
                    usage_limits=dict(FREE_DEFAULT_LIMITS),
                )
                return

            self._active_user_id = uid_clean
            self._active_email = em_clean
            if is_master_developer(self._active_user_id, self._active_email):
                self._current_state = EntitlementState(
                    user_id=self._active_user_id,
                    plan_code="pro_annual",
                    status="active",
                    is_pro=True,
                    enabled_features=list(PRO_DEFAULT_FEATURES),
                    usage_limits=dict(PRO_DEFAULT_LIMITS),
                    last_verified_at_utc=datetime.datetime.now(datetime.timezone.utc).isoformat(),
                    offline_hours_remaining=MAX_OFFLINE_GRACE_HOURS,
                    is_offline_expired=False,
                    allow_ai_summary_and_ask=True,
                    has_verified_token=True,
                )
                logger.info("Master Developer / Pro context verified for %s / %s — full Pro access enabled", self._active_email, self._active_user_id)
                return
            # SECURITY: Never grant unsigned Pro or carry another user's cached state across accounts.
            # Pro or active 10-day Trial requires a verified Ed25519 entitlement token bound to this user_id.
            if self._current_state.user_id != self._active_user_id or not self._current_state.has_verified_token:
                logger.info(
                    "Resetting unsigned entitlement state for user %s (previous user=%s, was_pro=%s)",
                    self._active_user_id,
                    self._current_state.user_id,
                    self._current_state.is_pro,
                )
                self._current_state = EntitlementState(
                    user_id=self._active_user_id,
                    plan_code="free",
                    is_pro=False,
                    enabled_features=list(FREE_DEFAULT_FEATURES),
                    usage_limits=dict(FREE_DEFAULT_LIMITS),
                    trial_active=False,
                    trial_days_remaining=0,
                    allow_ai_summary_and_ask=False,
                    has_verified_token=False,
                )

    def is_pro(self, now_dt: Optional[datetime.datetime] = None) -> bool:
        """
        Dynamic Pro evaluation: True ONLY if:
        1. Base entitlement indicates Pro plan.
        2. Entitlement user_id matches active user context.
        3. Subscription is not expired.
        4. Offline grace period (72 hours) has not lapsed and no clock tampering detected.
        Or unconditionally True for verified Master Developer.
        """
        with self.lock:
            if is_master_developer(getattr(self, "_active_user_id", ""), getattr(self, "_active_email", "")):
                return True
            state = self._current_state
            if not state.is_pro:
                return False
            if state.plan_code not in ("pro_monthly", "pro_annual", "pro"):
                return False
            if self._active_user_id != "default" and state.user_id != "default":
                if state.user_id != self._active_user_id:
                    return False
            if self._is_clock_tampered(now_dt):
                return False
            if self.is_subscription_expired(now_dt):
                return False
            if self.is_offline_expired(now_dt):
                return False
            return True

    def is_trial_active(self, now_dt: Optional[datetime.datetime] = None) -> bool:
        """Return True ONLY when user has a verified 10-day Trial window that has not expired or rolled back."""
        with self.lock:
            if self.is_pro(now_dt):
                return False
            state = self._current_state
            if self._active_user_id in ("", "default", "guest-device") or not state.has_verified_token:
                return False
            if state.user_id not in ("", "default") and state.user_id != self._active_user_id:
                return False
            if self._is_clock_tampered(now_dt) or self.is_offline_expired(now_dt):
                return False
            now = now_dt or datetime.datetime.now(datetime.timezone.utc)
            if now.tzinfo is None:
                now = now.replace(tzinfo=datetime.timezone.utc)
            else:
                now = now.astimezone(datetime.timezone.utc)
            end_dt = self._parse_iso_utc(state.trial_ends_at_utc)
            if end_dt is not None:
                return now < end_dt
            return bool(state.trial_active)

    def trial_days_remaining(self, now_dt: Optional[datetime.datetime] = None) -> int:
        with self.lock:
            if self.is_pro(now_dt):
                return 0
            if not self.is_trial_active(now_dt):
                return 0
            now = now_dt or datetime.datetime.now(datetime.timezone.utc)
            if now.tzinfo is None:
                now = now.replace(tzinfo=datetime.timezone.utc)
            else:
                now = now.astimezone(datetime.timezone.utc)
            end_dt = self._parse_iso_utc(self._current_state.trial_ends_at_utc)
            if end_dt is not None:
                return max(1, int(math.ceil((end_dt - now).total_seconds() / 86400.0)))
            return max(0, int(self._current_state.trial_days_remaining or 0))

    def can_use_ai_summary_and_ask(
        self,
        signed_in: Optional[bool] = None,
        now_dt: Optional[datetime.datetime] = None,
    ) -> Tuple[bool, str, str]:
        """
        Evaluate whether AI Meeting Summary generation and Ask VOX are permitted.
        Returns: (allowed, reason_code, user_message)
          - reason_code in ('pro', 'trial_active', 'auth_required', 'trial_expired')
        """
        with self.lock:
            if is_master_developer(getattr(self, "_active_user_id", ""), getattr(self, "_active_email", "")):
                return True, "pro", ""
            is_guest = (signed_in is False) or (self._active_user_id in ("", "default", "guest-device"))
            if is_guest:
                return (
                    False,
                    "auth_required",
                    "Sign in with Google to activate your 10-day free trial of AI Meeting Summaries and Ask VOX. "
                    "Voice Typing and Meeting Recording & Transcription remain unlimited free.",
                )
            if self.is_pro(now_dt):
                return True, "pro", ""
            if self.is_trial_active(now_dt):
                return True, "trial_active", ""
            state = self._current_state
            now = now_dt or datetime.datetime.now(datetime.timezone.utc)
            if now.tzinfo is None:
                now = now.replace(tzinfo=datetime.timezone.utc)
            else:
                now = now.astimezone(datetime.timezone.utc)
            end_dt = self._parse_iso_utc(state.trial_ends_at_utc)
            pro_valid_but_offline = (
                state.has_verified_token
                and state.is_pro
                and not self.is_subscription_expired(now_dt)
                and self.is_offline_expired(now_dt)
                and not self._is_clock_tampered(now_dt)
            )
            trial_valid_but_offline = (
                state.has_verified_token
                and not state.is_pro
                and (end_dt is not None and now < end_dt)
                and self.is_offline_expired(now_dt)
                and not self._is_clock_tampered(now_dt)
            )
            if pro_valid_but_offline or trial_valid_but_offline:
                return (
                    False,
                    "offline_expired",
                    "Offline verification window expired. Connect to the internet to verify your VOX account status.",
                )
            return (
                False,
                "trial_expired",
                "Your 10-day free trial has ended. Voice Typing and Meeting Recording & Transcription remain unlimited free — "
                "upgrade to VOX Pro for AI Meeting Summaries and Ask VOX.",
            )

    def is_feature_enabled(self, feature_code: str) -> bool:
        """Evaluates whether a feature is permitted. AI summary/Ask VOX require active Trial or Pro."""
        with self.lock:
            if self.is_pro():
                return True
            if feature_code in ("meeting_summaries", "ask_vox", "ask_vox_unlimited", "ai_mom_summaries", "executive_export"):
                allowed, _, _ = self.can_use_ai_summary_and_ask()
                return allowed
            if feature_code in ("dictation", "unlimited_words", "dual_track_recording", "unlimited_meetings", "meeting_transcription"):
                return True
            return feature_code in self._current_state.enabled_features

    def get_effective_entitlement(self) -> Dict[str, Any]:
        """Returns standard dictionary representing dynamic effective plan, 10-day trial status, and limits."""
        with self.lock:
            if is_master_developer(getattr(self, "_active_user_id", ""), getattr(self, "_active_email", "")):
                return {
                    "user_id": self._active_user_id,
                    "plan": "pro_annual",
                    "plan_code": "pro_annual",
                    "plan_name": "VOX Pro",
                    "is_pro": True,
                    "trial_active": False,
                    "trial_days_remaining": 0,
                    "trial_started_at_utc": "",
                    "trial_ends_at_utc": "",
                    "allow_ai_summary_and_ask": True,
                    "status": "active",
                    "limits": {
                        "dictation_words_weekly": None,
                        "meeting_minutes_weekly": None,
                        "meeting_sessions_weekly": None,
                        "meeting_session_cap_min": None,
                        "ask_vox_queries_weekly": None,
                        "allow_meeting_overrun": True,
                        "allow_ai_summary_and_ask": True,
                    },
                    "features": list(PRO_DEFAULT_FEATURES),
                    "in_offline_grace": False,
                    "offline_hours_remaining": 999999.0,
                    "is_offline_expired": False,
                    "is_subscription_expired": False,
                    "last_verified_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                    "subscription_expires_at_utc": "2126-11-16T12:00:00Z",
                }
            state = self.get_state()
            pro_active = self.is_pro()
            trial_active = self.is_trial_active()
            days_rem = self.trial_days_remaining()
            allow_ai = bool(pro_active or trial_active)
            offline_exp = self.is_offline_expired() or self._is_clock_tampered()
            sub_exp = self.is_subscription_expired()

            hours_rem = state.offline_hours_remaining
            if state.last_verified_at_utc:
                try:
                    now = datetime.datetime.now(datetime.timezone.utc)
                    last_ver_dt = datetime.datetime.fromisoformat(state.last_verified_at_utc)
                    if last_ver_dt.tzinfo is None:
                        last_ver_dt = last_ver_dt.replace(tzinfo=datetime.timezone.utc)
                    elapsed = (now - last_ver_dt).total_seconds() / 3600.0
                    if elapsed < -1.0 or self._is_clock_tampered(now):
                        hours_rem = 0.0
                    elif elapsed <= 0.001:
                        hours_rem = MAX_OFFLINE_GRACE_HOURS
                    else:
                        hours_rem = max(0.0, round(MAX_OFFLINE_GRACE_HOURS - elapsed, 2))
                except Exception:
                    pass

            eff_limits = dict(PRO_DEFAULT_LIMITS) if pro_active else dict(FREE_DEFAULT_LIMITS)
            eff_limits["ask_vox_queries_weekly"] = None if allow_ai else 0
            eff_limits["allow_ai_summary_and_ask"] = allow_ai

            return {
                "user_id": state.user_id,
                "plan": state.plan_code if pro_active else ("trial_10d" if trial_active else "free"),
                "plan_code": state.plan_code if pro_active else ("trial_10d" if trial_active else "free_expired"),
                "plan_name": "VOX Pro" if pro_active else (f"VOX 10-Day Trial ({days_rem}d left)" if trial_active else "VOX Free"),
                "is_pro": pro_active,
                "trial_active": trial_active,
                "trial_days_remaining": days_rem,
                "trial_started_at_utc": state.trial_started_at_utc,
                "trial_ends_at_utc": state.trial_ends_at_utc,
                "allow_ai_summary_and_ask": allow_ai,
                "status": "expired" if (offline_exp or sub_exp) else ("trial" if trial_active else state.status),
                "limits": eff_limits,
                "features": state.enabled_features if allow_ai else list(FREE_DEFAULT_FEATURES),
                "in_offline_grace": state.status == "offline_grace" or (not offline_exp and hours_rem < MAX_OFFLINE_GRACE_HOURS and hours_rem > 0.0),
                "offline_hours_remaining": hours_rem,
                "is_offline_expired": offline_exp,
            }

    def save_entitlement_token(self, token: str, expected_user_id: Optional[str] = None) -> Tuple[bool, str]:
        """Validate, apply, and securely persist an entitlement token received from the backend."""
        with self.lock:
            valid_raw, payload_raw, _ = verify_and_decode_entitlement_token(token, self.verify_key, expected_user_id=None)
            if valid_raw and payload_raw and self._active_user_id != "default" and payload_raw.get("user_id") == "guest-device":
                return False, "Cannot overwrite authenticated user entitlement with guest-device token"

            target_user_id = expected_user_id or (self._active_user_id if self._active_user_id != "default" else None)
            valid, payload, err = verify_and_decode_entitlement_token(token, self.verify_key, expected_user_id=target_user_id)
            if not valid or not payload:
                return False, f"Entitlement verification failed: {err}"

            now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
            self._apply_payload(payload, now_iso)

            # Persist via DPAPI including monotonic clock anchor
            vault_data = json.dumps({
                "token": token,
                "last_verified_at_utc": now_iso,
                "max_seen_utc": self._current_state.max_seen_utc or now_iso,
            }).encode("utf-8")
            encrypted = dpapi_encrypt(vault_data, description="vox_entitlement_vault")
            self.cache_file.parent.mkdir(parents=True, exist_ok=True)
            self.cache_file.write_bytes(encrypted)

            logger.info(
                "Saved and applied entitlement token: plan=%s, is_pro=%s, trial_active=%s",
                self._current_state.plan_code,
                self._current_state.is_pro,
                self._current_state.trial_active,
            )
            return True, ""

    def get_state(self) -> EntitlementState:
        with self.lock:
            return self._current_state

    def clear_entitlement(self) -> None:
        """Called on user logout. Reverts to default Free entitlement while preserving all local SQLite data."""
        with self.lock:
            if self.cache_file.exists():
                try:
                    self.cache_file.unlink()
                except Exception:
                    pass
            self._active_user_id = "default"
            self._active_email = ""
            self._current_state = EntitlementState(
                user_id="default",
                plan_code="free",
                is_pro=False,
                enabled_features=list(FREE_DEFAULT_FEATURES),
                usage_limits=dict(FREE_DEFAULT_LIMITS),
            )
            logger.info("Entitlement cleared, reverted to Free mode")

    def revert_to_free(self) -> None:
        """Alias for clear_entitlement."""
        self.clear_entitlement()

    def save_token_to_vault(self, token: str) -> Tuple[bool, str]:
        """Alias for save_entitlement_token."""
        return self.save_entitlement_token(token)
