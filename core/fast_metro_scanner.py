#!/usr/bin/env python3
"""
core/fast_metro_scanner.py

대법원 경매 공식 JSON API(`searchControllerMain.on`)를 단일 브라우저 세션으로 고속 순회하여
수도권 16개 법원(또는 전국 법원)의 진행 중 전체 부동산 매물(5,000~7,000건+)을
2~3분 내에 SQLite(`auction_db.sqlite`)에 안전 적재하는 2단 수집 엔진 (1단: 전수 스캔).

특징:
- 기존 상세/사진/임차인/AI 리포트가 이미 확보된 사건은 `COALESCE`로 100% 보존하고,
  가격(min_bid)·유찰횟수(failed_count)·기일(auction_date)만 최신화.
- 신규 사건은 목록 API의 주소·감정가·최저가·유찰횟수·기일·면적·용도·좌표를 추출하고,
  좌표 누락/정수화 시 `core/geocoder.py`로 즉시 보정.
- `--scope metro`(기본: 수도권 16개 법원) / `--scope nationwide`(전국 법원 동적 조회) 지원.
"""

import argparse
import asyncio
import json
import os
import re
import sqlite3
import sys
from datetime import datetime
from typing import Dict, List, Optional, Tuple

from playwright.async_api import async_playwright

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from core.case_identity import is_other_court
from core.geocoder import court_row_coords, geocode_address
from core.special_rights import extract_special_rights

DB_PATH = os.path.join(ROOT_DIR, "auction_db.sqlite")
COURT_SEARCH_URL = "https://www.courtauction.go.kr/pgj/index.on?w2xPath=/pgj/ui/pgj100/PGJ151F00.xml"

METRO_COURTS: Dict[str, str] = {
    # 서울 5개
    "서울중앙지방법원": "B000210",
    "서울동부지방법원": "B000211",
    "서울남부지방법원": "B000212",
    "서울북부지방법원": "B000213",
    "서울서부지방법원": "B000215",
    # 경기 9개
    "수원지방법원": "B000250",
    "성남지원": "B000251",
    "여주지원": "B000252",
    "평택지원": "B000253",
    "안산지원": "B250826",
    "안양지원": "B000254",
    "의정부지방법원": "B000214",
    "고양지원": "B214807",
    "남양주지원": "B214804",
    # 인천 2개
    "인천지방법원": "B000240",
    "부천지원": "B000241",
}


def _extract_floor(loc: str) -> int:
    if not loc:
        return 0
    m_under = re.search(r"(?:제?지하|제지|(?<![가-힣A-Za-z])지|(?<![A-Za-z])[bB])\s*([1-9])\s*(?:층|,|~)", loc)
    if m_under:
        return -int(m_under.group(1))
    m_ground = re.search(r"(?<!지하)(?:제)?\s*([1-9][0-9]?)\s*층", loc)
    if m_ground:
        return int(m_ground.group(1))
    return 0


def _extract_area_m2(r_obj: dict, loc: str) -> float:
    # 대법원 목록 API에서 전용/건물/토지 면적 숫자 추출
    for k in ("objctArDts", "pjbBuldList", "buldList", "dspslGdsRmk", "printSt", "convAddr"):
        val = str(r_obj.get(k) or "")
        if not val:
            continue
        # 건물/전용 면적 우선
        m_ex = re.search(r"(?:전용|건물)[^0-9]{0,10}(\d+(?:\.\d+)?)\s*(?:㎡|m2|제곱미터)", val)
        if m_ex:
            v = float(m_ex.group(1))
            if 5.0 <= v <= 10000.0:
                return v
        m_any = re.search(r"(\d+(?:\.\d+)?)\s*(?:㎡|m2|제곱미터)", val)
        if m_any:
            v = float(m_any.group(1))
            if 5.0 <= v <= 10000.0:
                return v
    if loc:
        m_loc = re.search(r"(\d+(?:\.\d+)?)\s*(?:㎡|m2)", loc)
        if m_loc:
            v = float(m_loc.group(1))
            if 5.0 <= v <= 10000.0:
                return v
    return 0.0


def _parse_addr_parts(r_obj: dict, loc: str) -> Tuple[str, str]:
    sgg = str(r_obj.get("hjguSigungu") or "").strip()
    emd = str(r_obj.get("hjguDong") or "").strip()
    if sgg and emd:
        return sgg, emd
    tokens = (loc or "").split()
    if not sgg and len(tokens) >= 2:
        if len(tokens) >= 3 and tokens[1].endswith("시") and tokens[2].endswith("구"):
            sgg = f"{tokens[1]} {tokens[2]}"
        else:
            sgg = tokens[1]
    if not emd:
        m_paren = re.search(r"\(([가-힣0-9]+(?:동|읍|면|가))", loc or "")
        if m_paren:
            emd = m_paren.group(1)
        else:
            for tk in tokens[2:5]:
                if re.match(r"^[가-힣0-9]+(동|읍|면|리|가)$", tk):
                    emd = tk
                    break
    return sgg, emd


def _normalize_raw_usage(raw_usg: str, loc: str) -> str:
    raw = (raw_usg or "").strip()
    if "아파트" in raw or "아파트" in loc:
        if "단지내상가" not in loc and "상가동" not in loc:
            return "아파트"
    if "오피스텔" in raw or "오피스텔" in loc:
        return "오피스텔"
    if any(k in raw for k in ("다세대", "연립", "빌라", "다가구", "단독", "주택")):
        return "다세대/빌라"
    if any(k in raw for k in ("근린", "상가", "판매", "업무", "점포", "숙박", "공장")):
        return "상가/근린시설"
    if any(k in raw for k in ("토지", "대지", "임야", "전", "답", "농지", "잡종지")):
        return "토지/대지"
    return raw or "기타"


def _build_light_rule_report(appraisal: int, min_bid: int, failed_count: int, remarks: str, special_rights: list) -> dict:
    disc_v = round((1.0 - min_bid / appraisal) * 100.0, 1) if appraisal > 0 and min_bid > 0 else 0.0
    has_special = bool(special_rights) or any(
        k in (remarks or "") for k in ("유치권", "법정지상권", "분묘기지권", "지분", "매수인 인수", "선순위")
    )
    if has_special:
        score, grade = 48, "C"
        verdict = f"특수조건/권리 확인 필요 (감정가 대비 -{disc_v}%, 유찰 {failed_count}회)"
    elif disc_v >= 30:
        score, grade = 84, "A"
        verdict = f"감정가 대비 -{disc_v}% 할인 진행 매물 (유찰 {failed_count}회 · 상세 명세서 확인 권장)"
    elif disc_v >= 15:
        score, grade = 76, "B"
        verdict = f"감정가 대비 -{disc_v}% 할인 진행 매물 (유찰 {failed_count}회)"
    else:
        score, grade = 68, "B"
        verdict = f"진행 중인 법원경매 매물 (할인율 {disc_v}%, 유찰 {failed_count}회)"

    return {
        "score": score,
        "grade": grade,
        "verdict": verdict,
        "buy_signal": (not has_special) and disc_v >= 20,
        "expected_yield": "상세 계산기 참고",
        "suggested_bid": f"{int(min_bid * 1.03):,}원 부근" if min_bid > 0 else "",
        "extinguished_rights": ["말소기준권리 이후 후순위 제한물권(법원 매각물건명세서 확인)"],
        "retained_rights": ["특수조건/인수권리 여부 매각물건명세서 원문 확인 필수"] if has_special else ["없음(법원 원문 최종 확인 권장)"],
        "key_points": [f"감정가 대비 -{disc_v}% 할인", f"유찰 {failed_count}회 진행"],
        "risks": ["대법원 전수 목록 스캔 등록 매물입니다. 입찰 전 courtauction.go.kr 원문 매각물건명세서·현황조사서를 꼭 확인하세요."],
        "analysis_detail": "대법원 공식 경매 API 전수 스캔으로 최신 기일·최저가가 동기화된 매물입니다.",
        "ai_model": "Fast-Scanner-Rule",
    }


async def fetch_nationwide_courts(page) -> Dict[str, str]:
    res = await page.evaluate("""async () => {
        try {
            const r = await fetch('/pgj/pgj002/selectCortOfcLst.on', {
                method: 'POST',
                headers: {'Content-Type': 'application/json;charset=UTF-8', 'Accept': 'application/json'},
                credentials: 'include',
                body: JSON.stringify({})
            });
            if (!r.ok) return null;
            return await r.json();
        } catch { return null; }
    }""")
    courts: Dict[str, str] = {}
    if isinstance(res, dict):
        lst = (res.get("data") or {}).get("dlt_cortOfcLst") or res.get("dlt_cortOfcLst") or []
        for c in lst:
            code = str(c.get("cortOfcCd") or c.get("code") or "").strip()
            name = str(c.get("cortOfcNm") or c.get("name") or "").strip()
            if code and name and code.startswith("B"):
                courts[name] = code
    return courts or METRO_COURTS


def upsert_scanned_rows(db_path: str, rows: List[dict]) -> Tuple[int, int]:
    if not rows:
        return 0, 0
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    # Ensure court_name column exists for clean metadata
    try:
        cur.execute("ALTER TABLE auction_items ADD COLUMN court_name TEXT")
    except sqlite3.OperationalError:
        pass

    existing_map: Dict[str, tuple] = {}
    for cn, mb, lat, lng, court, loc, rmk in cur.execute(
        "SELECT case_number, min_bid, lat, lng, court_name, location, remarks FROM auction_items"
    ).fetchall():
        existing_map[cn] = (int(mb or 0), lat, lng, court or "", loc or "", rmk or "")

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    inserted = 0
    updated = 0
    collisions: List[str] = []

    for item in rows:
        cn = item["case_number"]
        ex = existing_map.get(cn)
        appraisal = item["appraisal"]
        min_bid = item["min_bid"]
        if appraisal <= 0 or min_bid < 1_000_000:
            continue

        lat = item["lat"]
        lng = item["lng"]
        exact = bool(lat and lng)  # 법원 제공 좌표
        if not exact:
            glat, glng = geocode_address(item["location"])
            lat, lng = glat, glng

        is_favorite = 0
        if ex is not None and is_other_court(ex[3], item["court_name"]):
            collisions.append(f"{cn}({ex[3]}↔{item['court_name']})")
            continue
        if ex is not None and _sgg_token(ex[4]) != _sgg_token(item["location"]):
            # 기존 행이 다른 물건 정보로 오염됨 → 사진·권리까지 버리고 새로 적재
            fav = cur.execute("SELECT is_favorite FROM auction_items WHERE case_number = ?", (cn,)).fetchone()
            is_favorite = fav[0] if fav else 0
            cur.execute("DELETE FROM auction_items WHERE case_number = ?", (cn,))
            ex = None

        if ex is not None:
            old_mb, old_lat, old_lng, _court, _loc, old_remarks = ex
            new_remarks = _merge_remarks(old_remarks, item["remarks"])
            new_status = "UPDATED" if (old_mb > 0 and old_mb != min_bid) else "UNCHANGED"
            use_lat, use_lng = old_lat, old_lng
            # 법원 좌표가 있으면 우선. 추정 좌표는 기존 값이 없거나 3km 넘게 어긋날 때만 교체
            if (exact or not old_lat or not old_lng or old_lat == round(old_lat) or old_lng == round(old_lng)
                    or (lat and lng and _distance_km(old_lat, old_lng, lat, lng) > 3.0)):
                use_lat, use_lng = lat, lng
            cur.execute("""
                UPDATE auction_items
                SET appraisal = CASE WHEN ? > 0 THEN ? ELSE appraisal END,
                    prev_min_bid = CASE WHEN min_bid != ? AND min_bid > 0 THEN min_bid ELSE prev_min_bid END,
                    min_bid = ?,
                    failed_count = ?,
                    auction_date = CASE WHEN ? != '' THEN ? ELSE auction_date END,
                    last_updated = ?,
                    status_flag = ?,
                    lat = COALESCE(?, lat),
                    lng = COALESCE(?, lng),
                    area_m2 = CASE WHEN COALESCE(area_m2, 0) <= 0 AND ? > 0 THEN ? ELSE area_m2 END,
                    area_pyeong = CASE WHEN COALESCE(area_pyeong, 0) <= 0 AND ? > 0 THEN ? ELSE area_pyeong END,
                    addr_sgg = CASE WHEN COALESCE(addr_sgg, '') = '' THEN ? ELSE addr_sgg END,
                    addr_emd = CASE WHEN COALESCE(addr_emd, '') = '' THEN ? ELSE addr_emd END,
                    court_name = CASE WHEN COALESCE(court_name, '') = '' THEN ? ELSE court_name END,
                    remarks = ?
                WHERE case_number = ?
            """, (
                appraisal, appraisal, min_bid, min_bid, item["failed_count"],
                item["auction_date"], item["auction_date"], now_str, new_status,
                use_lat, use_lng,
                item["area_m2"], item["area_m2"], item["area_pyeong"], item["area_pyeong"],
                item["addr_sgg"], item["addr_emd"], item["court_name"], new_remarks, cn,
            ))
            updated += 1
        else:
            sr_list = extract_special_rights(item["remarks"], [], item["location"])
            sr_json = json.dumps(sr_list, ensure_ascii=False)
            ai_rep = _build_light_rule_report(appraisal, min_bid, item["failed_count"], item["remarks"], sr_list)
            cur.execute("""
                INSERT INTO auction_items (
                    case_number, location, usage, appraisal, min_bid, prev_min_bid, failed_count,
                    rights_list, tenant_registration_date, tenant_deposit, is_payout_requested,
                    ai_score, ai_grade, ai_verdict, ai_suggested_bid, ai_report_json,
                    last_updated, created_at, ai_model, status_flag,
                    area_m2, area_pyeong, floor, legal_div_no, addr_sgg, addr_emd,
                    auction_date, remarks, special_rights, lat, lng, court_name
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                cn, item["location"], item["usage"], appraisal, min_bid, min_bid, item["failed_count"],
                "[]", "", 0, 0,
                ai_rep["score"], ai_rep["grade"], ai_rep["verdict"], ai_rep["suggested_bid"],
                json.dumps(ai_rep, ensure_ascii=False),
                now_str, now_str, "Fast-Scanner-Rule", "NEW",
                item["area_m2"], item["area_pyeong"], item["floor"], "",
                item["addr_sgg"], item["addr_emd"], item["auction_date"],
                item["remarks"], sr_json, lat, lng, item["court_name"],
            ))
            if is_favorite:
                cur.execute("UPDATE auction_items SET is_favorite = ? WHERE case_number = ?", (is_favorite, cn))
            existing_map[cn] = (min_bid, lat, lng, item["court_name"], item["location"], item["remarks"])
            inserted += 1

    conn.commit()
    conn.close()
    if collisions:
        print(f"  ⚠️ 법원 간 사건번호 충돌 {len(collisions)}건 제외: {', '.join(collisions[:5])}")
    return inserted, updated


def _sgg_token(location: str) -> str:
    tokens = (location or "").split()
    return tokens[1] if len(tokens) > 1 else ""


def _distance_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    return (((lat1 - lat2) * 111.0) ** 2 + ((lng1 - lng2) * 88.0) ** 2) ** 0.5


def _merge_remarks(old: str, new: str) -> str:
    """목록 API의 새 비고(재매각·보증금 20% 등)를 기존 상세 비고를 지우지 않고 덧붙인다."""
    squash = lambda t: re.sub(r"\s+", "", t or "")
    if not new or squash(new) in squash(old):
        return old
    return f"{new}\n\n{old}".strip()


async def _fetch_page(page, script: str, args: list, attempts: int = 3) -> dict:
    """'Failed to fetch' 등 일시 차단은 대기 후 세션을 다시 열어 재시도한다."""
    res: dict = {}
    for attempt in range(attempts):
        try:
            res = await page.evaluate(script, args)
        except Exception as e:
            res = {"error": str(e)}
        if res and not res.get("error"):
            return res
        if attempt < attempts - 1:
            await asyncio.sleep(10 * (attempt + 1))
            try:
                await page.goto(COURT_SEARCH_URL, wait_until="domcontentloaded", timeout=30000)
                await asyncio.sleep(2.5)
            except Exception:
                pass
    return res


async def scan_courts(scope: str = "metro", max_per_court: int = 600, page_size: int = 40, db_path: str = DB_PATH):
    total_found = 0
    total_inserted = 0
    total_updated = 0

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled", "--no-sandbox"],
        )
        ctx = await browser.new_context(
            viewport={"width": 1280, "height": 800},
            user_agent=(
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
            ),
            locale="ko-KR",
            timezone_id="Asia/Seoul",
        )
        page = await ctx.new_page()
        print(f"🌐 대법원 경매 세션 수립 중... (scope={scope}, max_per_court={max_per_court})")
        await page.goto(COURT_SEARCH_URL, wait_until="domcontentloaded", timeout=30000)
        await asyncio.sleep(2.5)

        courts = METRO_COURTS if scope == "metro" else await fetch_nationwide_courts(page)
        print(f"🏛️ 대상 법원: {len(courts)}개")

        partial_courts: List[str] = []
        for idx, (court_name, b_code) in enumerate(courts.items(), 1):
            court_rows: List[dict] = []
            seen_cases: Dict[str, Tuple[int, int]] = {}  # 사건번호 → (court_rows 위치, 물건번호)
            fetch_failed = False
            page_no = 1
            total_cnt: Optional[int] = None
            sample_logged = False

            while len(court_rows) < max_per_court:
                api_res = await _fetch_page(
                    page,
                    """async ([cortCd, pageNo, pageSize]) => {
                        try {
                            const r = await fetch('/pgj/pgjsearch/searchControllerMain.on', {
                                method: 'POST',
                                headers: {'Content-Type': 'application/json;charset=UTF-8', 'Accept': 'application/json'},
                                credentials: 'include',
                                body: JSON.stringify({
                                    dma_pageInfo: {
                                        pageNo: pageNo,
                                        pageSize: pageSize,
                                        bfPageNo: '',
                                        startRowNo: '',
                                        totalCnt: '',
                                        totalYn: 'Y',
                                        groupTotalCount: ''
                                    },
                                    dma_srchGdsDtlSrchInfo: {
                                        rletDspslSpcCondCd: '',
                                        bidDvsCd: '000331',
                                        mvprpRletDvsCd: '00031R',
                                        cortAuctnSrchCondCd: '0004601',
                                        rprsAdongSdCd: '', rprsAdongSggCd: '', rprsAdongEmdCd: '',
                                        rdnmSdCd: '', rdnmSggCd: '', rdnmNo: '',
                                        mvprpDspslPlcAdongSdCd: '', mvprpDspslPlcAdongSggCd: '', mvprpDspslPlcAdongEmdCd: '',
                                        rdDspslPlcAdongSdCd: '', rdDspslPlcAdongSggCd: '', rdDspslPlcAdongEmdCd: '',
                                        cortOfcCd: cortCd,
                                        jdbnCd: '', execrOfcDvsCd: '',
                                        lclDspslGdsLstUsgCd: '', mclDspslGdsLstUsgCd: '', sclDspslGdsLstUsgCd: '',
                                        cortAuctnMbrsId: '',
                                        aeeEvlAmtMin: '', aeeEvlAmtMax: '',
                                        lwsDspslPrcRateMin: '', lwsDspslPrcRateMax: '',
                                        flbdNcntMin: '', flbdNcntMax: '',
                                        objctArDtsMin: '', objctArDtsMax: '',
                                        mvprpArtclKndCd: '', mvprpArtclNm: '', mvprpAtchmPlcTypCd: '',
                                        notifyLoc: 'off', lafjOrderBy: '', pgmId: 'PGJ151F01',
                                        csNo: '', cortStDvs: '1', statNum: 1,
                                        bidBgngYmd: '', bidEndYmd: '', dspslDxdyYmd: '',
                                        fstPbancLwsDspslPrcMin: '', fstPbancLwsDspslPrcMax: ''
                                    }
                                })
                            });
                            if (!r.ok) return { error: r.status };
                            return await r.json();
                        } catch (e) {
                            return { error: String(e) };
                        }
                    }""",
                    [b_code, page_no, page_size],
                )

                if not api_res or api_res.get("error"):
                    print(f"  ⚠️ [{idx}/{len(courts)}] {court_name} p{page_no} 오류(재시도 실패): {api_res}")
                    fetch_failed = True
                    break

                sdata = api_res.get("data") or {}
                pinfo = sdata.get("dma_pageInfo") or {}
                rows_api = sdata.get("dlt_srchResult") or []
                if total_cnt is None:
                    try:
                        total_cnt = int(pinfo.get("totalCnt") or 0)
                    except Exception:
                        total_cnt = len(rows_api)

                if not rows_api:
                    if total_cnt and (page_no - 1) * page_size < total_cnt:
                        fetch_failed = True  # 전체 건수에 못 미쳐 빈 페이지
                    break

                if not sample_logged and idx == 1 and page_no == 1:
                    sample_logged = True
                    # Debug keys once for schema visibility
                    print(f"  🔎 목록 API 키 샘플: {list(rows_api[0].keys())[:18]}")

                for r_obj in rows_api:
                    if len(court_rows) >= max_per_court:
                        break
                    cn = (r_obj.get("srnSaNo") or "").strip()
                    if not cn:
                        continue
                    # 물건이 여러 개인 사건은 물건번호가 가장 작은 것을 대표로 (상세 수집과 동일 기준)
                    try:
                        seq = int(r_obj.get("maemulSer") or 1)
                    except Exception:
                        seq = 1
                    if cn in seen_cases and seq >= seen_cases[cn][1]:
                        continue

                    loc = (r_obj.get("printSt") or r_obj.get("convAddr") or "").strip()
                    if not loc:
                        continue
                    try:
                        app_v = int(float(r_obj.get("gamevalAmt") or 0))
                    except Exception:
                        app_v = 0
                    try:
                        min_v = int(float(r_obj.get("notifyMinmaePrice1") or r_obj.get("minmaePrice") or 0))
                    except Exception:
                        min_v = 0
                    if app_v <= 0 or min_v < 1_000_000:
                        continue

                    try:
                        fc_v = int(r_obj.get("yuchalCnt") or 0)
                    except Exception:
                        fc_v = 0
                    mae_giil = str(r_obj.get("maeGiil") or "").strip()
                    raw_usg = str(r_obj.get("dspslUsgNm") or "").strip()
                    usg_norm = _normalize_raw_usage(raw_usg, loc)
                    area_m2 = _extract_area_m2(r_obj, loc)
                    area_py = round(area_m2 / 3.3058, 2) if area_m2 > 0 else 0.0
                    sgg, emd = _parse_addr_parts(r_obj, loc)
                    flr = _extract_floor(loc)
                    remarks = str(r_obj.get("mulBigo") or r_obj.get("dspslGdsRmk") or "").strip()
                    lat_v, lng_v = court_row_coords(r_obj)

                    row = {
                        "case_number": cn,
                        "location": loc,
                        "usage": usg_norm,
                        "appraisal": app_v,
                        "min_bid": min_v,
                        "failed_count": fc_v,
                        "auction_date": mae_giil,
                        "area_m2": area_m2,
                        "area_pyeong": area_py,
                        "floor": flr,
                        "addr_sgg": sgg,
                        "addr_emd": emd,
                        "remarks": remarks,
                        "lat": lat_v,
                        "lng": lng_v,
                        "court_name": court_name,
                    }
                    if cn in seen_cases:
                        pos = seen_cases[cn][0]
                        court_rows[pos] = row
                    else:
                        pos = len(court_rows)
                        court_rows.append(row)
                    seen_cases[cn] = (pos, seq)

                if len(rows_api) < page_size or (total_cnt and page_no * page_size >= total_cnt):
                    break
                page_no += 1
                await asyncio.sleep(0.3)

            ins, upd = upsert_scanned_rows(db_path, court_rows)
            total_found += len(court_rows)
            total_inserted += ins
            total_updated += upd
            print(
                f"  [{idx:02d}/{len(courts)}] {'⚠️ 부분수집' if fetch_failed else '✅'} {court_name}({b_code}): "
                f"진행 {total_cnt or 0}건 중 {len(court_rows)}건 스캔 → 신규 +{ins} / 갱신 {upd}"
            )
            if fetch_failed:
                partial_courts.append(court_name)
            await asyncio.sleep(0.4)

        await browser.close()

    print(
        f"\n🏁 고속 전수 스캔 완료({scope}): 스캔 {total_found}건 · 신규 +{total_inserted}건 · 갱신 {total_updated}건"
    )
    if partial_courts:
        print(f"⚠️ 부분수집 법원 {len(partial_courts)}개: {', '.join(partial_courts)}")
        sys.exit(1)  # 야간 파이프라인에 실패 단계로 남긴다 (적재분은 유지)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--scope", choices=["metro", "nationwide"], default="metro")
    parser.add_argument("--max-per-court", type=int, default=600)
    args = parser.parse_args()
    asyncio.run(scan_courts(scope=args.scope, max_per_court=args.max_per_court))
