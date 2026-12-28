import json

from export_mobile_feed import export_resale


def _row(**kw):
    row = {
        "source": "onbid", "case_number": "0000-00000-000#1234567", "usage": "주거용건물 / 다세대주택",
        "location": "경기도 가상시 시험읍 시험리 999 제1동 제3층 제301호", "complex_name": "(999-0)",
        "floor": 3, "area_m2": 65.62, "winning_bid": 53_104_321, "result_date": "2026-08-20",
        "resale_price": 119_000_000, "resale_date": "2026-12-01", "holding_days": 58,
        "acquisition_tax": 584_100, "acquisition_tax_rate_pct": 1.1, "transfer_tax": 48_368_243,
        "transfer_tax_rate": "1년 미만 70%", "net_gain": 16_947_657, "net_return_pct": 31.6,
        "same_trade_candidates": 1,
    }
    row.update(kw)
    return row


def test_export_hides_unit_and_rounds(tmp_path):
    src, dst = tmp_path / "in.json", tmp_path / "out.json"
    src.write_text(json.dumps({"run_date": "2026-12-29", "matched_total": 1,
                               "tax_assumptions": [], "items": [_row()]}), encoding="utf-8")
    assert export_resale(str(src), str(dst)) == 1
    raw = dst.read_text(encoding="utf-8")
    for secret in ("301호", "999", "1234567", "case_number", "location"):
        assert secret not in raw
    item = json.loads(raw)["items"][0]
    assert item["region"] == "경기 가상시 시험읍"
    assert item["complex_name"] == "다세대주택"
    assert item["winning_bid"] == 53_100_000


def test_missing_input_keeps_existing_file(tmp_path):
    dst = tmp_path / "out.json"
    dst.write_text("keep", encoding="utf-8")
    assert export_resale(str(tmp_path / "none.json"), str(dst)) is None
    assert dst.read_text(encoding="utf-8") == "keep"


def test_complex_name_keeps_phase_number(tmp_path):
    src, dst = tmp_path / "in.json", tmp_path / "out.json"
    src.write_text(json.dumps({"run_date": "2026-12-29", "matched_total": 1, "tax_assumptions": [],
                               "items": [_row(complex_name="대송2차파인빌(207,208)동")]}), encoding="utf-8")
    export_resale(str(src), str(dst))
    assert json.loads(dst.read_text(encoding="utf-8"))["items"][0]["complex_name"] == "대송2차파인빌"
