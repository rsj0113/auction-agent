// Vercel Node.js Serverless Function: POST /api/verify-invite
// 12단계: 초대코드 서버 검증 & 유료화(무료체험·구독) 권한 발급 API

const DEFAULT_CODES = {
  EASYBID2026: {
    plan: 'beta_free',
    label: '이지경매 공식 베타 초대코드',
    durationDays: null,
  },
  TRIAL7DAY: {
    plan: 'trial_7d',
    label: '7일 무료 체험 패스',
    durationDays: 7,
  },
  IMJAVIP2026: {
    plan: 'vip',
    label: '임자 VIP 패스',
    durationDays: null,
  },
};

function loadEnvRegistry() {
  const merged = { ...DEFAULT_CODES };
  const raw = (process.env.INVITE_CODES_JSON || '').trim();
  if (!raw) return merged;
  try {
    const parsed = JSON.parse(raw);
    if (Array.isArray(parsed)) {
      for (const entry of parsed) {
        if (entry && typeof entry.code === 'string') {
          merged[entry.code.trim().toUpperCase()] = {
            plan: entry.plan || 'beta_free',
            label: entry.label || '초대 코드',
            durationDays: typeof entry.durationDays === 'number' ? entry.durationDays : null,
            expiresAt: entry.expiresAt || null,
          };
        }
      }
    } else if (parsed && typeof parsed === 'object') {
      for (const [k, v] of Object.entries(parsed)) {
        if (v && typeof v === 'object') {
          merged[k.trim().toUpperCase()] = v;
        }
      }
    }
  } catch {}
  return merged;
}

function mapInviteToEntitlementPlan(code, rawPlan) {
  const upper = String(code || '').trim().toUpperCase();
  const planStr = String(rawPlan || '').trim().toLowerCase();
  if (upper === 'TRIAL7DAY' || planStr === 'trial_7d' || planStr === 'trial') {
    return 'trial';
  }
  if (planStr === 'pro_monthly' || planStr === 'pro_yearly') {
    return planStr;
  }
  return 'free';
}

async function resolveVerifiedUserId(url, serviceKey, authHeader, fallbackUserId) {
  const bearer = String(authHeader || '').replace(/^Bearer\s+/i, '').trim();
  if (bearer && url && serviceKey) {
    try {
      const resp = await fetch(`${url}/auth/v1/user`, {
        headers: {
          apikey: serviceKey,
          Authorization: `Bearer ${bearer}`,
        },
      });
      if (resp.ok) {
        const user = await resp.json();
        if (user && typeof user.id === 'string' && user.id) {
          return user.id;
        }
      }
    } catch {}
  }
  const cleanId = String(fallbackUserId || '').trim();
  return /^[0-9a-f-]{36}$/i.test(cleanId) ? cleanId : null;
}

async function verifyAgainstSupabase(code, deviceId, userId, authHeader) {
  const url = (process.env.SUPABASE_URL || process.env.EXPO_PUBLIC_SUPABASE_URL || '')
    .trim()
    .replace(/\/$/, '');
  const serviceKey = (process.env.SUPABASE_SERVICE_ROLE_KEY || '').trim();
  if (!url || !serviceKey) return null;

  const headers = {
    apikey: serviceKey,
    Authorization: `Bearer ${serviceKey}`,
    'Content-Type': 'application/json',
    Accept: 'application/json',
  };

  const resp = await fetch(
    `${url}/rest/v1/invite_codes?code=eq.${encodeURIComponent(code)}&select=*&limit=1`,
    { headers }
  );
  if (!resp.ok) return null;
  const rows = await resp.json();
  if (!Array.isArray(rows) || rows.length === 0) {
    return { ok: false, status: 403, error: '유효하지 않은 초대 코드입니다.' };
  }

  const row = rows[0];
  if (!row.is_active) {
    return { ok: false, status: 403, error: '비활성화된 초대 코드입니다.' };
  }
  if (row.expires_at && new Date(row.expires_at).getTime() <= Date.now()) {
    return { ok: false, status: 403, error: '사용 기간이 만료된 초대 코드입니다.' };
  }
  if (typeof row.max_uses === 'number' && Number(row.used_count || 0) >= row.max_uses) {
    return { ok: false, status: 403, error: '선착순 사용 한도가 마감된 코드입니다.' };
  }

  const expiresAt =
    typeof row.duration_days === 'number' && row.duration_days > 0
      ? new Date(Date.now() + row.duration_days * 86_400_000).toISOString()
      : null;

  const verifiedUserId = await resolveVerifiedUserId(url, serviceKey, authHeader, userId);

  // 사용 횟수 증가 및 권한 이력 기록 (실패해도 인증은 유지)
  try {
    await fetch(`${url}/rest/v1/invite_codes?code=eq.${encodeURIComponent(code)}`, {
      method: 'PATCH',
      headers,
      body: JSON.stringify({ used_count: Number(row.used_count || 0) + 1 }),
    });
    // 12단계 하위호환 이력
    await fetch(`${url}/rest/v1/user_entitlements`, {
      method: 'POST',
      headers,
      body: JSON.stringify({
        user_id: verifiedUserId,
        device_id: deviceId || null,
        invite_code: code,
        plan: row.plan || 'beta_free',
        expires_at: expiresAt,
      }),
    });
    // 15단계 단일 기준 entitlements upsert (로그인 유저인 경우)
    if (verifiedUserId) {
      const entPlan = mapInviteToEntitlementPlan(code, row.plan);
      await fetch(`${url}/rest/v1/entitlements?on_conflict=user_id,plan,source`, {
        method: 'POST',
        headers: {
          ...headers,
          Prefer: 'resolution=merge-duplicates',
        },
        body: JSON.stringify({
          user_id: verifiedUserId,
          plan: entPlan,
          source: 'invite_code',
          status: 'active',
          expires_at: expiresAt,
          updated_at: new Date().toISOString(),
        }),
      });
      await fetch(`${url}/rest/v1/profiles?id=eq.${encodeURIComponent(verifiedUserId)}`, {
        method: 'PATCH',
        headers,
        body: JSON.stringify({ invite_code: code }),
      });
    }
  } catch {}

  return {
    ok: true,
    status: 200,
    payload: {
      ok: true,
      unlocked: true,
      source: 'supabase',
      plan: row.plan || 'beta_free',
      label: row.label || '이지경매 초대 코드',
      expiresAt,
      verifiedAt: new Date().toISOString(),
    },
  };
}

module.exports = async function handler(req, res) {
  res.setHeader('Access-Control-Allow-Origin', '*');
  res.setHeader('Access-Control-Allow-Methods', 'POST, OPTIONS');
  res.setHeader('Access-Control-Allow-Headers', 'Content-Type, Authorization');
  res.setHeader('Cache-Control', 'no-store');

  if (req.method === 'OPTIONS') {
    return res.status(204).end();
  }
  if (req.method !== 'POST') {
    return res.status(405).json({ ok: false, unlocked: false, error: 'POST 메서드만 지원합니다.' });
  }

  let body = req.body;
  if (typeof body === 'string') {
    try {
      body = JSON.parse(body);
    } catch {
      body = {};
    }
  }
  const code = String((body && body.code) || '')
    .trim()
    .toUpperCase();
  const deviceId = String((body && body.deviceId) || '').trim();
  const userId = String((body && body.userId) || '').trim();
  const authHeader = req.headers && req.headers.authorization;

  if (!code || code.length < 4 || code.length > 40) {
    return res.status(400).json({
      ok: false,
      unlocked: false,
      error: '초대 코드를 정확히 입력해 주세요.',
    });
  }

  // 1순위: Supabase invite_codes 테이블 실시간 검증 (환경변수 설정 시)
  try {
    const sbResult = await verifyAgainstSupabase(code, deviceId, userId, authHeader);
    if (sbResult) {
      if (sbResult.ok) return res.status(200).json(sbResult.payload);
      return res.status(sbResult.status || 403).json({
        ok: false,
        unlocked: false,
        error: sbResult.error,
      });
    }
  } catch {}

  // 2순위: 서버 환경변수(INVITE_CODES_JSON) + 기본 서버 레지스트리 검증
  const registry = loadEnvRegistry();
  const entry = registry[code];
  if (!entry) {
    return res.status(403).json({
      ok: false,
      unlocked: false,
      error: '초대 코드가 올바르지 않습니다. 스레드(@easy.bidlog) 프로필을 확인해 주세요.',
    });
  }

  if (entry.expiresAt && new Date(entry.expiresAt).getTime() <= Date.now()) {
    return res.status(403).json({
      ok: false,
      unlocked: false,
      error: '사용 기간이 만료된 초대 코드입니다.',
    });
  }

  const expiresAt =
    typeof entry.durationDays === 'number' && entry.durationDays > 0
      ? new Date(Date.now() + entry.durationDays * 86_400_000).toISOString()
      : null;

  return res.status(200).json({
    ok: true,
    unlocked: true,
    source: 'server',
    plan: entry.plan || 'beta_free',
    label: entry.label || '이지경매 초대 코드',
    expiresAt,
    verifiedAt: new Date().toISOString(),
  });
};
