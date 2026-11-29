import { Platform } from 'react-native';
import AsyncStorage from '@react-native-async-storage/async-storage';
import { getOrCreateDeviceId } from '../lib/authSync';

const LEGACY_INVITE_KEY = 'easy_auction_invite_unlocked';
const ENTITLEMENT_STORAGE_KEY = 'easy_auction_entitlement_v2';

export interface InviteEntitlement {
  unlocked: boolean;
  plan: string;
  label: string;
  expiresAt: string | null;
  verifiedAt: string;
  source: 'supabase' | 'server' | 'legacy';
}

export function isEntitlementActive(ent: InviteEntitlement | null): boolean {
  if (!ent || !ent.unlocked) return false;
  if (!ent.expiresAt) return true;
  const expMs = new Date(ent.expiresAt).getTime();
  return Number.isFinite(expMs) && expMs > Date.now();
}

export function loadEntitlementSyncWeb(): InviteEntitlement | null {
  if (Platform.OS !== 'web' || typeof window === 'undefined') return null;
  try {
    const raw = window.localStorage.getItem(ENTITLEMENT_STORAGE_KEY);
    if (raw) {
      const parsed = JSON.parse(raw) as InviteEntitlement;
      if (isEntitlementActive(parsed)) return parsed;
    }
    if (window.localStorage.getItem(LEGACY_INVITE_KEY) === 'true') {
      return {
        unlocked: true,
        plan: 'beta_free',
        label: '베타 초대코드 적용됨',
        expiresAt: null,
        verifiedAt: new Date().toISOString(),
        source: 'legacy',
      };
    }
  } catch {}
  return null;
}

export async function loadStoredEntitlement(): Promise<InviteEntitlement | null> {
  const webSync = loadEntitlementSyncWeb();
  if (webSync) return webSync;

  try {
    const raw = await AsyncStorage.getItem(ENTITLEMENT_STORAGE_KEY);
    if (raw) {
      const parsed = JSON.parse(raw) as InviteEntitlement;
      if (isEntitlementActive(parsed)) return parsed;
    }
    const legacy = await AsyncStorage.getItem(LEGACY_INVITE_KEY);
    if (legacy === 'true') {
      return {
        unlocked: true,
        plan: 'beta_free',
        label: '베타 초대코드 적용됨',
        expiresAt: null,
        verifiedAt: new Date().toISOString(),
        source: 'legacy',
      };
    }
  } catch {}
  return null;
}

export async function saveEntitlement(ent: InviteEntitlement): Promise<void> {
  try {
    const serialized = JSON.stringify(ent);
    await AsyncStorage.setItem(ENTITLEMENT_STORAGE_KEY, serialized);
    await AsyncStorage.setItem(LEGACY_INVITE_KEY, 'true');
    if (Platform.OS === 'web' && typeof window !== 'undefined') {
      window.localStorage.setItem(ENTITLEMENT_STORAGE_KEY, serialized);
      window.localStorage.setItem(LEGACY_INVITE_KEY, 'true');
    }
  } catch {}
}

function getVerifyEndpoint(): string {
  const explicitBase = (process.env.EXPO_PUBLIC_API_BASE_URL || '').trim().replace(/\/$/, '');
  if (explicitBase) return `${explicitBase}/api/verify-invite`;
  if (Platform.OS === 'web') return '/api/verify-invite';
  return 'https://easy-auction-web.vercel.app/api/verify-invite';
}

/**
 * 12단계: 초대코드 서버 API(/api/verify-invite) 검증
 * 클라이언트 번들에 고정 코드를 내장하지 않고 서버(Vercel Serverless + Supabase)에서 검증한다.
 */
export async function verifyInviteCodeOnServer(
  rawCode: string,
  auth?: { userId?: string; accessToken?: string }
): Promise<{ ok: boolean; entitlement?: InviteEntitlement; error?: string }> {
  const code = rawCode.trim().toUpperCase();
  if (!code) {
    return { ok: false, error: '초대 코드를 입력해 주세요.' };
  }

  try {
    const deviceId = await getOrCreateDeviceId();
    const headers: Record<string, string> = {
      'Content-Type': 'application/json',
      Accept: 'application/json',
    };
    if (auth?.accessToken) {
      headers.Authorization = `Bearer ${auth.accessToken}`;
    }
    const res = await fetch(getVerifyEndpoint(), {
      method: 'POST',
      headers,
      body: JSON.stringify({
        code,
        deviceId,
        userId: auth?.userId || undefined,
      }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || !data?.unlocked) {
      return {
        ok: false,
        error: data?.error || '초대 코드가 올바르지 않거나 만료되었습니다.',
      };
    }
    const entitlement: InviteEntitlement = {
      unlocked: true,
      plan: String(data.plan || 'beta_free'),
      label: String(data.label || '초대 코드 적용됨'),
      expiresAt: data.expiresAt || null,
      verifiedAt: String(data.verifiedAt || new Date().toISOString()),
      source: data.source === 'supabase' ? 'supabase' : 'server',
    };
    await saveEntitlement(entitlement);
    return { ok: true, entitlement };
  } catch {
    return {
      ok: false,
      error: '인증 서버와 연결하지 못했습니다. 잠시 후 다시 시도해 주세요.',
    };
  }
}
