import React, { createContext, useContext, useState, useEffect, useCallback } from 'react';
import AsyncStorage from '@react-native-async-storage/async-storage';
import { FeedItem } from '../types/feed';
import {
  SupabaseAuthSession,
  isCloudSyncEnabled,
  loadStoredAuthSession,
  saveAuthSession,
  requestEmailOtp,
  verifyEmailOtp,
  fetchCloudFavorites,
  upsertCloudFavorites,
  deleteCloudFavorite,
  encodeFavoritesSyncCode,
  decodeFavoritesSyncCode,
} from '../lib/authSync';

interface FavoritesContextType {
  favorites: FeedItem[];
  isFavorite: (caseNumber: string) => boolean;
  toggleFavorite: (item: FeedItem) => Promise<void>;
  // 11단계: 유저별 계정 & 기기 간 동기화 API
  cloudAvailable: boolean;
  authSession: SupabaseAuthSession | null;
  isSyncing: boolean;
  lastSyncedAt: string | null;
  sendLoginCode: (email: string) => Promise<{ ok: boolean; error?: string }>;
  confirmLoginCode: (email: string, code: string) => Promise<{ ok: boolean; error?: string }>;
  signOutAccount: () => Promise<void>;
  syncNow: () => Promise<void>;
  exportSyncCode: () => string;
  importSyncCode: (rawCode: string, allItems: FeedItem[]) => Promise<{ added: number; total: number }>;
}

const STORAGE_KEY = '@easy_auction_favorites_v1';

const FavoritesContext = createContext<FavoritesContextType>({
  favorites: [],
  isFavorite: () => false,
  toggleFavorite: async () => {},
  cloudAvailable: false,
  authSession: null,
  isSyncing: false,
  lastSyncedAt: null,
  sendLoginCode: async () => ({ ok: false }),
  confirmLoginCode: async () => ({ ok: false }),
  signOutAccount: async () => {},
  syncNow: async () => {},
  exportSyncCode: () => '',
  importSyncCode: async () => ({ added: 0, total: 0 }),
});

function mergeFavoritesLists(primary: FeedItem[], secondary: FeedItem[]): FeedItem[] {
  const seen = new Set<string>();
  const merged: FeedItem[] = [];
  for (const item of [...primary, ...secondary]) {
    if (!item?.case_number || seen.has(item.case_number)) continue;
    seen.add(item.case_number);
    merged.push(item);
  }
  return merged;
}

export const FavoritesProvider: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const [favorites, setFavorites] = useState<FeedItem[]>([]);
  const [authSession, setAuthSession] = useState<SupabaseAuthSession | null>(null);
  const [isSyncing, setIsSyncing] = useState(false);
  const [lastSyncedAt, setLastSyncedAt] = useState<string | null>(null);
  const cloudAvailable = isCloudSyncEnabled();

  const persistLocal = useCallback(async (items: FeedItem[]) => {
    try {
      await AsyncStorage.setItem(STORAGE_KEY, JSON.stringify(items));
    } catch (e) {
      console.error('Failed to persist favorites', e);
    }
  }, []);

  const syncWithCloud = useCallback(
    async (session: SupabaseAuthSession, localItems: FeedItem[]) => {
      if (!cloudAvailable) return;
      setIsSyncing(true);
      try {
        const cloudItems = await fetchCloudFavorites(session);
        if (cloudItems !== null) {
          const merged = mergeFavoritesLists(localItems, cloudItems);
          setFavorites(merged);
          await persistLocal(merged);
          // 로컬에만 있던 항목을 클라우드에 업로드
          const cloudIds = new Set(cloudItems.map((c) => c.case_number));
          const localOnly = localItems.filter((l) => !cloudIds.has(l.case_number));
          if (localOnly.length > 0) {
            await upsertCloudFavorites(session, localOnly);
          }
          setLastSyncedAt(new Date().toISOString());
        }
      } finally {
        setIsSyncing(false);
      }
    },
    [cloudAvailable, persistLocal]
  );

  useEffect(() => {
    let cancelled = false;
    (async () => {
      let localList: FeedItem[] = [];
      try {
        const stored = await AsyncStorage.getItem(STORAGE_KEY);
        if (stored) {
          const parsed = JSON.parse(stored);
          if (Array.isArray(parsed)) localList = parsed;
        }
      } catch (e) {
        console.error('Failed to load favorites', e);
      }
      if (!cancelled) {
        setFavorites(localList);
      }
      if (cloudAvailable) {
        const session = await loadStoredAuthSession();
        if (!cancelled && session) {
          setAuthSession(session);
          await syncWithCloud(session, localList);
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [cloudAvailable, syncWithCloud]);

  const isFavorite = useCallback(
    (caseNumber: string) => favorites.some((f) => f.case_number === caseNumber),
    [favorites]
  );

  const toggleFavorite = useCallback(
    async (item: FeedItem) => {
      const exists = favorites.some((f) => f.case_number === item.case_number);
      const updated = exists
        ? favorites.filter((f) => f.case_number !== item.case_number)
        : [item, ...favorites];
      setFavorites(updated);
      await persistLocal(updated);

      if (cloudAvailable && authSession) {
        try {
          if (exists) {
            await deleteCloudFavorite(authSession, item.case_number);
          } else {
            await upsertCloudFavorites(authSession, [item]);
          }
          setLastSyncedAt(new Date().toISOString());
        } catch (e) {
          console.warn('Cloud favorite sync warning:', e);
        }
      }
    },
    [favorites, persistLocal, cloudAvailable, authSession]
  );

  const sendLoginCode = useCallback(async (email: string) => {
    return requestEmailOtp(email);
  }, []);

  const confirmLoginCode = useCallback(
    async (email: string, code: string) => {
      const res = await verifyEmailOtp(email, code);
      if (res.ok && res.session) {
        setAuthSession(res.session);
        await syncWithCloud(res.session, favorites);
      }
      return { ok: res.ok, error: res.error };
    },
    [favorites, syncWithCloud]
  );

  const signOutAccount = useCallback(async () => {
    setAuthSession(null);
    setLastSyncedAt(null);
    await saveAuthSession(null);
  }, []);

  const syncNow = useCallback(async () => {
    if (!authSession) return;
    await syncWithCloud(authSession, favorites);
  }, [authSession, favorites, syncWithCloud]);

  const exportSyncCode = useCallback(() => encodeFavoritesSyncCode(favorites), [favorites]);

  const importSyncCode = useCallback(
    async (rawCode: string, allItems: FeedItem[]) => {
      const caseNumbers = decodeFavoritesSyncCode(rawCode);
      if (caseNumbers.length === 0) {
        return { added: 0, total: favorites.length };
      }
      const byCase = new Map<string, FeedItem>();
      for (const it of allItems) {
        byCase.set(it.case_number, it);
      }
      const existingIds = new Set(favorites.map((f) => f.case_number));
      const toAdd: FeedItem[] = [];
      for (const cn of caseNumbers) {
        if (existingIds.has(cn)) continue;
        const found = byCase.get(cn);
        if (found) toAdd.push(found);
      }
      if (toAdd.length === 0) {
        return { added: 0, total: favorites.length };
      }
      const merged = mergeFavoritesLists(toAdd, favorites);
      setFavorites(merged);
      await persistLocal(merged);
      if (cloudAvailable && authSession) {
        await upsertCloudFavorites(authSession, toAdd);
        setLastSyncedAt(new Date().toISOString());
      }
      return { added: toAdd.length, total: merged.length };
    },
    [favorites, persistLocal, cloudAvailable, authSession]
  );

  return (
    <FavoritesContext.Provider
      value={{
        favorites,
        isFavorite,
        toggleFavorite,
        cloudAvailable,
        authSession,
        isSyncing,
        lastSyncedAt,
        sendLoginCode,
        confirmLoginCode,
        signOutAccount,
        syncNow,
        exportSyncCode,
        importSyncCode,
      }}
    >
      {children}
    </FavoritesContext.Provider>
  );
};

export const useFavorites = () => useContext(FavoritesContext);
