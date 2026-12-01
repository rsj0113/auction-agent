# 자동 크롤링 워크플로 설치 안내

`ci/nightly-crawl.workflow.yml`은 `.github/workflows/nightly-crawl.yml`로 옮겨야 GitHub Actions가 인식한다.
Pickle의 GitHub 연결(GitHub App)은 **워크플로 파일(`.github/workflows/*`) 쓰기 권한이 없어** 이 파일만은
자동으로 올릴 수 없다. 아래 둘 중 하나로 한 번만 옮기면 된다.

## 방법 1. Pickle GitHub 앱에 Workflows 쓰기 권한 주기 (권장 — 이후 자동 관리)

1. https://github.com/settings/installations → **Pickle** → **Configure**
2. **Repository access**에서 `rsj0113/auction-agent`가 포함돼 있는지 확인
3. **Permissions → Workflows**를 **Read and write**로 변경 후 저장

권한을 준 뒤에는 이 파일을 `.github/workflows/nightly-crawl.yml`로 옮겨 푸시하면 된다.

## 방법 2. GitHub 웹에서 직접 파일 만들기 (권한 변경 없이 1분)

1. https://github.com/rsj0113/auction-agent → `ci/nightly-crawl.workflow.yml` 열기 → **Raw**
2. 새 파일 만들기: https://github.com/rsj0113/auction-agent/new/main/.github/workflows
   파일 이름 `nightly-crawl.yml` → 내용 전체 붙여넣기 → **Commit changes**
3. 저장소 **Actions** 탭에서 `이지경매 야간 자동 크롤링 · 피드 갱신` → **Run workflow**로 1회 시험 실행

## 워크플로가 하는 일

- 매일 05:30 KST(`cron: '30 20 * * *'`)에 `bash crawl_nightly.sh --ci` 실행
- 수도권 16개 법원 + 아파트/오피스텔/빌라/상가 수집 → 피드 재생성 → `main`에 커밋·푸시
- 푸시되면 Vercel `easy-auction-web` Git 연동이 자동 재배포 (별도 Vercel 설정 불필요)

## 필요한 저장소 Secret (Settings → Secrets and variables → Actions)

| 이름 | 필요성 | 없을 때 동작 |
| --- | --- | --- |
| `DATA_GO_KR_KEY` | 공공데이터포털 온비드 공매 OpenAPI 인증키 | 온비드 공매 수집·낙찰결과 단계를 건너뛰고 기존 DB 공매 데이터 유지 |
| `OPENAI_API_KEY` 또는 `GEMINI_API_KEY` | 신규 물건 AI 분석(기존에는 맥북 `.env`) | 규칙 엔진(`--fast-rule`)으로 대체 — 신규 물건만 영향 |
| `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY` | Supabase 피드 동기화(현재 미연결) | 동기화 단계만 건너뜀 |

Secret이 하나도 없어도 경매 크롤링·피드 갱신·배포는 정상 동작한다.

## 처음 실행할 때 확인할 것

- **워크플로 권한**: 저장소 → Settings → Actions → General → *Workflow permissions*가
  **Read and write permissions**인지 확인. Read-only면 피드 커밋·푸시 단계가 403으로 실패한다.
- **첫 실행 결과**: Actions 실행 화면 요약(Step summary)에 피드 생성시각·매물 수·성공 단계 수가 남는다.
  로그는 `crawl-log-<run_id>` 아티팩트(14일 보관)로도 받을 수 있다.
- **크롤링이 막힐 때**: 성공 단계가 3개 미만이면 워크플로가 실패로 표시된다.
  법원 사이트가 러너 IP를 막는 경우가 대표적이며, 그때는 로그의 `[경고][단계]` 줄을 보면 어느 단계인지 알 수 있다.
