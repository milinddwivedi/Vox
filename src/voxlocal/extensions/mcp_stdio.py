"""
VOX Connect — Lightweight Local STDIO MCP Entry Point (`vox-mcp.exe`).

Designed to be compiled as a tiny Windows console executable (`console=True`)
sharing the PyInstaller `COLLECT` directory alongside `VoxLocal.exe`, OR invoked
directly in development via `python -m voxlocal.extensions.mcp_stdio`.

Guarantees:
- Zero PyQt6 imports; <150 ms startup.
- Works even when the VOX Desktop GUI is closed (WAL-mode read-only SQLite access).
- Reads `VOX_MCP_TOKEN` from environment (or DPAPI token file) and validates against `mcp_clients`.
- Respects `config.json`'s `mcp_enabled` kill switch dynamically on every request.
- Writes strictly newline-delimited JSON-RPC 2.0 frames to stdout; all diagnostics go to stderr.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Optional

# Ensure src/ is importable when invoked as a standalone script or frozen helper
_THIS_FILE = Path(__file__).resolve()
_CANDIDATE_SRC = _THIS_FILE.parents[2]
if _CANDIDATE_SRC.name == "src" and str(_CANDIDATE_SRC) not in sys.path:
    sys.path.insert(0, str(_CANDIDATE_SRC))


def _load_mcp_enabled(config_path: Optional[Path]) -> bool:
    try:
        if config_path and config_path.exists():
            data = json.loads(config_path.read_text(encoding="utf-8"))
            return bool(data.get("mcp_enabled", True))
    except Exception:
        pass
    return True


def _resolve_token(arg_token: str, token_file: str) -> str:
    if arg_token:
        return arg_token.strip()
    env_tok = os.environ.get("VOX_MCP_TOKEN", "").strip()
    if env_tok:
        return env_tok
    if token_file:
        p = Path(token_file)
        if p.exists():
            raw = p.read_bytes()
            try:
                from voxlocal.calendar.auth_service import dpapi_decrypt
                return dpapi_decrypt(raw).decode("utf-8").strip()
            except Exception:
                try:
                    return raw.decode("utf-8").strip()
                except Exception:
                    return ""
    return ""


def run_stdio_loop(
    server: Any,
    *,
    token: str,
    stdin: Any = None,
    stdout: Any = None,
) -> int:
    """
    Process newline-delimited JSON-RPC 2.0 MCP requests from `stdin` and write
    responses to `stdout`. Exposed as a pure helper so tests can drive it over StringIO/pipes.
    """
    in_stream = stdin if stdin is not None else sys.stdin
    out_stream = stdout if stdout is not None else sys.stdout
    auth_header = f"Bearer {token}" if token else None

    for raw_line in in_stream:
        line = raw_line.strip()
        if not line:
            continue
        # Gracefully skip Content-Length headers if a client uses LSP-style framing
        if line.lower().startswith("content-length:"):
            continue
        resp = server.handle_jsonrpc(
            line,
            client_ip="stdio",
            auth_header=auth_header,
        )
        if resp is None:
            continue
        out_stream.write(json.dumps(resp, ensure_ascii=False, default=str) + "\n")
        out_stream.flush()
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="VOX Connect Local MCP Server (stdio)")
    parser.add_argument("--db-path", type=str, default="", help="Override path to voxlocal.db")
    parser.add_argument("--config-path", type=str, default="", help="Override path to config.json")
    parser.add_argument("--models-dir", type=str, default="", help="Override path to VOX models directory")
    parser.add_argument("--token", type=str, default="", help="Per-client MCP bearer token (prefer VOX_MCP_TOKEN env)")
    parser.add_argument("--token-file", type=str, default="", help="Optional path to DPAPI-sealed token file")
    args = parser.parse_args(argv)

    # Preserve raw JSON-RPC stdout pipe and redirect general sys.stdout -> stderr BEFORE any imports
    # so zero logger lines or third-party prints can ever corrupt the MCP stdio wire!
    protocol_stdout = sys.stdout
    if hasattr(protocol_stdout, "reconfigure"):
        try:
            protocol_stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    sys.stdout = sys.stderr
    os.environ["VOXLOCAL_STDIO_MCP"] = "1"
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

    from voxlocal.core.config import AppConfig
    from voxlocal.engine.knowledge_store import LocalKnowledgeStore
    from voxlocal.extensions.mcp_server import VoxMcpServer
    from voxlocal.storage.database import LocalDatabase

    if args.config_path:
        os.environ["VOXLOCAL_CONFIG_PATH"] = args.config_path
    cfg = AppConfig.load()
    cfg_path = Path(args.config_path) if args.config_path else cfg.config_file_path()
    db_path = Path(args.db_path) if args.db_path else cfg.db_path
    models_dir = Path(args.models_dir) if args.models_dir else Path(cfg.models_dir)

    db = LocalDatabase(db_path)
    ks = LocalKnowledgeStore(db, models_dir=models_dir)
    token = _resolve_token(args.token, args.token_file)

    server = VoxMcpServer(
        db,
        knowledge_store=ks,
        is_enabled_fn=lambda: _load_mcp_enabled(cfg_path),
    )

    try:
        return run_stdio_loop(server, token=token, stdin=sys.stdin, stdout=protocol_stdout)
    except KeyboardInterrupt:
        return 0
    finally:
        try:
            ks.embedder.unload()
        except Exception:
            pass
        try:
            db.close()
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
