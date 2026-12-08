import { FeedItem } from '../types/feed';
import { formatDDayLabel } from './formatDDay';
import { isOnbidLease } from './sourceBadge';
import { getEstimatedYieldPct } from './investmentMetrics';

/**
 * '오늘의 추천' 최상단(index 0부터 순서대로) 핀 고정할 사건번호 목록.
 * 피드에 해당 사건번호가 살아있는 한 최상단에 고정되며, 사라지면 자동 해제된다.
 * (상위 2건 무료 맛보기 `isFreePreviewCase`에도 자동 반영)
 */
export const PINNED_TOP_CASE_NUMBERS: string[] = ['2025타경104525', '2025타경478'];

/**
 * '오늘의 추천' TOP N 큐레이션 점수 산출 (매각 전용: 법원경매 + 공매 매각 · 임대 제외)
 * 홈('오늘의 추천')과 상세 화면('무료 맛보기 상위 2건' 판정)이 동일한 기준을 공유한다.
 */
export function buildCuratedTopItems(allItems: FeedItem[], targetCount = 12): FeedItem[] {
  const saleOnly = allItems.filter((item) => !isOnbidLease(item));
  const saleByCase = new Map<string, FeedItem>();
  for (const item of saleOnly) {
    if (!saleByCase.has(item.case_number)) {
      saleByCase.set(item.case_number, item);
    }
  }

  // 핀 고정 매물을 최우선으로 index 0부터 배치 (피드에 살아있는 매물만)
  const picked: FeedItem[] = [];
  const pickedIds = new Set<string>();
  const regionCounts: Record<string, number> = {};

  for (const pinnedCase of PINNED_TOP_CASE_NUMBERS) {
    const pinnedItem = saleByCase.get(pinnedCase);
    if (!pinnedItem || pickedIds.has(pinnedItem.case_number)) continue;
    const pinDLabel = formatDDayLabel(pinnedItem.d_day, pinnedItem.auction_date);
    if (pinDLabel === '기일 지남' || pinDLabel === '차기 기일 대기') continue;
    picked.push(pinnedItem);
    pickedIds.add(pinnedItem.case_number);
    const regionKey = (pinnedItem.short_location || '').split(' ').slice(0, 2).join(' ');
    regionCounts[regionKey] = (regionCounts[regionKey] || 0) + 1;
    if (picked.length >= targetCount) return picked;
  }

  const scored = saleOnly
    .filter((item) => !pickedIds.has(item.case_number))
    .map((item) => {
    let score = 0;
    const p = item.photo_url || '';
    const isCourtPhoto = p.includes('/photos/') && !p.includes('_sv.jpg');
    const isStreetView = p.includes('_sv.jpg');

    if (isCourtPhoto) score += 45;
    else if (isStreetView) score += 25;

    if (item.safety_grade === 'GREEN') score += 38;
    else if (item.safety_grade === 'YELLOW') score += 16;
    else score += 5;

    if (item.usage === '아파트' || item.usage === '오피스텔') score += 18;
    else if (item.usage === '빌라') score += 12;
    else if (item.usage === '상가') score += 6;

    score += Math.min(item.discount_pct || 0, 50) * 0.6;
    score += (item.ai_analysis?.score || 0) * 0.2;

    if (item.min_bid >= 100_000_000 && item.min_bid <= 700_000_000) score += 8;

    // 7단계: 이지경매 핵심 정체성 — 예상 연 수익률 우수 매물 강력 가중치
    const estYield = getEstimatedYieldPct(item);
    if (estYield !== null) {
      if (estYield >= 10) score += 42;
      else if (estYield >= 8) score += 34;
      else if (estYield >= 6) score += 20;
      else if (estYield >= 5) score += 10;
    }

    // 다가오는 실매각 기일(오늘 마감 / 마감 N일 전) 매물을 오늘의 추천에 최우선 노출
    const dLabel = formatDDayLabel(item.d_day, item.auction_date);
    if (dLabel === '오늘 마감' || dLabel.startsWith('마감 ')) score += 45;

    return { item, score };
  });

  scored.sort((a, b) => b.score - a.score);

  // 지역 편중 방지를 위해 같은 시군구 최대 3건까지만 우선 선택
  for (const { item } of scored) {
    const regionKey = (item.short_location || '').split(' ').slice(0, 2).join(' ');
    const cnt = regionCounts[regionKey] || 0;
    if (cnt >= 3) continue;
    picked.push(item);
    pickedIds.add(item.case_number);
    regionCounts[regionKey] = cnt + 1;
    if (picked.length >= targetCount) break;
  }

  // 혹시 부족하면 남은 상위 매물로 채움
  if (picked.length < targetCount) {
    for (const { item } of scored) {
      if (!pickedIds.has(item.case_number)) {
        picked.push(item);
        pickedIds.add(item.case_number);
        if (picked.length >= targetCount) break;
      }
    }
  }

  return picked;
}

/**
 * 오늘의 추천 상위 2건(index 0, 1)은 초대 코드 없이 무료 맛보기로 전체 공개
 */
export function isFreePreviewCase(allItems: FeedItem[], caseNumber: string): boolean {
  const topTwo = buildCuratedTopItems(allItems, 2);
  return topTwo.some((it) => it.case_number === caseNumber);
}
