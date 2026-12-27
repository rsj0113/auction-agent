# auction-agent (이지경매)

법원경매·온비드 공매 물건을 수집해 모바일 앱(이지경매)과 웹에 보여준다.

## 아키텍처

실선은 코드에서 확인한 연결, **점선은 조건부이거나 추정**이다.

```mermaid
flowchart TB
  subgraph sources["외부 데이터"]
    COURT["대법원 법원경매정보"]
    ONBID["온비드 OpenAPI (data.go.kr)"]
    NAVER["네이버 부동산"]
    RTMS["국토부 실거래가 API (data.go.kr)"]
  end

  subgraph runners["야간 크롤러: crawl_nightly.sh"]
    GHA["GitHub Actions (--ci, 매일 05:30 KST 예약)"]
    MAC["맥 launchd 03:00 / crontab 매시"]
  end

  subgraph collect["수집·가공"]
    SCAN["core/fast_metro_scanner.py, auto_crawling.py"]
    AUX["court_results_scraper, onbid_*, naver_*, market_matcher, refresh_past_items"]
  end

  DB[("auction_db.sqlite")]
  EXPORT["export_mobile_feed.py"]
  FEED["mobile/public/data, mobile/public/photos, mobile/assets"]
  REPO["GitHub main"]

  subgraph vercel["Vercel"]
    APP["easy-auction-web: mobile/ (Expo 웹)"]
    INVITE["mobile/api/verify-invite.js"]
    FRONT["frontend (Next.js)"]
  end

  BACK["backend/main.py (FastAPI, 로컬 8000)"]
  RESALE["core/resale_tracker.py"]
  VILLA["core/villa_transactions.py"]
  SUPA[("Supabase")]

  GHA --> collect
  MAC --> collect
  COURT --> SCAN
  COURT --> AUX
  ONBID --> AUX
  NAVER --> AUX
  SCAN --> DB
  AUX --> DB
  DB --> EXPORT --> FEED
  FEED -- "커밋·push" --> REPO
  REPO -- "Git 연동 자동 배포" --> APP
  APP -- "정적 JSON 읽기" --> FEED
  APP --> INVITE
  INVITE -. "환경변수가 있을 때" .-> SUPA
  EXPORT -. "환경변수가 있을 때 (supabase_sync)" .-> SUPA
  SUPA -. "설정 시 앱이 우선 조회" .-> APP

  DB --> BACK
  BACK --> VILLA
  FRONT -- "/api/* 프록시 (BACKEND_URL)" --> BACK
  REPO -. "배포 방식 추정" .-> FRONT

  DB -- "읽기 전용" --> RESALE
  RTMS --> RESALE
  RTMS --> VILLA
  RESALE --> OUT["logs/resale (JSON·SQLite)"]
  OUT -. "앱 연동은 설계만" .-> EXPORT
```

### 야간 크롤러

`crawl_nightly.sh` 하나를 두 곳에서 실행한다. 수집 → 시세 매칭 → 낙찰 결과 → 지난 기일 재확인 → 만료 정리 → 사진 백필 → 피드 생성 → 커밋·push 순서다.

| 실행 위치 | 설정 | 비고 |
| --- | --- | --- |
| GitHub Actions | `.github/workflows/nightly-crawl.yml` | DB 를 Actions 캐시로 이어받는다. 매물 수 급감 시 커밋을 막는다 |
| 맥 | launchd `com.studioeasy.auction-nightly`, `crontab` | 저장소 밖의 로컬 설정. 자격증명이 없는 cron 세션은 바로 종료한다. 실패 시 Vercel CLI 배포는 `--force` 일 때만 |

두 곳의 DB 는 서로 다르고 둘 다 `main` 에 push 하므로 피드 파일(`mobile/public/data`)이 충돌할 수 있다.

맥에는 `auto_git_backup.sh` 도 매시 돌며 `main` 의 코드·문서 변경을 커밋하고 push 한다.

### 데이터

`auction_db.sqlite` 가 중심 저장소다. 주요 테이블은 `auction_items`(진행 물건), `auction_results`(낙찰·매각 결과), `naver_listings`(네이버 매물). `auction_items` 의 기본키는 사건번호 하나라 법원이 다른 같은 번호가 겹칠 수 있다(`core/case_identity.py` 가 덮어쓰기를 막는다).

### core/ 주요 모듈

| 모듈 | 역할 |
| --- | --- |
| `fast_metro_scanner` | 수도권 법원 목록 고속 수집 |
| `court_results_scraper`, `onbid_results` | 낙찰·매각 결과 |
| `onbid_api_scraper`, `naver_rent_enricher` | 공매 물건, 전월세 시세 |
| `refresh_past_items`, `case_identity` | 지난 기일 재확인, 타 법원 덮어쓰기 차단 |
| `market_matcher`, `special_rights` | 시세·인수보증금, 특수권리 태깅 |
| `geocoder`, `backfill_court_photos` | 좌표, 법원 사진 |
| `agent_advisor`, `post_auction_analyzer`, `gemini_helper` | 웹의 AI 분석·상담 |
| `resale_tracker` | 낙찰 후 매도 추정 |
| `villa_transactions` | 빌라 같은 건물 실거래 |
| `supabase_sync` | 피드를 Supabase 로 동기화 |

### 웹과 앱

- **mobile/ (이지경매 앱):** 서버 없이 정적 JSON 을 읽는다. 웹은 `/data/feed_index.json` 과 64개 상세 조각을 읽고, 실패하면 번들에 든 `assets/mobile_feed.json` 을 쓴다. 피드는 `main` 에 push 될 때 갱신된다.
- **frontend/ + backend/:** Next.js 웹이 `/api/*` 를 FastAPI 로 넘긴다. `BACKEND_URL` 이 없으면 ngrok 주소를 쓴다(`start_all.sh`). 피드에 든 일부 사진 주소는 `frontend` 의 Vercel 도메인을 가리킨다. `frontend` 가 어떻게 배포되는지는 저장소에서 확인하지 못했다(추정).

### 실거래가 API

`resale_tracker` 와 `villa_transactions` 는 국토부 API 3종을 `DATA_GO_KR_KEY` 로 호출한다.

| 유형 | 서비스 |
| --- | --- |
| 아파트 | `RTMSDataSvcAptTradeDev` |
| 연립다세대 | `RTMSDataSvcRHTrade2` |
| 오피스텔 | `RTMSDataSvcOffiTrade` |

- `resale_tracker`: DB 를 읽기 전용으로 열고 결과를 `logs/resale/` 에 쓴다. 정기 실행은 아직 없고, 앱 연동은 [설계안](docs/수익률_복기_설계안.md) 단계다.
- `villa_transactions`: 응답을 `logs/cache/` 에 저장한다. 목록 화면은 캐시만 읽는다. 캐시 채우기 `python core/villa_transactions.py` 는 아직 정기 실행에 없다.

## 배포 흐름

```
작업 브랜치 → PR (base: main) → Vercel 미리보기 (easy-auction-web) → 병합 → 운영
```

1. 작업 브랜치를 push 하고 PR 을 만든다.
2. Vercel 이 `mobile/` 미리보기를 만든다(PR #3 에서 확인). `frontend`·`backend` 변경은 이 미리보기에 나타나지 않는다.
3. 병합하면 `main` 이 갱신되어 `easy-auction-web` 이 자동 배포되고, GitHub Actions 는 다음 실행부터 새 코드를 쓴다.
4. 맥의 크롤러는 로컬 저장소를 갱신해야 새 코드를 쓴다. `backend` 는 재시작해야 반영된다.

주의: 맥의 `main` 에 직접 커밋·병합하면 PR 을 거치지 않고 자동 백업·야간 작업이 push 할 수 있다.
