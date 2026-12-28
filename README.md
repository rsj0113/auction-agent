# auction-agent (이지경매)

법원경매·온비드 공매 물건을 수집해 모바일 앱(이지경매)과 웹에 보여준다.

> **아키텍처 문서의 원본:** 노션 [아키텍처 (Architecture & Pipeline)](https://app.notion.com/p/425fd324e41a811d8db7e50dac4bde87)
> 아래는 그 페이지의 요약에, 코드에서 확인한 내용을 보탠 것이다 (2026-12-28 기준). 둘이 다르면 원본과 코드를 함께 확인한다.

## 아키텍처

### 기술 스택

| 계층 | 기술 스택 | 주요 역할 |
| --- | --- | --- |
| Frontend | Next.js 16, TypeScript, TailwindCSS | 웹 대시보드, Leaflet 지도, AI 권리분석 카드, Vercel 배포 |
| Mobile | Expo (React Native), TypeScript | 이지경매 앱·웹, 정적 JSON 피드 |
| Backend | FastAPI (Python 3.11), Uvicorn, PM2 | 매물 API, 필터·정렬, AI 분석 연동 |
| Database | SQLite (`auction_db.sqlite`) | 매물, 낙찰 결과, 좌표 |
| AI Engine | Google Gemini Flash (대체: OpenAI) | 권리분석, 대항력 임차인, 안전마진·수익률 |
| Scheduler | GitHub Actions, 맥 launchd·crontab | 야간 크롤링과 피드 갱신 |

### 수집 파이프라인

```mermaid
flowchart TD
    A1["법원경매 (fast_metro_scanner.py, auto_crawling.py)"] --> D["SQLite DB"]
    A2["온비드 공매 (onbid_api_scraper.py)"] --> D
    A3["네이버 상가·전월세 (naver_land_scraper.py, naver_rent_enricher.py)"] --> D
    A4["낙찰결과 (court_results_scraper.py, onbid_results.py)"] --> D

    D --> E["지오코더 (geocoder.py)"]
    E --> F["권리분석: AI 또는 규칙 엔진"]
    F --> G["시세 매칭·안전마진 (market_matcher.py)"]
    G --> H["FastAPI (backend/main.py)"]
    H --> I["Next.js 웹 (frontend)"]
    G --> J["export_mobile_feed.py"]
    J --> K["정적 JSON 피드"]
    K --> L["이지경매 (mobile)"]
```

### 전체 연결 (코드에서 확인)

실선은 코드에서 확인한 연결, **점선은 조건부이거나 추정**이다.

```mermaid
flowchart TB
  subgraph runners["야간 크롤러: crawl_nightly.sh"]
    GHA["GitHub Actions (--ci, 05:30 KST 예약)"]
    MAC["맥 launchd / crontab"]
  end

  DB[("auction_db.sqlite")]
  FEED["mobile/public, mobile/assets"]
  REPO["GitHub main"]
  APP["Vercel easy-auction-web (mobile/)"]
  FRONT["Vercel frontend (Next.js)"]
  BACK["backend (FastAPI)"]
  RTMS["국토부 실거래가 API"]
  RESALE["resale_tracker.py"]
  VILLA["villa_transactions.py"]
  SUPA[("Supabase")]

  GHA --> DB
  MAC --> DB
  DB -- "export_mobile_feed.py" --> FEED
  FEED -- "커밋·push" --> REPO
  REPO -- "Git 연동 자동 배포" --> APP
  REPO -. "배포 방식 추정" .-> FRONT
  FRONT -- "/api/* 프록시 (BACKEND_URL)" --> BACK
  DB --> BACK
  BACK --> VILLA
  RTMS --> VILLA
  RTMS --> RESALE
  DB -- "읽기 전용" --> RESALE
  RESALE -. "앱 연동은 설계만" .-> FEED
  DB -. "환경변수가 있을 때" .-> SUPA
  SUPA -. "설정 시 앱이 우선 조회" .-> APP
```

### 야간 크롤러

`crawl_nightly.sh` 하나를 두 곳에서 실행한다. 수집 → 시세 매칭 → 낙찰 결과 → 지난 기일 재확인 → 만료 정리 → 사진 백필 → 피드 생성 → 커밋·push 순서다.

| 실행 위치 | 설정 | 비고 |
| --- | --- | --- |
| GitHub Actions | `.github/workflows/nightly-crawl.yml` | DB 를 Actions 캐시로 이어받는다. 매물 수가 크게 줄면 커밋을 막는다 |
| 맥 | launchd, `crontab` | 저장소 밖의 로컬 설정. 자격증명이 없는 cron 세션은 바로 종료한다 |

두 곳의 DB 는 서로 다르고 둘 다 `main` 에 push 하므로 피드 파일(`mobile/public/data`)이 충돌할 수 있다.

> **주의:** 맥에는 `auto_git_backup.sh` 도 매시 돌며 `main` 의 코드·문서 변경을 커밋하고 push 한다. 로컬 `main` 에 직접 커밋·병합하면 PR 을 거치지 않고 운영에 반영될 수 있다.

### 주요 모듈

| 파일 | 역할 |
| --- | --- |
| `auto_crawling.py`, `core/fast_metro_scanner.py` | 법원경매 물건 수집 (상세 / 수도권 목록 전수) |
| `core/onbid_api_scraper.py` | 온비드 공매 OpenAPI |
| `naver_land_scraper.py`, `core/naver_rent_enricher.py` | 네이버 상가 실매물, 전월세 시세 |
| `core/court_results_scraper.py`, `core/onbid_results.py` | 낙찰·매각 결과 |
| `core/refresh_past_items.py`, `core/case_identity.py` | 지난 기일 재확인, 타 법원 덮어쓰기 차단 |
| `core/geocoder.py`, `core/backfill_court_photos.py` | 좌표, 법원 사진 |
| `core/market_matcher.py`, `core/special_rights.py` | 시세·안전마진, 특수권리 태깅 |
| `export_mobile_feed.py` | 모바일 피드(경량 목록 + 64개 상세 조각) 생성 |
| `core/resale_tracker.py` | 낙찰 후 매도 추정(세후). 앱 연동은 [설계안](docs/수익률_복기_설계안.md) 단계 |
| `core/villa_transactions.py` | 빌라 같은 건물 실거래 |
| `core/agent_advisor.py`, `core/post_auction_analyzer.py`, `core/gemini_helper.py` | 웹의 AI 분석·상담 |
| `core/supabase_sync.py` | 피드를 Supabase 로 동기화 |

`auction_items` 의 기본키는 사건번호 하나라, 법원이 다른 같은 번호가 겹칠 수 있다(`case_identity.py` 가 덮어쓰기를 막는다).

### 실거래가 API

`resale_tracker` 와 `villa_transactions` 는 국토부 API 를 환경변수 `DATA_GO_KR_KEY` 로 호출한다.

| 유형 | 서비스 |
| --- | --- |
| 아파트 | `RTMSDataSvcAptTradeDev` |
| 연립다세대 | `RTMSDataSvcRHTrade2` |
| 오피스텔 | `RTMSDataSvcOffiTrade` |

- `resale_tracker`: DB 를 읽기 전용으로 열고 결과를 `logs/resale/` 에 쓴다. 정기 실행은 아직 없다.
- `villa_transactions`: 응답을 `logs/cache/` 에 저장하고, 목록 화면은 캐시만 읽는다. 캐시 채우기(`python core/villa_transactions.py`)는 아직 정기 실행에 없다.

## 배포 흐름

```
작업 브랜치 → PR (base: main) → Vercel 미리보기 → 병합 → 운영
```

1. 작업 브랜치를 push 하고 PR 을 만든다.
2. Vercel 이 `mobile/` 미리보기를 만든다. `frontend`·`backend` 변경은 미리보기에 나타나지 않는다.
3. 병합하면 `easy-auction-web` 이 자동 배포되고, GitHub Actions 는 다음 실행부터 새 코드를 쓴다.
4. 맥의 크롤러는 로컬 저장소를 갱신해야 새 코드를 쓴다. `backend` 는 재시작해야 반영된다.
