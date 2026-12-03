import asyncio
from datetime import date, datetime

import numpy as np
import pandas as pd
import pytest

import main
from strategy_builder.core import data_fetcher
from strategy_builder.core.signal import Action


def falling_daily(n: int = 60) -> pd.DataFrame:
    close = np.linspace(50000, 30000, n).round()
    return pd.DataFrame({
        "date": [f"202608{i % 28 + 1:02d}" for i in range(n)],
        "open": close, "high": close + 100, "low": close - 100, "close": close, "volume": 1000,
    })


def rising_daily(n: int = 60) -> pd.DataFrame:
    df = falling_daily(n)
    df["close"] = df["close"].iloc[::-1].to_numpy()
    return df


@pytest.fixture(autouse=True)
def reset_caches(monkeypatch):
    main._daily_cache.clear()
    main._trading_day_cache.clear()
    monkeypatch.setattr(main, "STRATEGY", "swing_rsi")  # 이 파일은 RSI 스윙 전략 테스트 (초단타는 test_scalper.py)
    yield
    main._daily_cache.clear()


def test_generate_signal_buy_has_reason_and_quantity(monkeypatch):
    monkeypatch.setattr(data_fetcher, "get_daily_prices", lambda code, days, env_dv: falling_daily())
    sig = main.generate_signal("069500", "KODEX 200", 29000)
    assert sig is not None and sig.action == Action.BUY
    assert sig.quantity == 1 and sig.reason.startswith("RSI(14)=")
    assert sig.is_strong()


def test_generate_signal_none_when_rsi_high_or_no_data(monkeypatch):
    monkeypatch.setattr(data_fetcher, "get_daily_prices", lambda code, days, env_dv: rising_daily())
    assert main.generate_signal("069500", "KODEX 200", 60000) is None
    main._daily_cache.clear()
    monkeypatch.setattr(data_fetcher, "get_daily_prices", lambda code, days, env_dv: pd.DataFrame())
    assert main.generate_signal("069500", "KODEX 200", 60000) is None


def test_daily_cache_hits_and_does_not_cache_empty(monkeypatch):
    calls = []

    def fake(code, days, env_dv):
        calls.append(code)
        return falling_daily() if len(calls) > 1 else pd.DataFrame()

    monkeypatch.setattr(data_fetcher, "get_daily_prices", fake)
    assert main._get_cached_daily_prices("069500").empty
    assert not main._get_cached_daily_prices("069500").empty  # 실패는 캐시 안 됨 → 재호출
    main._get_cached_daily_prices("069500")
    assert len(calls) == 2  # 성공 결과는 캐시


def test_build_live_daily_df_updates_or_appends_today():
    df = falling_daily(20)
    today = df.iloc[-1]["date"]
    live = main.build_live_daily_df(df, 12345, today)
    assert len(live) == len(df) and live.iloc[-1]["close"] == 12345
    live2 = main.build_live_daily_df(df, 12345, "20991231")
    assert len(live2) == len(df) + 1 and live2.iloc[-1]["close"] == 12345
    assert live2["close"].dtype.kind in "if"


def test_is_market_open_weekday_hours(monkeypatch):
    monkeypatch.setattr(data_fetcher, "get_is_trading_day", lambda d, env: None)
    assert main.is_market_open(datetime(2026, 9, 22, 10, 0))  # 화요일
    assert not main.is_market_open(datetime(2026, 9, 22, 8, 59))
    assert not main.is_market_open(datetime(2026, 9, 22, 15, 31))
    assert not main.is_market_open(datetime(2026, 9, 20, 10, 0))  # 일요일


def test_is_market_open_respects_holiday_api(monkeypatch):
    monkeypatch.setattr(data_fetcher, "get_is_trading_day", lambda d, env: False)
    assert not main.is_market_open(datetime(2026, 9, 22, 10, 0))
    assert main._trading_day_cache[date(2026, 9, 22)] == (False, None)  # 확정 결과는 하루 캐시


class DummyPositions:
    def __init__(self, positions=None):
        self.positions = positions or {}

    def get_position(self, code):
        return self.positions.get(code)


class DummyExecutor:
    env_dv = "demo"

    def __init__(self, positions=None):
        self.executed = []
        self.position_manager = DummyPositions(positions)

    def execute_signal(self, signal, verify_holding=True):
        self.executed.append(signal)
        return pd.DataFrame([{"ODNO": "1"}])


def test_kill_switch_sets_baseline_then_liquidates(monkeypatch):
    values = iter([1_000_000, 990_000, 960_000])
    monkeypatch.setattr(data_fetcher, "get_deposit", lambda env: {"total_eval": next(values)})
    holdings = pd.DataFrame([{"stock_code": "069500", "stock_name": "KODEX 200", "quantity": 2}])
    monkeypatch.setattr(data_fetcher, "get_holdings", lambda env: holdings)
    monkeypatch.setattr(data_fetcher, "get_holdings_checked", lambda env: holdings)
    monkeypatch.setattr(main, "KILL_SWITCH_CHECK_INTERVAL_SEC", 0)
    main.KILL_SWITCH_EVENT.clear()

    ex = DummyExecutor()
    ks = main.KillSwitch(ex)
    assert ks.check() is False and ks.baseline_total_eval == 1_000_000
    assert ks.check() is False  # -1%
    assert ks.check() is True  # -4% → 발동
    assert ks.triggered
    assert len(ex.executed) == 1
    sold = ex.executed[0]
    assert sold.action == Action.SELL and sold.quantity == 2 and sold.is_strong()
    assert main.KILL_SWITCH_EVENT.is_set()
    assert ks.check() is True  # 이후에는 항상 True
    main.KILL_SWITCH_EVENT.clear()


def test_signal_client_places_one_share_order(monkeypatch):
    monkeypatch.setattr(data_fetcher, "get_daily_prices", lambda code, days, env_dv: falling_daily())
    monkeypatch.setattr(data_fetcher, "get_buyable_amount", lambda code, price, env: {"quantity": 5})
    monkeypatch.setattr(data_fetcher, "get_deposit", lambda env: {"total_eval": 1_000_000})

    ex = DummyExecutor()
    client = main.SignalClient("069500", "KODEX 200", ex, main.KillSwitch(ex))
    payload = {"type": "orderbook", "data": {"current_price": 29000}}

    asyncio.run(client.send_json(payload))
    asyncio.run(client.send_json(payload))  # MIN_ORDER_INTERVAL 내 재시그널 → 무시

    assert len(ex.executed) == 1
    assert ex.executed[0].quantity == 1


def test_signal_client_skips_when_not_buyable(monkeypatch):
    monkeypatch.setattr(data_fetcher, "get_daily_prices", lambda code, days, env_dv: falling_daily())
    monkeypatch.setattr(data_fetcher, "get_buyable_amount", lambda code, price, env: {"quantity": 0})
    monkeypatch.setattr(data_fetcher, "get_deposit", lambda env: {"total_eval": 1_000_000})
    ex = DummyExecutor()
    client = main.SignalClient("069500", "KODEX 200", ex, main.KillSwitch(ex))
    client.on_tick(29000)
    assert ex.executed == []


# ---------------------------------------------------------------------------
# 회귀 테스트: 2026-09-28 점검에서 재현된 중대 결함
# ---------------------------------------------------------------------------

def test_tick_exception_does_not_drop_subscription(monkeypatch):
    """틱 처리 예외가 나도 구독이 유지되고 다음 틱을 계속 처리해야 한다"""
    from strategy_builder.core.websocket_manager import OrderbookWebSocketManager

    monkeypatch.setattr(data_fetcher, "get_orderbook", lambda c, e: {"current_price": 29000})
    monkeypatch.setattr(main, "KILL_SWITCH_CHECK_INTERVAL_SEC", 0)
    calls = {"n": 0}

    def flaky(env):
        calls["n"] += 1
        raise RuntimeError("unexpected")

    monkeypatch.setattr(data_fetcher, "get_deposit", flaky)

    async def run():
        mgr = OrderbookWebSocketManager(poll_interval=0.01)
        await mgr.start()
        ex = DummyExecutor()
        await mgr.subscribe_orderbook("069500", main.SignalClient("069500", "K", ex, main.KillSwitch(ex)))
        await asyncio.sleep(0.2)
        subscribed = "069500" in mgr.subscriptions
        await mgr.stop()
        return subscribed

    assert asyncio.run(run()) is True
    assert calls["n"] > 3  # 예외 이후에도 계속 틱 처리


def test_kill_switch_liquidation_isolates_failures_and_always_shuts_down(monkeypatch, caplog):
    """한 종목 매도가 예외를 내도 나머지는 매도되고 종료 신호는 반드시 전송돼야 한다"""
    monkeypatch.setattr(main, "KILL_SWITCH_CHECK_INTERVAL_SEC", 0)
    values = iter([1_000_000, 900_000])
    monkeypatch.setattr(data_fetcher, "get_deposit", lambda env: {"total_eval": next(values)})
    holdings = pd.DataFrame([
        {"stock_code": "Q530036", "stock_name": "ETN", "quantity": 1},  # Signal 검증 실패 유발
        {"stock_code": "069500", "stock_name": "KODEX 200", "quantity": 2},
    ])
    monkeypatch.setattr(data_fetcher, "get_holdings", lambda env: holdings)
    monkeypatch.setattr(data_fetcher, "get_holdings_checked", lambda env: holdings)
    main.KILL_SWITCH_EVENT.clear()

    ex = DummyExecutor()
    ks = main.KillSwitch(ex)
    ks.check()
    assert ks.check() is True
    assert [s.stock_code for s in ex.executed] == ["069500"]
    assert main.KILL_SWITCH_EVENT.is_set()
    assert "ETN(Q530036) - 수동 매도 필요" in caplog.text
    main.KILL_SWITCH_EVENT.clear()


def test_daily_buy_cap(monkeypatch):
    """RSI 과매도가 계속돼도 종목당 하루 MAX_BUYS_PER_STOCK_PER_DAY 회까지만 매수"""
    monkeypatch.setattr(data_fetcher, "get_daily_prices", lambda code, days, env_dv: falling_daily())
    monkeypatch.setattr(data_fetcher, "get_buyable_amount", lambda code, price, env: {"quantity": 10**6})
    monkeypatch.setattr(data_fetcher, "get_deposit", lambda env: {"total_eval": 10**9})
    monkeypatch.setattr(main, "MIN_ORDER_INTERVAL_SEC", 0)
    ex = DummyExecutor()
    client = main.SignalClient("069500", "K", ex, main.KillSwitch(ex))
    for _ in range(390):
        client.on_tick(29000)
    assert len(ex.executed) == main.MAX_BUYS_PER_STOCK_PER_DAY


def test_position_pct_cap(monkeypatch):
    """기존 보유 + 신규 매수가 총평가금액의 MAX_POSITION_PCT 를 넘으면 매수하지 않음"""
    monkeypatch.setattr(data_fetcher, "get_daily_prices", lambda code, days, env_dv: falling_daily())
    monkeypatch.setattr(data_fetcher, "get_buyable_amount", lambda code, price, env: {"quantity": 10})
    monkeypatch.setattr(data_fetcher, "get_deposit", lambda env: {"total_eval": 1_000_000})
    ex = DummyExecutor(positions={"069500": {"eval_amount": 190_000}})  # 19% 보유 + 2.9% → 21.9%
    client = main.SignalClient("069500", "K", ex, main.KillSwitch(ex))
    client.on_tick(29000)
    assert ex.executed == []


# ---------------------------------------------------------------------------
# AI 검토기 연동
# ---------------------------------------------------------------------------

class StubReviewer:
    name = "stub"

    def __init__(self, approve):
        from strategy_builder.review import ReviewDecision
        self.calls = 0
        self._decision = lambda: ReviewDecision(approve, 0.9 if approve else 0.1, "stub", ["test"])

    def review(self, ctx):
        self.calls += 1
        self.ctx = ctx
        return self._decision()


def _review_env(monkeypatch):
    monkeypatch.setattr(data_fetcher, "get_daily_prices", lambda code, days, env_dv: falling_daily())
    monkeypatch.setattr(data_fetcher, "get_buyable_amount", lambda code, price, env: {"quantity": 10})
    monkeypatch.setattr(data_fetcher, "get_deposit", lambda env: {"total_eval": 10**8})
    monkeypatch.setattr(main._market_extras, "get", lambda code, env: ([{"title": "t"}], pd.DataFrame()))
    monkeypatch.setattr(main, "MIN_ORDER_INTERVAL_SEC", 0)


def test_reviewer_rejection_blocks_order_and_cools_down(monkeypatch, tmp_path):
    from strategy_builder.review.log import DecisionLogger
    _review_env(monkeypatch)
    ex = DummyExecutor()
    rv = StubReviewer(approve=False)
    log = DecisionLogger(tmp_path / "d.jsonl")
    client = main.SignalClient("069500", "K", ex, main.KillSwitch(ex), rv, log)
    client.on_tick(29000, {"total_bid_volume": 200, "total_ask_volume": 100})
    client.on_tick(29000)  # 쿨다운 중 → 재검토 안 함
    assert ex.executed == [] and rv.calls == 1
    assert rv.ctx.orderbook_imbalance == 2.0 and rv.ctx.news_titles == ["t"]
    assert len((tmp_path / "d.jsonl").read_text(encoding="utf-8").splitlines()) == 1


def test_reviewer_approval_places_order_with_review_reason(monkeypatch):
    _review_env(monkeypatch)
    ex = DummyExecutor()
    client = main.SignalClient("069500", "K", ex, main.KillSwitch(ex), StubReviewer(approve=True))
    client.on_tick(29000)
    assert len(ex.executed) == 1
    assert "[stub] 승인" in ex.executed[0].reason and ex.executed[0].reason.startswith("RSI(14)=")
