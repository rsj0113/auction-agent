#!/usr/bin/env python3
"""
core/backfill_court_photos.py

법원 감정평가서 사진 수집 · 404 복구 · 모바일 경량 WebP 최적화 파이프라인.

동작 2단계:
  1) [로컬 404 복구] DB에 /photos/*.jpg 경로가 있고 로컬 frontend/public/photos/ 에 파일이 존재하지만
     Git/Vercel에 미반영되어 404가 나는 활성 매물들을 mobile/public/photos/*.webp (540px, q=66)로
     경량 변환·배치 (HIGH/MID는 최대 3장, LOW/NONE은 대표 1장).
  2) [신규 미수집 법원 사진 크롤링] 8단계 전수 스캔 등으로 DB에 photo_url이 비어 있는 활성 매물 중
     우선순위(오늘의 추천/핀 → 🔥 고수익(HIGH) → 📈 중수익(MID) → LOW → 고할인/임박 주거·상가) 순으로
     대법원 경매정보(courtauction.go.kr) 상세 API(dma_result.csPicLst)에서 실제 감정평가서 사진을 수집,
     경량 WebP로 mobile/public/photos/ 저장 + auction_items(photo_url, photos) 업데이트.
"""

import argparse
import asyncio
import base64
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
from typing import Dict, List, Optional, Set, Tuple

from PIL import Image
from playwright.async_api import async_playwright

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.path.join(BASE_DIR, "auction_db.sqlite")
FEED_INDEX_PATH = os.path.join(BASE_DIR, "mobile", "public", "data", "feed_index.json")
FRONTEND_PHOTOS_DIR = os.path.join(BASE_DIR, "frontend", "public", "photos")
MOBILE_PHOTOS_DIR = os.path.join(BASE_DIR, "mobile", "public", "photos")

os.makedirs(FRONTEND_PHOTOS_DIR, exist_ok=True)
os.makedirs(MOBILE_PHOTOS_DIR, exist_ok=True)

# 공식 검증된 수도권 16개 법원 B-코드 (core/fast_metro_scanner.py 기준)
COURT_NAME_TO_CODE: Dict[str, str] = {
    "서울중앙지방법원": "B000210",
    "서울동부지방법원": "B000211",
    "서울남부지방법원": "B000212",
    "서울북부지방법원": "B000213",
    "서울서부지방법원": "B000215",
    "수원지방법원": "B000250",
    "성남지원": "B000251",
    "여주지원": "B000252",
    "평택지원": "B000253",
    "안산지원": "B250826",
    "안양지원": "B000254",
    "의정부지방법원": "B000214",
    "고양지원": "B214807",
    "남양주지원": "B214804",
    "인천지방법원": "B000240",
    "부천지원": "B000241",
}

LOCATION_TO_COURT_CODE: Dict[str, str] = {
    "강남": "B000210", "서초": "B000210", "종로": "B000210", "중구": "B000210",
    "용산": "B000210", "동작": "B000210", "관악": "B000210",
    "송파": "B000211", "강동": "B000211", "광진": "B000211", "성동": "B000211",
    "양천": "B000212", "강서": "B000212", "영등포": "B000212", "구로": "B000212", "금천": "B000212",
    "노원": "B000213", "도봉": "B000213", "강북": "B000213", "중랑": "B000213", "동대문": "B000213",
    "은평": "B000215", "마포": "B000215", "서대문": "B000215",
    "성남": "B000251", "분당": "B000251", "광주": "B000251", "하남": "B000251",
    "수원": "B000250", "용인": "B000250", "화성": "B000250", "오산": "B000250",
    "안양": "B000254", "군포": "B000254", "의왕": "B000254", "과천": "B000254",
    "안산": "B250826", "시흥": "B250826", "광명": "B250826",
    "고양": "B214807", "일산": "B214807", "파주": "B214807",
    "남양주": "B214804", "구리": "B214804", "가평": "B214804",
    "의정부": "B000214", "양주": "B000214", "포천": "B000214", "동두천": "B000214", "연천": "B000214",
    "평택": "B000253", "안성": "B000253",
    "여주": "B000252", "양평": "B000252", "이천": "B000252",
    "부천": "B000241", "김포": "B000241",
    "인천": "B000240", "부평": "B000240", "계양": "B000240", "남동": "B000240",
    "연수": "B000240", "미추홀": "B000240", "서구": "B000240", "중구": "B000210",
}

_CASE_KIND_CODES = {"타경": "0130", "타특": "0140", "타기": "0150"}
WEBP_MAX_DIM = 540
WEBP_QUALITY = 66


def to_api_cs_no(case_no: str) -> str:
    m = re.match(r"(\d{4})(타경|타특|타기)\s*(\d+)", case_no.strip())
    if m:
        year, kind, num = m.groups()
        code = _CASE_KIND_CODES.get(kind, "0130")
        return f"{year}{code}{num.zfill(6)}"
    return case_no


def resolve_court_code(court_name: str, location: str) -> str:
    cn = (court_name or "").strip()
    if cn in COURT_NAME_TO_CODE:
        return COURT_NAME_TO_CODE[cn]
    for name, code in COURT_NAME_TO_CODE.items():
        if name.replace("지방법원", "") in cn and cn:
            return code
    loc = location or ""
    if "인천" in loc:
        return "B000240"
    for kw, code in LOCATION_TO_COURT_CODE.items():
        if kw in loc:
            return code
    return "B000210"


def save_webp_from_bytes(img_bytes: bytes, dest_path: str) -> bool:
    try:
        with Image.open(io.BytesIO(img_bytes)) as im:
            im = im.convert("RGB")
            im.thumbnail((WEBP_MAX_DIM, WEBP_MAX_DIM), Image.Resampling.LANCZOS)
            im.save(dest_path, format="WEBP", quality=WEBP_QUALITY, method=4)
        return os.path.exists(dest_path) and os.path.getsize(dest_path) > 500
    except Exception:
        return False


def convert_local_to_webp(src_path: str, dest_path: str) -> bool:
    if os.path.exists(dest_path) and os.path.getsize(dest_path) > 500:
        return True
    try:
        with Image.open(src_path) as im:
            im = im.convert("RGB")
            im.thumbnail((WEBP_MAX_DIM, WEBP_MAX_DIM), Image.Resampling.LANCZOS)
            im.save(dest_path, format="WEBP", quality=WEBP_QUALITY, method=4)
        return os.path.exists(dest_path) and os.path.getsize(dest_path) > 500
    except Exception:
        return False


def load_git_tracked_frontend_photos() -> Set[str]:
    try:
        out = subprocess.check_output(
            ["git", "-C", BASE_DIR, "ls-files", "frontend/public/photos/"],
            text=True,
            stderr=subprocess.DEVNULL,
        )
        return {os.path.basename(line.strip()) for line in out.splitlines() if line.strip()}
    except Exception:
        return set()


def load_feed_tier_map() -> Dict[str, dict]:
    if not os.path.exists(FEED_INDEX_PATH):
        return {}
    try:
        with open(FEED_INDEX_PATH, "r", encoding="utf-8") as f:
            raw = json.load(f)
        items = raw.get("items", []) if isinstance(raw, dict) else raw
        return {it["case_number"]: it for it in items if isinstance(it, dict) and it.get("case_number")}
    except Exception:
        return {}


def rescue_local_404_photos(conn: sqlite3.Connection, tier_map: Dict[str, dict]) -> Tuple[int, int]:
    """
    로컬 frontend/public/photos/에는 존재하지만 Git에 미반영(라이브 404)된 활성 매물 사진을
    mobile/public/photos/*.webp 로 경량 변환하여 100% same-origin 서빙 가능하게 복구한다.
    """
    tracked = load_git_tracked_frontend_photos()
    local_files = set(os.listdir(FRONTEND_PHOTOS_DIR)) if os.path.isdir(FRONTEND_PHOTOS_DIR) else set()
    cur = conn.cursor()
    rows = cur.execute(
        """
        SELECT case_number, photo_url, photos
        FROM auction_items
        WHERE COALESCE(status_flag, '') != 'CLOSED'
          AND appraisal > 0 AND min_bid >= 1000000
          AND photo_url IS NOT NULL AND photo_url != ''
        """
    ).fetchall()

    rescued_items = 0
    written_files = 0

    for case_no, photo_url, photos_raw in rows:
        p0 = (photo_url or "").strip()
        if not p0 or p0.startswith("http"):
            continue
        bn0 = os.path.basename(p0)
        # 이미 Git 추적되어 frontend-nine-gules-14.vercel.app 에서 200 반환되는 파일이면 기본 스킵
        # 단, HIGH/MID 매물의 추가 사진 중 미추적 404가 있을 수 있으므로 체크
        meta = tier_map.get(case_no, {})
        tier = (meta.get("yield_tier") or "NONE").upper()
        max_photos = 3 if tier in ("HIGH", "MID") else 1

        candidates: List[str] = []
        if photos_raw:
            try:
                parsed = json.loads(photos_raw) if isinstance(photos_raw, str) else photos_raw
                if isinstance(parsed, list):
                    for p in parsed:
                        if isinstance(p, str) and p.strip().startswith("/photos/"):
                            candidates.append(os.path.basename(p.strip()))
            except Exception:
                pass
        if bn0 not in candidates:
            candidates.insert(0, bn0)

        # 법원 감정평가서 사진(_sv 제외)을 우선 앞에 배치
        candidates.sort(key=lambda fn: (1 if "_sv." in fn else 0))

        needs_rescue = any((fn not in tracked) and (fn in local_files) for fn in candidates[:max_photos])
        if not needs_rescue:
            continue

        item_ok = False
        converted = 0
        for fn in candidates:
            if converted >= max_photos:
                break
            if fn not in local_files:
                continue
            stem, _ = os.path.splitext(fn)
            dest_name = f"{stem}.webp"
            src_path = os.path.join(FRONTEND_PHOTOS_DIR, fn)
            dest_path = os.path.join(MOBILE_PHOTOS_DIR, dest_name)
            existed = os.path.exists(dest_path) and os.path.getsize(dest_path) > 500
            if convert_local_to_webp(src_path, dest_path):
                item_ok = True
                converted += 1
                if not existed:
                    written_files += 1

        if item_ok:
            rescued_items += 1

    return rescued_items, written_files


def select_crawl_targets(conn: sqlite3.Connection, tier_map: Dict[str, dict], limit: int) -> List[dict]:
    """DB에 photo_url이 비어 있는 활성 법원경매 매물을 수익률·추천 우선순위로 선별한다."""
    cur = conn.cursor()
    rows = cur.execute(
        """
        SELECT case_number, court_name, location, usage, appraisal, min_bid,
               COALESCE(failed_count, 0) AS failed_count,
               COALESCE(auction_date, '') AS auction_date
        FROM auction_items
        WHERE COALESCE(status_flag, '') != 'CLOSED'
          AND appraisal > 0 AND min_bid >= 1000000
          AND (photo_url IS NULL OR TRIM(photo_url) = '')
        """
    ).fetchall()

    tier_rank = {"HIGH": 0, "MID": 1, "LOW": 2, "NONE": 3}
    usage_rank = {"아파트": 0, "오피스텔": 1, "다세대/빌라": 2, "빌라": 2, "상가/근린시설": 3, "상가": 3}

    candidates = []
    for case_no, court_name, location, usage, appraisal, min_bid, failed_cnt, auction_date in rows:
        meta = tier_map.get(case_no, {})
        tier = (meta.get("yield_tier") or "NONE").upper()
        disc = meta.get("discount_pct")
        if disc is None and appraisal > 0:
            disc = round((1 - min_bid / appraisal) * 100)
        d_day = str(meta.get("d_day") or "")
        upcoming = 0 if (d_day.startswith("D-") or d_day == "D-Day") else 1
        est_yield = 0.0
        re_est = meta.get("rental_estimate")
        if isinstance(re_est, dict):
            est_yield = float(re_est.get("gross_yield_pct") or re_est.get("yield_pct") or 0.0)

        sort_key = (
            tier_rank.get(tier, 3),
            -est_yield,
            upcoming,
            usage_rank.get(usage or "", 5),
            -(disc or 0),
            -failed_cnt,
            auction_date or "99999999",
        )
        candidates.append(
            {
                "case_number": case_no,
                "court_name": court_name or "",
                "location": location or "",
                "usage": usage or "",
                "tier": tier,
                "max_photos": 3 if tier in ("HIGH", "MID") else 1,
                "sort_key": sort_key,
            }
        )

    candidates.sort(key=lambda x: x["sort_key"])
    return candidates[:limit]


async def crawl_missing_court_photos(
    conn: sqlite3.Connection,
    targets: List[dict],
    concurrency: int = 4,
) -> Tuple[int, int, int]:
    """대법원 상세 API(dma_result.csPicLst)에서 미수집 매물 감정평가서 사진을 배치 수집한다."""
    if not targets:
        return 0, 0, 0

    fetch_batch_js = """
    async (items) => {
        const fetchOne = async ({ case_number, csNo, cortOfcCd }) => {
            try {
                const resp = await fetch('/pgj/pgj15B/selectAuctnCsSrchRslt.on', {
                    method: 'POST',
                    headers: {
                        'Content-Type': 'application/json; charset=UTF-8',
                        'Accept': 'application/json, text/javascript, */*; q=0.01',
                        'X-Requested-With': 'XMLHttpRequest'
                    },
                    credentials: 'same-origin',
                    body: JSON.stringify({
                        dma_srchGdsDtlSrch: {
                            csNo,
                            cortOfcCd,
                            dspslGdsSeq: '1',
                            pgmId: 'PGJ151F01'
                        }
                    })
                });
                if (!resp.ok) return { case_number, csNo, respCsNo: '', error: 'HTTP ' + resp.status, pics: [] };
                const json = await resp.json();
                const dma = (json && json.data && json.data.dma_result) || {};
                const rawPics = Array.isArray(dma.csPicLst) ? dma.csPicLst : [];
                const respCsNo = String(
                    (dma.csBaseInfo && dma.csBaseInfo.csNo)
                    || (rawPics[0] && rawPics[0].csNo)
                    || ''
                ).trim();
                const pics = rawPics.slice(0, 5).map((p, i) => ({
                    seq: String(p.cortAuctnPicSeq || (i + 1)),
                    b64: (p.picFile || '').trim(),
                })).filter(p => p.b64.length > 100);
                return { case_number, csNo, respCsNo, error: null, pics };
            } catch (err) {
                return { case_number, csNo, respCsNo: '', error: String(err), pics: [] };
            }
        };
        return await Promise.all(items.map(fetchOne));
    }
    """

    success_items = 0
    empty_items = 0
    saved_photos = 0
    cur = conn.cursor()

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled", "--no-sandbox"],
        )
        context = await browser.new_context(
            user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
        )
        page = await context.new_page()

        print("🌐 대법원 경매정보(courtauction.go.kr) 세션 초기화 중...", flush=True)
        try:
            await page.goto("https://www.courtauction.go.kr", wait_until="domcontentloaded", timeout=45000)
            await asyncio.sleep(2.0)
        except Exception as e:
            print(f"⚠️ 초기 접속 지연(계속 진행): {e}", flush=True)

        total = len(targets)
        for start in range(0, total, concurrency):
            batch = targets[start : start + concurrency]
            payload = [
                {
                    "case_number": t["case_number"],
                    "csNo": to_api_cs_no(t["case_number"]),
                    "cortOfcCd": resolve_court_code(t["court_name"], t["location"]),
                }
                for t in batch
            ]
            target_by_cn = {t["case_number"]: t for t in batch}

            try:
                results = await page.evaluate(fetch_batch_js, payload)
            except Exception as e:
                print(f"⚠️ 배치 오류 ({start}~{start+len(batch)}): {e}", flush=True)
                await asyncio.sleep(1.5)
                continue

            for res in results:
                cn = res.get("case_number", "")
                t = target_by_cn.get(cn)
                if not t:
                    continue
                req_cs_no = (res.get("csNo") or "").strip()
                resp_cs_no = (res.get("respCsNo") or "").strip()
                if req_cs_no and resp_cs_no and resp_cs_no != req_cs_no:
                    print(f"⚠️ [P0-1 사진 불일치] {cn}(요청={req_cs_no}, 응답={resp_cs_no}) — 폐기 후 1회 재시도", flush=True)
                    retry_item = next((p_it for p_it in payload if p_it["case_number"] == cn), None)
                    retried = None
                    if retry_item:
                        try:
                            await asyncio.sleep(0.6)
                            r_list = await page.evaluate(fetch_batch_js, [retry_item])
                            retried = r_list[0] if r_list else None
                        except Exception:
                            retried = None
                    r2_cs = (retried or {}).get("respCsNo", "").strip() if retried else ""
                    if not retried or (req_cs_no and r2_cs and r2_cs != req_cs_no):
                        print(f"🚨 [P0-1 사진 재시도 불일치 폐기] {cn}(요청={req_cs_no}, 응답={r2_cs}) — curst_checked=0 유지", flush=True)
                        cur.execute("UPDATE auction_items SET curst_checked = 0 WHERE case_number = ?", (cn,))
                        empty_items += 1
                        continue
                    res = retried

                pics = res.get("pics") or []
                if not pics:
                    empty_items += 1
                    continue

                clean_cs = re.sub(r"[^0-9a-zA-Z가-힣]", "_", cn)
                max_p = t["max_photos"]
                saved_rel: List[str] = []

                for p_obj in pics[:max_p]:
                    try:
                        img_bytes = base64.b64decode(p_obj["b64"])
                    except Exception:
                        continue
                    webp_name = f"{clean_cs}_{p_obj['seq']}.webp"
                    webp_path = os.path.join(MOBILE_PHOTOS_DIR, webp_name)
                    if save_webp_from_bytes(img_bytes, webp_path):
                        saved_rel.append(f"/photos/{webp_name}")
                        saved_photos += 1

                if saved_rel:
                    cur.execute(
                        "UPDATE auction_items SET photo_url = ?, photos = ? WHERE case_number = ?",
                        (saved_rel[0], json.dumps(saved_rel, ensure_ascii=False), cn),
                    )
                    success_items += 1
                else:
                    empty_items += 1

            conn.commit()

            done = min(start + len(batch), total)
            if done % 40 == 0 or done == total:
                print(
                    f"  📸 진행 [{done}/{total}] 확보 {success_items}건 ({saved_photos}장) / 미등록 {empty_items}건",
                    flush=True,
                )
            await asyncio.sleep(0.35)

        await browser.close()

    return success_items, empty_items, saved_photos


def main():
    parser = argparse.ArgumentParser(description="법원 감정평가서 사진 404 복구 및 미수집 매물 우선 수집")
    parser.add_argument("--skip-rescue", action="store_true", help="로컬 404 WebP 변환 단계 스킵")
    parser.add_argument("--skip-crawl", action="store_true", help="대법원 신규 크롤링 단계 스킵")
    parser.add_argument("--crawl-limit", type=int, default=650, help="대법원 신규 사진 수집 최대 매물 수 (기본 650)")
    parser.add_argument("--concurrency", type=int, default=4, help="배치 동시 fetch 수 (기본 4)")
    args = parser.parse_args()

    conn = sqlite3.connect(DB_PATH)
    tier_map = load_feed_tier_map()

    if not args.skip_rescue:
        print("🔧 [1단계] 로컬 미반영(404) 법원 사진 → mobile/public/photos/*.webp 경량 복구 시작...", flush=True)
        rescued_items, written_files = rescue_local_404_photos(conn, tier_map)
        print(f"   ✅ 복구 완료: {rescued_items:,}건 매물 / 신규 WebP 생성 {written_files:,}장", flush=True)

    if not args.skip_crawl and args.crawl_limit > 0:
        targets = select_crawl_targets(conn, tier_map, args.crawl_limit)
        tier_counts: Dict[str, int] = {}
        for t in targets:
            tier_counts[t["tier"]] = tier_counts.get(t["tier"], 0) + 1
        print(
            f"🏛️ [2단계] 미수집 법원 사진 우선 크롤링 시작: 대상 {len(targets):,}건 (등급별: {tier_counts})",
            flush=True,
        )
        ok, empty, photos_cnt = asyncio.run(
            crawl_missing_court_photos(conn, targets, concurrency=args.concurrency)
        )
        print(
            f"   ✅ 크롤링 완료: 사진 확보 {ok:,}건 ({photos_cnt:,}장) / 법원 미등록·실패 {empty:,}건",
            flush=True,
        )

    conn.close()

    # 최종 mobile/public/photos 용량 리포트
    total_files = 0
    total_bytes = 0
    for fn in os.listdir(MOBILE_PHOTOS_DIR):
        fp = os.path.join(MOBILE_PHOTOS_DIR, fn)
        if os.path.isfile(fp):
            total_files += 1
            total_bytes += os.path.getsize(fp)
    print(
        f"📦 mobile/public/photos 최종 현황: {total_files:,}파일 / {total_bytes / (1024*1024):.1f} MB",
        flush=True,
    )


if __name__ == "__main__":
    main()
