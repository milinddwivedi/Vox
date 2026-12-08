"""
VOX Connect — Opt-In Zero-Storage Remote HTTPS Bridge Manager (Path B1).

Enables ChatGPT Web/Desktop, Claude.ai Web, and Gemini Web custom MCP connectors
WITHOUT uploading a single meeting or transcript to any cloud database:
- Mode 1 (`cloudflared`): Launches a local Cloudflare Quick Tunnel pointing strictly
  at VOX's OAuth-2.1-protected loopback server (`http://127.0.0.1:<port>`).
- Mode 2 (`custom_https`): Accepts a user-managed HTTPS reverse proxy / Tailscale Funnel /
  named Cloudflare Tunnel URL (`https://...`) forwarding to `127.0.0.1:<port>`.
- Instant kill switch: stopping the bridge tears down the subprocess and removes the
  allowed remote hostname from `VoxMcpHttpServer` immediately.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from voxlocal.core.logger import get_logger, get_user_data_root

logger = get_logger("extensions.mcp_tunnel")

_TRYCLOUDFLARE_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com", re.IGNORECASE)


def find_cloudflared_binary() -> Optional[str]:
    """Locate `cloudflared` on PATH or standard Windows install locations."""
    found = shutil.which("cloudflared")
    if found:
        return found
    candidates = [
        get_user_data_root() / "bin" / "cloudflared.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "VOX" / "bin" / "cloudflared.exe",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "cloudflared" / "cloudflared.exe",
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "cloudflared" / "cloudflared.exe",
    ]
    for p in candidates:
        try:
            if p.exists() and p.is_file():
                return str(p)
        except Exception:
            continue
    return None


def validate_https_base_url(url: str) -> Tuple_Str_Err:
    raw = str(url or "").strip().rstrip("/")
    if raw.endswith("/mcp"):
        raw = raw[:-4].rstrip("/")
    if not raw:
        return "", "Enter a valid HTTPS URL (for example, https://vox.yourdomain.com)."
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        return "", "Remote MCP URL must use https:// with a valid hostname."
    if parsed.hostname.lower() in ("localhost", "127.0.0.1", "::1"):
        return "", "Remote MCP URL must be a publicly reachable HTTPS domain (not localhost)."
    return f"https://{parsed.netloc}{parsed.path}".rstrip("/"), ""


Tuple_Str_Err = tuple[str, str]


class VoxMcpTunnelManager:
    """Lifecycle manager for VOX Connect's opt-in Remote HTTPS Bridge."""

    def __init__(
        self,
        http_server: Any,
        *,
        on_status_changed: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        self.http_server = http_server
        self.on_status_changed = on_status_changed
        self._lock = threading.RLock()
        self._proc: Optional[subprocess.Popen[str]] = None
        self._mode: str = "off"
        self._public_base_url: str = ""
        self._last_error: str = ""

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            running = False
            if self._mode == "cloudflared":
                running = self._proc is not None and self._proc.poll() is None and bool(self._public_base_url)
            elif self._mode == "custom_https":
                running = bool(self._public_base_url)
            return {
                "active": running,
                "mode": self._mode if running else "off",
                "public_base_url": self._public_base_url if running else "",
                "mcp_url": f"{self._public_base_url}/mcp" if (running and self._public_base_url) else "",
                "cloudflared_available": bool(find_cloudflared_binary()),
                "cloudflared_path": find_cloudflared_binary() or "",
                "last_error": self._last_error,
            }

    def start_custom_https(self, public_url: str) -> Dict[str, Any]:
        clean, err = validate_https_base_url(public_url)
        if err:
            with self._lock:
                self._last_error = err
            return self.get_status()
        self.stop()
        with self._lock:
            self._mode = "custom_https"
            self._public_base_url = clean
            self._last_error = ""
            if self.http_server is not None:
                self.http_server.set_remote_bridge(True, clean)
        status = self.get_status()
        self._emit_status(status)
        logger.info("VOX Remote MCP Bridge enabled (custom HTTPS): %s/mcp", clean)
        return status

    def start_cloudflared_tunnel(self, timeout_sec: float = 15.0) -> Dict[str, Any]:
        bin_path = find_cloudflared_binary()
        if not bin_path:
            with self._lock:
                self._last_error = (
                    "cloudflared was not found on this PC. Install Cloudflare Tunnel "
                    "(`winget install Cloudflare.cloudflared`) or use Custom HTTPS URL mode."
                )
            return self.get_status()

        if self.http_server is None or not self.http_server.is_running:
            with self._lock:
                self._last_error = "Local VOX MCP HTTP server must be running before starting a remote tunnel."
            return self.get_status()

        self.stop()
        local_url = f"http://127.0.0.1:{self.http_server.port}"
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        try:
            proc = subprocess.Popen(
                [bin_path, "tunnel", "--url", local_url, "--no-autoupdate"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=creationflags,
            )
        except Exception as exc:
            with self._lock:
                self._last_error = f"Failed to launch cloudflared: {exc}"
            return self.get_status()

        found_url = ""
        url_event = threading.Event()
        err_lines: list[str] = []

        def _reader() -> None:
            nonlocal found_url
            assert proc.stderr is not None
            for line in proc.stderr:
                if len(err_lines) < 30:
                    err_lines.append(line.strip())
                m = _TRYCLOUDFLARE_RE.search(line)
                if m and not found_url:
                    found_url = m.group(0).rstrip("/")
                    url_event.set()

        th = threading.Thread(target=_reader, name="VoxCloudflaredReader", daemon=True)
        th.start()
        url_event.wait(timeout=max(2.0, float(timeout_sec)))

        if not found_url or proc.poll() is not None:
            try:
                proc.terminate()
            except Exception:
                pass
            with self._lock:
                self._last_error = (
                    "Timed out waiting for Cloudflare Quick Tunnel URL. "
                    + (err_lines[-1] if err_lines else "Check internet connectivity.")
                )
            return self.get_status()

        with self._lock:
            self._proc = proc
            self._mode = "cloudflared"
            self._public_base_url = found_url
            self._last_error = ""
            self.http_server.set_remote_bridge(True, found_url)

        status = self.get_status()
        self._emit_status(status)
        logger.info("VOX Remote MCP Quick Tunnel online: %s/mcp", found_url)
        return status

    def stop(self) -> Dict[str, Any]:
        with self._lock:
            proc = self._proc
            self._proc = None
            self._mode = "off"
            self._public_base_url = ""
            if self.http_server is not None:
                self.http_server.set_remote_bridge(False, "")
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        status = self.get_status()
        self._emit_status(status)
        return status

    def _emit_status(self, status: Dict[str, Any]) -> None:
        if self.on_status_changed is not None:
            try:
                self.on_status_changed(status)
            except Exception:
                pass
