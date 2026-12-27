import sqlite3
from datetime import date

from core.case_identity import has_detail, is_other_court
from core.geocoder import geocode_address, katec_to_wgs84
from core.refresh_past_items import api_case_no, read_detail
from core.resale_tracker import acquisition_tax, match, parse_address, to_result, transfer_tax
from export_mobile_feed import parse_deposit_rate


def test_court_identity():
    assert is_other_court("성남지원", "안산지원")
    assert not is_other_court("수원지방법원 평택지원", "평택지원")
    assert not is_other_court("", "평택지원")


def test_scanner_does_not_merge_other_court(tmp_path):
    from auto_crawling import AuctionDBAgent
    from core.fast_metro_scanner import upsert_scanned_rows

    db = str(tmp_path / "t.sqlite")
    AuctionDBAgent(db)
    conn = sqlite3.connect(db)  # 새 DB 에는 없는 컬럼 (운영 DB 에는 존재)
    have = {r[1] for r in conn.execute("PRAGMA table_info(auction_items)")}
    for col in ("lat REAL", "lng REAL", "court_name TEXT", "is_favorite INTEGER DEFAULT 0", "photo_url TEXT", "photos TEXT"):
        if col.split()[0] not in have:
            conn.execute(f"ALTER TABLE auction_items ADD COLUMN {col}")
    conn.commit()
    conn.close()
    row = dict(case_number="2025타경953", location="인천광역시 연수구 송도동 190-2", usage="아파트",
               appraisal=918_000_000, min_bid=642_600_000, failed_count=1, auction_date="20261130",
               area_m2=116.0, area_pyeong=35.1, floor=33, addr_sgg="연수구", addr_emd="송도동",
               remarks="", lat=37.4, lng=126.66, court_name="인천지방법원")
    upsert_scanned_rows(db, [row])
    upsert_scanned_rows(db, [dict(row, location="서울특별시 관악구 봉천동 635-588", appraisal=2_048_960_320,
                                  min_bid=1_639_168_000, court_name="서울중앙지방법원")])
    upsert_scanned_rows(db, [dict(row, remarks="매수신청보증금 최저매각가격의 20%")])
    got = sqlite3.connect(db).execute("SELECT appraisal, min_bid, remarks FROM auction_items").fetchone()
    assert got[:2] == (918_000_000, 642_600_000)
    assert "20%" in got[2]


def test_deposit_rate():
    assert parse_deposit_rate("특별매각조건 매수신청보증금 최저매각가격의 20%") == 0.2
    assert parse_deposit_rate("매수보증금은 최저매각가격의 10분의 2임") == 0.2
    assert parse_deposit_rate("재매각임.") == 0.1
    assert parse_deposit_rate("임차보증금 100,000,000원, 지분 2/10") == 0.1


def test_katec_conversion_matches_pyproj_reference():
    lat, lng = katec_to_wgs84(284013, 560685)
    assert abs(lat - 37.641179) < 1e-5 and abs(lng - 126.683545) < 1e-5


def test_taxes():
    assert acquisition_tax(500_000_000, 84, "apt")[0] == 5_500_000
    assert acquisition_tax(750_000_000, 84, "apt")[1] == 0.022
    assert acquisition_tax(200_000_000, 30, "offi")[0] == 9_200_000
    assert transfer_tax(102_500_000, 100)[0] == 77_000_000
    assert transfer_tax(102_500_000, 400)[0] == 66_000_000
    assert transfer_tax(102_500_000, 800)[0] == int(round((100_000_000 * 0.35 - 15_440_000) * 1.1))
    assert transfer_tax(-5_000_000, 100)[0] == 0


def test_resale_match_and_net_return():
    addr = parse_address("서울특별시 관악구 봉천동 1717 관악푸르지오 119동 3층303호", "봉천동")
    item = dict(addr, sold=date(2026, 8, 1), floor=3, area_m2=84.2, service="apt", winning_bid=500_000_000,
                source="court", case_number="x", court_name="y", location="z", usage="아파트",
                result_date="2026-08-01", tenant_deposit=0)
    good = dict(date=date(2026, 10, 1), price=600_000_000, area_m2=84.9, floor=3, dong="봉천동",
                jibun="1717", name="관악푸르지오", dealing="중개거래", cancelled=False)
    bad = [dict(good, date=date(2026, 9, 1)), dict(good, floor=4), dict(good, area_m2=86.0),
           dict(good, dealing="직거래"), dict(good, cancelled=True), dict(good, jibun="1", name="다른단지")]
    assert match(item, bad) is None
    assert match(item, bad + [good]) == good
    r = to_result(item, good)
    assert r["holding_days"] == 16
    assert r["net_gain"] == 100_000_000 - r["acquisition_tax"] - r["transfer_tax"]


def test_blank_detail_is_rejected():
    assert not has_detail({"message": "조회되었습니다", "data": {"dma_result": {}, "ipcheck": True}})
    assert has_detail({"data": {"dma_result": {"dspslGdsDxdyInfo": {"aeeEvlAmt": 1}}}})


def test_past_date_refresh_reads_sold_and_resale():
    def day(ymd, price, code, kind="01"):
        return {"dxdyYmd": ymd, "tsLwsDspslPrc": price, "auctnDxdyRsltCd": code, "auctnDxdyKndCd": kind}

    dma = {"dspslGdsDxdyInfo": {"aeeEvlAmt": 312_000_000, "flbdNcnt": 5},
           "gdsDspslDxdyLst": [day("20260615", 74_911_000, "001"), day("20261214", 52_438_000, "002"),
                               day("20270125", 36_707_000, None)]}
    info = read_detail(dma, "20261225")
    assert (info["min_bid"], info["auction_date"], info["sold"]) == (36_707_000, "20270125", False)
    dma["gdsDspslDxdyLst"] = [day("20261214", 52_438_000, "001")]
    assert read_detail(dma, "20261225")["sold"]
    assert read_detail({}, "20261225") is None
    assert api_case_no("2025타경777") == "20250130000777"


def test_gimpo_janggi_does_not_capture_incheon():
    near = lambda p, q: abs(p[0] - q[0]) < 0.01 and abs(p[1] - q[1]) < 0.01
    assert near(geocode_address("경기도 김포시 장기동 2065-1"), (37.6418, 126.6726))
    assert not near(geocode_address("인천광역시 계양구 장기동 1"), (37.6418, 126.6726))


def test_resale_address_prefers_ri_over_addr_emd():
    from core.resale_tracker import parse_address
    assert parse_address("경기도 평택시 포승읍 만호리 574-7 더스위트하버 제8층 제815호", "포승읍")["dong"] == "만호리"
    assert parse_address("경기도 성남시 분당구 서현동 255-1 풍림 제3층", "분당구")["dong"] == "서현동"


def test_resale_one_trade_is_used_once():
    from datetime import date
    from core.resale_tracker import assign_trades
    trade = {"date": date(2026, 10, 28), "price": 38_000_000, "area_m2": 24.8, "floor": 4, "dong": "만호리",
             "jibun": "574-7", "name": "X", "dealing": "중개거래", "cancelled": False}
    base = {"sold": date(2026, 8, 13), "floor": 4, "area_m2": 24.82, "dong": "만호리", "jibun": "574-7",
            "names": set(), "service": "apt", "source": "onbid", "court_name": "c", "location": "l",
            "usage": "아파트", "result_date": "2026-08-13", "tenant_deposit": 0}
    pairs = [({**base, "case_number": n, "winning_bid": b}, [trade]) for n, b in (("a", 22_000_000), ("b", 23_000_000))]
    out = assign_trades(pairs)
    assert [(r["case_number"], r["same_trade_candidates"]) for r in out] == [("b", 2)]


def test_resale_address_drops_extra_lot_count():
    from core.resale_tracker import parse_address
    a = parse_address("경기도 의정부시 용현동 24-15 외 3필지 용현그랜드아파트 제102동 제9층 제902호")
    assert a["jibun"] == "24-15" and a["names"] == {"용현그랜드"}
