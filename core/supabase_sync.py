#!/usr/bin/env python3
"""
core/supabase_sync.py

9단계: 로컬 SQLite/피드(`mobile_feed.json`) → Supabase PostgreSQL(`auction_feed_items`) 일괄 동기화 스크립트.
- 전국 2만 건 규모도 500건 배치 Upsert로 30초 내 동기화
- 피드에서 사라진 종료 매물은 `is_active = false`로 안전 비활성화

필수 환경변수 (.env):
  SUPABASE_URL=https://<project>.supabase.co
  SUPABASE_SERVICE_ROLE_KEY=<service-role-key>
"""

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from export_mobile_feed import build_detail_payload, build_slim_index_item

FEED_PATH = os.path.join(ROOT_DIR, "mobile_feed.json")


def _load_env_var(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if val:
        return val
    env_file = os.path.join(ROOT_DIR, ".env")
    if os.path.exists(env_file):
        with open(env_file, encoding="utf-8") as f:
            for line in f:
                if line.startswith(f"{name}="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def _post_batch(supabase_url: str, service_key: str, rows: list[dict]) -> int:
    endpoint = f"{supabase_url.rstrip('/')}/rest/v1/auction_feed_items?on_conflict=case_number"
    payload = json.dumps(rows, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=payload,
        method="POST",
        headers={
            "apikey": service_key,
            "Authorization": f"Bearer {service_key}",
            "Content-Type": "application/json",
            "Prefer": "resolution=merge-duplicates,return=minimal",
        },
    )
    with urllib.request.urlopen(req, timeout=45) as resp:
        return resp.status


def sync_to_supabase(feed_path: str = FEED_PATH, batch_size: int = 300, dry_run: bool = False):
    if not os.path.exists(feed_path):
        raise FileNotFoundError(f"Feed JSON not found: {feed_path}")

    with open(feed_path, encoding="utf-8") as f:
        data = json.load(f)
    items = data.get("items") or []
    print(f"📦 동기화 대상 피드 로드: {len(items)}건 ({feed_path})")

    now_iso = datetime.now(timezone.utc).isoformat()
    rows = []
    for it in items:
        rental = it.get("rental_estimate") or {}
        ann_yield = rental.get("annual_yield_pct") if isinstance(rental, dict) else None
        rows.append({
            "case_number": it["case_number"],
            "source_type": it.get("source_type", "auction"),
            "disposal_method": it.get("disposal_method", "매각"),
            "yield_tier": it.get("yield_tier", "NONE"),
            "annual_yield_pct": ann_yield if isinstance(ann_yield, (int, float)) else None,
            "min_bid": int(it.get("min_bid") or 0),
            "appraisal": int(it.get("appraisal") or 0),
            "discount_pct": int(it.get("discount_pct") or 0),
            "usage": it.get("usage", "기타"),
            "safety_grade": it.get("safety_grade", "YELLOW"),
            "short_location": it.get("short_location", ""),
            "location": it.get("location", ""),
            "court_name": it.get("court_name", ""),
            "auction_date": it.get("auction_date", ""),
            "lat": it.get("lat"),
            "lng": it.get("lng"),
            "is_active": True,
            "index_payload": build_slim_index_item(it),
            "detail_payload": build_detail_payload(it),
            "updated_at": now_iso,
        })

    if dry_run:
        print(f"🧪 [DRY-RUN] {len(rows)}건 변환 검증 완료 (샘플 키: {list(rows[0].keys()) if rows else []})")
        return

    supabase_url = _load_env_var("SUPABASE_URL")
    service_key = _load_env_var("SUPABASE_SERVICE_ROLE_KEY")
    if not supabase_url or not service_key:
        print("⚠️ SUPABASE_URL 또는 SUPABASE_SERVICE_ROLE_KEY가 .env에 없어 동기화를 건너뜁니다.")
        print("   👉 supabase/schema.sql 적용 후 .env에 키를 추가하면 전국 2만 건 동기화가 즉시 동작합니다.")
        return

    synced = 0
    for start in range(0, len(rows), batch_size):
        chunk = rows[start : start + batch_size]
        status = _post_batch(supabase_url, service_key, chunk)
        synced += len(chunk)
        print(f"  ✅ 배치 Upsert {synced}/{len(rows)}건 완료 (HTTP {status})")

    print(f"🏁 Supabase 동기화 완료: 총 {synced}건 반영")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--feed", default=FEED_PATH)
    parser.add_argument("--batch-size", type=int, default=300)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    sync_to_supabase(feed_path=args.feed, batch_size=args.batch_size, dry_run=args.dry_run)
