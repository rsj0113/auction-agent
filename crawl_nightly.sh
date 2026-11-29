#!/usr/bin/env bash
set -euo pipefail

# 1. 시간 가드: crontab이 매시 정각(0 * * * *) 호출하더라도 새벽 3시(03시)에만 실행 (--force 인자 시 예외)
CURRENT_HOUR="$(date '+%H')"
if [[ "${1:-}" != "--force" && "$CURRENT_HOUR" != "03" ]]; then
    exit 0
fi

# macOS 절전 방지 가드: caffeinate로 감싸서 크롤링 도중 절전 진입 방지
if [[ -z "${CAFFEINATED:-}" ]] && command -v caffeinate >/dev/null 2>&1; then
    export CAFFEINATED=1
    exec caffeinate -i "$0" "$@"
fi

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PYTHON="/Users/seonjin/.pyenv/versions/3.11.14/bin/python3"
LOG_DIR="$SCRIPT_DIR/logs"
LOG="$LOG_DIR/crawl_nightly.log"
mkdir -p "$LOG_DIR"

# 로그 20MB 초과 시 최근 5,000줄만 안전 보존 (디스크 폭증 방지)
if [[ -f "$LOG" ]]; then
    LOG_SIZE="$(wc -c < "$LOG" 2>/dev/null || echo 0)"
    if [[ "$LOG_SIZE" -gt 20971520 ]]; then
        tail -n 5000 "$LOG" > "${LOG}.tmp" && mv "${LOG}.tmp" "$LOG"
    fi
fi

# 2. 중복 실행 방지 락(PID Lock)
LOCKFILE="/tmp/auction_crawl_nightly.lock"
if [[ -f "$LOCKFILE" ]]; then
    OLD_PID="$(cat "$LOCKFILE" 2>/dev/null || true)"
    if [[ -n "$OLD_PID" ]] && kill -0 "$OLD_PID" 2>/dev/null; then
        echo "=== $(date '+%Y-%m-%d %H:%M:%S') 이미 크롤링이 실행 중입니다 (PID: $OLD_PID). 종료합니다. ===" >> "$LOG"
        exit 0
    fi
fi
echo $$ > "$LOCKFILE"
trap 'rm -f "$LOCKFILE"' EXIT

cd "$SCRIPT_DIR"

OK_STEPS=0
FAIL_STEPS=()

run_step() {
    local label="$1"
    shift
    echo "[$label] $(date '+%H:%M:%S') 시작" >> "$LOG"
    if "$@" >> "$LOG" 2>&1; then
        OK_STEPS=$((OK_STEPS + 1))
        echo "[$label] $(date '+%H:%M:%S') 완료" >> "$LOG"
    else
        local rc=$?
        FAIL_STEPS+=("$label(rc=$rc)")
        echo "[경고][$label] $(date '+%H:%M:%S') 실패(rc=$rc) — 다음 단계 계속 진행" >> "$LOG"
    fi
}

echo "=== $(date '+%Y-%m-%d %H:%M:%S') 맞춤형 정기 크롤링 시작 ===" >> "$LOG"

# 사전 DB 존재 가드
if [[ ! -f "$SCRIPT_DIR/auction_db.sqlite" ]]; then
    echo "[치명] auction_db.sqlite 없음 — 크롤링 중단" >> "$LOG"
    exit 1
fi

# 0단: 수도권 16개 법원 진행 물건 전수 고속 스캔 (5,000건+ 커버리지 확보)
run_step "수도권 전수 스캔" "$PYTHON" core/fast_metro_scanner.py --scope metro --max-per-court 600

# 일반 매물: 수도권(서울·경기·인천) 종류별(아파트:0201, 오피스텔:0205, 다세대/빌라:0204) 각 법원당 최대 150개씩 수집
for region in "서울" "경기" "인천"; do
    for ptype in "0201" "0205" "0204"; do
        run_step "$region-$ptype" "$PYTHON" auto_crawling.py --region "$region" --property-type "$ptype" --max-items 150
    done
done

# 상가(0203): 수도권(서울·경기·인천) 법원당 최대 200개씩 수집
for region in "서울" "경기" "인천"; do
    run_step "$region-0203" "$PYTHON" auto_crawling.py --region "$region" --property-type "0203" --max-items 200
done

# 네이버 부동산 상가 실매물(D02/D04) 정기 수집
run_step "네이버 상가" "$PYTHON" -c "from naver_land_scraper import run; run(max_pages=3, headless=True)"

# 네이버 부동산 전월세 시세 보강
run_step "전월세 보강" "$PYTHON" core/naver_rent_enricher.py --districts 35 --pages 2

# 온비드(KAMCO) 공매 OpenAPI 정기 수집
run_step "온비드 공매" "$PYTHON" core/onbid_api_scraper.py --pages 5

# 시세 매칭 · 낙찰 결과 · 만료 정리 · 법원 사진 백필
run_step "시세 매칭" "$PYTHON" core/market_matcher.py
run_step "낙찰결과-온비드" "$PYTHON" core/onbid_results.py --days 7
run_step "낙찰결과-대법원" "$PYTHON" core/court_results_scraper.py --courts "서울중앙지방법원,성남지원,수원지방법원,인천지방법원,고양지원,안양지원,부천지원" --max-pages 2
run_step "DB 만료정리" "$PYTHON" cleanup_db.py --days 30
run_step "법원 사진 백필" "$PYTHON" core/backfill_court_photos.py --crawl-limit 250 --concurrency 5

# 3. 모바일 앱·웹 분리 피드 재생성 + 무결성 가드(최소 1,000건 이상 검증)
run_step "모바일 피드 생성" "$PYTHON" export_mobile_feed.py

FEED_VALID="$("$PYTHON" -c "
import json
try:
    d = json.load(open('mobile/public/data/feed_index.json'))
    cnt = len(d.get('items', []))
    print(cnt if cnt >= 1000 else 0)
except Exception:
    print(0)
" 2>/dev/null || echo 0)"

if [[ "$FEED_VALID" -lt 1000 ]]; then
    echo "[가드 중단] feed_index.json 검증 실패(건수=$FEED_VALID < 1000) — 커밋/배포를 안전 스킵합니다." >> "$LOG"
    exit 1
fi
echo "[가드 통과] feed_index.json 정상 확인 ($FEED_VALID건)" >> "$LOG"

run_step "Supabase 동기화" "$PYTHON" core/supabase_sync.py

# 4. 변경분 커밋·푸시 (easy-auction-web Git 자동빌드 rootDirectory=mobile, Node 22.x 연동)
FEED_CHANGED="$(git status --porcelain mobile/assets/mobile_feed.json mobile/public/data/ mobile/public/photos/ || true)"
if [[ -n "$FEED_CHANGED" ]]; then
    echo "[Git] $(date '+%H:%M:%S') 모바일 피드·사진 변경 감지 → 커밋 및 푸시" >> "$LOG"
    git add mobile/assets/mobile_feed.json mobile/public/data/ mobile/public/photos/ >> "$LOG" 2>&1
    git commit -m "chore(feed): 야간 정기 크롤링 모바일 피드·법원 사진 자동 갱신 ($(date '+%Y-%m-%d %H:%M'))" >> "$LOG" 2>&1 || true
    if ! git push origin main >> "$LOG" 2>&1; then
        FAIL_STEPS+=("git-push")
        echo "[경고] git push 실패 (로컬 커밋 유지)" >> "$LOG"
    fi
else
    echo "[Git] $(date '+%H:%M:%S') 모바일 피드 변경분 없음 (커밋 스킵)" >> "$LOG"
fi

# --force 수동 실행이거나 git push 실패 시 CLI 폴백 배포 (--archive=tgz)
if [[ "${1:-}" == "--force" ]]; then
    export NVM_DIR="${NVM_DIR:-$HOME/.nvm}"
    if [[ -s "$NVM_DIR/nvm.sh" ]]; then
        # shellcheck disable=SC1090
        source "$NVM_DIR/nvm.sh"
        nvm use 22 >> "$LOG" 2>&1 || true
    fi
    run_step "Vercel 프로덕션 배포" bash -c "cd '$SCRIPT_DIR/mobile' && npx vercel --prod --yes --archive=tgz"
fi

echo "=== $(date '+%Y-%m-%d %H:%M:%S') 완료 (성공 ${OK_STEPS}단계 / 경고 ${#FAIL_STEPS[@]}단계: ${FAIL_STEPS[*]:-없음}) ===" >> "$LOG"
