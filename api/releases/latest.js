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
    "version": "2.6.1",
    "build_number": 261,
    "min_supported_version": "1.0.0",
    "channel": "stable",
    "platform": "win32",
    "arch": "x64",
    "product_name": "VOX \u2014 Local AI Voice Assistant",
    "release_date": "2026-12-04",
    "installer_url": "https://vox-voice-assistant.vercel.app/api/download/file",
    "installer_size_bytes": 228937688,
    "sha256": "181982ed972522665f9a448af139465318d6953bfce7f9f62fbbb3617cbe26f9",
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
