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
    "version": "2.4.2",
    "build_number": 242,
    "min_supported_version": "1.0.0",
    "channel": "stable",
    "platform": "win32",
    "arch": "x64",
    "product_name": "VOX \u2014 Local AI Voice Assistant",
    "release_date": "2026-11-30",
    "installer_url": "https://vox-voice-assistant.vercel.app/api/download/file",
    "installer_size_bytes": 227499737,
    "sha256": "ea9094398f6b1d8d31e44a9be97728edf67c61cf6fd95e6d32288be1fd2abd83",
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
      "Audit Reliability & Polish Fixes (v2.4.2): Clean Brief Executive Summary in Follow-Up Emails & Markdown/HTML/TXT exports without legacy MoM metadata leakage, immediate runtime CPU/Vulkan GPU switching for Qwen3.5-4B, honest Vulkan GPU health detection in frozen builds, friendly onboarding component labels, automatic .update_backup cleanup, and retired v1 flag enforcement.",
      "Seamless v1.x -> v2.4 Direct In-Place Upgrade: Fixed Setup bundling of data_migration.py and v1.x data migration, cleanly clears stale v1 _internal/ files and legacy Inno Setup entries, and updates Windows Installed apps without requiring manual uninstall.",
      "Bulletproof Automatic Call Detection & Redesigned Meetings Library: Stopped false auto-starts on browser docs portals, pre-join tabs, and silent pages; added Material 3 flat controls, full folder management, Comfortable vs Compact density views, 10-day Google trial, In-App Dictation, Dynamic Drawer & Zoom OAuth."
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
