import pytest

from strategy_builder.core import data_fetcher as dfm
from tests.conftest import FakeResp


@pytest.mark.parametrize("env,expected", [("real", True), ("prod", True), ("REAL", True),
                                          ("demo", False), ("vps", False), ("", False)])
def test_is_real_env(env, expected):
    assert dfm.is_real_env(env) is expected


def test_to_int_handles_kis_strings():
    assert dfm._to_int("1,234") == 1234
    assert dfm._to_int("12.0") == 12
    assert dfm._to_int("") == 0
    assert dfm._to_int(None, -1) == -1
    assert dfm._to_int("abc") == 0
    assert dfm._to_float("2.5") == 2.5


def _balance_responder(api_url, tr_id, params):
    assert api_url.endswith("inquire-balance")
    return FakeResp(
        ok=True,
        output1=[
            {"pdno": "069500", "prdt_name": "KODEX 200", "hldg_qty": "2", "pchs_avg_pric": "40000.00",
             "prpr": "41000", "evlu_amt": "82000", "evlu_pfls_amt": "2000", "evlu_pfls_rt": "2.5"},
            {"pdno": "005930", "prdt_name": "삼성전자", "hldg_qty": "0", "pchs_avg_pric": "0",
             "prpr": "70000", "evlu_amt": "0", "evlu_pfls_amt": "0", "evlu_pfls_rt": "0"},
        ],
        output2=[{"dnca_tot_amt": "1,000,000", "tot_evlu_amt": "1082000",
                  "pchs_amt_smtl_amt": "80000", "evlu_amt_smtl_amt": "82000", "evlu_pfls_smtl_amt": "2000"}],
    )


def test_holdings_and_deposit_share_one_cached_call(fake_ka):
    dfm.clear_balance_cache()
    fake_ka._state["responder"] = _balance_responder

    holdings = dfm.get_holdings("demo")
    deposit = dfm.get_deposit("demo")

    assert len(fake_ka._state["calls"]) == 1  # 캐시로 1회 호출
    assert fake_ka._state["calls"][0]["tr_id"] == "VTTC8434R"
    assert list(holdings["stock_code"]) == ["069500"]  # 수량 0 제외
    assert holdings.iloc[0]["quantity"] == 2
    assert deposit["deposit"] == 1_000_000 and deposit["total_eval"] == 1_082_000

    dfm.clear_balance_cache()
    dfm.get_deposit("real")
    assert fake_ka._state["calls"][-1]["tr_id"] == "TTTC8434R"


def test_failed_balance_is_not_cached(fake_ka):
    dfm.clear_balance_cache()
    fake_ka._state["responder"] = lambda *a: FakeResp(ok=False, msg_cd="X", msg1="fail")
    assert dfm.get_holdings("demo").empty
    fake_ka._state["responder"] = _balance_responder
    assert not dfm.get_holdings("demo").empty  # 실패는 캐시되지 않아 즉시 재시도


def test_daily_prices_normalized_and_sorted(fake_ka):
    rows = [
        {"stck_bsop_date": "20260903", "stck_oprc": "100", "stck_hgpr": "110", "stck_lwpr": "90",
         "stck_clpr": "105", "acml_vol": "10"},
        {"stck_bsop_date": "20260901", "stck_oprc": "90", "stck_hgpr": "100", "stck_lwpr": "80",
         "stck_clpr": "95", "acml_vol": "20"},
        {},  # API 가 섞어 보내는 빈 행
    ]
    fake_ka._state["responder"] = lambda *a: FakeResp(ok=True, output2=rows)
    df = dfm.get_daily_prices("069500", days=10, env_dv="demo")
    assert list(df.columns) == ["date", "open", "high", "low", "close", "volume"]
    assert list(df["date"]) == ["20260901", "20260903"]
    assert df["close"].dtype.kind in "if"


def test_orderbook_falls_back_to_mid_price(fake_ka):
    output1 = {f"askp{i}": str(41000 + 50 * i) for i in range(1, 11)}
    output1.update({f"bidp{i}": str(41000 - 50 * i) for i in range(1, 11)})
    output1.update({f"askp_rsqn{i}": "1" for i in range(1, 11)})
    output1.update({f"bidp_rsqn{i}": "1" for i in range(1, 11)})
    output1.update({"hts_kor_isnm": "KODEX 200", "total_askp_rsqn": "10", "total_bidp_rsqn": "10"})
    fake_ka._state["responder"] = lambda *a: FakeResp(ok=True, output1=output1, output2={"stck_prpr": "0"})
    ob = dfm.get_orderbook("069500", "demo")
    assert ob["current_price"] == 41000
    assert ob["ask_prices"][0] == 41050 and ob["bid_prices"][0] == 40950


def test_is_trading_day_demo_returns_none(fake_ka):
    assert dfm.get_is_trading_day("20260922", "demo") is None
    fake_ka._state["responder"] = lambda *a: FakeResp(
        ok=True, output=[{"bass_dt": "20260922", "opnd_yn": "N"}, {"bass_dt": "20260923", "opnd_yn": "Y"}]
    )
    assert dfm.get_is_trading_day("20260922", "real") is False
    assert dfm.get_is_trading_day("20260923", "real") is True
    assert dfm.get_is_trading_day("20260930", "real") is None
