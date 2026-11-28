import { FeedItem, MobileFeedData } from '../types/feed';

/**
 * 9단계: Supabase 전국 2만 건 DB 어댑터
 *
 * 환경변수만 설정하면 정적 JSON CDN 대신 Supabase PostgREST API를 자동 사용한다:
 * - EXPO_PUBLIC_SUPABASE_URL=https://<project>.supabase.co
 * - EXPO_PUBLIC_SUPABASE_ANON_KEY=<anon-key>
 *
 * 미설정 시 `enabled: false`를 반환하며 8단계 64샤드 정적 CDN으로 안전하게 폴백한다.
 */
export function getSupabaseConfig() {
  const url = (process.env.EXPO_PUBLIC_SUPABASE_URL || '').trim().replace(/\/$/, '');
  const anonKey = (process.env.EXPO_PUBLIC_SUPABASE_ANON_KEY || '').trim();
  return {
    enabled: Boolean(url && anonKey),
    url,
    anonKey,
  };
}

function mapRowToIndexItem(row: Record<string, any>): FeedItem {
  const meta = row.index_payload || {};
  return {
    ...meta,
    case_number: row.case_number,
    source_type: row.source_type || meta.source_type || 'auction',
    yield_tier: row.yield_tier || meta.yield_tier || 'NONE',
    min_bid: row.min_bid ?? meta.min_bid ?? 0,
    appraisal: row.appraisal ?? meta.appraisal ?? 0,
    discount_pct: row.discount_pct ?? meta.discount_pct ?? 0,
    usage: row.usage || meta.usage || '기타',
    safety_grade: row.safety_grade || meta.safety_grade || 'YELLOW',
    short_location: row.short_location || meta.short_location || '',
    location: row.location || meta.location || '',
    auction_date: row.auction_date || meta.auction_date || '',
    lat: row.lat ?? meta.lat ?? null,
    lng: row.lng ?? meta.lng ?? null,
  } as FeedItem;
}

export async function fetchSupabaseFeedIndex(limit = 6000): Promise<MobileFeedData | null> {
  const { enabled, url, anonKey } = getSupabaseConfig();
  if (!enabled) return null;

  const pageSize = 1000;
  const allItems: FeedItem[] = [];

  for (let offset = 0; offset < limit; offset += pageSize) {
    const endpoint =
      `${url}/rest/v1/auction_feed_items` +
      `?select=case_number,source_type,yield_tier,annual_yield_pct,min_bid,appraisal,discount_pct,usage,safety_grade,short_location,location,auction_date,lat,lng,index_payload` +
      `&is_active=eq.true` +
      `&order=annual_yield_pct.desc.nullslast,discount_pct.desc` +
      `&limit=${pageSize}&offset=${offset}`;

    const res = await fetch(endpoint, {
      headers: {
        apikey: anonKey,
        Authorization: `Bearer ${anonKey}`,
        Accept: 'application/json',
      },
    });
    if (!res.ok) {
      throw new Error(`Supabase feed query failed: ${res.status}`);
    }
    const rows = (await res.json()) as Record<string, any>[];
    if (!Array.isArray(rows) || rows.length === 0) break;
    for (const r of rows) {
      allItems.push(mapRowToIndexItem(r));
    }
    if (rows.length < pageSize) break;
  }

  return {
    generated_at: new Date().toISOString(),
    total_count: allItems.length,
    green_count: allItems.filter((i) => i.safety_grade === 'GREEN').length,
    yellow_count: allItems.filter((i) => i.safety_grade === 'YELLOW').length,
    red_count: allItems.filter((i) => i.safety_grade === 'RED').length,
    items: allItems,
  };
}

export async function fetchSupabaseItemDetail(caseNumber: string): Promise<Partial<FeedItem> | null> {
  const { enabled, url, anonKey } = getSupabaseConfig();
  if (!enabled) return null;

  const endpoint =
    `${url}/rest/v1/auction_feed_items` +
    `?select=case_number,index_payload,detail_payload` +
    `&case_number=eq.${encodeURIComponent(caseNumber)}` +
    `&limit=1`;

  const res = await fetch(endpoint, {
    headers: {
      apikey: anonKey,
      Authorization: `Bearer ${anonKey}`,
      Accept: 'application/json',
    },
  });
  if (!res.ok) return null;
  const rows = (await res.json()) as Record<string, any>[];
  if (!Array.isArray(rows) || rows.length === 0) return null;
  const row = rows[0];
  return {
    ...(row.index_payload || {}),
    ...(row.detail_payload || {}),
    case_number: row.case_number,
  };
}
