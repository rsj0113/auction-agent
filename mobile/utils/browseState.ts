import { Platform } from 'react-native';
import AsyncStorage from '@react-native-async-storage/async-storage';

export const VIEW_MODE_STORAGE_KEY = 'easy_auction_view_mode';
const BROWSE_STATE_KEY = 'easy_auction_browse_state_v1';
const CAME_FROM_APP_KEY = 'easy_auction_came_from_app';
const SKIP_ONBOARDING_KEY = 'easy_auction_skip_onboarding';

export interface SavedBrowseState {
  viewMode: 'list' | 'card' | 'map';
  activeSourceFilter: 'sale_all' | 'auction' | 'onbid_sale' | 'onbid_lease';
  activeFilter:
    | 'all'
    | 'beginner'
    | 'intermediate'
    | 'advanced'
    | 'budget_small'
    | 'budget_mid'
    | 'seoul'
    | 'gyeonggi';
  activeUsageFilter: 'all' | '아파트' | '빌라' | '주택' | '오피스텔' | '상가' | '토지' | '기타';
  activeYieldSegment: 'all' | 'high' | 'mid' | 'general';
  activeYieldFilter: 'all' | 'y6' | 'y8' | 'y10';
  activeEquityFilter: 'all' | 'e50' | 'e100';
  sortMode: 'yield_desc' | 'equity_asc' | 'discount_desc' | 'dday_asc';
  searchQuery: string;
  visibleCount: number;
  listScrollOffset: number;
  activeCardIndex: number;
  savedAt: number;
}

let memoryBrowseState: SavedBrowseState | null = null;
let memoryCameFromApp = false;
let memorySkipOnboarding = false;

export function saveBrowseState(state: SavedBrowseState): void {
  memoryBrowseState = state;
  if (Platform.OS === 'web' && typeof window !== 'undefined') {
    try {
      window.sessionStorage.setItem(BROWSE_STATE_KEY, JSON.stringify(state));
    } catch {}
  }
}

export function loadBrowseState(): SavedBrowseState | null {
  if (Platform.OS === 'web' && typeof window !== 'undefined') {
    try {
      const raw = window.sessionStorage.getItem(BROWSE_STATE_KEY);
      if (raw) {
        const parsed = JSON.parse(raw) as SavedBrowseState;
        if (parsed && typeof parsed === 'object' && parsed.viewMode) {
          memoryBrowseState = parsed;
          return parsed;
        }
      }
    } catch {}
  }
  return memoryBrowseState;
}

const RETURNING_FROM_DETAIL_KEY = 'easy_auction_returning_from_detail_v1';

export function markReturningFromDetail(): void {
  if (typeof window === 'undefined') return;
  try {
    window.sessionStorage.setItem(RETURNING_FROM_DETAIL_KEY, '1');
  } catch {}
}

export function consumeReturningFromDetail(): boolean {
  if (typeof window === 'undefined') return false;
  try {
    const val = window.sessionStorage.getItem(RETURNING_FROM_DETAIL_KEY);
    if (val === '1') {
      window.sessionStorage.removeItem(RETURNING_FROM_DETAIL_KEY);
      return true;
    }
  } catch {}
  return false;
}

export function markAppNavigation(): void {
  memoryCameFromApp = true;
  if (Platform.OS === 'web' && typeof window !== 'undefined') {
    try {
      window.sessionStorage.setItem(CAME_FROM_APP_KEY, '1');
    } catch {}
  }
}

export function didComeFromApp(): boolean {
  if (memoryCameFromApp) return true;
  if (Platform.OS === 'web' && typeof window !== 'undefined') {
    try {
      return window.sessionStorage.getItem(CAME_FROM_APP_KEY) === '1';
    } catch {}
  }
  return false;
}

export function setSkipOnboardingAndDefaultCard(): void {
  memorySkipOnboarding = true;
  if (Platform.OS === 'web' && typeof window !== 'undefined') {
    try {
      window.sessionStorage.setItem(SKIP_ONBOARDING_KEY, '1');
      if (!window.localStorage.getItem(VIEW_MODE_STORAGE_KEY)) {
        window.localStorage.setItem(VIEW_MODE_STORAGE_KEY, 'card');
      }
    } catch {}
  }
  AsyncStorage.getItem(VIEW_MODE_STORAGE_KEY)
    .then((existing) => {
      if (!existing) {
        return AsyncStorage.setItem(VIEW_MODE_STORAGE_KEY, 'card');
      }
    })
    .catch(() => {});
}

export function consumeSkipOnboardingFlag(): boolean {
  let flag = memorySkipOnboarding;
  memorySkipOnboarding = false;
  if (Platform.OS === 'web' && typeof window !== 'undefined') {
    try {
      if (window.sessionStorage.getItem(SKIP_ONBOARDING_KEY) === '1') {
        flag = true;
        window.sessionStorage.removeItem(SKIP_ONBOARDING_KEY);
      }
    } catch {}
  }
  return flag;
}
