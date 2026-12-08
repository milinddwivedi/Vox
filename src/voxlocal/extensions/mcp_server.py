"""
VOX Connect — Local-First Model Context Protocol (MCP) Server.

Supports:
- MCP JSON-RPC 2.0 protocol versions: 2025-06-18 (default), 2025-03-26, and 2024-11-05.
- 9 core personal-knowledge tools + opt-in calendar prep + 4 MCP prompts + read-only resources.
- Per-client 256-bit SHA-256 tokens + OAuth 2.1 tokens + legacy session token compatibility.
- Strict loopback enforcement, rate limiting, persistent local audit log, global pause kill switch.
- Absolute voice-typing dictation quarantine & database-enforced PRAGMA query_only = ON.
"""

from __future__ import annotations

import json
import secrets
import time
from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Tuple

from voxlocal import __version__ as VOX_VERSION
from voxlocal.core.logger import get_logger
from voxlocal.extensions.mcp_auth import (
    AuthenticatedClient,
    McpClientManager,
    McpOAuth2Manager,
    strip_bearer_prefix,
)
from voxlocal.extensions.mcp_tools import (
    MCP_CORE_TOOLS,
    MCP_LEGACY_TOOLS,
    MCP_PROMPTS,
    READ_ONLY_ANNOTATIONS,
    DictationQuarantineViolationError,
    McpAuthorizationError,
    McpToolSpec,
    VoxMcpToolExecutor,
    build_prompt_messages,
    verify_dictation_quarantine,
)

logger = get_logger("extensions.mcp")

SUPPORTED_PROTOCOL_VERSIONS: Tuple[str, ...] = ("2025-06-18", "2025-03-26", "2024-11-05")


class AuthorizationDecision(str, Enum):
    ALLOW_ONCE = "allow_once"
    ALLOW_SESSION = "allow_session"
    DENY = "deny"
    DENIED = "deny"


# Backward-compatible export expected by existing imports/tests
McpToolDefinition = McpToolSpec
MCP_TOOL_DEFINITIONS: List[McpToolSpec] = list(MCP_CORE_TOOLS)


class VoxMcpServer:
    """
    Production Local-First Model Context Protocol (MCP) Server for VOX.
    Dispatches JSON-RPC 2.0 requests from stdio (`vox-mcp.exe`), loopback Streamable HTTP,
    or the opt-in OAuth 2.1 remote bridge.
    """

    PROTOCOL_VERSION = "2025-06-18"
    SERVER_NAME = "vox-mcp"
    SERVER_VERSION = VOX_VERSION
    HOST = "127.0.0.1"

    def __init__(
        self,
        db: Any,
        session_token: Optional[str] = None,
        auth_handler: Optional[Callable[[str, Dict[str, Any], Any], AuthorizationDecision]] = None,
        *,
        knowledge_store: Optional[Any] = None,
        is_enabled_fn: Optional[Callable[[], bool]] = None,
        on_activity: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        self.db = db
        self.knowledge_store = knowledge_store
        self.session_token: str = session_token or secrets.token_hex(32)
        self.auth_handler = auth_handler
        self._is_enabled_fn = is_enabled_fn
        self._on_activity = on_activity
        self._session_auth_cache: Dict[str, float] = {}
        self.host = "127.0.0.1"

        self.client_manager = McpClientManager(db)
        self.oauth_manager = McpOAuth2Manager(db, self.client_manager)
        self.executor = VoxMcpToolExecutor(db, knowledge_store=knowledge_store)

        self._core_tools: Dict[str, McpToolSpec] = {t.name: t for t in MCP_CORE_TOOLS}
        self._all_tools: Dict[str, McpToolSpec] = {
            **self._core_tools,
            **{t.name: t for t in MCP_LEGACY_TOOLS},
        }
        self._tools = self._all_tools

    # ------------------------------------------------------------------
    # Backward-Compatible Token & Security Helpers
    # ------------------------------------------------------------------

    def generate_session_token(self) -> str:
        self.session_token = secrets.token_hex(32)
        return self.session_token

    def validate_token(self, token: Optional[str]) -> bool:
        return self.validate_auth_token(token)

    def validate_auth_token(self, token: Optional[str]) -> bool:
        return self.authenticate(token) is not None

    def authenticate(self, token: Optional[str]) -> Optional[AuthenticatedClient]:
        return self.client_manager.authenticate_token(
            token,
            legacy_session_token=self.session_token,
        )

    def validate_loopback_address(self, client_ip: str) -> bool:
        clean_ip = (client_ip or "").strip()
        if clean_ip in ("127.0.0.1", "::1", "localhost", "testclient", "stdio"):
            return True
        logger.warning("Rejected non-loopback MCP connection attempt from: %s", clean_ip)
        return False

    def verify_dictation_quarantine(self, tool_name: str, params: Dict[str, Any]) -> None:
        verify_dictation_quarantine(tool_name, params)

    def is_mcp_enabled(self) -> bool:
        if self._is_enabled_fn is not None:
            try:
                return bool(self._is_enabled_fn())
            except Exception:
                return True
        return True

    def check_thoughts_authorization(self, meeting_id: int) -> AuthorizationDecision:
        try:
            with self.db.mcp_readonly_conn() as conn:
                row = conn.execute(
                    "SELECT allow_external_mcp FROM my_thoughts WHERE meeting_id = ? ORDER BY id DESC LIMIT 1",
                    (int(meeting_id),),
                ).fetchone()
                if row and bool(row["allow_external_mcp"]):
                    return AuthorizationDecision.ALLOW_SESSION
        except Exception:
            pass
        return AuthorizationDecision.DENIED

    def check_authorization(
        self,
        tool_name: str,
        params: Dict[str, Any],
        client_info: Optional[Dict[str, Any]] = None,
    ) -> bool:
        meeting_id = params.get("meeting_id")
        cache_key = f"{tool_name}:{meeting_id}"
        now = time.monotonic()
        if cache_key in self._session_auth_cache:
            if now - self._session_auth_cache[cache_key] <= 3600.0:
                return True
            del self._session_auth_cache[cache_key]

        if self.auth_handler is None:
            if tool_name == "vox_get_my_thoughts":
                if meeting_id is not None:
                    return self.check_thoughts_authorization(int(meeting_id)) == AuthorizationDecision.ALLOW_SESSION
                return False
            return True

        decision = self.auth_handler(tool_name, params, client_info or {})
        if decision == AuthorizationDecision.ALLOW_SESSION:
            self._session_auth_cache[cache_key] = now
            return True
        if decision == AuthorizationDecision.ALLOW_ONCE:
            return True
        return False

    def execute_tool(self, tool_name: str, params: Dict[str, Any], token: Optional[str] = None) -> Any:
        self.verify_dictation_quarantine(tool_name, params)
        client = self.authenticate(token)
        if client is None:
            raise McpAuthorizationError("Invalid or missing session token.")
        payload, _touched = self._dispatch_tool(tool_name, params, client)
        return payload

    # ------------------------------------------------------------------
    # Direct Convenience Methods (Backward Compatible)
    # ------------------------------------------------------------------

    def _legacy_client(self) -> AuthenticatedClient:
        return AuthenticatedClient(
            client_id="legacy_direct",
            name="Direct Caller",
            client_type="custom",
            transport="local",
            allow_private_notes=True,
            allow_calendar=True,
            is_legacy_session=True,
        )

    def list_meetings(self, limit: int = 10, offset: int = 0, query: Optional[str] = None) -> List[Dict[str, Any]]:
        payload, _ = self.executor.search_meetings(self._legacy_client(), query=query, limit=limit, offset=offset)
        return list((payload.get("data") or {}).get("meetings") or [])

    def get_meeting_summary(self, meeting_id: int) -> Dict[str, Any]:
        payload, _ = self.executor.get_meeting_summary(self._legacy_client(), meeting_id=int(meeting_id))
        return dict(payload.get("data") or {})

    def search_transcripts(self, query: str, meeting_id: Optional[int] = None, limit: int = 5) -> List[Dict[str, Any]]:
        payload, _ = self.executor.search_transcripts(
            self._legacy_client(), query=query, meeting_id=meeting_id, limit=limit
        )
        return list((payload.get("data") or {}).get("excerpts") or [])

    def get_my_thoughts(self, meeting_id: int) -> Dict[str, Any]:
        payload, _ = self.executor.get_my_thoughts(self._legacy_client(), meeting_id=int(meeting_id))
        return dict(payload.get("data") or {})

    # ------------------------------------------------------------------
    # Tool Dispatcher
    # ------------------------------------------------------------------

    def _dispatch_tool(
        self,
        tool_name: str,
        args: Dict[str, Any],
        client: AuthenticatedClient,
    ) -> Tuple[Dict[str, Any], List[int]]:
        spec = self._all_tools.get(tool_name)
        if spec is None:
            raise LookupError(f"Unknown tool '{tool_name}'")
        if not client.has_scope(spec.required_scope):
            raise McpAuthorizationError(
                f"Client '{client.name}' does not have scope '{spec.required_scope}' enabled in VOX Settings > MCP."
            )

        if tool_name in ("search_meetings", "vox_list_meetings"):
            return self.executor.search_meetings(
                client,
                query=args.get("query"),
                customer=args.get("customer"),
                participant=args.get("participant"),
                folder=args.get("folder"),
                platform=args.get("platform"),
                date_from=args.get("date_from"),
                date_to=args.get("date_to"),
                limit=args.get("limit", 15),
                offset=args.get("offset", 0),
            )
        if tool_name == "get_meeting_details":
            return self.executor.get_meeting_details(client, meeting_id=int(args["meeting_id"]))
        if tool_name == "get_transcript":
            return self.executor.get_transcript(
                client,
                meeting_id=int(args["meeting_id"]),
                start_time_sec=args.get("start_time_sec"),
                end_time_sec=args.get("end_time_sec"),
                speaker=args.get("speaker"),
                offset=args.get("offset", 0),
                limit=args.get("limit", 60),
            )
        if tool_name in ("search_transcripts", "vox_search_transcripts"):
            return self.executor.search_transcripts(
                client,
                query=str(args.get("query") or ""),
                meeting_id=args.get("meeting_id"),
                customer=args.get("customer"),
                speaker=args.get("speaker"),
                date_from=args.get("date_from"),
                date_to=args.get("date_to"),
                limit=args.get("limit", 8),
            )
        if tool_name in ("get_meeting_summary", "vox_get_meeting_summary"):
            return self.executor.get_meeting_summary(
                client,
                meeting_id=int(args["meeting_id"]),
                detail_level=str(args.get("detail_level") or "detailed"),
                include_personal_notes=bool(args.get("include_personal_notes", False)),
            )
        if tool_name == "get_action_items":
            return self.executor.get_action_items(
                client,
                meeting_id=args.get("meeting_id"),
                customer=args.get("customer"),
                owner=args.get("owner"),
                status=str(args.get("status") or "open"),
                unassigned_only=bool(args.get("unassigned_only", False)),
                query=args.get("query"),
                date_from=args.get("date_from"),
                date_to=args.get("date_to"),
                limit=args.get("limit", 30),
            )
        if tool_name == "get_decisions":
            return self.executor.get_decisions(
                client,
                meeting_id=args.get("meeting_id"),
                customer=args.get("customer"),
                status=str(args.get("status") or "all"),
                query=args.get("query"),
                date_from=args.get("date_from"),
                date_to=args.get("date_to"),
                limit=args.get("limit", 30),
            )
        if tool_name == "get_participant_history":
            return self.executor.get_participant_history(
                client,
                person=str(args.get("person") or ""),
                customer=args.get("customer"),
                include_excerpts=bool(args.get("include_excerpts", True)),
                limit_meetings=args.get("limit_meetings", 15),
            )
        if tool_name == "search_knowledge":
            return self.executor.search_knowledge(
                client,
                query=str(args.get("query") or ""),
                customer=args.get("customer"),
                item_types=args.get("item_types"),
                verified_only=bool(args.get("verified_only", False)),
                include_superseded=bool(args.get("include_superseded", False)),
                include_customer_brief=bool(args.get("include_customer_brief", True)),
                limit=args.get("limit", 20),
            )
        if tool_name == "get_upcoming_meetings":
            return self.executor.get_upcoming_meetings(
                client,
                days_ahead=args.get("days_ahead", 7),
                customer=args.get("customer"),
                limit=args.get("limit", 15),
            )
        if tool_name == "vox_get_my_thoughts":
            return self.executor.get_my_thoughts(client, meeting_id=int(args["meeting_id"]))

        raise LookupError(f"Tool '{tool_name}' not implemented.")

    def _record_audit(
        self,
        *,
        client: Optional[AuthenticatedClient],
        tool_name: str,
        args: Dict[str, Any],
        status: str,
        meeting_ids: Optional[List[int]] = None,
        error_code: str = "",
        result_bytes: int = 0,
        latency_ms: int = 0,
    ) -> None:
        cid = client.client_id if client else "unauthenticated"
        cname = client.name if client else "Unauthenticated"
        # Build safe compact query summary (never log tokens)
        safe_parts = []
        for k in ("query", "customer", "person", "meeting_id", "owner", "status", "folder"):
            if k in (args or {}) and args[k] not in (None, ""):
                safe_parts.append(f"{k}={str(args[k])[:40]}")
        q_sum = ", ".join(safe_parts)[:120]
        try:
            if hasattr(self.db, "log_mcp_audit"):
                self.db.log_mcp_audit(
                    client_id=cid,
                    client_name=cname,
                    tool_name=tool_name,
                    status=status,
                    query_summary=q_sum,
                    meeting_ids=meeting_ids or [],
                    error_code=error_code,
                    result_bytes=result_bytes,
                    latency_ms=latency_ms,
                )
            if client and not client.is_legacy_session and status == "allowed" and hasattr(self.db, "touch_mcp_client_access"):
                self.db.touch_mcp_client_access(client.client_id)
            if self._on_activity is not None:
                self._on_activity(
                    {
                        "client_id": cid,
                        "client_name": cname,
                        "tool_name": tool_name,
                        "status": status,
                        "meeting_ids": meeting_ids or [],
                        "latency_ms": latency_ms,
                    }
                )
        except Exception as exc:
            logger.debug("MCP audit logging skipped: %s", exc)

    # ------------------------------------------------------------------
    # JSON-RPC 2.0 Protocol Handler (MCP 2025-06-18 / 2025-03-26 / 2024-11-05)
    # ------------------------------------------------------------------

    def handle_jsonrpc(
        self,
        request: Dict[str, Any] | str,
        client_ip: str = "127.0.0.1",
        auth_header: Optional[str] = None,
        *,
        allow_remote_via_bridge: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """
        Process one JSON-RPC 2.0 MCP message.
        Returns `None` for notifications that expect no JSON-RPC response body (HTTP 202 / stdio no-op),
        except `notifications/initialized` returns compatibility response when called directly with an `id`.
        """
        if not allow_remote_via_bridge and not self.validate_loopback_address(client_ip):
            return {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32000, "message": "Access Denied: MCP server is loopback-only (127.0.0.1)."},
            }

        if isinstance(request, str):
            try:
                req = json.loads(request)
            except Exception as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {exc}"},
                }
        else:
            req = request

        if not isinstance(req, dict):
            return {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Invalid Request: expected JSON object."},
            }

        has_id = "id" in req
        req_id = req.get("id")
        method = str(req.get("method") or "")
        params = req.get("params") or {}

        # Handshake & lifecycle (allowed prior to operational tool calls)
        if method == "initialize":
            client_proto = str(params.get("protocolVersion") or "").strip()
            negotiated = (
                client_proto if client_proto in SUPPORTED_PROTOCOL_VERSIONS else self.PROTOCOL_VERSION
            )
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": negotiated,
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "prompts": {"listChanged": False},
                        "resources": {"subscribe": False, "listChanged": False},
                    },
                    "serverInfo": {
                        "name": self.SERVER_NAME,
                        "title": "VOX — Your Personal Knowledge Layer",
                        "version": self.SERVER_VERSION,
                    },
                    "instructions": (
                        "VOX MCP provides read-only access to the user's locally stored meeting transcripts, "
                        "canonical summaries, confirmed vs. proposed decisions, action items, participants, and knowledge base. "
                        "Personal voice dictations and raw audio/video files are strictly private and never accessible. "
                        "Start with search_meetings or search_transcripts to locate relevant meetings, then fetch focused "
                        "summaries or transcript windows. Always cite exact meeting titles, dates, and [MM:SS] timestamps."
                    ),
                },
            }

        if method == "notifications/initialized":
            return {"jsonrpc": "2.0", "id": req_id, "result": None} if has_id else None

        if method.startswith("notifications/"):
            return None

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        # Global kill switch check
        if not self.is_mcp_enabled():
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32003, "message": "VOX MCP is currently paused in VOX Settings > MCP."},
            }

        # Fail-closed Bearer Authentication for all operational methods
        token_to_check = auth_header if auth_header is not None else params.get("_token")
        client = self.authenticate(str(token_to_check) if token_to_check is not None else None)
        if client is None:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32001, "message": "Unauthorized: Invalid, missing, or revoked MCP token."},
            }

        # Sliding-window rate limit
        allowed_rate, retry_after = self.client_manager.rate_limiter.allow(client.client_id)
        if not allowed_rate:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {
                    "code": -32029,
                    "message": f"Rate limit exceeded for '{client.name}'. Retry in {retry_after}s.",
                },
            }

        # tools/list
        if method == "tools/list":
            tools_out = []
            for t in MCP_CORE_TOOLS:
                if t.required_scope == "calendar:read" and not client.has_scope("calendar:read"):
                    continue
                tools_out.append(
                    {
                        "name": t.name,
                        "description": t.description,
                        "inputSchema": t.input_schema,
                        "annotations": dict(READ_ONLY_ANNOTATIONS),
                    }
                )
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": tools_out}}

        # prompts/list & prompts/get
        if method == "prompts/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"prompts": list(MCP_PROMPTS)}}

        if method == "prompts/get":
            p_name = str(params.get("name") or "")
            p_args = params.get("arguments") or {}
            try:
                res = build_prompt_messages(p_name, p_args)
                return {"jsonrpc": "2.0", "id": req_id, "result": res}
            except KeyError as exc:
                return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": str(exc)}}

        # resources/list & resources/read (lightweight read-only overview resource)
        if method == "resources/list":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "resources": [
                        {
                            "uri": "vox://knowledge/overview",
                            "name": "VOX Personal Knowledge Layer Overview",
                            "description": "High-level summary of accessible meetings, customers, and privacy policy.",
                            "mimeType": "application/json",
                        }
                    ]
                },
            }

        if method == "resources/read":
            uri = str(params.get("uri") or "")
            if uri == "vox://knowledge/overview":
                res_payload, _ = self.executor.search_meetings(client, limit=20, offset=0)
                text_out = json.dumps(res_payload, indent=2, default=str)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "contents": [{"uri": uri, "mimeType": "application/json", "text": text_out}]
                    },
                }
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": f"Unknown resource URI '{uri}'"}}

        # tools/call
        if method == "tools/call":
            t0 = time.monotonic()
            tool_name = str(params.get("name") or "")
            tool_args = params.get("arguments") or {}
            if not isinstance(tool_args, dict):
                return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "Tool arguments must be an object."}}

            try:
                self.verify_dictation_quarantine(tool_name, tool_args)
            except DictationQuarantineViolationError as q_err:
                self._record_audit(
                    client=client, tool_name=tool_name, args=tool_args, status="denied",
                    error_code="DICTATION_QUARANTINE", latency_ms=int((time.monotonic() - t0) * 1000),
                )
                return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32002, "message": str(q_err)}}

            if tool_name not in self._all_tools:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Method not found: Unknown tool '{tool_name}'."},
                }

            try:
                if not self.check_authorization(tool_name, tool_args, {"client_id": client.client_id, "name": client.name}):
                    self._record_audit(
                        client=client, tool_name=tool_name, args=tool_args, status="denied",
                        error_code="USER_DENIED", latency_ms=int((time.monotonic() - t0) * 1000),
                    )
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32003, "message": f"User authorization denied for tool '{tool_name}'."},
                    }
            except Exception as auth_err:
                return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32003, "message": f"Authorization error: {auth_err}"}}

            try:
                res_payload, touched_mids = self._dispatch_tool(tool_name, tool_args, client)
                rendered = json.dumps(res_payload, indent=2, default=str)
                self._record_audit(
                    client=client,
                    tool_name=tool_name,
                    args=tool_args,
                    status="allowed",
                    meeting_ids=touched_mids,
                    result_bytes=len(rendered.encode("utf-8")),
                    latency_ms=int((time.monotonic() - t0) * 1000),
                )
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": rendered}],
                        "isError": False,
                    },
                }
            except McpAuthorizationError as forbidden_err:
                self._record_audit(
                    client=client, tool_name=tool_name, args=tool_args, status="denied",
                    error_code="FORBIDDEN", latency_ms=int((time.monotonic() - t0) * 1000),
                )
                return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32003, "message": str(forbidden_err)}}
            except (KeyError, ValueError, TypeError) as bad_err:
                self._record_audit(
                    client=client, tool_name=tool_name, args=tool_args, status="error",
                    error_code="INVALID_PARAMS", latency_ms=int((time.monotonic() - t0) * 1000),
                )
                return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": f"Invalid parameters: {bad_err}"}}
            except Exception as run_err:
                logger.error("MCP tool execution failed (%s): %s", tool_name, run_err, exc_info=True)
                self._record_audit(
                    client=client, tool_name=tool_name, args=tool_args, status="error",
                    error_code="INTERNAL_ERROR", latency_ms=int((time.monotonic() - t0) * 1000),
                )
                return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32603, "message": f"Internal error: {run_err}"}}

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method '{method}' not found."},
        }
