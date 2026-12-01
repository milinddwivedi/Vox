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
    "version": "2.4.3",
    "build_number": 243,
    "min_supported_version": "1.0.0",
    "channel": "stable",
    "platform": "win32",
    "arch": "x64",
    "product_name": "VOX \u2014 Local AI Voice Assistant",
    "release_date": "2026-12-02",
    "installer_url": "https://vox-voice-assistant.vercel.app/api/download/file",
    "installer_size_bytes": 227502791,
    "sha256": "950513d11c5f996627076370b4d961149597ae7fd6749491c5decc2fd1b7616a",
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
      "Consecutive Meetings, Delete Protection & Owner Attribution Fixes (v2.4.3): Fixed left-panel meeting list freezing on cancelled Ask VOX requests, added active recording/finalizing delete guard + automatic recovery on save, unblocked consecutive Microsoft Teams / Zoom floating pill prompts during background finalization (with Windows tray call alerts), and enforced strict muted-user owner attribution & anti-hallucination deadline grounding.",
      "Audit Reliability & Polish Fixes (v2.4.2): Clean Brief Executive Summary in Follow-Up Emails & Markdown/HTML/TXT exports without legacy MoM metadata leakage, immediate runtime CPU/Vulkan GPU switching for Qwen3.5-4B, honest Vulkan GPU health detection in frozen builds, friendly onboarding component labels, and automatic .update_backup cleanup.",
      "Seamless v1.x -> v2.4 Direct In-Place Upgrade & Bulletproof Call Detection: Bundled data_migration.py, cleans stale v1 files, stops false triggers on browser docs portals and silent pages, Material 3 flat controls, folder management, 10-day trial, In-App Dictation, Dynamic Drawer & Zoom OAuth."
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
