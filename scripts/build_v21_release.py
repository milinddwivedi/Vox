"""
VOX v2.1 Clean Reproducible Production Build & Release Packaging Script.

Steps:
1. Build `VoxLocal.spec` -> `dist/VoxLocal/VoxLocal.exe`
2. Prune duplicate root llama DLLs if any and verify zero forbidden private/dev files in `dist/VoxLocal`
3. Compress `dist/VoxLocal/*` into `build/app_payload.tar.xz` (LZMA preset 6)
4. Build `VoxLocal-Setup.spec` -> `dist/VoxLocal-Setup.exe`
5. Sync `release_artifacts/VoxLocal-Setup.exe` (+ `docs/downloads/VoxLocal-Setup.exe` unless `--skip-docs-sync`)
6. Emit `release_artifacts/SHA256SUMS.txt`, `release_artifacts/release_manifest_v<ver>.json`, `release_artifacts/RELEASE_NOTES_v<ver>.md`
"""

from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile

ROOT_DIR = Path(__file__).resolve().parent.parent


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(2 * 1024 * 1024):
            h.update(chunk)
    return h.hexdigest().lower()


def _verify_clean_dist(dist_dir: Path) -> None:
    forbidden_exts = {".db", ".db-wal", ".db-shm", ".wav", ".vault", ".mp4", ".html", ".pem", ".key"}
    forbidden_names = {"config.json", ".env", ".env.local", ".env.production.local", "auth_session.vault"}
    violations = []
    for p in dist_dir.rglob("*"):
        if not p.is_file():
            continue
        rel = str(p.relative_to(dist_dir)).replace("\\", "/")
        low_name = p.name.lower()
        if low_name in forbidden_names and not rel.startswith("_internal/"):
            violations.append(rel)
        if p.suffix.lower() in forbidden_exts and not rel.startswith("_internal/"):
            violations.append(rel)
        if "/data/" in f"/{rel}/" or rel.startswith("data/"):
            violations.append(rel)
    if violations:
        raise RuntimeError(f"Forbidden dev/user/website files found in dist bundle: {violations[:15]}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Build clean VOX v2.1 Windows release artifacts")
    parser.add_argument("--skip-app-build", action="store_true", help="Reuse existing dist/VoxLocal build")
    parser.add_argument("--skip-docs-sync", action="store_true", help="Do not copy installer to docs/downloads")
    args = parser.parse_args()

    ver_data = json.loads((ROOT_DIR / "packaging" / "version.json").read_text(encoding="utf-8"))
    version = str(ver_data["version"])

    dist_root = ROOT_DIR / "dist"
    dist_app = dist_root / "VoxLocal"
    if not args.skip_app_build:
        if dist_app.exists():
            try:
                shutil.rmtree(dist_app)
            except OSError:
                dist_root = ROOT_DIR / "build" / f"dist_stage_{version.replace('.', '_')}"
                if dist_root.exists():
                    shutil.rmtree(dist_root, ignore_errors=True)
                dist_app = dist_root / "VoxLocal"
        print(f"[1/5] Building VoxLocal v{version} bundle via PyInstaller (distpath={dist_root})...")
        subprocess.run(
            [
                sys.executable,
                "-m",
                "PyInstaller",
                "--noconfirm",
                "--clean",
                "--distpath",
                str(dist_root),
                "VoxLocal.spec",
            ],
            cwd=str(ROOT_DIR),
            check=True,
        )

    if not (dist_app / "VoxLocal.exe").is_file():
        raise FileNotFoundError(f"Expected {dist_app / 'VoxLocal.exe'} not found!")
    if not (dist_app / "vox-mcp.exe").is_file():
        raise FileNotFoundError(f"Expected {dist_app / 'vox-mcp.exe'} stdio MCP console shim not found!")

    print("[2/5] Verifying dist bundle cleanliness (zero dev DBs, WAVs, secrets, website files)...")
    _verify_clean_dist(dist_app)
    app_exe_sha256 = _sha256(dist_app / "VoxLocal.exe")
    mcp_exe_sha256 = _sha256(dist_app / "vox-mcp.exe")
    app_total_bytes = sum(f.stat().st_size for f in dist_app.rglob("*") if f.is_file())

    payload_tar = ROOT_DIR / "build" / "app_payload.tar.xz"
    payload_tar.parent.mkdir(parents=True, exist_ok=True)
    print(f"[3/5] Packing clean app payload into {payload_tar} (LZMA preset=4)...")
    with tarfile.open(payload_tar, mode="w:xz", preset=4) as tf:
        for item in sorted(dist_app.rglob("*")):
            if item.is_file():
                rel = str(item.relative_to(dist_app)).replace("\\", "/")
                tf.add(item, arcname=rel, recursive=False)
    tar_size = payload_tar.stat().st_size
    print(f"      app_total_mb={app_total_bytes/(1024*1024):.2f} MB -> tar_xz_mb={tar_size/(1024*1024):.2f} MB")

    print("[4/5] Building professional GUI Setup Wizard (VoxLocal-Setup.exe)...")
    subprocess.run(
        [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "VoxLocal-Setup.spec"],
        cwd=str(ROOT_DIR),
        check=True,
    )

    setup_exe = ROOT_DIR / "dist" / "VoxLocal-Setup.exe"
    setup_size = setup_exe.stat().st_size
    setup_sha = _sha256(setup_exe)

    print("[5/5] Writing release_artifacts/, SHA256SUMS.txt, and release notes...")
    rel_dir = ROOT_DIR / "release_artifacts"
    rel_dir.mkdir(parents=True, exist_ok=True)
    rel_setup = rel_dir / "VoxLocal-Setup.exe"
    shutil.copy2(setup_exe, rel_setup)

    if not args.skip_docs_sync:
        docs_dl = ROOT_DIR / "docs" / "downloads" / "VoxLocal-Setup.exe"
        docs_dl.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(setup_exe, docs_dl)

    sums_lines = [
        f"{setup_sha} *VoxLocal-Setup.exe",
        f"{app_exe_sha256} *VoxLocal.exe",
        f"{mcp_exe_sha256} *vox-mcp.exe",
        f"{_sha256(ROOT_DIR / 'packaging' / 'model_manifest.json')} *model_manifest.json",
    ]
    (rel_dir / "SHA256SUMS.txt").write_text("\n".join(sums_lines) + "\n", encoding="utf-8")

    manifest_summary = {
        "product_id": ver_data["product_id"],
        "product_name": ver_data["product_name"],
        "version": version,
        "build_number": ver_data["build_number"],
        "release_date": ver_data["release_date"],
        "app_bundle_bytes": app_total_bytes,
        "app_exe_sha256": app_exe_sha256,
        "mcp_exe_sha256": mcp_exe_sha256,
        "installer_size_bytes": setup_size,
        "installer_sha256": setup_sha,
        "model_manifest_version": ver_data["model_manifest_version"],
        "authenticode_signed": False,
    }
    (rel_dir / f"release_manifest_v{version}.json").write_text(json.dumps(manifest_summary, indent=2), encoding="utf-8")

    notes = (
        f"# VOX v{version} Release Notes ({ver_data['release_date']})\n\n"
        "- **v2.16.0 VOX Connect (MCP) — Your Personal Knowledge Layer for Claude, ChatGPT, Gemini & Every MCP App**:\n"
        "  - **Local-First Dual MCP Transports + Zero-Storage Remote OAuth 2.1 Bridge**: Bundles a lightweight ~50 KB Windows console shim (`vox-mcp.exe`, zero PyQt6 startup, pure JSON-RPC 2.0 stdio wire working even when VOX GUI is closed) alongside an authenticated loopback Streamable HTTP MCP server (`http://127.0.0.1:8765/mcp`, MCP `2025-06-18` / `2025-03-26` / `2024-11-05` with DNS-rebinding `Host` & `Origin` guards), plus an opt-in **OAuth 2.1 + PKCE S256 + RFC 7591 Dynamic Client Registration** Remote HTTPS Bridge (`cloudflared` Quick Tunnel or permanent Tailscale Funnel / custom HTTPS URL) for ChatGPT Web/App, Claude.ai Web, and Gemini Web without ever uploading meeting data to cloud storage.\n"
        "  - **9 Core Read-Only Intelligence Tools, Opt-In Calendar Prep & 4 Discoverable Prompts**: Exposes `search_meetings`, `get_meeting_details`, `get_transcript` (paginated/time-windowed excerpts), `search_transcripts` (powered by local Hybrid FTS5 BM25 + BGE-Small-EN-v1.5 384-d semantic RRF), `get_meeting_summary` (v2.15 canonical Confirmed vs. Proposed report model + Recording Coverage Notice), `get_action_items`, `get_decisions`, `get_participant_history` (multi-customer participant disambiguation), `search_knowledge` (typed knowledge + customer continuity briefs), opt-in `get_upcoming_meetings`, and 4 reusable MCP prompts (`client_status_report`, `meeting_prep_brief`, `product_ideation_synthesis`, `launch_timeline_audit`).\n"
        "  - **Privacy-First Governance & Material Design 3 `Settings → MCP` Workspace**: Enforces SQLite `PRAGMA query_only = ON`, hard voice-dictation & raw media quarantine, untrusted-data prompt-injection framing, per-client revocable SHA-256 256-bit tokens, folder-level toggles, per-meeting `Exclude from External AI (MCP)` menu toggle, double-opt-in Tab 1 `My Notes`, global Active/Paused kill switch, and a local Activity Audit Log viewer inside a clean Google Material Design 3 `Settings → MCP` workspace (Light & Dark).\n"
        "- **v2.15.1 Intelligence Accuracy Audit, Complementary Options, Speaker Provenance Taxonomy & Vulkan GPU Partial-Offload Upgrade**:\n"
        "  - **Accurate Decision & Option Classification (Zero False Rejections + Balanced Confirmed Agreements)**: Added `complementary` (`Complementary`) and `not_selected` (`Alternative`) statuses across LLM JSON schemas, verifier, report model, Summary UI, and ReportLab PDF exports with a strict explicit-rejection guard so valid complementary capabilities (such as product-level lab-dip approvals alongside fabric-level approvals and custom/alternate color fields) are never falsely marked `Rejected`; scoped provisional-hedging downgrades strictly to statements and evidence quotes (not neutral rationales) so genuine mutual agreements are reliably captured in `Confirmed Decisions` while deferred validations remain strictly in `Proposed Solutions & Pending Validations`.\n"
        "  - **Structured Speaker Attribution Provenance Taxonomy**: Strictly separates `Scheduled Invitees` (from calendar), `Verified Speakers` (`You (Mic)`, user-confirmed, high-confidence voiceprint/UIA/1:1), `Inferred Speakers` (explicitly tagged as `(inferred)`), and `Unknown Speakers` (`Speaker 1..N` with stable cluster IDs) across `report_model.py`, Summary UI chips/tooltips, and PDF headers without conflating transcript name spelling correction with speaker identification.\n"
        "  - **Vulkan WDDM Partial GPU Offload, Turn Compaction & Live Stage 4 Progress**: Added cached `llama-server --list-devices` Vulkan budget probing so 4 GB discrete GPUs (e.g. GTX 1650 under Windows WDDM memory pressure) safely engage conservative partial GPU offload (`10-16` layers, **~4-6x faster** than CPU with zero VRAM paging); raised 16K direct lossless word limit to `8,500` words and compacted consecutive same-speaker turns (`-27%` prompt tokens, eliminating 5 redundant map-reduce windows on ~1-hour calls); added live non-jargon Stage 4 sub-step progress callbacks showing active `(Local GPU)` vs `(Local CPU)` execution; hardened `domain_glossary.py` CSS/code negative guards (`0/25` false positives); and polished ReportLab PDF table column widths & Action Item condition formatting.\n"
        "- **v2.15.0 End-to-End Meeting Intelligence, Recording Coverage Honesty, Domain Glossary & Google Material 3 Summary Redesign**:\n"
        "  - **Scheduled Start vs. Actual Recording Start & Honest Coverage Metadata**: Distinguishes scheduled/detected meeting start from actual recording start, tracks pause intervals, detects midstream opening captures, surfaces a calm amber Recording Coverage Notice in UI and exports whenever capture is partial, and passes coverage truth into the local LLM so unrecorded opening discussion is never fabricated.\n"
        "  - **Upcoming Meeting Participants & Speaker Identification Integration**: Preserves structured attendee metadata (`attendees_json`, skipping declined & conference-room resources without splitting `Last, First` names) across Graph, Google, and ICS calendars with non-wiping sync and retroactive calendar matching; upgrades `LiveParticipantTracker` with multi-HWND same-PID scanning, pause-aware timestamps, and join/presence telemetry; adds Indian-English phonetic name spelling correction (`Millen` -> `Milind`, `Avalosh` -> `Abhilash`, `Hey Month` -> `Hemanth`) while strictly protecting everyday words and immutable `raw_text`, plus centroid-poisoning protection on voiceprints.\n"
        "  - **Domain-Aware Local Transcription, Diarization-First Chunking & Zero-False-Positive Glossary (`domain_glossary.py`)**: Two-tier context-gated ERP/PLM/eyewear/apparel/manufacturing glossary (`SKU`, `Pantone`, `tech pack`, `lab dip`, `size code`, `waist`, `eyewear`, `apparel`, `HEX`, `lifecycle stage`) with 0% false positives on everyday English, conservative same-speaker sentence stitching (`<= 0.85s`) with immutable `raw_text` and `processing_history_json` audit trail, diarization-first turn-guided ASR chunking with WeSpeaker cosine-guarded brief-speaker preservation, phase-invariant RMS envelope mic echo-bleed suppression, dynamic post-call timeouts, and ephemeral window-title vocabulary context (never polluting SQLite custom vocabulary).\n"
        "  - **Single-Source-of-Truth Meeting Intelligence Engine (`report_model.py` + Evidence-First Synthesis)**: Rebuilt the local Qwen3.5 summary pipeline into Evidence-First Structured Extraction -> Authoritative Verification -> Post-Verification Human Narrative Synthesis so **Brief and Detailed summaries share one canonical representation and never contradict each other**; strictly separates `Confirmed Decisions` from `Proposed Solutions & Pending Validations` and `Rejected Approaches`; routes misclassified `Unclear if/how/what...` risks to `Open Questions`; eliminates robotic AI templates, category blending, and placeholder owners (`Owner Not Assigned` / `Not Specified`); and preserves late-meeting coverage via balanced map digests.\n"
        "  - **Google Material Design 3 Summary Workspace & Unified Publication-Grade Exports**: Redesigned Brief & Detailed Summary views (Light & Dark) with a crisp Document Header (Scheduled vs. Recording Start metadata, wrapping Participant Avatar Chips, conditional amber Recording Coverage banner, clickable At-a-Glance KPI pills), consolidated single `Copy` menu, borderless-vertical HTML tables for Specifications & Options, clickable timestamps, zero text clipping or blank gaps, and unified ReportLab PDF / HTML / Markdown / Plain Text exports driven from the same canonical report model with orphan-free page breaks.\n"
        "- **v2.14.1 Refined Customer vs. 1:1 vs. Internal Context Grouping & Material 3 Grouped Menus**:\n"
        "  - **Smarter Person vs. Customer Classification**: Dotted-initial names (`Rumjhum.R`, `J. Smith`, `Priya S.`), 2-word colleague names (`Astha Dhiman`, `Amar Vohra`), and 1:1 hyphenated calls (`Astha Dhiman - 1:1`) now classify accurately as `1:1 & People` instead of being mislabeled as Customer Accounts, while Customer Accounts (`JS Group`, `Strata`, `La Ligne`, `Avara`) and Internal Syncs (`Daily Scrum`, `Acct Mgmt`) stay cleanly isolated.\n"
        "  - **Grouped Google Material 3 `All Contexts` Dropdown & Overview Sections**: Replaced the flat `All Accounts` list with a structured `All Contexts` menu featuring non-selectable Material 3 category headers (`CUSTOMER ACCOUNTS`, `1:1 & PEOPLE`, `INTERNAL & GENERAL`), distinct color-coded `Customer` / `1:1 Call` / `Internal Sync` / `General` badges on Overview cards, a summary breakdown pill (`X Customers · Y 1:1s · Z Internal`), and a clearer `(i)` tooltip explaining automatic local grouping.\n"
        "- **v2.14.0 Customer-Aware Cross-Meeting Intelligence, Participant Disambiguation & Google Material 3 Overall Hub**:\n"
        "  - **Customer Workspaces & Strict Cross-Meeting Boundary Isolation**: Automatically groups recurring calls per customer/account (e.g., `Strata`, `JS Group`, `La Ligne`, `Avara`) while separating internal multi-account syncs (`Acct Mgmt`). Cross-meeting queries, continuity briefings, and pronoun follow-ups isolate strictly to the target customer so commitments, decisions, and pricing never bleed between accounts.\n"
        "  - **Zero-Guess Participant & Account Disambiguation**: Tracks real human participants across meetings with their exact customer associations. When multiple people share a first or partial name (e.g., `Suzie Lee — Avara`, `Suzie Mills — ABC`, `Suzie Kelt — Everlane`) or an unanchored prompt (`What did we promise them?`, `Prepare me for the next meeting`) spans multiple accounts, VOX never guesses—it asks a concise clarification with 1-click option chips and seamlessly resolves follow-up replies.\n"
        "  - **Question Validation, Speaker-Aware Retrieval & Evidence-Based Continuity Briefings**: Politely handles gibberish (`asdfghjkl`, `???`), unrelated world trivia (`weather`, `World Cup`, `recipes`), and unsupported live external actions (`send an email right now`) without fabricating answers; fixes speaker-attributed transcript retrieval (`What did Suzie Mills say?`); delivers 8-section customer continuity briefings reconciling completed carry-over actions, detecting chronological decision changes, and separating Confirmed Facts from Suggested Agendas.\n"
        "  - **Fixed False `REVERSED` Decision Badges, Elided Folder Dropdowns & Google Material 3 2-Pane Workspace**: Eliminated single-meeting LLM hallucinations that painted red `REVERSED` badges on unrelated decisions (`supersedes_id=None`), tightened `compare_meetings` matching to eliminate 1-word false conflicts, fixed `VoxFlatComboBox` popups so full folder names (`Architecture & Design`, `Customer Support`) never truncate into `...& Design`, auto-hid the confusing single-meeting left sidebar when switching to `Overall Intelligence` (pairing native Material 3 Customer/Account, Actions, Decisions, and Brief & Compare cards side-by-side with the full-height Ask VOX conversational brain), and replaced `Speaker 1 / Speaker 2` clutter with real identified participants.\n"
        "- **v2.13.1 Responsive Auto-Growing Ask VOX Composer & Material 3 Input UX Optimization**:\n"
        "  - **Fixed Soft-Wrap Line Clipping & Hidden First Line**: Eliminated global theme `QPlainTextEdit` padding/focus-border bleed (`contentsMargins = 0`) that stole vertical height and triggered a permanent ghost scrollbar even when empty; connected `documentLayout().documentSizeChanged`, post-layout `QTimer`, `resizeEvent`, and `showEvent` with exact `QTextLayout` + `blockBoundingRect` line metrics so typing continuously **without** pressing `Shift+Enter` smoothly expands the Ask VOX bar line-by-line (up to 7 visible lines) while locking `verticalScrollBar().value() == 0` so line 1 never scrolls out of sight.\n"
        "  - **Modern 2027 Material 3 Composer Polish Across Both Ask VOX Bars**: Added `WrapAtWordBoundaryOrAnywhere` so long unbroken URLs/SKUs wrap cleanly without horizontal clipping, responsive height recalculation when resizing the Ask VOX rail or window, zero-dead-zone click-to-focus padding, crisp hover/focus border elevation, sleek 4px transparent-track overflow scrolling beyond 7 lines, instant collapse back to a 1-line pill upon submit/clear, and upgraded the collapsed Summary-tab Ask VOX bar (`askVoxBar`) to the same auto-growing multiline editor.\n"
        "- **v2.13.0 2027 Google-Philosophy VOX Brand Logo & Modern Material 3 Sidebar Header**:\n"
        "  - **Brand-New 2027 VOX Emblem Everywhere**: Replaced the legacy dark-box neon logo across every desktop, installer, system tray, taskbar, shortcut, and web surface (`assets/vox_logo.svg`, `vox_logo_16..512.png`, `vox_brandmark_header.png`, state-adaptive tray icons `listening`/`processing`/`recording`, multi-resolution Windows `favicon.ico`, `create_app_pixmap`, and `docs/assets/*`) with a sculpted Google Material Blue → Gemini Indigo squircle featuring a layered folded acoustic ribbon `V` and a radiant 4-point Gemini-inspired Voice-AI spark — razor-sharp from 16px titlebar/tray icons up to 512px.\n"
        "  - **Redesigned Sidebar Brand Header, Compact Theme Toggle, Tonal Search Pill & Rounded Nav Pills**: Replaced the outdated top-left sidebar header with a clean 30×30 brand lockup, bold `VOX` wordmark, sleek 30×30 circular icon-only Material 3 Moon/Sun theme button (eliminating the bulky `☀ Light` pill), a structured Material 3 tonal Search capsule with an elevated right-aligned `Ctrl K` keycap badge, and fixed the Qt radius clipping bug so active sidebar navigation items (`Home`, `Notetaker`, `Calendar`, etc.) render as true smooth full-rounded Material 3 pills.\n"
        "- **v2.12.1 Floating Bar Upcoming Meeting Dominant Dismiss & Smart Snooze Hotfix**:\n"
        "  - **Eliminated 15-Minute Upcoming Meeting Re-Pop Loop**: Fixed `_on_calendar_upcoming_changed()` (fired every 60s on ICS/calendar sync) and `AppController._on_calendar_meeting_alert()` (15-min & 5-min alerts) ignoring dismissed/snoozed meetings and repeatedly re-opening the floating bar popup after closing it. Dismissing/closing (`×`, `Dismiss`, `Join without Notetaker`, or 5s auto-dismiss) is now **dominant** per meeting occurrence — cancelling any pending snooze and permanently preventing automatic re-pops for that occurrence (resilient even if ICS sync regenerates event IDs, while keeping recurring meetings on future days and the manual Upcoming Meetings popover intact).\n"
        "  - **Direct Material 3 Snooze Button & Exact-Time Wakeup**: Added a crisp circular clock **Snooze** button right beside `Join ▼` and `×` on the floating meeting card (plus synced smart options in the `▼` menu: `Snooze for 5 minutes`, `Snooze for 10 minutes`, `Remind 2 min before start`, `Remind at start time`, and `Dismiss (don't remind again)`). Snoozed meetings stay completely silent across all background calendar syncs and alerts until the exact chosen wakeup time, survive unrelated live calls starting/ending, defer politely during active voice dictation, skip cancelled/ended meetings, and consume the calendar reminder cleanly upon clicking `Join`.\n"
        "- **v2.12.0 ChatGPT-Grade Local Ask VOX Brain & Plain-English Meeting AI Models UI**:\n"
        "  - **Full-Meeting Brain Mode + 4.4x Multi-Turn KV Cache Speedup (`This Meeting`)**: Single-meeting Ask VOX chats now feed the entire compact speaker-merged chronological transcript (up to ~48,000 chars / full 1-hour calls 100% losslessly at `16,384` ctx!) into a byte-identical static system prefix (`cache_prompt: True`) paired with up to 6 real native multi-turn `user`/`assistant` chat turns (up to 1,400 chars per turn instead of 380-char dumps) — eliminating keyword blinders on deep technical & multi-customer calls while making follow-up questions **4.4x faster** via Qwen3.5 DeltaNet/KV checkpoint reuse.\n"
        "  - **Zero Keyword Traps + Smarter Cross-Meeting Reasoning (`All Meetings`)**: Replaced brittle pre-LLM refusal logic with strict proper-noun/currency/code detection so natural analytical, conceptual, sentiment, coaching, breakdown, and Slack/email drafting questions always reach the full local LLM brain (while still honestly refusing absent entities like `Nike` or `$500k` in 0.05s); fixed multi-meeting comparison queries (`Compare Meeting A vs Meeting B`) so they never hijack into single-meeting scope; added official `BGE-Small-EN v1.5` asymmetric query prefixing (`Represent this sentence for searching relevant passages: `), `SCOPED MEETING LIBRARY OVERVIEW`, higher cross-meeting diversity, dynamic non-repetitive follow-up chips, `1,800`-token structured output budget, and expanded safe CPU `16,384` ctx for Pro 9B on `24 GB+` PCs.\n"
        "  - **Plain-English `Settings → Notetaker → Meeting AI Models (100% Local)` & Fixed Pro 9B Download UX**: Added clear non-technical `Purpose:` descriptions for every local AI model (`Meeting Speech-to-Text`, `Voice Separation & Speaker Recognition`, `Fast AI Brain (Standard)`, `Smartest AI Brain (Pro 9B)`, `Smart Cross-Meeting Search`) and renamed `Rebuild Knowledge Index` to plain-English **`Cross-Meeting Search Memory` (`Refresh Search Memory`)**; hid the confusing disabled `Verify` button on uninstalled models, promoted `Download (5.3 GB)` to a clear Material 3 primary blue pill on `16 GB+` PCs (`Not installed · Recommended`), wired live `%` + `GB / GB` progress bars during downloads, fixed 4B/9B shared-directory size double-counting, and wired true `force=True` re-downloads.\n"
        "- **v2.11.0 4-Layer Local Speaker Intelligence (Voiceprints + Calendar/1:1 + Live Teams/Zoom/Meet + Transcript Clues)**:\n"
        "  - **Layer 1 — Local Cross-Meeting Voiceprint Memory (WeSpeaker ResNet34-LM + Exact Kaldi CMN)**: Extracts 256-dim L2-normalized WeSpeaker voiceprints locally using direct ONNX Runtime + exact 80-bin Kaldi log-mel filterbanks with per-utterance Cepstral Mean Normalization (CMN) — empirically calibrated on real Teams/Zoom recordings (`0.01-0.28` cross-speaker separation vs `0.58-0.85+` same-speaker recognition across days). Automatically enrolls high-certainty voices from 1:1 calls, live UIA speaker detection, and user-confirmed renames to name colleagues automatically across future group meetings (even when published Outlook `.ics` strips attendees!).\n"
        "  - **Layer 2 — Calendar Attendee/Organizer Roster, Smart 1:1 Over-Split Guard & ASR Name Spelling Correction**: Automatically binds active calendar organizer/attendees even on manually started recordings; consolidates 1:1 diarization over-splits using cosine-guarded clustering (`>= 0.50`) while preserving genuine ad-hoc 3rd guests; rejects company/brand titles (`JS Group`, `Strata`, `La Ligne`) from false 1:1 attribution; and safely corrects ASR-mangled participant names (`Ammar` -> `Amar`, `Abilash` -> `Abhilash`, `Lacy` -> `Lacey`, `Millind` -> `Milind`) while protecting common English words and immutable `raw_text`.\n"
        "  - **Layer 3 — Read-Only Live Teams / Zoom / Google Meet / Webex Participant & Active-Speaker Reader**: Pure-ctypes Windows UI Automation (`IUIAutomation`) background observer running only during active recordings (zero bots, zero IT admin approvals, zero external Python deps, zero COM leaks) capturing live participant rosters and timestamped active-speaker intervals even when calendar feeds hide attendees.\n"
        "  - **Layer 4 — Transcript Conversational Clues, Fixed Material 3 Speakers Dialog & Local Privacy Controls**: Resolves speakers from self-introductions and direct-address turn-taking with ambiguous-first-name (two-John) and voiceprint-contradiction guards; fixes the legacy dict-string display bug in `Participants & Speakers` and upgrades it to calm Google Material 3 cards with provenance pills (`Voiceprint`, `Live Call`, `Calendar`, `Transcript`, `Confirmed`, `Needs name`), 1-click medium-confidence suggestion chips, `QCompleter` participant autocomplete, and local voiceprint learning toggle; adds `Settings → Notetaker` switches + `Manage Voiceprints` privacy manager (100% local SQLite storage with per-person Delete and Clear All).\n"
        "- **v2.10.2 Ask VOX Reliability, Entity-Scoped Accuracy & UI Hotfix**:\n"
        "  - **Fixed P0 `QueryIntent.EMAIL` / `QueryIntent.RISKS` Crash**: Eliminated both invalid enum attribute references in `MeetingIntelligenceEngine.query_stream()` (and added an automated codebase-wide AST enum integrity guard across all 13 Enums so an invalid enum member can never ship again).\n"
        "  - **Deep In-and-Out Ask VOX Accuracy & Retrieval Upgrade (15 Fixes)**: Stripped stopwords & generic intent words in FTS5 (`search_rag_fts`) and `search_meeting_memory` (also indexing `brief_summary` & `detailed_summary`); added **Adjacent Conversation Context Window Expansion** in `LocalKnowledgeStore.hybrid_search()` so pronoun-continued action items & follow-ups right after a client/topic mention are always preserved; prevented unrelated structured action items from crowding out entity transcript chunks; deduplicated overlapping RAG/transcript hits and enforced rank-first -> slice -> chronological sort in `LocalLLMEngine._build_ask_messages()` with intent-ordered `structured_context` so Action Items/Decisions/Risks are never truncated; added multi-turn pronoun follow-up support (`who owns those?`, `make it shorter`), persistent SQLite conversation history across restarts, honest absent-entity refusals, clean non-leaking error turns (zero raw tracebacks, zero stale `Reports tab` text, zero weekly quota charged on errors), and fixed a Qt parent-visibility bug that kept the Ask VOX Copy & Retry buttons hidden on every turn.\n"
        "- **v2.10.1 Floating Pill Safe Auto-Dismiss & Smart Material 3 Upcoming Meetings Popover**:\n"
        "  - **Zero Unintended Auto-Join & Subtle 5s Auto-Dismiss Line**: Eliminated the caret-menu/hover-leave loophole and inactivity timer paths that could trigger an unintended meeting join when the user took no action; enforced canonical Settings gating (`is_auto_start_calls_enabled`: auto-start runs ONLY when explicitly enabled in Settings with prompt mode OFF); added a subtle, thin 5-second Material 3 countdown progress line along the bottom of the floating meeting prompt card (pausing smoothly on hover/menu open, auto-dismissing safely on expiry) plus a direct circular `×` Dismiss button and mid-call stop HWND suppression so manually stopping a recording never re-prompts 2 seconds later.\n"
        "  - **Smart Google Material 3 Upcoming Meetings Popover & 150x Faster TZ Caching**: Fixed the floating pill arrow popover showing 45-day-old cached events by routing all pill/drawer/calendar upcoming lists through `select_upcoming_meetings()` (filtering out past/ended, cancelled, declined, non-meeting all-day banners, free/OOF placeholders, and duplicates); rebuilt `VoxUpcomingNotesPopover` in Google Material 3 Light & Dark themes with an active Display Time Zone pill (`PST`/`IST`), live ongoing highlighting (`● Live · Xm left`), exact UTC countdowns, `· Overlaps` indicators, valid join-URL detection (`Join & notes` vs `Start notes`), graceful disconnected/offline/sync-error states, and zero background polling when hidden; cached `RuleTimezone` annual DST bounds and deferred hidden `CalendarPage` refreshes to eliminate 1.7–2.5s periodic UI stalls.\n"
        "- **v2.10.0 Global Multi-Timezone Calendar & 66-Bug Deep System Audit Release**:\n"
        "  - **Global Display Time Zone & Multi-Timezone Week/Day Parallel Columns (Google Material 3)**: Switch VOX's global Display Time Zone from `Settings → General` or the Calendar toolbar Time Zone Switcher popover (`Pacific`, `India`, `Eastern`, `London`, `Tokyo`, and 35 curated global business zones with pure-Python DST accuracy and zero external `tzdata` dependency). All 7 Calendar views (Today, Tomorrow, This Week, Upcoming, Day, Week, Month), Mini-Month, Spotlight, Inspector world-time conversions, Home Upcoming Schedule, Notetaker timestamps, Exports (PDF/MD/HTML/TXT/JSON), and Intelligence relative deadline resolution update immediately. Display up to 3 additional parallel time zone columns side-by-side in Week & Day views with exact UTC-instant half-hour/45-minute alignment (e.g., IST `UTC+5:30` centered cleanly between Pacific hours), `+1d`/`-1d` day-rollover badges, synchronized live time pills, and **1-click Secondary Column Header promotion to Primary**.\n"
        "  - **66 Verified System Audit Fixes Across Every Subsystem & -63.6% Faster Cold Import**: Hardened SQLite nested transaction safety & FK cascade deletes (`decisions.supersedes_id`, dependent RAG/screen-file cleanup), added 4 query performance indexes, fixed live Desktop SSO `avatar_url` crash & CSRF/POST hardening + Windows `SO_EXCLUSIVEADDRUSE`, enforced fail-closed Win32 DPAPI & strict RFC 8032 Ed25519 verification, fixed fail-closed local MCP Bearer auth, fixed Qwen `<think>` stripping & verifier segment matching, fixed Teams/Zoom mute-guard false mutes & browser tab capture deadlocks, eliminated worker-thread `QTimer.singleShot` crashes & tray-close teardown bugs, hardened Razorpay/Entitlement/Usage API endpoints, and lazy-loaded `scipy.signal` for a **63.6% cold import speedup** (`559.8 ms` vs `1539.5 ms`).\n"
        "- **v2.9.0 2027 Google Material 3 Calendar Experience, Hardened RFC 5545 ICS Sync & Meeting-First Home Hub**:\n"
        "  - **7 Purpose-Built Calendar Views + Mini-Month & Keyboard Shortcuts**: Redesigned the VOX Calendar workspace under Google Material 3 with 7 distinct, intuitive views—**Today** (remaining schedule, focus availability & live hero card), **Tomorrow**, **This Week** (visual 7-day workload distribution bar + day-grouped cards), **Upcoming** (smart paginated chronological agenda), **Day** (proportional 24-hour time-grid with live crimson current-time indicator & overlap column packing), **Week** (5-day/7-day proportional hourly grid with custom-painted elided event cards & pinned All-Day strip), and **Month** (full responsive monthly matrix with color-coded pills & `+N more` drill-down)—plus a collapsible Mini-Month navigator, Prev/Today/Next navigation, and shortcuts (`T`, `←`/`→`, `D`, `W`, `M`, `A`, `R`).\n"
        "  - **Hardened RFC 5545 Published ICS Sync (Zero-Dependency DST & Honest Sync Health)**: Added pure-Python zero-dependency DST-aware `VTIMEZONE` & built-in CLDR Windows timezone rules (~110 Windows timezones mapped cleanly on Windows without requiring `tzdata`), DST-safe wall-clock recurrence expansion (`DAILY` fast-forward, `WEEKLY`+`WKST`, `MONTHLY` `BYDAY`/`BYSETPOS`, `YEARLY`), exact `EXDATE` and `RECURRENCE-ID` override handling, `STATUS:CANCELLED` and Outlook `Canceled:` exclusion, true `VALUE=DATE` All-Day persistence in SQLite, Microsoft Teams/Zoom/Meet footer boilerplate stripping, full `-45d..+120d` + dynamic date-range browsing, and honest sync status feedback (`Synced just now` / `Offline (Cached)` / `Sync Failed` with Retry — never reporting Healthy after failed or offline syncs).\n"
        "  - **Bidirectional Calendar ↔ Recorded Meeting Interconnection & Meeting-First Home Dashboard**: Automatically links calendar events to recorded VOX meetings via exact `calendar_event_id`, recurring-safe join URLs, and time+title similarity (even for calls recorded before ICS connect), surfacing direct `Summary`, `Transcript`, and `Ask VOX` deep-links plus `Past Sessions in This Series` right inside the Calendar Inspector and Home; elevated Home (`HomePage`) into a Meeting-First Executive Hub (Today's Meetings, Recorded Meetings, Open Action Items, Next Meeting Hero, `Meetings & Schedule` default view + `Voice Dictations` companion tab).\n"
        "- **v2.8.0 Corner-to-Corner 2026 Google Material 3 Unification (Every Page, Tab, Drawer & Dialog)**:\n"
        "  - **Unified Material 3 Design System & Zero Mixed Legacy Controls**: Replaced all unscoped page stylesheets and flat Win95 native controls across the entire desktop app with scoped Material 3 baseline stylesheets (`get_chrome_stylesheet`, `get_dialog_qss`), rounded buttons, explicit 16×16 M3 checkboxes with crisp vector checkmarks, custom spinbox chevrons, vivid Dark Mode active toggle switches (`#8AB4F8`), and 20 new 2× DPI Material Symbols Rounded vector icons—eliminating every broken tofu emoji glyph (`▯`) across Sidebar, Home, Dictionary, Snippets, Style, Scratchpad, Insights, Calendar, Settings, Pro Upgrade, Drawer, Command Palette, Call Consent, Video Share, Meeting Prompt, and System Tray.\n"
        "  - **Decluttered Calm UI with `ⓘ` Progressive Disclosure**: Moved permanent instructional subtitles and clutter out of page headers and cards into crisp circular `ⓘ` hover/click info badges (`VoxInfoTooltipButton`) across Home, Dictionary, Snippets, Style, Scratchpad, Insights, Calendar, Calendar Connect, and all 6 Settings tabs; removed `local SQLite` technical jargon from Calendar; added clean gridlined charts and horizontal proportion bars in Insights.\n"
        "  - **Settings, Overlays & Responsive Geometry Overhaul**: Upgraded all 14 Settings dropdowns + Dictionary/Snippets/Calendar/Scratchpad/Call Consent dropdowns to flat vector-chevron `VoxFlatComboBox` controls; added vector icons to Settings left navigation and fixed `&` mnemonic escaping (`Scratchpad Notes & Version History`, `Recorded Meetings, Transcripts & Audio/Video Files`, `Manage Accounts & Calendars →`); rebuilt the VOX Pro Upgrade dialog with scoped borders and full-height visible CTAs; fixed Floating Scratchpad overlapping toolbar and wrapping AI chips (`VoxFlowLayout`); fixed Live Notetaker Drawer squeezed header bar (`440px` safe), unclipped `Workspace` pill, and wrapped lists; replaced clipping horizontal category bar in Meeting Knowledge with wrapping `VoxFlowLayout` and warm empty state.\n"
        "- **v2.7.0 Notetaker & Ask VOX 2026 Google Material 3 Overhaul (94 Improvements)**:\n"
        "  - **Per-Meeting vs. Global Process Differentiation**: Post-call Stage 1–5 processing is now explicitly attributed to its owning meeting—featuring a crisp inline 5-step progress strip inside `This Meeting` with jargon-free stage labels (no raw `PyAnnote`/`WeSpeaker`/`Cohere`/`Qwen` labels or `⏳` emojis), a tonal `Step X/5` pill directly on that meeting's row in the left Meetings library, and a clickable background pill in the top command bar explicitly naming the processing meeting whenever you browse other meetings or Overall Intelligence. Live capture banners now show only active recording/paused calls and keep `Start Notetaker` ready for consecutive meetings.\n"
        "  - **Warm, Friendly Conversational Ask VOX & Zero DB ID Leaks**: Eliminated robotic lecturing on greetings (`hi`, `hello`, `thanks`, `what can you do`) and eradicated leaked SQLite IDs (`Meeting #300`, `#299`, `#297`) across structured LLM context, system prompts, grounding checks, and UI fallbacks—greeting users warmly by first name and listing real human meeting titles and dates.\n"
        "  - **2026 Ask VOX & Overall Meeting Intelligence Material 3 Redesign**: Moved permanent subtitle clutter into clean circular hover/click `ⓘ` info badges beside `Overall Meeting Intelligence`, `Meeting Knowledge`, `Ask VOX`, live capture banners, and meeting diagnostics; replaced all native Windows 95 `QComboBox` dropdowns across Ask VOX, Overall Intelligence, Transcript, and Drawer with flat vector-chevron `VoxFlatComboBox` controls; fixed right-edge `'Scoped to last 3 mee'` clipping with elided tooltips listing scoped meeting titles; added interactive follow-up suggestion chips, floating scroll-to-bottom pill, ghost-free chat clearing, clickable KPI navigation cards, auto-hiding filter Reset button, humanized dates & participant chips, and synchronized left-library selection.\n"
        "- **v2.6.3 Smart Onboarding Tour Lifecycle & Google Material 3 Redesign**:\n"
        "  - **Smart Auto-Show Policy**: Auto-shows **once** for genuine first-time users on their first visible interactive open (including first Dashboard open after silent Windows login boot); **never** auto-shows on subsequent launches after Finish, Skip, `Esc`, or closing via `X`; **never** nags established/upgrading users with existing meetings or dictations; and **never** interrupts an active Teams/Zoom/Meet call, recording, or active dictation.\n"
        "  - **Clean On-Demand Replay & Environment Polish**: Replaying from Sidebar `Tour`, Settings, or Command Palette (`Ctrl+K`) always resets cleanly back to Step 1, syncs current settings, centers safely within active screen bounds (multi-monitor & DPI safe), and shows a quiet non-intrusive sidebar tip toast on first skip.\n"
        "  - **Decluttered Google Material 3 UI & Smooth Motion**: Cut copy clutter by 55%+, added animated morphing step indicators, smooth 60fps OutCubic gliding progress bar, gentle page reveal transitions (fully respecting `reduced_motion` & Windows accessibility), sculpted live-breathing obsidian Flow Bar preview, miniature Light/Dark UI theme swatch cards, 1-click segmented Flow Bar position pills, crisp vector microphone/stop icons, and clean borderless Material 3 dropdowns.\n"
        "- **v2.6.2 Call-Only Video Privacy Guard, WASAPI Call Detection & Real-Time Meeting Mute Guard (34 Fixes)**:\n"
        "  - **Call-Only Video & Screen-Share Hardening**: Eliminated Teams `Meeting compact view` PiP window hijacking and false full-desktop capture (`teams_presentation_active` now requires a verified sharing presenter bar and never captures private apps/desktop when minimizing Teams); closed `GetDC(0)` occlusion loopholes (zero-exemption 9-point Z-order guard blocking VOX Notetaker, Excel, browsers, and desktop wallpaper); enabled Per-Monitor V2 DPI awareness before Qt init + DWM shadow-border cropping + DPI partial-render margin trimming; snapped awkward near-fullscreen/minimized stream dimensions to clean 16:9 HD (`1920x1080`); added multi-monitor negative coordinate clamping, detached pop-out `PrintWindow` isolation, Teams/Zoom Web browser tab-switch privacy blocking, and fixed stuck `Video Paused - Window Minimized` status text.\n"
        "  - **Windows 11 WASAPI Call Detection & Open Notes Title Fix**: Added pure-ctypes Windows Core Audio (`IAudioSessionManager2`) active capture/render session detection so Teams, Zoom, and browser calls auto-detect reliably even when Windows 11 `ConsentStore\\microphone` freezes or you join muted; prevented Teams `Meeting compact view` from triggering false back-to-back call splits; resolved live Teams/Zoom meeting titles automatically when clicking Open Notes.\n"
        "  - **Real-Time Meeting-Mute Mic Privacy Guard**: Automatically detects when you are muted in Microsoft Teams (including compact view while minimized), Zoom, Google Meet, Webex, or Windows mic hardware via pure-ctypes UI Automation + WASAPI `IAudioEndpointVolume`, writing exact-length digital silence to your mic track so off-call speech or dictation in other apps is never recorded into meeting audio, transcripts, or video.\n"
        "- **v2.6.1 Meeting Studio Scroll Layout Hotfix**: Eliminated massive blank vertical scroll gaps in Brief and Detailed Summary tabs caused by hidden/unlaid-out `QTextBrowser` sections wrapping at `0 px` width before display; added `_AutoFitTextBrowser` with ancestor viewport width resolution and live refit on show, resize, and Brief/Detailed toggles.\n"
        "- **v2.6.0 Executive Meeting Intelligence, ReportLab PDF Engine & 16 GB Enterprise Model Tiering**:\n"
        "  - **Decision, Spec & Commitment Intelligence Layer**: Added lossless sliding-window Map-Reduce for ultra-long meetings, Chain-of-Fields (`evidence_quote` → `speaker_modality` → `status`) preventing proposals/explorations from being mislabeled as Confirmed Decisions, field-level `Requested Changes & Specifications` preserving heading-vs-displayed-value distinctions, `Options & Trade-Offs` extraction, Timeline-Update vs. Deliverable deadline guards, certainty-tagged Risks (`Confirmed Blocker` vs. `System Constraint` vs. `Under Investigation`), follow-up deduplication, and calendar/transcript-grounded Team Ownership (`WFX Team`, `Merchandising Team`, etc.) instead of blank or generic `Speaker N` owners.\n"
        "  - **Publication-Grade ReportLab PDF Engine & Internal Meeting Notes Export**: Replaced CSS 2.1 Qt PDF layout with a dedicated ReportLab Platypus renderer featuring deep-navy repeating table headers, `KeepTogether` zero-orphan cards, explicit Meeting Date vs. Report Generated separation, color-coded status pills, `Page X of Y` footers, and a new **Internal Meeting Notes (.pdf)** executive memo format alongside Brief and Detailed reports.\n"
        "  - **Hardware-Adaptive 16 GB Enterprise 9B Local Model Tier**: Added optional `Qwen3.5-9B-Q4_K_M` (~5.29 GB, pinned SHA-256) in `Settings → Notetaker → Meeting AI Models` with automatic 16 GB RAM detection and safe runtime fallback to universal `Qwen3.5-4B` (8 GB+ safe floor), keeping 100% offline privacy.\n"
        "- **v2.5.0 70-Bug Reliability, AI Intelligence & Material 3 UX Release**: Fixed 70 end-to-end issues across Call Detection & Floating Pill explicit-consent/consecutive-call lifecycle, Meetings Panel folder/delete guards, Scratchpad/Command Palette, Meeting Studio & Ask VOX Material 3 contrast/streaming UX, Qwen3.5-4B/Cohere/diarization/RAG pipeline fidelity, SQLite concurrency/FTS cleanup & rich TXT/MD/HTML/PDF exports, Call-Only privacy & MP4 audio-video muxing, Google/Zoom calendar occurrence sync, Settings key alignment, System Tray status, Updater HTTP 416 resume, Entitlement offline-grace checks, and Onboarding live dictation.\n"
        "- **v2.4.3 Consecutive Meetings, Delete Protection & Action Attribution Fixes**: Fixed left-panel meeting list freezing whenever `_cancel_ask_vox` cancelled an Ask VOX stream, added active recording/finalizing protection + automatic deleted-row recovery during Select-All & Delete, cleared hiding filters on meeting save, fixed `created_at` date subtitles, unblocked consecutive Teams/Zoom detection prompts on the floating pill during background finalization (plus Windows system tray call alerts), and enforced strict muted-user owner attribution & anti-hallucination deadline grounding in meeting summaries.\n"
        "- **v2.4.2 Audit Reliability & Polish Fixes**: Clean Brief Executive Summary in Follow-Up Emails & Markdown/HTML/TXT exports (no legacy MoM metadata leakage), immediate runtime CPU/Vulkan GPU switching for Qwen3.5-4B without restart, honest GTX/Vulkan health detection in frozen builds, friendly onboarding component labels, post-update `.update_backup` cleanup, and full legacy v1 config cleanup.\n"
        "- **Seamless v1.x -> v2.4 Direct In-Place Upgrade**: Bundled `data_migration.py` inside `VoxLocal-Setup.exe`, safely migrates legacy `VoxLocal.exe` + `src/` + `data/` into `%LOCALAPPDATA%\\VOX`, cleanly replaces stale `_internal/` and Inno Setup entries, and updates Windows Apps & Features without requiring manual uninstall.\n"
        "- **Bulletproof Automatic Call Detection**: Eliminated false meeting triggers from browser developer/docs portals (`developers.zoom.us`, `marketplace.zoom.us`), landing pages, pre-join/waiting rooms, Teams Chat/Calendar tabs, and silent tabs without active microphone calls; consent prompts wait for explicit user approval.\n"
        f"\n**Installer Size:** {setup_size:,} bytes ({setup_size/(1024*1024):.1f} MB)  \n"
        f"**Installer SHA-256:** `{setup_sha}`\n"
    )
    (rel_dir / f"RELEASE_NOTES_v{version}.md").write_text(notes, encoding="utf-8")
    print("BUILD_SUMMARY=" + json.dumps(manifest_summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
