import { Linking, Platform } from 'react-native';
import AsyncStorage from '@react-native-async-storage/async-storage';
import * as ExpoLinking from 'expo-linking';
import { FeedItem } from '../types/feed';
import { getSupabaseConfig } from './supabase';

const AUTH_SESSION_STORAGE_KEY = '@easy_auction_auth_session_v1';

export type AuthProvider = 'kakao' | 'apple' | 'email';

export interface SupabaseAuthSession {
  accessToken: string;
  refreshToken: string;
  userId: string;
  email: string;
  provider?: AuthProvider;
  nickname?: string;
  expiresAt: number; // unix epoch ms
}

export function isCloudSyncEnabled(): boolean {
  return getSupabaseConfig().enabled;
}

export async function loadStoredAuthSession(): Promise<SupabaseAuthSession | null> {
  try {
    const raw = await AsyncStorage.getItem(AUTH_SESSION_STORAGE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as SupabaseAuthSession;
    if (!parsed?.accessToken || !parsed?.userId) return null;
    return parsed;
  } catch {
    return null;
  }
}

export async function saveAuthSession(session: SupabaseAuthSession | null): Promise<void> {
  try {
    if (!session) {
      await AsyncStorage.removeItem(AUTH_SESSION_STORAGE_KEY);
    } else {
      await AsyncStorage.setItem(AUTH_SESSION_STORAGE_KEY, JSON.stringify(session));
    }
  } catch {}
}

function normalizeProvider(raw: unknown): AuthProvider {
  if (raw === 'kakao' || raw === 'apple') return raw;
  return 'email';
}

function getOAuthRedirectUrl(): string {
  if (Platform.OS === 'web' && typeof window !== 'undefined') {
    return `${window.location.origin}/favorites`;
  }
  return ExpoLinking.createURL('/favorites');
}

export interface SocialSignInResult {
  ok: boolean;
  redirected?: boolean;
  notConfigured?: boolean;
  error?: string;
}

async function signInWithOAuthProvider(provider: 'kakao' | 'apple'): Promise<SocialSignInResult> {
  const { enabled, url } = getSupabaseConfig();
  if (!enabled) {
    return {
      ok: false,
      notConfigured: true,
      error: '준비 중 · Supabase 연결 후 활성화됩니다.',
    };
  }

  const redirectTo = getOAuthRedirectUrl();
  const authUrl = `${url}/auth/v1/authorize?provider=${encodeURIComponent(
    provider
  )}&redirect_to=${encodeURIComponent(redirectTo)}`;

  try {
    if (Platform.OS === 'web' && typeof window !== 'undefined') {
      window.location.assign(authUrl);
      return { ok: true, redirected: true };
    }
    await Linking.openURL(authUrl);
    return { ok: true, redirected: true };
  } catch (err: any) {
    return {
      ok: false,
      error: err?.message || '소셜 로그인 창을 열지 못했습니다.',
    };
  }
}

/** 15단계: 카카오 1초 로그인 (Supabase 미연결 시 네트워크 요청 없이 안내 반환) */
export async function signInWithKakao(): Promise<SocialSignInResult> {
  return signInWithOAuthProvider('kakao');
}

/** 15단계: 애플 로그인 (Supabase 미연결 시 네트워크 요청 없이 안내 반환) */
export async function signInWithApple(): Promise<SocialSignInResult> {
  return signInWithOAuthProvider('apple');
}

/** OAuth 리다이렉트 복귀 URL(#access_token=... 또는 ?code=...)에서 세션 복원 */
export async function completeOAuthFromUrl(rawUrl?: string): Promise<SupabaseAuthSession | null> {
  const { enabled, url, anonKey } = getSupabaseConfig();
  if (!enabled) return null;

  const targetUrl =
    rawUrl || (Platform.OS === 'web' && typeof window !== 'undefined' ? window.location.href : '');
  if (!targetUrl) return null;

  try {
    const hashIdx = targetUrl.indexOf('#');
    const queryIdx = targetUrl.indexOf('?');
    const hashParams = new URLSearchParams(hashIdx >= 0 ? targetUrl.slice(hashIdx + 1) : '');
    const queryParams = new URLSearchParams(
      queryIdx >= 0 ? targetUrl.slice(queryIdx + 1, hashIdx >= 0 ? hashIdx : undefined) : ''
    );

    const accessToken = hashParams.get('access_token') || queryParams.get('access_token') || '';
    const refreshToken = hashParams.get('refresh_token') || queryParams.get('refresh_token') || '';
    const expiresIn = Number(hashParams.get('expires_in') || queryParams.get('expires_in') || 3600);
    if (!accessToken) return null;

    const userRes = await fetch(`${url}/auth/v1/user`, {
      headers: {
        apikey: anonKey,
        Authorization: `Bearer ${accessToken}`,
      },
    });
    if (!userRes.ok) return null;
    const userData = await userRes.json();
    if (!userData?.id) return null;

    const meta = userData.user_metadata || {};
    const appMeta = userData.app_metadata || {};
    const session: SupabaseAuthSession = {
      accessToken,
      refreshToken,
      userId: String(userData.id),
      email: String(userData.email || ''),
      provider: normalizeProvider(appMeta.provider),
      nickname: String(meta.nickname || meta.name || meta.full_name || ''),
      expiresAt: Date.now() + expiresIn * 1000,
    };
    await saveAuthSession(session);

    if (Platform.OS === 'web' && typeof window !== 'undefined' && hashIdx >= 0) {
      window.history.replaceState(null, '', window.location.pathname);
    }
    return session;
  } catch {
    return null;
  }
}

export async function getSession(): Promise<SupabaseAuthSession | null> {
  const stored = await loadStoredAuthSession();
  if (!stored) return null;
  return ensureFreshSession(stored);
}

export async function signOut(): Promise<void> {
  const stored = await loadStoredAuthSession();
  const { enabled, url, anonKey } = getSupabaseConfig();
  await saveAuthSession(null);
  if (enabled && stored?.accessToken) {
    try {
      await fetch(`${url}/auth/v1/logout`, {
        method: 'POST',
        headers: {
          apikey: anonKey,
          Authorization: `Bearer ${stored.accessToken}`,
        },
      });
    } catch {}
  }
}

/** Supabase Auth: 이메일 OTP(6자리 인증번호) 발송 */
export async function requestEmailOtp(email: string): Promise<{ ok: boolean; error?: string }> {
  const { enabled, url, anonKey } = getSupabaseConfig();
  if (!enabled) {
    return { ok: false, error: '클라우드 계정 서버(Supabase)가 아직 연결되지 않았습니다.' };
  }
  const cleanEmail = email.trim().toLowerCase();
  if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(cleanEmail)) {
    return { ok: false, error: '올바른 이메일 주소를 입력해 주세요.' };
  }

  try {
    const res = await fetch(`${url}/auth/v1/otp`, {
      method: 'POST',
      headers: {
        apikey: anonKey,
        'Content-Type': 'application/json',
      },
      body: JSON.stringify({ email: cleanEmail, create_user: true }),
    });
    if (!res.ok) {
      const body = await res.json().catch(() => ({}));
      return { ok: false, error: body?.msg || body?.error_description || `요청 실패 (${res.status})` };
    }
    return { ok: true };
  } catch (err: any) {
    return { ok: false, error: err?.message || '네트워크 오류가 발생했습니다.' };
  }
}

/** Supabase Auth: 이메일 OTP 검증 및 세션 발급 */
export async function verifyEmailOtp(
  email: string,
  token: string
): Promise<{ ok: boolean; session?: SupabaseAuthSession; error?: string }> {
  const { enabled, url, anonKey } = getSupabaseConfig();
  if (!enabled) {
    return { ok: false, error: '클라우드 계정 서버(Supabase)가 아직 연결되지 않았습니다.' };
  }
  const cleanEmail = email.trim().toLowerCase();
  const cleanToken = token.trim();
  if (cleanToken.length < 6) {
    return { ok: false, error: '이메일로 받은 6자리 인증번호를 입력해 주세요.' };
  }

  try {
    const res = await fetch(`${url}/auth/v1/verify`, {
      method: 'POST',
      headers: {
        apikey: anonKey,
        'Content-Type': 'application/json',
      },
      body: JSON.stringify({ email: cleanEmail, token: cleanToken, type: 'email' }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || !data?.access_token || !data?.user?.id) {
      return {
        ok: false,
        error: data?.msg || data?.error_description || '인증번호가 올바르지 않거나 만료되었습니다.',
      };
    }
    const session: SupabaseAuthSession = {
      accessToken: data.access_token,
      refreshToken: data.refresh_token || '',
      userId: data.user.id,
      email: data.user.email || cleanEmail,
      expiresAt: Date.now() + Number(data.expires_in || 3600) * 1000,
    };
    await saveAuthSession(session);
    return { ok: true, session };
  } catch (err: any) {
    return { ok: false, error: err?.message || '인증 요청 중 오류가 발생했습니다.' };
  }
}

/** Supabase Auth 세션 토큰 갱신 (만료 임박 시) */
export async function ensureFreshSession(
  session: SupabaseAuthSession | null
): Promise<SupabaseAuthSession | null> {
  if (!session) return null;
  if (session.expiresAt > Date.now() + 60_000) return session;
  if (!session.refreshToken) return null;

  const { enabled, url, anonKey } = getSupabaseConfig();
  if (!enabled) return null;

  try {
    const res = await fetch(`${url}/auth/v1/token?grant_type=refresh_token`, {
      method: 'POST',
      headers: {
        apikey: anonKey,
        'Content-Type': 'application/json',
      },
      body: JSON.stringify({ refresh_token: session.refreshToken }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || !data?.access_token) {
      await saveAuthSession(null);
      return null;
    }
    const next: SupabaseAuthSession = {
      accessToken: data.access_token,
      refreshToken: data.refresh_token || session.refreshToken,
      userId: data.user?.id || session.userId,
      email: data.user?.email || session.email,
      expiresAt: Date.now() + Number(data.expires_in || 3600) * 1000,
    };
    await saveAuthSession(next);
    return next;
  } catch {
    return session;
  }
}

/** Supabase public.user_favorites 전체 조회 */
export async function fetchCloudFavorites(session: SupabaseAuthSession): Promise<FeedItem[] | null> {
  const { enabled, url, anonKey } = getSupabaseConfig();
  if (!enabled) return null;
  const fresh = await ensureFreshSession(session);
  if (!fresh) return null;

  try {
    const res = await fetch(
      `${url}/rest/v1/user_favorites?select=case_number,item_snapshot,created_at&user_id=eq.${encodeURIComponent(
        fresh.userId
      )}&order=created_at.desc`,
      {
        headers: {
          apikey: anonKey,
          Authorization: `Bearer ${fresh.accessToken}`,
          Accept: 'application/json',
        },
      }
    );
    if (!res.ok) return null;
    const rows = (await res.json()) as Array<{ case_number: string; item_snapshot?: FeedItem }>;
    if (!Array.isArray(rows)) return null;
    return rows
      .map((r) => (r.item_snapshot && r.item_snapshot.case_number ? r.item_snapshot : null))
      .filter((x): x is FeedItem => Boolean(x));
  } catch {
    return null;
  }
}

/** Supabase public.user_favorites 단건/다건 Upsert */
export async function upsertCloudFavorites(
  session: SupabaseAuthSession,
  items: FeedItem[]
): Promise<boolean> {
  const { enabled, url, anonKey } = getSupabaseConfig();
  if (!enabled || items.length === 0) return false;
  const fresh = await ensureFreshSession(session);
  if (!fresh) return false;

  try {
    const rows = items.map((it) => ({
      user_id: fresh.userId,
      case_number: it.case_number,
      item_snapshot: it,
    }));
    const res = await fetch(`${url}/rest/v1/user_favorites?on_conflict=user_id,case_number`, {
      method: 'POST',
      headers: {
        apikey: anonKey,
        Authorization: `Bearer ${fresh.accessToken}`,
        'Content-Type': 'application/json',
        Prefer: 'resolution=merge-duplicates',
      },
      body: JSON.stringify(rows),
    });
    return res.ok;
  } catch {
    return false;
  }
}

/** Supabase public.user_favorites 단건 삭제 */
export async function deleteCloudFavorite(
  session: SupabaseAuthSession,
  caseNumber: string
): Promise<boolean> {
  const { enabled, url, anonKey } = getSupabaseConfig();
  if (!enabled) return false;
  const fresh = await ensureFreshSession(session);
  if (!fresh) return false;

  try {
    const res = await fetch(
      `${url}/rest/v1/user_favorites?user_id=eq.${encodeURIComponent(
        fresh.userId
      )}&case_number=eq.${encodeURIComponent(caseNumber)}`,
      {
        method: 'DELETE',
        headers: {
          apikey: anonKey,
          Authorization: `Bearer ${fresh.accessToken}`,
        },
      }
    );
    return res.ok;
  } catch {
    return false;
  }
}

/**
 * 기기 간 즉시 동기화 코드 생성 (Supabase 미연결 상태에서도 아이폰↔PC 1초 이전 지원)
 * 포맷: EBFAV1:<사건번호1>,<사건번호2>,...
 */
export function encodeFavoritesSyncCode(favorites: FeedItem[]): string {
  const cases = Array.from(new Set(favorites.map((f) => f.case_number.trim()).filter(Boolean)));
  if (cases.length === 0) return '';
  return `EBFAV1:${cases.join(',')}`;
}

export function decodeFavoritesSyncCode(raw: string): string[] {
  const cleaned = (raw || '').trim();
  if (!cleaned) return [];
  const body = cleaned.startsWith('EBFAV1:') ? cleaned.slice(7) : cleaned;
  return Array.from(
    new Set(
      body
        .split(/[\s,;|]+/)
        .map((s) => s.trim())
        .filter((s) => s.length >= 5)
    )
  );
}

/** 기기 식별자 (익명 기기별 동기화/권한 식별용) */
const DEVICE_ID_KEY = '@easy_auction_device_id_v1';
export async function getOrCreateDeviceId(): Promise<string> {
  try {
    const existing = await AsyncStorage.getItem(DEVICE_ID_KEY);
    if (existing) return existing;
    const next = `dev_${Platform.OS}_${Date.now().toString(36)}_${Math.random()
      .toString(36)
      .slice(2, 10)}`;
    await AsyncStorage.setItem(DEVICE_ID_KEY, next);
    return next;
  } catch {
    return `dev_${Platform.OS}_ephemeral`;
  }
}
