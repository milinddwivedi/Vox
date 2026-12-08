"""
VOX Connect — Authenticated Local Streamable HTTP MCP Server + Built-In OAuth 2.1 Server.

Binds strictly to `127.0.0.1:<port>` (never `0.0.0.0`), enforcing:
- MCP Streamable HTTP (`2025-06-18` / `2025-03-26`) on `POST /mcp` & `DELETE /mcp`
- DNS-rebinding `Host` allowlist & `Origin` CSRF validation
- Fail-closed Bearer auth with RFC 9728 `WWW-Authenticate` discovery header on 401
- Built-in OAuth 2.1 + PKCE S256 + RFC 7591 Dynamic Client Registration for opt-in
  Remote HTTPS Bridge (ChatGPT Web/App, Claude.ai Web, Gemini Web)
- Calm Material Design 3 local browser consent UI on `GET /oauth/authorize`
"""

from __future__ import annotations

import html
import json
import secrets
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, Optional, Set

from voxlocal.core.logger import get_logger
from voxlocal.extensions.mcp_server import VoxMcpServer

logger = get_logger("extensions.mcp_http")

ALLOWED_REMOTE_ORIGINS: Set[str] = {
    "https://chatgpt.com",
    "https://chat.openai.com",
    "https://claude.ai",
    "https://gemini.google.com",
}


def _render_oauth_consent_html(
    *,
    request_id: str,
    client_name: str,
    default_calendar: bool = False,
    default_notes: bool = False,
) -> str:
    safe_name = html.escape(client_name or "Remote AI Assistant")
    safe_rid = html.escape(request_id)
    cal_chk = "checked" if default_calendar else ""
    notes_chk = "checked" if default_notes else ""
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Connect {safe_name} to VOX</title>
  <style>
    :root {{ color-scheme: light dark; }}
    body {{
      margin: 0; min-height: 100vh; display: flex; align-items: center; justify-content: center;
      font-family: 'Segoe UI', -apple-system, BlinkMacSystemFont, Roboto, sans-serif;
      background: #F6F8FC; color: #1F1F1F; padding: 20px;
    }}
    @media (prefers-color-scheme: dark) {{
      body {{ background: #131314; color: #E3E3E3; }}
      .card {{ background: #1E1F20 !important; border-color: #333537 !important; }}
      .pill {{ background: #282A2C !important; color: #C4C7C5 !important; }}
      .privacy {{ background: #1A2421 !important; border-color: #29463B !important; color: #A8DAB5 !important; }}
      .btn-deny {{ background: #282A2C !important; color: #E3E3E3 !important; border-color: #444746 !important; }}
    }}
    .card {{
      width: 100%; max-width: 460px; background: #FFFFFF; border: 1px solid #E0E3EB;
      border-radius: 24px; padding: 32px; box-shadow: 0 12px 32px rgba(0,0,0,0.08);
    }}
    .badge {{
      display: inline-flex; align-items: center; gap: 8px; padding: 6px 12px;
      border-radius: 999px; background: #E8F0FE; color: #1967D2; font-size: 12px; font-weight: 600;
      margin-bottom: 16px;
    }}
    h1 {{ font-size: 22px; font-weight: 600; margin: 0 0 8px; }}
    p.sub {{ font-size: 14px; color: #5F6368; margin: 0 0 20px; line-height: 1.5; }}
    .scope-list {{ list-style: none; padding: 0; margin: 0 0 18px; }}
    .scope-list li {{
      font-size: 13.5px; padding: 8px 12px; border-radius: 10px; background: #F8FAFD;
      margin-bottom: 6px; border: 1px solid #EDF0F5;
    }}
    @media (prefers-color-scheme: dark) {{
      .scope-list li {{ background: #282A2C; border-color: #3C4043; }}
      p.sub {{ color: #9AA0A6; }}
    }}
    .opt {{
      display: flex; align-items: center; gap: 10px; font-size: 13px; margin: 10px 0;
      cursor: pointer; user-select: none;
    }}
    .privacy {{
      background: #E6F4EA; border: 1px solid #CEEAD6; color: #137333;
      border-radius: 12px; padding: 12px 14px; font-size: 12.5px; line-height: 1.45; margin: 18px 0 22px;
    }}
    .actions {{ display: flex; gap: 10px; justify-content: flex-end; }}
    button {{
      border-radius: 999px; padding: 10px 20px; font-size: 14px; font-weight: 600; cursor: pointer;
    }}
    .btn-deny {{ background: #FFFFFF; color: #3C4043; border: 1px solid #DADCE0; }}
    .btn-allow {{ background: #1A73E8; color: #FFFFFF; border: none; }}
    .btn-allow:hover {{ background: #1557B0; }}
  </style>
</head>
<body>
  <div class="card">
    <div class="badge">VOX Connect · Local-First MCP</div>
    <h1>Allow {safe_name}?</h1>
    <p class="sub"><strong>{safe_name}</strong> is requesting <strong>read-only</strong> access to your local VOX meeting knowledge layer on this computer.</p>
    <ul class="scope-list">
      <li>✓ Search meetings, summaries, decisions &amp; action items</li>
      <li>✓ Search &amp; read cited transcript excerpts with timestamps</li>
      <li>✓ Query cross-meeting knowledge &amp; participant history</li>
    </ul>
    <form method="POST" action="/oauth/authorize">
      <input type="hidden" name="request_id" value="{safe_rid}">
      <label class="opt">
        <input type="checkbox" name="allow_calendar" value="1" {cal_chk}>
        <span>Include upcoming calendar meetings for prep</span>
      </label>
      <label class="opt">
        <input type="checkbox" name="allow_private_notes" value="1" {notes_chk}>
        <span>Allow personal &ldquo;My Notes&rdquo; (only on meetings where External AI Access is ON)</span>
      </label>
      <div class="privacy">
        <strong>Privacy Guarantee:</strong> Read-only access. VOX MCP <strong>never</strong> shares your personal voice dictations or raw audio/video recordings. You can revoke access anytime in VOX Settings → MCP.
      </div>
      <div class="actions">
        <button class="btn-deny" type="submit" name="decision" value="deny">Deny</button>
        <button class="btn-allow" type="submit" name="decision" value="approve">Approve Access</button>
      </div>
    </form>
  </div>
</body>
</html>"""


class VoxMcpHttpServer:
    """
    Threaded loopback Streamable HTTP + OAuth 2.1 server hosting `VoxMcpServer`.
    Binds strictly to `127.0.0.1` and supports opt-in remote tunnel hostnames cleanly.
    """

    def __init__(
        self,
        mcp_server: VoxMcpServer,
        *,
        preferred_port: int = 8765,
        default_allow_calendar_fn: Optional[Callable[[], bool]] = None,
        default_allow_notes_fn: Optional[Callable[[], bool]] = None,
    ) -> None:
        self.mcp_server = mcp_server
        self.preferred_port = int(preferred_port or 8765)
        self._default_allow_calendar_fn = default_allow_calendar_fn
        self._default_allow_notes_fn = default_allow_notes_fn
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._port: int = 0
        self._lock = threading.RLock()
        self._sessions: Set[str] = set()
        self._remote_public_url: str = ""
        self._remote_bridge_enabled: bool = False

    @property
    def is_running(self) -> bool:
        return self._httpd is not None and self._thread is not None and self._thread.is_alive()

    @property
    def port(self) -> int:
        return self._port

    @property
    def local_endpoint_url(self) -> str:
        p = self._port or self.preferred_port
        return f"http://127.0.0.1:{p}/mcp"

    @property
    def remote_endpoint_url(self) -> str:
        with self._lock:
            if self._remote_bridge_enabled and self._remote_public_url:
                return f"{self._remote_public_url.rstrip('/')}/mcp"
            return ""

    def set_remote_bridge(self, enabled: bool, public_base_url: str = "") -> None:
        clean = str(public_base_url or "").strip().rstrip("/")
        if clean.endswith("/mcp"):
            clean = clean[:-4].rstrip("/")
        with self._lock:
            self._remote_bridge_enabled = bool(enabled and clean.startswith("https://"))
            self._remote_public_url = clean if self._remote_bridge_enabled else ""

    def get_public_base_url(self, request_host: str = "") -> str:
        with self._lock:
            if self._remote_bridge_enabled and self._remote_public_url:
                return self._remote_public_url
        if request_host:
            return f"http://{request_host}"
        return f"http://127.0.0.1:{self._port or self.preferred_port}"

    def _is_host_allowed(self, host_header: str) -> Tuple[bool, bool]:
        """
        Validate HTTP `Host` header against DNS-rebinding attacks.
        Returns `(is_allowed, is_remote_bridge_host)`.
        """
        raw = str(host_header or "").strip().lower()
        if not raw:
            return False, False
        hostname = raw.split(":")[0]
        if hostname in ("127.0.0.1", "localhost", "[::1]"):
            return True, False
        with self._lock:
            if self._remote_bridge_enabled and self._remote_public_url:
                parsed = urllib.parse.urlsplit(self._remote_public_url)
                allowed_remote_host = (parsed.hostname or "").lower()
                if allowed_remote_host and hostname == allowed_remote_host:
                    return True, True
        return False, False

    def _is_origin_allowed(self, origin_header: str, is_remote: bool) -> bool:
        origin = str(origin_header or "").strip()
        if not origin:
            return True  # Non-browser native MCP clients omit Origin
        parsed = urllib.parse.urlsplit(origin)
        host = (parsed.hostname or "").lower()
        if host in ("127.0.0.1", "localhost", "::1"):
            return True
        if is_remote:
            base = f"{parsed.scheme}://{parsed.netloc}".lower()
            if base in ALLOWED_REMOTE_ORIGINS:
                return True
            with self._lock:
                if self._remote_public_url and base == self._remote_public_url.lower():
                    return True
        return False

    def start(self) -> int:
        with self._lock:
            if self.is_running:
                return self._port
            parent = self

            class _Handler(BaseHTTPRequestHandler):
                protocol_version = "HTTP/1.1"

                def log_message(self, format: str, *args: Any) -> None:
                    logger.debug("MCP HTTP: " + format, *args)

                def _send_bytes(
                    self,
                    status: int,
                    body: bytes,
                    content_type: str = "application/json; charset=utf-8",
                    extra_headers: Optional[Dict[str, str]] = None,
                ) -> None:
                    self.send_response(status)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("X-Content-Type-Options", "nosniff")
                    if extra_headers:
                        for k, v in extra_headers.items():
                            self.send_header(k, v)
                    self.end_headers()
                    if body:
                        self.wfile.write(body)

                def _send_json(
                    self,
                    status: int,
                    obj: Any,
                    extra_headers: Optional[Dict[str, str]] = None,
                ) -> None:
                    data = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
                    self._send_bytes(status, data, "application/json; charset=utf-8", extra_headers)

                def _check_transport_security(self) -> Optional[bool]:
                    """Validate loopback peer IP, Host allowlist, and Origin header. Returns `is_remote` or None if rejected."""
                    peer_ip = self.client_address[0] if self.client_address else ""
                    if peer_ip not in ("127.0.0.1", "::1"):
                        self._send_json(403, {"error": "forbidden", "message": "Loopback connections only."})
                        return None
                    host_hdr = self.headers.get("Host", "")
                    host_ok, is_remote = parent._is_host_allowed(host_hdr)
                    if not host_ok:
                        self._send_json(403, {"error": "invalid_host", "message": "Disallowed Host header (DNS rebinding protection)."})
                        return None
                    origin_hdr = self.headers.get("Origin", "")
                    if not parent._is_origin_allowed(origin_hdr, is_remote):
                        self._send_json(403, {"error": "invalid_origin", "message": "Disallowed Origin header."})
                        return None
                    return is_remote

                def _cors_headers(self, is_remote: bool) -> Dict[str, str]:
                    origin = self.headers.get("Origin", "").strip()
                    if origin and parent._is_origin_allowed(origin, is_remote):
                        return {
                            "Access-Control-Allow-Origin": origin,
                            "Access-Control-Allow-Methods": "GET, POST, DELETE, OPTIONS",
                            "Access-Control-Allow-Headers": "Authorization, Content-Type, Accept, Mcp-Session-Id, MCP-Protocol-Version",
                            "Access-Control-Expose-Headers": "Mcp-Session-Id, WWW-Authenticate",
                        }
                    return {}

                def _read_body(self, max_bytes: int = 512 * 1024) -> Optional[bytes]:
                    try:
                        length = int(self.headers.get("Content-Length", "0") or 0)
                    except ValueError:
                        self._send_json(400, {"error": "invalid_content_length"})
                        return None
                    if length < 0 or length > max_bytes:
                        self._send_json(413, {"error": "payload_too_large"})
                        return None
                    return self.rfile.read(length) if length > 0 else b""

                def do_OPTIONS(self) -> None:
                    is_remote = self._check_transport_security()
                    if is_remote is None:
                        return
                    self._send_bytes(204, b"", "text/plain", self._cors_headers(is_remote))

                def do_GET(self) -> None:
                    is_remote = self._check_transport_security()
                    if is_remote is None:
                        return
                    cors = self._cors_headers(is_remote)
                    parsed = urllib.parse.urlsplit(self.path)
                    path = parsed.path
                    base_url = parent.get_public_base_url(self.headers.get("Host", ""))

                    if path in ("/mcp/health", "/health"):
                        self._send_json(
                            200,
                            {
                                "ok": True,
                                "server": parent.mcp_server.SERVER_NAME,
                                "version": parent.mcp_server.SERVER_VERSION,
                                "enabled": parent.mcp_server.is_mcp_enabled(),
                                "remote_bridge": parent._remote_bridge_enabled,
                            },
                            cors,
                        )
                        return

                    if path in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp"):
                        self._send_json(200, parent.mcp_server.oauth_manager.protected_resource_metadata(base_url), cors)
                        return

                    if path == "/.well-known/oauth-authorization-server":
                        self._send_json(200, parent.mcp_server.oauth_manager.authorization_server_metadata(base_url), cors)
                        return

                    if path == "/oauth/authorize":
                        qs = urllib.parse.parse_qs(parsed.query)
                        req, err = parent.mcp_server.oauth_manager.start_authorization(
                            client_id=(qs.get("client_id") or [""])[0],
                            redirect_uri=(qs.get("redirect_uri") or [""])[0],
                            response_type=(qs.get("response_type") or [""])[0],
                            code_challenge=(qs.get("code_challenge") or [""])[0],
                            code_challenge_method=(qs.get("code_challenge_method") or [""])[0],
                            scope=(qs.get("scope") or [""])[0],
                            state=(qs.get("state") or [""])[0],
                        )
                        if err or req is None:
                            self._send_json(400, {"error": "invalid_request", "error_description": err or "Bad OAuth request"}, cors)
                            return
                        def_cal = bool(parent._default_allow_calendar_fn()) if parent._default_allow_calendar_fn else False
                        def_notes = bool(parent._default_allow_notes_fn()) if parent._default_allow_notes_fn else False
                        page = _render_oauth_consent_html(
                            request_id=req.request_id,
                            client_name=req.client_name,
                            default_calendar=def_cal,
                            default_notes=def_notes,
                        )
                        self._send_bytes(200, page.encode("utf-8"), "text/html; charset=utf-8", cors)
                        return

                    if path == "/mcp":
                        # Streamable HTTP clients may probe GET /mcp for SSE stream
                        self._send_json(405, {"error": "method_not_allowed", "message": "Use POST /mcp for JSON-RPC requests."}, cors)
                        return

                    self._send_json(404, {"error": "not_found"}, cors)

                def do_DELETE(self) -> None:
                    is_remote = self._check_transport_security()
                    if is_remote is None:
                        return
                    cors = self._cors_headers(is_remote)
                    if urllib.parse.urlsplit(self.path).path == "/mcp":
                        sid = self.headers.get("Mcp-Session-Id", "").strip()
                        if sid:
                            with parent._lock:
                                parent._sessions.discard(sid)
                        self._send_bytes(204, b"", "text/plain", cors)
                        return
                    self._send_json(404, {"error": "not_found"}, cors)

                def do_POST(self) -> None:
                    is_remote = self._check_transport_security()
                    if is_remote is None:
                        return
                    cors = self._cors_headers(is_remote)
                    path = urllib.parse.urlsplit(self.path).path
                    body = self._read_body()
                    if body is None:
                        return

                    if path == "/oauth/register":
                        try:
                            payload = json.loads(body.decode("utf-8") or "{}")
                        except Exception:
                            self._send_json(400, {"error": "invalid_json"}, cors)
                            return
                        code, resp = parent.mcp_server.oauth_manager.register_client(payload)
                        self._send_json(code, resp, cors)
                        return

                    if path == "/oauth/authorize":
                        form_raw = urllib.parse.parse_qs(body.decode("utf-8", errors="replace"))
                        req_id = (form_raw.get("request_id") or [""])[0]
                        decision = (form_raw.get("decision") or ["deny"])[0]
                        allow_cal = (form_raw.get("allow_calendar") or [""])[0] == "1"
                        allow_notes = (form_raw.get("allow_private_notes") or [""])[0] == "1"
                        redirect_url, err = parent.mcp_server.oauth_manager.complete_consent(
                            req_id,
                            approved=(decision == "approve"),
                            allow_calendar=allow_cal,
                            allow_private_notes=allow_notes,
                        )
                        if err or not redirect_url:
                            self._send_json(400, {"error": "invalid_request", "error_description": err or "Consent failed"}, cors)
                            return
                        self.send_response(302)
                        self.send_header("Location", redirect_url)
                        self.send_header("Content-Length", "0")
                        for k, v in cors.items():
                            self.send_header(k, v)
                        self.end_headers()
                        return

                    if path == "/oauth/token":
                        ctype = (self.headers.get("Content-Type") or "").lower()
                        if "application/json" in ctype:
                            try:
                                form = json.loads(body.decode("utf-8") or "{}")
                            except Exception:
                                self._send_json(400, {"error": "invalid_json"}, cors)
                                return
                        else:
                            parsed_form = urllib.parse.parse_qs(body.decode("utf-8", errors="replace"))
                            form = {k: (v[0] if v else "") for k, v in parsed_form.items()}
                        code, resp = parent.mcp_server.oauth_manager.exchange_token(form)
                        self._send_json(code, resp, cors)
                        return

                    if path != "/mcp":
                        self._send_json(404, {"error": "not_found"}, cors)
                        return

                    auth_header = self.headers.get("Authorization")
                    try:
                        req_obj = json.loads(body.decode("utf-8") or "{}")
                    except Exception as exc:
                        self._send_json(
                            400,
                            {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}},
                            cors,
                        )
                        return

                    # Handle Streamable HTTP session ID
                    session_id = self.headers.get("Mcp-Session-Id", "").strip()
                    method = req_obj.get("method", "") if isinstance(req_obj, dict) else ""
                    if method == "initialize" and not session_id:
                        session_id = f"vox_sess_{secrets.token_hex(12)}"
                        with parent._lock:
                            parent._sessions.add(session_id)

                    resp = parent.mcp_server.handle_jsonrpc(
                        req_obj,
                        client_ip="127.0.0.1",
                        auth_header=auth_header,
                        allow_remote_via_bridge=is_remote,
                    )
                    extra = dict(cors)
                    if session_id:
                        extra["Mcp-Session-Id"] = session_id

                    if resp is None:
                        self._send_bytes(202, b"", "text/plain", extra)
                        return

                    # RFC 9728 OAuth discovery trigger on unauthorized responses
                    if isinstance(resp, dict) and (resp.get("error") or {}).get("code") == -32001:
                        base_url = parent.get_public_base_url(self.headers.get("Host", ""))
                        extra["WWW-Authenticate"] = (
                            f'Bearer resource_metadata="{base_url}/.well-known/oauth-protected-resource"'
                        )
                        self._send_json(401, resp, extra)
                        return

                    accept = (self.headers.get("Accept") or "").lower()
                    if "text/event-stream" in accept and "application/json" not in accept:
                        sse_payload = f"event: message\ndata: {json.dumps(resp, ensure_ascii=False, default=str)}\n\n".encode("utf-8")
                        self._send_bytes(200, sse_payload, "text/event-stream; charset=utf-8", extra)
                        return

                    self._send_json(200, resp, extra)

            last_exc: Optional[Exception] = None
            candidate_ports = list(range(self.preferred_port, self.preferred_port + 11)) + [0]
            for candidate_port in candidate_ports:
                try:
                    httpd = ThreadingHTTPServer(("127.0.0.1", candidate_port), _Handler)
                    httpd.daemon_threads = True
                    actual_port = int(httpd.server_address[1])
                    self._httpd = httpd
                    self._port = actual_port
                    self._thread = threading.Thread(
                        target=httpd.serve_forever,
                        kwargs={"poll_interval": 0.25},
                        name=f"VoxMcpHttp-{actual_port}",
                        daemon=True,
                    )
                    self._thread.start()
                    logger.info("VOX MCP Streamable HTTP listening strictly on http://127.0.0.1:%s/mcp", actual_port)
                    return actual_port
                except OSError as exc:
                    last_exc = exc
                    continue

            raise RuntimeError(f"Could not bind VOX MCP loopback HTTP server: {last_exc}")

    def stop(self) -> None:
        with self._lock:
            httpd = self._httpd
            th = self._thread
            self._httpd = None
            self._thread = None
            self._sessions.clear()
        if httpd is not None:
            try:
                httpd.shutdown()
            except Exception:
                pass
            try:
                httpd.server_close()
            except Exception:
                pass
        if th is not None and th.is_alive():
            try:
                th.join(timeout=1.5)
            except Exception:
                pass
