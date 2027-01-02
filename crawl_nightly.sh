#!/usr/bin/env bash
set -euo pipefail

# ============================================================================
# 이지경매 야간 정기 크롤링 파이프라인
#
#   bash crawl_nightly.sh            # 맥북 crontab(매시 정각)용 — 03시에만 실행
#   bash crawl_nightly.sh --force    # 지금 즉시 실행 (발행 없음)
#   bash crawl_nightly.sh --ci       # GitHub Actions용 — 즉시 실행 + 커밋·푸시
#
# 공통: 수도권 크롤링 → 모바일 피드 재생성 → 무결성 가드
# 발행: GitHub Actions(--ci)만 변경분을 커밋·푸시한다
#       (푸시되면 Vercel `easy-auction-web` Git 연동이 자동 재배포).
#       맥 실행은 결과를 로컬에만 남긴다 — 양쪽이 같은 피드를 커밋하면 main 이 갈라진다.
#
# CI 환경변수(선택):
#   AUCTION_PYTHON        python 실행 경로 (기본: 맥북 pyenv 3.11)
#   AUCTION_FAST_RULE     1이면 AI 분석 생략(--fast-rule, API 키 없는 러너용)
#   AUCTION_STEP_TIMEOUT  단계별 제한 시간(초, 0=무제한)
#   AUCTION_MAX_RUNTIME   크롤링 전체 예산(초, 0=무제한) — 초과 시 남은 크롤링 단계를
#                         건너뛰고 피드 생성·커밋까지는 반드시 수행
# ============================================================================

MODE="nightly"
for arg in "$@"; do
    case "$arg" in
        --force) MODE="force" ;;
        --ci) MODE="ci" ;;
        *) echo "알 수 없는 인자: $arg (사용법: --force | --ci)" >&2 ;;
    esac
done

CI_MODE=0
[[ "$MODE" == "ci" ]] && CI_MODE=1

# 1. 시간 가드: crontab이 매시 정각(0 * * * *) 호출하더라도 새벽 3시(03시)에만 실행
CURRENT_HOUR="$(date '+%H')"
if [[ "$MODE" == "nightly" && "$CURRENT_HOUR" != "03" ]]; then
    exit 0
fi

# macOS 절전 방지 가드: caffeinate로 감싸서 크롤링 도중 절전 진입 방지 (로컬 전용)
if [[ "$CI_MODE" == "0" && -z "${CAFFEINATED:-}" ]] && command -v caffeinate >/dev/null 2>&1; then
    export CAFFEINATED=1
    exec caffeinate -i "$0" "$@"
fi

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PYTHON="${AUCTION_PYTHON:-/Users/seonjin/.pyenv/versions/3.11.14/bin/python3}"
LOG_DIR="$SCRIPT_DIR/logs"
LOG="$LOG_DIR/crawl_nightly.log"
mkdir -p "$LOG_DIR"

# 상태 메시지: 로컬은 로그 파일에만, CI는 Actions 로그에도 같이 남긴다
log() {
    if [[ "$CI_MODE" == "1" ]]; then
        echo "$*" | tee -a "$LOG"
    else
        echo "$*" >> "$LOG"
    fi
}

# 로그 20MB 초과 시 최근 5,000줄만 안전 보존 (디스크 폭증 방지)
if [[ -f "$LOG" ]]; then
    LOG_SIZE="$(wc -c < "$LOG" 2>/dev/null || echo 0)"
    if [[ "$LOG_SIZE" -gt 20971520 ]]; then
        tail -n 5000 "$LOG" > "${LOG}.tmp" && mv "${LOG}.tmp" "$LOG"
    fi
fi

# 비CI(맥) 자격증명 사전 가드: cron 세션 등 Keychain 미접근 시 PID 락을 잡지 않고 launchd로 위임
if [[ "$CI_MODE" == "0" ]]; then
    if ! printf "protocol=https\nhost=github.com\n\n" | GIT_TERMINAL_PROMPT=0 git -C "$SCRIPT_DIR" credential fill 2>/dev/null | grep -q "^password="; then
        log "[건너뜀] 자격증명 없음(비대화형 세션) — launchd 실행으로 위임"
        exit 0
    fi
fi

# 2. 중복 실행 방지 락(PID Lock)
LOCKFILE="/tmp/auction_crawl_nightly.lock"
if [[ -f "$LOCKFILE" ]]; then
    OLD_PID="$(cat "$LOCKFILE" 2>/dev/null || true)"
    if [[ -n "$OLD_PID" ]] && kill -0 "$OLD_PID" 2>/dev/null; then
        log "=== $(date '+%Y-%m-%d %H:%M:%S') 이미 크롤링이 실행 중입니다 (PID: $OLD_PID). 종료합니다. ==="
        exit 0
    fi
fi
echo $$ > "$LOCKFILE"
trap 'rm -f "$LOCKFILE"' EXIT

cd "$SCRIPT_DIR"

# 3. 실행 예산 · 단계 타임아웃 설정 (CI 전용)
START_EPOCH="$(date '+%s')"
STEP_TIMEOUT="${AUCTION_STEP_TIMEOUT:-0}"
MAX_RUNTIME="${AUCTION_MAX_RUNTIME:-0}"
TIMEOUT_CMD=()
if [[ "$STEP_TIMEOUT" -gt 0 ]] && command -v timeout >/dev/null 2>&1; then
    TIMEOUT_CMD=(timeout "$STEP_TIMEOUT")
fi
EXHAUSTED=0
EXPORT_PHASE=0

# AI 분석 여부: 키가 없는 러너에서는 규칙 엔진으로 대체
AI_ARGS=()
if [[ "${AUCTION_FAST_RULE:-0}" == "1" ]]; then
    AI_ARGS=(--fast-rule)
fi

OK_STEPS=0
SKIP_STEPS=0
FAIL_STEPS=()

run_step() {
    local label="$1"
    shift

    # 예산 초과 시 피드 생성 전 크롤링 단계만 건너뛴다 (피드·커밋은 반드시 수행)
    if [[ "$EXHAUSTED" == "1" && "$EXPORT_PHASE" == "0" ]]; then
        SKIP_STEPS=$((SKIP_STEPS + 1))
        log "[건너뜀][$label] $(date '+%H:%M:%S') 실행 예산(${MAX_RUNTIME}s) 초과 — 남은 크롤링 단계 생략"
        return 0
    fi

    log "[$label] $(date '+%H:%M:%S') 시작"
    local rc=0
    if [[ "$CI_MODE" == "1" ]]; then
        # tee: 러너 콘솔과 로그 파일에 동시에 남겨 실패 원인을 바로 볼 수 있게 한다
        ${TIMEOUT_CMD[@]+"${TIMEOUT_CMD[@]}"} "$@" 2>&1 | tee -a "$LOG" || rc=$?
    else
        ${TIMEOUT_CMD[@]+"${TIMEOUT_CMD[@]}"} "$@"  2>&1 || rc=$?
    fi
    if [[ "$rc" -eq 0 ]]; then
        OK_STEPS=$((OK_STEPS + 1))
        log "[$label] $(date '+%H:%M:%S') 완료"
    else
        FAIL_STEPS+=("$label(rc=$rc)")
        log "[경고][$label] $(date '+%H:%M:%S') 실패(rc=$rc) — 다음 단계 계속 진행"
    fi

    if [[ "$MAX_RUNTIME" -gt 0 ]]; then
        local elapsed=$(( $(date '+%s') - START_EPOCH ))
        if [[ "$elapsed" -ge "$MAX_RUNTIME" ]]; then
            EXHAUSTED=1
        fi
    fi
}

log "=== $(date '+%Y-%m-%d %H:%M:%S') 맞춤형 정기 크롤링 시작 (mode=$MODE) ==="

# 사전 DB 존재 가드
if [[ ! -f "$SCRIPT_DIR/auction_db.sqlite" ]]; then
    log "[치명] auction_db.sqlite 없음 — 크롤링 중단"
    exit 1
fi

# 0단: 수도권 16개 법원 진행 물건 전수 고속 스캔 (5,000건+ 커버리지 확보)
run_step "수도권 전수 스캔" "$PYTHON" core/fast_metro_scanner.py --scope metro --max-per-court 1200

# 일반 매물: 수도권(서울·경기·인천) 종류별(아파트:0201, 오피스텔:0205, 다세대/빌라:0204) 각 법원당 최대 150개씩 수집
for region in "서울" "경기" "인천"; do
    for ptype in "0201" "0205" "0204"; do
        run_step "$region-$ptype" "$PYTHON" auto_crawling.py --region "$region" --property-type "$ptype" --max-items 150 "${AI_ARGS[@]+"${AI_ARGS[@]}"}"
    done
done

# 상가(0203): 수도권(서울·경기·인천) 법원당 최대 200개씩 수집
for region in "서울" "경기" "인천"; do
    run_step "$region-0203" "$PYTHON" auto_crawling.py --region "$region" --property-type "0203" --max-items 200 "${AI_ARGS[@]+"${AI_ARGS[@]}"}"
done

# 네이버 부동산 상가 실매물(D02/D04) 정기 수집
run_step "네이버 상가" "$PYTHON" -c "from naver_land_scraper import run; run(max_pages=3, headless=True)"

# 네이버 부동산 전월세 시세 보강
run_step "전월세 보강" "$PYTHON" core/naver_rent_enricher.py --districts 35 --pages 2

# 온비드(KAMCO) 공매 OpenAPI 정기 수집 (DATA_GO_KR_KEY 필요 — 없으면 건너뜀)
if [[ -n "${DATA_GO_KR_KEY:-}" ]]; then
    run_step "온비드 공매" "$PYTHON" core/onbid_api_scraper.py --pages 5
else
    SKIP_STEPS=$((SKIP_STEPS + 1))
    log "[건너뜀][온비드 공매] $(date '+%H:%M:%S') DATA_GO_KR_KEY 미설정 — 기존 DB 공매 데이터 유지"
fi

# 시세 매칭 · 낙찰 결과 · 만료 정리 · 법원 사진 백필
run_step "시세 매칭" "$PYTHON" core/market_matcher.py
if [[ -n "${DATA_GO_KR_KEY:-}" ]]; then
    run_step "낙찰결과-온비드" "$PYTHON" core/onbid_results.py --days 7
else
    SKIP_STEPS=$((SKIP_STEPS + 1))
    log "[건너뜀][낙찰결과-온비드] $(date '+%H:%M:%S') DATA_GO_KR_KEY 미설정"
fi
run_step "낙찰결과-대법원" "$PYTHON" core/court_results_scraper.py --courts "서울중앙지방법원,성남지원,수원지방법원,인천지방법원,고양지원,안양지원,부천지원" --max-pages 2
run_step "지난 기일 재확인" "$PYTHON" core/refresh_past_items.py --limit 500
run_step "DB 만료정리" "$PYTHON" cleanup_db.py --days 30
run_step "법원 사진 백필" "$PYTHON" core/backfill_court_photos.py --crawl-limit 250 --concurrency 5

# 3. 모바일 앱·웹 분리 피드 재생성 + 무결성 가드(최소 1,000건 이상 검증)
EXPORT_PHASE=1
# 수익률 복기(resale.json): 발행하는 CI 에서만 다시 뽑는다. 아래 피드 생성이 결과를 내보내며,
# 조회가 실패하면 결과를 저장하지 않으므로 기존 resale.json 이 유지된다. DB 는 읽기 전용.
if [[ "$CI_MODE" == "1" ]]; then
    if [[ -n "${DATA_GO_KR_KEY:-}" ]]; then
        run_step "수익률 복기" "$PYTHON" core/resale_tracker.py --days 365 --top 100
    else
        SKIP_STEPS=$((SKIP_STEPS + 1))
        log "[건너뜀][수익률 복기] $(date '+%H:%M:%S') DATA_GO_KR_KEY 미설정 — 기존 resale.json 유지"
    fi
fi
run_step "모바일 피드 생성" "$PYTHON" export_mobile_feed.py

FEED_VALID="$("$PYTHON" -c "
import json
try:
    d = json.load(open('mobile/public/data/feed_index.json'))
    cnt = len(d.get('items', []))
    print(cnt if cnt >= 1000 else 0)
except Exception:
    print(0)
" 2>/dev/null | tail -n 1 | tr -cd '0-9' || echo 0)"

# 다른 출력이 섞여도 마지막 줄의 숫자만 취한다 (빈 값이면 0)
FEED_VALID="${FEED_VALID:-0}"
[[ "$FEED_VALID" =~ ^[0-9]+$ ]] || FEED_VALID=0
if [[ "$FEED_VALID" -lt 1000 ]]; then
    log "[가드 중단] feed_index.json 검증 실패(건수=$FEED_VALID < 1000) — 커밋/배포를 안전 스킵합니다."
    exit 1
fi
log "[가드 통과] feed_index.json 정상 확인 (${FEED_VALID}건)"

# 3-1. CI 축소 가드: 새 피드 건수가 원격(origin/main → HEAD 폴백) 기존 건수보다 10% 이상 적으면 커밋·푸시 스킵
#      (단, 기존 피드 generated_at이 48시간 이상 지났으면 정지 방지를 위해 갱신 허용)
SHRINK_BLOCKED=0
if [[ "$CI_MODE" == "1" ]]; then
    git fetch origin main >/dev/null 2>&1 || true
    SHRINK_CHECK="$("$PYTHON" -c "
import json, subprocess
from datetime import datetime

raw = None
ref_used = 'none'
for ref in ('origin/main:mobile/public/data/feed_index.json', 'HEAD:mobile/public/data/feed_index.json'):
    try:
        raw = subprocess.check_output(['git', 'show', ref], stderr=subprocess.DEVNULL)
        ref_used = ref.split(':')[0]
        break
    except Exception:
        continue

if not raw:
    print('NONE|0|999.0|none')
else:
    try:
        rd = json.loads(raw.decode('utf-8'))
        rcnt = len(rd.get('items', []))
        rgen = str(rd.get('generated_at') or '').strip()
        age_h = 999.0
        if rgen:
            try:
                dt = datetime.strptime(rgen[:19], '%Y-%m-%d %H:%M:%S')
                age_h = max(0.0, (datetime.now() - dt).total_seconds() / 3600.0)
            except Exception:
                pass
        new_cnt = int('$FEED_VALID')
        if rcnt > 0 and new_cnt < int(rcnt * 0.90):
            if age_h < 48.0:
                print(f'BLOCK|{rcnt}|{age_h:.1f}|{ref_used}')
            else:
                print(f'ALLOW_STALE|{rcnt}|{age_h:.1f}|{ref_used}')
        else:
            print(f'OK|{rcnt}|{age_h:.1f}|{ref_used}')
    except Exception:
        print('NONE|0|999.0|parse_err')
" 2>/dev/null || echo "NONE|0|999.0|err")"
    case "$SHRINK_CHECK" in
        BLOCK\|*)
            IFS='|' read -r _ R_CNT R_AGE R_REF <<< "$SHRINK_CHECK"
            SHRINK_BLOCKED=1
            FAIL_STEPS+=("ci-shrink-guard(${FEED_VALID}<${R_CNT})")
            log "[CI 축소 가드] 기존 ${R_CNT} → 신규 ${FEED_VALID} (차단, 경과 ${R_AGE}h, ref=${R_REF})"
            ;;
        ALLOW_STALE\|*)
            IFS='|' read -r _ R_CNT R_AGE R_REF <<< "$SHRINK_CHECK"
            log "[CI 축소 가드] 기존 ${R_CNT} → 신규 ${FEED_VALID} (48h예외허용, 경과 ${R_AGE}h, ref=${R_REF})"
            ;;
        OK\|*)
            IFS='|' read -r _ R_CNT R_AGE R_REF <<< "$SHRINK_CHECK"
            log "[CI 축소 가드] 기존 ${R_CNT} → 신규 ${FEED_VALID} (허용, 경과 ${R_AGE}h, ref=${R_REF})"
            ;;
        *)
            IFS='|' read -r _ R_CNT R_AGE R_REF <<< "$SHRINK_CHECK"
            log "[CI 축소 가드] 기존 ${R_CNT} → 신규 ${FEED_VALID} (기준없음, 경과 ${R_AGE}h, ref=${R_REF})"
            ;;
    esac
fi

if [[ -n "${SUPABASE_URL:-}" && -n "${SUPABASE_SERVICE_ROLE_KEY:-}" ]]; then
    run_step "Supabase 동기화" "$PYTHON" core/supabase_sync.py
else
    SKIP_STEPS=$((SKIP_STEPS + 1))
    log "[건너뜀][Supabase 동기화] $(date '+%H:%M:%S') SUPABASE_URL/SERVICE_ROLE_KEY 미설정"
fi

# 4. 변경분 커밋·푸시 (easy-auction-web Git 자동빌드 rootDirectory=mobile, Node 22.x 연동)
#    주의: 커밋 메시지에 [skip ci]를 넣지 않는다 — Vercel Git 연동이 그 표시를 보고
#    배포를 건너뛰기 때문에, 넣으면 피드 갱신이 사이트에 반영되지 않는다.
#    (GitHub Actions 봇 토큰 푸시는 워크플로를 재트리거하지 않으므로 순환 실행 위험은 없다.)
FEED_CHANGED="$(git status --porcelain mobile/assets/mobile_feed.json mobile/public/data/ mobile/public/photos/ || true)"
if [[ "$SHRINK_BLOCKED" == "1" ]]; then
    log "[Git] $(date '+%H:%M:%S') CI 축소 가드로 커밋·푸시 생략"
elif [[ "$CI_MODE" != "1" ]]; then
    log "[Git] $(date '+%H:%M:%S') 맥 실행 — 커밋·푸시 생략 (피드 발행은 GitHub Actions 전용)"
elif [[ -n "$FEED_CHANGED" ]]; then
    log "[Git] $(date '+%H:%M:%S') 모바일 피드·사진 변경 감지 → 커밋 및 푸시"
    if [[ "$CI_MODE" == "1" ]]; then
        git config user.name "${GIT_AUTHOR_NAME:-github-actions[bot]}" >> "$LOG" 2>&1
        git config user.email "${GIT_AUTHOR_EMAIL:-41898282+github-actions[bot]@users.noreply.github.com}" >> "$LOG" 2>&1
    fi
    git add mobile/assets/mobile_feed.json mobile/public/data/ mobile/public/photos/ >> "$LOG" 2>&1
    git commit -m "chore(feed): 야간 정기 크롤링 모바일 피드·법원 사진 자동 갱신 ($(date '+%Y-%m-%d %H:%M'), ${FEED_VALID}건)" >> "$LOG" 2>&1 || true

    # --autostash로 작업트리 변경(auction_db.sqlite 등)과 무관하게 CI·로컬(Mac) 모두 리베이스 성공 보장 + 3회 재시도
    for r_try in 1 2 3; do
        if git pull --rebase --autostash origin main >> "$LOG" 2>&1; then
            break
        fi
        log "[경고] git pull --rebase --autostash 실패 (시도 $r_try/3) → 5초 후 재시도"
        git rebase --abort >> "$LOG" 2>&1 || true
        sleep 5
    done

    PUSHED=0
    for attempt in 1 2 3; do
        if git push origin main >> "$LOG" 2>&1; then
            PUSHED=1
            break
        fi
        log "[경고] git push 실패 (시도 $attempt/3) → 5초 후 재시도"
        sleep 5
        git pull --rebase --autostash origin main >> "$LOG" 2>&1 || { git rebase --abort >> "$LOG" 2>&1 || true; }
    done
    if [[ "$PUSHED" != "1" ]]; then
        FAIL_STEPS+=("git-push")
        log "[경고] git push 실패 (로컬 커밋 유지)"
    fi
else
    log "[Git] $(date '+%H:%M:%S') 모바일 피드 변경분 없음 (커밋 스킵)"
fi

log "=== $(date '+%Y-%m-%d %H:%M:%S') 완료 (성공 ${OK_STEPS}단계 / 건너뜀 ${SKIP_STEPS}단계 / 경고 ${#FAIL_STEPS[@]}단계: ${FAIL_STEPS[*]:-없음}) ==="
