from datetime import date, timedelta

import pytest

import core.villa_transactions as vt
from core.resale_tracker import ApiDenied

ITEM = {"location": "서울특별시 강서구 화곡동 353-43 뷰티쉐르빌353 제5층 제501호", "usage": "다세대/빌라",
        "addr_emd": "화곡동", "area_m2": 30.0, "legal_div_no": "1150000000", "min_bid": 100_000_000}
TODAY = date.today()


def trade(price, days=20, **kw):
    return {"date": TODAY - timedelta(days=days), "price": price, "area_m2": 30.5, "floor": 3, "dong": "화곡동",
            "jibun": "353-43", "name": "뷰티쉐르빌353", "dealing": "중개거래", "cancelled": False, **kw}


@pytest.fixture
def api(monkeypatch, tmp_path):
    state = {"trades": [], "calls": [], "error": None}

    def fake(key, service, code, ym):
        state["calls"].append((service, code, ym))
        if state["error"]:
            raise state["error"]
        return [t for t in state["trades"] if t["date"].strftime("%Y%m") == ym]

    monkeypatch.setattr(vt, "fetch_trades", fake)
    monkeypatch.setattr(vt, "load_key", lambda: "k")
    monkeypatch.setattr(vt, "CACHE_PATH", str(tmp_path / "cache.sqlite"))
    monkeypatch.setattr(vt, "DB_PATH", str(tmp_path / "none.sqlite"))
    monkeypatch.setattr(vt, "_codes", {})
    return state


def test_same_building_latest_brokered_trade_only(api):
    api["trades"] = [trade(150_000_000, 40), trade(160_000_000, 10), trade(10_000_000, 1, dealing="직거래"),
                     trade(20_000_000, 2, cancelled=True), trade(900_000_000, 3, jibun="1-1", name="다른빌")]
    info = vt.get_villa_trade_info(ITEM, fetch=True)
    assert info["recent_price"] == 160_000_000 and info["discount_pct_vs_min"] == 37.5
    assert [t["price"] for t in info["nearby_trades"] if t["is_subject"]] == [160_000_000, 150_000_000]
    assert [t["price"] for t in info["nearby_trades"] if not t["is_subject"]] == [900_000_000]
    assert info["discount_pct_vs_win"] is None  # 낙찰가 없음
    assert vt.get_villa_trade_info(ITEM) == info  # 캐시만 읽어도 같은 값


def test_no_same_building_trade_returns_none(api):
    api["trades"] = [trade(900_000_000, jibun="1-1", name="다른빌")]
    assert vt.get_villa_trade_info(ITEM, fetch=True) is None


def test_cache_only_never_calls_api(api):
    assert vt.get_villa_trade_info(ITEM) is None and api["calls"] == []


@pytest.mark.parametrize("error", [ApiDenied("HTTP 403"), TimeoutError(), ValueError("bad xml")])
def test_api_failure_returns_none(api, error):
    api["error"] = error
    assert vt.get_villa_trade_info(ITEM, fetch=True) is None


def test_no_area_or_non_housing_returns_none(api):
    api["trades"] = [trade(150_000_000)]
    assert vt.get_villa_trade_info({**ITEM, "area_m2": 0}, fetch=True) is None
    assert vt.get_villa_trade_info({**ITEM, "usage": "자동차"}, fetch=True) is None


def test_agent_advisor_passes_item_dict():
    import inspect
    import core.agent_advisor as aa
    src = inspect.getsource(aa)
    assert src.count("get_villa_trade_info(d)") == 2 and "get_villa_trade_info(item_dict, fetch=True)" in src
