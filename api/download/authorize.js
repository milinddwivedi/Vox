const { supabase, authenticateUser } = require('../_lib/supabase');
const { signDownloadTicket } = require('../_lib/token');

const LATEST_ARTIFACT = 'releases/2.16.2/VoxLocal-Setup.exe';

const RELEASE_CATALOG = {
  'releases/2.16.2/VoxLocal-Setup.exe': {
    version: '2.16.2',
    filename: 'VoxLocal-Setup.exe',
    sha256: '1ed90becd5ea1b189b91316b426433ae302cc26191c3f7dc29bf4c3e10ec168b',
    size_bytes: 253318084,
  },
  'releases/2.16.1/VoxLocal-Setup.exe': {
    version: '2.16.1',
    filename: 'VoxLocal-Setup.exe',
    sha256: 'a04fa9f6869977fc1ac2e5f8300c3b6f2389e305a0e8d8549cf585ac2c1df844',
    size_bytes: 253234018,
  },
  'releases/2.16.0/VoxLocal-Setup.exe': {
    version: '2.16.0',
    filename: 'VoxLocal-Setup.exe',
    sha256: 'dcf999829deaad9dde6c3cb40a7dd49869a8a074c3275d7ede5ef1677eabdecd',
    size_bytes: 253184295,
  },
  'releases/2.15.1/VoxLocal-Setup.exe': {
    version: '2.15.1',
    filename: 'VoxLocal-Setup.exe',
    sha256: '6a55b771218c58bfbe9d921941ee6399b02103f2e1132a1a202f92ca40454c49',
    size_bytes: 229758587,
  },
  'releases/2.15.0/VoxLocal-Setup.exe': {
    version: '2.15.0',
    filename: 'VoxLocal-Setup.exe',
    sha256: '2967450db9bb40fb268de6476b47196d316b1ce58308dbde955a95e508d59a8f',
    size_bytes: 229735513,
  },
  'releases/2.14.1/VoxLocal-Setup.exe': {
    version: '2.14.1',
    filename: 'VoxLocal-Setup.exe',
    sha256: 'c2168957eceb020a19b6a55686651638467a10f1af748e1aedfe68c1304bd3ce',
    size_bytes: 229641308,
  },
  'releases/2.14.0/VoxLocal-Setup.exe': {
    version: '2.14.0',
    filename: 'VoxLocal-Setup.exe',
    sha256: '85f9d8694a08e2f4e74ea51dfb99511164de27fc96cc640c9f9346978e52667a',
    size_bytes: 229648160,
  },
  'releases/2.13.1/VoxLocal-Setup.exe': {
    version: '2.13.1',
    filename: 'VoxLocal-Setup.exe',
    sha256: '49f6333cd606c8ae7e70e40a86c733b0da66d0ba595b2a06b7338960c3001bc3',
    size_bytes: 229584753,
  },
  'releases/2.13.0/VoxLocal-Setup.exe': {
    version: '2.13.0',
    filename: 'VoxLocal-Setup.exe',
    sha256: '65eeb5f2839ae37de43b5fee158f2efd11d55192edb81e3a6417bf7109e0cf81',
    size_bytes: 229579169,
  },
  'releases/2.12.1/VoxLocal-Setup.exe': {
    version: '2.12.1',
    filename: 'VoxLocal-Setup.exe',
    sha256: '1dd7534c778cceac9b394b5c9fa7f197849937a04199e616e38fdbca51a8c7d5',
    size_bytes: 229443105,
  },
  'releases/2.12.0/VoxLocal-Setup.exe': {
    version: '2.12.0',
    filename: 'VoxLocal-Setup.exe',
    sha256: '4918b6cfb320294826eb5c85d022b175ab677ec743f92efbad7a164e8ae8f696',
    size_bytes: 229427242,
  },
  'releases/2.11.0/VoxLocal-Setup.exe': {
    version: '2.11.0',
    filename: 'VoxLocal-Setup.exe',
    sha256: 'feefe6e07f4c17aefd11bf811a4ff26e650d3e2eff6c16892798c864f0aabe4b',
    size_bytes: 229419942,
  },
  'releases/2.10.2/VoxLocal-Setup.exe': {
    version: '2.10.2',
    filename: 'VoxLocal-Setup.exe',
    sha256: 'e06356dd037a5a2068f2b614f3c4eb0a45cbfeda4f213dced14758913f19bd44',
    size_bytes: 229344104,
  },
  'releases/2.10.1/VoxLocal-Setup.exe': {
    version: '2.10.1',
    filename: 'VoxLocal-Setup.exe',
    sha256: '3443766b1efa046e34818228fff97a0f7793a566c582b4d2a90fce2742b6685c',
    size_bytes: 229295065,
  },
  'releases/2.10.0/VoxLocal-Setup.exe': {
    version: '2.10.0',
    filename: 'VoxLocal-Setup.exe',
    sha256: '5f5175a6c67c8f5b279a77eccccfc0f8ac86f7a694ad51155ddcd5338c66743d',
    size_bytes: 229284834,
  },
  'releases/2.9.0/VoxLocal-Setup.exe': {
    version: '2.9.0',
    filename: 'VoxLocal-Setup.exe',
    sha256: '19574595f44770442112945a49548cc618fed27ef4e50ce83081e51683755975',
    size_bytes: 229174206,
  },
  'releases/2.8.0/VoxLocal-Setup.exe': {
    version: '2.8.0',
    filename: 'VoxLocal-Setup.exe',
    sha256: 'd821cf54a3e0a207c548758a9f8c6d1b37fc0ca06abb0f8104faca2419952163',
    size_bytes: 229073347,
  },
  'releases/2.7.0/VoxLocal-Setup.exe': {
    version: '2.7.0',
    filename: 'VoxLocal-Setup.exe',
    sha256: 'b2a2cad91c0525829ca9f06e400f5db82735ab582fa526b8b298f93034be7977',
    size_bytes: 229050886,
  },
  'releases/2.6.3/VoxLocal-Setup.exe': {
    version: '2.6.3',
    filename: 'VoxLocal-Setup.exe',
    sha256: '6a417a58023fbc5a292f35e57408bf6bbc4a7178534b65c1382408d18148f216',
    size_bytes: 229023527,
  },
  'releases/2.6.2/VoxLocal-Setup.exe': {
    version: '2.6.2',
    filename: 'VoxLocal-Setup.exe',
    sha256: 'e3f2ee51f0dd29ac0837de216c0eb45ecc22a4e1b656bfbcef5aa8547f55fa5d',
    size_bytes: 228997370,
  },
  'releases/2.6.1/VoxLocal-Setup.exe': {
    version: '2.6.1',
    filename: 'VoxLocal-Setup.exe',
    sha256: '181982ed972522665f9a448af139465318d6953bfce7f9f62fbbb3617cbe26f9',
    size_bytes: 228937688,
  },
  'releases/2.6.0/VoxLocal-Setup.exe': {
    version: '2.6.0',
    filename: 'VoxLocal-Setup.exe',
    sha256: 'b911b7134157c96e794dfc4c778cd1b9392138b3105f24b68c48d330ad14cb34',
    size_bytes: 228971465,
  },
  'releases/2.5.0/VoxLocal-Setup.exe': {
    version: '2.5.0',
    filename: 'VoxLocal-Setup.exe',
    sha256: '5024a4e2819a7d8bdd31ad3bdfa377c20b12568d8279c8e50f6ad3ad9d8691a7',
    size_bytes: 227542105,
  },
  'releases/2.4.3/VoxLocal-Setup.exe': {
    version: '2.4.3',
    filename: 'VoxLocal-Setup.exe',
    sha256: '950513d11c5f996627076370b4d961149597ae7fd6749491c5decc2fd1b7616a',
    size_bytes: 227502791,
  },
  'releases/2.4.2/VoxLocal-Setup.exe': {
    version: '2.4.2',
    filename: 'VoxLocal-Setup.exe',
    sha256: 'ea9094398f6b1d8d31e44a9be97728edf67c61cf6fd95e6d32288be1fd2abd83',
    size_bytes: 227499737,
  },
  'releases/2.4.1/VoxLocal-Setup.exe': {
    version: '2.4.1',
    filename: 'VoxLocal-Setup.exe',
    sha256: 'd8547366704238f5c22573a6944160bc6540723e18a06488160d2acab85f3851',
    size_bytes: 227495722,
  },
  'releases/2.4.0/VoxLocal-Setup.exe': {
    version: '2.4.0',
    filename: 'VoxLocal-Setup.exe',
    sha256: '0f7a36b3d470efddf8247b25daed39bd9c9ae4e09c8378f350ffe4ba17878ad4',
    size_bytes: 227483814,
  },
  'releases/2.3.0/VoxLocal-Setup.exe': {
    version: '2.3.0',
    filename: 'VoxLocal-Setup.exe',
    sha256: '4944fb00abe36499619c5fa44d15a040695bd57afa07a7082eb944a7d163e5aa',
    size_bytes: 227427919,
  },
  'releases/2.1.0/VoxLocal-Setup.exe': {
    version: '2.1.0',
    filename: 'VoxLocal-Setup.exe',
    sha256: '7ae6361d16fd851b8ef1abace8dba00fbf514f664b04d99abbd7373b840450ad',
    size_bytes: 227486842,
  },
  'releases/2.0.0/VoxLocal-Setup.exe': {
    version: '2.0.0',
    filename: 'VoxLocal-Setup.exe',
    sha256: '04fff45c3bb4ec484f31a071320d5bed1e440d505497f0a82d3eb7480610f977',
    size_bytes: 129089386,
  },
  'releases/1.0.13/VoxLocal-Setup.exe': {
    version: '1.0.13',
    filename: 'VoxLocal-Setup.exe',
    sha256: '1a64e568805c718bd2b825b430a3488a08c38db8ef1a43b799f2a9f8d940cde7',
    size_bytes: 56393405,
  },
  'VoxLocal-Setup.exe': {
    version: '2.16.2',
    filename: 'VoxLocal-Setup.exe',
    sha256: '1ed90becd5ea1b189b91316b426433ae302cc26191c3f7dc29bf4c3e10ec168b',
    size_bytes: 253318084,
  },
};

module.exports = async function handler(req, res) {
  res.setHeader('Access-Control-Allow-Origin', '*');
  res.setHeader('Access-Control-Allow-Methods', 'POST, OPTIONS');
  res.setHeader('Access-Control-Allow-Headers', 'Content-Type, Authorization');
  res.setHeader('Cache-Control', 'no-store');

  if (req.method === 'OPTIONS') {
    return res.status(200).end();
  }

  if (req.method !== 'POST') {
    return res.status(405).json({ ok: false, error: 'Method not allowed' });
  }

  try {
    // 1. Strictly enforce Google / Supabase user authentication on backend
    let user = null;
    try {
      user = await authenticateUser(req);
    } catch (authErr) {
      user = null;
    }

    if (!user || !user.id) {
      return res.status(401).json({
        ok: false,
        code: 'AUTH_REQUIRED',
        error: 'Authentication required. Please sign in with Google to download VOX.',
      });
    }

    // 1b. Reject disabled / suspended / ineligible accounts
    if (supabase && typeof supabase.from === 'function') {
      try {
        const { data: profile } = await supabase
          .from('profiles')
          .select('id, status, account_status')
          .eq('id', user.id)
          .maybeSingle();
        const acctStatus = String((profile && (profile.account_status || profile.status)) || '').toLowerCase();
        if (profile && ['disabled', 'suspended', 'ineligible', 'revoked'].includes(acctStatus)) {
          return res.status(403).json({
            ok: false,
            code: 'ACCOUNT_INELIGIBLE',
            error: 'Your account is currently suspended or ineligible to download this release.',
          });
        }
      } catch (profErr) {
        // Non-fatal if profile table omits optional status columns
      }
    }

    // 2. Validate requested artifact against strict allowlist
    const requestedArtifact = (req.body && req.body.artifact) || LATEST_ARTIFACT;
    const metadata = RELEASE_CATALOG[requestedArtifact];
    if (!metadata) {
      return res.status(404).json({
        ok: false,
        error: 'Requested release artifact does not exist or is deprecated.',
      });
    }

    // 3. Issue short-lived signed download ticket (bypass Supabase Storage for v2.1.0+ / direct release origin)
    const expiresInSec = 120;
    const skipSupabaseStorage =
      Boolean((process.env.VOX_RELEASE_DOWNLOAD_URL || '').trim()) ||
      metadata.version === '2.16.2' ||
      metadata.version === '2.16.1' ||
      metadata.version === '2.16.0' ||
      metadata.version === '2.15.1' ||
      metadata.version === '2.15.0' ||
      metadata.version === '2.14.1' ||
      metadata.version === '2.14.0' ||
      metadata.version === '2.13.1' ||
      metadata.version === '2.13.0' ||
      metadata.version === '2.12.1' ||
      metadata.version === '2.12.0' ||
      metadata.version === '2.11.0' ||
      metadata.version === '2.10.2' ||
      metadata.version === '2.10.1' ||
      metadata.version === '2.10.0' ||
      metadata.version === '2.9.0' ||
      metadata.version === '2.8.0' ||
      metadata.version === '2.7.0' ||
      metadata.version === '2.6.3' ||
      metadata.version === '2.6.2' ||
      metadata.version === '2.6.1' ||
      metadata.version === '2.6.0' ||
      metadata.version === '2.5.0' ||
      metadata.version === '2.4.3' ||
      metadata.version === '2.4.2' ||
      metadata.version === '2.4.1' ||
      metadata.version === '2.4.0' ||
      metadata.version === '2.3.0' ||
      metadata.version === '2.1.0';
    let downloadUrl = null;
    if (!skipSupabaseStorage) {
      try {
        if (supabase && supabase.storage) {
          const { data, error } = await supabase.storage
            .from('vox-releases')
            .createSignedUrl(requestedArtifact, expiresInSec);
          if (!error && data && data.signedUrl) {
            downloadUrl = data.signedUrl;
          }
        }
      } catch (storageErr) {
        // Fall through to signed ticket endpoint
      }
    }

    if (!downloadUrl) {
      const ticket = signDownloadTicket({
        user_id: user.id,
        artifact: requestedArtifact,
        version: metadata.version,
        sha256: metadata.sha256,
        exp: Math.floor(Date.now() / 1000) + expiresInSec,
      });
      const host = (req.headers && (req.headers['x-forwarded-host'] || req.headers.host)) || '';
      const isLocalHost = /^localhost(?::|$)|^127\.0\.0\.1(?::|$)/i.test(host);
      const proto = (req.headers && req.headers['x-forwarded-proto']) || (isLocalHost ? 'http' : 'https');
      downloadUrl = host
        ? `${proto}://${host}/api/download/file?ticket=${encodeURIComponent(ticket)}`
        : `/api/download/file?ticket=${encodeURIComponent(ticket)}`;
    }

    return res.status(200).json({
      ok: true,
      download_url: downloadUrl,
      version: metadata.version,
      filename: metadata.filename,
      sha256: metadata.sha256,
      size_bytes: metadata.size_bytes,
      expires_in_sec: expiresInSec,
      user: {
        id: user.id,
        email: user.email || '',
      },
    });
  } catch (err) {
    console.error('Download authorization error');
    return res.status(500).json({
      ok: false,
      error: 'Internal authorization error',
    });
  }
};
