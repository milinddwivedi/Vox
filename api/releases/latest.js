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
    "version": "2.4.1",
    "build_number": 241,
    "min_supported_version": "1.0.0",
    "channel": "stable",
    "platform": "win32",
    "arch": "x64",
    "product_name": "VOX \u2014 Local AI Voice Assistant",
    "release_date": "2026-11-30",
    "installer_url": "https://vox-voice-assistant.vercel.app/api/download/file",
    "installer_size_bytes": 227495722,
    "sha256": "d8547366704238f5c22573a6944160bc6540723e18a06488160d2acab85f3851",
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
      "Seamless v1.x -> v2.4 Direct In-Place Upgrade: Fixed Setup bundling of data_migration.py and v1.x data migration, cleanly clears stale v1 _internal/ files and legacy Inno Setup entries, and updates Windows Installed apps to v2.4.1 without requiring manual uninstall.",
      "Bulletproof Automatic Call Detection: Stopped false auto-starts on browser docs/developer portals, Google Meet/Teams landing & pre-join tabs, and silent browser pages without active mic audio; consent prompt cards wait for explicit user approval.",
      "Redesigned Meetings Sidebar & Full Folder Controls: Flat Material 3 dropdown controls, Create / Rename / Delete folders (preserving all meetings), working Comfortable vs Compact density views, 10-day Google trial, In-App Dictation, Dynamic Drawer & Zoom OAuth."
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
