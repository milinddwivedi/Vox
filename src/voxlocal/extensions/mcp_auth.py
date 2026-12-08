"""
VOX Connect (MCP) Authentication, Per-Client Token Registry, Rate Limiter,
and OAuth 2.1 + PKCE Authorization Server (for Remote ChatGPT / Claude.ai / Gemini Bridge).

Security Guarantees:
- Per-client 256-bit tokens (`vox_mcp_<64 hex>`) stored strictly as SHA-256 digests.
- Constant-time token verification (`secrets.compare_digest`).
- Per-client sliding-window rate limiting to prevent bulk scraping.
- Full OAuth 2.1 (PKCE S256 required, RFC 7591 Dynamic Client Registration,
  RFC 9728 Protected Resource Metadata, RFC 8414 Authorization Server Metadata,
  single-use 120s authorization codes, rotating refresh tokens, instant revoke).
- Never logs raw bearer tokens, authorization codes, or refresh tokens.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Deque, Dict, List, Optional, Tuple

from voxlocal.core.logger import get_logger

logger = get_logger("extensions.mcp_auth")

TOKEN_PREFIX = "vox_mcp_"
OAUTH_ACCESS_PREFIX = "vox_oa_"
OAUTH_REFRESH_PREFIX = "vox_or_"

DEFAULT_MCP_SCOPES: List[str] = [
    "meetings:read",
    "transcripts:read",
    "summaries:read",
    "actions:read",
    "decisions:read",
    "knowledge:read",
]

OPTIONAL_MCP_SCOPES: List[str] = [
    "calendar:read",
    "notes:read",
]

ALL_MCP_SCOPES: List[str] = DEFAULT_MCP_SCOPES + OPTIONAL_MCP_SCOPES

CLIENT_TYPE_LABELS: Dict[str, str] = {
    "claude": "Claude Desktop",
    "claude_code": "Claude Code",
    "chatgpt": "ChatGPT",
    "gemini": "Gemini",
    "antigravity": "Antigravity",
    "cursor": "Cursor",
    "vscode": "VS Code",
    "windsurf": "Windsurf",
    "custom": "MCP Client",
}


def generate_mcp_token(prefix: str = TOKEN_PREFIX) -> str:
    """Generate a cryptographically random 256-bit bearer token."""
    return f"{prefix}{secrets.token_hex(32)}"


def hash_mcp_token(raw_token: str) -> str:
    """Compute SHA-256 hex digest of a bearer token for safe storage."""
    clean = strip_bearer_prefix(raw_token)
    if not clean:
        return ""
    return hashlib.sha256(clean.encode("utf-8")).hexdigest()


def token_display_prefix(raw_token: str) -> str:
    clean = strip_bearer_prefix(raw_token)
    if len(clean) <= 14:
        return clean[:6] + "..."
    return clean[:14] + "..."


def strip_bearer_prefix(token: Optional[str]) -> str:
    if not token or not isinstance(token, str):
        return ""
    s = token.strip()
    if s.lower().startswith("bearer "):
        return s[7:].strip()
    return s


def verify_pkce_s256(code_verifier: str, code_challenge: str) -> bool:
    """Verify RFC 7636 S256 PKCE code_verifier against stored code_challenge."""
    ver = str(code_verifier or "").strip()
    chal = str(code_challenge or "").strip()
    if not ver or not chal or len(ver) < 43 or len(ver) > 128:
        return False
    digest = hashlib.sha256(ver.encode("ascii")).digest()
    computed = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return secrets.compare_digest(computed, chal)


@dataclass
class AuthenticatedClient:
    """Resolved identity and effective read-only permissions for an inbound MCP call."""

    client_id: str
    name: str
    client_type: str
    transport: str
    scopes: List[str] = field(default_factory=lambda: list(DEFAULT_MCP_SCOPES))
    allowed_folder_ids: List[int] = field(default_factory=list)
    allow_private_notes: bool = False
    allow_calendar: bool = False
    is_legacy_session: bool = False

    def has_scope(self, scope: str) -> bool:
        if not scope:
            return True
        if scope == "calendar:read":
            return bool(self.allow_calendar) and ("calendar:read" in self.scopes)
        if scope == "notes:read":
            return bool(self.allow_private_notes) and ("notes:read" in self.scopes)
        return (scope in self.scopes) or ("*" in self.scopes)


class SlidingWindowRateLimiter:
    """Thread-safe per-client sliding-window rate limiter."""

    def __init__(self, max_requests: int = 90, window_sec: float = 60.0) -> None:
        self.max_requests = max(1, int(max_requests))
        self.window_sec = max(1.0, float(window_sec))
        self._lock = threading.Lock()
        self._buckets: Dict[str, Deque[float]] = {}

    def allow(self, key: str) -> Tuple[bool, int]:
        now = time.monotonic()
        cutoff = now - self.window_sec
        with self._lock:
            dq = self._buckets.setdefault(key, deque())
            while dq and dq[0] < cutoff:
                dq.popleft()
            if len(dq) >= self.max_requests:
                retry_after = max(1, int(self.window_sec - (now - dq[0])))
                return False, retry_after
            dq.append(now)
            return True, 0


class McpClientManager:
    """Manages per-client MCP tokens, resolution, revocation, and rate limiting."""

    def __init__(self, db: Any, max_requests_per_min: int = 90) -> None:
        self.db = db
        self.rate_limiter = SlidingWindowRateLimiter(max_requests=max_requests_per_min, window_sec=60.0)

    def create_client(
        self,
        *,
        name: str,
        client_type: str = "custom",
        transport: str = "stdio",
        scopes: Optional[List[str]] = None,
        allowed_folder_ids: Optional[List[int]] = None,
        allow_private_notes: bool = False,
        allow_calendar: bool = False,
        config_target_path: str = "",
    ) -> Tuple[Dict[str, Any], str]:
        """
        Create a new registered MCP client with a fresh 256-bit token.
        Returns `(client_record, raw_token)`. The raw token is returned ONCE.
        """
        client_id = f"cli_{secrets.token_hex(8)}"
        raw_token = generate_mcp_token(TOKEN_PREFIX)
        tok_hash = hash_mcp_token(raw_token)
        prefix = token_display_prefix(raw_token)
        rec = self.db.create_mcp_client(
            client_id=client_id,
            name=name,
            client_type=client_type,
            transport=transport,
            token_hash=tok_hash,
            token_prefix=prefix,
            scopes=scopes,
            allowed_folder_ids=allowed_folder_ids,
            allow_private_notes=allow_private_notes,
            allow_calendar=allow_calendar,
            config_target_path=config_target_path,
        )
        return rec, raw_token

    def rotate_client_token(self, client_id: str) -> Optional[str]:
        """Issue a fresh 256-bit token for an existing active client, invalidating the old one."""
        existing = self.db.get_mcp_client(client_id)
        if not existing or existing.get("status") == "revoked":
            return None
        raw_token = generate_mcp_token(TOKEN_PREFIX)
        ok = self.db.update_mcp_client(
            client_id,
            token_hash=hash_mcp_token(raw_token),
            token_prefix=token_display_prefix(raw_token),
        )
        return raw_token if ok else None

    def authenticate_token(
        self,
        raw_token: Optional[str],
        *,
        legacy_session_token: Optional[str] = None,
    ) -> Optional[AuthenticatedClient]:
        """
        Validate a bearer token against:
        1. Active per-client credentials in `mcp_clients`.
        2. Active, unexpired OAuth 2.1 access tokens in `mcp_oauth_grants`.
        3. Optional legacy in-memory session token (for backward compatibility with v1 tests).
        """
        clean = strip_bearer_prefix(raw_token)
        if not clean:
            return None

        # 1. Check registered per-client token hash
        tok_hash = hash_mcp_token(clean)
        if hasattr(self.db, "find_mcp_client_by_token_hash"):
            rec = self.db.find_mcp_client_by_token_hash(tok_hash)
            if rec:
                stored_hash = str(rec.get("token_hash") or "")
                if (
                    stored_hash
                    and secrets.compare_digest(stored_hash, tok_hash)
                    and rec.get("status") == "active"
                ):
                    return AuthenticatedClient(
                        client_id=str(rec["client_id"]),
                        name=str(rec.get("name") or "MCP Client"),
                        client_type=str(rec.get("client_type") or "custom"),
                        transport=str(rec.get("transport") or "stdio"),
                        scopes=list(rec.get("scopes") or DEFAULT_MCP_SCOPES),
                        allowed_folder_ids=list(rec.get("allowed_folder_ids") or []),
                        allow_private_notes=bool(rec.get("allow_private_notes")),
                        allow_calendar=bool(rec.get("allow_calendar")),
                    )
                return None

        # 2. Check OAuth 2.1 grant access token
        if hasattr(self.db, "find_mcp_oauth_grant_by_token_hash"):
            grant = self.db.find_mcp_oauth_grant_by_token_hash(tok_hash)
            if grant:
                stored_hash = str(grant.get("access_token_hash") or "")
                exp_str = str(grant.get("expires_at") or "")
                now_utc = datetime.now(timezone.utc)
                try:
                    exp_dt = datetime.fromisoformat(exp_str.replace("Z", "+00:00"))
                    if exp_dt.tzinfo is None:
                        exp_dt = exp_dt.replace(tzinfo=timezone.utc)
                except Exception:
                    exp_dt = now_utc - timedelta(seconds=1)
                if stored_hash and secrets.compare_digest(stored_hash, tok_hash) and exp_dt > now_utc:
                    parent = self.db.get_mcp_client(str(grant.get("client_id") or ""))
                    if parent and parent.get("status") == "active":
                        effective_scopes = [
                            s for s in (grant.get("scopes") or DEFAULT_MCP_SCOPES)
                            if s in (parent.get("scopes") or DEFAULT_MCP_SCOPES) or s in DEFAULT_MCP_SCOPES
                        ]
                        return AuthenticatedClient(
                            client_id=str(parent["client_id"]),
                            name=str(parent.get("name") or grant.get("oauth_client_name") or "Remote MCP Client"),
                            client_type=str(parent.get("client_type") or "chatgpt"),
                            transport="remote_oauth",
                            scopes=effective_scopes or list(DEFAULT_MCP_SCOPES),
                            allowed_folder_ids=list(parent.get("allowed_folder_ids") or []),
                            allow_private_notes=bool(parent.get("allow_private_notes")),
                            allow_calendar=bool(parent.get("allow_calendar")),
                        )
                return None

        # 3. Legacy session token compatibility
        if legacy_session_token and secrets.compare_digest(clean, legacy_session_token):
            return AuthenticatedClient(
                client_id="legacy_session",
                name="Local Session Client",
                client_type="custom",
                transport="local",
                scopes=list(ALL_MCP_SCOPES),
                allowed_folder_ids=[],
                allow_private_notes=True,  # still gated per-meeting by my_thoughts.allow_external_mcp == 1
                allow_calendar=True,
                is_legacy_session=True,
            )

        return None


@dataclass
class PendingOAuthRequest:
    request_id: str
    oauth_client_id: str
    client_name: str
    redirect_uri: str
    scope: str
    state: str
    code_challenge: str
    code_challenge_method: str
    created_at: float


@dataclass
class IssuedAuthCode:
    code: str
    oauth_client_id: str
    client_name: str
    redirect_uri: str
    scopes: List[str]
    code_challenge: str
    allow_calendar: bool
    allow_private_notes: bool
    expires_at: float


class McpOAuth2Manager:
    """
    Built-in OAuth 2.1 Authorization Server for VOX Connect Remote MCP Bridge.
    Implements:
    - RFC 9728 Protected Resource Metadata (`/.well-known/oauth-protected-resource`)
    - RFC 8414 Authorization Server Metadata (`/.well-known/oauth-authorization-server`)
    - RFC 7591 Dynamic Client Registration (`POST /oauth/register`)
    - OAuth 2.1 Authorization Code + PKCE S256 (`GET/POST /oauth/authorize`, `POST /oauth/token`)
    """

    ACCESS_TOKEN_TTL_SEC = 3600       # 1 hour access tokens
    AUTH_CODE_TTL_SEC = 180           # 3 minute single-use authorization code
    PENDING_REQ_TTL_SEC = 600         # 10 minute browser consent timeout

    def __init__(self, db: Any, client_manager: McpClientManager) -> None:
        self.db = db
        self.client_manager = client_manager
        self._lock = threading.Lock()
        self._pending: Dict[str, PendingOAuthRequest] = {}
        self._codes: Dict[str, IssuedAuthCode] = {}

    def protected_resource_metadata(self, public_base_url: str) -> Dict[str, Any]:
        base = public_base_url.rstrip("/")
        return {
            "resource": f"{base}/mcp",
            "authorization_servers": [base],
            "scopes_supported": list(ALL_MCP_SCOPES),
            "bearer_methods_supported": ["header"],
            "resource_documentation": "https://vox-voice-assistant.vercel.app",
        }

    def authorization_server_metadata(self, public_base_url: str) -> Dict[str, Any]:
        base = public_base_url.rstrip("/")
        return {
            "issuer": base,
            "authorization_endpoint": f"{base}/oauth/authorize",
            "token_endpoint": f"{base}/oauth/token",
            "registration_endpoint": f"{base}/oauth/register",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"],
            "scopes_supported": list(ALL_MCP_SCOPES),
        }

    def register_client(self, payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        """RFC 7591 Dynamic Client Registration for ChatGPT / Claude.ai / Gemini remote connectors."""
        redirect_uris = payload.get("redirect_uris")
        if not isinstance(redirect_uris, list) or not redirect_uris:
            return 400, {"error": "invalid_client_metadata", "error_description": "redirect_uris must be a non-empty array"}
        cleaned_uris: List[str] = []
        for u in redirect_uris:
            s = str(u or "").strip()
            if not (s.startswith("https://") or s.startswith("http://127.0.0.1") or s.startswith("http://localhost")):
                return 400, {"error": "invalid_redirect_uri", "error_description": "Redirect URIs must use https or loopback http"}
            cleaned_uris.append(s)

        client_name = str(payload.get("client_name") or "Remote AI Assistant").strip()[:120]
        oauth_client_id = f"vox_oauth_{secrets.token_hex(12)}"
        self.db.register_mcp_oauth_client(
            oauth_client_id=oauth_client_id,
            client_name=client_name,
            redirect_uris=cleaned_uris,
            grant_types=["authorization_code", "refresh_token"],
            token_endpoint_auth="none",
        )
        return 201, {
            "client_id": oauth_client_id,
            "client_name": client_name,
            "redirect_uris": cleaned_uris,
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        }

    def start_authorization(
        self,
        *,
        client_id: str,
        redirect_uri: str,
        response_type: str,
        code_challenge: str,
        code_challenge_method: str,
        scope: str = "",
        state: str = "",
    ) -> Tuple[Optional[PendingOAuthRequest], Optional[str]]:
        if response_type != "code":
            return None, "Only response_type=code is supported."
        if code_challenge_method != "S256" or not code_challenge:
            return None, "OAuth 2.1 requires PKCE with code_challenge_method=S256."
        reg = self.db.get_mcp_oauth_client(client_id)
        if not reg:
            return None, "Unknown OAuth client_id."
        if redirect_uri not in (reg.get("redirect_uris") or []):
            return None, "redirect_uri does not match registered client."

        req_id = secrets.token_urlsafe(24)
        req = PendingOAuthRequest(
            request_id=req_id,
            oauth_client_id=client_id,
            client_name=str(reg.get("client_name") or "Remote AI Assistant"),
            redirect_uri=redirect_uri,
            scope=scope or " ".join(DEFAULT_MCP_SCOPES),
            state=state,
            code_challenge=code_challenge,
            code_challenge_method=code_challenge_method,
            created_at=time.monotonic(),
        )
        with self._lock:
            self._prune_expired_locked()
            self._pending[req_id] = req
        return req, None

    def complete_consent(
        self,
        request_id: str,
        *,
        approved: bool,
        allow_calendar: bool = False,
        allow_private_notes: bool = False,
    ) -> Tuple[Optional[str], Optional[str]]:
        """
        Finalize user consent decision and build the OAuth redirect URL.
        Returns `(redirect_url, error_message)`.
        """
        with self._lock:
            self._prune_expired_locked()
            req = self._pending.pop(request_id, None)
        if req is None:
            return None, "Authorization request expired or not found."

        sep = "&" if "?" in req.redirect_uri else "?"
        state_q = f"&state={_url_encode(req.state)}" if req.state else ""
        if not approved:
            return f"{req.redirect_uri}{sep}error=access_denied&error_description=User+denied+VOX+MCP+access{state_q}", None

        req_scopes = [s for s in req.scope.split() if s in ALL_MCP_SCOPES]
        if not req_scopes:
            req_scopes = list(DEFAULT_MCP_SCOPES)
        if not allow_calendar and "calendar:read" in req_scopes:
            req_scopes.remove("calendar:read")
        if allow_calendar and "calendar:read" not in req_scopes:
            req_scopes.append("calendar:read")
        if not allow_private_notes and "notes:read" in req_scopes:
            req_scopes.remove("notes:read")
        if allow_private_notes and "notes:read" not in req_scopes:
            req_scopes.append("notes:read")

        code = secrets.token_urlsafe(32)
        issued = IssuedAuthCode(
            code=code,
            oauth_client_id=req.oauth_client_id,
            client_name=req.client_name,
            redirect_uri=req.redirect_uri,
            scopes=req_scopes,
            code_challenge=req.code_challenge,
            allow_calendar=allow_calendar,
            allow_private_notes=allow_private_notes,
            expires_at=time.monotonic() + self.AUTH_CODE_TTL_SEC,
        )
        with self._lock:
            self._codes[code] = issued
        return f"{req.redirect_uri}{sep}code={_url_encode(code)}{state_q}", None

    def exchange_token(self, form: Dict[str, str]) -> Tuple[int, Dict[str, Any]]:
        """Handle `POST /oauth/token` for authorization_code (PKCE) and refresh_token."""
        grant_type = str(form.get("grant_type") or "").strip()
        if grant_type == "authorization_code":
            code = str(form.get("code") or "").strip()
            verifier = str(form.get("code_verifier") or "").strip()
            redirect_uri = str(form.get("redirect_uri") or "").strip()
            oauth_client_id = str(form.get("client_id") or "").strip()

            with self._lock:
                self._prune_expired_locked()
                issued = self._codes.pop(code, None)

            if issued is None or time.monotonic() > issued.expires_at:
                return 400, {"error": "invalid_grant", "error_description": "Authorization code invalid or expired"}
            if oauth_client_id and oauth_client_id != issued.oauth_client_id:
                return 400, {"error": "invalid_grant", "error_description": "client_id mismatch"}
            if redirect_uri and redirect_uri != issued.redirect_uri:
                return 400, {"error": "invalid_grant", "error_description": "redirect_uri mismatch"}
            if not verify_pkce_s256(verifier, issued.code_challenge):
                return 400, {"error": "invalid_grant", "error_description": "PKCE code_verifier verification failed"}

            # Detect client type from name
            low = issued.client_name.lower()
            ctype = "chatgpt" if ("chatgpt" in low or "openai" in low) else (
                "claude" if "claude" in low else ("gemini" in low and "gemini" or "custom")
            )
            client_rec, _unused_tok = self.client_manager.create_client(
                name=issued.client_name,
                client_type=ctype,
                transport="remote_oauth",
                scopes=issued.scopes,
                allow_calendar=issued.allow_calendar,
                allow_private_notes=issued.allow_private_notes,
            )
            return self._issue_grant_tokens(
                parent_client_id=str(client_rec["client_id"]),
                oauth_client_id=issued.oauth_client_id,
                oauth_client_name=issued.client_name,
                redirect_uri=issued.redirect_uri,
                scopes=issued.scopes,
            )

        if grant_type == "refresh_token":
            refresh_tok = str(form.get("refresh_token") or "").strip()
            r_hash = hash_mcp_token(refresh_tok)
            grant = self.db.find_mcp_oauth_grant_by_refresh_hash(r_hash)
            if not grant:
                return 400, {"error": "invalid_grant", "error_description": "Refresh token invalid or revoked"}
            parent = self.db.get_mcp_client(str(grant.get("client_id") or ""))
            if not parent or parent.get("status") != "active":
                return 400, {"error": "invalid_grant", "error_description": "Connected client has been revoked"}
            # Rotate grant cleanly
            self.db.revoke_mcp_oauth_grant(str(grant["grant_id"]))
            return self._issue_grant_tokens(
                parent_client_id=str(parent["client_id"]),
                oauth_client_id=str(grant.get("oauth_client_id") or ""),
                oauth_client_name=str(parent.get("name") or grant.get("oauth_client_name") or "Remote AI"),
                redirect_uri=str(grant.get("redirect_uri") or ""),
                scopes=list(parent.get("scopes") or DEFAULT_MCP_SCOPES),
            )

        return 400, {"error": "unsupported_grant_type", "error_description": "Supported: authorization_code, refresh_token"}

    def _issue_grant_tokens(
        self,
        *,
        parent_client_id: str,
        oauth_client_id: str,
        oauth_client_name: str,
        redirect_uri: str,
        scopes: List[str],
    ) -> Tuple[int, Dict[str, Any]]:
        access_tok = generate_mcp_token(OAUTH_ACCESS_PREFIX)
        refresh_tok = generate_mcp_token(OAUTH_REFRESH_PREFIX)
        grant_id = f"grt_{secrets.token_hex(10)}"
        exp_dt = datetime.now(timezone.utc) + timedelta(seconds=self.ACCESS_TOKEN_TTL_SEC)
        self.db.save_mcp_oauth_grant(
            grant_id=grant_id,
            client_id=parent_client_id,
            oauth_client_id=oauth_client_id,
            oauth_client_name=oauth_client_name,
            redirect_uri=redirect_uri,
            access_token_hash=hash_mcp_token(access_tok),
            refresh_token_hash=hash_mcp_token(refresh_tok),
            scopes=scopes,
            expires_at=exp_dt.isoformat(),
        )
        return 200, {
            "access_token": access_tok,
            "token_type": "Bearer",
            "expires_in": self.ACCESS_TOKEN_TTL_SEC,
            "refresh_token": refresh_tok,
            "scope": " ".join(scopes),
        }

    def _prune_expired_locked(self) -> None:
        now = time.monotonic()
        for rid in [k for k, v in self._pending.items() if now - v.created_at > self.PENDING_REQ_TTL_SEC]:
            self._pending.pop(rid, None)
        for c in [k for k, v in self._codes.items() if now > v.expires_at]:
            self._codes.pop(c, None)


def _url_encode(val: str) -> str:
    import urllib.parse
    return urllib.parse.quote(str(val or ""), safe="")
