import type { FeedItem } from '../types/feed';
import { getSourceType } from './sourceBadge';

const KOREAN_WEEKDAYS = ['일', '월', '화', '수', '목', '금', '토'] as const;

export type SaleDateTone = 'urgent' | 'normal' | 'muted';

export interface SaleDateChipInfo {
  label: string;
  tone: SaleDateTone;
  isUrgent: boolean;
  isPast: boolean;
  isUnknown: boolean;
}

interface ParsedDateParts {
  year: number;
  month: number;
  day: number;
  weekday: string;
  utcMs: number;
  timeStr: string; // 실제 입력 문자열에 HH:MM이 명시된 경우에만 세팅 (임의 생성 금지)
}

/**
 * 'YYYYMMDD', 'YYYY-MM-DD', 'YYYY.MM.DD', 'YYYY-MM-DD HH:MM' 등 날짜 문자열을
 * 타임존 오차 없이 순수 날짜(UTC midnight 기준)로 파싱한다.
 */
function parseDateParts(raw?: string | null): ParsedDateParts | null {
  const s = (raw || '').trim();
  if (!s) return null;

  let year = 0;
  let month = 0;
  let day = 0;

  const sepMatch = s.match(/(\d{4})[-./](\d{1,2})[-./](\d{1,2})/);
  if (sepMatch) {
    year = parseInt(sepMatch[1], 10);
    month = parseInt(sepMatch[2], 10);
    day = parseInt(sepMatch[3], 10);
  } else {
    const compactMatch = s.match(/^(\d{4})(\d{2})(\d{2})(?:\D|$)/);
    if (compactMatch) {
      year = parseInt(compactMatch[1], 10);
      month = parseInt(compactMatch[2], 10);
      day = parseInt(compactMatch[3], 10);
    }
  }

  if (year < 2000 || year > 2100 || month < 1 || month > 12 || day < 1 || day > 31) {
    return null;
  }

  const utcDate = new Date(Date.UTC(year, month - 1, day));
  if (
    utcDate.getUTCFullYear() !== year ||
    utcDate.getUTCMonth() !== month - 1 ||
    utcDate.getUTCDate() !== day
  ) {
    return null;
  }

  // 입력에 실제 시각(HH:MM)이 있을 때만 추출 (없으면 빈 문자열 — 절대 임의 생성 금지)
  const timeMatch = s.match(/(?:T|\s)(\d{1,2}:\d{2})(?::\d{2})?/);
  const timeStr = timeMatch ? timeMatch[1] : '';

  return {
    year,
    month,
    day,
    weekday: KOREAN_WEEKDAYS[utcDate.getUTCDay()],
    utcMs: utcDate.getTime(),
    timeStr,
  };
}

/** Asia/Seoul 기준 오늘 날짜의 UTC midnight 타임스탬프 반환 (타임존 하루 어긋남 방지) */
function getTodaySeoulUtcMs(): number {
  try {
    const parts = new Intl.DateTimeFormat('en-CA', {
      timeZone: 'Asia/Seoul',
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
    }).formatToParts(new Date());
    const y = Number(parts.find((p) => p.type === 'year')?.value);
    const m = Number(parts.find((p) => p.type === 'month')?.value);
    const d = Number(parts.find((p) => p.type === 'day')?.value);
    if (y && m && d) {
      return Date.UTC(y, m - 1, d);
    }
  } catch {}
  const kst = new Date(Date.now() + 9 * 60 * 60 * 1000);
  return Date.UTC(kst.getUTCFullYear(), kst.getUTCMonth(), kst.getUTCDate());
}

/** 기존 d_day 문자열에서 D-day 숫자(0=D-Day, >0=남은 일수, -1=지남, null=미정/파싱불가) 추출 */
function parseDDayNumber(dDay?: string | null): number | null {
  const raw = (dDay || '').trim();
  if (!raw) return null;

  if (raw === '오늘 마감' || /^D-Day$/i.test(raw) || /^D-0$/i.test(raw)) {
    return 0;
  }

  const dMinus = raw.match(/^D-(\d+)$/i);
  if (dMinus) {
    return Math.max(0, parseInt(dMinus[1], 10));
  }

  const krRemain = raw.match(/^마감\s*(\d+)\s*일\s*전$/);
  if (krRemain) {
    return Math.max(0, parseInt(krRemain[1], 10));
  }

  if (
    raw === '차기 기일 대기' ||
    raw === '기일 지남' ||
    raw === '기일 경과' ||
    raw === '마감' ||
    /^D\+\d+$/i.test(raw) ||
    /^\d+\s*일\s*전\s*마감$/.test(raw)
  ) {
    return -1;
  }

  return null;
}

/**
 * 경매 기일/마감 라벨을 일관된 자연어 표기로 정규화한다.
 * - 오늘 마감: '오늘 마감'
 * - 다가오는 기일: '마감 N일 전' (예: 'D-9' -> '마감 9일 전')
 * - 기일 경과(차기 기일 지정 대기): '차기 기일 대기'
 *
 * auctionDate(매각/입찰마감일)를 함께 넘기면 피드에 저장된 d_day 문자열 대신
 * Asia/Seoul 기준 오늘 날짜로 다시 계산한다. (피드가 하루 이상 낡아도
 * 지난 기일이 '오늘 마감'으로 잘못 보이지 않게 하기 위함)
 */
export function formatDDayLabel(dDay?: string | null, auctionDate?: string | null): string {
  const raw = (dDay || '').trim();

  const dateParts = parseDateParts(auctionDate);
  if (dateParts) {
    const daysLeft = Math.round((dateParts.utcMs - getTodaySeoulUtcMs()) / 86_400_000);
    if (daysLeft === 0) return '오늘 마감';
    if (daysLeft > 0) return `마감 ${daysLeft}일 전`;
    // 기일이 지난 물건: 원본이 '차기 기일 대기'면 그 의미를 유지
    if (raw === '차기 기일 대기') return '차기 기일 대기';
    return '기일 지남';
  }

  if (!raw) return '기일 미정';

  if (raw === '오늘 마감' || /^D-Day/i.test(raw) || /^D-0$/i.test(raw)) {
    return '오늘 마감';
  }

  const dMinusMatch = raw.match(/^D-(\d+)$/i);
  if (dMinusMatch) {
    const n = parseInt(dMinusMatch[1], 10);
    return n <= 0 ? '오늘 마감' : `마감 ${n}일 전`;
  }

  // 기존 캐시(찜 목록 등)에 남아 있을 수 있는 'N일 전 마감' / 'N일전 마감' 표기 방어
  if (/^\d+\s*일\s*전\s*마감$/.test(raw)) {
    return '차기 기일 대기';
  }

  return raw;
}

/**
 * 단일 날짜 문자열('YYYYMMDD', 'YYYY-MM-DD', 'YYYY-MM-DD HH:MM' 등)을
 * '11/30(월)' 형태로 포맷한다. 날짜가 아닌 문자열('1차 유찰', '기일 미정' 등)은 원문 그대로 반환.
 * (데이터에 시각이 없으면 임의로 생성하지 않음)
 */
export function formatShortDateLabel(
  raw?: string | null,
  options?: { includeTime?: boolean }
): string {
  const trimmed = (raw || '').trim();
  if (!trimmed) return '';
  const parsed = parseDateParts(trimmed);
  if (!parsed) return trimmed;
  const timeSuffix = options?.includeTime && parsed.timeStr ? ` ${parsed.timeStr}` : '';
  return `${parsed.month}/${parsed.day}(${parsed.weekday})${timeSuffix}`;
}

/**
 * 매물 입찰/매각 기일을 한눈에 읽히는 날짜+요일+D-day 칩 포맷으로 생성한다.
 * - 경매:      📅 매각 11/30(월) · D-1
 * - 공매 매각: 📅 입찰마감 11/30(월) · D-1 (실제 시각 필드가 있으면 함께 표기)
 * - 공매 임대: 📅 입찰 11/25~11/30 · D-1 (시작일 미제공 시 입찰마감 11/30(월) · D-1)
 * - 폴백:      📅 기일 미정 / 📅 기일 지남
 * - 주의: 데이터에 시각(HH:MM)이 없으면 절대 임의로 생성하지 않는다.
 */
export function formatSaleDateChip(
  item: Pick<
    FeedItem,
    'case_number' | 'auction_date' | 'd_day' | 'source_type' | 'disposal_method' | 'onbid_info'
  >,
  options?: { includeTime?: boolean }
): SaleDateChipInfo {
  const sourceType = getSourceType(item);
  const startParts = parseDateParts(item.onbid_info?.bid_start_date);
  const endParts = parseDateParts(item.onbid_info?.bid_end_date) || parseDateParts(item.auction_date);

  // 기일이 파싱되면 Asia/Seoul 오늘 날짜 기준으로 직접 계산한다.
  // (피드의 d_day 문자열은 생성 시점 스냅샷이라 하루만 지나도 '오늘 마감'이 거짓이 됨)
  // 날짜가 없는 물건만 기존 d_day 문자열로 폴백한다.
  let daysLeft: number | null;
  if (endParts) {
    const todayUtcMs = getTodaySeoulUtcMs();
    daysLeft = Math.round((endParts.utcMs - todayUtcMs) / 86_400_000);
  } else {
    daysLeft = parseDDayNumber(item.d_day);
  }

  if (daysLeft !== null && daysLeft < 0) {
    return {
      label: '📅 기일 지남',
      tone: 'muted',
      isUrgent: false,
      isPast: true,
      isUnknown: false,
    };
  }

  if (!endParts && daysLeft === null) {
    return {
      label: '📅 기일 미정',
      tone: 'muted',
      isUrgent: false,
      isPast: false,
      isUnknown: true,
    };
  }

  const dTag = daysLeft === null ? '' : daysLeft === 0 ? 'D-Day' : `D-${daysLeft}`;
  const isUrgent = daysLeft !== null && daysLeft >= 0 && daysLeft <= 3;
  const tone: SaleDateTone = isUrgent ? 'urgent' : 'normal';
  const showTime = options?.includeTime !== false;
  const timeSuffix = showTime && endParts?.timeStr ? ` ${endParts.timeStr}` : '';

  let datePart = '';
  if (sourceType === 'onbid_lease') {
    if (startParts && endParts) {
      datePart = `입찰 ${startParts.month}/${startParts.day}~${endParts.month}/${endParts.day}${timeSuffix}`;
    } else if (endParts) {
      datePart = `입찰마감 ${endParts.month}/${endParts.day}(${endParts.weekday})${timeSuffix}`;
    } else {
      datePart = '입찰';
    }
  } else if (sourceType === 'onbid_sale') {
    if (endParts) {
      datePart = `입찰마감 ${endParts.month}/${endParts.day}(${endParts.weekday})${timeSuffix}`;
    } else {
      datePart = '입찰마감';
    }
  } else {
    if (endParts) {
      datePart = `매각 ${endParts.month}/${endParts.day}(${endParts.weekday})${timeSuffix}`;
    } else {
      datePart = '매각';
    }
  }

  const label = dTag ? `📅 ${datePart} · ${dTag}` : `📅 ${datePart}`;
  return {
    label,
    tone,
    isUrgent,
    isPast: false,
    isUnknown: false,
  };
}
