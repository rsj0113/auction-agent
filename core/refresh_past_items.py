#!/usr/bin/env python3
"""
기일이 지난 법원경매 행을 '그 행의 법원' 상세 API로 다시 확인한다.

목록 API에서 빠진 사건은 전수 스캔으로 갱신되지 않아, 기일·감정가·최저가가 옛 값(또는 다른 법원
사건의 값)으로 남는다. 감정가/최저가/기일/유찰을 원문으로 고치고, 매각이 확인되면 status_flag='SOLD'.
원문이 비어 있으면 추측하지 않고 그대로 둔다. 한 번에 --limit 건만, 오래 확인 안 한 순서로 처리.
"""

import argparse
import asyncio
import json
import os
import sqlite3
import sys
from datetime import datetime

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from auto_crawling import parse_court_bid_history
from core.fast_metro_scanner import COURT_SEARCH_URL, METRO_COURTS, _distance_km, _fetch_page, _sgg_token
from core.geocoder import EMD_COORDS, geocode_address

DB_PATH = os.path.join(ROOT_DIR, "auction_db.sqlite")
KIND_CODES = {"타경": "0130", "타특": "0140", "타기": "0150"}

DETAIL_JS = """async ([csNo, cortOfcCd]) => {
    const r = await fetch('/pgj/pgj15B/selectAuctnCsSrchRslt.on', {
        method: 'POST',
        headers: {'Content-Type': 'application/json; charset=UTF-8', 'Accept': 'application/json',
                  'sc-pgmid': 'PGJ151F01', 'sc-userid': 'SYSTEM'},
        credentials: 'same-origin',
        body: JSON.stringify({dma_srchGdsDtlSrch: {csNo, cortOfcCd, dspslGdsSeq: '1', pgmId: 'PGJ151F01'}})
    });
    if (!r.ok) return {error: r.status};
    return await r.json();
}"""


def api_case_no(case_number: str) -> str:
    year, _, rest = case_number.partition("타")
    kind = "타" + rest[:1]
    return f"{year}{KIND_CODES.get(kind, '0130')}{rest[1:].zfill(6)}"


def read_detail(dma: dict, today: str):
    """상세 응답 → 갱신값. 원문이 비어 있으면 None."""
    gds = dma.get("dspslGdsDxdyInfo") or {}
    appraisal = int(gds.get("aeeEvlAmt") or 0)
    if appraisal <= 0:
        return None
    # auctnDxdyKndCd '01' = 매각기일. 결과코드 '001' = 매각, 없으면 예정
    sales = sorted(
        (x for x in dma.get("gdsDspslDxdyLst") or [] if x.get("auctnDxdyKndCd") == "01" and x.get("dxdyYmd")),
        key=lambda x: x["dxdyYmd"],
    )
    upcoming = [x for x in sales if not x.get("auctnDxdyRsltCd") and x["dxdyYmd"] >= today]
    done = [x for x in sales if x.get("auctnDxdyRsltCd")]
    out = {"appraisal": appraisal, "failed_count": int(gds.get("flbdNcnt") or 0),
           "sold": False, "min_bid": 0, "auction_date": ""}
    if upcoming:
        out["min_bid"] = int(upcoming[0].get("tsLwsDspslPrc") or 0)
        out["auction_date"] = upcoming[0]["dxdyYmd"]
    elif done and done[-1]["auctnDxdyRsltCd"] == "001":
        # 뒤에 새 매각기일이 잡히면(대금미납 재매각) 위의 upcoming 에 걸리므로 여기 오지 않는다
        out["sold"] = True
    return out


def apply_update(conn: sqlite3.Connection, case_number: str, info: dict, history: str) -> None:
    conn.execute(
        """UPDATE auction_items SET appraisal = ?, failed_count = ?,
               min_bid = CASE WHEN ? > 0 THEN ? ELSE min_bid END,
               prev_min_bid = CASE WHEN ? > 0 THEN ? ELSE prev_min_bid END,
               auction_date = CASE WHEN ? != '' THEN ? ELSE auction_date END,
               bid_history_json = CASE WHEN ? != '[]' THEN ? ELSE bid_history_json END,
               status_flag = CASE WHEN ? THEN 'SOLD' ELSE 'UPDATED' END,
               last_updated = datetime('now', 'localtime')
           WHERE case_number = ?""",
        (info["appraisal"], info["failed_count"], info["min_bid"], info["min_bid"],
         info["min_bid"], info["min_bid"], info["auction_date"], info["auction_date"],
         history, history, info["sold"], case_number),
    )


def repair_coords(conn: sqlite3.Connection) -> int:
    """'시 + 동' 좌표를 새로 등록한 지역 중 3km 넘게 어긋난 추정 좌표를 바로잡는다 (목록에서 빠진 행 포함)."""
    fixed = 0
    for key in (k for k in EMD_COORDS if " " in k):
        rows = conn.execute("SELECT case_number, location, lat, lng FROM auction_items WHERE location LIKE ?",
                            (f"%{key}%",)).fetchall()
        for case_number, location, lat, lng in rows:
            new_lat, new_lng = geocode_address(location)
            if not lat or not lng or _distance_km(lat, lng, new_lat, new_lng) > 3.0:
                conn.execute("UPDATE auction_items SET lat = ?, lng = ? WHERE case_number = ?",
                             (new_lat, new_lng, case_number))
                fixed += 1
    conn.commit()
    return fixed


async def refresh(db_path: str, limit: int) -> None:
    from playwright.async_api import async_playwright

    today = datetime.now().strftime("%Y%m%d")
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("ALTER TABLE auction_items ADD COLUMN refreshed_at TEXT")
    except sqlite3.OperationalError:
        pass
    print(f"좌표 보정 {repair_coords(conn)}건")
    rows = conn.execute(
        "SELECT case_number, court_name, location FROM auction_items "
        "WHERE auction_date != '' AND auction_date < ? AND COALESCE(status_flag, '') != 'SOLD' "
        "ORDER BY COALESCE(refreshed_at, ''), auction_date DESC", (today,),
    ).fetchall()
    targets = [r for r in rows if r[1] in METRO_COURTS][:limit]
    print(f"지난 기일 {len(rows)}건 중 {len(targets)}건 원문 재확인")

    stats = {"갱신": 0, "매각": 0, "원문없음": 0, "주소불일치": 0, "오류": 0}
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        page = await (await browser.new_context(locale="ko-KR")).new_page()
        await page.goto(COURT_SEARCH_URL, wait_until="domcontentloaded", timeout=30000)
        await asyncio.sleep(2.5)
        errors_in_row = 0
        for case_number, court, location in targets:
            res = await _fetch_page(page, DETAIL_JS, [api_case_no(case_number), METRO_COURTS[court]])
            if not res or res.get("error"):
                stats["오류"] += 1
                errors_in_row += 1
                if errors_in_row >= 3:
                    print("  ⚠️ 연속 오류 — 중단")
                    break
                continue
            errors_in_row = 0
            conn.execute("UPDATE auction_items SET refreshed_at = ? WHERE case_number = ?", (today, case_number))
            dma = (res.get("data") or {}).get("dma_result") or {}
            info = read_detail(dma, today)
            if info is None:
                stats["원문없음"] += 1
            else:
                address = str((dma.get("gdsDspslObjctLst") or [{}])[0].get("userPrintSt") or "")
                if _sgg_token(address) != _sgg_token(location):
                    stats["주소불일치"] += 1
                else:
                    history = json.dumps(parse_court_bid_history(dma.get("gdsDspslDxdyLst") or []), ensure_ascii=False)
                    apply_update(conn, case_number, info, history)
                    stats["매각" if info["sold"] else "갱신"] += 1
            conn.commit()
            await asyncio.sleep(1.0)
        await browser.close()
    conn.commit()
    conn.close()
    print("재확인 결과:", stats)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default=DB_PATH)
    parser.add_argument("--limit", type=int, default=150)
    args = parser.parse_args()
    asyncio.run(refresh(args.db, args.limit))
