import { FeedItem, MobileFeedData, ResaleData } from '../types/feed';
import { getSupabaseConfig, fetchSupabaseFeedIndex, fetchSupabaseItemDetail } from '../lib/supabase';

const seedFeedData: MobileFeedData = require('../assets/mobile_feed.json');

/**
 * 사건번호 → 64샤드 버킷 ID ('00' ~ '3f') 결정론적 FNV-1a 해시
 * (Python export_mobile_feed.py의 detail_shard_id()와 100% 동일한 알고리즘)
 */
export function getDetailShardId(caseNumber: string): string {
  let hash = 2166136261;
  for (let i = 0; i < caseNumber.length; i++) {
    hash ^= caseNumber.charCodeAt(i);
    hash = Math.imul(hash, 16777619) >>> 0;
  }
  const bucket = hash & 0x3f;
  return bucket.toString(16).padStart(2, '0');
}

export function getSeedFeedData(): MobileFeedData {
  return seedFeedData;
}

const shardCache = new Map<string, Record<string, Partial<FeedItem>>>();
const shardInflight = new Map<string, Promise<Record<string, Partial<FeedItem>>>>();

/**
 * 전체 경량 피드 인덱스 로드:
 * 1순위: Supabase 환경변수(EXPO_PUBLIC_SUPABASE_URL/ANON_KEY) 설정 시 Supabase DB 조회 (9단계)
 * 2순위: 웹 정적 CDN `/data/feed_index.json` 로드 (8단계 5,000건+ 경량 인덱스)
 * 3순위: 번들 내장 seed(`assets/mobile_feed.json`) 폴백 (SSR / 오프라인 / 네이티브)
 */
export async function fetchFullFeedIndex(): Promise<MobileFeedData> {
  const sbConfig = getSupabaseConfig();
  if (sbConfig.enabled) {
    try {
      const sbData = await fetchSupabaseFeedIndex();
      if (sbData && sbData.items.length > 0) {
        return sbData;
      }
    } catch (e) {
      console.warn('[FeedLoader] Supabase fallback to static CDN:', e);
    }
  }

  if (typeof window !== 'undefined' && typeof fetch === 'function') {
    try {
      const res = await fetch('/data/feed_index.json', { cache: 'default' });
      if (res.ok) {
        const json = (await res.json()) as MobileFeedData;
        if (json && Array.isArray(json.items) && json.items.length > 0) {
          return json;
        }
      }
    } catch (e) {
      console.warn('[FeedLoader] Static feed_index.json load failed, using seed:', e);
    }
  }

  return seedFeedData;
}

/**
 * 상세 화면 지연 로드:
 * 64샤드 정적 JSON(`/data/details/<00~3f>.json`) 또는 Supabase에서
 * 해당 사건의 상세 필드(photos, ai_analysis, bid_history, raw_court_data, area_winning_stats 등)를 병합한다.
 */
export async function fetchItemDetail(
  caseNumber: string,
  baseItem?: FeedItem
): Promise<FeedItem | null> {
  if (!caseNumber) return baseItem ?? null;

  // 이미 상세 데이터가 충분히 채워져 있으면 추가 요청 생략
  if (
    baseItem &&
    (baseItem.raw_court_data ||
      (baseItem.ai_analysis && baseItem.ai_analysis.analysis_detail) ||
      baseItem.source_type === 'onbid_lease')
  ) {
    return baseItem;
  }

  const sbConfig = getSupabaseConfig();
  if (sbConfig.enabled) {
    try {
      const sbDetail = await fetchSupabaseItemDetail(caseNumber);
      if (sbDetail) {
        return baseItem ? { ...baseItem, ...sbDetail } : (sbDetail as FeedItem);
      }
    } catch (e) {
      console.warn('[FeedLoader] Supabase detail fallback:', e);
    }
  }

  if (typeof window !== 'undefined' && typeof fetch === 'function') {
    const shardId = getDetailShardId(caseNumber);
    let shardMap = shardCache.get(shardId);
    if (!shardMap) {
      let pending = shardInflight.get(shardId);
      if (!pending) {
        pending = fetch(`/data/details/${shardId}.json`, { cache: 'default' })
          .then((res) => (res.ok ? res.json() : {}))
          .catch(() => ({}))
          .finally(() => {
            shardInflight.delete(shardId);
          });
        shardInflight.set(shardId, pending);
      }
      shardMap = await pending;
      if (shardMap && Object.keys(shardMap).length > 0) {
        shardCache.set(shardId, shardMap);
      }
    }

    const detailPatch = shardMap?.[caseNumber];
    if (detailPatch) {
      return baseItem ? { ...baseItem, ...detailPatch } : (detailPatch as FeedItem);
    }
  }

  return baseItem ?? null;
}

/** 낙찰 후 매도 추정 자료. 파일이 없거나 읽지 못하면(네이티브 포함) null */
export async function fetchResale(): Promise<ResaleData | null> {
  if (typeof window === 'undefined' || typeof fetch !== 'function') return null;
  try {
    const res = await fetch('/data/resale.json', { cache: 'default' });
    if (!res.ok) return null;
    const json = (await res.json()) as ResaleData;
    return Array.isArray(json?.items) ? json : null;
  } catch (e) {
    console.warn('[FeedLoader] resale.json load failed:', e);
    return null;
  }
}
