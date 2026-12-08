"""
VOX Connect — Standalone Windows Console Entry Point for `vox-mcp.exe`.

Built as a lightweight `console=True` executable sharing VOX's `COLLECT` folder
so local stdio MCP hosts (Claude Desktop, Antigravity, Gemini CLI, Cursor,
Windsurf, VS Code) get reliable stdin/stdout pipes and <150 ms startup without
initializing PyQt6 or spawning a GUI window.
"""

from __future__ import annotations

import importlib.machinery
import os
import sys
from pathlib import Path

ROOT_DIR = (
    Path(sys.executable).resolve().parent
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parent
)
SRC_DIR = ROOT_DIR / "src"
if str(SRC_DIR) in sys.path:
    sys.path.remove(str(SRC_DIR))
sys.path.insert(0, str(SRC_DIR))
if getattr(sys, "frozen", False) and (SRC_DIR / "voxlocal").exists():
    if not sys.meta_path or sys.meta_path[0] is not importlib.machinery.PathFinder:
        sys.meta_path.insert(0, importlib.machinery.PathFinder)

os.environ.setdefault("VOXLOCAL_STDIO_MCP", "1")
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")


def main() -> int:
    from voxlocal.extensions.mcp_stdio import main as stdio_main
    return stdio_main()


if __name__ == "__main__":
    raise SystemExit(main())
