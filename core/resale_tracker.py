#!/usr/bin/env python3
"""
낙찰 후 매도 추적 PoC.

auction_results(법원 낙찰 · 온비드 매각)에서 낙찰일 +45일 이후에 신고된
동일 단지 · 전용면적 ±1㎡ · 같은 층의 '중개거래' 실거래를 국토부 API로 찾아
'낙찰 후 매도 추정' 수익률 TOP N 을 별도 JSON/SQLite 로 저장한다.

실거래 자료에는 호수가 없어 같은 호실인지는 확정할 수 없다. 결과는 모두 '추정'이다.
auction_db.sqlite 는 읽기 전용으로만 연다.

    python core/resale_tracker.py --days 365 --top 10
"""

import argparse
import json
import os
import re
import sqlite3
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import date, timedelta

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MIN_HOLD_DAYS = 45
AREA_TOLERANCE_M2 = 1.0
SERVICES = {
    "apt": "RTMSDataSvcAptTradeDev",
    "rh": "RTMSDataSvcRHTrade2",
    "offi": "RTMSDataSvcOffiTrade",
}
SIDO = {"서울특별시": "서울", "서울": "서울", "경기도": "경기", "경기": "경기", "인천광역시": "인천", "인천": "인천"}

# 법원 자료의 법정동코드로는 국토부 API 가 0건을 주는 지역 (2026-12-27 응답으로 확인)
MOLIT_CODES = {
    "서울 광진구": ("11215",), "서울 강북구": ("11305",), "서울 금천구": ("11545",),
    "인천 부평구": ("28237",), "인천 서구": ("28275", "28290"),
    "경기 고양시 덕양구": ("41281",), "경기 이천시": ("41500",),
    "경기 화성시": ("41591", "41593", "41595", "41597"),
    "인천 계양구": ("28245",), "인천 연수구": ("28185",), "인천 남구": ("28177",),
    "인천 동구": ("28125",), "인천 중구": ("28125", "28155"),
    "경기 부천시": ("41192", "41194", "41196"), "경기 부천시 원미구": ("41192",),
    "경기 부천시 소사구": ("41194",), "경기 부천시 오정구": ("41196",),
    "경기 파주시": ("41480",), "경기 평택군": ("41220",),
}

# 2년 이상 보유 시 기본세율 (과세표준 상한, 세율, 누진공제)
BASIC_BRACKETS = [
    (14_000_000, 0.06, 0), (50_000_000, 0.15, 1_260_000), (88_000_000, 0.24, 5_760_000),
    (150_000_000, 0.35, 15_440_000), (300_000_000, 0.38, 19_940_000), (500_000_000, 0.40, 25_940_000),
    (1_000_000_000, 0.42, 35_940_000), (float("inf"), 0.45, 65_940_000),
]
BASIC_DEDUCTION = 2_500_000

TAX_ASSUMPTIONS = [
    "개인 취득, 취득 후 1주택 (다주택·법인 중과, 1세대1주택 비과세, 생애최초 감면 미적용)",
    "취득일 = 낙찰일+45일(잔금 납부 추정), 양도일 = 실거래 계약일. 이 사이를 보유 기간으로 계산",
    "취득세: 6억 이하 1%, 6~9억 (취득가×2/3억−3)%, 9억 초과 3% + 지방교육세(취득세율의 10%) + 85㎡ 초과 농특세 0.2%",
    "오피스텔: 취득세 합계 4.6%, 양도세는 주거용 사용으로 보고 주택 세율 적용",
    "양도세: 보유 1년 미만 70%, 2년 미만 60%, 2년 이상 기본세율 6~45%. 지방소득세는 양도세의 10%",
    "필요경비는 취득세만 공제, 기본공제 250만원은 물건마다 적용, 장기보유특별공제 미적용",
    "중개수수료·법무비·명도비·수리비·대출이자·인수보증금은 미반영",
]


def acquisition_tax(price: int, area_m2: float, service: str) -> tuple:
    """(세액, 적용 합계세율)"""
    if service == "offi":
        rate = 0.046
    else:
        if price <= 600_000_000:
            base = 0.01
        elif price <= 900_000_000:
            base = (price * 2 / 300_000_000 - 3) / 100
        else:
            base = 0.03
        rate = base * 1.1 + (0.002 if area_m2 > 85 else 0.0)
    return int(price * rate), round(rate, 5)


def transfer_tax(gain: int, holding_days: int) -> tuple:
    """(지방소득세 포함 세액, 적용 세율 설명). gain 은 필요경비를 뺀 양도차익."""
    base = max(0, gain - BASIC_DEDUCTION)
    if holding_days < 365:
        tax, label = base * 0.70, "1년 미만 70%"
    elif holding_days < 730:
        tax, label = base * 0.60, "1~2년 60%"
    else:
        rate, deduct = next((r, d) for limit, r, d in BASIC_BRACKETS if base <= limit)
        tax, label = base * rate - deduct, f"2년 이상 기본세율 {int(rate * 100)}%"
    return int(round(max(0, tax) * 1.1)), f"{label} (+지방소득세)"


class ApiDenied(Exception):
    pass


def service_for(usage: str):
    u = usage or ""
    if "오피스텔" in u:
        return "offi"
    if "아파트" in u or "도시형생활주택" in u:
        return "apt"
    if any(k in u for k in ("다세대", "연립", "빌라")):
        return "rh"
    return None


def region_key(location: str) -> str:
    t = (location or "").split()
    if len(t) < 2 or t[0] not in SIDO:
        return ""
    parts = [SIDO[t[0]], t[1]]
    if len(t) > 2 and t[1].endswith("시") and t[2].endswith("구"):
        parts.append(t[2])
    return " ".join(parts)


def region_codes(conn) -> dict:
    """auction_items 에서 시·구별 법정동코드 앞 5자리 득표."""
    codes = {}
    for loc, code in conn.execute("SELECT location, legal_div_no FROM auction_items WHERE length(legal_div_no) >= 5"):
        key = region_key(loc)
        if key:
            codes.setdefault(key, Counter())[code[:5]] += 1
    return codes


def lawd_for(key: str, codes: dict) -> tuple:
    return MOLIT_CODES.get(key) or tuple(c for c, _ in codes.get(key, Counter()).most_common(1))


def parse_floor(location: str):
    """'3층303호' → 3, '지하1층' / '비01호' → 음수. 층을 알 수 없으면 None."""
    loc = location or ""
    m = re.search(r"(?:지하|지층|비)\s*(\d+)?\s*층", loc)
    if m:
        return -int(m.group(1) or 1)
    found = re.findall(r"(?<!\d)(?:제)?(\d{1,2})\s*층", loc)
    return int(found[-1]) if found else None


def norm_name(name: str) -> str:
    return re.sub(r"[\s\-·().,]|아파트|오피스텔", "", name or "")


def parse_address(location: str, addr_emd: str = "") -> dict:
    """법정동, 지번, 단지명 후보를 뽑는다."""
    loc = re.sub(r"\s*외\s*\d+\s*필지", "", location or "")
    paren = re.search(r"\(([^()]*?[동읍면리가])\s*(?:,\s*([^()]+))?\)", loc)
    dong = (addr_emd or "").strip() or (paren.group(1) if paren else "")
    names = [paren.group(2)] if paren and paren.group(2) else []
    jibun = ""
    m = re.search(r"([가-힣0-9]+(?:동|읍|면|리|가))\s+(\d+(?:-\d+)?)(?![\d동호층])\s*(.*)", loc)
    if m:
        dong = m.group(1)  # 지번 바로 앞의 동·리. addr_emd 는 읍·면·구일 수 있다
        jibun = m.group(2)
        name = re.split(r"\s+(?:제?\d+동|제?\d+층|제?[가-힣A-Za-z]?\d+호)", " " + m.group(3))[0]
        names.append(name)
    return {"dong": dong, "jibun": jibun, "names": {norm_name(n) for n in names if len(norm_name(n)) >= 2}}


def load_candidates(db_path: str, today: date, days: int, funnel: Counter) -> list:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT source, case_number, location, usage, area_m2, winning_bid, appraisal, result_date, "
        "court_name, addr_emd, disposal_method, tenant_deposit FROM auction_results WHERE result_date >= ?",
        ((today - timedelta(days=days)).isoformat(),),
    ).fetchall()
    codes = region_codes(conn)
    conn.close()

    out = []
    for r in rows:
        funnel["1_기간내_낙찰"] += 1
        if (r["disposal_method"] or "매각") != "매각":
            continue
        funnel["2_매각(임대제외)"] += 1
        sold = date.fromisoformat(r["result_date"][:10])
        if sold + timedelta(days=MIN_HOLD_DAYS) > today:
            continue
        funnel["3_낙찰후45일_경과"] += 1
        svc = service_for(r["usage"])
        if not svc or "지분" in (r["location"] or "") or not (r["winning_bid"] or 0) > 0:
            continue
        funnel["4_주거용(지분제외)"] += 1
        floor, area = parse_floor(r["location"]), float(r["area_m2"] or 0)
        if floor is None or area <= 0:
            continue
        funnel["5_층·면적_확인"] += 1
        addr = parse_address(r["location"], r["addr_emd"])
        key = region_key(r["location"])
        lawd = lawd_for(key, codes)
        if not addr["dong"] or not (addr["jibun"] or addr["names"]) or not lawd:
            continue
        funnel["6_단지·법정동코드_확인"] += 1
        out.append({**dict(r), **addr, "floor": floor, "area_m2": area, "service": svc,
                    "lawd_cds": lawd, "sold": sold})
    return out


def parse_trades(xml_text: str) -> list:
    root = ET.fromstring(xml_text)
    code = (root.findtext(".//resultCode") or "").strip()
    if code not in ("00", "000"):
        raise ApiDenied(f"resultCode={code} {root.findtext('.//resultMsg') or ''}")
    trades = []
    for item in root.iter("item"):
        v = {c.tag: (c.text or "").strip() for c in item}
        try:
            trades.append({
                "date": date(int(v["dealYear"]), int(v["dealMonth"]), int(v["dealDay"])),
                "price": int(v["dealAmount"].replace(",", "")) * 10_000,
                "area_m2": float(v["excluUseAr"]),
                "floor": int(v["floor"]),
                "dong": v.get("umdNm", "").split()[-1] if v.get("umdNm") else "",
                "jibun": v.get("jibun", ""),
                "name": v.get("aptNm") or v.get("offiNm") or v.get("mhouseNm") or "",
                "dealing": v.get("dealingGbn", ""),
                "cancelled": v.get("cdealType", "") == "O",
            })
        except (KeyError, ValueError):
            continue
    return trades


def fetch_trades(key: str, service: str, lawd_cd: str, ym: str) -> list:
    name = SERVICES[service]
    trades, page = [], 1
    while True:
        query = urllib.parse.urlencode({"LAWD_CD": lawd_cd, "DEAL_YMD": ym, "pageNo": page, "numOfRows": 1000})
        enc_key = key if "%" in key else urllib.parse.quote(key, safe="")
        url = f"https://apis.data.go.kr/1613000/{name}/get{name}?serviceKey={enc_key}&{query}"
        try:
            text = urllib.request.urlopen(url, timeout=30).read().decode("utf-8")
        except urllib.error.HTTPError as e:
            # URL(키 포함)은 절대 출력하지 않는다
            raise ApiDenied(f"{name} HTTP {e.code}") from None
        batch = parse_trades(text)
        trades += batch
        if page * 1000 >= int(ET.fromstring(text).findtext(".//totalCount") or 0):
            return trades
        page += 1


def match(item: dict, trades: list):
    """조건을 모두 만족하는 첫(가장 이른) 실거래. 없으면 None."""
    earliest = item["sold"] + timedelta(days=MIN_HOLD_DAYS)
    hits = [
        t for t in trades
        if t["date"] >= earliest
        and not t["cancelled"]
        and t["dealing"] == "중개거래"
        and t["floor"] == item["floor"]
        and abs(t["area_m2"] - item["area_m2"]) <= AREA_TOLERANCE_M2
        and t["dong"] == item["dong"].split()[-1]
        and ((item["jibun"] and t["jibun"] == item["jibun"]) or norm_name(t["name"]) in item["names"])
    ]
    return min(hits, key=lambda t: t["date"]) if hits else None


def months_between(start: date, end: date):
    y, m = start.year, start.month
    while (y, m) <= (end.year, end.month):
        yield f"{y}{m:02d}"
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)


def assign_trades(pairs: list) -> list:
    """[(물건, 거래목록)] → 결과. 실거래 1건은 한 물건에만 배정한다.

    호수가 없어 어느 물건인지 알 수 없으므로, 낙찰가가 가장 높은(수익률이 보수적인) 물건에
    배정하고 같은 거래를 두고 겹친 물건 수를 남긴다.
    """
    claimed, results = {}, []
    for item, trades in sorted(pairs, key=lambda p: -p[0]["winning_bid"]):
        hit = match(item, [t for t in trades if id(t) not in claimed])
        if hit:
            claimed[id(hit)] = to_result(item, hit)
            results.append(claimed[id(hit)])
            continue
        shared = match(item, trades)
        if shared:
            claimed[id(shared)]["same_trade_candidates"] += 1
    return results


def to_result(item: dict, trade: dict) -> dict:
    gain = trade["price"] - item["winning_bid"]
    holding_days = (trade["date"] - item["sold"]).days - MIN_HOLD_DAYS
    acq, acq_rate = acquisition_tax(item["winning_bid"], item["area_m2"], item["service"])
    cgt, cgt_label = transfer_tax(gain - acq, holding_days)
    net = gain - acq - cgt
    return {
        "label": "낙찰 후 매도 추정",
        "same_trade_candidates": 1,
        "source": item["source"], "case_number": item["case_number"], "court_name": item["court_name"],
        "location": item["location"], "usage": item["usage"],
        "area_m2": item["area_m2"], "floor": item["floor"],
        "winning_bid": item["winning_bid"], "result_date": item["result_date"],
        "resale_price": trade["price"], "resale_date": trade["date"].isoformat(),
        "complex_name": trade["name"],
        "gross_gain": gain,
        "gross_return_pct": round(gain / item["winning_bid"] * 100, 1),
        "holding_days": holding_days,
        "acquisition_tax": acq,
        "acquisition_tax_rate_pct": round(acq_rate * 100, 2),
        "transfer_tax": cgt,
        "transfer_tax_rate": cgt_label,
        "net_gain": net,
        "net_return_pct": round(net / (item["winning_bid"] + acq) * 100, 1),
        "tenant_deposit": item["tenant_deposit"] or 0,  # 인수 여부 미반영 — 확인 필요
    }


def save(results: list, meta: dict, out_dir: str) -> None:
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "resale_top.json"), "w", encoding="utf-8") as f:
        json.dump({**meta, "items": results}, f, ensure_ascii=False, indent=2)
    conn = sqlite3.connect(os.path.join(out_dir, "resale.sqlite"))
    conn.execute("CREATE TABLE IF NOT EXISTS resale_estimates (run_date TEXT, rank INTEGER, case_number TEXT, "
                 "court_name TEXT, net_return_pct REAL, payload TEXT)")
    conn.execute("DELETE FROM resale_estimates WHERE run_date = ?", (meta["run_date"],))
    conn.executemany(
        "INSERT INTO resale_estimates VALUES (?, ?, ?, ?, ?, ?)",
        [(meta["run_date"], i, r["case_number"], r["court_name"], r["net_return_pct"],
          json.dumps(r, ensure_ascii=False)) for i, r in enumerate(results, 1)],
    )
    conn.commit()
    conn.close()


def load_key() -> str:
    names = ("DATA_GO_KR_API_KEY", "DATA_GO_KR_KEY")
    for n in names:
        if os.environ.get(n):
            return os.environ[n]
    env = os.path.join(ROOT_DIR, ".env")
    if os.path.exists(env):
        with open(env, encoding="utf-8") as f:
            for line in f:
                k, _, v = line.strip().partition("=")
                if k in names and v:
                    return v.strip("\"'")
    return ""


ALTERNATIVES = """대안:
  1) data.go.kr 에서 '국토교통부 아파트 매매 실거래가 상세 / 연립다세대 매매 / 오피스텔 매매' 3종을 활용신청 (같은 키 사용)
  2) rt.molit.go.kr 조건별 자료제공에서 CSV 내려받기 (키 불필요, CSV 입력 기능은 추가 구현 필요)"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(ROOT_DIR, "auction_db.sqlite"))
    ap.add_argument("--days", type=int, default=365)
    ap.add_argument("--top", type=int, default=10)
    ap.add_argument("--out", default=os.path.join(ROOT_DIR, "logs", "resale"))
    args = ap.parse_args()

    today, funnel = date.today(), Counter()
    items = load_candidates(args.db, today, args.days, funnel)
    print("후보 필터:", " → ".join(f"{k} {funnel[k]}" for k in sorted(funnel)))

    key = load_key()
    if not key:
        print(f"DATA_GO_KR_API_KEY 가 없습니다.\n{ALTERNATIVES}")
        return 2

    cache, pairs = {}, []
    try:
        for item in items:
            trades = []
            for ym in months_between(item["sold"] + timedelta(days=MIN_HOLD_DAYS), today):
                for code in item["lawd_cds"]:
                    k = (item["service"], code, ym)
                    if k not in cache:
                        cache[k] = fetch_trades(key, *k)
                    trades += cache[k]
            pairs.append((item, trades))
    except (ApiDenied, urllib.error.URLError, TimeoutError) as e:
        print(f"국토부 실거래 API 조회 실패: {e}\n{ALTERNATIVES}")
        return 2  # 불완전한 결과는 저장하지 않는다

    results = assign_trades(pairs)
    results.sort(key=lambda r: r["net_return_pct"], reverse=True)
    top = results[: args.top]
    save(top, {"run_date": today.isoformat(), "matched_total": len(results), "funnel": dict(funnel),
               "ranked_by": "net_return_pct", "note": "호수 미확인 추정치.",
               "tax_assumptions": TAX_ASSUMPTIONS}, args.out)
    print("세금 가정:", *TAX_ASSUMPTIONS, sep="\n  - ")
    print(f"매칭 {len(results)}건 → 상위 {len(top)}건 저장: {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
