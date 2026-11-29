-- =====================================================================
-- 이지경매(EasyAuction) 9단계: Supabase PostgreSQL 스키마 (전국 2만 건 대응)
-- =====================================================================
-- 적용 방법:
-- 1. Supabase 대시보드 → SQL Editor → 본 파일 내용 실행
-- 2. auction_agent/.env 에 SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY 추가
-- 3. mobile/.env.local 및 Vercel 환경변수에 EXPO_PUBLIC_SUPABASE_URL, EXPO_PUBLIC_SUPABASE_ANON_KEY 추가
-- 4. python3 core/supabase_sync.py 실행 시 전국 경공매 데이터 자동 동기화
-- =====================================================================

create table if not exists public.auction_feed_items (
    case_number text primary key,
    source_type text not null default 'auction',          -- auction | onbid_sale | onbid_lease
    disposal_method text not null default '매각',          -- 매각 | 임대
    yield_tier text not null default 'NONE',              -- HIGH | MID | LOW | NONE
    annual_yield_pct double precision,                    -- 예상 연 수익률(%) — null이면 미확인
    min_bid bigint not null default 0,
    appraisal bigint not null default 0,
    discount_pct integer not null default 0,
    usage text not null default '기타',
    safety_grade text not null default 'YELLOW',          -- GREEN | YELLOW | RED
    short_location text not null default '',
    location text not null default '',
    court_name text not null default '',
    auction_date text not null default '',                -- YYYYMMDD
    lat double precision,
    lng double precision,
    is_active boolean not null default true,
    index_payload jsonb not null default '{}'::jsonb,     -- 카드/목록/지도용 경량 JSON
    detail_payload jsonb not null default '{}'::jsonb,    -- 상세 지연 로드용 JSON (사진/AI/등기/임차인)
    updated_at timestamptz not null default now()
);

-- 핵심 탐색/정렬/필터 인덱스 (전국 2만 건 <30ms 쿼리)
create index if not exists idx_feed_active_yield
    on public.auction_feed_items (is_active, source_type, yield_tier, annual_yield_pct desc nulls last);

create index if not exists idx_feed_usage_minbid
    on public.auction_feed_items (is_active, usage, min_bid asc);

create index if not exists idx_feed_auction_date
    on public.auction_feed_items (is_active, auction_date asc);

create index if not exists idx_feed_location_trgm
    on public.auction_feed_items (short_location);

-- Row Level Security: 앱/웹 익명(anon) 사용자는 활성 매물 읽기 전용 허용, 쓰기는 service_role만 허용
alter table public.auction_feed_items enable row level security;

drop policy if exists "Allow public read active feed items" on public.auction_feed_items;
create policy "Allow public read active feed items"
    on public.auction_feed_items
    for select
    using (is_active = true);

-- 향후 유료화(관심 동네·고수익 맞춤 알림)용 구독 테이블
create table if not exists public.user_alert_subscriptions (
    id uuid primary key default gen_random_uuid(),
    contact_channel text not null,                        -- email | push | telegram
    contact_value text not null,
    target_regions text[] not null default '{}',
    min_yield_pct double precision default 8.0,
    max_equity_krw bigint,
    usages text[] not null default '{}',
    is_active boolean not null default true,
    created_at timestamptz not null default now()
);

alter table public.user_alert_subscriptions enable row level security;

-- =====================================================================
-- 11단계: 유저별 관심매물(찜) 기기 간 동기화 테이블 (Supabase Auth 연동)
-- =====================================================================
create table if not exists public.user_favorites (
    id bigserial primary key,
    user_id uuid not null references auth.users(id) on delete cascade,
    case_number text not null,
    item_snapshot jsonb not null default '{}'::jsonb,
    created_at timestamptz not null default now(),
    unique (user_id, case_number)
);

create index if not exists idx_user_favorites_user
    on public.user_favorites (user_id, created_at desc);

alter table public.user_favorites enable row level security;

drop policy if exists "Users manage own favorites" on public.user_favorites;
create policy "Users manage own favorites"
    on public.user_favorites
    for all
    using (auth.uid() = user_id)
    with check (auth.uid() = user_id);

-- =====================================================================
-- 12단계: 초대코드 서버 검증 & 유료화(무료체험·구독) 권한 테이블
-- =====================================================================
create table if not exists public.invite_codes (
    code text primary key,
    plan text not null default 'beta_free',               -- beta_free | trial_7d | pro | vip
    label text not null default '베타 초대 코드',
    max_uses integer,                                     -- null = 무제한
    used_count integer not null default 0,
    duration_days integer,                                -- null = 영구, 7 = 7일 체험
    expires_at timestamptz,                               -- 코드 자체 만료일
    is_active boolean not null default true,
    created_at timestamptz not null default now()
);

alter table public.invite_codes enable row level security;

insert into public.invite_codes (code, plan, label, max_uses, duration_days, is_active)
values
    ('EASYBID2026', 'beta_free', '이지경매 공식 베타 초대코드', null, null, true),
    ('TRIAL7DAY', 'trial_7d', '7일 무료 체험 패스', null, 7, true)
on conflict (code) do nothing;

create table if not exists public.user_entitlements (
    id uuid primary key default gen_random_uuid(),
    user_id uuid references auth.users(id) on delete cascade,
    device_id text,
    invite_code text references public.invite_codes(code),
    plan text not null default 'beta_free',
    expires_at timestamptz,
    created_at timestamptz not null default now()
);

create index if not exists idx_user_entitlements_user
    on public.user_entitlements (user_id, created_at desc);

alter table public.user_entitlements enable row level security;

drop policy if exists "Users read own entitlements" on public.user_entitlements;
create policy "Users read own entitlements"
    on public.user_entitlements
    for select
    using (auth.uid() = user_id);
