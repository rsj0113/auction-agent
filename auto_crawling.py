import asyncio
import base64
import json
import os
import random
import re
import argparse
import sqlite3
from datetime import datetime
from typing import Optional, List, Dict, Tuple

from dotenv import load_dotenv
load_dotenv()

from core.logging_system import ErrorCategory, log_error_event, get_logger, _classify_exception

_logger = get_logger()
from core.special_rights import extract_special_rights
from core.case_identity import has_detail, is_other_court

from playwright.async_api import async_playwright, Page, Frame
from openai import OpenAI
from rich.console import Console
from rich.table import Table
from rich.panel import Panel
from rich.progress import Progress, SpinnerColumn, TextColumn
from rich.columns import Columns
from rich.text import Text
from rich import print as rprint

# --- Configurations ---
COURT_AUCTION_MAIN_URL = "https://www.courtauction.go.kr"
OPENAI_MODEL = "gpt-4o-mini"  # 최저가 고성능 경량 모델 (gpt-4o 대비 95% 이상 비용/토큰 절감)
DB_FILE_PATH = "auction_db.sqlite"

# 법원경매 사이트 용도별 코드 (상가/오피스텔 등). 빈 문자열이면 전체 용도.
BUILDING_TYPE_CODE = ""  # 0205: 오피스텔, 0203: 상가, "": 전체 용도

# 지역별 법원 목록 {법원명: 대법원 공식 B-코드 (selectCortOfcLst.on 검증 완료)}
SEOUL_COURTS = {
    "서울중앙지방법원": "B000210",
    "서울동부지방법원": "B000211",
    "서울남부지방법원": "B000212",
    "서울북부지방법원": "B000213",
    "서울서부지방법원": "B000215",
}
GYEONGGI_COURTS = {
    "수원지방법원": "B000250",
    "성남지원": "B000251",
    "여주지원": "B000252",
    "평택지원": "B000253",
    "안산지원": "B250826",
    "안양지원": "B000254",
    "의정부지방법원": "B000214",
    "고양지원": "B214807",
    "남양주지원": "B214804",
}
INCHEON_COURTS = {
    "인천지방법원": "B000240",
    "부천지원": "B000241",
}

# 대법원 신버전(PGJ151F00) searchControllerMain.on 3단 물건종류 공식 코드 매핑
# [(lclDspslGdsLstUsgCd, mclDspslGdsLstUsgCd, sclDspslGdsLstUsgCd), ...]
PROPERTY_TYPE_API_MAP = {
    "0201": [("20000", "20100", "20104")],  # 아파트
    "0205": [("20000", "20100", "20110")],  # 오피스텔
    "0204": [
        ("20000", "20100", "20106"),        # 다세대주택
        ("20000", "20100", "20108"),        # 빌라
        ("20000", "20100", "20105"),        # 연립주택
    ],
    "0203": [("20000", "21100", "")],       # 상업용및업무용 전체 (근린생활시설·판매·업무)
    "": [("", "", "")],                     # 전체 용도
}

console = Console()

# --- Module 0: Persistent DB Agent Layer (SQLite) ---
class AuctionDBAgent:
    """
    수집된 경매 정보를 데이터베이스에 영속화하고, 
    기존 데이터와의 차이점(유찰, 변경 등 가격 변동)을 감지하는 에이전트 데이터 레이어
    """
    def __init__(self, db_path: str = DB_FILE_PATH):
        self.db_path = db_path
        self._init_db()

    def _init_db(self):
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS auction_items (
                    case_number TEXT PRIMARY KEY,
                    location TEXT,
                    appraisal INTEGER,
                    min_bid INTEGER,
                    prev_min_bid INTEGER,
                    failed_count INTEGER,
                    rights_list TEXT,
                    tenant_registration_date TEXT,
                    tenant_deposit INTEGER,
                    is_payout_requested INTEGER,
                    ai_score INTEGER,
                    ai_grade TEXT,
                    ai_verdict TEXT,
                    ai_suggested_bid TEXT,
                    ai_report_json TEXT,
                    last_updated TEXT,
                    status_flag TEXT DEFAULT 'NEW'
                )
            """)
            # 기존 DB 호환성: 신규 컬럼 추가 (이미 있으면 무시)
            for col_def in [
                "area_m2 REAL",
                "legal_div_no TEXT",
                "addr_sgg TEXT",
                "addr_emd TEXT",
                "floor INTEGER",
                "area_pyeong REAL",
                "usage TEXT",
                "auction_date TEXT",
                "remarks TEXT",
                "special_rights TEXT",
                "created_at TEXT",
                "ai_model TEXT",
                "bid_history_json TEXT",
                "court_usg_cd TEXT",
                "curst_checked INTEGER DEFAULT 0",
                "curst_summary TEXT",
            ]:
                try:
                    cursor.execute(f"ALTER TABLE auction_items ADD COLUMN {col_def}")
                except sqlite3.OperationalError:
                    pass
            conn.commit()

    def get_existing_item(self, case_number: str) -> Optional[Dict]:
        """사건번호를 기반으로 데이터베이스에 저장된 기존 물건 정보를 반환합니다."""
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM auction_items WHERE case_number = ?", (case_number,))
            row = cursor.fetchone()
            if row:
                item = dict(row)
                # JSON 문자열 역직렬화
                item['rights_list'] = json.loads(item['rights_list']) if item['rights_list'] else []
                item['ai_report_json'] = json.loads(item['ai_report_json']) if item['ai_report_json'] else {}
                return item
        return None

    def upsert_auction_item(self, item: Dict, ai_report: Dict, rights_report: Dict) -> Tuple[str, Optional[int]]:
        """
        수집된 최신 정보를 기반으로 데이터베이스에 저장하거나 업데이트합니다.
        Returns:
            Tuple[str, Optional[int]]: (변경상태 'NEW'|'UPDATED'|'UNCHANGED', 이전 최저가)
        """
        existing = self.get_existing_item(item['case_number'])
        if existing and is_other_court(existing.get('court_name'), item.get('court_name')):
            console.print(f"[yellow]⚠️ 법원 간 사건번호 충돌: {item['case_number']} "
                          f"(기존 {existing.get('court_name')} / 수집 {item.get('court_name')}) — 저장 생략[/yellow]")
            return "SKIPPED", None
        now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        created_at_str = (existing.get('created_at') if existing else None) or now_str
        ai_model_str = ai_report.get('ai_model') or (existing.get('ai_model') if existing else None) or OPENAI_MODEL
        
        status_flag = "NEW"
        prev_min_bid = None
        
        # SQLite INTEGER 상한 (2^63-1) 초과 방지 — 경매 물건 최대 현실 금액 100억 × 10배 여유
        _INT_CAP = 10 ** 13
        def _cap(v): return min(int(v or 0), _INT_CAP)

        # 비정상 파싱(0원) 방지 가드 레일 작동 (DB 적재 데이터 오염 원천 차단)
        appraisal_val = _cap(item['appraisal']) if item['appraisal'] > 0 else _cap(existing['appraisal'] if existing else 0)
        min_bid_val = _cap(item['min_bid']) if item['min_bid'] > 0 else _cap(existing['min_bid'] if existing else 0)

        if existing:
            prev_min_bid = existing['min_bid']
            # 최저가격에 실제로 유효한 변경이 생겼는지 실시간 추적 검사 (단, 수집가가 0원을 가져왔을 때의 노이즈 방어)
            if existing['min_bid'] != min_bid_val and min_bid_val > 0:
                status_flag = "UPDATED"
            else:
                status_flag = "UNCHANGED"

        # 데이터베이스 쓰기 수행
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO auction_items (
                    case_number, location, usage, appraisal, min_bid, prev_min_bid, failed_count,
                    rights_list, tenant_registration_date, tenant_deposit, is_payout_requested,
                    ai_score, ai_grade, ai_verdict, ai_suggested_bid, ai_report_json, last_updated, created_at, ai_model, status_flag,
                    area_m2, area_pyeong, floor, legal_div_no, addr_sgg, addr_emd, auction_date, remarks, special_rights, photo_url, photos,
                    bid_history_json, court_usg_cd, curst_checked, curst_summary, court_name
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(case_number) DO UPDATE SET
                    location=excluded.location,
                    usage=excluded.usage,
                    appraisal=excluded.appraisal,
                    min_bid=excluded.min_bid,
                    prev_min_bid=coalesce(prev_min_bid, auction_items.min_bid),
                    failed_count=excluded.failed_count,
                    rights_list=excluded.rights_list,
                    tenant_registration_date=excluded.tenant_registration_date,
                    tenant_deposit=excluded.tenant_deposit,
                    is_payout_requested=excluded.is_payout_requested,
                    ai_score=excluded.ai_score,
                    ai_grade=excluded.ai_grade,
                    ai_verdict=excluded.ai_verdict,
                    ai_suggested_bid=excluded.ai_suggested_bid,
                    ai_report_json=excluded.ai_report_json,
                    last_updated=excluded.last_updated,
                    created_at=coalesce(auction_items.created_at, excluded.created_at),
                    ai_model=coalesce(excluded.ai_model, auction_items.ai_model),
                    status_flag=?,
                    area_m2=coalesce(nullif(excluded.area_m2, 0), auction_items.area_m2),
                    area_pyeong=coalesce(nullif(excluded.area_pyeong, 0), auction_items.area_pyeong),
                    floor=coalesce(nullif(excluded.floor, 0), auction_items.floor),
                    legal_div_no=coalesce(excluded.legal_div_no, auction_items.legal_div_no),
                    addr_sgg=coalesce(excluded.addr_sgg, auction_items.addr_sgg),
                    addr_emd=coalesce(excluded.addr_emd, auction_items.addr_emd),
                    auction_date=excluded.auction_date,
                    remarks=coalesce(excluded.remarks, auction_items.remarks),
                    special_rights=coalesce(excluded.special_rights, auction_items.special_rights),
                    photo_url=coalesce(nullif(excluded.photo_url, ''), auction_items.photo_url),
                    photos=coalesce(nullif(excluded.photos, '[]'), nullif(excluded.photos, ''), auction_items.photos),
                    bid_history_json=coalesce(nullif(excluded.bid_history_json, ''), nullif(excluded.bid_history_json, '[]'), auction_items.bid_history_json),
                    court_usg_cd=coalesce(nullif(excluded.court_usg_cd, ''), auction_items.court_usg_cd),
                    curst_checked=MAX(COALESCE(auction_items.curst_checked, 0), COALESCE(excluded.curst_checked, 0)),
                    curst_summary=coalesce(nullif(excluded.curst_summary, ''), auction_items.curst_summary),
                    court_name=coalesce(nullif(excluded.court_name, ''), auction_items.court_name)
            """, (
                item['case_number'],
                item['location'],
                item.get('usage', ''),
                appraisal_val,
                min_bid_val,
                _cap(prev_min_bid) if prev_min_bid else min_bid_val,
                int(item['failed_count'] or 0),
                json.dumps(item['rights_list']),
                item['tenant_registration_date'],
                _cap(item['tenant_deposit']),
                1 if item['is_payout_requested'] else 0,
                ai_report.get('score', 85),
                ai_report.get('grade', 'A'),
                ai_report.get('verdict', ''),
                ai_report.get('suggested_bid', ''),
                json.dumps(ai_report),
                now_str,
                created_at_str,
                ai_model_str,
                status_flag,
                item.get('area_m2') or 0.0,
                item.get('area_pyeong') or 0.0,
                item.get('floor') or 0,
                item.get('legal_div_no') or '',
                item.get('addr_sgg') or '',
                item.get('addr_emd') or '',
                item.get('auction_date') or '',
                item.get('remarks') or '',
                item.get('special_rights') or '[]',
                item.get('photo_url') or '',
                item.get('photos') or '[]',
                item.get('bid_history_json') or '[]',
                item.get('court_usg_cd') or '',
                int(item.get('curst_checked') or 0),
                item.get('curst_summary') or '',
                item.get('court_name') or '',
                status_flag,
            ))
            conn.commit()
            
        return status_flag, prev_min_bid


# --- Module 1: Rights Analysis Engine (Rule-based) ---
class RightsAnalysisEngine:
    def __init__(self):
        # 말소기준권리가 될 수 있는 키워드들
        self.malso_keywords = ['근저당', '압류', '가압류', '담보가등기', '경매개시결정']

    def parse_date(self, date_str: str) -> Optional[datetime]:
        """다양한 날짜 형식을 datetime 객체로 변환"""
        if not date_str or date_str == '정보없음':
            return None
        nums = re.sub(r'[^0-9]', '', date_str)
        if len(nums) >= 8:
            try:
                return datetime.strptime(nums[:8], '%Y%m%d')
            except ValueError:
                return None
        return None

    def find_malso_standard(self, rights_list: List[Dict]) -> Optional[datetime]:
        """등기부 현황에서 말소기준권리(가장 빠른 날짜)를 찾음"""
        dates = []
        for r in rights_list:
            name = r.get('name', '')
            if any(k in name for k in self.malso_keywords):
                dt = self.parse_date(r.get('date', ''))
                if dt:
                    dates.append(dt)
        return min(dates) if dates else None

    def analyze_tenant_risk(self, malso_date: datetime, tenant_date: datetime, deposit: int, is_payout_requested: bool,
                            appraisal: int = 0, min_bid: int = 0, failed_count: int = 0) -> Dict:
        """임차인 대항력 및 인수금액 분석"""
        if not malso_date:
            # 말소기준권리 없어도 할인율·유찰 경고는 수행
            _warnings: list = []
            _dr = 0
            if appraisal and appraisal > 0:
                _dr = round((1 - min_bid / appraisal) * 100, 1)
                if _dr >= 70:
                    _warnings.append(f"감정가 대비 {_dr}% 할인 — 지분경매·특수권리·다중유찰 여부 반드시 확인 필요")
            if failed_count >= 5:
                _warnings.append(f"{failed_count}회 유찰 — 시장에서 반복적으로 외면된 물건, 근본 원인 파악 필수")
            if deposit > 0 and not is_payout_requested:
                return {"has_daehang": True, "risk_level": "CRITICAL",
                        "reason": f"말소기준권리 미상이나 선순위 임차보증금 {deposit:,}원 인수 대상입니다.",
                        "estimated_loss": deposit, "malso_standard": "정보없음",
                        "discount_rate": _dr, "failed_count": failed_count, "warnings": _warnings}
            return {"has_daehang": False, "risk_level": "UNKNOWN",
                    "reason": "말소기준권리를 찾을 수 없습니다. 등기정보를 직접 확인하십시오.",
                    "estimated_loss": deposit if deposit > 0 else 0, "malso_standard": "정보없음",
                    "discount_rate": _dr, "failed_count": failed_count, "warnings": _warnings}

        has_daehang = tenant_date < malso_date if tenant_date else False
        risk_level = "SAFE"
        estimated_loss = 0
        reason = ""
        warnings = []

        if has_daehang:
            if not is_payout_requested:
                risk_level = "CRITICAL"
                estimated_loss = deposit
                reason = "대항력 있는 선순위 임차인이 배당요구를 하지 않았습니다. 보증금 전액 인수 위험."
            else:
                risk_level = "WARNING"
                estimated_loss = deposit
                reason = "선순위 임차인이 존재합니다. 미배당 보증금이 발생할 경우 낙찰자가 인수해야 합니다."
        elif not tenant_date:
            risk_level = "SAFE"
            reason = "현황조사서상 대항력 있는 임차인이 확인되지 않습니다(소유자/채무자 점유 추정)."
        else:
            risk_level = "SAFE"
            reason = "후순위 임차인입니다. 말소기준권리 이후 전입으로 대항력이 없어 낙찰 시 권리가 소멸되어 안전합니다."

        # 할인율·유찰횟수 기반 추가 경고 (임차인 안전 여부와 독립적으로 체크)
        discount_rate = 0
        if appraisal and appraisal > 0:
            discount_rate = round((1 - min_bid / appraisal) * 100, 1)
            if discount_rate >= 70:
                warnings.append(f"감정가 대비 {discount_rate}% 할인 — 지분경매·특수권리·다중유찰 여부 반드시 확인 필요")
                if risk_level == "SAFE":
                    risk_level = "WARNING"
                    reason += f" 단, 할인율 {discount_rate}%로 비정상적입니다."

        if failed_count >= 5:
            warnings.append(f"{failed_count}회 유찰 — 시장에서 반복적으로 외면된 물건, 근본 원인 파악 필수")
            if risk_level == "SAFE":
                risk_level = "WARNING"
                reason += f" {failed_count}회 유찰로 특이 사항 확인 필요."

        return {
            "has_daehang": has_daehang,
            "risk_level": risk_level,
            "estimated_loss": estimated_loss,
            "reason": reason,
            "malso_standard": malso_date.strftime('%Y-%m-%d') if malso_date else "정보없음",
            "discount_rate": discount_rate,
            "failed_count": failed_count,
            "warnings": warnings,
        }


def _extract_floor_from_location(loc: str) -> int:
    if not loc:
        return 0
    m_under = re.search(r'(?:제?지하|제지|(?<![가-힣A-Za-z])지|(?<![A-Za-z])[bB])\s*([1-9])\s*(?:층|,|~)', loc)
    if m_under:
        return -int(m_under.group(1))
    if re.search(r'(?:지하도상가|지하상가|지하층|지하\s*도)', loc):
        return -1
    m_ground = re.search(r'(?<!지하)(?<!제지하)(?<!제지)(?<!(?<![가-힣])지)(?<!(?<![A-Za-z])[bB])(?:제)?\s*([1-9][0-9]?)\s*층', loc)
    if m_ground:
        return int(m_ground.group(1))
    return 0


def _infer_usage(loc: str, cur_usage: str = "", flr: int = 0) -> str:
    if cur_usage and cur_usage.strip() not in ("", "기타") and not cur_usage.strip().isdigit():
        return cur_usage.strip()
    loc_s = loc or ""
    loc_lower = loc_s.lower()
    if not flr:
        flr = _extract_floor_from_location(loc_s)
    if any(k in loc_s for k in ["Mercedes-Benz", "BMW", "차대번호", "차종 :", "연식 :"]):
        return "차량/기타"

    # 0-a. 순수 토지 판별 (층/호/동 없는 지번 — '삼성당리' 등 행정지명 오탐 방지)
    has_unit = bool(re.search(r"(?:층|호|동\s+\d)", loc_s))
    if loc_s and not has_unit and not any(k in loc_s for k in ["아파트", "빌라", "오피스텔", "상가", "주택", "타워", "프라자"]):
        if "임야" in loc_s or re.search(r"\b산\s*\d+", loc_s) or re.search(r"\d+(-\d+)?$", loc_s.strip()):
            return "토지/대지"

    # 0. 특수 복지/노유자 시설
    if any(k in loc_s or k in cur_usage for k in ["노유자", "복지시설", "요양시설", "사회복지", "어린이집", "유치원", "노인복지", "피더하우스"]):
        return "노유자복지시설"

    # 1. 단지내 상가 / 상가동 / 대형 상업시설 / 1층 대형 호수·구획 상가 호수
    comm_pre_kw = [
        "단지내상가", "단지상가", "상가동", "제상가동", "근린상가", "지하도상가", "지하상가", "시장",
        "하이브랜드", "리빙관", "나인스에비뉴", "메디타워", "푸리마타워", "불로장생타워", "그랑파사쥬",
        "성남아리스타", "코아루센타시아",
    ]
    if any(k in loc_s for k in comm_pre_kw):
        return "상가/근린시설"

    has_apt_dong = bool(re.search(r"(?:제)?([1-9]\d{2,3})동", loc_s))
    if re.search(r"[가나다라마바사]-\d+호|제?비\d+[가나다]\d+호|\d+-\d+-\d+호", loc_s):
        return "상가/근린시설"
    if flr == 1 and not has_apt_dong:
        m_ho = re.search(r"(?:제)?(?:[가-힣A-Za-z]+)?(1[0-9]{2,3})호", loc_s)
        if m_ho and int(m_ho.group(1)) >= 106:
            return "상가/근린시설"
    if flr <= -2 and not any(k in loc_s for k in ["빌라", "다세대", "연립", "주택"]):
        return "상가/근린시설"

    # 2. 명확한 오피스텔 전용 브랜드 우선 검사 (푸르지오시티·자이엘라 등이 아파트로 오분류되지 않도록)
    offi_kw = ["오피스텔", "아트리움", "리버빌", "오피스", "메종", "르메이에르", "샤르망", "두산위브센티움", "효성해링턴타워", "센트럴푸르지오시티", "푸르지오시티", "자이엘라", "아이파크디어반", "더샵스타파크", "라포르테블랑"]
    if (any(k in loc_s for k in offi_kw) or ("스테이트" in loc_s and "힐스테이트" not in loc_s)) and not any(k in loc_s for k in ["상가", "점포"]):
        return "오피스텔"

    # 3. 명확한 주거용 아파트 우선 검사 (상가·빌라 오분류 방지)
    villa_kw = ["빌라", "다세대", "연립", "맨션", "하이츠", "빌리지", "주택", "하우스", "캐슬빌", "아트빌", "그린빌", "스카이빌", "드림빌", "청구빌", "현대빌", "삼성빌", "샤인빌", "블루빌", "스위트빌", "리즈빌", "아인스빌", "토브하우스", "하우징"]
    is_villa_name = any(k in loc_s for k in villa_kw)

    apt_kw = [
        "아파트", "단지", "마을", "한라비발디", "비발디", "센트럴파크", "푸르지오", "자이", "래미안",
        "힐스테이트", "아이파크", "더샵", "롯데캐슬", "이편한세상", "e편한세상", "e편한", "이편한", "이-편한",
        "아크로", "데시앙", "센트레빌", "위브", "해링턴", "꿈에그린", "포레나", "호반베르디움", "호반",
        "베르디움", "우미린", "중흥에스클래스", "반도유보라", "유보라", "한양수자인", "수자인", "화성파크드림", "파크드림",
        "주공", "현대", "우성", "삼성래미안", "한양", "벽산", "동아", "대림", "대우", "쌍용", "삼익", "선경",
        "한신", "극동", "경남", "동부", "금호", "코오롱", "신동아", "성원", "건영", "풍림", "삼환", "두산",
        "엘지", "청구", "미도", "진주", "시영", "그랑빌", "파크뷰", "리버파크", "트리지움", "엘스", "리센츠",
        "헬리오시티", "파크리오",
    ]
    apt_secondary_kw = ["센트럴", "파크", "포레", "스카이뷰"]
    if flr >= 0 and not is_villa_name and not any(k in loc_s for k in ["상가", "점포"]):
        if any(k in loc_s for k in apt_kw):
            return "아파트"
        if any(k in loc_s for k in apt_secondary_kw) and (has_apt_dong or flr >= 5):
            return "아파트"

    if is_villa_name and not any(k in loc_s for k in ["상가", "점포", "피더하우스", "노유자", "복지"]):
        return "다세대/빌라"

    # 4. 명확한 상업용 시설 검사
    comm_kw = ["상가", "근린", "지식산업", "프라자", "플라자", "에이스하이테크", "테크노", "비즈타워", "몰", "마켓", "스퀘어", "아케이드", "에스케이브이", "sk v1", "점포", "판매시설"]
    if any(k in loc_lower for k in comm_kw):
        return "상가/근린시설"

    # 5. 동·층 휴리스틱 (101동~ + 6층 이상 또는 7층 이상 공동주택 → 아파트)
    if has_apt_dong and flr >= 6 and not is_villa_name:
        return "아파트"
    if flr >= 7 and "호" in loc_s and not is_villa_name:
        return "아파트"
    if "층" in loc_s and "호" in loc_s:
        return "다세대/빌라"
    if "임야" in loc_s or re.search(r"\b산\s*\d+", loc_s) or ("층" not in loc_s and "호" not in loc_s and re.search(r"\d+(-\d+)?$", loc_s.strip())):
        return "토지/대지"
    return "기타"


_DXDY_RSLT_LABELS = {
    "000": "매각준비",
    "001": "매각(낙찰)",
    "002": "유찰",
    "003": "매각허가결정",
    "004": "차순위매각허가",
    "005": "매각불허가",
    "006": "차순위불허가",
    "007": "기한변경",
    "008": "추후지정",
    "009": "대금납부",
    "010": "대금미납",
    "011": "기한후납부",
    "012": "상계허가",
    "013": "진행",
    "014": "기일변경",
    "015": "배당종결",
    "016": "배당불가",
    "017": "매각허가취소",
    "018": "차순위허가취소",
}


def parse_court_bid_history(dxdy_lst: list) -> list:
    """
    대법원 gdsDspslDxdyLst(실제 기일내역)에서 회차별 매각기일·유찰·낙찰·매각허가취소·기일변경 이력을
    시간순으로 구조화한다.
    """
    if not dxdy_lst or not isinstance(dxdy_lst, list):
        return []

    # 매각결정기일(02) 중 매각허가취소(017/018)·매각불허가(005/006)·미납(010) 이벤트 인덱스화
    sorted_rows = sorted(
        [d for d in dxdy_lst if isinstance(d, dict) and (d.get("dxdyYmd") or "")],
        key=lambda d: (str(d.get("dxdyYmd") or ""), str(d.get("auctnDxdyKndCd") or "")),
    )

    events = []
    round_num = 0
    for idx, d in enumerate(sorted_rows):
        knd = str(d.get("auctnDxdyKndCd") or "")
        rslt = str(d.get("auctnDxdyRsltCd") or "")
        stat = str(d.get("auctnDxdyGdsStatCd") or "")
        ymd = str(d.get("dxdyYmd") or "")
        prc = int(d.get("tsLwsDspslPrc") or 0)

        if knd == "01":
            round_num += 1
            if rslt in ("002", "유찰"):
                status = "유찰"
                ev_type = "FAILED"
            elif rslt == "001":
                # 후속 매각결정기일에서 허가취소(017/018) 또는 불허가(005/006)가 있었는지 확인
                cancel_note = ""
                for nxt in sorted_rows[idx + 1:]:
                    nk = str(nxt.get("auctnDxdyKndCd") or "")
                    nr = str(nxt.get("auctnDxdyRsltCd") or "")
                    if nk == "01":
                        break
                    if nr in ("017", "018"):
                        cancel_note = f"{nxt.get('dxdyYmd', '')[:8]} 매각허가취소"
                        break
                    if nr in ("005", "006"):
                        cancel_note = f"{nxt.get('dxdyYmd', '')[:8]} 매각불허가"
                        break
                    if nr == "010":
                        cancel_note = f"{nxt.get('dxdyYmd', '')[:8]} 대금미납"
                        break
                if cancel_note:
                    status = "매각 → 허가취소" if "취소" in cancel_note else ("매각 → 불허가" if "불허가" in cancel_note else "매각 → 대금미납")
                    ev_type = "CANCELLED"
                else:
                    status = "매각(낙찰)"
                    ev_type = "SOLD"
                events.append({
                    "round": round_num,
                    "date": ymd,
                    "min_price": prc,
                    "status": status,
                    "event_type": ev_type,
                    "note": cancel_note,
                })
                continue
            elif rslt in ("007", "014"):
                status = _DXDY_RSLT_LABELS.get(rslt, "기일변경")
                ev_type = "CHANGED"
            elif stat == "00" or not rslt:
                status = "현재 진행"
                ev_type = "CURRENT"
            else:
                status = _DXDY_RSLT_LABELS.get(rslt, rslt or "진행")
                ev_type = "OTHER"

            events.append({
                "round": round_num,
                "date": ymd,
                "min_price": prc,
                "status": status,
                "event_type": ev_type,
                "note": "",
            })
        elif knd == "02" and rslt in ("017", "018", "005", "006") and not any(e.get("event_type") == "CANCELLED" and e.get("date", "")[:6] == ymd[:6] for e in events):
            # 단독 취소/불허가 결정이 매각기일 매각(001)과 짝지어지지 않은 예외 케이스 보존
            events.append({
                "round": round_num or 1,
                "date": ymd,
                "min_price": 0,
                "status": _DXDY_RSLT_LABELS.get(rslt, "매각허가취소"),
                "event_type": "CANCELLED",
                "note": "매각결정기일 결과",
            })

    return events


def parse_court_dxdy_dts_lst(dlt_dxdy_dts_lst: list, fallback_events: list | None = None) -> list:
    """
    대법원 사건상세조회 기일내역(/pgj/pgj15A/selectCsDtlDxdyDts.on -> dlt_dxdyDtsLst)을 파싱한다.
    gdsDspslDxdyLst에서 누락되는 '변경(기일변경·연기)' 행을 회차에 그대로 포함하며,
    fallback_events에 'CANCELLED'(매각허가취소) 이력이 있으면 해당 날짜 행에 병합 보존한다.
    """
    if not dlt_dxdy_dts_lst or not isinstance(dlt_dxdy_dts_lst, list):
        return fallback_events or []

    cancel_by_ymd = {}
    for fe in (fallback_events or []):
        if isinstance(fe, dict) and fe.get("event_type") == "CANCELLED":
            ymd_k = re.sub(r"[^0-9]", "", str(fe.get("date") or ""))[:8]
            if ymd_k:
                cancel_by_ymd[ymd_k] = fe

    bidding_rows = [
        d for d in dlt_dxdy_dts_lst
        if isinstance(d, dict) and "매각기일" in str(d.get("auctnDxdyKndNm") or "")
    ]
    if not bidding_rows:
        return fallback_events or []

    events = []
    for idx, d in enumerate(bidding_rows, 1):
        time_raw = str(d.get("dxdyTime") or "")
        ymd = re.sub(r"[^0-9]", "", time_raw)[:8]
        prc_raw = re.sub(r"[^0-9]", "", str(d.get("tsLwsDspslPrc") or ""))
        prc = int(prc_raw) if prc_raw else 0
        rslt = str(d.get("dxdyRslt") or "").strip()

        if ymd in cancel_by_ymd:
            fe = cancel_by_ymd[ymd]
            events.append({
                "round": idx,
                "date": ymd,
                "min_price": prc or int(fe.get("min_price") or 0),
                "status": fe.get("status") or "매각 → 허가취소",
                "event_type": "CANCELLED",
                "note": fe.get("note") or "",
            })
            continue

        if "유찰" in rslt:
            status, ev_type = "유찰", "FAILED"
        elif "변경" in rslt or "연기" in rslt:
            status, ev_type = "기일변경", "CHANGED"
        elif "매각" in rslt or "낙찰" in rslt:
            status, ev_type = "매각(낙찰)", "SOLD"
        elif not rslt:
            status, ev_type = "현재 진행", "CURRENT"
        else:
            status, ev_type = rslt, "OTHER"

        events.append({
            "round": idx,
            "date": ymd,
            "min_price": prc,
            "status": status,
            "event_type": ev_type,
            "note": "",
        })

    return events


# --- Module 2: Real Data Auction Crawler (Playwright with Advanced Navigation Flow) ---
class AuctionCrawler:
    def __init__(self, headless: bool = True):
        self.headless = headless

    async def _scrape_detail_page(self, detail_page: Page) -> Dict:
        """물건 상세정보 페이지(새 창) 내부에서 등기 현황 및 임차인 세부 정보를 직접 수집합니다."""
        rights_list = []
        tenant_registration_date = ""
        tenant_deposit = 0
        is_payout_requested = False

        try:
            # 상세 페이지가 완전히 빌드되어 동적 바인딩을 완료할 때까지 대기
            await detail_page.wait_for_load_state("domcontentloaded", timeout=15000)
            await detail_page.wait_for_timeout(2000)
            
            # 법원 상세 페이지 내부 실제 테이블 스캔
            tables = await detail_page.query_selector_all("table.Ltbl_list, table.Ltbl_dt, table, tr")
            for row in tables:
                try:
                    row_text = await row.inner_text()
                    if not row_text.strip():
                        continue
                    
                    # --- 1. 임차인 정보 수집 ---
                    if any(x in row_text for x in ["임차인", "대항력", "전입", "전입일", "사업자등록", "사업자"]):
                        date_match = re.search(r'(\d{4}[./-]\d{2}[./-]\d{2})', row_text)
                        if date_match:
                            tenant_registration_date = date_match.group(1).replace('-', '.').replace('/', '.')
                    
                    # 보증금 액수 추출
                    if any(x in row_text for x in ["보증금", "임차보증금", "전세보증금", "전세금"]):
                        price_matches = re.findall(r'([0-9,]+)\s*원', row_text)
                        if price_matches:
                            numeric_deposit = int(price_matches[0].replace(',', ''))
                            if numeric_deposit > tenant_deposit:
                                tenant_deposit = numeric_deposit
                    
                    # 배당요구 여부 판정
                    if "배당요구" in row_text or "배당" in row_text:
                        if any(x in row_text for x in ["요구", "배당요구일"]) and not any(x in row_text for x in ["않음", "배당무", "미요구"]):
                            is_payout_requested = True
                            
                    # --- 2. 등기부 권리 분석 (말소기준 권리 추출용) ---
                    for keyword in ['근저당', '압류', '가압류', '담보가등기', '경매개시결정', '저당']:
                        if keyword in row_text:
                            date_match = re.search(r'(\d{4}[./-]\d{2}[./-]\d{2})', row_text)
                            if date_match:
                                rights_list.append({
                                    "name": keyword,
                                    "date": date_match.group(1).replace('-', '.').replace('/', '.')
                                })
                                break
                except Exception:
                    pass
                    
        except Exception as e:
            console.print(f"[dim yellow]⚠️ 상세 페이지 세부 파싱 중 일부 유실 발생: {e}[/dim yellow]")

        return {
            "rights_list": rights_list,
            "tenant_registration_date": tenant_registration_date,
            "tenant_deposit": tenant_deposit,
            "is_payout_requested": is_payout_requested
        }

    @staticmethod
    def _verify_detail_cs_no(raw_detail: dict, expected_cs_no: str) -> tuple[bool, str]:
        """P0-1: 상세 응답(csBaseInfo.csNo 또는 csPicLst[0].csNo)이 요청 사건번호와 일치하는지 검증한다."""
        if not raw_detail or not isinstance(raw_detail, dict):
            return True, ""
        dma = (raw_detail.get('data') or {}).get('dma_result') or {}
        if not isinstance(dma, dict) or not dma:
            return True, ""
        resp_cs = str((dma.get('csBaseInfo') or {}).get('csNo') or '').strip()
        if not resp_cs:
            pics = dma.get('csPicLst') or []
            if pics and isinstance(pics[0], dict):
                resp_cs = str(pics[0].get('csNo') or '').strip()
        if expected_cs_no and resp_cs and resp_cs != expected_cs_no:
            return False, resp_cs
        return True, resp_cs

    def _parse_detail_json(self, raw: dict, raw_curst: dict = None, debug_dump_path: str = "", expected_cs_no: str = "") -> dict:
        """selectAuctnCsSrchRslt.on 및 selectCurstExmndc.on(현황조사서) 응답에서 권리관계·임차인 정보를 추출한다."""
        rights_list = []
        tenant_registration_date = ""
        tenant_deposit = 0
        is_payout_requested = False
        tenants_list = []
        auction_date = ""
        remarks = ""

        try:
            dma = (raw.get('data') or {}).get('dma_result') or {}
            gds = dma.get('dspslGdsDxdyInfo') or {}
            if not gds:
                dts_lst = dma.get('dspslGdsDtsLst') or []
                if dts_lst and isinstance(dts_lst[0], dict):
                    gds = dts_lst[0]
            auction_date = gds.get('dspslDxdyYmd') or ""

            # ── 비고란 및 매각조건 수집 (매각물건명세서 비고) ──
            remarks_parts = []
            if gds.get('gdsSpcfcRmk'):
                remarks_parts.append(f"[매각물건명세서 비고]\n{gds['gdsSpcfcRmk'].strip()}")
            if gds.get('dspslGdsRmk'):
                remarks_parts.append(f"[매각조건 비고]\n{gds['dspslGdsRmk'].strip()}")
            if gds.get('sprfcExstcDts'):
                remarks_parts.append(f"[지상권 관련 내역]\n{gds['sprfcExstcDts'].strip()}")
            if gds.get('ndstrcRghCtt'):
                remarks_parts.append(f"[소멸되지 않는 권리]\n{gds['ndstrcRghCtt'].strip()}")
            if gds.get('tprtyRnkHypthcStngDts'):
                remarks_parts.append(f"[매각물건명세서 을구/최선순위설정]\n{gds['tprtyRnkHypthcStngDts'].strip()}")

            cs_nm = (dma.get('csBaseInfo') or {}).get('csNm', '')
            if '지분' in cs_nm:
                remarks_parts.append(f"[사건구분]\n{cs_nm.strip()}")

            # 물건목록 지분내역 수집
            obj_list_early = dma.get('gdsDspslObjctLst') or []
            share_lines = []
            for obj_e in obj_list_early:
                if isinstance(obj_e, dict):
                    stk = (obj_e.get('dspslStkCtt') or '').strip()
                    if stk:
                        share_lines.append(stk)
                    elif obj_e.get('dspslStkNmrtVal') and obj_e.get('dspslStkDnmnVal') and int(obj_e['dspslStkDnmnVal']) > 0:
                        share_lines.append(f"지분 {obj_e['dspslStkNmrtVal']}/{obj_e['dspslStkDnmnVal']}")
            if share_lines:
                remarks_parts.append("[지분매각 내역]\n" + "\n".join(share_lines))

            # ── 기일내역 파싱 (유찰 횟수 및 최신 예정 기일 최저가 산출) ──
            dxdy_lst = dma.get('gdsDspslDxdyLst') or []
            bid_history_parsed = parse_court_bid_history(dxdy_lst)
            court_usg_cd = str(gds.get('auctnGdsUsgCd') or '').strip()
            court_name_parsed = str(gds.get('cortSptNm') or gds.get('cortOfcNm') or '').strip()
            curst_checked = 0
            curst_summary_parts = []
            failed_count_parsed = None
            min_bid_parsed = None
            prev_min_bid_parsed = None

            if dxdy_lst and isinstance(dxdy_lst, list):
                bidding_days = [
                    d for d in dxdy_lst
                    if isinstance(d, dict) and (d.get('auctnDxdyKndCd') == '01' or (d.get('tsLwsDspslPrc') or 0) > 0)
                ]
                if bidding_days:
                    # 1. 유찰 횟수: auctnDxdyRsltCd == '002' 또는 결과 텍스트 '유찰'
                    failed_items = [
                        d for d in bidding_days
                        if d.get('auctnDxdyRsltCd') in ('002', '유찰') or '유찰' in str(d.get('auctnDxdyRsltCd') or '')
                    ]
                    failed_count_parsed = len(failed_items)

                    # 2. 예정 기일 및 최저가: auctnDxdyGdsStatCd == '00' 또는 결과 미정
                    upcoming_items = [
                        d for d in bidding_days
                        if (d.get('auctnDxdyGdsStatCd') == '00' or not d.get('auctnDxdyRsltCd')) and (d.get('tsLwsDspslPrc') or 0) > 0
                    ]
                    if upcoming_items:
                        target_day = upcoming_items[0]
                        min_bid_parsed = int(target_day['tsLwsDspslPrc'])
                        if target_day.get('dxdyYmd'):
                            auction_date = str(target_day['dxdyYmd'])
                        target_idx = bidding_days.index(target_day)
                        if target_idx > 0 and (bidding_days[target_idx - 1].get('tsLwsDspslPrc') or 0) > 0:
                            prev_min_bid_parsed = int(bidding_days[target_idx - 1]['tsLwsDspslPrc'])
                    else:
                        last_day = bidding_days[-1]
                        min_bid_parsed = int(last_day.get('tsLwsDspslPrc') or 0)
                        if last_day.get('dxdyYmd'):
                            auction_date = str(last_day['dxdyYmd'])
                        if len(bidding_days) > 1 and (bidding_days[-2].get('tsLwsDspslPrc') or 0) > 0:
                            prev_min_bid_parsed = int(bidding_days[-2]['tsLwsDspslPrc'])

            # 디버그 덤프: --debug-dump 플래그 시 dma_result 전체를 파일로 저장
            if debug_dump_path and dma:
                try:
                    with open(debug_dump_path, 'w', encoding='utf-8') as _f:
                        json.dump({"dma_keys": list(dma.keys()), "gds_keys": list(gds.keys()),
                                   "dma_result": dma}, _f, ensure_ascii=False, indent=2)
                    console.print(f"[dim]💾 API 응답 덤프 저장: {debug_dump_path}[/dim]")
                except Exception:
                    pass

            # ── 권리관계: tprtyRnkHypthcStngDts 전체 텍스트 스캔 ──────────
            hyp_text = gds.get('tprtyRnkHypthcStngDts') or ''
            if hyp_text:
                RIGHTS_KW = [
                    '소유권이전청구권가등기', '담보가등기', '가등기',
                    '주택임차권등기', '주택임차권', '상가임차권등기', '상가임차권', '임차권등기', '임차권',
                    '처분금지가처분', '가처분',
                    '근저당권', '근저당', '저당권', '저당',
                    '가압류', '압류',
                    '강제경매개시결정', '임의경매개시결정', '경매개시결정', '경매개시',
                    '전세권', '지상권'
                ]
                DATE_RE = re.compile(r'(\d{4})[./](\d{1,2})[./](\d{1,2})|(\d{4})(\d{2})(\d{2})')

                # 개행 기준 분리 후 각 세그먼트에서 날짜+키워드 추출
                segments = [s.strip() for s in re.split(r'[\r\n]+', hyp_text) if s.strip()]
                if len(segments) <= 1:
                    kw_alt = '|'.join(re.escape(k) for k in RIGHTS_KW)
                    date_p = r'\d{4}[./]\d{1,2}[./]\d{1,2}|\d{8}'
                    seen = set()
                    for pat in [f'({kw_alt})(?:[^\\d]{{0,20}})({date_p})',
                                f'({date_p})(?:[^가-힣]{{0,20}})({kw_alt})']:
                        for m2 in re.finditer(pat, hyp_text):
                            g = m2.groups()
                            if re.match(kw_alt, g[0]):
                                kw_found, date_raw = g[0], g[1]
                            else:
                                date_raw, kw_found = g[0], g[1]
                            nums = re.sub(r'[^0-9]', '', date_raw)
                            if len(nums) < 8:
                                continue
                            date_str = f"{nums[:4]}.{nums[4:6]}.{nums[6:8]}"
                            key = f"{kw_found}_{date_str}"
                            if key not in seen:
                                seen.add(key)
                                rights_list.append({"name": kw_found, "date": date_str})
                else:
                    seen = set()
                    for seg in segments:
                        dm = DATE_RE.search(seg)
                        if not dm:
                            continue
                        if dm.group(1):
                            y, mo, d = dm.group(1), dm.group(2).zfill(2), dm.group(3).zfill(2)
                        else:
                            y, mo, d = dm.group(4), dm.group(5), dm.group(6)
                        date_str = f"{y}.{mo}.{d}"
                        for kw in RIGHTS_KW:
                            if kw in seg:
                                key = f"{kw}_{date_str}"
                                if key not in seen:
                                    seen.add(key)
                                    rights_list.append({"name": kw, "date": date_str})
                                break
                                if key not in seen:
                                    seen.add(key)
                                    rights_list.append({"name": kw, "date": date_str})
                                break

            # ── 경매개시결정: dstrtDemnInfo ───────────────────────────────
            for dstrt in (dma.get('dstrtDemnInfo') or []):
                ymd = dstrt.get('dstrtDemnLstprdYmd') or ''
                if len(ymd) == 8:
                    date_str = f"{ymd[:4]}.{ymd[4:6]}.{ymd[6:]}"
                    if not any(r['name'] == '경매개시결정' and r['date'] == date_str for r in rights_list):
                        rights_list.append({"name": "경매개시결정", "date": date_str})

            # ── 임차인 정보: 1순위 현황조사서(raw_curst) 파싱 ─────────────────────────
            dates_found = []
            if raw_curst:
                try:
                    c_data = (raw_curst.get('data') or {})
                    mng_inf = c_data.get('dma_curstExmnMngInf') or {}
                    rlet_lst = c_data.get('dlt_ordTsRlet') or []
                    if mng_inf.get('userCsNo') or rlet_lst:
                        curst_checked = 1
                    for rl in rlet_lst:
                        if isinstance(rl, dict):
                            poss_txt = re.sub(r'<br\s*/?>', ' ', str(rl.get('gdsPossCtt') or '')).strip()
                            poss_txt = re.sub(r'\s+', ' ', poss_txt)
                            if poss_txt and poss_txt not in curst_summary_parts:
                                curst_summary_parts.append(poss_txt)
                    pr_txt = re.sub(r'<br\s*/?>', ' ', str(mng_inf.get('printRltnDts') or '')).strip()
                    pr_txt = re.sub(r'\s+', ' ', pr_txt)
                    if pr_txt and pr_txt not in curst_summary_parts:
                        curst_summary_parts.append(pr_txt)
                    leases = c_data.get('dlt_ordTsLserLtn') or []
                    for l in leases:
                        if not isinstance(l, dict):
                            continue
                        name = (l.get('intrpsNm') or '').strip()
                        move_in_raw = (l.get('mvinDtlCtt') or '').strip()
                        dep_raw = (l.get('lesDposDts') or '').strip()
                        monthly_raw = (l.get('mmrntAmtDts') or '').strip()
                        fixed_raw = (l.get('rgstryCrtcpCfmtnCtt') or '').strip()
                        room = (l.get('bldDtlDts') or '').strip()
                        poss = (l.get('gdsPossCtt') or '').strip()

                        # 전입일자 정규화 YYYY.MM.DD
                        norm_move_in = ""
                        if move_in_raw:
                            dm = re.search(r'(\d{4})[./-](\d{1,2})[./-](\d{1,2})', move_in_raw)
                            if dm:
                                norm_move_in = f"{dm.group(1)}.{dm.group(2).zfill(2)}.{dm.group(3).zfill(2)}"
                                dates_found.append(norm_move_in)

                        # 보증금 정수 변환
                        dep_num = 0
                        if dep_raw:
                            num_matches = re.findall(r'[\d,]+', dep_raw)
                            for nm in num_matches:
                                try:
                                    v = int(nm.replace(',', ''))
                                    if v > dep_num:
                                        dep_num = v
                                except Exception:
                                    pass
                        # 배당요구 여부
                        tenant_payout = any(k in poss or k in fixed_raw for k in ('배당요구', '배당신청', '배당요구일'))
                        if tenant_payout:
                            is_payout_requested = True

                        tenants_list.append({
                            "name": name,
                            "move_in_date": norm_move_in or move_in_raw,
                            "deposit": dep_num if dep_num > 0 else (dep_raw or "미상"),
                            "monthly_rent": monthly_raw or "",
                            "fixed_date": fixed_raw or "",
                            "room": room,
                            "is_payout_requested": tenant_payout,
                        })

                    if dates_found:
                        dates_found.sort()
                        tenant_registration_date = dates_found[0]

                    # 선순위 임차인 보증금 합산 (말소기준권리보다 빠른 임차인들의 보증금 총합)
                    malso_kw = ['담보가등기', '근저당', '가압류', '경매개시결정', '경매개시', '압류', '저당']
                    malso_dates = [r['date'].replace('.', '').replace('-', '') for r in rights_list if any(k in r.get('name', '') for k in malso_kw) and r.get('date')]
                    earliest_malso = min(malso_dates) if malso_dates else ""

                    senior_deposit_sum = 0
                    total_deposit_sum = 0
                    for t in tenants_list:
                        d = t.get('deposit')
                        d_val = d if isinstance(d, int) else 0
                        total_deposit_sum += d_val
                        t_clean = (t.get('move_in_date') or '').replace('.', '').replace('-', '')
                        if not earliest_malso or (t_clean and t_clean < earliest_malso):
                            senior_deposit_sum += d_val

                    # 선순위 임차보증금 합산액 우선 반영 (없을 시 전체 보증금 합산액)
                    tenant_deposit = senior_deposit_sum if senior_deposit_sum > 0 else total_deposit_sum
                except Exception as e_curst:
                    console.print(f"[dim yellow]⚠️ 현황조사서 임차인 파싱 예외: {e_curst}[/dim yellow]")

            # 2순위: dma 내부 키 탐색 (raw_curst에서 임차인이 없었던 경우 fallback)
            if not tenant_registration_date:
                TENANT_KEYS = ('lseeInfo', 'tnntInfo', 'lseeStusInfo', 'tenantInfo',
                               'lseeCntnInfo', 'tnntCntnInfo', 'lseeDtlInfo')
                DATE_FIELDS = ('mvInYmd', 'entnYmd', 'rgstnYmd', 'mvnYmd',
                               'lseRgstnYmd', 'jmInDt', 'tnntRgstnYmd', 'entnDt')
                DEP_FIELDS  = ('lseDposAmt', 'posAmt', 'dposAmt', 'chrtgrAmt', 'tnntDposAmt')
                SKIP_KEYS   = {'dspslGdsDxdyInfo', 'csBaseInfo', 'dstrtDemnInfo'}

                tenant_candidates: list = []
                for tk in TENANT_KEYS:
                    v = dma.get(tk)
                    if not v:
                        continue
                    if isinstance(v, dict):
                        tenant_candidates = [v]; break
                    if isinstance(v, list) and v:
                        tenant_candidates = v; break

                if not tenant_candidates:
                    for k, v in dma.items():
                        if k in SKIP_KEYS:
                            continue
                        rows = [v] if isinstance(v, dict) else (v if isinstance(v, list) else [])
                        for row in rows:
                            if isinstance(row, dict) and any(row.get(f) for f in DATE_FIELDS):
                                tenant_candidates.append(row)

                for t in tenant_candidates:
                    if not isinstance(t, dict):
                        continue
                    ymd_raw = next((t.get(f) for f in DATE_FIELDS if t.get(f)), '') or ''
                    if ymd_raw:
                        nums = re.sub(r'[^0-9]', '', str(ymd_raw))
                        if len(nums) >= 8:
                            tenant_registration_date = f"{nums[:4]}.{nums[4:6]}.{nums[6:8]}"
                    for df in DEP_FIELDS:
                        raw_dep = t.get(df)
                        if raw_dep:
                            try:
                                dep_val = int(str(raw_dep).replace(',', ''))
                                if dep_val > tenant_deposit:
                                    tenant_deposit = dep_val
                            except Exception:
                                pass
                    if t.get('dvdndDmndYn') in ('Y', 'y') or t.get('dvdndDmndDt'):
                        is_payout_requested = True

        except Exception:
            pass

        # ── 면적 + 층수 + 법정동 코드 (gdsDspslObjctLst) ────────────────
        area_m2 = 0.0
        floor = 0
        legal_div_no = ""
        addr_sgg = ""
        addr_emd = ""
        try:
            dma2 = (raw.get('data') or {}).get('dma_result', {})
            obj_list = dma2.get('gdsDspslObjctLst') or []
            for obj in obj_list:
                if not isinstance(obj, dict):
                    continue
                # 면적 ('3층 40.606㎡\n4층 42.2713㎡' 등에서 층수 숫자 오파싱 방지)
                ar_str = str(obj.get('objctArDts') or '')
                m2_vals = [float(x.replace(',', '')) for x in re.findall(r'([\d,]+\.?\d*)\s*(?:㎡|m²)', ar_str)]
                if m2_vals:
                    area_m2 += sum(m2_vals)
                elif re.fullmatch(r'[\d,.]+', ar_str.strip()):
                    area_m2 += float(ar_str.strip().replace(',', ''))
                # 층수 — flrNo 또는 objctFlrNo
                for fk in ('flrNo', 'objctFlrNo', 'gdsFlrNo', 'floorNo'):
                    fv = obj.get(fk)
                    if fv:
                        try:
                            floor = int(str(fv).strip())
                        except ValueError:
                            pass
                        break
                # 법정동
                if not legal_div_no:
                    sd  = str(obj.get('rprsAdongSdCd')  or '').zfill(2)
                    sgg = str(obj.get('rprsAdongSggCd') or '').zfill(3)
                    emd = str(obj.get('rprsAdongEmdCd') or '').zfill(3)
                    ri  = str(obj.get('rprsAdongRiCd')  or '').zfill(2)
                    if sd and sgg and emd:
                        legal_div_no = sd + sgg + emd + ri
                    addr_sgg = str(obj.get('adongSggNm') or '')
                    addr_emd = str(obj.get('adongEmdNm') or '')

            # sprfcExstcDts 텍스트에서 면적 보완 (objctArDts 실패 시)
            if area_m2 == 0.0:
                sprfc = str((dma2.get('dspslGdsDxdyInfo') or {}).get('sprfcExstcDts') or '')
                m2 = re.search(r'([\d,]+\.?\d*)\s*㎡', sprfc)
                if m2:
                    area_m2 = float(m2.group(1).replace(',', ''))
        except Exception:
            pass

        area_pyeong = round(area_m2 / 3.305785, 1) if area_m2 > 0 else 0.0

        # 임차인 목록 상세 비고란 통합
        if tenants_list:
            t_lines = []
            for t in tenants_list:
                dep_str = f"{t.get('deposit'):,}원" if isinstance(t.get('deposit'), int) and t.get('deposit') > 0 else str(t.get('deposit') or '미상')
                payout_str = "배당요구 신청" if t.get('is_payout_requested') else "배당요구 없음"
                t_lines.append(f"- {t.get('name', '미상')}: 전입 {t.get('move_in_date') or '미상'}, 보증금 {dep_str}, 확정 {t.get('fixed_date') or '미상'}, {payout_str} ({t.get('room') or ''})")
            remarks_parts.append("[임차인 현황]\n" + "\n".join(t_lines))

        remarks = "\n\n".join(remarks_parts)

        # 비고란/을구 텍스트 기반 임차보증금 폴백 (임차권등기 보증금 누락 방어)
        if tenant_deposit == 0:
            all_text_search = f"{hyp_text} {remarks}"
            m_dep = re.search(r'(?:보증금|임차보증금)[^\d]{0,15}(\d+(?:\.\d+)?억(?:\s*\d+만)?|\d+만|\d{1,3}(?:,\d{3})+)\s*원?', all_text_search)
            if not m_dep:
                m_dep = re.search(r'(?:주택임차권등기|상가임차권등기|임차권등기|주택임차권|상가임차권|임차권)[^\n()]{0,35}\([^\d]{0,10}(\d+(?:\.\d+)?억(?:\s*\d+만)?|\d+만|\d{1,3}(?:,\d{3})+)\s*원?\)', all_text_search)
            if m_dep:
                amt_str = m_dep.group(1)
                val = 0
                if "억" in amt_str and "만" in amt_str:
                    m_v = re.search(r"(\d+(?:\.\d+)?)억\s*(\d+)만", amt_str)
                    if m_v: val = int(float(m_v.group(1)) * 100000000 + int(m_v.group(2)) * 10000)
                elif "억" in amt_str:
                    m_v = re.search(r"(\d+(?:\.\d+)?)억", amt_str)
                    if m_v: val = int(float(m_v.group(1)) * 100000000)
                elif "만" in amt_str:
                    m_v = re.search(r"(\d+)만", amt_str)
                    if m_v: val = int(m_v.group(1)) * 10000
                elif "," in amt_str:
                    clean_s = amt_str.replace(",", "")
                    if clean_s.isdigit(): val = int(clean_s)
                if val > 0:
                    tenant_deposit = val

        is_share_case = ('지분' in cs_nm or any(k in remarks for k in ['지분', '공유지분']))
        special_rights = extract_special_rights(
            remarks=remarks,
            rights_list=rights_list,
            dspsl_objects=obj_list,
            is_share=is_share_case
        )

        # ── 실제 물건 감정평가서/현황 사진 파싱 및 로컬 파일 저장 (csPicLst 최대 10장) ──
        photo_url = ""
        photos = []
        try:
            cs_pic_lst = dma.get('csPicLst') or []
            if not cs_pic_lst:
                cs_pic_lst = dma2.get('csPicLst') or []
            if cs_pic_lst and isinstance(cs_pic_lst, list):
                for p_item in cs_pic_lst[:10]:
                    if not isinstance(p_item, dict):
                        continue
                    b64_str = (p_item.get('picFile') or '').strip()
                    # P0-1: 사진 파일명은 응답 csNo가 아니라 요청 사건번호(expected_cs_no) 기준으로 생성
                    cs_no_val = expected_cs_no or str(p_item.get('csNo') or '')
                    p_seq = str(p_item.get('cortAuctnPicSeq') or len(photos) + 1)
                    
                    if b64_str and len(b64_str) > 100:
                        clean_cs = re.sub(r'[^0-9a-zA-Z가-힣]', '_', cs_no_val) or "unknown"
                        filename = f"{clean_cs}_{p_seq}.jpg"
                        
                        base_d = os.path.dirname(os.path.abspath(__file__))
                        dir1 = os.path.join(base_d, "attachments", "photos")
                        dir2 = os.path.join(base_d, "frontend", "public", "photos")
                        os.makedirs(dir1, exist_ok=True)
                        os.makedirs(dir2, exist_ok=True)
                        
                        try:
                            img_b = base64.b64decode(b64_str)
                            with open(os.path.join(dir1, filename), 'wb') as f_img:
                                f_img.write(img_b)
                            with open(os.path.join(dir2, filename), 'wb') as f_img:
                                f_img.write(img_b)
                            saved_path = f"/photos/{filename}"
                            photos.append(saved_path)
                            if not photo_url:
                                photo_url = saved_path
                        except Exception:
                            pass
                    elif p_item.get('picFileUrl') and p_item.get('picTitlNm'):
                        ext_url = f"https://www.courtauction.go.kr{p_item['picFileUrl']}{p_item['picTitlNm']}"
                        photos.append(ext_url)
                        if not photo_url:
                            photo_url = ext_url
        except Exception:
            pass

        return {
            "rights_list": rights_list,
            "tenant_registration_date": tenant_registration_date,
            "tenant_deposit": tenant_deposit,
            "is_payout_requested": is_payout_requested,
            "tenants_list": tenants_list,
            "area_m2": round(area_m2, 2),
            "area_pyeong": area_pyeong,
            "floor": floor,
            "legal_div_no": legal_div_no,
            "addr_sgg": addr_sgg,
            "addr_emd": addr_emd,
            "auction_date": auction_date,
            "remarks": remarks,
            "special_rights": json.dumps(special_rights, ensure_ascii=False),
            "failed_count": failed_count_parsed,
            "min_bid": min_bid_parsed,
            "prev_min_bid": prev_min_bid_parsed,
            "photo_url": photo_url,
            "photos": json.dumps(photos, ensure_ascii=False),
            "bid_history_json": json.dumps(bid_history_parsed, ensure_ascii=False),
            "court_usg_cd": court_usg_cd,
            "curst_checked": curst_checked,
            "curst_summary": " / ".join(curst_summary_parts)[:1200],
            "court_name": court_name_parsed,
        }

    async def search(self, region: str = "서울", max_items: int = 50, court_code: str = "", debug_dump_path: str = "") -> list:
        async with async_playwright() as p:
            # 크롬 내부 기본 팝업 차단 필터가 window.open 및 form.submit을 막지 못하도록 원천 무력화합니다.
            launch_args = [
                "--disable-blink-features=AutomationControlled", 
                "--disable-web-security",
                "--no-sandbox",
                "--disable-infobars",
                "--window-size=1280,900",
                "--disable-background-networking",
                "--disable-default-apps",
                "--disable-extensions",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-popup-blocking"  # 크롬 내부 팝업 차단 필터 강제 비활성화
            ]
            if not self.headless:
                launch_args.append("--auto-open-devtools-for-tabs")

            browser = await p.chromium.launch(
                headless=self.headless,
                args=launch_args
            )
            
            context = await browser.new_context(
                user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
                viewport={'width': 1280, 'height': 900},
                ignore_https_errors=True,
                locale="ko-KR",
                timezone_id="Asia/Seoul"
            )
            
            # 은닉화용 전처리 스크립트 주입 (window.open에 변형을 가하던 가로채기 <a> 태그 스크립트는 완전히 제거합니다)
            await context.add_init_script("""
                const newProto = Navigator.prototype;
                delete newProto.webdriver;
                Object.defineProperty(Navigator.prototype, 'webdriver', { get: () => undefined });
                window.chrome = {
                    app: { isInstalled: false, InstallState: { DISABLED: 'disabled', INSTALLED: 'installed', NOT_INSTALLED: 'not_installed' }, RunningState: { CANNOT_RUN: 'cannot_run', RUNNING: 'running', SUGGEST_RUN: 'suggest_run' } },
                    runtime: { OnInstalledReason: { CHROME_UPDATE: 'chrome_update', SHARED_MODULE_UPDATE: 'shared_module_update', INSTALL: 'install', UPDATE: 'update' }, OnRestartRequiredReason: { APP_UPDATE: 'app_update', OS_UPDATE: 'os_update', PERIODIC: 'periodic' }, PlatformArch: { ARM: 'arm', ARM64: 'arm64', MIPS: 'mips', MIPS64: 'mips64', X86_32: 'x86-32', X86_64: 'x86-64' }, PlatformNaclArch: { ARM: 'arm', MIPS: 'mips', MIPS64: 'mips64', X86_32: 'x86-32', X86_64: 'x86-64' }, PlatformOs: { ANDROID: 'android', CROS: 'cros', LINUX: 'linux', MAC: 'mac', OPENBSD: 'openbsd', WIN: 'win' }, RequestUpdateCheckStatus: { NO_UPDATE: 'no_update', THROTTLED: 'throttled', UPDATE_AVAILABLE: 'update_available' } }
                };
                Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});
                Object.defineProperty(navigator, 'languages', {get: () => ['ko-KR', 'ko', 'en-US', 'en']});
                Object.defineProperty(navigator, 'hardwareConcurrency', {get: () => 8});
                Object.defineProperty(navigator, 'deviceMemory', {get: () => 8});
            """)
            
            page = await context.new_page()
            console.print(f"[bold yellow]🌐 법원경매정보 접속 수립 및 보안 세션 우회 중... ({region})[/bold yellow]")
            
            try:
                # 1. 법원경매 메인 웹 허브 정상 접속 (WAF 쿠키 및 세션 핸드셰이크 우선 확보)
                main_resp = await page.goto(COURT_AUCTION_MAIN_URL, wait_until="networkidle", timeout=60000)
                main_status = main_resp.status if main_resp else "응답 없음"
                console.print(f"[dim]📊 메인 페이지 접속 결과: HTTP {main_status}[/dim]")
                
                await page.wait_for_timeout(3000)
                
                # 팝업 제거
                try:
                    close_buttons = await page.query_selector_all("text='닫기', text='오늘하루열지않기'")
                    for btn in close_buttons:
                        await btn.click()
                except Exception:
                    pass

                # ── Phase 1 (고속·정밀): 대법원 공식 searchControllerMain.on JSON API 직접 페이징 수집 ──
                # 구버전 DOM(input[value='0201'] / sbx_pageSize / pgl_gdsDtlSrchPage) 셀렉터 불일치로
                # 종류 필터가 무시되고 1페이지 5~8건에서 멈추던 문제를 원천 해결한다.
                all_court_code_map = {**SEOUL_COURTS, **GYEONGGI_COURTS, **INCHEON_COURTS}
                resolved_cort_code = (court_code or all_court_code_map.get(region, "")).strip()
                basic_items: list = []
                cort_ofc_cd = resolved_cort_code
                captured_xhr_headers: dict = {
                    "referer": "https://www.courtauction.go.kr/pgj/index.on?w2xPath=/pgj/ui/pgj100/PGJ151F00.xml",
                    "accept": "application/json",
                }
                SEOUL_COURT_CODES: list = list(all_court_code_map.values())
                api_phase1_ok = False

                if resolved_cort_code:
                    usage_tuples = PROPERTY_TYPE_API_MAP.get(BUILDING_TYPE_CODE, [("", "", "")])
                    console.print(
                        f"[bold green]⚡ 공식 검색 API(searchControllerMain.on) 직결 수집 시작 "
                        f"({region}/{resolved_cort_code}, 종류={BUILDING_TYPE_CODE or '전체'}, 목표 최대 {max_items}건)[/bold green]"
                    )
                    seen_case_set: set = set()
                    for lcl_cd, mcl_cd, scl_cd in usage_tuples:
                        if len(basic_items) >= max_items:
                            break
                        page_no = 1
                        total_cnt = None
                        while len(basic_items) < max_items:
                            api_res = await page.evaluate(
                                """async ([cortCd, lclCd, mclCd, sclCd, pageNo, pageSize]) => {
                                    try {
                                        const r = await fetch('/pgj/pgjsearch/searchControllerMain.on', {
                                            method: 'POST',
                                            headers: {
                                                'Content-Type': 'application/json;charset=UTF-8',
                                                'Accept': 'application/json'
                                            },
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
                                                    lclDspslGdsLstUsgCd: lclCd,
                                                    mclDspslGdsLstUsgCd: mclCd,
                                                    sclDspslGdsLstUsgCd: sclCd,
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
                                [resolved_cort_code, lcl_cd, mcl_cd, scl_cd, page_no, 40],
                            )
                            if not api_res or api_res.get("error"):
                                console.print(f"[dim yellow]⚠️ 검색 API 오류(page {page_no}): {api_res}[/dim yellow]")
                                break
                            sdata = api_res.get("data") or {}
                            pinfo = sdata.get("dma_pageInfo") or {}
                            rows_api = sdata.get("dlt_srchResult") or []
                            if total_cnt is None:
                                try:
                                    total_cnt = int(pinfo.get("totalCnt") or 0)
                                except Exception:
                                    total_cnt = len(rows_api)
                                console.print(
                                    f"[dim]📊 API 조회 (scl={scl_cd or mcl_cd or '전체'}): 전체 {total_cnt}건 확인[/dim]"
                                )
                            api_phase1_ok = True
                            if not rows_api:
                                break
                            added_this_page = 0
                            for row_idx_i, r_obj in enumerate(rows_api):
                                if len(basic_items) >= max_items:
                                    break
                                case_no = (r_obj.get("srnSaNo") or "").strip()
                                if not case_no or case_no in seen_case_set:
                                    continue
                                seen_case_set.add(case_no)
                                loc_s = (r_obj.get("printSt") or r_obj.get("convAddr") or "").strip() or "소재지 정보 없음"
                                raw_usg = (r_obj.get("dspslUsgNm") or "").strip()
                                flr_p = _extract_floor_from_location(loc_s)
                                # 공식 용도명 정규화 (대법원 API 복합 문자열 '상가,오피스텔,근린시설' / '연립주택,다세대,빌라' 정제)
                                if scl_cd == "20104" or raw_usg == "아파트":
                                    usg_norm = "아파트"
                                elif scl_cd == "20110" or "오피스텔" in raw_usg:
                                    usg_norm = "오피스텔"
                                elif scl_cd in ("20106", "20108", "20105") or any(k in raw_usg for k in ("다세대", "연립", "빌라")):
                                    usg_norm = "다세대/빌라"
                                elif any(k in raw_usg for k in ("근린생활", "근린시설", "판매시설", "상가", "업무시설", "점포")):
                                    usg_norm = "상가/근린시설"
                                elif raw_usg:
                                    usg_norm = _infer_usage(loc_s, raw_usg, flr_p)
                                else:
                                    usg_norm = _infer_usage(loc_s, "", flr_p)
                                try:
                                    app_v = int(float(r_obj.get("gamevalAmt") or 0))
                                except Exception:
                                    app_v = 0
                                try:
                                    min_v = int(float(r_obj.get("notifyMinmaePrice1") or r_obj.get("minmaePrice") or 0))
                                except Exception:
                                    min_v = 0
                                try:
                                    fc_v = int(r_obj.get("yuchalCnt") or 0)
                                except Exception:
                                    fc_v = 0
                                mae_giil = str(r_obj.get("maeGiil") or "").strip()
                                from core.geocoder import court_row_coords
                                lat_api, lng_api = court_row_coords(r_obj)
                                basic_items.append({
                                    "case_number": case_no,
                                    "location": loc_s,
                                    "usage": usg_norm,
                                    "appraisal": app_v,
                                    "min_bid": min_v,
                                    "failed_count": fc_v,
                                    "auction_date": mae_giil,
                                    "lat": lat_api,
                                    "lng": lng_api,
                                    "bo_cd": (r_obj.get("boCd") or resolved_cort_code).strip(),
                                    "maemul_ser": str(r_obj.get("maemulSer") or "1").strip(),
                                    "row_id": (page_no, row_idx_i),
                                })
                                added_this_page += 1
                            console.print(
                                f"[dim]📄 API 페이지 {page_no} 수집 완료 (+{added_this_page}건 · 누적 {len(basic_items)}/{min(max_items, total_cnt or max_items)}건)[/dim]"
                            )
                            if len(rows_api) < 40 or (total_cnt and page_no * 40 >= total_cnt):
                                break
                            page_no += 1
                            await asyncio.sleep(random.uniform(0.5, 1.0))

                if api_phase1_ok:
                    console.print(f"[bold green]🗂 Phase 1(API) 완료: {len(basic_items)}개 사건번호 수집 (cortOfcCd={cort_ofc_cd})[/bold green]")
                    if not basic_items:
                        console.print("[yellow]ℹ️ 해당 법원·종류 조건에 진행 중인 매물이 없습니다.[/yellow]")
                        await browser.close()
                        return []
                else:
                    console.print("[dim]👉 우측 민트색 퀵 단축 메뉴 '물건상세검색' 타겟팅 전환 및 실행 (DOM 폴백)...[/dim]")
                
                if not api_phase1_ok:
                    quick_search_locator = page.locator("a.btn_adv, a[title*='물건상세검색']").first
                    await quick_search_locator.wait_for(timeout=15000)
                
                    box = await quick_search_locator.bounding_box()
                    if box:
                        await page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                    else:
                        await quick_search_locator.click()
                
                    await page.wait_for_timeout(6000)

                    console.print("[dim]👉 메인 작업 프레임(iframe) 스캔 및 구조 조율 중...[/dim]")
                
                    frame = None
                    target_select_id = None
                
                    for attempt in range(60):
                        all_frames = page.frames
                        if attempt == 0 or attempt % 15 == 0:
                            console.print(f"[dim]🔍 발견된 활성 iframe 수: {len(all_frames)}개[/dim]")
                                
                        for f in all_frames:
                            if "PGJ151" in f.url or "pgj" in f.url or "index.on" in f.url:
                                frame = f
                                break
                        if frame:
                            break
                        await asyncio.sleep(0.5)

                    if not frame and len(page.frames) > 0:
                        for f in page.frames:
                            if f.parent_frame is not None:
                                frame = f
                                break

                    if not frame:
                        body_content = await page.content()
                        body_len = len(body_content) if body_content else 0
                        console.print(f"[bold red]❌ 크롤러 렌더링 분석 결과: 확보한 HTML 길이 ({body_len} 자)[/bold red]")
                        raise Exception("상세검색 폼 요소가 존재하는 메인 작업 iframe을 확보할 수 없습니다.")

                    console.print(f"[bold green]✅ 프레임 핀포인트 다이렉트 직결 성공 ({frame.url}).[/bold green]")

                    await frame.wait_for_load_state("load", timeout=15000)
                    await page.wait_for_timeout(2000)

                    try:
                        radio_btn = await frame.query_selector("input[value='L']")
                        if not radio_btn:
                            radio_btn = await frame.query_selector("label:has-text('법원/담당계')")
                        if radio_btn:
                            await radio_btn.click()
                            await page.wait_for_timeout(1000)
                    except Exception as ex:
                        console.print(f"[dim]ℹ️ 라디오 버튼 클릭 건너뜀 또는 에러: {ex}[/dim]")

                    for select_id in ["#mf_wfm_mainFrame_sbx_rletCortOfc", "#sbAuctnCd", "#sbBeobwon", "#idAuctnCd", "#idDoCode", "#idSrchDo"]:
                        el = await frame.query_selector(select_id)
                        if el:
                            target_select_id = select_id
                            break

                    if not target_select_id:
                        el = await frame.query_selector("select[id*='CortOfc'], select[id*='Auctn'], select[id*='Beobwon'], select")
                        if el:
                            id_attr = await el.get_attribute("id")
                            target_select_id = f"#{id_attr}" if id_attr else "select"

                    if not target_select_id:
                        raise Exception("법원 선택상자 드롭다운 요소를 프레임 내에서 발견하지 못했습니다.")

                    console.print(f"[bold green]🎯 타겟 선택상자 ID 확보 성공: {target_select_id}[/bold green]")
                    console.print("[dim]👉 [우회 특허] WebSquare 컴포넌트 강제 갱신 주입 중...[/dim]")
                
                    # 법원명으로 드롭다운 인덱스를 찾고 setSelectedIndex로 선택
                    js_select_websquare = f"""
                    (args) => {{
                        const [region_name, select_id] = args;
                        try {{
                            const cleanId = select_id.replace('#', '');
                            const doSelect = document.querySelector(select_id);
                            if (!doSelect || doSelect.options.length < 2) return false;

                            let targetIndex = -1;
                            for (let i = 0; i < doSelect.options.length; i++) {{
                                if (doSelect.options[i].text.includes(region_name) ||
                                    doSelect.options[i].value.includes(region_name)) {{
                                    targetIndex = i;
                                    break;
                                }}
                            }}
                            if (targetIndex < 0) return false;

                            if (window.WebSquare && window.WebSquare.util) {{
                                const comp = window.WebSquare.util.getComponentById(cleanId);
                                if (comp && comp.setSelectedIndex) {{
                                    comp.setSelectedIndex(targetIndex);
                                    comp.trigger("onchange");
                                    return true;
                                }}
                            }}
                            // DOM 폴백
                            doSelect.selectedIndex = targetIndex;
                            doSelect.dispatchEvent(new Event('change', {{ bubbles: true }}));
                            return true;
                        }} catch (e) {{
                            console.error(e);
                        }}
                        return false;
                    }}
                    """

                    success = False
                    for _ in range(30):
                        success = await frame.evaluate(js_select_websquare, [region, target_select_id])
                        if success:
                            break
                        await asyncio.sleep(0.5)

                    if not success:
                        try:
                            eval_script = f"""
                            () => {{
                                if (window.WebSquare && window.WebSquare.util) {{
                                    const cleanId = '{target_select_id.replace("#", "")}';
                                    const comp = window.WebSquare.util.getComponentById(cleanId);
                                    if (comp) {{
                                        comp.setSelectedIndex(1);
                                        comp.trigger("onchange");
                                        return true;
                                    }}
                                }}
                                return false;
                            }}
                            """
                            success = await frame.evaluate(eval_script)
                        except Exception:
                            pass

                    if not success:
                        raise Exception(f"WebSquare 컴포넌트 우회 인젝션 방식으로도 선택 박스({target_select_id})를 활성화할 수 없습니다.")

                    # 법원 드롭다운에서 B-format 코드 수집 (WebSquare 내부 itemset 우선, 실패 시 하드코딩)
                    SEOUL_COURT_CODES: list = []
                    try:
                        clean_id = target_select_id.replace('#', '')
                        SEOUL_COURT_CODES = await frame.evaluate(f"""
                        () => {{
                            const cleanId = '{clean_id}';
                            if (window.WebSquare && window.WebSquare.util) {{
                                const comp = window.WebSquare.util.getComponentById(cleanId);
                                if (comp && typeof comp.getItemset === 'function') {{
                                    const items = comp.getItemset();
                                    if (items && items.length) {{
                                        const codes = items.map(item => item.code || item.value || item.id || item.key)
                                                           .filter(v => v && typeof v === 'string' && v.startsWith('B'));
                                        if (codes.length) return codes;
                                    }}
                                }}
                            }}
                            const sel = document.getElementById(cleanId);
                            if (!sel) return [];
                            return [...sel.options].map(o => o.value)
                                                  .filter(v => v && v.length > 0);
                        }}
                        """)
                        console.print(f"[dim]📋 법원 드롭다운 {len(SEOUL_COURT_CODES)}개 옵션 확인[/dim]")
                    except Exception:
                        pass
                    if not SEOUL_COURT_CODES:
                        SEOUL_COURT_CODES = ['B000220', 'B000230', 'B000240', 'B000250']

                    await page.wait_for_timeout(1000)

                    if BUILDING_TYPE_CODE:
                        try:
                            js_check_websquare = f"""
                            (code) => {{
                                try {{
                                    const chk = document.querySelector(`input[value='${{code}}']`);
                                    if (chk) {{
                                        chk.checked = true;
                                        chk.dispatchEvent(new Event('click', {{ bubbles: true }}));
                                        chk.dispatchEvent(new Event('change', {{ bubbles: true }}));
                                        return true;
                                    }}
                                }} catch (e) {{}}
                                return false;
                            }}
                            """
                            await frame.evaluate(js_check_websquare, BUILDING_TYPE_CODE)
                            await page.wait_for_timeout(500)
                        except Exception:
                            pass
                
                    console.print("[dim]👉 [우회 특허] 검색 트리거 강제 실행 중...[/dim]")
                
                    js_click_websquare = """
                    () => {
                        try {
                            const btn = document.querySelector("#mf_wfm_mainFrame_btn_search") || 
                                        document.querySelector("#btnSrch") || 
                                        document.querySelector("input[value='검색']") || 
                                        document.querySelector(".btn_search, a.btn_search, button.btn_search");
                            if (btn) {
                                btn.click();
                                btn.dispatchEvent(new Event('click', { bubbles: true }));
                                return true;
                            }
                        } catch (e) {}
                        return false;
                    }
                    """
                    click_success = await frame.evaluate(js_click_websquare)
                    if not click_success:
                        search_btn = await frame.query_selector("text='검색'")
                        if not search_btn:
                            search_btn = await frame.query_selector("a#mf_wfm_mainFrame_btn_search")
                        if search_btn:
                            await search_btn.click()
                
                    console.print("[dim]🔍 법원 서버로부터 검색 결과를 받아오는 중...[/dim]")
                
                    try:
                        # '인쇄하기' 텍스트는 검색 성공 시 하단 제어 바가 활성화될 때 나타납니다.
                        await frame.wait_for_selector("text='인쇄하기'", timeout=30000)
                        # 데이터가 DOM 트리 가상 그리드 상에 안전하게 매핑되도록 대기 보장
                        await page.wait_for_timeout(3000)
                        # 페이지당 표시 건수를 10건 -> 40건(최대)으로 변경하여 대량 수집 가속
                        changed_size = await frame.evaluate("""() => {
                            try {
                                const comp = window.WebSquare && window.WebSquare.util && window.WebSquare.util.getComponentById("mf_wfm_mainFrame_sbx_pageSize");
                                if (comp && comp.setSelectedIndex) {
                                    comp.setSelectedIndex(3); // 40건
                                    comp.trigger("onchange");
                                    return true;
                                }
                                const sel = document.getElementById("mf_wfm_mainFrame_sbx_pageSize");
                                if (sel) {
                                    sel.value = "40";
                                    sel.dispatchEvent(new Event("change", { bubbles: true }));
                                    return true;
                                }
                            } catch (e) {}
                            return false;
                        }""")
                        if changed_size:
                            await page.wait_for_timeout(3500)
                    except Exception:
                        no_data_element = await frame.query_selector("text='검색결과가 존재하지 않습니다'")
                        if no_data_element:
                            console.print("[yellow]ℹ️ 검색 조건에 일치하는 경매 물건이 존재하지 않습니다.[/yellow]")
                            await browser.close()
                            return []
                        raise Exception("검색 결과 테이블 로딩 타임아웃")
                
                    # ── Phase 1(DOM 폴백): 모듈 전역 _infer_usage() 사용 ──
                    basic_items = []
                    current_page = 1
                    row_index = 0
                    prev_count = 0
                    while len(basic_items) < max_items:
                        current_rows = await frame.query_selector_all("tr")
                        if row_index >= len(current_rows):
                            # 현재 페이지에서 신규 수집된 건이 하나도 없으면 마지막 페이지 도달
                            if current_page > 1 and len(basic_items) == prev_count:
                                break
                            prev_count = len(basic_items)
                            current_page += 1
                            moved = await frame.evaluate(f"""(targetPage) => {{
                                try {{
                                    const pgl = window.WebSquare && window.WebSquare.util && window.WebSquare.util.getComponentById("mf_wfm_mainFrame_pgl_gdsDtlSrchPage");
                                    if (pgl && typeof pgl.setValue === "function") {{
                                        pgl.setValue(targetPage);
                                        if (typeof pgl.trigger === "function") {{
                                            pgl.trigger("onchange");
                                            pgl.trigger("onclick", targetPage);
                                        }}
                                    }}
                                    const btn = document.getElementById("mf_wfm_mainFrame_pgl_gdsDtlSrchPage_page_" + targetPage);
                                    if (btn) {{
                                        btn.click();
                                        return true;
                                    }}
                                    if (targetPage % 10 === 1) {{
                                        const nextBlock = document.querySelector("#mf_wfm_mainFrame_pgl_gdsDtlSrchPage_next_btn a, #mf_wfm_mainFrame_pgl_gdsDtlSrchPage_next_btn");
                                        if (nextBlock) {{
                                            nextBlock.click();
                                            return true;
                                        }}
                                    }}
                                }} catch (e) {{}}
                                return false;
                            }}""", current_page)
                            if not moved:
                                break
                            console.print(f"[dim]📄 페이지 {current_page}로 이동 중... (누적 {len(basic_items)}건)[/dim]")
                            await page.wait_for_timeout(3000)
                            row_index = 0
                            continue

                        row = current_rows[row_index]
                        row_index += 1
                        try:
                            cols = await row.query_selector_all("td")
                            if len(cols) < 5:
                                continue
                            case_text = await cols[1].inner_text()
                            case_matches = re.findall(r'(\d+타경\s*\d+)', case_text)
                            if not case_matches:
                                continue
                        
                            usage_text = await cols[2].inner_text()
                            usage_clean = usage_text.strip()

                            location_raw = await cols[3].inner_text()
                            location_lines = [l.strip() for l in location_raw.split('\n') if l.strip()]
                            location = next((l for l in location_lines if l not in ("지도", "지적도")), "소재지 정보 없음")
                            flr_parsed = _extract_floor_from_location(location)
                            usage = _infer_usage(location, usage_clean, flr_parsed)

                            row_full_text = await row.inner_text()
                            for match in case_matches:
                                row_full_text = row_full_text.replace(match, "")
                            row_full_text = re.sub(r'\d+타경\s*\d+', '', row_full_text)
                            backup_prices = [int(p.replace(',', '')) for p in re.findall(r'[0-9,]+', row_full_text)
                                             if p.replace(',', '').isdigit() and len(p.replace(',', '')) >= 5]
                            appraisal = backup_prices[0] if backup_prices else 0
                            min_bid   = backup_prices[1] if len(backup_prices) > 1 else 0

                            cur_row_id = (current_page, row_index - 1)
                            for case_id in case_matches:
                                case_number = case_id.strip()
                                if len(basic_items) >= max_items:
                                    break
                                if not any(b['case_number'] == case_number for b in basic_items):
                                    basic_items.append({"case_number": case_number,
                                                        "location": location,
                                                        "usage": usage,
                                                        "appraisal": appraisal,
                                                        "min_bid": min_bid,
                                                        "row_id": cur_row_id})
                        except Exception:
                            pass

                    console.print(f"[dim]🗂 Phase 1 완료: {len(basic_items)}개 사건번호 수집[/dim]")

                    # ── Phase 2: cortOfcCd 확보 (moveDtlPage 첫 번째 항목 한 번만) ──
                    cort_ofc_cd = ''
                    captured_xhr_headers: dict = {}
                    if basic_items:
                        detail_captured: list = []

                        async def _capture_detail_xhr(response, _c=detail_captured, _h=captured_xhr_headers):
                            if 'selectAuctnCsSrchRslt' in response.url:
                                try:
                                    body = await response.json()
                                    _c.append(body)
                                    req_headers = response.request.headers
                                    for k in ('content-type', 'referer', 'x-requested-with', 'accept', 'origin'):
                                        if k in req_headers:
                                            _h[k] = req_headers[k]
                                except Exception:
                                    pass

                        page.on('response', _capture_detail_xhr)
                        try:
                            await frame.evaluate("() => moveDtlPage(0)")
                            await asyncio.sleep(6)
                        except Exception as e_xhr:
                            console.print(f"[dim yellow]⚠️ moveDtlPage(0) 실패: {e_xhr}[/dim yellow]")
                        finally:
                            page.remove_listener('response', _capture_detail_xhr)

                        seed = detail_captured[0] if detail_captured else {}
                        cort_ofc_cd = ((seed.get('data') or {}).get('dma_result') or {}).get('csBaseInfo', {}).get('cortOfcCd', '')
                        seed_cs_no = str(((seed.get('data') or {}).get('dma_result') or {}).get('csBaseInfo', {}).get('csNo', '') or '').strip()
                        # P0-2: 그리드 0행 인덱스 캐싱 제거 — seed_cs_no가 일치하는 항목에만 부착
                        if seed_cs_no:
                            _kind_map = {'타경': '0130', '타특': '0140', '타기': '0150'}
                            for bi in basic_items:
                                _cn_m = re.match(r'(\d{4})(타경|타특|타기)\s*(\d+)', bi.get('case_number', ''))
                                _bi_cs = (_cn_m.group(1) + _kind_map.get(_cn_m.group(2), '0130') + _cn_m.group(3).zfill(6)) if _cn_m else ''
                                if _bi_cs and _bi_cs == seed_cs_no:
                                    bi['_seed_detail'] = seed
                        console.print(f"[dim]🔑 cortOfcCd 확보: {cort_ofc_cd or '실패'}[/dim]")

                # ── Phase 3: 각 물건 상세 fetch (frame 상태 무관하게 동작) ──
                _CASE_KIND_CODES = {'타경': '0130', '타특': '0140', '타기': '0150'}

                def _to_api_cs_no(case_no: str) -> str:
                    m = re.match(r'(\d{4})(타경|타특|타기)\s*(\d+)', case_no)
                    if m:
                        year, kind, num = m.groups()
                        code = _CASE_KIND_CODES.get(kind, '0130')
                        return f"{year}{code}{num.zfill(6)}"
                    return case_no

                extra_headers = {k: v for k, v in captured_xhr_headers.items()
                                 if k not in ('content-type',)}
                fetch_js = f"""
                async ([csNo, cortOfcCd, gdsSeq]) => {{
                    const extraHeaders = {json.dumps(extra_headers)};
                    const resp = await fetch('/pgj/pgj15B/selectAuctnCsSrchRslt.on', {{
                        method: 'POST',
                        headers: {{
                            'Content-Type': 'application/json; charset=UTF-8',
                            ...extraHeaders
                        }},
                        credentials: 'same-origin',
                        body: JSON.stringify({{
                            // [P1-1 규칙] 현재 DB PK는 case_number 단독이며, 1사건 N물건 시 1번 물건(dspslGdsSeq='1')만 사건 대표로 저장한다.
                            dma_srchGdsDtlSrch: {{
                                csNo: csNo, cortOfcCd: cortOfcCd,
                                dspslGdsSeq: gdsSeq || '1', pgmId: 'PGJ151F01'
                            }}
                        }})
                    }});
                    if (!resp.ok) return {{error: resp.status}};
                    return await resp.json();
                }}
                """
                fetch_curst_js = f"""
                async ([csNo, cortOfcCd]) => {{
                    const extraHeaders = {json.dumps(extra_headers)};
                    const resp = await fetch('/pgj/pgj15B/selectCurstExmndc.on', {{
                        method: 'POST',
                        headers: {{
                            'Content-Type': 'application/json; charset=UTF-8',
                            ...extraHeaders
                        }},
                        credentials: 'same-origin',
                        body: JSON.stringify({{
                            dma_srchCurstExmn: {{
                                cortOfcCd: cortOfcCd,
                                csNo: csNo,
                                auctnInfOriginDvsCd: '2',
                                ordTsCnt: ''
                            }}
                        }})
                    }});
                    if (!resp.ok) return {{error: resp.status}};
                    return await resp.json();
                }}
                """
                extracted_items = []
                # P0-2: DOM row_id가 아닌 case_number 키 캐시 사용
                case_detail_cache: dict = {}
                code_to_court = {v: k for k, v in all_court_code_map.items() if k.endswith(("법원", "지원"))}

                def court_of(bi_item: dict) -> str:
                    return code_to_court.get(bi_item.get('bo_cd') or cort_ofc_cd, "")

                # 기존 DB 물건 빠른 조회용 맵 + 신규 물건 Phase 1 즉시 선등록 (전체 매물 즉시 노출)
                existing_map: dict = {}
                try:
                    now_init = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                    with sqlite3.connect(DB_FILE_PATH) as _conn:
                        for _r in _conn.execute("SELECT case_number, min_bid, rights_list, court_name FROM auction_items"):
                            existing_map[_r[0]] = (_r[1], _r[2], _r[3])
                        new_batch = []
                        for bi in basic_items:
                            cn = bi['case_number']
                            if cn not in existing_map:
                                app_v = bi.get('appraisal') or 0
                                min_v = bi.get('min_bid') or 0
                                disc_v = round((1 - min_v / app_v) * 100, 1) if app_v > 0 and min_v > 0 else 0.0
                                margin_v = max(app_v - min_v, 0)
                                grade_v = "A" if disc_v >= 30 else ("B" if disc_v >= 15 else "C")
                                score_v = 85 if disc_v >= 30 else (75 if disc_v >= 15 else 65)
                                rep_v = json.dumps({
                                    "score": score_v,
                                    "grade": grade_v,
                                    "verdict": f"법원 목록 수집 완료 (감정가 대비 {disc_v}% 할인) — 상세 권리 동기화 중",
                                    "buy_signal": disc_v >= 20,
                                    "expected_yield": "6~8%",
                                    "suggested_bid": f"{int(min_v * 1.03):,}원 부근" if min_v > 0 else "산정 대기",
                                    "extinguished_rights": ["상세 등기부 권리 동기화 예정"],
                                    "retained_rights": ["없음 (또는 현황조사서 확인 필요)"],
                                    "key_points": [f"감정가 대비 {disc_v}% 할인"],
                                    "risks": ["상세 현황조사서 동기화 진행 중"],
                                    "analysis_detail": "법원 전체 목록 스캔을 통해 즉시 등록된 매물입니다. 상세 권리분석 또는 실시간 재분석 버튼을 통해 심층 리포트를 확인하실 수 있습니다.",
                                    "ai_model": "Rule-Engine"
                                }, ensure_ascii=False)
                                from core.geocoder import geocode_address
                                lat_v = bi.get('lat')
                                lng_v = bi.get('lng')
                                if not (lat_v and lng_v):
                                    lat_v, lng_v = geocode_address(bi['location'])
                                fc_v = bi.get('failed_count') if bi.get('failed_count') is not None else (1 if app_v > min_v else 0)
                                ad_v = bi.get('auction_date') or ""
                                new_batch.append((
                                    cn, bi['location'], bi.get('usage') or _infer_usage(bi['location'], "", _extract_floor_from_location(bi['location'])),
                                    app_v, min_v, min_v, fc_v, "[]", "", 0, 0,
                                    score_v, grade_v, f"감정가 대비 {disc_v}% 할인 매물", f"{int(min_v * 1.03):,}원",
                                    rep_v, now_init, now_init, "Rule-Engine", "NEW",
                                    app_v, margin_v, disc_v, 0, "감정가기준", lat_v, lng_v, ad_v, court_of(bi)
                                ))
                        if new_batch:
                            _conn.executemany("""
                                INSERT OR IGNORE INTO auction_items (
                                    case_number, location, usage, appraisal, min_bid, prev_min_bid, failed_count,
                                    rights_list, tenant_registration_date, tenant_deposit, is_payout_requested,
                                    ai_score, ai_grade, ai_verdict, ai_suggested_bid, ai_report_json,
                                    last_updated, created_at, ai_model, status_flag,
                                    market_price, safety_margin, market_discount_pct, market_match_count, market_match_level,
                                    lat, lng, auction_date, court_name
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """, new_batch)
                            _conn.commit()
                            console.print(f"[bold green]⚡ Phase 1 신규 매물 {len(new_batch)}건 DB 즉시 등록 완료![/bold green]")
                except Exception as e_init:
                    console.print(f"[dim yellow]⚠️ Phase 1 선등록 예외: {e_init}[/dim yellow]")

                empty_in_row = 0
                for bi in basic_items:
                    case_number = bi['case_number']
                    appraisal   = bi['appraisal']
                    min_bid     = bi['min_bid']
                    location    = bi['location']
                    usage       = bi.get('usage') or _infer_usage(location, "", _extract_floor_from_location(location))
                    row_id      = bi.get('row_id', -1)

                    # 스마트 증분 스킵: 이미 DB에 존재하고 최저가 변동이 없으며 등기/권리 정보가 있는 경우 상세 XHR 스킵
                    if case_number in existing_map:
                        ex_min_bid, ex_rights, ex_court = existing_map[case_number]
                        if is_other_court(ex_court, court_of(bi)):
                            console.print(f"[yellow]⚠️ {case_number} 법원 간 사건번호 충돌 ({ex_court}↔{court_of(bi)}) — 건너뜀[/yellow]")
                            continue
                        if ex_min_bid and min_bid and ex_min_bid == min_bid and ex_rights and ex_rights != "[]":
                            console.print(f"[dim]⏭️  {case_number} (변동 없음 · 캐시 유지)[/dim]")
                            continue

                    console.print(f"[bold cyan]👉 {case_number} 상세 API 호출 중...[/bold cyan]")

                    api_cs_no = _to_api_cs_no(case_number)
                    item_cort_code = bi.get('bo_cd') or cort_ofc_cd
                    matched_cort_code = item_cort_code
                    if bi.get('_seed_detail'):
                        raw_detail = bi['_seed_detail']
                        console.print(f"[dim]📡 상세(seed): 성공[/dim]")
                    elif case_number in case_detail_cache:
                        raw_detail = case_detail_cache[case_number]
                        console.print(f"[dim]📡 상세(캐시): 재사용[/dim]")
                    elif item_cort_code:
                        await asyncio.sleep(random.uniform(1.0, 2.0))
                        try:
                            raw_detail = await page.evaluate(fetch_js, [api_cs_no, item_cort_code, bi.get('maemul_ser')])
                            if raw_detail and raw_detail.get('error'):
                                raw_detail = {}
                            elif raw_detail:
                                msg = raw_detail.get('message') or ''
                                if '차단' in msg or '비정상' in msg:
                                    raw_detail = {}
                        except Exception:
                            raw_detail = {}

                        # DOM 폴백 모드에서만 다른 법원 코드 재시도 (API 모드에서는 정확한 bo_cd 사용)
                        _dma_tmp = (raw_detail.get('data') or {}).get('dma_result') or {}
                        if not api_phase1_ok and not _dma_tmp.get('dspslGdsDxdyInfo'):
                            for alt_code in SEOUL_COURT_CODES[:5]:
                                if alt_code == item_cort_code:
                                    continue
                                await asyncio.sleep(random.uniform(1.0, 1.8))
                                try:
                                    alt_detail = await page.evaluate(fetch_js, [api_cs_no, alt_code, bi.get('maemul_ser')])
                                    if not alt_detail or alt_detail.get('error'):
                                        continue
                                    alt_msg = alt_detail.get('message') or ''
                                    if '차단' in alt_msg or '비정상' in alt_msg:
                                        continue
                                    alt_gds = (alt_detail.get('data') or {}).get('dma_result') or {}
                                    if alt_gds.get('dspslGdsDxdyInfo'):
                                        raw_detail = alt_detail
                                        matched_cort_code = alt_code
                                        break
                                except Exception:
                                    pass

                        console.print(f"[dim]📡 fetch: {'성공' if raw_detail else '실패'}[/dim]")
                    else:
                        raw_detail = {}

                    # P0-1: 상세 응답 사건번호 정합성 가드 (불일치 시 폐기 + 1회 재시도, 재실패 시 curst_checked=0 유지)
                    _cs_ok, _resp_cs = self._verify_detail_cs_no(raw_detail, api_cs_no)
                    if not _cs_ok:
                        console.print(f"[bold yellow]⚠️ [P0-1 정합성 불일치] {case_number}(요청={api_cs_no}) vs 응답={_resp_cs} — 폐기 후 1회 재시도[/bold yellow]")
                        raw_detail = {}
                        _retry_cort = matched_cort_code or item_cort_code
                        if _retry_cort:
                            await asyncio.sleep(random.uniform(0.8, 1.4))
                            try:
                                _retry_det = await page.evaluate(fetch_js, [api_cs_no, _retry_cort, bi.get('maemul_ser')])
                                if _retry_det and not _retry_det.get('error'):
                                    _msg_r = _retry_det.get('message') or ''
                                    if '차단' not in _msg_r and '비정상' not in _msg_r:
                                        raw_detail = _retry_det
                            except Exception:
                                raw_detail = {}
                        _cs_ok2, _resp_cs2 = self._verify_detail_cs_no(raw_detail, api_cs_no)
                        if not _cs_ok2:
                            console.print(f"[bold red]🚨 [P0-1 재시도 불일치 폐기] {case_number}(요청={api_cs_no}) vs 응답={_resp_cs2} — curst_checked=0 유지 및 저장 차단[/bold red]")
                            raw_detail = {}
                            try:
                                with sqlite3.connect(DB_FILE_PATH) as _mconn:
                                    _mconn.execute("UPDATE auction_items SET curst_checked = 0 WHERE case_number = ?", (case_number,))
                            except Exception:
                                pass
                            continue

                    # 빈 상세 응답은 저장하지 않는다 (기존 권리·임차인·기일 정보 보존)
                    if not has_detail(raw_detail):
                        empty_in_row += 1
                        console.print(f"[yellow]⚠️ {case_number} 상세 응답 비어 있음 — 저장 생략[/yellow]")
                        if empty_in_row >= 5:
                            console.print("[bold red]🚨 빈 응답 5회 연속 — 이 법원 상세 수집 중단[/bold red]")
                            break
                        continue
                    empty_in_row = 0

                    # ── 현황조사서(임차인 상세) API 호출 ──
                    raw_curst = {}
                    target_cort = matched_cort_code or cort_ofc_cd
                    if target_cort:
                        try:
                            raw_curst = await page.evaluate(fetch_curst_js, [api_cs_no, target_cort])
                            if raw_curst and raw_curst.get('error'):
                                raw_curst = {}
                            elif raw_curst:
                                msg_c = raw_curst.get('message') or ''
                                if '차단' in msg_c or '비정상' in msg_c:
                                    raw_curst = {}
                                else:
                                    c_cnt = len((raw_curst.get('data') or {}).get('dlt_ordTsLserLtn') or [])
                                    if c_cnt > 0:
                                        console.print(f"[bold green]👥 현황조사서 임차인 {c_cnt}명 확인[/bold green]")
                        except Exception as e_c:
                            console.print(f"[dim yellow]⚠️ 현황조사서 호출 실패: {e_c}[/dim yellow]")

                    # 첫 번째 물건에만 덤프 적용 (이미 저장됐으면 빈 경로 전달)
                    _dump = debug_dump_path if (debug_dump_path and not extracted_items) else ""
                    detail_info = self._parse_detail_json(raw_detail, raw_curst=raw_curst, debug_dump_path=_dump, expected_cs_no=api_cs_no)
                    try:
                        from core.backfill_court_integrity import check_location_sgg_consistency
                        _loc_ok, _loc_reason = check_location_sgg_consistency(
                            location,
                            detail_info.get("addr_sgg") or "",
                            detail_info.get("addr_emd") or "",
                            detail_info.get("legal_div_no") or "",
                        )
                        if not _loc_ok:
                            console.print(f"[bold yellow]⚠️ [주소 정합성 차단] {case_number}: {_loc_reason} — addr_sgg/emd 초기화[/bold yellow]")
                            detail_info["addr_sgg"] = ""
                            detail_info["addr_emd"] = ""
                            detail_info["legal_div_no"] = ""
                    except Exception:
                        pass
                    dma = (raw_detail.get('data') or {}).get('dma_result') or {}
                    api_gds = dma.get('dspslGdsDxdyInfo') or {}
                    if api_gds and case_number not in case_detail_cache:
                        case_detail_cache[case_number] = raw_detail
                    if api_gds.get('aeeEvlAmt') and appraisal == 0:
                        appraisal = int(api_gds['aeeEvlAmt'])

                    # 차기 기일 최저가 및 유찰횟수 반영 (gdsDspslDxdyLst 기반 우선)
                    if detail_info.get("min_bid") and detail_info["min_bid"] > 0:
                        min_bid = detail_info["min_bid"]
                    elif api_gds.get('fstPbancLwsDspslPrc') and min_bid == 0:
                        min_bid = int(api_gds['fstPbancLwsDspslPrc'])

                    failed_count = detail_info.get("failed_count")
                    if failed_count is None:
                        failed_count = int(api_gds.get('flbdNcnt') or (1 if appraisal > min_bid else 0))

                    prev_min_bid = detail_info.get("prev_min_bid") or 0

                    # 층수: API 미제공 시 location 문자열에서 fallback 파싱
                    floor = detail_info.get("floor") or 0
                    if not floor:
                        m_under = re.search(r'(?:제?지하|제지|(?<![가-힣A-Za-z])지|(?<![A-Za-z])[bB])\s*([1-9])\s*(?:층|,|~)', location)
                        if m_under:
                            floor = -int(m_under.group(1))
                        elif re.search(r'(?:지하도상가|지하상가|지하층|지하\s*도)', location):
                            floor = -1
                        else:
                            m_ground = re.search(r'(?<!지하)(?<!제지하)(?<!제지)(?<!(?<![가-힣])지)(?<!(?<![A-Za-z])[bB])(?:제)?\s*([1-9][0-9]?)\s*층', location)
                            if m_ground:
                                floor = int(m_ground.group(1))
                    usage = _infer_usage(location, usage, floor)

                    extracted_items.append({
                        "case_number": case_number,
                        "location": location,
                        "usage": usage,
                        "appraisal": appraisal,
                        "min_bid": min_bid,
                        "prev_min_bid": prev_min_bid,
                        "failed_count": failed_count,
                        "rights_list": detail_info["rights_list"],
                        "tenant_registration_date": detail_info["tenant_registration_date"],
                        "tenant_deposit": detail_info["tenant_deposit"],
                        "is_payout_requested": detail_info["is_payout_requested"],
                        "tenants_list": detail_info.get("tenants_list", []),
                        "area_m2": detail_info["area_m2"],
                        "area_pyeong": detail_info["area_pyeong"],
                        "floor": floor,
                        "legal_div_no": detail_info["legal_div_no"],
                        "addr_sgg": detail_info["addr_sgg"],
                        "addr_emd": detail_info["addr_emd"],
                        "auction_date": detail_info.get("auction_date", ""),
                        "remarks": detail_info.get("remarks", ""),
                        "special_rights": detail_info.get("special_rights", "[]"),
                        "photo_url": detail_info.get("photo_url", ""),
                        "photos": detail_info.get("photos", "[]"),
                        "bid_history_json": detail_info.get("bid_history_json", "[]"),
                        "court_usg_cd": detail_info.get("court_usg_cd", ""),
                        "curst_checked": detail_info.get("curst_checked", 0),
                        "curst_summary": detail_info.get("curst_summary", ""),
                        "court_name": court_of(bi) or detail_info.get("court_name", ""),
                    })

                await browser.close()
                return extracted_items

            except Exception as e:
                console.print(f"[bold red]❌ 실시간 크롤링 중 오류 발생: {e}[/bold red]")
                log_error_event(
                    category=_classify_exception(e),
                    message=f"크롤러 최상위 예외 — {e}",
                    context={"region": region, "page_url": page.url if page else "unknown"},
                    exc=e,
                )

                screenshot_path = "auction_debug_screenshot.png"
                try:
                    await page.screenshot(path=screenshot_path)
                    console.print(f"[dim]📸 디버깅용 스크린샷이 저장되었습니다: {screenshot_path}[/dim]")
                except Exception:
                    pass

                await browser.close()
                return []

# --- Module 3: AI Analyzer (Gemini / GPT-4o) ---
class AuctionAnalyzer:
    def __init__(self, api_key: Optional[str] = None):
        resolved_key = api_key if api_key else os.environ.get("OPENAI_API_KEY")
        self.api_key = resolved_key if resolved_key and resolved_key.strip() != "" else None
        self.gemini_key = os.environ.get("GEMINI_API_KEY")
        self.client = OpenAI(api_key=self.api_key) if self.api_key else None

    def _call_gemini(self, prompt: str, model_name: str = "gemini-3.8-flash") -> dict:
        import urllib.request
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={self.gemini_key}"
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "responseMimeType": "application/json",
                "temperature": 0.2
            }
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(req, timeout=25) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            text = body["candidates"][0]["content"]["parts"][0]["text"]
            res = json.loads(text)
            res["ai_model"] = model_name
            return res

    def analyze_item(self, item: dict, rights: dict) -> dict:
        discount_rate = rights.get('discount_rate', 0)
        failed_count = rights.get('failed_count', 0)
        warnings = rights.get('warnings', [])
        warnings_str = "\n        ".join([f"⚠️ {w}" for w in warnings]) if warnings else "없음"

        remarks_content = item.get('remarks') or '특이사항 없음 (비고란 공란)'
        rights_list_content = item.get('rights_list') or '정보없음'
        special_rights_content = item.get('special_rights') or '없음'

        prompt = f"""
        당신은 대한민국 최고의 부동산 경매 전문가 및 감정평가사입니다.
        다음 실시간 수집된 실제 법원경매 물건을 정밀 가치 평가하여 세부적인 투자 의견을 주십시오.

        [물건 정보]
        - 사건번호: {item['case_number']}
        - 소재지: {item['location']}
        - 용도: {item.get('usage', '기타')}
        - 감정가: {item['appraisal']:,}원
        - 최저매각가격: {item['min_bid']:,}원
        - 감정가 대비 할인율: {discount_rate}%
        - 유찰횟수: {failed_count}회

        [매각물건명세서 비고란 및 특수조건]
        {remarks_content}

        [등기부 및 을구 권리내역]
        {rights_list_content}

        [임차인 현황]
        - 전입일자: {item.get('tenant_registration_date') or '소유자/미상'}
        - 임차보증금: {item.get('tenant_deposit', 0):,}원
        - 배당요구 여부: {'신청' if item.get('is_payout_requested') else '미신청 또는 해당없음'}

        [특수권리 감지 태그]
        {special_rights_content}

        [시스템 권리분석 엔진 결과]
        - 위험 등급: {rights['risk_level']} (SAFE, WARNING, CRITICAL 중 하나)
        - 판단 근거: {rights['reason']}
        - 예상 인수금액: {rights['estimated_loss']:,}원
        - 말소기준권리일: {rights.get('malso_standard', '정보없음')}

        [자동 감지된 위험 경고]
        {warnings_str}

        당신의 임무는 대한민국 경매 실무에 입각하여 다음 지표들을 도출하는 것입니다:
        1. 감정가 및 권리관계를 기반으로 한 '합리적 예상 낙찰가 범위(원화)' 제안 (단, 감정가 및 최저가가 모두 0원일 경우, 감정가 부재 상태임을 명시하고 인근 실거래가 기반 보수적 평가 후 입찰을 권고하십시오.)
        2. 낙찰 후 등기부 상에서 '말소되는 권리'와 '인수해야 할 권리' 목록 작성
        3. 매각물건명세서 을구(주택임차권등기 등) 또는 비고란에 '매수인 인수', '임차보증금 인수'가 명시되어 있거나 선순위 임차인이 배당요구를 하지 않은 경우, 해당 보증금(예: 3.8억 원 등)을 전액 retained_rights에 명시하고 '인수 0원/권리하자 없음'으로 오판독하지 마십시오.
        4. 권리 등급이 UNKNOWN(등기정보 파싱 불가)인 경우 score를 40점 이하로 제한하고 직접 등기부 확인을 강력 권고하십시오.
        5. 임차인 정보가 '정보없음'인 경우 임차인 리스크를 보수적으로 평가(최소 WARNING 수준)하십시오.
        6. 할인율이 70% 이상이거나 유찰이 5회 이상인 경우, 지분경매·특수물건·법적 하자 가능성을 반드시 분석하고 score와 buy_signal에 적극 반영하십시오.
        7. 지분매각인 경우 배타적 점유 불가 및 공유자 우선매수권 위험을 명시하십시오.

        반드시 JSON 형식으로만 응답하십시오:
        {{
          "score": 0-100,
          "grade": "A-D",
          "verdict": "권리분석 및 가치 종합 한줄 판정",
          "buy_signal": boolean,
          "expected_yield": "예상 실효 수익률 %",
          "suggested_bid": "적정 추천 입찰 금액 범위 (예: 25,500,000원 ~ 26,000,000원)",
          "extinguished_rights": ["말소권리1", "말소권리2"],
          "retained_rights": ["인수권리1 (없다면 '없음')"],
          "key_points": ["가치 요인1", "입지적 장점2"],
          "risks": ["현장 리스크1", "권리 리스크2"],
          "analysis_detail": "경매 전문가 관점의 종합적이고 정밀한 분석 리포트 내용 (한국어)"
        }}
        """
        try:
            # 1순위: Gemini API (무료 티어 / 고속 3.5 Flash Lite 우선)
            if self.gemini_key:
                for g_model in ("gemini-3.5-flash-lite", "gemini-3.5-flash", "gemini-3.8-flash"):
                    try:
                        return self._call_gemini(prompt, g_model)
                    except Exception:
                        continue

            if not self.client or not self.api_key:
                raise ValueError("Gemini 또는 OpenAI API Key가 설정되지 않았거나 올바르지 않습니다.")

            response = self.client.chat.completions.create(
                model=OPENAI_MODEL,
                messages=[{"role": "system", "content": "부동산 경매 전문가 및 전문 감정평가사 AI 컨설턴트입니다."},
                          {"role": "user", "content": prompt}],
                response_format={"type": "json_object"}
            )
            content = response.choices[0].message.content
            if not content:
                raise ValueError("API가 빈 응답(Empty content)을 반환했습니다.")
            res = json.loads(content)
            res["ai_model"] = OPENAI_MODEL
            return res
        except Exception as e:
            console.print(f"[bold red]⚠️ AI 분석 중 오류 발생: {e}. 엔진 결과 기반 백업 데이터로 대체 출력합니다.[/bold red]")
            log_error_event(
                category=ErrorCategory.API_ERROR,
                message=f"OpenAI 분석 실패 — {type(e).__name__}",
                context={"case_number": item.get("case_number", "unknown"), "model": OPENAI_MODEL},
                exc=e,
            )
            return {
                "score": 15 if rights.get('risk_level') == "CRITICAL" else 85,
                "grade": "D" if rights.get('risk_level') == "CRITICAL" else "A",
                "verdict": f"시스템 권리 분석: {rights.get('reason', '데이터 확인 필요')}",
                "buy_signal": False if rights.get('risk_level') == "CRITICAL" else True,
                "expected_yield": "0% 이하" if rights.get('risk_level') == "CRITICAL" else "6-8%",
                "suggested_bid": f"{item['min_bid']:,}원 부근 (보수적 입찰 추천)",
                "extinguished_rights": ["소멸기준 등기부상 모든 후순위 제한물권"],
                "retained_rights": ["선순위 대항력 임차보증금 인수 가능성 확인 필요" if rights.get('risk_level') == "CRITICAL" else "없음"],
                "key_points": ["추천 입찰 및 세무 상담 후 낙찰 계획 수립 필요"],
                "risks": [rights.get('reason', '상세 리스크 분석 대기')],
                "analysis_detail": f"OpenAI API 호출이 비활성화되었거나 API 키 미등록 등의 문제로 룰 기반 권리분석 결과를 토대로 시스템 리포트를 구성했습니다. 본 부동산의 권리 판정 등급은 공식적으로 {rights.get('risk_level')} 상태입니다.",
                "ai_model": "Rule-Engine"
            }

# --- Main Execution ---
async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--region", default="수도권")
    parser.add_argument("--max-items", type=int, default=50)
    parser.add_argument("--property-type", default="", help="0203: 상가, 0205: 오피스텔, 0201: 아파트 등")
    parser.add_argument("--no-headless", action="store_true", help="브라우저 화면 및 개발자 도구를 보여줍니다.")
    parser.add_argument("--api-key", default=None)
    parser.add_argument("--debug-dump", default="", metavar="FILE",
                        help="첫 번째 물건의 API 응답(dma_result)을 JSON 파일로 저장 (필드명 확인용)")
    parser.add_argument("--force-reanalyze", action="store_true",
                        help="DB에 이미 있는 물건도 강제 재분석 (캐시 무시, AI 토큰 소모)")
    parser.add_argument("--reanalyze-db", action="store_true",
                        help="크롤링 없이 DB 전체 물건을 AI 재분석 (권리분석엔진 재실행 포함)")
    parser.add_argument("--fast-rule", action="store_true",
                        help="대량 수집 시 OpenAI 호출 대신 고속 Rule-Engine으로 즉시 분석 적재")
    parser.add_argument("--force-detail", default="",
                        help="P0-3: 강제 상세 재수집 사건번호 (쉼표 구분 또는 @파일경로, 증분 스킵·COALESCE 우회)")
    args = parser.parse_args()

    global BUILDING_TYPE_CODE
    if args.property_type:
        BUILDING_TYPE_CODE = args.property_type

    # 데이터베이스 추적 및 상태 보존을 위한 DBAgent 인스턴스 초기화
    db_agent = AuctionDBAgent()

    # ── P0-3: 오염 사건 강제 상세 재수집 (--force-detail) ───────────────────
    if args.force_detail:
        raw_fd = args.force_detail.strip()
        if raw_fd.startswith("@") and os.path.exists(raw_fd[1:]):
            with open(raw_fd[1:], encoding="utf-8") as _fdf:
                target_cns = [x.strip() for x in re.split(r"[\s,]+", _fdf.read()) if x.strip()]
        else:
            target_cns = [x.strip() for x in raw_fd.split(",") if x.strip()]
        target_cns = list(dict.fromkeys(target_cns))
        console.print(f"[bold cyan]🔄 [P0-3] 강제 상세 재수집 시작: {len(target_cns)}건[/bold cyan]")

        from core.backfill_court_photos import (
            LOCATION_TO_COURT_CODE,
            MOBILE_PHOTOS_DIR,
            convert_local_to_webp,
            resolve_court_code,
            to_api_cs_no,
        )
        crawler = AuctionCrawler(headless=not args.no_headless)
        with sqlite3.connect(DB_FILE_PATH) as _conn:
            _conn.row_factory = sqlite3.Row
            ph = ",".join(["?"] * len(target_cns))
            db_rows = [dict(r) for r in _conn.execute(
                f"SELECT case_number, location, court_name, usage, appraisal, min_bid FROM auction_items WHERE case_number IN ({ph})",
                target_cns,
            ).fetchall()]

        def _loc_first_court(loc: str, court_name: str) -> str:
            if "인천" in (loc or ""):
                return "B000240"
            for kw, code in LOCATION_TO_COURT_CODE.items():
                if kw in (loc or ""):
                    return code
            return resolve_court_code(court_name or "", loc or "")

        extra_headers = {"Accept": "application/json", "sc-pgmid": "PGJ151F01", "sc-userid": "SYSTEM"}
        fetch_js = f"""
        async ([csNo, cortOfcCd]) => {{
            const resp = await fetch('/pgj/pgj15B/selectAuctnCsSrchRslt.on', {{
                method: 'POST',
                headers: {{'Content-Type': 'application/json; charset=UTF-8', ...{json.dumps(extra_headers)}}},
                credentials: 'same-origin',
                body: JSON.stringify({{dma_srchGdsDtlSrch: {{csNo, cortOfcCd, dspslGdsSeq: '1', pgmId: 'PGJ151F01'}}}})
            }});
            if (!resp.ok) return {{error: resp.status}};
            return await resp.json();
        }}
        """
        fetch_curst_js = f"""
        async ([csNo, cortOfcCd]) => {{
            const resp = await fetch('/pgj/pgj15B/selectCurstExmndc.on', {{
                method: 'POST',
                headers: {{'Content-Type': 'application/json; charset=UTF-8', ...{json.dumps(extra_headers)}}},
                credentials: 'same-origin',
                body: JSON.stringify({{dma_srchCurstExmn: {{cortOfcCd, csNo, auctnInfOriginDvsCd: '2', ordTsCnt: ''}}}})
            }});
            if (!resp.ok) return {{error: resp.status}};
            return await resp.json();
        }}
        """

        ok_cnt = fail_cnt = 0
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True, args=["--disable-blink-features=AutomationControlled", "--no-sandbox"])
            ctx = await browser.new_context(
                user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
                locale="ko-KR",
            )
            page = await ctx.new_page()
            await page.goto("https://www.courtauction.go.kr/pgj/index.on?w2xPath=/pgj/ui/pgj100/PGJ151F00.xml", wait_until="networkidle", timeout=45000)

            base_d = os.path.dirname(os.path.abspath(__file__))
            os.makedirs(MOBILE_PHOTOS_DIR, exist_ok=True)
            with sqlite3.connect(DB_FILE_PATH) as _conn:
                for row in db_rows:
                    cn = row["case_number"]
                    api_cs = to_api_cs_no(cn)
                    cort = _loc_first_court(row.get("location") or "", row.get("court_name") or "")
                    alt_cort = resolve_court_code(row.get("court_name") or "", row.get("location") or "")
                    cand_corts = list(dict.fromkeys([cort, alt_cort]))
                    raw_detail = {}
                    matched_cort = cort
                    loc_nospace = (row.get("location") or "").replace(" ", "")
                    for cc in cand_corts:
                        try:
                            det = await page.evaluate(fetch_js, [api_cs, cc])
                            if det and not det.get("error"):
                                dma_t = (det.get("data") or {}).get("dma_result") or {}
                                gds_t = dma_t.get("dspslGdsDxdyInfo") or {}
                                if gds_t or dma_t.get("csBaseInfo"):
                                    # 다른 법원의 동일 사건번호 오매칭 방지: 시군구 토큰이 소재지에 있는지 확인
                                    _obj_t = (dma_t.get("dspslGdsObjLst") or [{}])[0] if isinstance(dma_t.get("dspslGdsObjLst"), list) and dma_t.get("dspslGdsObjLst") else {}
                                    _sgg_t = str((_obj_t or {}).get("adongSggNm") or "").strip()
                                    _sgg_tok = _sgg_t.split()[0] if _sgg_t else ""
                                    if _sgg_tok and _sgg_tok != "검단구" and _sgg_tok not in loc_nospace:
                                        console.print(f"[yellow]⚠️ [P0-3 법원불일치 스킵] {cn} (cort={cc}, sgg={_sgg_t}, loc={row.get('location')})[/yellow]")
                                        continue
                                    raw_detail = det
                                    matched_cort = cc
                                    break
                        except Exception:
                            pass
                        await asyncio.sleep(0.25)

                    ok, resp_cs = crawler._verify_detail_cs_no(raw_detail, api_cs)
                    if not ok:
                        console.print(f"[yellow]⚠️ [P0-3 불일치] {cn} 요청={api_cs} 응답={resp_cs} — 1회 재시도[/yellow]")
                        await asyncio.sleep(0.8)
                        raw_detail = await page.evaluate(fetch_js, [api_cs, matched_cort])
                        ok, resp_cs = crawler._verify_detail_cs_no(raw_detail, api_cs)
                        if not ok or not raw_detail:
                            console.print(f"[red]🚨 [P0-3 폐기] {cn} 재시도 불일치({resp_cs}) — curst_checked=0 유지[/red]")
                            _conn.execute("UPDATE auction_items SET curst_checked = 0 WHERE case_number = ?", (cn,))
                            fail_cnt += 1
                            continue

                    if not ((raw_detail.get("data") or {}).get("dma_result") or {}):
                        console.print(f"[yellow]⚠️ [P0-3 빈 상세] {cn} (cort={matched_cort})[/yellow]")
                        fail_cnt += 1
                        continue

                    raw_curst = {}
                    try:
                        raw_curst = await page.evaluate(fetch_curst_js, [api_cs, matched_cort])
                        if not raw_curst or raw_curst.get("error"):
                            raw_curst = {}
                    except Exception:
                        raw_curst = {}

                    dinfo = crawler._parse_detail_json(raw_detail, raw_curst=raw_curst, expected_cs_no=api_cs)
                    raw_photos_val = dinfo.get("photos")
                    if isinstance(raw_photos_val, str):
                        try:
                            raw_photos_val = json.loads(raw_photos_val)
                        except Exception:
                            raw_photos_val = []
                    if not isinstance(raw_photos_val, list):
                        raw_photos_val = []
                    webp_photos = []
                    for p_rel in raw_photos_val:
                        if isinstance(p_rel, str) and p_rel.startswith("/photos/") and p_rel.endswith(".jpg"):
                            fname = os.path.basename(p_rel)
                            src_jpg = os.path.join(base_d, "attachments", "photos", fname)
                            webp_name = fname[:-4] + ".webp"
                            dest_webp = os.path.join(MOBILE_PHOTOS_DIR, webp_name)
                            if os.path.exists(src_jpg) and convert_local_to_webp(src_jpg, dest_webp):
                                webp_photos.append(f"/photos/{webp_name}")
                            else:
                                webp_photos.append(p_rel)
                        elif isinstance(p_rel, str):
                            webp_photos.append(p_rel)
                    p_url = webp_photos[0] if webp_photos else ""
                    new_usage = dinfo.get("usage") or row.get("usage") or ""
                    new_min_bid = dinfo.get("min_bid") or row.get("min_bid") or 0
                    new_prev = dinfo.get("prev_min_bid") or new_min_bid
                    sr_val = dinfo.get("special_rights")
                    sr_json = sr_val if isinstance(sr_val, str) else json.dumps(sr_val or [], ensure_ascii=False)

                    _conn.execute("""
                        UPDATE auction_items SET
                            area_m2 = ?, area_pyeong = ?, floor = ?,
                            legal_div_no = ?, addr_sgg = ?, addr_emd = ?,
                            court_name = ?, usage = ?,
                            remarks = ?, special_rights = ?, rights_list = ?,
                            photo_url = ?, photos = ?,
                            prev_min_bid = ?, failed_count = ?, min_bid = ?, auction_date = ?,
                            bid_history_json = ?, court_usg_cd = ?,
                            curst_checked = ?, curst_summary = ?,
                            tenant_registration_date = ?, tenant_deposit = ?, is_payout_requested = ?,
                            last_updated = datetime('now', 'localtime')
                        WHERE case_number = ?
                    """, (
                        float(dinfo.get("area_m2") or 0),
                        float(dinfo.get("area_pyeong") or 0),
                        int(dinfo.get("floor") or 0),
                        dinfo.get("legal_div_no") or "",
                        dinfo.get("addr_sgg") or "",
                        dinfo.get("addr_emd") or "",
                        dinfo.get("court_name") or row.get("court_name") or "",
                        new_usage,
                        dinfo.get("remarks") or "",
                        sr_json,
                        json.dumps(dinfo.get("rights_list") or [], ensure_ascii=False),
                        p_url,
                        json.dumps(webp_photos, ensure_ascii=False),
                        int(new_prev),
                        int(dinfo.get("failed_count") or 0),
                        int(new_min_bid),
                        dinfo.get("auction_date") or "",
                        dinfo.get("bid_history_json") or "[]",
                        dinfo.get("court_usg_cd") or "",
                        int(dinfo.get("curst_checked") or 0),
                        dinfo.get("curst_summary") or "",
                        dinfo.get("tenant_registration_date") or "미상",
                        int(dinfo.get("tenant_deposit") or 0),
                        1 if dinfo.get("is_payout_requested") else 0,
                        cn,
                    ))
                    ok_cnt += 1
                    console.print(f"[green]✅ [P0-3] {cn} 재수집 완료 (sgg={dinfo.get('addr_sgg')}, photos={len(webp_photos)})[/green]")
                    await asyncio.sleep(0.35)
                _conn.commit()
            await browser.close()
        console.print(f"[bold green]🎉 [P0-3] 완료: 성공 {ok_cnt}건 / 실패 {fail_cnt}건[/bold green]")
        return

    # ── DB 전체 재분석 모드 ──────────────────────────────────────────────────
    if args.reanalyze_db:
        engine = RightsAnalysisEngine()
        analyzer = AuctionAnalyzer(api_key=args.api_key)
        with sqlite3.connect(DB_FILE_PATH) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute("SELECT * FROM auction_items").fetchall()

        console.print(f"[bold yellow]🔄 DB 재분석 시작: {len(rows)}개 물건[/bold yellow]")
        for row in rows:
            item = dict(row)
            item['rights_list'] = json.loads(item['rights_list']) if item['rights_list'] else []
            item['is_payout_requested'] = bool(item['is_payout_requested'])

            malso_dt = engine.find_malso_standard(item['rights_list'])
            tenant_dt = engine.parse_date(item.get('tenant_registration_date') or '')
            rights_report = engine.analyze_tenant_risk(
                malso_dt, tenant_dt, item.get('tenant_deposit', 0), item['is_payout_requested'],
                appraisal=item.get('appraisal', 0),
                min_bid=item.get('min_bid', 0),
                failed_count=item.get('failed_count', 0),
            )
            ai_report = analyzer.analyze_item(item, rights_report)
            db_agent.upsert_auction_item(item, ai_report, rights_report)
            disc = round((1 - item['min_bid'] / item['appraisal']) * 100) if item['appraisal'] else 0
            console.print(f"  [dim]{item['case_number']}[/dim] → "
                          f"[{'green' if ai_report['score'] >= 70 else 'yellow' if ai_report['score'] >= 40 else 'red'}]"
                          f"{ai_report['score']}점 {ai_report['grade']}[/] "
                          f"(할인 {disc}%, 유찰 {item.get('failed_count', 0)}회)")
        console.print(f"[bold green]✅ DB 재분석 완료[/bold green]")
        return
    crawler = AuctionCrawler(headless=not args.no_headless)
    engine = RightsAnalysisEngine()
    analyzer = AuctionAnalyzer(api_key=args.api_key)

    # 지역에 따라 법원 목록 결정 (서울 5 + 경기 9 + 인천 2 = 총 16개 수도권 법원)
    all_known_courts = {**SEOUL_COURTS, **GYEONGGI_COURTS, **INCHEON_COURTS}
    if args.region == "서울":
        court_list = SEOUL_COURTS
    elif args.region == "경기":
        court_list = GYEONGGI_COURTS
    elif args.region == "인천":
        court_list = INCHEON_COURTS
    elif args.region in ("전체", "수도권"):
        court_list = all_known_courts
    else:
        court_list = {args.region: all_known_courts.get(args.region, "")}

    console.print(f"[bold yellow]🔍 {args.region} 전체 법원 수집 시작 (법원 {len(court_list)}개, 법원당 최대 {args.max_items}개)[/bold yellow]")

    try:
        from core.market_matcher import MarketMatcher, detect_share_sale
        market_matcher = MarketMatcher()
    except Exception:
        market_matcher = None

    def _build_rule_report(item_d: dict, rights_r: dict) -> dict:
        rl = rights_r.get('risk_level', 'SAFE')
        app_v = item_d.get('appraisal') or 0
        min_v = item_d.get('min_bid') or 0
        disc_v = round((1 - min_v / app_v) * 100, 1) if app_v > 0 and min_v > 0 else 0.0
        if rl == "CRITICAL":
            score, grade = 25, "D"
        elif rl == "WARNING":
            score, grade = 55, "C"
        else:
            if disc_v >= 30:
                score, grade = 88, "A"
            elif disc_v >= 15:
                score, grade = 78, "B"
            else:
                score, grade = 68, "B"

        # 특수권리(지분매각 등) 태그가 있는데 SAFE 등급이 나오면 과대평가된 것이다.
        # 지분매각은 전체 시세 대비 지분만 취득하고 배타적 점유도 불가하므로 등급·매수신호를 보수적으로 낮춘다.
        try:
            is_share_sale, share_ratio = detect_share_sale(item_d)
        except Exception:
            is_share_sale, share_ratio = False, None
        share_note = ""
        if is_share_sale:
            _downgrade = {"S": (70, "A"), "A": (60, "B"), "B": (45, "C"), "C": (35, "D")}
            if grade in _downgrade:
                score, grade = _downgrade[grade]
            score = max(20, score)
            ratio_txt = f" {share_ratio:.0%}" if share_ratio else ""
            share_note = f" | 지분매각({ratio_txt.strip() or '지분'}) 물건: 배타적 점유 불가·공유자 우선매수권 주의"

        risks = [rights_r.get('reason', '현장 임장 및 관리비 확인 필수')]
        if is_share_sale:
            risks.append("지분매각 물건입니다. 전체 물건이 아닌 지분만 취득하므로 단독 점유·처분이 어렵고 공유자 우선매수권 행사 시 낙찰이 무효가 될 수 있습니다. 시세 비교도 지분 비율 기준으로 해석해야 합니다.")

        return {
            "score": score,
            "grade": grade,
            "verdict": f"시스템 정밀 권리분석 ({rl}): {rights_r.get('reason', '권리 상태 양호')} (할인율 {disc_v}%){share_note}",
            "buy_signal": rl == "SAFE" and disc_v >= 15 and not is_share_sale,
            "expected_yield": "6~9%" if rl == "SAFE" else "보수적 접근 필요",
            "suggested_bid": f"{int(min_v * 1.03):,}원 부근" if min_v > 0 else "입찰가 산정 대기",
            "extinguished_rights": ["말소기준권리 이후 후순위 제한물권 일체"],
            "retained_rights": ["선순위 임차보증금 인수 주의" if rl == "CRITICAL" else "없음"],
            "key_points": [f"감정가 대비 {disc_v}% 할인 매물", f"유찰 {item_d.get('failed_count', 0)}회 진행"],
            "risks": risks,
            "analysis_detail": f"법원 현황조사서 및 매각물건명세서 기반 자동 권리분석 완료 물건입니다. 권리 위험도는 [{rl}]이며, 상세 모달에서 [실시간 재분석]을 누르시면 GPT-4o-mini 심층 컨설팅 리포트를 즉시 받아보실 수 있습니다.",
            "ai_model": "Rule-Engine"
        }

    items = []
    change_history = []
    final_results = []
    _dump_done = False

    for court_name, b_code in court_list.items():
        label = f"{court_name} ({b_code})" if b_code else court_name
        console.print(f"\n[cyan]📍 {label} 검색 중...[/cyan]")
        try:
            _dump_path = args.debug_dump if (args.debug_dump and not _dump_done) else ""
            court_items = await crawler.search(region=court_name, max_items=args.max_items, court_code=b_code,
                                               debug_dump_path=_dump_path)
            if _dump_path and court_items:
                _dump_done = True
            if court_items:
                console.print(f"[green]  ✅ {court_name}: 신규/변경 {len(court_items)}개 상세 수집 완료 -> 즉시 DB 저장 중...[/green]")
                items.extend(court_items)
                for item in court_items:
                    malso_dt = engine.find_malso_standard(item['rights_list'])
                    tenant_dt = engine.parse_date(item.get('tenant_registration_date'))
                    rights_report = engine.analyze_tenant_risk(
                        malso_dt, tenant_dt, item['tenant_deposit'], item['is_payout_requested'],
                        appraisal=item.get('appraisal', 0),
                        min_bid=item.get('min_bid', 0),
                        failed_count=item.get('failed_count', 0),
                    )
                    existing_item = db_agent.get_existing_item(item['case_number'])
                    if existing_item and is_other_court(existing_item.get('court_name'), item.get('court_name')):
                        continue  # 다른 법원의 동일 사건번호 — 시세 갱신까지 모두 생략
                    is_price_changed = existing_item and existing_item['min_bid'] != item['min_bid']
                    is_tenant_changed = existing_item and (
                        existing_item.get('tenant_registration_date') != item.get('tenant_registration_date') or
                        existing_item.get('tenant_deposit') != item.get('tenant_deposit')
                    )
                    use_cache = existing_item and not is_price_changed and not is_tenant_changed and not args.force_reanalyze

                    if use_cache:
                        ai_report = existing_item['ai_report_json']
                        if isinstance(ai_report, str):
                            try:
                                ai_report = json.loads(ai_report)
                            except Exception:
                                ai_report = {}
                        if item.get('tenants_list'):
                            ai_report['tenants'] = item['tenants_list']
                        status_flag = "UNCHANGED"
                        prev_min_bid = existing_item['min_bid']
                        db_agent.upsert_auction_item(item, ai_report, rights_report)
                    else:
                        # 스마트 하이브리드: 아파트/오피스텔/상가 중 감정가/최저가 정상이고 특수권리/치명적 위험이 없는 핵심 물건은 GPT-4o-mini, 그 외 대량 물건은 Rule-Engine 즉시 처리
                        u_type = item.get('usage') or ''
                        is_prime = (
                            item.get('appraisal', 0) > 0 and
                            item.get('min_bid', 0) > 0 and
                            rights_report.get('risk_level') != 'CRITICAL' and
                            any(k in u_type for k in ('아파트', '오피스텔', '상가'))
                        )
                        if is_prime and not args.fast_rule:
                            ai_report = analyzer.analyze_item(item, rights_report)
                        else:
                            ai_report = _build_rule_report(item, rights_report)
                        if item.get('tenants_list'):
                            ai_report['tenants'] = item['tenants_list']
                        status_flag, prev_min_bid = db_agent.upsert_auction_item(item, ai_report, rights_report)

                    # 네이버 시세 매칭 및 진짜 안전마진 즉시 업데이트
                    if market_matcher:
                        try:
                            full_row = db_agent.get_existing_item(item['case_number']) or item
                            m_res = market_matcher.match_item(full_row)
                            with sqlite3.connect(DB_FILE_PATH) as _mconn:
                                _mconn.execute("""
                                    UPDATE auction_items
                                    SET market_price=?, safety_margin=?, market_discount_pct=?,
                                        market_match_count=?, market_match_level=?, est_monthly_rent=?, rental_yield=?
                                    WHERE case_number=?
                                """, (
                                    m_res["market_price"], m_res["safety_margin"], m_res["market_discount_pct"],
                                    m_res["market_match_count"], m_res["market_match_level"],
                                    m_res["est_monthly_rent"], m_res["rental_yield"], item['case_number']
                                ))
                                _mconn.commit()
                        except Exception:
                            pass

                    final_results.append({**item, "rights": rights_report, "ai": ai_report})
                    change_history.append({
                        "case_number": item['case_number'],
                        "location": item['location'],
                        "status": status_flag,
                        "current_min": item['min_bid'],
                        "prev_min": prev_min_bid if prev_min_bid else item['min_bid']
                    })
            else:
                console.print(f"[yellow]  ⚠️ {court_name}: 신규/변경 물건 없음[/yellow]")
        except Exception as e:
            console.print(f"[red]  ❌ {court_name} 수집 실패: {e}[/red]")
            log_error_event(
                category=_classify_exception(e),
                message=f"{court_name} 수집 실패 — {e}",
                context={"court": court_name, "b_code": b_code},
                exc=e,
            )

    if not items:
        console.print("[bold green]✅ 모든 물건이 최신 상태이거나 추가 수집할 물건이 없습니다.[/bold green]")
        return

    # ==========================================
    # 📊 실시간 경매 물건 업데이트 에이전트 대시보드 출력
    # ==========================================
    console.print("\n" + "═"*90)
    console.print("   [bold magenta]📡 실시간 법원경매 에이전트 변경 감지 모니상황 (SQLite DB 동기화)[/bold magenta]")
    console.print("═"*90 + "\n")

    history_table = Table(box=None, padding=(0, 2), expand=True)
    history_table.add_column("📋 사건번호", style="bold white")
    history_table.add_column("📍 소재지", style="dim")
    history_table.add_column("📢 상태", style="bold")
    history_table.add_column("💰 이전 최저가", style="dim", justify="right")
    history_table.add_column("📉 최신 최저가", style="bold yellow", justify="right")
    history_table.add_column("⚡ 변동 내역", style="cyan")

    for chg in change_history:
        status_style = "green" if chg['status'] == "NEW" else "bold red" if chg['status'] == "UPDATED" else "dim white"
        status_text = "✨ 신규" if chg['status'] == "NEW" else "📉 유찰(감액)" if chg['status'] == "UPDATED" else "⏸️ 변동없음"
        
        diff_text = "-"
        if chg['status'] == "UPDATED":
            diff_amount = chg['prev_min'] - chg['current_min']
            diff_pct = (diff_amount / chg['prev_min']) * 100
            diff_text = f"[bold red]▼ {diff_amount:,}원 (-{diff_pct:.1f}%)[/bold red]"
        elif chg['status'] == "NEW":
            diff_text = "[bold green]최초 동기화 등록[/bold green]"

        history_table.add_row(
            chg['case_number'],
            chg['location'][:25] + "..." if len(chg['location']) > 25 else chg['location'],
            f"[{status_style}]{status_text}[/{status_style}]",
            f"{chg['prev_min']:,}원",
            f"{chg['current_min']:,}원",
            diff_text
        )
    console.print(Panel(history_table, title="[bold white]🔄 실시간 데이터베이스 변경 로그[/bold white]", border_style="magenta"))

    console.print("\n" + "="*90)
    console.print(f"  [bold cyan]🏠 실시간 법원경매 분석 리포트 ({args.region})[/bold cyan]")
    console.print("="*80 + "\n")

    for i, res in enumerate(final_results):
        ai = res['ai']
        rights = res['rights']
        
        risk_color = "red" if rights['risk_level'] == "CRITICAL" else "yellow" if rights['risk_level'] == "WARNING" else "green"
        score_color = "green" if ai['score'] >= 70 else "yellow" if ai['score'] >= 40 else "red"

        summary_text = Text()
        summary_text.append(f"📍 소재지: {res['location']}\n", style="bold white")
        summary_text.append(f"💰 감정가: {res['appraisal']:,}원  |  ", style="dim")
        summary_text.append(f"📉 최저가: {res['min_bid']:,}원\n", style="bold yellow")
        summary_text.append(f"⚖️ 권리위험: {rights['risk_level']}", style=f"bold {risk_color}")
        summary_text.append(f" ({rights['reason']})\n", style="dim")
        summary_text.append(f"🎯 AI 점수: {ai['score']}점 ({ai['grade']}등급)", style=f"bold {score_color}")

        console.print(Panel(summary_text, title=f"물건 #{i+1}: {res['case_number']}", expand=True, border_style="cyan"))

        detail_table = Table(show_header=False, box=None, padding=(0, 2), expand=True)
        detail_table.add_row("💡 한줄 판정", ai.get('verdict', 'N/A'))
        detail_table.add_row("📈 예상 수익률", f"[bold green]{ai.get('expected_yield', 'N/A')}[/bold green]")
        detail_table.add_row("🎯 추천 입찰가", f"[bold yellow]{ai.get('suggested_bid', '정보없음')}[/bold yellow]")
        detail_table.add_row("🎯 매수 신호", "✅ [bold green]BUY[/bold green]" if ai.get('buy_signal') else "❌ [bold red]PASS[/bold red]")
        console.print(detail_table)

        rights_table = Table(title="[bold white]📋 등기부 소멸 및 인수 가이드라인[/bold white]", box=None, padding=(0, 1), expand=True)
        rights_table.add_column("🗑️ 소멸(삭제)되는 권리 (안전)", style="green", ratio=1)
        rights_table.add_column("⚠️ 낙찰자가 인수하는 권리 (위험)", style="red", ratio=1)
        
        ext_list = ai.get('extinguished_rights', [])
        ret_list = ai.get('retained_rights', [])
        max_len = max(len(ext_list), len(ret_list))
        for idx in range(max_len):
            ext_val = f"• {ext_list[idx]}" if idx < len(ext_list) else ""
            ret_val = f"• {ret_list[idx]}" if idx < len(ret_list) else ""
            rights_table.add_row(ext_val, ret_val)
        console.print(Panel(rights_table, border_style="dim"))

        points_content = "\n".join([f" • {p}" for p in ai.get('key_points', [])])
        risks_content = "\n".join([f" • {r}" for r in ai.get('risks', [])])
        console.print(Columns([
            Panel(points_content, title="[green]투자 포인트[/green]", border_style="green", expand=True),
            Panel(risks_content, title="[red]핵심 리스크[/red]", border_style="red", expand=True)
        ]))
        
        console.print(f"\n[dim]📝 전문가 분석: {ai.get('analysis_detail', '상세 내용 없음')}[/dim]")
        console.print("\n" + "┈" * 80 + "\n")

if __name__ == "__main__":
    asyncio.run(main())