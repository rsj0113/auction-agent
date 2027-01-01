#!/usr/bin/env bash
set -euo pipefail

# 13단계 안정화: 대용량 바이너리(auction_db.sqlite, frontend/public/photos) 자동 커밋 방지
# 및 변경 없는 시간대 빈 커밋/불필요한 push 스킵
cd /Users/seonjin/vscode_project/auction_agent || exit 1

# DB 파일·대용량 로컬 사진·임시 로그·모바일 피드(GitHub Actions만 발행) 제외하고 코드/문서 변경분만 안전 확인
git add -A -- ':!auction_db.sqlite' ':!auction_db.sqlite-*' ':!mobile_feed.json' ':!frontend/public/photos' ':!logs' ':!mobile/assets/mobile_feed.json' ':!mobile/public/data' ':!mobile/public/photos' || true

if git diff --cached --quiet; then
    exit 0
fi

git commit -m "chore(backup): Auto backup $(date +'%Y-%m-%d %H:%M:%S')" || exit 0
git push origin main || true
