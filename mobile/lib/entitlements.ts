import { getSupabaseConfig } from './supabase';

export interface EntitlementState {
  plan: string; // free | trial | pro_monthly | pro_yearly
  unlocked: boolean;
  expiresAt: string | null;
  source: string; // invite_code | toss_web | apple_iap | google_iap
  status: string; // active | canceled | expired
}

export interface UserProfile {
  id: string;
  provider: 'kakao' | 'apple' | 'email';
  nickname: string;
  email: string;
  inviteCode: string | null;
}

const PLAN_PRIORITY: Record<string, number> = {
  pro_yearly: 4,
  pro_monthly: 3,
  free: 2,
  trial: 1,
};

export function isCloudEntitlementRowActive(row: {
  status?: string;
  expires_at?: string | null;
}): boolean {
  if (row?.status !== 'active') return false;
  if (!row.expires_at) return true;
  const expMs = new Date(row.expires_at).getTime();
  return Number.isFinite(expMs) && expMs > Date.now();
}

/**
 * 15단계: Supabase `public.entitlements` 단일 기준 조회
 * 키 없음 · 테이블 없음 · 네트워크 실패 시 절대 예외를 던지지 않고 null 반환.
 */
export async function fetchEntitlement(
  userId: string,
  accessToken?: string
): Promise<EntitlementState | null> {
  if (!userId) return null;
  const { enabled, url, anonKey } = getSupabaseConfig();
  if (!enabled) return null;

  try {
    const res = await fetch(
      `${url}/rest/v1/entitlements?select=plan,source,status,expires_at,updated_at&user_id=eq.${encodeURIComponent(
        userId
      )}&order=updated_at.desc`,
      {
        headers: {
          apikey: anonKey,
          Authorization: `Bearer ${accessToken || anonKey}`,
          Accept: 'application/json',
        },
      }
    );
    if (!res.ok) return null;
    const rows = (await res.json()) as Array<{
      plan?: string;
      source?: string;
      status?: string;
      expires_at?: string | null;
    }>;
    if (!Array.isArray(rows) || rows.length === 0) {
      return {
        plan: 'none',
        unlocked: false,
        expiresAt: null,
        source: 'none',
        status: 'expired',
      };
    }

    const activeRows = rows.filter(isCloudEntitlementRowActive);
    if (activeRows.length > 0) {
      activeRows.sort(
        (a, b) => (PLAN_PRIORITY[b.plan || ''] || 0) - (PLAN_PRIORITY[a.plan || ''] || 0)
      );
      const best = activeRows[0];
      return {
        plan: String(best.plan || 'free'),
        unlocked: true,
        expiresAt: best.expires_at || null,
        source: String(best.source || 'invite_code'),
        status: String(best.status || 'active'),
      };
    }

    const latest = rows[0];
    return {
      plan: String(latest.plan || 'none'),
      unlocked: false,
      expiresAt: latest.expires_at || null,
      source: String(latest.source || 'invite_code'),
      status: String(latest.status || 'expired'),
    };
  } catch {
    return null;
  }
}

export async function fetchUserProfile(
  userId: string,
  accessToken?: string
): Promise<UserProfile | null> {
  if (!userId) return null;
  const { enabled, url, anonKey } = getSupabaseConfig();
  if (!enabled) return null;

  try {
    const res = await fetch(
      `${url}/rest/v1/profiles?select=id,provider,nickname,email,invite_code&id=eq.${encodeURIComponent(
        userId
      )}&limit=1`,
      {
        headers: {
          apikey: anonKey,
          Authorization: `Bearer ${accessToken || anonKey}`,
          Accept: 'application/json',
        },
      }
    );
    if (!res.ok) return null;
    const rows = (await res.json()) as Array<Record<string, any>>;
    if (!Array.isArray(rows) || rows.length === 0) return null;
    const r = rows[0];
    const prov = r.provider === 'kakao' || r.provider === 'apple' ? r.provider : 'email';
    return {
      id: String(r.id || userId),
      provider: prov,
      nickname: String(r.nickname || ''),
      email: String(r.email || ''),
      inviteCode: r.invite_code ? String(r.invite_code) : null,
    };
  } catch {
    return null;
  }
}

export function formatEntitlementLabel(ent: EntitlementState | null): string {
  if (!ent || !ent.unlocked) return '이용권 미등록 (무료 2건)';
  if (ent.plan === 'pro_yearly') return 'Pro 연간 이용권 활성';
  if (ent.plan === 'pro_monthly') return 'Pro 월간 이용권 활성';
  if (ent.plan === 'trial') {
    if (ent.expiresAt) {
      const d = new Date(ent.expiresAt);
      if (!Number.isNaN(d.getTime())) {
        return `7일 체험 활성 (~${d.getMonth() + 1}/${d.getDate()})`;
      }
    }
    return '7일 체험 이용권 활성';
  }
  return '베타 무료 이용권 활성';
}
