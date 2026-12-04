const { signManifest, verifyManifest } = require('../_lib/token');

module.exports = async function handler(req, res) {
  res.setHeader('Access-Control-Allow-Origin', '*');
  res.setHeader('Access-Control-Allow-Methods', 'GET, OPTIONS');
  res.setHeader('Content-Type', 'application/json');
  res.setHeader('Cache-Control', 'no-store');

  if (req.method === 'OPTIONS') {
    return res.status(200).end();
  }

  const manifest = {
    "product_id": "vox-desktop-win64",
    "version": "2.10.1",
    "build_number": 2101,
    "min_supported_version": "1.0.0",
    "channel": "stable",
    "platform": "win32",
    "arch": "x64",
    "product_name": "VOX \u2014 Local AI Voice Assistant",
    "release_date": "2026-12-05",
    "installer_url": "https://vox-voice-assistant.vercel.app/api/download/file",
    "installer_size_bytes": 229295065,
    "sha256": "3443766b1efa046e34818228fff97a0f7793a566c582b4d2a90fce2742b6685c",
    "signature_algorithm": "Ed25519",
    "model_manifest_version": "2.1.0",
    "required_model_changes": [],
    "compatibility": {
      "os": "Windows 10 Build 19041 (64-bit) or Windows 11",
      "min_ram_gb": 8,
      "recommended_ram_gb": 16,
      "min_free_disk_gb": 12
    },
    "min_os_version": "Windows 10 Build 19041 (64-bit)",
    "mandatory": false,
    "release_notes": [
      "Floating Pill Safe Auto-Dismiss & Smart Material 3 Upcoming Meetings Popover (v2.10.1): Eliminated unintended meeting auto-joins on inactivity (including the caret-menu/hover-leave loophole and mid-call stop re-prompt loop) and enforced strict Settings gating so auto-join runs only when explicitly enabled; added a subtle thin 5-second Material 3 countdown progress line along the bottom of the floating meeting prompt card (pausing smoothly on hover/menu open and auto-dismissing cleanly on expiry) plus a direct circular X Dismiss button; fixed the floating pill Upcoming Meetings arrow popover showing 45-day-old cached events and rebuilt it in Google Material 3 Light & Dark themes with intelligent filtering (excluding past, cancelled, declined, all-day banners, free/OOF placeholders, and duplicates), active Display Time Zone pill (PST/IST), live ongoing highlighting, exact UTC countdowns, overlap badges, valid join-URL detection (Join & notes vs Start notes), graceful disconnected/sync-error states, zero hidden polling, and 150x faster DST timezone caching eliminating periodic 1.7-2.5s Calendar UI stalls.",
      "Global Multi-Timezone Calendar & 66-Bug Deep System Audit Release (v2.10.0): Switch VOX's global Display Time Zone from Settings -> General or the Calendar Time Zone Switcher popover (35 curated global business zones with pure-Python DST accuracy and zero external tzdata dependency) to instantly update all 7 Calendar views (Today, Tomorrow, This Week, Upcoming, Day, Week, Month), Mini-Month, Spotlight, Details Inspector world-time conversions, Home Upcoming Schedule, Notetaker timestamps, Exports (PDF/MD/HTML/TXT/JSON), and Intelligence relative deadline resolution; add up to 3 parallel side-by-side time zone columns in Week & Day views with exact UTC-instant half-hour/45-minute alignment (such as IST UTC+5:30 aligned cleanly on Pacific half-hour lines), +1d/-1d day-rollover badges, synchronized live time pills, and 1-click Secondary Column Header promotion to Primary; plus 66 verified system audit fixes across Core/Audio/Capture/ASR/LLM/SQLite/Security/UI/API (SQLite nested transaction safety, FK cascade deletes, 4 performance indexes, Desktop SSO CSRF/POST & avatar crash fix, fail-closed Win32 DPAPI, strict RFC 8032 Ed25519 checks, fail-closed MCP Bearer auth, mute-guard & browser capture hardening, worker-thread Qt signal safety, and -63.6% faster cold import via lazy scipy loading).",
      "2027 Google Material 3 Calendar, Hardened RFC 5545 ICS Sync & Meeting-First Home Hub (v2.9.0): Redesigned VOX Calendar with 7 distinct Google Material 3 views (Today, Tomorrow, This Week with 7-day workload distribution bar, paginated Upcoming agenda, proportional 24-hour Day View with overlap column packing & live current-time line, 5/7-day Week Time-Grid with custom-painted elided event cards & pinned All-Day strip, and responsive Month Matrix) plus Mini-Month navigator and keyboard shortcuts (T, Left/Right, D, W, M, A, R); hardened published .ics sync with zero-dependency DST-aware VTIMEZONE & ~110 Windows CLDR timezone rules, DST-safe RRULE expansion (DAILY fast-forward, WEEKLY+WKST, MONTHLY BYDAY/BYSETPOS, YEARLY), EXDATE & RECURRENCE-ID overrides, STATUS:CANCELLED & Outlook Canceled: exclusion, true VALUE=DATE All-Day SQLite persistence, Teams/Zoom/Meet footer boilerplate removal, full -45d..+120d + dynamic range browsing, and honest sync status (never reporting Healthy on offline or failed refreshes); added bidirectional Calendar <-> Recorded VOX Meeting linking (exact ID, recurring-safe Join URL, and time+title match) surfacing Summary, Transcript, Ask VOX, and Past Sessions in This Series; and elevated Home into a Meeting-First Executive Hub while keeping Voice Dictations cleanly integrated.",
      "Corner-to-Corner 2026 Google Material 3 Unification (v2.8.0): Unified every page, tab, drawer, and dialog across the desktop app under one calm Google Material 3 design language—replacing unscoped page stylesheets and flat Win95 controls with scoped M3 styles, explicit 16x16 checkboxes with crisp vector checkmarks, custom spinbox chevrons, vivid Dark Mode active toggles, and 20 new 2x DPI vector icons (zero broken tofu emoji boxes anywhere); moved permanent instructional subtitles into circular hover/click (i) info badges across Home, Dictionary, Snippets, Style, Scratchpad, Insights, Calendar, Calendar Connect, and all 6 Settings tabs; upgraded all 14 Settings dropdowns plus Dictionary, Snippets, Calendar, Scratchpad, and Call Consent dropdowns to flat vector-chevron VoxFlatComboBox controls; removed local SQLite jargon from Calendar; added gridlined charts and horizontal proportion bars in Insights; rebuilt the VOX Pro Upgrade dialog with scoped borders and full-height visible CTAs; fixed Floating Scratchpad toolbar overlap & wrapping AI chips; fixed Live Notetaker Drawer squeezed top bar, unclipped Workspace pill & wrapped lists; fixed Meeting Knowledge clipping chips with wrapping VoxFlowLayout; and fixed & mnemonic escaping across Settings and dialogs.",
      "Notetaker & Ask VOX 2026 Material 3 Overhaul (v2.7.0 — 94 Improvements): Differentiated per-meeting post-call processing from global banners with an inline 5-step progress strip inside This Meeting (calm human stage labels without PyAnnote/WeSpeaker/Cohere/Qwen jargon or emojis), tonal Step X/5 pills on the owning meeting row in the left library, and a clickable top-bar background pill explicitly naming the processing meeting when browsing elsewhere; made Ask VOX warm and conversational like Gemini/ChatGPT (first-name greetings listing real human meeting titles and dates, zero robotic lecturing, and zero leaked Meeting #300/#299 internal database IDs); moved permanent subtitle clutter into hover/click (i) info badges beside Overall Meeting Intelligence, Meeting Knowledge, Ask VOX, and meeting diagnostics; replaced all Windows 95 QComboBox dropdowns with flat Material 3 vector-chevron controls; eliminated right-edge scope clipping; added clickable follow-up chips, floating scroll-to-bottom button, ghost-free chat clearing, clickable KPI navigation cards, auto-hiding Reset button, and synced left-library selection.",
      "Smart Onboarding Tour Lifecycle & Google Material 3 Redesign (v2.6.3): Shows once for genuine first-time users on first visible open (including first Dashboard open after silent Windows login boot); never auto-shows again after Finish, Skip, Esc, or closing via X; never nags established/upgrading users with existing history; and never interrupts an active Teams/Zoom/Meet call or dictation. Replaying from Sidebar Tour, Settings, or Command Palette always resets cleanly to Step 1 and centers safely on multi-monitor/DPI screens. Redesigned all 4 steps with Google Material 3 calm whitespace (55%+ less copy), smooth OutCubic animated progress bar and morphing step indicators, gentle page reveal transitions respecting reduced motion, live-breathing obsidian Flow Bar preview, miniature Light/Dark theme swatches, 1-click segmented Flow Bar edge pills, and crisp vector icons.",
      "Call-Only Video Privacy Guard, WASAPI Call Detection & Real-Time Meeting Mute Guard (v2.6.2): Eliminated Teams Meeting compact view PiP hijacking, false full-desktop capture when minimizing Teams, and GetDC(0) occlusion leaks across VOX Notetaker/Excel/browsers/desktop; enabled Per-Monitor V2 DPI awareness, DWM shadow cropping, DPI partial-render margin trimming, clean 16:9 HD canvas normalization, multi-monitor negative coordinate clamping, and Teams/Zoom Web browser tab-switch privacy blocking; added pure-ctypes Windows 11 WASAPI live call detection (fixing missed popups when ConsentStore freezes or mic is muted), live Open Notes meeting title resolution, and real-time meeting-mute mic suppression across Teams, Zoom, Google Meet, Webex, and Windows hardware mute.",
      "Meeting Studio Scroll Layout Hotfix (v2.6.1): Eliminated large blank vertical scroll gaps in both Brief and Detailed Summary tabs caused by hidden or unlaid-out HTML sections wrapping at 0 px width before display; added auto-fitting text browsers with ancestor viewport width resolution and automatic refit on show, resize, and Brief/Detailed tab switches.",
      "Executive Meeting Intelligence, ReportLab PDF Engine & 16 GB Enterprise Model Tiering (v2.6.0): Added lossless Map-Reduce windowing for long calls, Chain-of-Fields decision grounding (separating Confirmed Decisions from Proposals & Explorations), field-level Requested Changes & Specifications preserving heading-vs-value distinctions, Options & Trade-Offs tables, Timeline-Update vs. Deliverable deadline guards, certainty-tagged Risks (Confirmed Blocker vs. System Constraint vs. Under Investigation), grounded Team Ownership (WFX Team, Merchandising Team, etc.), a publication-grade ReportLab PDF engine with a new Internal Meeting Notes (.pdf) memo mode, and optional 1-click Qwen3.5-9B Enterprise model tiering in Settings for 16 GB+ enterprise laptops (auto-falling back safely to universal Qwen3.5-4B on 8 GB systems).",
      "70-Bug Reliability, AI Intelligence & Material 3 UX Audit (v2.5.0): Fixed 70 end-to-end issues across Call Detection & explicit-consent Floating Pill prompts (never falsely showing Auto-joining), Meetings Panel folder/delete guards, Scratchpad & Command Palette, Meeting Studio & Ask VOX Material 3 contrast/streaming UX, Qwen3.5-4B/Cohere/diarization/RAG pipeline fidelity, SQLite concurrency/FTS cleanup & rich TXT/MD/HTML/PDF exports, Call-Only privacy & MP4 audio-video muxing, Google/Zoom calendar occurrence sync, Settings key alignment, System Tray status, Updater HTTP 416 resume, Entitlement offline-grace checks, and Onboarding live dictation.",
      "Consecutive Meetings, Delete Protection & Owner Attribution Fixes (v2.4.3): Fixed left-panel meeting list freezing on cancelled Ask VOX requests, added active recording/finalizing delete guard + automatic recovery on save, unblocked consecutive Microsoft Teams / Zoom floating pill prompts during background finalization (with Windows tray call alerts), and enforced strict muted-user owner attribution & anti-hallucination deadline grounding.",
      "Seamless v1.x -> v2.6 Direct In-Place Upgrade & Bulletproof Call Detection: Bundled data_migration.py, cleans stale v1 files, stops false triggers on browser docs portals and silent pages, Material 3 flat controls, folder management, 10-day trial, In-App Dictation, Dynamic Drawer & Zoom OAuth."
    ]
  };

  const privateKey = process.env.VOX_ENTITLEMENT_PRIVATE_KEY_ED25519 || process.env.ENTITLEMENT_PRIVATE_KEY_PEM;
  if (privateKey) {
    manifest.signature = signManifest(manifest, privateKey);
  } else if (!manifest.signature || !verifyManifest(manifest)) {
    return res.status(503).json({
      ok: false,
      error: 'Release manifest signing key not configured.',
    });
  }

  return res.status(200).json(manifest);
};
