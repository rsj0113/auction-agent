"""
14단계 매물 데이터·권리분석 정합성 전수 백필 엔진
- 1) 오프라인 교정: core/special_rights.py 수정분 반영 (특별매각조건 -> special_condition 분리), 누락 court_name 보완
- 2) 대법원 API 병렬 백필 (selectAuctnCsSrchRslt.on + selectCurstExmndc.on):
     bid_history_json, court_usg_cd, curst_checked, curst_summary, area_m2/pyeong, tenants_list, usage 교정
"""
import asyncio
import json
import os
import re
import sqlite3
import sys
from typing import Dict, List

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from playwright.async_api import async_playwright
from auto_crawling import parse_court_bid_history, parse_court_dxdy_dts_lst
from core.backfill_court_photos import (
    COURT_NAME_TO_CODE,
    resolve_court_code,
    to_api_cs_no,
)
from core.special_rights import extract_special_rights

DB_PATH = os.path.join(BASE_DIR, "auction_db.sqlite")
CODE_TO_COURT_NAME = {v: k for k, v in COURT_NAME_TO_CODE.items()}

_USABLE_USG_LABELS = {
    "01": "아파트",
    "02": "단독/다가구주택",
    "10": "단독/다가구주택",
    "11": "단독/다가구주택",
    "03": "다세대/빌라",
    "12": "다세대/빌라",
    "13": "다세대/빌라",
    "14": "다세대/빌라",
    "15": "상가/근린시설",
    "16": "오피스텔",
    "17": "상가/근린시설",
    "06": "상가,오피스텔,근린시설",
    "05": "토지/대지",
    "07": "토지/대지",
    "08": "토지/대지",
    "09": "토지/대지",
}


def ensure_columns(conn: sqlite3.Connection) -> None:
    for col_def in (
        "bid_history_json TEXT",
        "court_usg_cd TEXT",
        "curst_checked INTEGER DEFAULT 0",
        "curst_summary TEXT",
    ):
        try:
            conn.execute(f"ALTER TABLE auction_items ADD COLUMN {col_def}")
        except sqlite3.OperationalError:
            pass
    conn.commit()


_SIDO_CODE_PREFIX = {"서울": "11", "인천": "28", "경기": "41"}
_INCHEON_REORG_GU = {"서구", "서해구", "검단구"}


def check_location_sgg_consistency(
    location: str, addr_sgg: str, addr_emd: str = "", legal_div_no: str = ""
) -> tuple[bool, str]:
    """시/도 정규화, 구/군 토큰, 법정동코드 시/도 일치 여부를 검증한다."""
    loc = re.sub(r"^사용본거지\s*:\s*", "", (location or "").strip())
    loc = re.sub(r"\[[^\]]*\]", " ", loc)
    loc = re.sub(r"\s+", " ", loc).strip()
    sgg = (addr_sgg or "").strip()
    if not loc or not sgg or sgg in (":", "-"):
        return True, ""

    sido_map = {
        "서울특별시": "서울", "서울시": "서울", "서울": "서울",
        "경기도": "경기", "경기": "경기",
        "인천광역시": "인천", "인천시": "인천", "인천": "인천",
    }
    toks = loc.split()
    sido = sido_map.get(toks[0], "") if toks else ""

    # 1) 법정동코드 앞 2자리(시/도) 일치 확인
    ldiv = (legal_div_no or "").strip()
    if sido and len(ldiv) >= 5 and sido in _SIDO_CODE_PREFIX:
        if ldiv[:2] != _SIDO_CODE_PREFIX[sido]:
            return False, f"SIDO_CODE_MISMATCH({sido}!={ldiv[:2]})"

    # 2) 구/군 토큰 일치 확인 (예: 수원시 팔달구 vs 권선구, 용인시 처인구 vs 기흥구)
    loc_sgg = ""
    if len(toks) >= 2 and sido:
        if len(toks) >= 3 and toks[2].endswith("구") and not toks[1].endswith("구"):
            loc_sgg = f"{toks[1]} {toks[2]}"
        elif toks[1].endswith(("시", "군", "구")):
            loc_sgg = toks[1]

    if loc_sgg:
        loc_last = loc_sgg.split()[-1]
        sgg_last = sgg.split()[-1]
        if loc_last != sgg_last and not (loc_last in _INCHEON_REORG_GU and sgg_last in _INCHEON_REORG_GU):
            return False, f"GU_MISMATCH(loc={loc_sgg}!=sgg={sgg})"

    return True, ""


def merge_eulgu_into_rights_list(rights_list: list, remarks: str) -> list:
    """P1-2: remarks의 [매각물건명세서 을구/최선순위설정] 첫 줄을 파싱해 rights_list에 중복 없이 병합한다."""
    items = [dict(x) for x in rights_list if isinstance(x, dict)] if isinstance(rights_list, list) else []
    m = re.search(r"을구/최선순위설정\]\s*\n(.+)", remarks or "")
    if not m:
        return items
    line1 = m.group(1).strip()
    dm = re.search(r"(\d{4})\s*[./-]\s*(\d{1,2})\s*[./-]\s*(\d{1,2})", line1)
    if not dm:
        return items
    norm_date = f"{dm.group(1)}-{int(dm.group(2)):02d}-{int(dm.group(3)):02d}"
    rest_name = re.sub(r"^\s*\d{4}\s*[./-]\s*\d{1,2}\s*[./-]\s*\d{1,2}\.?\s*", "", line1).strip()
    r_name = rest_name or "최선순위 설정"

    for ex in items:
        ex_date_raw = str(ex.get("registration_date") or ex.get("date") or "").strip()
        ex_dm = re.search(r"(\d{4})\s*[./-]\s*(\d{1,2})\s*[./-]\s*(\d{1,2})", ex_date_raw)
        ex_norm = f"{ex_dm.group(1)}-{int(ex_dm.group(2)):02d}-{int(ex_dm.group(3)):02d}" if ex_dm else ex_date_raw.replace(".", "-")
        ex_name = str(ex.get("type") or ex.get("name") or "").strip()
        if ex_norm == norm_date and (ex_name == r_name or (r_name and ex_name and (r_name in ex_name or ex_name in r_name))):
            ex["is_standard_right"] = True
            return items

    items.insert(0, {"name": r_name, "date": norm_date, "is_standard_right": True})
    return items


def run_offline_fixes(conn: sqlite3.Connection) -> Dict[str, int]:
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        """
        SELECT case_number, court_name, location, usage, remarks, rights_list, special_rights, area_m2, area_pyeong
        FROM auction_items
        WHERE COALESCE(status_flag, '') != 'CLOSED'
          AND appraisal > 0
          AND min_bid >= 1000000
        """
    ).fetchall()

    court_fixed = 0
    sr_fixed = 0
    pyeong_fixed = 0
    rights_fixed = 0
    updates = []

    for r in rows:
        cn = r["case_number"]
        loc = r["location"] or ""
        rem = r["remarks"] or ""
        cur_court = (r["court_name"] or "").strip()
        new_court = cur_court
        if not cur_court:
            code = resolve_court_code("", loc)
            new_court = CODE_TO_COURT_NAME.get(code, "서울중앙지방법원")
            court_fixed += 1

        # special_rights 재평가 (기존 특별매각조건 -> resale 오분류 교정)
        rights_parsed = []
        if r["rights_list"]:
            try:
                rights_parsed = json.loads(r["rights_list"])
            except Exception:
                rights_parsed = []
        merged_rights = merge_eulgu_into_rights_list(rights_parsed, rem)
        new_rights_json = json.dumps(merged_rights, ensure_ascii=False)
        old_rights_json = r["rights_list"] or "[]"
        if new_rights_json != old_rights_json:
            rights_fixed += 1

        is_share = any(k in rem for k in ("지분매각", "공유지분", "지분경매"))
        new_sr = extract_special_rights(
            remarks=rem,
            location=loc,
            usage=r["usage"] or "",
            rights_list=merged_rights,
            is_share=is_share,
        )
        new_sr_json = json.dumps(new_sr, ensure_ascii=False)
        old_sr_json = r["special_rights"] or "[]"
        if new_sr_json != old_sr_json:
            sr_fixed += 1

        # area_pyeong이 0이지만 area_m2 > 0인 경우 보완
        am2 = float(r["area_m2"] or 0)
        ap = float(r["area_pyeong"] or 0)
        new_ap = ap
        if ap <= 0 and am2 > 0:
            new_ap = round(am2 / 3.305785, 1)
            pyeong_fixed += 1

        if new_court != cur_court or new_sr_json != old_sr_json or new_ap != ap or new_rights_json != old_rights_json:
            updates.append((new_court, new_sr_json, new_ap, new_rights_json, cn))

    if updates:
        conn.executemany(
            "UPDATE auction_items SET court_name = ?, special_rights = ?, area_pyeong = ?, rights_list = ? WHERE case_number = ?",
            updates,
        )
        conn.commit()

    return {
        "inspected": len(rows),
        "court_fixed": court_fixed,
        "special_rights_fixed": sr_fixed,
        "pyeong_fixed": pyeong_fixed,
        "rights_list_fixed": rights_fixed,
    }


def _parse_curst_and_detail(row: dict, det: dict, curst: dict) -> dict | None:
    dma = (det.get("data") or {}).get("dma_result") or {}
    cdata = curst.get("data") or {}
    mng_inf = cdata.get("dma_curstExmnMngInf") or {}
    rlet_lst = cdata.get("dlt_ordTsRlet") or []
    leases = cdata.get("dlt_ordTsLserLtn") or []

    has_det = bool(dma)
    has_curst = bool(mng_inf.get("userCsNo") or rlet_lst)
    if not has_det and not has_curst:
        return None

    gds = dma.get("dspslGdsDxdyInfo") or {}
    dxdy_lst = dma.get("gdsDspslDxdyLst") or []
    obj_lst = dma.get("gdsDspslObjctLst") or []

    # 1) bid_history_json & failed_count & auction_date
    bid_history = parse_court_bid_history(dxdy_lst) if dxdy_lst else []
    bid_history_json = json.dumps(bid_history, ensure_ascii=False) if bid_history else (row.get("bid_history_json") or "[]")

    failed_count = row.get("failed_count") or 0
    min_bid = row.get("min_bid") or 0
    auction_date = row.get("auction_date") or ""
    if dxdy_lst:
        bidding_days = [
            d for d in dxdy_lst
            if isinstance(d, dict) and (d.get("auctnDxdyKndCd") == "01" or (d.get("tsLwsDspslPrc") or 0) > 0)
        ]
        if bidding_days:
            failed_count = sum(
                1 for d in bidding_days
                if d.get("auctnDxdyRsltCd") in ("002", "유찰")
            )
            upcoming = [
                d for d in bidding_days
                if (d.get("auctnDxdyGdsStatCd") == "00" or not d.get("auctnDxdyRsltCd")) and (d.get("tsLwsDspslPrc") or 0) > 0
            ]
            if upcoming:
                min_bid = int(upcoming[0]["tsLwsDspslPrc"])
                if upcoming[0].get("dxdyYmd"):
                    auction_date = str(upcoming[0]["dxdyYmd"])

    # 2) court_usg_cd & usage 교정
    court_usg_cd = str(gds.get("auctnGdsUsgCd") or row.get("court_usg_cd") or "").strip()
    usage = row.get("usage") or ""
    has_house_obj = any(
        isinstance(o, dict) and (
            str(o.get("lclDspslGdsLstUsgCd") or "") == "20000"
            and any(k in str(o.get("pjbBuldList") or "") for k in ("주택", "다가구", "단독", "다세대", "연립"))
        )
        for o in obj_lst
    )
    if court_usg_cd in ("02", "10", "11") or has_house_obj:
        usage = "단독/다가구주택"
    elif court_usg_cd in _USABLE_USG_LABELS and ("토지" in usage or usage in ("", "기타", "대지")):
        # 토지/대지로 잘못 들어간 건물 매물만 공식 코드로 교정
        if any(isinstance(o, dict) and str(o.get("lclDspslGdsLstUsgCd") or "") == "20000" for o in obj_lst):
            usage = _USABLE_USG_LABELS[court_usg_cd]

    # 3) area_m2 / area_pyeong 보완 (기존 0일 때)
    area_m2 = float(row.get("area_m2") or 0)
    area_pyeong = float(row.get("area_pyeong") or 0)
    if area_m2 <= 0 and obj_lst:
        total_m2 = 0.0
        for o in obj_lst:
            if not isinstance(o, dict):
                continue
            ar_str = str(o.get("objctArDts") or "")
            m2_vals = [float(x.replace(",", "")) for x in re.findall(r"([\d,]+\.?\d*)\s*(?:㎡|m²)", ar_str)]
            if m2_vals:
                total_m2 += sum(m2_vals)
            elif re.fullmatch(r"[\d,.]+", ar_str.strip()):
                total_m2 += float(ar_str.strip().replace(",", ""))
        if total_m2 > 0:
            area_m2 = round(total_m2, 2)
            area_pyeong = round(area_m2 / 3.305785, 1)

    # 4) court_name 보완
    court_name = (row.get("court_name") or "").strip()
    if not court_name:
        court_name = str(gds.get("cortSptNm") or gds.get("cortOfcNm") or "").strip()

    # 5) curst_summary & remarks & tenants 보완
    curst_parts = []
    for rl in rlet_lst:
        if isinstance(rl, dict):
            pt = re.sub(r"<br\s*/?>", " ", str(rl.get("gdsPossCtt") or "")).strip()
            pt = re.sub(r"\s+", " ", pt)
            if pt and pt not in curst_parts:
                curst_parts.append(pt)
    pr_txt = re.sub(r"<br\s*/?>", " ", str(mng_inf.get("printRltnDts") or "")).strip()
    pr_txt = re.sub(r"\s+", " ", pr_txt)
    if pr_txt and pr_txt not in curst_parts:
        curst_parts.append(pr_txt)
    curst_summary = " / ".join(curst_parts)[:1200]

    remarks = row.get("remarks") or ""
    if not remarks.strip() and gds:
        rem_parts = []
        if gds.get("gdsSpcfcRmk"):
            rem_parts.append(f"[매각물건명세서 비고]\n{gds['gdsSpcfcRmk'].strip()}")
        if gds.get("dspslGdsRmk"):
            rem_parts.append(f"[매각조건 비고]\n{gds['dspslGdsRmk'].strip()}")
        if gds.get("sprfcExstcDts"):
            rem_parts.append(f"[지상권 관련 내역]\n{gds['sprfcExstcDts'].strip()}")
        if gds.get("ndstrcRghCtt"):
            rem_parts.append(f"[소멸되지 않는 권리]\n{gds['ndstrcRghCtt'].strip()}")
        if gds.get("tprtyRnkHypthcStngDts"):
            rem_parts.append(f"[매각물건명세서 을구/최선순위설정]\n{gds['tprtyRnkHypthcStngDts'].strip()}")
        remarks = "\n\n".join(rem_parts)

    tenant_reg = row.get("tenant_registration_date") or ""
    tenant_dep = int(row.get("tenant_deposit") or 0)
    is_payout = int(row.get("is_payout_requested") or 0)
    if leases and "[임차인 현황]" not in remarks:
        t_lines = []
        dates_found = []
        dep_sum = 0
        for l in leases:
            if not isinstance(l, dict):
                continue
            name = (l.get("intrpsNm") or "임차인").strip()
            mi = (l.get("mvinDtlCtt") or "").strip()
            dm = re.search(r"(\d{4})[./-](\d{1,2})[./-](\d{1,2})", mi)
            norm_mi = f"{dm.group(1)}.{dm.group(2).zfill(2)}.{dm.group(3).zfill(2)}" if dm else (mi or "미상")
            if dm:
                dates_found.append(norm_mi)
            dep_raw = (l.get("lesDposDts") or "").strip()
            dep_num = 0
            for nm in re.findall(r"[\d,]+", dep_raw):
                try:
                    v = int(nm.replace(",", ""))
                    if v > dep_num:
                        dep_num = v
                except Exception:
                    pass
            dep_sum += dep_num
            fx = (l.get("rgstryCrtcpCfmtnCtt") or "").strip() or "미상"
            poss = (l.get("gdsPossCtt") or "").strip()
            room = (l.get("bldDtlDts") or "").strip()
            payout = any(k in poss or k in fx for k in ("배당요구", "배당신청", "배당요구일"))
            if payout:
                is_payout = 1
            dep_str = f"{dep_num:,}원" if dep_num > 0 else (dep_raw or "미상")
            payout_str = "배당요구 신청" if payout else "배당요구 없음"
            t_lines.append(f"- {name}: 전입 {norm_mi}, 보증금 {dep_str}, 확정 {fx}, {payout_str} ({room})")
        if t_lines:
            remarks = (remarks + "\n\n[임차인 현황]\n" + "\n".join(t_lines)).strip()
            if dates_found and not tenant_reg:
                dates_found.sort()
                tenant_reg = dates_found[0]
            if dep_sum > 0 and tenant_dep == 0:
                tenant_dep = dep_sum

    rights_parsed = []
    if row.get("rights_list"):
        try:
            rights_parsed = json.loads(row["rights_list"])
        except Exception:
            rights_parsed = []
    rights_parsed = merge_eulgu_into_rights_list(rights_parsed, remarks)
    special_rights = extract_special_rights(
        remarks=remarks,
        location=row.get("location") or "",
        usage=usage,
        rights_list=rights_parsed,
        dspsl_objects=obj_lst,
        is_share=any(k in remarks for k in ("지분매각", "공유지분", "지분경매")),
    )

    return {
        "case_number": row["case_number"],
        "bid_history_json": bid_history_json,
        "court_usg_cd": court_usg_cd,
        "curst_checked": 1 if has_curst else int(row.get("curst_checked") or 0),
        "curst_summary": curst_summary or (row.get("curst_summary") or ""),
        "usage": usage,
        "failed_count": failed_count,
        "min_bid": min_bid,
        "auction_date": auction_date,
        "area_m2": area_m2,
        "area_pyeong": area_pyeong,
        "court_name": court_name,
        "remarks": remarks,
        "rights_list": json.dumps(rights_parsed, ensure_ascii=False),
        "special_rights": json.dumps(special_rights, ensure_ascii=False),
        "tenant_registration_date": tenant_reg,
        "tenant_deposit": tenant_dep,
        "is_payout_requested": is_payout,
    }


async def run_live_backfill(limit: int = 0, priority_only: bool = False) -> Dict[str, int]:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    ensure_columns(conn)

    off_stats = run_offline_fixes(conn)
    print(f"[OFFLINE] {off_stats}")

    where_extra = ""
    if priority_only:
        where_extra = """
          AND (
            case_number IN ('2025타경104525', '2024타경109310', '2023타경61539', '2023타경117444')
            OR COALESCE(usage, '') IN ('토지/대지', '대지', '토지', '대지,임야,전답', '임야', '전답', '단독주택다가구', '다가구주택', '단독주택')
            OR COALESCE(remarks, '') LIKE '%재매각%'
            OR COALESCE(remarks, '') LIKE '%매각허가취소%'
            OR COALESCE(remarks, '') LIKE '%특별매각조건%'
            OR COALESCE(remarks, '') = ''
            OR COALESCE(area_pyeong, 0) <= 0
            OR COALESCE(failed_count, 0) > 0
          )
        """

    sql = f"""
        SELECT case_number, court_name, location, usage, appraisal, min_bid, failed_count,
               auction_date, remarks, special_rights, rights_list, tenant_registration_date,
               tenant_deposit, is_payout_requested, area_m2, area_pyeong,
               bid_history_json, court_usg_cd, curst_checked, curst_summary
        FROM auction_items
        WHERE COALESCE(status_flag, '') != 'CLOSED'
          AND appraisal > 0
          AND min_bid >= 1000000
          AND (
              COALESCE(bid_history_json, '') IN ('', '[]')
              OR COALESCE(curst_checked, 0) = 0
              OR COALESCE(court_usg_cd, '') = ''
          )
          {where_extra}
        ORDER BY
          CASE WHEN case_number IN ('2025타경104525', '2024타경109310', '2023타경61539', '2023타경117444') THEN 0 ELSE 1 END,
          CASE WHEN COALESCE(remarks, '') = '' THEN 0 ELSE 1 END,
          auction_date ASC
    """
    if limit > 0:
        sql += f" LIMIT {int(limit)}"

    targets = [dict(r) for r in conn.execute(sql).fetchall()]
    print(f"[LIVE TARGETS] {len(targets)} rows to query from courtauction.go.kr")
    if not targets:
        conn.close()
        return {"targets": 0, "updated": 0, **off_stats}

    updated_cnt = 0
    failed_cnt = 0
    batch_size = 6
    recycle_every = 300

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)

        async def _open_session():
            ctx = await browser.new_context(
                user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
                locale="ko-KR",
            )
            pg = await ctx.new_page()
            await pg.goto(
                "https://www.courtauction.go.kr/pgj/index.on?w2xPath=/pgj/ui/pgj100/PGJ151F00.xml",
                wait_until="networkidle",
                timeout=30000,
            )
            return ctx, pg

        ctx, page = await _open_session()
        items_in_session = 0
        zero_streak = 0

        fetch_batch_js = """async (items) => {
            const headers = {
                'Content-Type': 'application/json; charset=UTF-8',
                'accept': 'application/json',
                'sc-pgmid': 'PGJ151F01',
                'sc-userid': 'SYSTEM',
            };
            return await Promise.all(items.map(async ([cn, csNo, cort]) => {
                try {
                    const [r1, r2] = await Promise.all([
                        fetch('/pgj/pgj15B/selectAuctnCsSrchRslt.on', {
                            method: 'POST', headers, credentials: 'same-origin',
                            body: JSON.stringify({dma_srchGdsDtlSrch: {csNo, cortOfcCd: cort, dspslGdsSeq: '1', pgmId: 'PGJ151F01'}})
                        }),
                        fetch('/pgj/pgj15B/selectCurstExmndc.on', {
                            method: 'POST', headers, credentials: 'same-origin',
                            body: JSON.stringify({dma_srchCurstExmn: {cortOfcCd: cort, csNo, auctnInfOriginDvsCd: '2', ordTsCnt: ''}})
                        }),
                    ]);
                    const det = r1.ok ? await r1.json() : {};
                    const curst = r2.ok ? await r2.json() : {};
                    return {cn, det, curst};
                } catch (e) {
                    return {cn, err: String(e)};
                }
            }));
        }"""

        pending_updates = []
        for i in range(0, len(targets), batch_size):
            if items_in_session >= recycle_every:
                try:
                    await ctx.close()
                except Exception:
                    pass
                await asyncio.sleep(1.5)
                ctx, page = await _open_session()
                items_in_session = 0
                zero_streak = 0

            chunk = targets[i : i + batch_size]
            payload = [
                [r["case_number"], to_api_cs_no(r["case_number"]), resolve_court_code(r.get("court_name") or "", r.get("location") or "")]
                for r in chunk
            ]
            try:
                results = await page.evaluate(fetch_batch_js, payload)
                items_in_session += len(chunk)
                await asyncio.sleep(0.15)
            except Exception as e:
                print(f"[BATCH ERR @ {i}] {e}")
                failed_cnt += len(chunk)
                continue

            row_map = {r["case_number"]: r for r in chunk}
            payload_by_cn = {p[0]: p for p in payload}
            batch_parsed = 0
            for res in results:
                cn = res.get("cn")
                if res.get("err") or not cn:
                    failed_cnt += 1
                    continue
                det = res.get("det") or {}
                expected_cs = payload_by_cn[cn][1] if cn in payload_by_cn else to_api_cs_no(cn)
                dma_det = (det.get("data") or {}).get("dma_result") or {}
                resp_cs = str((dma_det.get("csBaseInfo") or {}).get("csNo") or "").strip()
                if not resp_cs:
                    _pics = dma_det.get("csPicLst") or []
                    if _pics and isinstance(_pics[0], dict):
                        resp_cs = str(_pics[0].get("csNo") or "").strip()
                if expected_cs and resp_cs and resp_cs != expected_cs:
                    print(f"⚠️ [P0-1 백필 불일치] {cn}(요청={expected_cs}, 응답={resp_cs}) — 폐기 후 1회 재시도")
                    retried = None
                    try:
                        await asyncio.sleep(0.6)
                        r_list = await page.evaluate(fetch_batch_js, [payload_by_cn[cn]])
                        retried = r_list[0] if r_list else None
                    except Exception:
                        retried = None
                    det2 = (retried or {}).get("det") or {}
                    dma2 = (det2.get("data") or {}).get("dma_result") or {}
                    resp_cs2 = str((dma2.get("csBaseInfo") or {}).get("csNo") or "").strip()
                    if not resp_cs2:
                        _pics2 = dma2.get("csPicLst") or []
                        if _pics2 and isinstance(_pics2[0], dict):
                            resp_cs2 = str(_pics2[0].get("csNo") or "").strip()
                    if not retried or retried.get("err") or (expected_cs and resp_cs2 and resp_cs2 != expected_cs):
                        print(f"🚨 [P0-1 백필 재시도 불일치 폐기] {cn}(요청={expected_cs}, 응답={resp_cs2}) — curst_checked=0 유지")
                        conn.execute("UPDATE auction_items SET curst_checked = 0 WHERE case_number = ?", (cn,))
                        conn.commit()
                        failed_cnt += 1
                        continue
                    res = retried
                    det = det2

                parsed = _parse_curst_and_detail(row_map[cn], det, res.get("curst") or {})
                if parsed:
                    pending_updates.append(parsed)
                    updated_cnt += 1
                    batch_parsed += 1

            if batch_parsed == 0:
                zero_streak += 1
                if zero_streak >= 3:
                    try:
                        await ctx.close()
                    except Exception:
                        pass
                    await asyncio.sleep(2.0)
                    ctx, page = await _open_session()
                    items_in_session = 0
                    zero_streak = 0
            else:
                zero_streak = 0

            if len(pending_updates) >= 80 or (i + batch_size >= len(targets) and pending_updates):
                conn.executemany(
                    """
                    UPDATE auction_items SET
                        bid_history_json = :bid_history_json,
                        court_usg_cd = :court_usg_cd,
                        curst_checked = :curst_checked,
                        curst_summary = :curst_summary,
                        usage = :usage,
                        failed_count = :failed_count,
                        min_bid = :min_bid,
                        auction_date = :auction_date,
                        area_m2 = :area_m2,
                        area_pyeong = :area_pyeong,
                        court_name = :court_name,
                        remarks = :remarks,
                        rights_list = :rights_list,
                        special_rights = :special_rights,
                        tenant_registration_date = :tenant_registration_date,
                        tenant_deposit = :tenant_deposit,
                        is_payout_requested = :is_payout_requested
                    WHERE case_number = :case_number
                    """,
                    pending_updates,
                )
                conn.commit()
                pending_updates.clear()

            if (i + batch_size) % 240 < batch_size:
                print(f"  progress {min(i + batch_size, len(targets))}/{len(targets)} (updated={updated_cnt}, failed={failed_cnt})")

        await browser.close()

    conn.close()
    print(f"[DONE] targets={len(targets)}, updated={updated_cnt}, failed={failed_cnt}")
    return {"targets": len(targets), "updated": updated_cnt, "failed": failed_cnt, **off_stats}


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--priority-only", action="store_true")
    args = ap.parse_args()
    asyncio.run(run_live_backfill(limit=args.limit, priority_only=args.priority_only))
