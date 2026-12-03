"""data_fetcher 전체 함수 단위 테스트 (가짜 kis_auth, 네트워크 없음)

test_data_fetcher.py 와 겹치지 않게: 파싱 경계값, API 실패·예외·미인증 시 빈 반환, TR_ID 실전/모의,
분봉 필터, 미체결 (df, ok) 의미, 주문 취소 경로, 잔고 캐시 TTL·세대·단일 조회를 다룬다.
"""

import threading
import types
from datetime import datetime, timedelta

import pandas as pd
import pytest

from strategy_builder.core import data_fetcher as dfm
from tests.conftest import FakeResp


# ---------------------------------------------------------------------------
# 공통 헬퍼
# ---------------------------------------------------------------------------

def _fail(*_a):
    return FakeResp(ok=False, msg_cd="EGW00123", msg1="실패")


def _boom(*_a):
    raise RuntimeError("responder exploded")


@pytest.fixture
def no_url(fake_ka, monkeypatch):
    """인증 안 된 상태 (my_url 빈 값)"""
    monkeypatch.setitem(fake_ka._state, "trenv", fake_ka._state["trenv"]._replace(my_url=""))
    return fake_ka


@pytest.fixture
def fixed_now(monkeypatch):
    """data_fetcher.datetime.now() 를 고정한다. 반환 함수로 시각을 바꿀 수 있다."""
    holder = {"now": datetime(2026, 9, 29, 10, 0, 5)}

    class FixedDT(datetime):
        @classmethod
        def now(cls, tz=None):
            return holder["now"]

    monkeypatch.setattr(dfm, "datetime", FixedDT)

    def set_now(dt: datetime) -> None:
        holder["now"] = dt

    return set_now


@pytest.fixture
def clock(monkeypatch):
    """data_fetcher 가 보는 time.monotonic 만 바꾼다 (전역 time 모듈은 건드리지 않음)"""
    t = {"now": 1000.0}
    monkeypatch.setattr(dfm, "time", types.SimpleNamespace(monotonic=lambda: t["now"]))
    dfm.clear_balance_cache()
    yield t
    dfm.clear_balance_cache()


# ---------------------------------------------------------------------------
# 숫자 변환 경계값
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("value,expected", [
    ("1,234", 1234), (" 12 ", 12), ("1e3", 1000), ("12.9", 12), ("-1,234.9", -1234),
    ("", 0), ("   ", 0), (None, 0), ("abc", 0), ("inf", 0), ("-inf", 0), ("nan", 0),
    (float("inf"), 0), (7, 7), (7.8, 7), ("0", 0),
])
def test_to_int_boundaries(value, expected):
    assert dfm._to_int(value) == expected


def test_to_int_custom_default():
    assert dfm._to_int(None, -1) == -1
    assert dfm._to_int("abc", 5) == 5
    assert dfm._to_int("", 5) == 5  # 빈 값은 default
    assert dfm._to_int("inf", 9) == 9


@pytest.mark.parametrize("value,expected", [
    ("1,234.5", 1234.5), (" 12 ", 12.0), ("1e3", 1000.0), ("", 0.0), (None, 0.0), ("abc", 0.0),
    (3, 3.0), ("-0.5", -0.5),
])
def test_to_float_boundaries(value, expected):
    assert dfm._to_float(value) == expected


def test_to_float_default_and_non_finite():
    assert dfm._to_float(None, -1.5) == -1.5
    assert dfm._to_float("x", 2.0) == 2.0
    assert dfm._to_float("", 2.0) == 2.0
    # "inf"/"nan" 은 _to_int 와 같이 기본값 (2026-09-29: NaN 가격이 price <= 0 필터를 통과하던 문제)
    assert dfm._to_float("inf") == 0.0 and dfm._to_float("-inf", 1.0) == 1.0
    assert dfm._to_float("nan") == 0.0


@pytest.mark.parametrize("value,expected", [
    (None, None), ("", None), ("   ", None), ("abc", None), ("inf", None), ("nan", None),
    ("1,234", 1234), ("1e3", 1000), (" 12 ", 12), ("-5", -5), ("3.9", 3), (0, 0),
])
def test_to_int_or_none_boundaries(value, expected):
    assert dfm._to_int_or_none(value) == expected


# ---------------------------------------------------------------------------
# tr_id / 계좌 / 인증 확인
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("env,expected", [
    ("real", "TTTC0802U"), ("prod", "TTTC0802U"), (" Real ", "TTTC0802U"),
    ("demo", "VTTC0802U"), ("vps", "VTTC0802U"), ("unknown", "VTTC0802U"),
])
def test_tr_id_for(env, expected):
    assert dfm.tr_id_for("TTTC0802U", env) == expected


def test_account_params(fake_ka):
    assert dfm.account_params(fake_ka.getTREnv()) == {"CANO": "12345678", "ACNT_PRDT_CD": "01"}


def test_assert_trenv_ready(fake_ka, monkeypatch):
    assert dfm._assert_trenv_ready() is True
    monkeypatch.setitem(fake_ka._state, "trenv", fake_ka._state["trenv"]._replace(my_url=""))
    assert dfm._assert_trenv_ready("ctx") is False
    monkeypatch.setitem(fake_ka._state, "trenv", types.SimpleNamespace())  # my_url 속성 자체가 없음
    assert dfm._assert_trenv_ready() is False


def test_unauthenticated_returns_documented_empties(no_url):
    dfm.clear_balance_cache()
    assert dfm.get_daily_prices("069500").empty
    assert dfm.get_current_price("069500") == {}
    assert dfm.get_holdings_checked("demo") is None
    assert dfm.get_holdings("demo").empty
    assert dfm.get_deposit("demo") == {}
    assert dfm.get_buyable_amount("069500", 1000) == {"amount": 0, "quantity": 0}
    assert dfm.get_buyable_amount_checked("069500", 1000) is None
    assert dfm.get_orderbook("069500") == {}
    assert dfm.get_intraday_minutes("069500") == []
    assert dfm.get_news_titles("069500") == []
    assert dfm.get_investor_flows("069500").empty
    assert dfm.get_is_trading_day("20260929", "real") is None
    df, ok = dfm.get_pending_orders("demo")
    assert df.empty and ok is False
    res = dfm.cancel_order("0001", "069500", 1, env_dv="demo")
    assert res["success"] is False and res["order_no"] == "0001"
    assert no_url._state["calls"] == []  # 미인증이면 KIS 를 부르지 않는다


# ---------------------------------------------------------------------------
# 일봉
# ---------------------------------------------------------------------------

def test_daily_prices_params_tail_and_numeric(fake_ka, fixed_now):
    rows = [{"stck_bsop_date": f"202609{d:02d}", "stck_oprc": "1000", "stck_hgpr": "1100",
             "stck_lwpr": "900", "stck_clpr": str(1000 + d), "acml_vol": ""} for d in (5, 3, 4, 1, 2)]
    rows.append({"stck_bsop_date": "  ", "stck_clpr": "1"})  # 빈 날짜 행 제거
    fake_ka._state["responder"] = lambda *a: FakeResp(ok=True, output2=rows)
    df = dfm.get_daily_prices("069500", days=3, env_dv="real")
    assert list(df["date"]) == ["20260903", "20260904", "20260905"]
    assert list(df["close"]) == [1003, 1004, 1005]
    assert df["volume"].isna().all()  # 빈 문자열은 NaN (to_numeric coerce)
    call = fake_ka._state["calls"][-1]
    assert call["tr_id"] == "FHKST03010100"
    assert call["params"]["FID_INPUT_DATE_2"] == "20260929"
    assert call["params"]["FID_INPUT_DATE_1"] == "20260905"  # int(3*1.5)=4 + 20 = 24일 전


# 2026-09-29 수정: 쉼표 숫자도 변환 (_to_numeric_series)
def test_daily_prices_comma_numbers_follow_to_int_rule(fake_ka):
    rows = [{"stck_bsop_date": "20260901", "stck_oprc": "1,000", "stck_hgpr": "1,100", "stck_lwpr": "900",
             "stck_clpr": "1,050", "acml_vol": "12,345"}]
    fake_ka._state["responder"] = lambda *a: FakeResp(ok=True, output2=rows)
    df = dfm.get_daily_prices("069500", days=5, env_dv="demo")
    assert df.iloc[0]["close"] == 1050 and df.iloc[0]["volume"] == 12345


@pytest.mark.parametrize("responder", [
    _fail,
    lambda *a: FakeResp(ok=True, output2=[]),
    lambda *a: FakeResp(ok=True, output2=None),
    lambda *a: FakeResp(ok=True, output2="not-a-table"),  # DataFrame 생성 예외
    _boom,
])
def test_daily_prices_failures_return_empty(fake_ka, responder):
    fake_ka._state["responder"] = responder
    df = dfm.get_daily_prices("069500", days=5, env_dv="demo")
    assert isinstance(df, pd.DataFrame) and df.empty


# ---------------------------------------------------------------------------
# 현재가
# ---------------------------------------------------------------------------

def test_current_price_parses_numeric_strings(fake_ka):
    fake_ka._state["responder"] = lambda *a: FakeResp(ok=True, output={
        "stck_prpr": "41,030", "prdy_vrss": "-150", "prdy_ctrt": "-0.36", "stck_hgpr": "41,200",
        "stck_lwpr": "", "acml_vol": "1,234,567", "acml_tr_pbmn": "50,000,000,000",
        "w52_hgpr": "45000", "w52_lwpr": None,
    })
    info = dfm.get_current_price("069500", "real")
    assert info == {"price": 41030, "change": -150, "change_rate": -0.36, "high": 41200, "low": 0,
                    "volume": 1234567, "trade_value": 50_000_000_000, "w52_high": 45000, "w52_low": 0}
    call = fake_ka._state["calls"][-1]
    assert call["tr_id"] == "FHKST01010100" and call["params"]["FID_INPUT_ISCD"] == "069500"


def test_current_price_missing_output_gives_zeros(fake_ka):
    fake_ka._state["responder"] = lambda *a: FakeResp(ok=True)  # output 없음
    info = dfm.get_current_price("069500")
    assert info["price"] == 0 and set(info) >= {"price", "w52_low"}


@pytest.mark.parametrize("responder", [_fail, _boom, lambda *a: FakeResp(ok=True, output=["list"])])
def test_current_price_failures_return_empty_dict(fake_ka, responder):
    fake_ka._state["responder"] = responder
    assert dfm.get_current_price("069500") == {}


# ---------------------------------------------------------------------------
# 잔고 / 예수금
# ---------------------------------------------------------------------------

def _balance(output1=None, output2=None):
    def responder(api_url, tr_id, params):
        return FakeResp(ok=True, output1=output1, output2=output2)
    return responder


def test_holdings_checked_parses_commas_and_blanks(fake_ka, clock):
    fake_ka._state["responder"] = _balance(output1=[
        {"pdno": "069500", "prdt_name": "KODEX 200", "hldg_qty": "1,200", "pchs_avg_pric": "40,000.50",
         "prpr": "41,000", "evlu_amt": "", "evlu_pfls_amt": "-2,000", "evlu_pfls_rt": "-2.5"},
        {"pdno": "005930", "prdt_name": "삼성전자", "hldg_qty": "", "pchs_avg_pric": "0"},  # 0주 제외
        {"pdno": "000660", "prdt_name": "SK하이닉스", "hldg_qty": "abc"},  # 변환 불가 → 0 → 제외
    ], output2=[{}])
    df = dfm.get_holdings_checked("demo")
    assert list(df["stock_code"]) == ["069500"]
    row = df.iloc[0]
    assert row["quantity"] == 1200 and row["avg_price"] == 40000 and row["current_price"] == 41000
    assert row["eval_amount"] == 0 and row["profit_loss"] == -2000 and row["profit_rate"] == -2.5
    assert list(df.columns) == ["stock_code", "stock_name", "quantity", "avg_price", "current_price",
                                "eval_amount", "profit_loss", "profit_rate"]
    assert fake_ka._state["calls"][-1]["tr_id"] == "VTTC8434R"
    params = fake_ka._state["calls"][-1]["params"]
    assert params["CANO"] == "12345678" and params["INQR_DVSN"] == "02"


def test_holdings_none_vs_empty(fake_ka, clock):
    fake_ka._state["responder"] = _fail
    assert dfm.get_holdings_checked("demo") is None  # 조회 실패
    assert dfm.get_holdings("demo").empty  # 비-checked 는 빈 DataFrame

    fake_ka._state["responder"] = _balance(output1=[], output2=[{}])
    empty = dfm.get_holdings_checked("demo")
    assert empty is not None and empty.empty  # 무보유는 None 이 아니라 빈 DataFrame

    dfm.clear_balance_cache()
    fake_ka._state["responder"] = _balance(output1=None, output2=None)
    assert dfm.get_holdings_checked("demo").empty

    dfm.clear_balance_cache()
    fake_ka._state["responder"] = _balance(output1=[{"pdno": "069500", "hldg_qty": "0"}], output2=[{}])
    zero = dfm.get_holdings_checked("demo")
    assert zero is not None and zero.empty  # 전부 0주 → 빈 DataFrame


def test_holdings_parse_exception_returns_none(fake_ka, clock):
    fake_ka._state["responder"] = _balance(output1="garbage", output2=[{}])  # DataFrame("garbage") 예외
    assert dfm.get_holdings_checked("demo") is None
    assert dfm.get_holdings("demo").empty


def test_holdings_fetch_exception_returns_none(fake_ka, clock):
    fake_ka._state["responder"] = _boom
    assert dfm.get_holdings_checked("demo") is None
    assert dfm.get_deposit("demo") == {}


def test_deposit_accepts_dict_output2(fake_ka, clock):
    fake_ka._state["responder"] = _balance(output1=[], output2={
        "dnca_tot_amt": "1,000,000", "tot_evlu_amt": "", "pchs_amt_smtl_amt": "abc",
        "evlu_amt_smtl_amt": "5", "evlu_pfls_smtl_amt": "-3"})
    assert dfm.get_deposit("real") == {"deposit": 1_000_000, "total_eval": 0, "purchase_amount": 0,
                                       "eval_amount": 5, "profit_loss": -3}
    assert fake_ka._state["calls"][-1]["tr_id"] == "TTTC8434R"


@pytest.mark.parametrize("output2", [[], None, "text", ["not-a-dict"]])
def test_deposit_bad_output2_returns_empty(fake_ka, clock, output2):
    fake_ka._state["responder"] = _balance(output1=[], output2=output2)
    assert dfm.get_deposit("demo") == {}


def test_deposit_failure_returns_empty(fake_ka, clock):
    fake_ka._state["responder"] = _fail
    assert dfm.get_deposit("demo") == {}


# ---------------------------------------------------------------------------
# 잔고 캐시: TTL / 환경 / 세대 / 단일 조회
# ---------------------------------------------------------------------------

_SIMPLE_BALANCE = _balance(output1=[{"pdno": "069500", "hldg_qty": "1"}], output2=[{"tot_evlu_amt": "100"}])


def test_balance_cache_ttl(fake_ka, clock):
    fake_ka._state["responder"] = _SIMPLE_BALANCE
    dfm.get_deposit("demo")
    clock["now"] += dfm._BALANCE_CACHE_TTL - 0.01
    dfm.get_deposit("demo")
    assert len(fake_ka._state["calls"]) == 1  # TTL 이내 → 캐시
    clock["now"] += 0.02
    dfm.get_deposit("demo")
    assert len(fake_ka._state["calls"]) == 2  # TTL 경과 → 재조회


def test_balance_cache_is_per_env(fake_ka, clock):
    fake_ka._state["responder"] = _SIMPLE_BALANCE
    dfm.get_deposit("demo")
    dfm.get_deposit("vps")  # demo 와 같은 모의 → 캐시
    assert len(fake_ka._state["calls"]) == 1
    dfm.get_deposit("real")  # 실전 → 다시 조회
    assert [c["tr_id"] for c in fake_ka._state["calls"]] == ["VTTC8434R", "TTTC8434R"]
    dfm.get_deposit("prod")  # 캐시는 마지막 환경(실전)
    assert len(fake_ka._state["calls"]) == 2


def test_clear_balance_cache_forces_refetch_and_bumps_generation(fake_ka, clock):
    fake_ka._state["responder"] = _SIMPLE_BALANCE
    dfm.get_deposit("demo")
    gen = dfm._balance_gen
    dfm.clear_balance_cache()
    assert dfm._balance_gen == gen + 1
    assert dfm._balance_cache["data"] is None
    dfm.get_deposit("demo")
    assert len(fake_ka._state["calls"]) == 2


def test_invalidation_during_fetch_is_not_cached(fake_ka, clock):
    def responder(api_url, tr_id, params):
        dfm.clear_balance_cache()  # 조회 도중 주문 → 무효화
        return _SIMPLE_BALANCE(api_url, tr_id, params)

    fake_ka._state["responder"] = responder
    first = dfm.get_deposit("demo")
    assert first["total_eval"] == 100  # 결과는 돌려준다
    assert dfm._balance_cache["data"] is None  # 하지만 캐시하지 않는다
    fake_ka._state["responder"] = _SIMPLE_BALANCE
    dfm.get_deposit("demo")
    assert len(fake_ka._state["calls"]) == 2


def test_concurrent_expired_cache_fetches_once(fake_ka, clock):
    entered, release = threading.Event(), threading.Event()

    def slow(api_url, tr_id, params):
        entered.set()
        assert release.wait(2)
        return _SIMPLE_BALANCE(api_url, tr_id, params)

    fake_ka._state["responder"] = slow
    results = []
    t1 = threading.Thread(target=lambda: results.append(dfm.get_deposit("demo")))
    t1.start()
    assert entered.wait(2)
    t2 = threading.Thread(target=lambda: results.append(dfm.get_deposit("demo")))
    t2.start()
    t2.join(0.05)
    assert t2.is_alive()  # 첫 조회가 끝날 때까지 기다린다
    release.set()
    t1.join(2)
    t2.join(2)
    assert len(fake_ka._state["calls"]) == 1  # 두 번째 스레드는 캐시를 쓴다
    assert [r["total_eval"] for r in results] == [100, 100]


def test_fresh_ignores_ttl_cache_but_later_calls_reuse_it(fake_ka, clock):
    fake_ka._state["responder"] = _SIMPLE_BALANCE
    dfm.get_deposit("demo")
    clock["now"] += 1
    dfm.get_holdings_checked("demo", fresh=True)  # TTL 안이라도 요청 전에 시작된 조회는 안 씀
    assert len(fake_ka._state["calls"]) == 2
    dfm.get_deposit("demo")  # 새로 받은 결과는 TTL 캐시로도 쓰인다
    assert len(fake_ka._state["calls"]) == 2


def test_fresh_requests_share_a_fetch_started_after_them(fake_ka, clock):
    """대조·주문 확인이 여러 종목에서 동시에 오면 줄을 선 동안 시작된 조회 하나를 함께 쓴다"""
    entered, release = threading.Event(), threading.Event()
    holding = {"n": 0}

    def slow(api_url, tr_id, params):
        holding["n"] += 1
        if holding["n"] == 1:
            entered.set()
            assert release.wait(2)
        return _SIMPLE_BALANCE(api_url, tr_id, params)

    fake_ka._state["responder"] = slow
    results = []
    t1 = threading.Thread(target=lambda: results.append(dfm.get_holdings_checked("demo", fresh=True)))
    t1.start()
    assert entered.wait(2)
    clock["now"] += 1  # 두 번째·세 번째 요청은 첫 조회가 시작된 뒤에 온다
    others = [threading.Thread(target=lambda: results.append(dfm.get_holdings_checked("demo", fresh=True)))
              for _ in range(2)]
    for t in others:
        t.start()
    release.set()
    for t in [t1, *others]:
        t.join(2)
    # 첫 조회는 뒤 요청들보다 먼저 시작돼 못 쓰고, 뒤 요청 둘은 새 조회 하나를 나눠 쓴다
    assert len(fake_ka._state["calls"]) == 2
    assert len(results) == 3 and all(r is not None for r in results)


def test_fresh_after_invalidation_refetches(fake_ka, clock):
    fake_ka._state["responder"] = _SIMPLE_BALANCE
    dfm.get_holdings_checked("demo", fresh=True)
    dfm.clear_balance_cache()  # 주문
    dfm.get_holdings_checked("demo", fresh=True)
    assert len(fake_ka._state["calls"]) == 2


def test_balance_calls_are_spaced_by_min_interval(fake_ka, clock, monkeypatch):
    slept = []
    monkeypatch.setattr(dfm, "time", types.SimpleNamespace(monotonic=lambda: clock["now"], sleep=slept.append))
    monkeypatch.setattr(dfm, "_BALANCE_MIN_INTERVAL_SEC", 1.0)
    monkeypatch.setattr(dfm, "_balance_last_fetch", 0.0)
    fake_ka._state["responder"] = _SIMPLE_BALANCE
    dfm.get_deposit("demo")
    assert slept == []  # 오래 전 호출 → 바로
    clock["now"] += 0.3
    dfm.get_holdings_checked("demo", fresh=True)
    assert slept == [pytest.approx(0.7)]  # 직전 호출에서 1초가 되도록 기다린 뒤 조회
    clock["now"] += 5
    dfm.get_holdings_checked("demo", fresh=True)
    assert len(slept) == 1 and len(fake_ka._state["calls"]) == 3


def test_min_interval_counts_from_failed_fetch_too(fake_ka, clock, monkeypatch):
    slept = []
    monkeypatch.setattr(dfm, "time", types.SimpleNamespace(monotonic=lambda: clock["now"], sleep=slept.append))
    monkeypatch.setattr(dfm, "_BALANCE_MIN_INTERVAL_SEC", 1.0)
    monkeypatch.setattr(dfm, "_balance_last_fetch", 0.0)

    def boom(*a):
        raise RuntimeError("network")

    fake_ka._state["responder"] = boom
    assert dfm.get_deposit("demo") == {}  # 예외는 get_deposit 이 삼킨다
    fake_ka._state["responder"] = _SIMPLE_BALANCE
    dfm.get_deposit("demo")
    assert slept == [pytest.approx(1.0)]  # 실패한 호출도 원장 한도에 들어가므로 간격을 둔다


def test_min_interval_env_override(monkeypatch):
    import importlib
    monkeypatch.setenv("KIS_BALANCE_MIN_INTERVAL_SEC", "2.5")
    try:
        assert importlib.reload(dfm)._BALANCE_MIN_INTERVAL_SEC == 2.5
        monkeypatch.setenv("KIS_BALANCE_MIN_INTERVAL_SEC", "99")  # 범위 밖 → 기본값
        assert importlib.reload(dfm)._BALANCE_MIN_INTERVAL_SEC == 1.0
    finally:
        monkeypatch.delenv("KIS_BALANCE_MIN_INTERVAL_SEC")
        importlib.reload(dfm)


def test_failed_fetch_not_cached_and_retried(fake_ka, clock):
    fake_ka._state["responder"] = _fail
    assert dfm.get_deposit("demo") == {}
    assert dfm.get_deposit("demo") == {}
    assert len(fake_ka._state["calls"]) == 2


# ---------------------------------------------------------------------------
# 매수가능
# ---------------------------------------------------------------------------

def test_buyable_amount_parses_and_selects_tr_id(fake_ka):
    fake_ka._state["responder"] = lambda *a: FakeResp(ok=True, output={"nrcvb_buy_amt": "1,000,000",
                                                                        "nrcvb_buy_qty": "24"})
    assert dfm.get_buyable_amount("069500", 41000, "demo") == {"amount": 1_000_000, "quantity": 24}
    call = fake_ka._state["calls"][-1]
    assert call["tr_id"] == "VTTC8908R"
    assert call["params"]["ORD_UNPR"] == "41000" and call["params"]["PDNO"] == "069500"
    dfm.get_buyable_amount("069500", 41000, "real")
    assert fake_ka._state["calls"][-1]["tr_id"] == "TTTC8908R"


@pytest.mark.parametrize("responder", [
    _fail, _boom, lambda *a: FakeResp(ok=True, output="bad"),
])
def test_buyable_amount_failures(fake_ka, responder):
    fake_ka._state["responder"] = responder
    assert dfm.get_buyable_amount("069500", 1, "demo") == {"amount": 0, "quantity": 0}


def test_buyable_amount_missing_output(fake_ka):
    fake_ka._state["responder"] = lambda *a: FakeResp(ok=True, output=None)
    assert dfm.get_buyable_amount("069500", 1, "demo") == {"amount": 0, "quantity": 0}


@pytest.mark.parametrize("responder", [
    _fail, _boom, lambda *a: FakeResp(ok=True, output="bad"),
])
def test_buyable_amount_checked_failures_are_none(fake_ka, responder):
    fake_ka._state["responder"] = responder
    assert dfm.get_buyable_amount_checked("069500", 1, "demo") is None  # 실패는 0원과 구분


def test_buyable_amount_checked_zero_is_zero(fake_ka):
    fake_ka._state["responder"] = lambda *a: FakeResp(ok=True, output={"nrcvb_buy_amt": "0", "nrcvb_buy_qty": "0"})
    assert dfm.get_buyable_amount_checked("069500", 1, "demo") == {"amount": 0, "quantity": 0}


# ---------------------------------------------------------------------------
# 호가
# ---------------------------------------------------------------------------

def _orderbook_output1(ask1="41,050", bid1="40,950"):
    out = {f"askp{i}": str(41000 + 50 * i) for i in range(2, 11)}
    out.update({f"bidp{i}": str(41000 - 50 * i) for i in range(2, 11)})
    out.update({"askp1": ask1, "bidp1": bid1})
    out.update({f"askp_rsqn{i}": "1,000" for i in range(1, 11)})
    out.update({f"bidp_rsqn{i}": "" for i in range(1, 11)})
    out.update({"hts_kor_isnm": "KODEX 200", "total_askp_rsqn": "10,000", "total_bidp_rsqn": ""})
    return out


def test_orderbook_uses_output2_price(fake_ka):
    fake_ka._state["responder"] = lambda *a: FakeResp(
        ok=True, output1=_orderbook_output1(),
        output2={"stck_prpr": "41,020", "antc_cnpr": "41,000", "antc_cnqn": "1,500"})
    ob = dfm.get_orderbook("069500", "real")
    assert ob["current_price"] == 41020
    assert ob["ask_prices"][0] == 41050 and len(ob["ask_prices"]) == 10
    assert ob["ask_volumes"] == [1000] * 10 and ob["bid_volumes"] == [0] * 10
    assert ob["total_ask_volume"] == 10000 and ob["total_bid_volume"] == 0
    assert ob["expected_price"] == 41000 and ob["expected_volume"] == 1500
    assert ob["stock_name"] == "KODEX 200" and ob["stock_code"] == "069500"
    assert fake_ka._state["calls"][-1]["tr_id"] == "FHKST01010200"


@pytest.mark.parametrize("ask1,bid1,expected", [("41050", "", 41050), ("", "40950", 40950), ("", "", 0)])
def test_orderbook_one_sided_fallback(fake_ka, ask1, bid1, expected):
    fake_ka._state["responder"] = lambda *a: FakeResp(ok=True, output1=_orderbook_output1(ask1, bid1),
                                                      output2=None)
    assert dfm.get_orderbook("069500")["current_price"] == expected


def test_orderbook_missing_outputs(fake_ka):
    fake_ka._state["responder"] = lambda *a: FakeResp(ok=True)
    ob = dfm.get_orderbook("069500")
    assert ob["current_price"] == 0 and ob["ask_prices"] == [0] * 10 and ob["stock_name"] == ""


@pytest.mark.parametrize("responder", [_fail, _boom, lambda *a: FakeResp(ok=True, output1=["x"])])
def test_orderbook_failures_return_empty(fake_ka, responder):
    fake_ka._state["responder"] = responder
    assert dfm.get_orderbook("069500") == {}


# ---------------------------------------------------------------------------
# 당일 1분봉
# ---------------------------------------------------------------------------

def _bar(day, hhmmss, price):
    return {"stck_bsop_date": day, "stck_cntg_hour": hhmmss, "stck_prpr": price}


def test_intraday_minutes_filters_and_sorts(fake_ka, fixed_now):
    rows = [
        _bar("20260929", "100000", "41,020"),
        _bar("20260929", "095900", "41000"),
        _bar("20260929", "095900", "41000"),  # 중복 → 하나만
        _bar("20260929", "100100", "41100"),  # 현재(10:00:05) 이후 → 제외
        _bar("20260929", "085900", "40000"),  # 정규장 전 → 제외
        _bar("20260928", "200000", "39000"),  # 전일 시간외 → 제외
        _bar("20260929", "095800", ""),  # 가격 없음 → 제외
        _bar("20260929", "095700", "0"),  # 0원 → 제외
        {},  # 빈 행 → 제외
    ]
    fake_ka._state["responder"] = lambda *a: FakeResp(ok=True, output2=rows)
    out = dfm.get_intraday_minutes("069500", "demo")
    assert out == [(datetime(2026, 9, 29, 9, 59), 41000.0), (datetime(2026, 9, 29, 10, 0), 41020.0)]
    call = fake_ka._state["calls"][-1]
    assert call["tr_id"] == "FHKST03010200"
    assert call["params"]["FID_INPUT_HOUR_1"] == "100005"


def test_intraday_minutes_session_boundaries(fake_ka, fixed_now):
    fixed_now(datetime(2026, 9, 29, 16, 0, 0))
    rows = [_bar("20260929", h, "100") for h in ("085959", "090000", "153000", "153001", "160000")]
    fake_ka._state["responder"] = lambda *a: FakeResp(ok=True, output2=rows)
    out = dfm.get_intraday_minutes("069500")
    assert [t.strftime("%H%M%S") for t, _ in out] == ["090000", "153000"]


def test_intraday_minutes_bar_at_now_is_included(fake_ka, fixed_now):
    fixed_now(datetime(2026, 9, 29, 10, 0, 0))
    fake_ka._state["responder"] = lambda *a: FakeResp(ok=True, output2=[_bar("20260929", "100000", "1")])
    assert dfm.get_intraday_minutes("069500") == [(datetime(2026, 9, 29, 10, 0), 1.0)]


def test_intraday_minutes_pages_back_until_open(fake_ka, fixed_now):
    """pages 만큼 더 과거를 이어 받는다: 둘째 조회는 첫 쪽의 가장 이른 봉 1분 전부터, 09:00 에 닿으면 멈춤"""
    fixed_now(datetime(2026, 9, 29, 9, 40, 5))
    pages = {"094005": [_bar("20260929", f"09{m:02d}00", "100") for m in range(40, 10, -1)],
             "091000": [_bar("20260929", f"09{m:02d}00", "99") for m in range(10, -1, -1)]}
    fake_ka._state["responder"] = lambda *a: FakeResp(ok=True, output2=pages[a[-1]["FID_INPUT_HOUR_1"]])
    out = dfm.get_intraday_minutes("069500", pages=3)
    assert len(out) == 41 and out[0] == (datetime(2026, 9, 29, 9, 0), 99.0)
    assert [c["params"]["FID_INPUT_HOUR_1"] for c in fake_ka._state["calls"]] == ["094005", "091000"]


@pytest.mark.parametrize("second", [_fail, lambda *a: FakeResp(ok=True, output2=[])])
def test_intraday_minutes_keeps_first_page_when_next_fails(fake_ka, fixed_now, second):
    first = [_bar("20260929", "100000", "100"), _bar("20260929", "095900", "100")]
    fake_ka._state["responder"] = lambda *a: (FakeResp(ok=True, output2=first) if len(fake_ka._state["calls"]) == 1
                                              else second(*a))
    assert len(dfm.get_intraday_minutes("069500", pages=2)) == 2
    assert fake_ka._state["calls"][-1]["params"]["FID_INPUT_HOUR_1"] == "095800"


@pytest.mark.parametrize("rows,expected", [
    ([{"date": "20260925", "open": "1", "close": "13,700"}, {"date": "20260926", "open": "1", "close": "13,900"},
      {"date": "20260929", "open": "14,100", "close": "14,200"}], (14_100.0, 13_900.0)),
    ([{"date": "20260926", "open": "100", "close": "13,900"}], (None, 13_900.0)),  # 오늘 행 없음 (장 전): 전일 종가만
    ([{"date": "20260929", "open": "0", "close": "0"}], (None, None)),  # 오늘 행만, 0 원
    ([{"date": "20260926", "open": "1", "close": "0"}, {"date": "20260929", "open": "14,100", "close": "1"}],
     (14_100.0, None)),
    ([{"date": "20260926", "open": "100"}, {"date": "20260929", "open": "14,100"}], (14_100.0, None)),  # 종가 열 없음
    ([], (None, None)),
])
def test_day_anchor(monkeypatch, fixed_now, rows, expected):
    """일봉 한 번으로 오늘 시가(오늘 행)와 전일 종가(오늘 앞 마지막 행) - 없거나 0 이하면 None."""
    monkeypatch.setattr(dfm, "get_daily_prices", lambda code, days, env_dv: pd.DataFrame(rows))
    assert dfm.get_day_anchor("069500") == expected


@pytest.mark.parametrize("responder", [
    _fail, _boom,
    lambda *a: FakeResp(ok=True, output2=None),
    lambda *a: FakeResp(ok=True, output2=["not-a-dict"]),  # row.get 예외
    lambda *a: FakeResp(ok=True, output2=[_bar("20260929", "09xx00", "1")]),  # 문자열 비교는 통과, strptime 예외
])
def test_intraday_minutes_failures_return_empty(fake_ka, fixed_now, responder):
    fake_ka._state["responder"] = responder
    assert dfm.get_intraday_minutes("069500") == []


# ---------------------------------------------------------------------------
# 뉴스 / 투자자
# ---------------------------------------------------------------------------

def test_news_titles_parse_and_limit(fake_ka):
    rows = [
        {"hts_pbnt_titl_cntt": "  첫 뉴스 ", "data_dt": "20260929", "data_tm": "090000"},
        {"hts_pbnt_titl_cntt": "", "titl_cntt": "대체 필드"},
        {"hts_pbnt_titl_cntt": "   "},  # 빈 제목 제외
        {"hts_pbnt_titl_cntt": "셋째"},
        {"hts_pbnt_titl_cntt": "넷째"},
    ]
    fake_ka._state["responder"] = lambda *a: FakeResp(ok=True, output=rows)
    items = dfm.get_news_titles("069500", limit=3)
    assert [i["title"] for i in items] == ["첫 뉴스", "대체 필드", "셋째"]
    assert items[0] == {"date": "20260929", "time": "090000", "title": "첫 뉴스"}
    assert items[1]["date"] == "" and items[1]["time"] == ""
    assert fake_ka._state["calls"][-1]["tr_id"] == "FHKST01011800"


def test_news_titles_single_dict_output(fake_ka):
    fake_ka._state["responder"] = lambda *a: FakeResp(ok=True, output={"hts_pbnt_titl_cntt": "단건"})
    assert [i["title"] for i in dfm.get_news_titles("069500")] == ["단건"]


@pytest.mark.parametrize("responder", [
    _fail, _boom, lambda *a: FakeResp(ok=True, output=None), lambda *a: FakeResp(ok=True, output=["x"]),
])
def test_news_titles_failures(fake_ka, responder):
    fake_ka._state["responder"] = responder
    assert dfm.get_news_titles("069500") == []


def test_investor_flows_parse(fake_ka):
    rows = [
        {"stck_bsop_date": "20260929", "prsn_ntby_qty": "", "frgn_ntby_qty": "", "orgn_ntby_qty": ""},  # 당일 빈 행
        {"stck_bsop_date": "20260926", "prsn_ntby_qty": "1,000", "frgn_ntby_qty": "-2,000", "orgn_ntby_qty": "500"},
        {"stck_bsop_date": "20260925", "prsn_ntby_qty": "10", "frgn_ntby_qty": "20", "orgn_ntby_qty": "30"},
        {"stck_bsop_date": "20260924", "prsn_ntby_qty": "", "frgn_ntby_qty": "1", "orgn_ntby_qty": "2"},
        {"stck_bsop_date": None, "frgn_ntby_qty": "1", "orgn_ntby_qty": "2"},  # 날짜 없음
    ]
    fake_ka._state["responder"] = lambda *a: FakeResp(ok=True, output=rows)
    df = dfm.get_investor_flows("069500", days=2)
    assert list(df.columns) == ["date", "individual", "foreign", "institution"]
    assert list(df["date"]) == ["20260925", "20260926"]  # 과거→최근, 최근 2행
    assert list(df["foreign"]) == [20, -2000] and list(df["individual"]) == [10, 1000]
    assert fake_ka._state["calls"][-1]["tr_id"] == "FHKST01010900"

    df_all = dfm.get_investor_flows("069500", days=10)
    assert list(df_all["date"]) == ["20260924", "20260925", "20260926"]
    assert df_all.iloc[0]["individual"] is None or pd.isna(df_all.iloc[0]["individual"])


@pytest.mark.parametrize("responder", [
    _fail, _boom,
    lambda *a: FakeResp(ok=True, output=None),
    lambda *a: FakeResp(ok=True, output=[]),
    lambda *a: FakeResp(ok=True, output="bad"),  # DataFrame 생성 예외
])
def test_investor_flows_failures(fake_ka, responder):
    fake_ka._state["responder"] = responder
    df = dfm.get_investor_flows("069500")
    assert isinstance(df, pd.DataFrame) and df.empty


# ---------------------------------------------------------------------------
# 휴장일
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("opnd,expected", [("Y", True), ("y", True), ("N", False), ("", False)])
def test_is_trading_day_flags(fake_ka, opnd, expected):
    fake_ka._state["responder"] = lambda *a: FakeResp(ok=True, output=[{"bass_dt": "20260929", "opnd_yn": opnd}])
    assert dfm.get_is_trading_day("20260929", "prod") is expected
    call = fake_ka._state["calls"][-1]
    assert call["tr_id"] == "CTCA0903R" and call["params"]["BASS_DT"] == "20260929"


@pytest.mark.parametrize("responder", [
    _fail, _boom, lambda *a: FakeResp(ok=True, output=None), lambda *a: FakeResp(ok=True, output=["x"]),
])
def test_is_trading_day_unknown(fake_ka, responder):
    fake_ka._state["responder"] = responder
    assert dfm.get_is_trading_day("20260929", "real") is None


def test_is_trading_day_demo_makes_no_call(fake_ka):
    assert dfm.get_is_trading_day("20260929", "vps") is None
    assert fake_ka._state["calls"] == []


# ---------------------------------------------------------------------------
# 미체결 주문
# ---------------------------------------------------------------------------

def test_pending_orders_params_and_filter(fake_ka, fixed_now):
    rows = [
        {"odno": "0001", "ord_orgno": "91252", "pdno": "069500", "prdt_name": "KODEX 200",
         "sll_buy_dvsn_cd_name": "매수", "ord_qty": "3", "ord_unpr": "41000", "tot_ccld_qty": "1",
         "rmn_qty": "2", "ord_tmd": "093001", "extra": "drop"},
        {"odno": "0002", "pdno": "005930", "ord_qty": "1", "ord_unpr": "70000", "tot_ccld_qty": "1",
         "rmn_qty": "0"},  # 전량 체결 → 제외
        {"odno": "0003", "pdno": "000660", "rmn_qty": "abc"},  # 변환 불가 NaN → 제외
    ]
    fake_ka._state["responder"] = lambda *a: FakeResp(ok=True, output1=rows)
    df, ok = dfm.get_pending_orders("demo")
    assert ok is True
    assert list(df["order_no"]) == ["0001"]
    assert df.iloc[0]["unfilled_qty"] == 2 and df.iloc[0]["order_price"] == 41000
    assert "extra" not in df.columns and df.iloc[0]["org_no"] == "91252"
    call = fake_ka._state["calls"][-1]
    assert call["tr_id"] == "VTTC8001R"
    assert call["params"]["CCLD_DVSN"] == "02"
    assert call["params"]["INQR_STRT_DT"] == call["params"]["INQR_END_DT"] == "20260929"
    dfm.get_pending_orders("real")
    assert fake_ka._state["calls"][-1]["tr_id"] == "TTTC8001R"


def test_pending_orders_without_unfilled_column(fake_ka):
    fake_ka._state["responder"] = lambda *a: FakeResp(ok=True, output1=[{"odno": "1", "pdno": "069500"}])
    df, ok = dfm.get_pending_orders("demo")
    assert ok is True and list(df.columns) == ["order_no", "stock_code"] and len(df) == 1


@pytest.mark.parametrize("output1", [[], None])
def test_pending_orders_zero_rows_is_success(fake_ka, output1):
    fake_ka._state["responder"] = lambda *a: FakeResp(ok=True, output1=output1)
    df, ok = dfm.get_pending_orders("demo")
    assert df.empty and ok is True


@pytest.mark.parametrize("responder", [_fail, _boom, lambda *a: FakeResp(ok=True, output1="bad")])
def test_pending_orders_failure_is_not_ok(fake_ka, responder):
    fake_ka._state["responder"] = responder
    df, ok = dfm.get_pending_orders("demo")
    assert df.empty and ok is False


# ---------------------------------------------------------------------------
# 주문 취소
# ---------------------------------------------------------------------------

def test_cancel_order_success(fake_ka):
    fake_ka._state["responder"] = lambda *a: FakeResp(ok=True, output={"ODNO": "0009"})
    res = dfm.cancel_order("0001", "069500", 3, org_no="91252", env_dv="demo")
    assert res == {"success": True, "order_no": "0009", "message": "주문이 취소되었습니다"}
    call = fake_ka._state["calls"][-1]
    assert call["tr_id"] == "VTTC0013U" and call["post"] is True
    p = call["params"]
    assert p["ORGN_ODNO"] == "0001" and p["KRX_FWDG_ORD_ORGNO"] == "91252"
    assert p["ORD_QTY"] == "3" and p["RVSE_CNCL_DVSN_CD"] == "02" and p["QTY_ALL_ORD_YN"] == "Y"
    dfm.cancel_order("0001", "069500", 1, env_dv="real")
    assert fake_ka._state["calls"][-1]["tr_id"] == "TTTC0013U"


def test_cancel_order_success_without_odno_keeps_original(fake_ka):
    fake_ka._state["responder"] = lambda *a: FakeResp(ok=True, output={})
    assert dfm.cancel_order("0001", "069500", 1, env_dv="demo")["order_no"] == "0001"


def test_cancel_order_failure_message(fake_ka):
    fake_ka._state["responder"] = lambda *a: FakeResp(ok=False, msg_cd="APBK", msg1="취소할 수량 없음")
    res = dfm.cancel_order("0001", "069500", 1, env_dv="demo")
    assert res == {"success": False, "order_no": "0001", "message": "취소할 수량 없음"}
    fake_ka._state["responder"] = lambda *a: FakeResp(ok=False, msg1="")
    assert dfm.cancel_order("0001", "069500", 1)["message"] == "취소 실패"


def test_cancel_order_exception(fake_ka):
    fake_ka._state["responder"] = _boom
    res = dfm.cancel_order("0001", "069500", 1, env_dv="demo")
    assert res["success"] is False and "exploded" in res["message"]


def test_cancel_order_ok_without_output_is_success(fake_ka):
    """isOK 인데 output 이 없으면 접수된 것으로 보고 원래 주문번호로 성공 (예전엔 예외 경로로 실패 처리)"""
    fake_ka._state["responder"] = lambda *a: FakeResp(ok=True, output=None)
    res = dfm.cancel_order("0001", "069500", 1, env_dv="demo")
    assert res["success"] is True and res["order_no"] == "0001"


def _dbar(hhmmss, close, day="20260915"):
    return {"stck_bsop_date": day, "stck_cntg_hour": hhmmss, "stck_prpr": close, "stck_oprc": "100",
            "stck_hgpr": "102", "stck_lwpr": "99", "cntg_vol": "1,000", "acml_tr_pbmn": "5000"}


def test_minutes_on_pages_back_from_close_to_open(fake_ka):
    """15:30 부터 120개씩 거슬러 받고 09:00 에 닿으면 멈춘다. 다른 날짜·장외 봉은 버린다"""
    def page(hhmmss):
        start = datetime.strptime("20260915" + hhmmss, "%Y%m%d%H%M%S")
        bars = [(start - timedelta(minutes=i)).strftime("%H%M%S") for i in range(120)]
        return [_dbar(h, "101") for h in bars if h >= "090000"] + [_dbar("153500", "1"), _dbar("100000", "1", "20260914")]
    fake_ka._state["responder"] = lambda *a: FakeResp(ok=True, output2=page(a[-1]["FID_INPUT_HOUR_1"]))
    df = dfm.get_minutes_on("069500", "20260915")
    assert list(df.columns) == dfm.MINUTE_BAR_COLUMNS
    assert len(df) == 391 and df["t"].iloc[0] == "090000" and df["t"].iloc[-1] == "153000"
    assert df.iloc[0].tolist() == ["090000", 100.0, 102.0, 99.0, 101.0, 1000, 5000]
    assert [c["params"]["FID_INPUT_HOUR_1"] for c in fake_ka._state["calls"]] == ["153000", "133000", "113000", "093000"]


def test_minutes_on_failure_none_holiday_empty_and_no_progress(fake_ka):
    first = [_dbar("153000", "101"), _dbar("152900", "101")]
    fake_ka._state["responder"] = lambda *a: (FakeResp(ok=True, output2=first) if len(fake_ka._state["calls"]) == 1
                                              else _fail(*a))
    assert dfm.get_minutes_on("069500", "20260915") is None  # 반쪽 하루는 저장하지 않게
    fake_ka._state["responder"] = lambda *a: FakeResp(ok=True, output2=[])
    assert dfm.get_minutes_on("069500", "20260914").empty  # 휴장일·보관 기간 밖
    fake_ka._state["calls"].clear()
    fake_ka._state["responder"] = lambda *a: FakeResp(ok=True, output2=[_dbar("153000", "101")])
    assert dfm.get_minutes_on("069500", "20260915", max_pages=5) is None  # 진전 없음: 09:00 전에 멈춤 → 반쪽
    late = [_dbar(f"1{m:03d}00", "101") for m in range(0, 60)]  # 10:00 개장한 날: 다음 쪽이 비면 거기가 시작
    fake_ka._state["responder"] = lambda *a: FakeResp(ok=True, output2=late if a[-1]["FID_INPUT_HOUR_1"] == "153000"
                                                      else [])
    assert len(dfm.get_minutes_on("069500", "20260915")) == 60
    fake_ka._state["responder"] = lambda *a: (_ for _ in ()).throw(RuntimeError("x"))
    assert dfm.get_minutes_on("069500", "20260915") is None


def test_minutes_on_needs_trenv(fake_ka, monkeypatch):
    monkeypatch.setattr(dfm, "_assert_trenv_ready", lambda what: False)
    assert dfm.get_minutes_on("069500", "20260915") is None


def test_minutes_on_stops_at_max_pages(fake_ka):
    """쪽 수 상한에 걸려 09:00 에 못 닿으면 반쪽이라 None (저장하지 않음)"""
    fake_ka._state["responder"] = lambda *a: FakeResp(ok=True, output2=[_dbar(a[-1]["FID_INPUT_HOUR_1"], "101")])
    assert dfm.get_minutes_on("069500", "20260915", max_pages=2) is None
    assert len(fake_ka._state["calls"]) == 2


def test_minutes_on_refuses_unfinished_or_future_day(fake_ka, monkeypatch):
    """오늘은 15:35 전엔, 미래 날짜는 항상 조회하지 않는다 (장중에 받은 반쪽이 저장돼 영영 건너뛰던 문제)"""
    class _Now(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 9, 16, 11, 0)

    monkeypatch.setattr(dfm, "datetime", _Now)
    fake_ka._state["responder"] = lambda *a: FakeResp(ok=True, output2=[_dbar("090000", "101")])
    assert dfm.get_minutes_on("069500", "20260916") is None and dfm.get_minutes_on("069500", "20260917") is None
    assert fake_ka._state["calls"] == []
    assert len(dfm.get_minutes_on("069500", "20260915")) == 1


def _day(d, close="100"):
    return {"stck_bsop_date": d, "stck_oprc": "99", "stck_hgpr": "101", "stck_lwpr": "98", "stck_clpr": close,
            "acml_vol": "1,000"}


def test_daily_range_pages_back_and_reads_name(fake_ka):
    """end 부터 100봉씩 거슬러 받고, 다음 쪽은 가장 이른 날 하루 전까지. start 이하에 닿으면 멈춤"""
    def page(hi):
        end = datetime.strptime(hi, "%Y%m%d")
        days = [(end - timedelta(days=i)).strftime("%Y%m%d") for i in range(100)]
        return FakeResp(ok=True, output1={"hts_kor_isnm": "KODEX 200 "},
                        output2=[_day(d) for d in days] + [_day("20300101"), _day("20200101", "0"), {}])
    fake_ka._state["responder"] = lambda *a: page(a[-1]["FID_INPUT_DATE_2"])
    name, df = dfm.get_daily_range("069500", "20200101", "20200715")
    assert name == "KODEX 200" and list(df.columns) == dfm.DAILY_COLUMNS
    assert df["date"].iloc[0] == "20200101" and df["date"].iloc[-1] == "20200715"  # 범위 밖·종가 0·빈 행은 버림
    assert df.iloc[-1].tolist() == ["20200715", 99.0, 101.0, 98.0, 100.0, 1000]
    assert [c["params"]["FID_INPUT_DATE_2"] for c in fake_ka._state["calls"]] == ["20200715", "20200406"]


def test_daily_range_failure_no_progress_and_errors(fake_ka, monkeypatch):
    fake_ka._state["responder"] = lambda *a: (FakeResp(ok=True, output2=[_day("20200715")])
                                              if len(fake_ka._state["calls"]) == 1 else _fail(*a))
    assert dfm.get_daily_range("069500", "20200101", "20200715") is None  # 중간 실패 → 저장 안 함
    fake_ka._state["calls"].clear()
    fake_ka._state["responder"] = lambda *a: FakeResp(ok=True, output2=[])
    name, df = dfm.get_daily_range("069500", "20200101", "20200715")
    assert name == "" and df.empty  # 상장 전
    fake_ka._state["calls"].clear()
    fake_ka._state["responder"] = lambda *a: FakeResp(ok=True, output2=[_day("20200715")])
    assert dfm.get_daily_range("069500", "20200101", "20200715", max_pages=1) is None  # 상한에 걸려 앞이 잘림
    fake_ka._state["responder"] = lambda *a: FakeResp(ok=True, output2=[_day("20200716"), _day("20200715")])
    assert len(dfm.get_daily_range("069500", "20200101", "20200716", max_pages=3)[1]) == 2
    fake_ka._state["responder"] = lambda *a: (_ for _ in ()).throw(RuntimeError("x"))
    assert dfm.get_daily_range("069500", "20200101", "20200715") is None
    monkeypatch.setattr(dfm, "_assert_trenv_ready", lambda what: False)
    assert dfm.get_daily_range("069500", "20200101", "20200715") is None
