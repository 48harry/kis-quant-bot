import pandas as pd
import pytest

from strategy_builder.core import data_fetcher
from strategy_builder.core.order_executor import ORD_DVSN_LIMIT, ORD_DVSN_MARKET, OrderExecutor
from strategy_builder.core.signal import Action, Signal


@pytest.mark.parametrize(
    "price,tick",
    [(1999, 1), (2000, 5), (4999, 5), (5000, 10), (19999, 10), (20000, 50),
     (49999, 50), (50000, 100), (199999, 100), (200000, 500), (499999, 500), (500000, 1000)],
)
def test_tick_size_table(price, tick):
    assert OrderExecutor._get_tick_size(price) == tick


def test_round_to_tick_direction():
    assert OrderExecutor._round_to_tick(20_030, Action.BUY) == 20_000
    assert OrderExecutor._round_to_tick(20_030, Action.SELL) == 20_050
    assert OrderExecutor._round_to_tick(20_050, Action.SELL) == 20_050


@pytest.fixture
def executor(fake_ka, monkeypatch):
    data_fetcher.clear_balance_cache()
    ex = OrderExecutor(env_dv="demo")
    # 잔고: 069500 을 3주 보유
    holdings = pd.DataFrame([{
        "stock_code": "069500", "stock_name": "KODEX 200", "quantity": 3, "avg_price": 40000,
        "current_price": 41000, "eval_amount": 123000, "profit_loss": 3000, "profit_rate": 2.5,
    }])
    monkeypatch.setattr(data_fetcher, "get_holdings", lambda env_dv="real": holdings)
    monkeypatch.setattr(data_fetcher, "get_current_price", lambda code, env_dv="real": {"price": 41_030})
    return ex


def _order_ok(api_url, tr_id, params):
    from tests.conftest import FakeResp
    return FakeResp(ok=True, output={"ODNO": "0000123", "ORD_TMD": "093001"})


def test_hold_and_weak_signals_are_skipped(executor, fake_ka):
    hold = Signal("069500", "KODEX 200", Action.HOLD, 1.0, "hold")
    weak = Signal("069500", "KODEX 200", Action.BUY, 0.3, "weak")
    assert executor.execute_signal(hold).empty
    assert executor.execute_signal(weak).empty
    assert fake_ka._state["calls"] == []


def test_market_buy_uses_demo_tr_id_and_quantity(executor, fake_ka):
    fake_ka._state["responder"] = _order_ok
    sig = Signal("069500", "KODEX 200", Action.BUY, 0.9, "rsi", quantity=1)
    result = executor.execute_signal(sig)
    assert not result.empty and result.iloc[0]["ODNO"] == "0000123"
    call = fake_ka._state["calls"][-1]
    assert call["tr_id"] == "VTTC0802U" and call["post"] is True
    assert call["params"]["ORD_DVSN"] == ORD_DVSN_MARKET
    assert call["params"]["ORD_QTY"] == "1" and call["params"]["ORD_UNPR"] == "0"


def test_limit_order_rounds_current_price_to_tick(executor, fake_ka):
    fake_ka._state["responder"] = _order_ok
    sig = Signal("069500", "KODEX 200", Action.BUY, 0.6, "limit")  # 지정가, 수량 미지정 → 1주
    executor.execute_signal(sig)
    params = fake_ka._state["calls"][-1]["params"]
    assert params["ORD_DVSN"] == ORD_DVSN_LIMIT
    assert params["ORD_UNPR"] == "41030"  # ETF 는 5원 단위라 그대로 (주식 표 50원을 쓰면 41,000 으로 잘못 맞췄다)
    assert params["ORD_QTY"] == "1"
    executor.execute_signal(Signal("005930", "삼성전자", Action.BUY, 0.6, "limit"))
    assert fake_ka._state["calls"][-1]["params"]["ORD_UNPR"] == "41000"  # 주식: 호가단위 50 내림


def test_sell_all_holdings_uses_real_tr_id_when_real(fake_ka, monkeypatch):
    data_fetcher.clear_balance_cache()
    ex = OrderExecutor(env_dv="real")
    holdings = pd.DataFrame([{"stock_code": "069500", "stock_name": "KODEX 200", "quantity": 3,
                              "avg_price": 1, "current_price": 1, "eval_amount": 1,
                              "profit_loss": 0, "profit_rate": 0}])
    monkeypatch.setattr(data_fetcher, "get_holdings", lambda env_dv="real": holdings)
    fake_ka._state["responder"] = _order_ok
    sig = Signal("069500", "KODEX 200", Action.SELL, 1.0, "kill")
    ex.execute_signal(sig)
    call = fake_ka._state["calls"][-1]
    assert call["tr_id"] == "TTTC0801U"
    assert call["params"]["ORD_QTY"] == "3"


def test_sell_without_holding_is_skipped(fake_ka, monkeypatch):
    data_fetcher.clear_balance_cache()
    ex = OrderExecutor(env_dv="demo")
    monkeypatch.setattr(data_fetcher, "get_holdings", lambda env_dv="real": pd.DataFrame())
    sig = Signal("005930", "삼성전자", Action.SELL, 1.0, "x")
    assert ex.execute_signal(sig).empty
    assert fake_ka._state["calls"] == []


def test_order_failure_returns_empty(executor, fake_ka):
    from tests.conftest import FakeResp
    fake_ka._state["responder"] = lambda *a: FakeResp(ok=False, msg_cd="APBK0013", msg1="주문가능금액 초과")
    sig = Signal("069500", "KODEX 200", Action.BUY, 0.9, "rsi", quantity=1)
    res = executor.execute_signal(sig)
    assert res.empty
    assert res.attrs == {"error_code": "APBK0013", "error_msg": "주문가능금액 초과", "uncertain": False}  # 호출부가 거부 유형을 구분
