"""거래 코어 단위 테스트: PositionManager, OrderExecutor, Signal, ticks, OrderbookWebSocketManager

test_order_executor.py / test_websocket_manager.py 와 겹치지 않는 경로(캐시·무효화, 매수 중지,
중복 매수, 매도 수량 결정, 지정가 반올림, 실패·예외, 구독 경계, 연속 전송 실패)를 다룬다.
"""

import asyncio
import dataclasses
import math

import pandas as pd
import pytest

from strategy_builder.core import data_fetcher, ticks
from strategy_builder.core import websocket_manager as wsm
from strategy_builder.core.order_executor import ORD_DVSN_LIMIT, ORD_DVSN_MARKET, OrderExecutor
from strategy_builder.core.position_manager import PositionManager
from strategy_builder.core.signal import Action, Signal
from strategy_builder.core.websocket_manager import MAX_CONSECUTIVE_FAILURES, OrderbookWebSocketManager
from tests.conftest import FakeResp


def _holdings(*rows):
    cols = ["stock_code", "stock_name", "quantity", "avg_price", "current_price",
            "eval_amount", "profit_loss", "profit_rate"]
    return pd.DataFrame([dict(zip(cols, r, strict=True)) for r in rows], columns=cols)


KODEX = ("069500", "KODEX 200", 3, 40000, 41000, 123000, 3000, 2.5)


class Counter:
    """호출 횟수를 세며 정해진 값을 돌려주는 가짜 함수"""

    def __init__(self, value):
        self.value, self.calls = value, 0

    def __call__(self, *a, **k):
        self.calls += 1
        return self.value


# ===========================================================================
# PositionManager
# ===========================================================================

@pytest.fixture
def pm_env(monkeypatch):
    holdings = Counter(_holdings(KODEX))
    checked = Counter(_holdings(KODEX))
    monkeypatch.setattr(data_fetcher, "get_holdings", holdings)
    monkeypatch.setattr(data_fetcher, "get_holdings_checked", checked)
    return holdings, checked


def test_get_positions_caches_until_refresh(pm_env):
    holdings, _ = pm_env
    pm = PositionManager("demo")
    pm.get_positions()
    pm.get_positions()
    assert holdings.calls == 1
    gen = data_fetcher._balance_gen
    pm.get_positions(refresh=True)
    assert holdings.calls == 2 and data_fetcher._balance_gen == gen + 1  # 10초 잔고 캐시까지 비움


def test_refresh_only_invalidates(pm_env):
    holdings, _ = pm_env
    pm = PositionManager("demo")
    pm.get_positions()
    gen = data_fetcher._balance_gen
    pm.refresh()
    assert pm._holdings_cache is None and data_fetcher._balance_gen == gen + 1
    assert holdings.calls == 1  # refresh 자체는 조회하지 않음
    pm.get_positions()
    assert holdings.calls == 2


def test_position_queries(pm_env):
    pm = PositionManager("demo")
    assert pm.check_duplicate("069500") is True
    assert pm.check_duplicate("005930") is False
    assert pm.get_position("005930") is None
    assert pm.get_position("069500")["stock_name"] == "KODEX 200"
    assert pm.get_holding_quantity("069500") == 3 and pm.get_holding_quantity("005930") == 0
    assert pm.get_avg_price("069500") == 40000 and pm.get_avg_price("005930") is None


def test_position_queries_with_no_holdings(monkeypatch):
    monkeypatch.setattr(data_fetcher, "get_holdings", lambda env_dv="real", fresh=False: pd.DataFrame())
    pm = PositionManager("demo")
    assert pm.check_duplicate("069500") is False
    assert pm.get_position("069500") is None
    assert pm.get_holding_quantity("069500") == 0
    assert pm.get_avg_price("069500") is None


def test_fresh_holding_quantity_none_zero_n(monkeypatch):
    pm = PositionManager("demo")
    monkeypatch.setattr(data_fetcher, "get_holdings_checked", lambda env_dv="real", fresh=False: None)
    gen = data_fetcher._balance_gen
    assert pm.fresh_holding_quantity("069500") is None  # 조회 실패
    assert data_fetcher._balance_gen == gen  # 캐시를 지우지 않는다 (fresh 조회로 다른 종목과 결과 공유)
    assert pm._holdings_cache is None  # 실패는 캐시에 넣지 않음

    monkeypatch.setattr(data_fetcher, "get_holdings_checked", lambda env_dv="real", fresh=False: pd.DataFrame())
    assert pm.fresh_holding_quantity("069500") == 0  # 확실히 무보유

    df = _holdings(KODEX)
    monkeypatch.setattr(data_fetcher, "get_holdings_checked", lambda env_dv="real", fresh=False: df)
    assert pm.fresh_holding_quantity("069500") == 3
    assert pm.fresh_holding_quantity("005930") == 0
    assert pm._holdings_cache is df  # 성공한 조회는 포지션 캐시로


def test_fresh_holding_quantity_passes_env(monkeypatch):
    seen = []
    monkeypatch.setattr(data_fetcher, "get_holdings_checked",
                        lambda env_dv="real", fresh=False: seen.append((env_dv, fresh)))
    PositionManager("real").fresh_holding_quantity("069500")
    assert seen == [("real", True)]


# ===========================================================================
# OrderExecutor
# ===========================================================================

def _order_ok(api_url, tr_id, params):
    return FakeResp(ok=True, output={"ODNO": "0000777", "ORD_TMD": "100000"})


@pytest.fixture
def ex(fake_ka, monkeypatch):
    data_fetcher.clear_balance_cache()
    fake_ka._state["responder"] = _order_ok
    monkeypatch.setattr(data_fetcher, "get_holdings", lambda env_dv="real", fresh=False: _holdings(KODEX))
    monkeypatch.setattr(data_fetcher, "get_current_price", lambda code, env_dv="real": {"price": 41_032})
    return OrderExecutor(env_dv="demo")


def _last(fake_ka):
    return fake_ka._state["calls"][-1]


def test_halt_buys_blocks_buy_but_allows_sell(ex, fake_ka):
    ex.halt_buys = True
    assert ex.execute_signal(Signal("069500", "KODEX 200", Action.BUY, 0.9, "x", quantity=1)).empty
    assert fake_ka._state["calls"] == []
    res = ex.execute_signal(Signal("069500", "KODEX 200", Action.SELL, 0.9, "kill"))
    assert not res.empty and _last(fake_ka)["tr_id"] == "VTTC0801U"
    assert _last(fake_ka)["params"]["ORD_QTY"] == "3"


def test_hold_is_skipped_even_when_strong(ex, fake_ka):
    assert ex.execute_signal(Signal("069500", "KODEX 200", Action.HOLD, 1.0, "h")).empty
    assert ex.execute_signal(Signal("069500", "KODEX 200", Action.SELL, 0.49, "weak")).empty
    assert fake_ka._state["calls"] == []


def test_duplicate_buy_flag(fake_ka, monkeypatch):
    fake_ka._state["responder"] = _order_ok
    monkeypatch.setattr(data_fetcher, "get_holdings", lambda env_dv="real", fresh=False: _holdings(KODEX))
    strict = OrderExecutor(env_dv="demo", allow_duplicate_buy=False)
    assert strict.execute_signal(Signal("069500", "KODEX 200", Action.BUY, 0.9, "dup", quantity=1)).empty
    assert fake_ka._state["calls"] == []
    assert not strict.execute_signal(Signal("005930", "삼성전자", Action.BUY, 0.9, "new", quantity=1)).empty
    loose = OrderExecutor(env_dv="demo")  # 기본은 추가 매수 허용
    assert not loose.execute_signal(Signal("069500", "KODEX 200", Action.BUY, 0.9, "add", quantity=1)).empty


def test_sell_without_holding_verify_false_uses_signal_quantity(fake_ka, monkeypatch):
    fake_ka._state["responder"] = _order_ok
    monkeypatch.setattr(data_fetcher, "get_holdings", lambda env_dv="real", fresh=False: pd.DataFrame())
    ex = OrderExecutor(env_dv="demo")
    sig = Signal("069500", "KODEX 200", Action.SELL, 0.9, "scalp exit", quantity=9)
    assert ex.execute_signal(sig).empty  # verify_holding=True → 미보유라 생략
    assert fake_ka._state["calls"] == []
    res = ex.execute_signal(sig, verify_holding=False)  # 엔진 추적 수량으로 매도
    assert not res.empty and _last(fake_ka)["params"]["ORD_QTY"] == "9"


def test_sell_verify_false_without_quantity_and_no_holding_is_skipped(fake_ka, monkeypatch):
    fake_ka._state["responder"] = _order_ok
    monkeypatch.setattr(data_fetcher, "get_holdings", lambda env_dv="real", fresh=False: pd.DataFrame())
    ex = OrderExecutor(env_dv="demo")
    sig = Signal("069500", "KODEX 200", Action.SELL, 0.9, "x")
    assert ex.execute_signal(sig, verify_holding=False).empty  # 수량 0 → 주문 생략
    assert fake_ka._state["calls"] == []


def test_sell_quantity_signal_overrides_holdings(ex, fake_ka):
    ex.execute_signal(Signal("069500", "KODEX 200", Action.SELL, 0.9, "partial", quantity=1))
    assert _last(fake_ka)["params"]["ORD_QTY"] == "1"


@pytest.mark.parametrize("name,action,target,expected", [
    ("KODEX 200", Action.BUY, 41_032, "41030"),  # ETF 5원 내림
    ("KODEX 200", Action.SELL, 41_032, "41035"),  # ETF 5원 올림
    ("KODEX 200", Action.BUY, 41_030, "41030"),  # 이미 호가 단위
    ("삼성전자", Action.BUY, 41_032, "41000"),  # 주식 50원 내림
    ("삼성전자", Action.SELL, 41_032, "41050"),  # 주식 50원 올림
    ("tiger 코스닥", Action.BUY, 1_999, "1999"),  # 소문자 브랜드도 ETF, 2천원 미만 1원
    ("동전주", Action.SELL, 1_999, "1999"),
])
def test_limit_order_target_price_rounding(ex, fake_ka, name, action, target, expected):
    sig = Signal("069500", name, action, 0.6, "limit", target_price=target, quantity=1)
    ex.execute_signal(sig, verify_holding=False)
    params = _last(fake_ka)["params"]
    assert params["ORD_DVSN"] == ORD_DVSN_LIMIT and params["ORD_UNPR"] == expected


def test_strong_signal_ignores_target_price(ex, fake_ka):
    ex.execute_signal(Signal("069500", "KODEX 200", Action.BUY, 0.8, "strong", target_price=41_032, quantity=1))
    params = _last(fake_ka)["params"]
    assert params["ORD_DVSN"] == ORD_DVSN_MARKET and params["ORD_UNPR"] == "0"


def test_limit_sell_from_current_price_rounds_up(ex, fake_ka):
    ex.execute_signal(Signal("005930", "삼성전자", Action.SELL, 0.6, "limit", quantity=1), verify_holding=False)
    assert _last(fake_ka)["params"]["ORD_UNPR"] == "41050"


@pytest.mark.parametrize("price_info", [{}, {"price": 0}, {"price": -1}])
def test_current_price_failure_falls_back_to_market(ex, fake_ka, monkeypatch, price_info):
    monkeypatch.setattr(data_fetcher, "get_current_price", lambda code, env_dv="real": price_info)
    ex.execute_signal(Signal("069500", "KODEX 200", Action.BUY, 0.6, "limit"))
    params = _last(fake_ka)["params"]
    assert params["ORD_DVSN"] == ORD_DVSN_MARKET and params["ORD_UNPR"] == "0" and params["ORD_QTY"] == "1"


def test_order_success_invalidates_caches(ex, fake_ka):
    ex.position_manager.get_positions()
    assert ex.position_manager._holdings_cache is not None
    gen = data_fetcher._balance_gen
    res = ex.execute_signal(Signal("069500", "KODEX 200", Action.BUY, 0.9, "x", quantity=2))
    assert res.iloc[0]["ODNO"] == "0000777"
    assert ex.position_manager._holdings_cache is None and data_fetcher._balance_gen > gen
    p = _last(fake_ka)["params"]
    assert p["CANO"] == "12345678" and p["ACNT_PRDT_CD"] == "01" and p["PDNO"] == "069500"


def test_order_api_failure_keeps_cache(ex, fake_ka):
    fake_ka._state["responder"] = lambda *a: FakeResp(ok=False, msg_cd="APBK0013", msg1="잔고 부족")
    ex.position_manager.get_positions()
    assert ex.execute_signal(Signal("069500", "KODEX 200", Action.BUY, 0.9, "x", quantity=1)).empty
    assert ex.position_manager._holdings_cache is not None  # 실패면 무효화하지 않음


def test_order_exception_returns_empty(ex, fake_ka):
    def boom(*a):
        raise ConnectionError("socket closed")

    fake_ka._state["responder"] = boom
    assert ex.execute_signal(Signal("069500", "KODEX 200", Action.BUY, 0.9, "x", quantity=1)).empty


def test_order_unauthenticated_returns_empty(ex, fake_ka, monkeypatch):
    monkeypatch.setitem(fake_ka._state, "trenv", fake_ka._state["trenv"]._replace(my_url=None))
    assert ex.execute_signal(Signal("069500", "KODEX 200", Action.BUY, 0.9, "x", quantity=1)).empty
    assert fake_ka._state["calls"] == []


def test_real_env_buy_tr_id(fake_ka, monkeypatch):
    fake_ka._state["responder"] = _order_ok
    OrderExecutor(env_dv="prod").execute_signal(Signal("069500", "KODEX 200", Action.BUY, 0.9, "x", quantity=1))
    assert _last(fake_ka)["tr_id"] == "TTTC0802U" and _last(fake_ka)["post"] is True


def test_executor_static_helpers_etf_flag():
    assert OrderExecutor._get_tick_size(41_000, etf=True) == 5
    assert OrderExecutor._round_to_tick(41_032, Action.HOLD, etf=True) == 41_030  # SELL 외에는 내림


# ===========================================================================
# Signal
# ===========================================================================

@pytest.mark.parametrize("strength", [-0.01, 1.01, float("nan"), float("inf"), -math.inf])
def test_signal_rejects_bad_strength(strength):
    with pytest.raises(ValueError, match="strength"):
        Signal("069500", "x", Action.BUY, strength, "r")


@pytest.mark.parametrize("code", ["", "69500", "0695000", "0069500"])
def test_signal_rejects_bad_code_length(code):
    with pytest.raises(ValueError, match="stock_code"):
        Signal(code, "x", Action.BUY, 0.5, "r")


def test_signal_boundaries_and_immutability():
    lo = Signal("069500", "x", Action.BUY, 0.0, "r")
    hi = Signal("069500", "x", Action.BUY, 1.0, "r")
    assert not lo.is_actionable() and hi.is_strong() and hi.is_actionable()
    assert Signal("069500", "x", Action.BUY, 0.8, "r").is_strong()
    assert not Signal("069500", "x", Action.BUY, 0.79, "r").is_strong()
    assert Signal("069500", "x", Action.SELL, 0.5, "r").is_actionable()
    assert not Signal("069500", "x", Action.SELL, 0.49, "r").is_actionable()
    assert not Signal("069500", "x", Action.HOLD, 1.0, "r").is_actionable()
    with pytest.raises(dataclasses.FrozenInstanceError):
        hi.quantity = 1
    changed = dataclasses.replace(hi, quantity=2)
    assert changed.quantity == 2 and hi.quantity is None
    with pytest.raises(ValueError):
        dataclasses.replace(hi, strength=2.0)  # 새 인스턴스도 검증
    with pytest.raises(TypeError):
        Signal("069500", "x", Action.BUY, 0.5)  # reason 필수
    assert hi.target_price is None and hi.timestamp is not None


def test_signal_str():
    s = str(Signal("069500", "KODEX 200", Action.SELL, 0.456, "tp"))
    assert s == "Signal(KODEX 200[069500] SELL strength=0.46 reason='tp')"


# ===========================================================================
# ticks
# ===========================================================================

@pytest.mark.parametrize("price,tick", [
    (0, 1), (1, 1), (1_999, 1), (2_000, 5), (4_999, 5), (5_000, 10), (19_999, 10), (20_000, 50),
    (49_999, 50), (50_000, 100), (199_999, 100), (200_000, 500), (499_999, 500), (500_000, 1_000),
    (1_999.5, 1), (10_000_000, 1_000),
])
def test_stock_tick_boundaries(price, tick):
    assert ticks.stock_tick_size(price) == tick
    assert ticks.tick_size(price) == tick


@pytest.mark.parametrize("price,tick", [(0, 1), (1_999, 1), (1_999.99, 1), (2_000, 5), (500_000, 5)])
def test_etf_tick_boundaries(price, tick):
    assert ticks.etf_tick_size(price) == tick
    assert ticks.tick_size(price, etf=True) == tick


@pytest.mark.parametrize("name,expected", [
    ("KODEX 200", True), ("kodex 200", True), ("  TIGER 코스닥150", True), ("KoAct 배당", True),
    ("마이다스 ETF", True), ("1Q 200", True), ("삼성전자", False), ("", False), (None, False),
    ("SK하이닉스", False), ("NAVER", False),
])
def test_is_etf_name(name, expected):
    assert ticks.is_etf_name(name) is expected


@pytest.mark.parametrize("price,up,etf,expected", [
    (20_030, False, False, 20_000), (20_030, True, False, 20_050), (20_000, True, False, 20_000),
    (1_999, True, False, 1_999), (4_997, True, False, 5_000), (4_997, False, False, 4_995),
    (41_032, False, True, 41_030), (41_032, True, True, 41_035), (1_999.4, False, True, 1_999),
    (1_999.4, True, True, 2_000), (500_001, True, False, 501_000),
])
def test_round_to_tick(price, up, etf, expected):
    out = ticks.round_to_tick(price, up, etf)
    assert out == expected and isinstance(out, int)


# ===========================================================================
# OrderbookWebSocketManager
# ===========================================================================

def _ob(*a, **k):
    return {"current_price": 41000, "ask_prices": [41050], "bid_prices": [40950]}


class Collector:
    def __init__(self):
        self.received = []

    async def send_json(self, data):
        self.received.append(data)


class Flaky:
    """정해진 순서대로 실패(True)/성공(False) 하는 클라이언트"""

    def __init__(self, plan):
        self.plan, self.calls = list(plan), 0

    async def send_json(self, data):
        self.calls += 1
        if self.plan and self.plan.pop(0):
            raise RuntimeError("send failed")


def test_build_payload_fills_defaults():
    p = OrderbookWebSocketManager._build_payload("069500", {"current_price": 1})
    assert p["type"] == "orderbook" and p["stock_code"] == "069500"
    assert p["data"] == {"current_price": 1, "ask_prices": [], "ask_volumes": [], "bid_prices": [],
                         "bid_volumes": [], "total_ask_volume": 0, "total_bid_volume": 0}


def test_subscribe_twice_and_unsubscribe_twice(monkeypatch):
    monkeypatch.setattr(data_fetcher, "get_orderbook", _ob)

    async def run():
        mgr = OrderbookWebSocketManager(poll_interval=0.01)
        await mgr.start()
        await mgr.start()  # 두 번 start 해도 그대로
        c = Collector()
        await mgr.subscribe_orderbook("069500", c)
        task = mgr.polling_tasks["069500"]
        await mgr.subscribe_orderbook("069500", c)  # 같은 클라이언트 → 1개, 태스크 재사용
        assert len(mgr.subscriptions["069500"]) == 1 and mgr.polling_tasks["069500"] is task
        await mgr.unsubscribe_orderbook("069500", Collector())  # 모르는 클라이언트 → 무시
        assert "069500" in mgr.subscriptions
        await mgr.unsubscribe_orderbook("069500", c)
        await mgr.unsubscribe_orderbook("069500", c)  # 두 번째 해제는 무시
        await mgr.unsubscribe_orderbook("999999", c)  # 구독 없는 종목도 무시
        await asyncio.sleep(0)
        assert "069500" not in mgr.subscriptions and "069500" not in mgr.polling_tasks
        assert task.cancelled() or task.done()
        await mgr.stop()

    asyncio.run(run())


def test_ensure_polling_restarts_finished_task(monkeypatch):
    monkeypatch.setattr(data_fetcher, "get_orderbook", _ob)

    async def run():
        mgr = OrderbookWebSocketManager(poll_interval=0.01)
        await mgr.start()
        c = Collector()
        await mgr.subscribe_orderbook("069500", c)
        old = mgr.polling_tasks["069500"]
        old.cancel()
        await asyncio.gather(old, return_exceptions=True)
        await mgr.subscribe_orderbook("069500", c)  # 끝난 태스크면 새로 만든다
        assert mgr.polling_tasks["069500"] is not old
        await asyncio.sleep(0.03)
        await mgr.stop()
        return c.received

    assert asyncio.run(run())


def test_empty_or_failing_fetch_sends_nothing_and_keeps_polling(monkeypatch):
    results = iter([None, {}, RuntimeError("fetch boom"), _ob()])
    seen = {"n": 0}

    def fetch(stock_code, env_dv="real"):
        seen["n"] += 1
        item = next(results, _ob())
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(data_fetcher, "get_orderbook", fetch)

    async def run():
        mgr = OrderbookWebSocketManager(env_dv="real", poll_interval=0.005)
        c = Collector()
        await mgr.subscribe_orderbook("069500", c)
        await mgr.start()
        for _ in range(100):
            if c.received:
                break
            await asyncio.sleep(0.005)
        assert "069500" in mgr.subscriptions  # 실패로 구독이 끊기지 않음
        await mgr.stop()
        return c.received

    received = asyncio.run(run())
    assert seen["n"] >= 4 and received
    assert "fetch_ms" in received[0]["data"]


def test_consecutive_failures_unsubscribe_after_max(monkeypatch):
    monkeypatch.setattr(data_fetcher, "get_orderbook", _ob)

    async def run():
        mgr = OrderbookWebSocketManager(poll_interval=0.001)
        bad = Flaky([True] * 100)
        good = Collector()
        await mgr.start()
        await mgr.subscribe_orderbook("069500", bad)
        await mgr.subscribe_orderbook("069500", good)
        for _ in range(200):
            if bad not in mgr.subscriptions.get("069500", ()):
                break
            await asyncio.sleep(0.001)
        assert bad.calls == MAX_CONSECUTIVE_FAILURES  # 정확히 N번 연속 실패 후 해제
        assert good in mgr.subscriptions["069500"]
        assert id(bad) not in mgr._failures
        await mgr.stop()

    asyncio.run(run())


def test_success_resets_failure_count(monkeypatch):
    monkeypatch.setattr(data_fetcher, "get_orderbook", _ob)
    n = MAX_CONSECUTIVE_FAILURES - 1
    plan = [True] * n + [False] + [True] * n + [False] * 50

    async def run():
        mgr = OrderbookWebSocketManager(poll_interval=0.001)
        c = Flaky(plan)
        await mgr.start()
        await mgr.subscribe_orderbook("069500", c)
        for _ in range(300):
            if c.calls >= len(plan) - 45:
                break
            await asyncio.sleep(0.001)
        still = c in mgr.subscriptions.get("069500", ())
        await mgr.stop()
        return still

    assert asyncio.run(run()) is True  # 중간 성공이 연속 실패 카운트를 끊는다


def test_last_client_failing_stops_polling_task(monkeypatch):
    monkeypatch.setattr(data_fetcher, "get_orderbook", _ob)

    async def run():
        mgr = OrderbookWebSocketManager(poll_interval=0.001)
        bad = Flaky([True] * 100)
        await mgr.start()
        await mgr.subscribe_orderbook("069500", bad)
        task = mgr.polling_tasks["069500"]
        await asyncio.wait_for(task, 1)  # 루프가 스스로 해제하고 정상 종료
        assert "069500" not in mgr.subscriptions and not task.cancelled()
        await mgr.stop()

    asyncio.run(run())


def test_client_cancelled_error_propagates(monkeypatch):
    monkeypatch.setattr(data_fetcher, "get_orderbook", _ob)

    class Cancels:
        async def send_json(self, data):
            raise asyncio.CancelledError()

    async def run():
        mgr = OrderbookWebSocketManager(poll_interval=0.001)
        await mgr.start()
        await mgr.subscribe_orderbook("069500", Cancels())
        task = mgr.polling_tasks["069500"]
        await asyncio.gather(task, return_exceptions=True)
        assert task.cancelled()  # CancelledError 는 삼키지 않는다
        await mgr.stop()

    asyncio.run(run())


def test_stop_while_fetch_in_flight(monkeypatch):
    import threading
    entered, release = threading.Event(), threading.Event()

    def slow(stock_code, env_dv="real"):
        entered.set()
        release.wait(1)
        return _ob()

    monkeypatch.setattr(data_fetcher, "get_orderbook", slow)

    async def run():
        mgr = OrderbookWebSocketManager(poll_interval=0.001)
        c = Collector()
        await mgr.start()
        await mgr.subscribe_orderbook("069500", c)
        task = mgr.polling_tasks["069500"]
        while not entered.is_set():
            await asyncio.sleep(0.001)
        await mgr.stop()  # 조회 중에 정지 → 태스크 취소, 구독 정리
        assert task.done() and not mgr.running and not mgr.polling_tasks and not mgr.subscriptions
        release.set()
        return c.received

    assert asyncio.run(run()) == []


def test_running_false_exits_loop_normally(monkeypatch):
    monkeypatch.setattr(data_fetcher, "get_orderbook", _ob)

    async def run():
        mgr = OrderbookWebSocketManager(poll_interval=0.001)
        await mgr.start()
        await mgr.subscribe_orderbook("069500", Collector())
        task = mgr.polling_tasks["069500"]
        mgr.running = False
        await asyncio.wait_for(task, 1)
        assert task.done() and not task.cancelled()
        await mgr.stop()

    asyncio.run(run())


def test_get_ws_manager_singleton(monkeypatch):
    monkeypatch.setattr(wsm, "_ws_manager", None)
    a = wsm.get_ws_manager(poll_interval=0.5)
    assert a.env_dv == "demo" and a.poll_interval == 0.5
    b = wsm.get_ws_manager("real")  # 다른 env 는 경고만, 같은 인스턴스
    assert b is a and b.env_dv == "demo"
    assert wsm.get_ws_manager("demo") is a and wsm.get_ws_manager() is a

    monkeypatch.setattr(wsm, "_ws_manager", None)
    assert wsm.get_ws_manager("real").env_dv == "real"
