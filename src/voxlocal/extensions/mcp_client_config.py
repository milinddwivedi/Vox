"""
VOX Connect — Local MCP Client Auto-Configuration & Snippet Generator.

Safely detects local AI desktop/CLI applications on Windows (Claude Desktop,
Antigravity, Gemini CLI, Cursor, Windsurf, VS Code), resolves the exact local
stdio command (`vox-mcp.exe` when frozen, `python -m voxlocal.extensions.mcp_stdio`
in dev), and performs atomic JSON merges with automatic `.bak` backups—never
overwriting the user's other MCP servers.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from voxlocal.core.logger import get_logger

logger = get_logger("extensions.mcp_client_config")


def resolve_stdio_command() -> Tuple[str, List[str], Dict[str, str]]:
    """
    Resolve the exact executable, args, and optional env vars to launch VOX MCP over stdio.
    - Frozen install: sibling `vox-mcp.exe` (console shim in same PyInstaller COLLECT dir).
    - Development: current Python executable running `-m voxlocal.extensions.mcp_stdio`.
    """
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        shim = exe_dir / "vox-mcp.exe"
        if shim.exists():
            return str(shim), [], {}
        return str(Path(sys.executable).resolve()), ["--mcp-stdio"], {}

    repo_src = Path(__file__).resolve().parents[2]
    return sys.executable, ["-m", "voxlocal.extensions.mcp_stdio"], {"PYTHONPATH": str(repo_src)}


def get_client_config_targets() -> Dict[str, Dict[str, Any]]:
    """Return standard Windows config file paths & JSON keys for local MCP clients."""
    home = Path.home()
    appdata = Path(os.environ.get("APPDATA", str(home / "AppData" / "Roaming")))
    targets: Dict[str, Dict[str, Any]] = {
        "claude_desktop": {
            "label": "Claude Desktop",
            "client_type": "claude",
            "config_path": appdata / "Claude" / "claude_desktop_config.json",
            "parent_dir": appdata / "Claude",
            "root_key": "mcpServers",
            "server_key": "vox",
        },
        "antigravity": {
            "label": "Antigravity",
            "client_type": "antigravity",
            "config_path": home / ".gemini" / "antigravity" / "mcp_config.json",
            "parent_dir": home / ".gemini" / "antigravity",
            "root_key": "mcpServers",
            "server_key": "vox",
        },
        "gemini_cli": {
            "label": "Gemini CLI",
            "client_type": "gemini",
            "config_path": home / ".gemini" / "settings.json",
            "parent_dir": home / ".gemini",
            "root_key": "mcpServers",
            "server_key": "vox",
        },
        "cursor": {
            "label": "Cursor",
            "client_type": "cursor",
            "config_path": home / ".cursor" / "mcp.json",
            "parent_dir": home / ".cursor",
            "root_key": "mcpServers",
            "server_key": "vox",
        },
        "windsurf": {
            "label": "Windsurf",
            "client_type": "windsurf",
            "config_path": home / ".codeium" / "windsurf" / "mcp_config.json",
            "parent_dir": home / ".codeium" / "windsurf",
            "root_key": "mcpServers",
            "server_key": "vox",
        },
        "vscode": {
            "label": "VS Code",
            "client_type": "vscode",
            "config_path": appdata / "Code" / "User" / "mcp.json",
            "parent_dir": appdata / "Code" / "User",
            "root_key": "servers",
            "server_key": "vox",
        },
    }
    for key, info in targets.items():
        cfg_p: Path = info["config_path"]
        parent_p: Path = info["parent_dir"]
        info["detected"] = parent_p.exists() or cfg_p.exists()
        info["configured"] = _is_vox_present(cfg_p, info["root_key"], info["server_key"])
    return targets


def _is_vox_present(config_path: Path, root_key: str, server_key: str) -> bool:
    if not config_path.exists():
        return False
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
        return isinstance(data, dict) and isinstance(data.get(root_key), dict) and server_key in data[root_key]
    except Exception:
        return False


def build_stdio_server_entry(raw_token: str, *, db_path: Optional[str] = None) -> Dict[str, Any]:
    cmd, args, base_env = resolve_stdio_command()
    full_args = list(args)
    if db_path:
        full_args.extend(["--db-path", str(db_path)])
    env = dict(base_env)
    env["VOX_MCP_TOKEN"] = raw_token
    return {
        "command": cmd,
        "args": full_args,
        "env": env,
    }


def build_http_server_entry(raw_token: str, http_url: str) -> Dict[str, Any]:
    return {
        "url": http_url,
        "headers": {
            "Authorization": f"Bearer {raw_token}",
        },
    }


def build_config_snippet_json(
    raw_token: str,
    *,
    mode: str = "stdio",
    http_url: str = "http://127.0.0.1:8765/mcp",
    root_key: str = "mcpServers",
    db_path: Optional[str] = None,
) -> str:
    entry = (
        build_http_server_entry(raw_token, http_url)
        if mode == "http"
        else build_stdio_server_entry(raw_token, db_path=db_path)
    )
    return json.dumps({root_key: {"vox": entry}}, indent=2)


def build_claude_code_cli_command(raw_token: str, http_url: str = "http://127.0.0.1:8765/mcp") -> str:
    return f'claude mcp add --transport http vox "{http_url}" --header "Authorization: Bearer {raw_token}"'


def install_local_client_config(
    target_key: str,
    raw_token: str,
    *,
    custom_path: Optional[Path] = None,
    db_path: Optional[str] = None,
) -> Tuple[bool, str, str]:
    """
    Atomically merge VOX MCP server config into a local client's JSON file.
    Always preserves existing servers and writes a `.bak` backup before replacing.
    Returns `(ok, config_path_str, message)`.
    """
    targets = get_client_config_targets()
    if target_key not in targets:
        return False, "", f"Unknown MCP target '{target_key}'."
    info = targets[target_key]
    cfg_path = Path(custom_path) if custom_path else Path(info["config_path"])
    root_key = str(info["root_key"])
    server_key = str(info["server_key"])

    existing: Dict[str, Any] = {}
    if cfg_path.exists():
        try:
            raw_text = cfg_path.read_text(encoding="utf-8").strip()
            if raw_text:
                parsed = json.loads(raw_text)
                if not isinstance(parsed, dict):
                    return False, str(cfg_path), f"Existing config at {cfg_path.name} is not a JSON object."
                existing = parsed
        except Exception as exc:
            return False, str(cfg_path), f"Could not parse existing {cfg_path.name}: {exc}"
        # Create backup before mutating
        try:
            bak_path = cfg_path.with_suffix(cfg_path.suffix + ".vox.bak")
            shutil.copy2(cfg_path, bak_path)
        except Exception:
            pass

    servers = existing.get(root_key)
    if not isinstance(servers, dict):
        servers = {}
        existing[root_key] = servers

    servers[server_key] = build_stdio_server_entry(raw_token, db_path=db_path)

    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = cfg_path.with_suffix(cfg_path.suffix + ".vox.tmp")
    try:
        tmp_path.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp_path, cfg_path)
    except Exception as exc:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        return False, str(cfg_path), f"Failed writing {cfg_path}: {exc}"

    return True, str(cfg_path), f"Configured {info['label']} at {cfg_path}. Restart {info['label']} to load VOX MCP."


def remove_local_client_config(
    target_key: str,
    *,
    custom_path: Optional[Path] = None,
) -> Tuple[bool, str]:
    """Remove only the `vox` entry from a local client config file without disturbing other MCP servers."""
    targets = get_client_config_targets()
    if target_key not in targets:
        return False, f"Unknown MCP target '{target_key}'."
    info = targets[target_key]
    cfg_path = Path(custom_path) if custom_path else Path(info["config_path"])
    root_key = str(info["root_key"])
    server_key = str(info["server_key"])
    if not cfg_path.exists():
        return True, "Config file not present."
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get(root_key), dict) and server_key in data[root_key]:
            del data[root_key][server_key]
            tmp_path = cfg_path.with_suffix(cfg_path.suffix + ".vox.tmp")
            tmp_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp_path, cfg_path)
        return True, f"Removed VOX from {info['label']} config."
    except Exception as exc:
        return False, f"Could not update {cfg_path}: {exc}"
