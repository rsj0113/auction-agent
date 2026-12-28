"""
Villa Transactions & Market Data Module
국토교통부 실거래가 API(연립다세대·아파트·오피스텔)로 물건과 같은 건물의 최근 매매를 찾는다.

- 같은 지번(또는 건물명) · 전용면적 ±3㎡ · 최근 6개월 중개거래(취소 제외)만 시세로 쓴다.
- 해당 거래가 없거나 조회에 실패하면 None. 값을 추정해 만들지 않는다.
- API 응답은 (서비스, 지역코드, 년월) 단위로 logs/cache 에 저장한다. 목록 화면은 캐시만 읽는다.

캐시 채우기: python core/villa_transactions.py --db auction_db.sqlite
"""

import argparse
import json
import os
import sqlite3
import sys
import time
from datetime import date
from typing import Dict, Any, Optional

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from core.resale_tracker import (  # noqa: E402
    fetch_trades, load_key, lawd_for, norm_name, parse_address, region_codes, region_key, service_for,
)

DB_PATH = os.path.join(ROOT_DIR, "auction_db.sqlite")
CACHE_PATH = os.path.join(ROOT_DIR, "logs", "cache", "villa_trades.sqlite")
MONTHS = 6
AREA_TOLERANCE_M2 = 3.0
FRESH_SECONDS = 86400
_codes = {}


def is_villa(item: Dict[str, Any]) -> bool:
    """해당 물건이 빌라/다세대/연립 주택인지 판별"""
    usage = str(item.get("usage") or "")
    loc = str(item.get("location") or "")
    keywords = ["다세대", "빌라", "연립", "주택", "하이츠", "맨션", "빌리지", "하우스", "타운"]
    
    if any(k in usage for k in ["다세대", "빌라", "연립"]):
        return True
    if any(k in loc for k in ["다세대", "빌라", "연립", "빌리지", "하우스", "하이츠", "맨션"]):
        return True
    return False


def recent_months(today: date) -> list:
    y, m, out = today.year, today.month, []
    for _ in range(MONTHS):
        out.append(f"{y}{m:02d}")
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    return out


def cached_trades(service: str, code: str, ym: str, fetch: bool) -> Optional[list]:
    """캐시된 거래 목록. fetch=True 면 하루 지난 캐시를 새로 받는다. 없으면 None."""
    os.makedirs(os.path.dirname(CACHE_PATH), exist_ok=True)
    conn = sqlite3.connect(CACHE_PATH, timeout=10)
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS trades (k TEXT PRIMARY KEY, fetched_at REAL, payload TEXT)")
        k = f"{service}:{code}:{ym}"
        row = conn.execute("SELECT fetched_at, payload FROM trades WHERE k = ?", (k,)).fetchone()
        if row and (not fetch or time.time() - row[0] < FRESH_SECONDS):
            return [{**t, "date": date.fromisoformat(t["date"])} for t in json.loads(row[1])]
        if not fetch or not load_key():
            return None
        trades = fetch_trades(load_key(), service, code, ym)
        conn.execute("INSERT OR REPLACE INTO trades VALUES (?, ?, ?)",
                     (k, time.time(), json.dumps(trades, default=str, ensure_ascii=False)))
        conn.commit()
        return trades
    finally:
        conn.close()


def lawd_codes(item: Dict[str, Any]) -> tuple:
    """보정표 → 시·구 다수 코드 → 물건 자체 코드 순. 물건별 코드는 옛 코드가 섞여 있다."""
    key = region_key(str(item.get("location") or ""))
    if not key:
        return ()
    if not _codes and os.path.exists(DB_PATH):
        conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
        _codes.update(region_codes(conn))
        conn.close()
    own = str(item.get("legal_div_no") or "")
    return lawd_for(key, _codes) or ((own[:5],) if len(own) >= 5 else ())


def get_villa_trade_info(item: Dict[str, Any], fetch: bool = False) -> Optional[Dict[str, Any]]:
    """
    같은 건물의 최근 실거래 기반 시세 정보. 근거 거래가 없으면 None.
    """
    if not is_villa(item):
        return None
    service = service_for(str(item.get("usage") or ""))
    area = float(item.get("area_m2") or 0) or float(item.get("area_pyeong") or 0) * 3.3058
    loc = str(item.get("location") or "")
    addr = parse_address(loc, str(item.get("addr_emd") or ""))
    if not service or area <= 0 or not addr["dong"] or not (addr["jibun"] or addr["names"]):
        return None

    try:
        codes = lawd_codes(item)
        batches = [cached_trades(service, c, ym, fetch) for c in codes for ym in recent_months(date.today())]
    except Exception as e:  # 조회 실패가 호출부의 다른 정보까지 막지 않게 한다. URL(키)은 출력하지 않는다
        print(f"[villa_transactions] 실거래 조회 실패: {type(e).__name__}", file=sys.stderr)
        return None
    if not batches or any(b is None for b in batches):
        return None

    dong = addr["dong"].split()[-1]
    comparable = sorted(
        (t for b in batches for t in b
         if t["dong"] == dong and not t["cancelled"] and t["dealing"] == "중개거래"
         and abs(t["area_m2"] - area) <= AREA_TOLERANCE_M2),
        key=lambda t: t["date"], reverse=True,
    )

    def same_building(t):
        return bool(addr["jibun"] and t["jibun"] == addr["jibun"]) or norm_name(t["name"]) in addr["names"]

    subject = [t for t in comparable if same_building(t)]
    if not subject:
        return None
    others = [t for t in comparable if not same_building(t)]
    recent = subject[0]
    recent_price = recent["price"]

    appraisal = int(item.get("appraisal") or 0)
    min_bid = int(item.get("min_bid") or 0)
    winning_bid = int(item.get("winning_bid") or 0)

    def as_row(t, is_subject):
        return {"building_name": t["name"], "trade_date": t["date"].strftime("%Y.%m"), "floor": t["floor"],
                "area_pyeong": round(t["area_m2"] / 3.3058, 1), "area_m2": t["area_m2"],
                "price": t["price"], "is_subject": is_subject}

    nearby_trades = [as_row(t, True) for t in subject[:4]]
    nearby_trades += [as_row(t, False) for t in others[: 4 - len(nearby_trades)]]
    # 4. 가격 비교 및 안전마진 계산 (인수금액 = 최저가 + 선순위 보증금 반영)
    from core.market_matcher import extract_assumed_deposit_info
    senior_deposit, is_unknown_risk, senior_risk_reason = extract_assumed_deposit_info(item)

    base_bid = min_bid if min_bid > 0 else (winning_bid if winning_bid > 0 else appraisal)
    total_cost = base_bid + senior_deposit

    if is_unknown_risk:
        # 보증금 미상의 대항력 있는 선순위 임차인이 있는 경우, 가짜 마진 생성 차단
        price_gap_vs_min = 0
        discount_pct_vs_min = None
    else:
        price_gap_vs_min = recent_price - total_cost
        discount_pct_vs_min = round((price_gap_vs_min / recent_price) * 100, 1) if recent_price > 0 else 0.0

    # 낙찰가 대비 차이
    has_win = winning_bid > 0 and not is_unknown_risk
    price_gap_vs_win = (recent_price - (winning_bid + senior_deposit)) if has_win else 0
    discount_pct_vs_win = round((price_gap_vs_win / recent_price) * 100, 1) if has_win else None

    # 예상 전세가 및 갭투자 필요 현금 (빌라 전세가율 평균 72%)
    est_jeonse_price = int(recent_price * 0.72)
    gap_investment_cash = max(0, total_cost - est_jeonse_price)

    return {
        "is_villa": True,
        "region_matched": f"{region_key(loc)} {dong} 같은 건물 실거래",
        "recent_price": recent_price,
        "recent_date": recent["date"].strftime("%Y.%m"),
        "recent_floor": recent["floor"],
        "recent_area_pyeong": round(recent["area_m2"] / 3.3058, 1),
        "recent_area_m2": recent["area_m2"],
        "building_name": recent["name"],
        "price_gap_vs_min": price_gap_vs_min,
        "discount_pct_vs_min": discount_pct_vs_min,
        "price_gap_vs_win": price_gap_vs_win,
        "senior_deposit_assumed": senior_deposit,
        "total_cost": total_cost,
        "is_senior_risk": is_unknown_risk or (senior_deposit > 0),
        "is_unknown_senior_risk": is_unknown_risk,
        "senior_risk_reason": senior_risk_reason,
        "discount_pct_vs_win": discount_pct_vs_win,
        "est_jeonse_price": est_jeonse_price,
        "gap_investment_cash": gap_investment_cash,
        "nearby_trades": nearby_trades,
        "rtms_url": f"https://rt.molit.go.kr/pt/xls/xls.do?mobileAt="
    }


def main() -> int:
    """진행 물건의 빌라 조회에 필요한 (서비스, 지역) 거래를 캐시에 채운다."""
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DB_PATH)
    args = ap.parse_args()
    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute("SELECT * FROM auction_items")]
    _codes.update(region_codes(conn))
    conn.close()

    targets = {}
    for r in rows:
        service = service_for(r.get("usage")) if is_villa(r) else None
        if service:
            for code in lawd_codes(r):
                targets[(service, code)] = region_key(r["location"])
    empty, failed = [], 0
    for (service, code), region in sorted(targets.items()):
        total = 0
        for ym in recent_months(date.today()):
            try:
                total += len(cached_trades(service, code, ym, True) or [])
            except Exception as e:
                failed += 1
                print(f"실패 {service} {region} {ym}: {type(e).__name__}")
        if not total:
            empty.append(f"{service} {region}({code})")
    print(f"대상 (서비스, 지역) {len(targets)}개 · 실패 {failed}건")
    if empty:
        print("거래 0건 (지역코드 확인 필요):", ", ".join(empty))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
