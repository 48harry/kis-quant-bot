"""
main.py 오케스트레이션의 경계·실패 경로 (기존 test_main/test_scalper/test_safety_fixes 가 다루지 않는 분기).

킬 스위치(기준 0·음수, 동시 발동, 수동 두 번, 청산 실패), 주문 상한 경계, 장 시간 경계, 일봉 캐시 TTL,
RSI 시그널 경계, 스윙 한도 경로, 초단타 확인 경로, 세션 헬퍼(대기·처리 중 틱·보고서·워밍업), run_bot 분기.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime
from typing import Iterator, List

import numpy as np
import pandas as pd
import pytest

import main
from strategy_builder.core import data_fetcher, indicators
from strategy_builder.core.signal import Action
from strategy_builder.runtime import BOT_STATE
from strategy_builder.strategies import ScalpParams
from tests.test_main import DummyExecutor, StubReviewer, falling_daily, rising_daily
from tests.test_safety_fixes import PM, Exec, clock  # noqa: F401 (fixture)
from tests.test_scalper import FLAT, T0, P, run_ticks, scalp_env  # noqa: F401 (fixture)


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    main._daily_cache.clear()
    main._trading_day_cache.clear()
    main.KILL_SWITCH_EVENT.clear()
    monkeypatch.setattr(main, "_main_loop", None)
    BOT_STATE.reset()
    yield
    main._daily_cache.clear()
    main._trading_day_cache.clear()
    main.KILL_SWITCH_EVENT.clear()
    BOT_STATE.reset()


@pytest.fixture
def mainlog() -> Iterator[List[str]]:
    """main 로거가 남긴 메시지 (INFO 이상) - 알림 대신 로그로 남기는 내용 확인용"""
    out: List[str] = []

    class Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            out.append(record.getMessage())

    handler, lg = Collect(logging.INFO), logging.getLogger("main")
    old = lg.level
    lg.addHandler(handler)
    lg.setLevel(logging.INFO)
    yield out
    lg.removeHandler(handler)
    lg.setLevel(old)


def _holdings(*rows) -> pd.DataFrame:
    return pd.DataFrame([{"stock_code": c, "stock_name": n, "quantity": q} for c, n, q in rows],
                        columns=["stock_code", "stock_name", "quantity"])


class FailExec(DummyExecutor):
    """매도/매수 주문이 모두 빈 결과(실패)."""

    def execute_signal(self, signal, verify_holding=True):
        self.executed.append(signal)
        return pd.DataFrame()


# ---------------------------------------------------------------------------
# 킬 스위치
# ---------------------------------------------------------------------------

def test_kill_switch_ignores_zero_total_eval_and_keeps_no_baseline(monkeypatch):
    monkeypatch.setattr(main, "KILL_SWITCH_CHECK_INTERVAL_SEC", 0)
    monkeypatch.setattr(data_fetcher, "get_deposit", lambda env: {"total_eval": 0})
    ks = main.KillSwitch(DummyExecutor())
    assert ks.check() is False and ks.baseline_total_eval is None
    monkeypatch.setattr(data_fetcher, "get_deposit", lambda env: {})
    assert ks.check() is False and ks.baseline_total_eval is None
    assert BOT_STATE.snapshot()["equity"] == []  # 실패한 조회는 자산 추이에 넣지 않음


def test_kill_switch_negative_baseline_never_triggers(monkeypatch):
    monkeypatch.setattr(main, "KILL_SWITCH_CHECK_INTERVAL_SEC", 0)
    values = iter([-100, -1_000_000])
    monkeypatch.setattr(data_fetcher, "get_deposit", lambda env: {"total_eval": next(values)})
    ks = main.KillSwitch(DummyExecutor())
    assert ks.check() is False and ks.baseline_total_eval == -100
    assert ks.check() is False and not ks.triggered  # 기준 <= 0 이면 판단하지 않음


def test_kill_switch_check_interval_skips_balance_query(monkeypatch):
    calls = []
    monkeypatch.setattr(data_fetcher, "get_deposit", lambda env: calls.append(1) or {"total_eval": 1_000})
    now = {"t": 1000.0}
    monkeypatch.setattr(main.time, "monotonic", lambda: now["t"])
    ks = main.KillSwitch(DummyExecutor())
    ks.check()
    now["t"] += main.KILL_SWITCH_CHECK_INTERVAL_SEC - 0.001
    assert ks.check() is False and len(calls) == 1
    now["t"] += 0.001
    ks.check()
    assert len(calls) == 2


def test_kill_switch_exact_threshold_triggers_and_custom_loss_rate(monkeypatch, mainlog):
    monkeypatch.setattr(main, "KILL_SWITCH_CHECK_INTERVAL_SEC", 0)
    values = iter([1_000_000, 990_000, 1_000_000, 970_000])
    monkeypatch.setattr(data_fetcher, "get_deposit", lambda env: {"total_eval": next(values)})
    monkeypatch.setattr(data_fetcher, "get_holdings_checked", lambda env: _holdings())
    ks = main.KillSwitch(DummyExecutor(), loss_rate=-0.01)
    assert ks.loss_rate == -0.01
    ks.check()
    assert ks.check() is True  # 정확히 -1% 에서 발동 (loss_rate > 기준 일 때만 통과)
    assert "킬 스위치: 보유 종목 없음 - 매도할 것이 없습니다" in mainlog
    ks2 = main.KillSwitch(DummyExecutor())  # 전역 KILL_SWITCH_LOSS_RATE 를 매번 읽음
    monkeypatch.setattr(main, "KILL_SWITCH_LOSS_RATE", -0.05)
    ks2.check()
    assert ks2.check() is False and ks2.loss_rate == -0.05


def test_kill_switch_concurrent_trigger_during_balance_query(monkeypatch):
    """잔고 조회(잠금 밖) 동안 다른 스레드가 발동시켰으면 True"""
    monkeypatch.setattr(main, "KILL_SWITCH_CHECK_INTERVAL_SEC", 0)
    ks = main.KillSwitch(DummyExecutor())

    def query(env):
        ks.triggered = True
        return {"total_eval": 1_000_000}

    monkeypatch.setattr(data_fetcher, "get_deposit", query)
    assert ks.check() is True and ks.baseline_total_eval is None


def test_trigger_manual_twice_and_failed_holdings(monkeypatch, mainlog):
    monkeypatch.setattr(data_fetcher, "get_deposit", lambda env: {"total_eval": 0})
    monkeypatch.setattr(data_fetcher, "get_holdings_checked", lambda env: None)
    ex = DummyExecutor()
    ks = main.KillSwitch(ex)
    assert ks.trigger_manual("대시보드 수동") is True
    assert ks.triggered and ex.halt_buys is True
    assert ks.trigger_manual() is False  # 이미 발동
    assert ex.executed == []
    assert "킬 스위치 매도 실패 종목: 잔고 조회 실패" in mainlog and "프로그램 종료 신호" in mainlog[-1]
    assert main.KILL_SWITCH_EVENT.is_set()
    assert any(e["message"] == "킬 스위치 대시보드 수동" for e in BOT_STATE.snapshot()["events"])


def test_trigger_manual_reports_loss_against_baseline(monkeypatch, mainlog):
    monkeypatch.setattr(data_fetcher, "get_deposit", lambda env: {"total_eval": 950_000})
    monkeypatch.setattr(data_fetcher, "get_holdings_checked", lambda env: _holdings())
    ks = main.KillSwitch(DummyExecutor())
    ks.baseline_total_eval = 1_000_000.0
    assert ks.trigger_manual() is True
    assert any("손실률 -5.00%" in m for m in mainlog)


def test_liquidation_order_failure_is_reported(monkeypatch, mainlog):
    monkeypatch.setattr(data_fetcher, "get_holdings_checked",
                        lambda env: _holdings(("069500", "KODEX 200", 3), ("114800", "KODEX 인버스", 7)))
    ex = FailExec()
    main.KillSwitch(ex)._liquidate_all_and_signal_shutdown(-0.05, 1_000_000, 950_000)
    assert [s.quantity for s in ex.executed] == [3, 3, 3, 7, 7, 7]  # 종목마다 3번까지 다시 시도
    assert all(s.action == Action.SELL and s.is_strong() for s in ex.executed)
    assert "전량매도 실패: KODEX 200(069500) - 수동 매도 필요" in mainlog
    assert "킬 스위치 매도 실패 종목: KODEX 200(069500), KODEX 인버스(114800)" in mainlog
    assert main.KILL_SWITCH_EVENT.is_set()


def test_liquidation_unexpected_exception_still_shuts_down(monkeypatch, mainlog):
    def boom(env):
        raise RuntimeError("balance API exploded")

    monkeypatch.setattr(data_fetcher, "get_holdings_checked", boom)
    main.KillSwitch(DummyExecutor())._liquidate_all_and_signal_shutdown(-0.05, 1.0, 0.9)
    assert "킬 스위치 청산 처리 중 예외 - 계좌를 직접 확인하세요" in mainlog
    assert main.KILL_SWITCH_EVENT.is_set()


def test_request_shutdown_uses_running_loop_from_worker_thread(monkeypatch):
    async def run():
        monkeypatch.setattr(main, "_main_loop", asyncio.get_running_loop())
        await asyncio.to_thread(main.request_shutdown)
        await asyncio.sleep(0)
        return main.KILL_SWITCH_EVENT.is_set()

    assert asyncio.run(run()) is True


# ---------------------------------------------------------------------------
# 주문 상한 · 환경 · 장 시간
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("cap,qty,price,expected", [
    (0, 5, 1_000, 5),            # 상한 0 = 제한 없음
    (100_000, 5, 0, 5),          # 가격 0 이하는 판단 불가 → 그대로
    (100_000, 5, -10, 5),
    (100_000, 5, 20_000, 5),     # 정확히 상한
    (100_000, 5, 20_001, 4),     # 1원 초과 → 한 주 줄임
    (100_000, 5, 100_000, 1),
    (100_000, 5, 100_001, 0),    # 1주도 안 됨
    (100_000, 0, 1_000, 0),
])
def test_cap_order_qty_boundaries(monkeypatch, cap, qty, price, expected):
    monkeypatch.setattr(main, "MAX_ORDER_AMOUNT", cap)
    assert main.cap_order_qty(qty, price) == expected


@pytest.mark.parametrize("env,svr", [("real", "prod"), ("prod", "prod"), (" REAL ", "prod"),
                                     ("demo", "vps"), ("vps", "vps"), ("", "vps"), ("paper", "vps")])
def test_svr_for_env(env, svr):
    assert main._svr_for_env(env) == svr


@pytest.mark.parametrize("when,expected", [
    (datetime(2026, 9, 22, 9, 0, 0), True),
    (datetime(2026, 9, 22, 8, 59, 59), False),
    (datetime(2026, 9, 22, 15, 30, 0), True),
    (datetime(2026, 9, 22, 15, 30, 1), False),
    (datetime(2026, 9, 26, 10, 0, 0), False),  # 토요일
    (datetime(2026, 9, 27, 10, 0, 0), False),  # 일요일
])
def test_is_market_open_boundaries(monkeypatch, when, expected):
    calls = []
    monkeypatch.setattr(data_fetcher, "get_is_trading_day", lambda d, env: calls.append(d) or True)
    assert main.is_market_open(when) is expected
    if when.weekday() >= 5:
        assert calls == []  # 주말은 API 를 부르지 않는다


def test_trading_day_confirmed_open_is_cached_for_the_day(monkeypatch):
    calls = []
    monkeypatch.setattr(data_fetcher, "get_is_trading_day", lambda d, env: calls.append(d) or True)
    day = date(2026, 9, 22)
    assert main.is_trading_day(day) and main.is_trading_day(day)
    assert calls == ["20260922"] and main._trading_day_cache[day] == (True, None)


def test_is_market_open_defaults_to_now(monkeypatch):
    monkeypatch.setattr(main, "is_trading_day", lambda d: False)
    assert main.is_market_open() is False


# ---------------------------------------------------------------------------
# 일봉 캐시 · RSI 시그널
# ---------------------------------------------------------------------------

def test_daily_cache_ttl_expires(monkeypatch):
    now = {"t": 5000.0}
    calls = []
    monkeypatch.setattr(main.time, "monotonic", lambda: now["t"])
    monkeypatch.setattr(data_fetcher, "get_daily_prices",
                        lambda code, days, env_dv: calls.append(days) or falling_daily())
    main._get_cached_daily_prices("069500")
    now["t"] += main.DAILY_CACHE_TTL_SEC - 1
    main._get_cached_daily_prices("069500")
    assert calls == [main.DAILY_LOOKBACK_DAYS]
    now["t"] += 1
    main._get_cached_daily_prices("069500", days=50)
    assert calls == [main.DAILY_LOOKBACK_DAYS, 50]


def test_generate_signal_short_history(monkeypatch):
    monkeypatch.setattr(data_fetcher, "get_daily_prices", lambda code, days, env_dv: falling_daily(main.RSI_PERIOD))
    assert main.generate_signal("069500", "K", 29_000) is None


@pytest.mark.parametrize("rsi_values", [[], [np.nan]])
def test_generate_signal_rsi_empty_or_nan(monkeypatch, rsi_values):
    monkeypatch.setattr(data_fetcher, "get_daily_prices", lambda code, days, env_dv: falling_daily())
    monkeypatch.setattr(indicators, "calc_rsi", lambda df, period: pd.Series(rsi_values, dtype=float))
    assert main.generate_signal("069500", "K", 29_000) is None


@pytest.mark.parametrize("rsi,buy", [(30.0, True), (30.01, False), (0.0, True)])
def test_generate_signal_threshold_boundary(monkeypatch, rsi, buy):
    monkeypatch.setattr(main, "RSI_BUY_THRESHOLD", 30)
    monkeypatch.setattr(data_fetcher, "get_daily_prices", lambda code, days, env_dv: falling_daily())
    monkeypatch.setattr(indicators, "calc_rsi", lambda df, period: pd.Series([50.0, rsi]))
    sig = main.generate_signal("069500", "K", 29_000)
    assert (sig is not None) is buy
    row = next(s for s in BOT_STATE.snapshot()["stocks"] if s["code"] == "069500")
    assert row["rsi"] == round(rsi, 2)


# ---------------------------------------------------------------------------
# 스윙(RSI) 경로 한도
# ---------------------------------------------------------------------------

class SwingExec(DummyExecutor):
    def __init__(self, ok=True, positions=None):
        super().__init__(positions)
        self.ok = ok

    def execute_signal(self, signal):
        self.executed.append(signal)
        return pd.DataFrame([{"ODNO": "77"}]) if self.ok else pd.DataFrame()


@pytest.fixture
def swing(monkeypatch, mainlog):
    monkeypatch.setattr(main, "STRATEGY", "swing_rsi")
    monkeypatch.setattr(main, "MAX_ORDER_AMOUNT", 0)
    monkeypatch.setattr(data_fetcher, "get_daily_prices", lambda code, days, env_dv: falling_daily())
    monkeypatch.setattr(data_fetcher, "get_buyable_amount", lambda code, price, env: {"quantity": 10})
    monkeypatch.setattr(data_fetcher, "get_deposit", lambda env: {"total_eval": 10**9})
    now = {"t": 10_000.0}
    monkeypatch.setattr(main.time, "monotonic", lambda: now["t"])
    return now


def _swing_client(ex, reviewer=None):
    return main.SignalClient("069500", "KODEX 200", ex, main.KillSwitch(ex), reviewer)


def test_swing_min_order_interval(swing, monkeypatch):
    ex = SwingExec()
    c = _swing_client(ex)
    c.on_tick(29_000)
    swing["t"] += main.MIN_ORDER_INTERVAL_SEC - 1
    c.on_tick(29_000)
    assert len(ex.executed) == 1
    swing["t"] += 1
    c.on_tick(29_000)
    assert len(ex.executed) == 2


def test_swing_zero_daily_limit_blocks(swing, monkeypatch):
    monkeypatch.setattr(main, "MAX_BUYS_PER_STOCK_PER_DAY", 0)
    ex = SwingExec()
    c = _swing_client(ex)
    c.on_tick(29_000)
    assert ex.executed == [] and c._last_order_ts == swing["t"]


def test_swing_position_limit_when_total_eval_unknown(swing, monkeypatch, caplog):
    monkeypatch.setattr(data_fetcher, "get_deposit", lambda env: {"total_eval": 0})
    ex = SwingExec()
    with caplog.at_level(logging.WARNING, logger="main"):
        _swing_client(ex).on_tick(29_000)
    assert ex.executed == [] and "총평가금액 조회 실패" in caplog.text


def test_swing_review_cooldown_then_retry(swing, monkeypatch):
    monkeypatch.setattr(main, "REVIEW_COOLDOWN_SEC", 100)
    monkeypatch.setattr(main, "MIN_ORDER_INTERVAL_SEC", 0)
    monkeypatch.setattr(main._market_extras, "get", lambda code, env: ([], pd.DataFrame()))
    rv = StubReviewer(approve=False)
    c = _swing_client(SwingExec(), rv)
    c.on_tick(29_000)
    swing["t"] += 99
    c.on_tick(29_000)
    assert rv.calls == 1
    swing["t"] += 1
    c.on_tick(29_000)
    assert rv.calls == 2


def test_swing_order_cap_exceeded_skips(swing, monkeypatch):
    monkeypatch.setattr(main, "MAX_ORDER_AMOUNT", 28_999)
    ex = SwingExec()
    c = _swing_client(ex)
    c.on_tick(29_000)
    assert ex.executed == [] and c._last_order_ts == swing["t"]


def test_swing_order_failure_counts(swing, mainlog):
    ex = SwingExec(ok=False)
    c = _swing_client(ex)
    c.on_tick(29_000)
    assert len(ex.executed) == 1 and c._buy_count == 1  # 실패 주문도 횟수에 포함
    assert not any(m.startswith("매수 주문 접수") for m in mainlog)
    row = next(s for s in BOT_STATE.snapshot()["stocks"] if s["code"] == "069500")
    assert row["last_order"]["ok"] is False and row["last_order"]["order_no"] == ""
    assert BOT_STATE.snapshot()["events"][0]["message"].startswith("매수 실패 KODEX 200 1주")


def test_swing_order_success_logs_order_number(swing, mainlog):
    _swing_client(SwingExec()).on_tick(29_000)
    assert any(m.startswith("매수 주문 접수: KODEX 200(069500) 1주") and "주문번호 77" in m for m in mainlog)


def test_swing_signal_exception_and_none(swing, monkeypatch):
    def boom(*a):
        raise RuntimeError("indicator bug")

    ex = SwingExec()
    monkeypatch.setattr(main, "generate_signal", boom)
    c = _swing_client(ex)
    c.on_tick(29_000)  # 예외는 삼키고 다음 틱에서 계속
    monkeypatch.setattr(main, "generate_signal", lambda *a: None)
    c.on_tick(29_000)
    assert ex.executed == []


def test_on_tick_stops_after_kill_switch(swing):
    ex = SwingExec()
    c = _swing_client(ex)
    c.kill_switch.triggered = True
    c.on_tick(29_000)
    assert ex.executed == []
    assert BOT_STATE.snapshot()["stocks"][0]["price"] == 29_000  # 상태는 기록


def test_review_rejects_without_daily_data_or_on_reviewer_error(swing, monkeypatch):
    monkeypatch.setattr(main._market_extras, "get", lambda code, env: ([], pd.DataFrame()))
    sig = main.generate_signal("069500", "K", 29_000)
    main._daily_cache.clear()

    class Boom:
        name = "boom"

        def review(self, ctx):
            raise RuntimeError("model down")

    c = _swing_client(SwingExec(), Boom())
    assert c._review(sig, 29_000, None) is None  # 검토기 예외 → 거절(fail-closed)
    main._daily_cache.clear()
    monkeypatch.setattr(data_fetcher, "get_daily_prices", lambda code, days, env_dv: pd.DataFrame())
    assert c._review(sig, 29_000, None) is None  # 일봉 없음 → 거절
    assert _swing_client(SwingExec())._review(sig, 29_000, None) is sig  # 검토기 없음 → 통과


# ---------------------------------------------------------------------------
# send_json
# ---------------------------------------------------------------------------

def test_send_json_ignores_other_payloads(monkeypatch, mainlog):
    monkeypatch.setattr(main, "STRATEGY", "swing_rsi")
    ex = SwingExec()
    c = _swing_client(ex)
    ticks = []
    c.on_tick = lambda *a: ticks.append(a)
    asyncio.run(c.send_json({"type": "trade", "data": {"current_price": 1}}))
    asyncio.run(c.send_json({"type": "orderbook", "data": {"current_price": 0}}))
    asyncio.run(c.send_json({"type": "orderbook"}))
    assert ticks == [] and c._inflight is None


def test_send_json_cancel_propagates_but_tick_keeps_running(monkeypatch, mainlog):
    monkeypatch.setattr(main, "STRATEGY", "swing_rsi")
    import threading
    release = threading.Event()
    done = []
    c = _swing_client(SwingExec())

    def slow_tick(price, ob):
        release.wait(2)
        done.append(price)

    c.on_tick = slow_tick

    async def run():
        task = asyncio.create_task(c.send_json({"type": "orderbook", "data": {"current_price": 123}}))
        await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not c._inflight.done()  # 워커 스레드 처리는 계속
        release.set()
        await c._inflight

    asyncio.run(run())
    assert done == [123]


# ---------------------------------------------------------------------------
# 초단타 확인 경로
# ---------------------------------------------------------------------------

def _scalp_client(ex, reviewer=None):
    return main.SignalClient("069500", "KODEX 200", ex, main.KillSwitch(ex), reviewer)


def test_regime_review_is_cached_and_off_reviewer_skips(clock):  # noqa: F811
    from tests.test_scalper import Reviewer
    rv = Reviewer(approve=True)
    c = _scalp_client(Exec(PM()), rv)
    ob = {"total_bid_volume": 1, "total_ask_volume": 1}
    assert c._regime_ok(100_000, ob) and c._regime_ok(100_000, ob)
    assert rv.calls == 1
    clock["t"] += main.SCALP_REGIME_TTL_SEC
    assert c._regime_ok(100_000, ob) and rv.calls == 2

    class Off:
        name = "off"

        def review(self, ctx):
            raise AssertionError("off 검토기는 부르지 않는다")

    assert _scalp_client(Exec(PM()), Off())._regime_ok(100_000, ob) is True


def test_scalp_position_limit_blocks_buy(clock, monkeypatch):  # noqa: F811
    monkeypatch.setattr(main, "MAX_POSITION_PCT", 0.5)  # 9주 × 10만원 / 1억 = 0.9%
    ex = Exec(PM())
    c = _scalp_client(ex)
    run_ticks(c, clock, FLAT + [100_100])
    assert ex.calls == [] and c.scalper.last_block == "종목 비중 한도"


def test_scalp_buy_held_back_when_pre_balance_unknown(clock):  # noqa: F811
    ex = Exec(PM(fresh=None))
    c = _scalp_client(ex)
    run_ticks(c, clock, FLAT + [100_100])
    assert ex.calls == [] and c.scalper.last_block == "잔고 조회 실패 - 매수 보류"
    assert c.scalper.pending is None


def test_reconcile_resets_low_count_when_balance_matches(clock):  # noqa: F811
    pm = PM(fresh=0)
    ex = Exec(pm)
    c = _scalp_client(ex)
    run_ticks(c, clock, FLAT + [100_100])
    assert c.scalper.position.qty == 9
    pm.fresh = 5
    clock["t"] += main.SCALP_RECONCILE_SEC
    run_ticks(c, clock, [100_110])
    assert c._reconcile_low == 1 and c.scalper.position.qty == 9  # 한 번은 보류
    pm.fresh = 9
    clock["t"] += main.SCALP_RECONCILE_SEC
    run_ticks(c, clock, [100_110])
    assert c._reconcile_low == 0 and c.scalper.position.qty == 9


class RejectExec(Exec):
    """매수를 KIS 오류 코드와 함께 거부하는 실행기 (매도는 성공)"""

    def __init__(self, pm, code):
        super().__init__(pm)
        self.code = code

    def execute_signal(self, signal, verify_holding=True):
        self.calls.append(signal.action)
        if signal.action == Action.BUY:
            df = pd.DataFrame()
            df.attrs.update(error_code=self.code, error_msg="적정성 원칙에 따라 청산주문만 가능")
            return df
        return pd.DataFrame([{"ODNO": "1"}])


def test_suitability_reject_disables_buys_for_session(clock, monkeypatch):  # noqa: F811
    """APBK1622(투자자정보 적정성) 거부는 재시도해도 같으므로 세션 동안 매수를 멈추고 한 번만 알린다"""
    monkeypatch.setattr(main, "ORDER_VERIFY_DELAY_SEC", 30)  # 잔고 확인 경로로 가면 테스트가 멈춘다
    ex = RejectExec(PM(fresh=0), "APBK1622")
    c = _scalp_client(ex)
    flagged = []
    monkeypatch.setattr(BOT_STATE, "_notifier", lambda ev, flag: flag and flagged.append(ev["message"]))
    run_ticks(c, clock, FLAT + [100_100])
    assert ex.calls == [Action.BUY]
    assert c._buy_disabled and "APBK1622" in c._buy_disabled and "투자자정보" in c._buy_disabled
    assert c.scalper.pending is None and c.scalper.position is None
    stops = [e for e in BOT_STATE.snapshot()["events"] if "매수 중지" in e["message"]]
    assert len(stops) == 1 and stops[0]["code"] == "069500" and stops[0]["ok"] is False
    assert flagged == [stops[0]["message"]]  # 사람이 투자자정보를 다시 등록해야 하므로 외부 알림
    # 대기가 끝나 엔진이 다시 매수를 결정해도 주문 없이 막힌다
    clock["t"] += 3700
    run_ticks(c, clock, FLAT + [100_200, 100_300])
    assert ex.calls == [Action.BUY] and c.scalper.last_block == c._buy_disabled
    assert len([e for e in BOT_STATE.snapshot()["events"] if "매수 중지" in e["message"]]) == 1


def test_other_buy_reject_keeps_normal_retry(clock):  # noqa: F811
    """목록에 없는 거부(예: 잔고 부족)는 기존대로 잔고 확인 후 짧게 대기하고 매수를 멈추지 않는다"""
    ex = RejectExec(PM(fresh=0), "APBK0952")
    c = _scalp_client(ex)
    run_ticks(c, clock, FLAT + [100_100])
    assert c._buy_disabled is None and c.scalper.last_block == "매수 주문 실패 후 대기"


def test_exception_after_pending_released_is_contained(clock, monkeypatch):  # noqa: F811
    """매도 실패 처리 도중(엔진 대기는 이미 풀림) 예외가 나도 틱 처리가 이어진다"""
    orig = BOT_STATE.add_event

    def add_event(kind, message, **kw):
        if message.startswith("초단타 매도 실패"):
            raise RuntimeError("state sink down")
        return orig(kind, message, **kw)

    monkeypatch.setattr(BOT_STATE, "add_event", add_event)
    ex = Exec(PM(fresh=[0, 9]), fail_sell=1, rejected=True)  # 매수 전 0주 → 매수 뒤 9주 그대로 (확정 거부)
    c = _scalp_client(ex)
    run_ticks(c, clock, FLAT + [100_100, 100_450])
    assert ex.calls == [Action.BUY, Action.SELL]
    assert c.scalper.pending is None and c.scalper.position is not None


# ---------------------------------------------------------------------------
# 세션 헬퍼
# ---------------------------------------------------------------------------

def test_sleep_or_stop_timeout_and_wakeup():
    async def run():
        ev = asyncio.Event()
        timed_out = await main._sleep_or_stop(ev, 0.01)
        asyncio.get_running_loop().call_later(0.01, ev.set)
        woke = await main._sleep_or_stop(ev, 5)
        return timed_out, woke

    assert asyncio.run(run()) == (False, True)


def test_wait_until_market_open_polls_until_open(monkeypatch):
    states = iter([False, False, True])
    sleeps = []

    async def no_sleep(ev, sec):
        sleeps.append(sec)
        return False

    monkeypatch.setattr(main, "is_market_open", lambda now=None: next(states))
    monkeypatch.setattr(main, "_sleep_or_stop", no_sleep)
    assert asyncio.run(main.wait_until_market_open()) is True
    assert sleeps == [30, 30]


@pytest.mark.parametrize("now, expected", [
    (datetime(2026, 10, 12, 9, 0, 0), 60.0),
    (datetime(2026, 10, 12, 9, 0, 9), 51.0),
    (datetime(2026, 10, 12, 9, 0, 59, 500_000), 0.5),
    (datetime(2026, 10, 12, 9, 1, 0), 0.0),
    (datetime(2026, 10, 12, 10, 27, 0), 0.0),  # 장중에 켜면 기다리지 않는다
    (datetime(2026, 10, 12, 8, 59, 59), 0.0),  # 장 전 대기는 wait_until_market_open 의 장 시작 대기 몫
])
def test_open_settle_wait(monkeypatch, now, expected):
    monkeypatch.setattr(main, "OPEN_SETTLE_SEC", 60)
    assert main._open_settle_wait(now) == expected


class _OpeningClock(datetime):
    """main.datetime 대신 쓰는 시계: 2026-10-12 모의 세션이 열린 09:00:09 에 멈춰 있다."""

    @classmethod
    def now(cls, tz=None):
        return cls(2026, 10, 12, 9, 0, 9)


def test_wait_until_market_open_waits_for_opening_prices(monkeypatch):
    """장 시작 직후에는 시세가 안정될 때까지 기다린 뒤 세션을 연다.

    2026-10-12 모의: 09:00:09 에 세션을 열어 069500 현재가가 전일 값(105,650, 매수1 104,350)인 채로 시가를 잡았고,
    1단계 일간 국면이 '시가 대비 -1.26%' 로 켜져 종일 진입이 막혔다.
    """
    sleeps = []

    async def no_sleep(ev, sec):
        sleeps.append(sec)
        return False

    monkeypatch.setattr(main, "OPEN_SETTLE_SEC", 60)
    monkeypatch.setattr(main, "datetime", _OpeningClock)
    monkeypatch.setattr(main, "is_market_open", lambda now=None: True)
    monkeypatch.setattr(main, "_sleep_or_stop", no_sleep)
    assert asyncio.run(main.wait_until_market_open()) is True
    assert sleeps == [51.0]


def test_wait_until_market_open_stop_during_opening_settle(monkeypatch):
    async def stopped(ev, sec):
        return True

    monkeypatch.setattr(main, "OPEN_SETTLE_SEC", 60)
    monkeypatch.setattr(main, "datetime", _OpeningClock)
    monkeypatch.setattr(main, "is_market_open", lambda now=None: True)
    monkeypatch.setattr(main, "_sleep_or_stop", stopped)
    assert asyncio.run(main.wait_until_market_open()) is False


def test_wait_inflight_logs_errors_and_unfinished(monkeypatch, caplog):
    monkeypatch.setattr(main, "INFLIGHT_WAIT_SEC", 0.05)

    async def run():
        loop = asyncio.get_running_loop()
        failed, hanging = loop.create_future(), loop.create_future()
        loop.call_later(0.005, failed.set_exception, RuntimeError("tick failed"))  # 대기 중에 실패
        finished = loop.create_future()
        finished.set_result(None)

        class C:
            def __init__(self, f):
                self._inflight = f

        await main._wait_inflight([C(failed), C(hanging), C(finished), C(None)])
        hanging.cancel()

    with caplog.at_level(logging.WARNING, logger="main"):
        asyncio.run(run())
    assert "세션 종료 중 틱 처리 예외" in caplog.text and "안에 끝나지 않았습니다" in caplog.text


def test_wait_inflight_no_pending_returns_immediately():
    class C:
        _inflight = None

    asyncio.run(main._wait_inflight([C()]))


def test_daily_report_quiet_day_just_saves(mainlog):
    main.write_daily_report()
    assert any(m.startswith("일일 로그 보고서 저장") for m in mainlog)


def test_daily_report_failure_is_logged(monkeypatch, mainlog, caplog):
    def boom(days, shadow=False):
        raise OSError("disk full")

    monkeypatch.setattr(main, "analyze", boom)
    with caplog.at_level(logging.ERROR, logger="main"):
        main.write_daily_report()
    assert "일일 로그 보고서 생성 실패" in caplog.text


def test_daily_report_logs_path_and_counts(monkeypatch, mainlog, tmp_path):
    monkeypatch.setattr(main, "analyze", lambda days, shadow=False, end=None: {
        "levels": {"WARNING": 2}, "events": {"kill_switch": 1}, "suggestions": ["a", "b", "c", "d"],
        "period": {"start": "2026-09-29", "end": "2026-09-29", "days": 1}})
    monkeypatch.setattr(main, "write_report", lambda days, result, session_end, end=None: tmp_path / "report-x.md")
    main.write_daily_report()
    assert any("report-x.md" in m and "(오류 0, 경고 2)" in m for m in mainlog)


class _Ex:
    env_dv = "demo"


def test_warm_up_skips_without_engine_or_when_not_needed(monkeypatch):
    monkeypatch.setattr(data_fetcher, "get_intraday_minutes", lambda c, e, **kw: pytest.fail("조회하지 않아야 함"))
    monkeypatch.setattr(main, "STRATEGY", "swing_rsi")
    main.warm_up_scalper(main.SignalClient("069500", "K", _Ex(), None))  # 엔진 없음
    monkeypatch.setattr(main, "STRATEGY", "scalp")
    monkeypatch.setattr(main, "SCALP_PARAMS", ScalpParams(trend_sec=0, slow_sec=60))
    monkeypatch.setattr(main, "SHADOW_ENABLED", False)
    main.warm_up_scalper(main.SignalClient("069500", "K", _Ex(), None))  # 추세 필터 끔 + 짧은 EMA + 섀도 끔


def test_warm_up_runs_for_shadow_even_if_live_params_do_not_need_it(monkeypatch):
    """운영 설정은 워밍업이 필요 없어도 섀도 엔진(추세 필터가 있는 프리셋)을 위해 분봉을 받아 같이 채운다"""
    now = datetime.now().replace(second=0, microsecond=0)
    bars = [(now.replace(minute=m), 14_000.0 + m) for m in range(0, 5)] if now.minute >= 5 else []
    calls = []
    monkeypatch.setattr(data_fetcher, "get_intraday_minutes", lambda c, e, **kw: calls.append(c) or bars)
    monkeypatch.setattr(main, "STRATEGY", "scalp")
    monkeypatch.setattr(main, "SCALP_PARAMS", ScalpParams(trend_sec=0, slow_sec=60))
    monkeypatch.setattr(main, "SHADOW_ENABLED", True)
    c = main.SignalClient("069500", "K", _Ex(), None)
    main.warm_up_scalper(c)
    assert calls == ["069500"]
    seeded = {k: e._first_ts is not None for k, e in c.shadow.engines.items()}
    assert set(seeded.values()) == {bool(bars)}  # 모든 가상 엔진이 같은 점으로 채워짐


@pytest.mark.parametrize("day_open,shadow", [(14_100.0, True), (14_100.0, False), (None, False)])
def test_warm_up_regime_sets_day_open_and_fetches_an_hour(monkeypatch, day_open, shadow):
    """스테이지 1 이 켜져 있으면 추세 필터·섀도가 꺼져 있어도 시가와 60분 분봉을 받아 채운다 (같은 일봉 응답의 전일 종가도
    함께 넣는다). 시장 기준 종목이 아닌 종목이라 시장 스탠스 때문에 묻지는 않는다 (기준 종목은 test_main_stance)."""
    got_pages, opens = [], []
    monkeypatch.setattr(data_fetcher, "get_intraday_minutes", lambda c, e, pages=1: got_pages.append(pages) or [])
    monkeypatch.setattr(data_fetcher, "get_day_anchor", lambda c, e: opens.append(c) or (day_open, 13_900.0))
    monkeypatch.setattr(main, "STRATEGY", "scalp")
    monkeypatch.setattr(main, "SCALP_PARAMS", ScalpParams(trend_sec=0, slow_sec=60, regime_day_pct=1, regime_hour_pct=0.5))
    monkeypatch.setattr(main, "SHADOW_ENABLED", shadow)
    c = main.SignalClient("229200", "K", _Ex(), None)
    main.warm_up_scalper(c)
    assert got_pages == [2] and opens == ["229200"]
    assert c.scalper._day_open == day_open and c.scalper.prev_close == 13_900.0
    if shadow:
        assert {e._day_open for e in c.shadow.engines.values()} == {day_open}
    monkeypatch.setattr(main, "SCALP_PARAMS", ScalpParams(trend_sec=0, slow_sec=60, regime_hour_pct=0.5))
    main.warm_up_scalper(main.SignalClient("229200", "K", _Ex(), None))  # 일간 기준 끔(섀도 변형도): 시가 조회 안 함
    assert got_pages == [2, 2] and opens == ["229200"]
    monkeypatch.setattr(main, "SCALP_PARAMS", ScalpParams(trend_sec=0, slow_sec=60))
    c = main.SignalClient("229200", "K", _Ex(), None)
    main.warm_up_scalper(c)  # 국면 끔: 섀도 '국면 켬' 변형이 있을 때만 시가 조회
    assert got_pages == [2, 2] + ([2] if shadow else []) and opens == ["229200"] * (2 if shadow else 1)
    if shadow:
        assert c.shadow.engines["current_regime"]._day_open == day_open


def test_market_regime_from_reference_client_reaches_engines(clock, monkeypatch):  # noqa: F811
    """시장 기준 종목 엔진의 하락 국면이 다른 종목의 실제·가상 엔진 진입을 막는다 (기준 종목 자신은 자기 국면만)"""
    monkeypatch.setattr(main, "SHADOW_ENABLED", True)
    ex = Exec(PM())
    ref = main.SignalClient("069500", "KODEX 200", ex, main.KillSwitch(ex), None)
    other = main.SignalClient("229200", "KODEX 코스닥150", ex, main.KillSwitch(ex), None)
    monkeypatch.setattr(main, "_active_clients", {"069500": ref, "229200": other})
    monkeypatch.setattr(main, "REGIME_REF", "069500")
    ref.scalper.regime = "일간 하락 (시가 대비 -1.20%)"
    ref.shadow.engines["current"].regime = "일간 하락 (시가 대비 -1.30%)"  # 가상 엔진은 기준 종목의 같은 변형 값
    assert ref._market_regime() is None and other._market_regime() == ref.scalper.regime
    assert other._shadow_market_regimes()["current"] == "일간 하락 (시가 대비 -1.30%)" and ref._shadow_market_regimes() == {}
    run_ticks(other, clock, FLAT + [100_100])
    assert ex.calls == [] and other.scalper.last_block == "하락 국면 - 시장 일간 하락 (시가 대비 -1.20%)"
    assert other.shadow.engines["current"].market_regime == "일간 하락 (시가 대비 -1.30%)"
    assert {k for k, e in other.shadow.engines.items() if e.market_regime} == {"current"}  # 변형마다 따로
    row = next(s for s in BOT_STATE.snapshot()["stocks"] if s["code"] == "229200")
    assert row["regime"] == "시장 일간 하락 (시가 대비 -1.20%)"
    monkeypatch.setattr(main, "REGIME_REF", "")  # 시장 기준 없음
    assert other._market_regime() is None
    monkeypatch.setattr(main, "REGIME_REF", "069500")
    ref.scalper = None  # 기준 종목이 초단타가 아니면 무시
    assert other._market_regime() is None


def test_scalp_state_marks_holding_in_down_regime(clock):  # noqa: F811
    c = _scalp_client(Exec(PM(fresh=0)))
    run_ticks(c, clock, FLAT + [100_100])
    c.scalper.market_regime = "시간 하락 (60분 -0.60%)"
    c._scalp_state(100_100)
    row = next(s for s in BOT_STATE.snapshot()["stocks"] if s["code"] == "069500")
    assert row["waiting"] == "보유 중 · 하락 국면" and row["regime"].startswith("시장 시간 하락")


@pytest.mark.parametrize("bars", [[], [(datetime.now(), 14_000.0)]])
def test_warm_up_with_empty_or_single_bar(monkeypatch, caplog, bars):
    monkeypatch.setattr(data_fetcher, "get_intraday_minutes", lambda c, e, **kw: bars)
    monkeypatch.setattr(main, "STRATEGY", "scalp")
    monkeypatch.setattr(main, "SCALP_PARAMS", ScalpParams())
    c = main.SignalClient("069500", "K", _Ex(), None)
    with caplog.at_level(logging.INFO, logger="main"):
        main.warm_up_scalper(c)
    if bars:
        assert "분봉 1개(0분)" in caplog.text and c.scalper._last_ts is not None
    else:
        assert "워밍업 생략" in caplog.text and c.scalper._last_ts is None


# ---------------------------------------------------------------------------
# run_bot / main
# ---------------------------------------------------------------------------

def test_run_bot_rejects_bad_env(monkeypatch):
    monkeypatch.setattr(main, "ENV_DV", "staging")
    with pytest.raises(SystemExit, match="KIS_ENV"):
        asyncio.run(main.run_bot(asyncio.Event()))
    assert BOT_STATE.status == "error"


def test_run_bot_auth_failure(monkeypatch):
    monkeypatch.setattr(main, "ENV_DV", "demo")
    svrs = []
    monkeypatch.setattr(main.ka, "auth", lambda svr: svrs.append(svr) or False)
    with pytest.raises(SystemExit, match="인증"):
        asyncio.run(main.run_bot(asyncio.Event()))
    assert svrs == ["vps"] and BOT_STATE.snapshot()["status_msg"] == "KIS 인증 실패"


# 2026-10-20: 시작 때 토큰 발급이 네트워크 문제로 실패하면 다시 시도하고, 문구는 원인에 맞게
NET_FAIL = {"kind": "network", "transient": True, "detail": "ConnectionError (dns)"}


def _auth_seq(monkeypatch, results, fail):
    """ka.auth 가 results 를 차례로 돌려주고 auth_failure 는 fail, 대기는 즉시(정지 없음)로 바꾼다."""
    calls, waits = [], []
    monkeypatch.setattr(main.ka, "auth", lambda svr: calls.append(svr) or results.pop(0))
    monkeypatch.setattr(main.ka, "auth_failure", lambda: fail)

    async def no_wait(stop_event, seconds):
        waits.append(seconds)
        return False

    monkeypatch.setattr(main, "_sleep_or_stop", no_wait)
    return calls, waits


def test_auth_with_retry_recovers_after_network_failure(monkeypatch):
    calls, waits = _auth_seq(monkeypatch, [False, False, True], NET_FAIL)
    assert asyncio.run(main._auth_with_retry("prod", asyncio.Event())) is True
    assert calls == ["prod"] * 3 and waits == [main.AUTH_START_RETRY_SEC] * 2
    msgs = [e["message"] for e in BOT_STATE.snapshot()["events"]]
    assert sum("다시 시도 1/" in m for m in msgs) == 1 and "다시 시도 2/" not in " ".join(msgs)  # 이벤트는 첫 실패만
    assert any("KIS 인증 성공 (3번째 시도)" in m for m in msgs)


def test_auth_with_retry_gives_up_with_network_message(monkeypatch):
    monkeypatch.setattr(main, "AUTH_START_RETRIES", 2)
    calls, waits = _auth_seq(monkeypatch, [False] * 3, NET_FAIL)
    with pytest.raises(SystemExit, match="연결하지 못했습니다\\(ConnectionError \\(dns\\)\\) - 3번 시도해도 실패.*인터넷"):
        asyncio.run(main._auth_with_retry("prod", asyncio.Event()))
    assert len(calls) == 3 and len(waits) == 2 and BOT_STATE.snapshot()["status_msg"] == "KIS 인증 실패"


def test_auth_with_retry_stops_at_once_on_credential_rejection(monkeypatch):
    calls, waits = _auth_seq(monkeypatch, [False], {"kind": "http", "transient": False, "detail": "HTTP 403"})
    with pytest.raises(SystemExit, match="HTTP 403.*앱키/시크릿"):
        asyncio.run(main._auth_with_retry("prod", asyncio.Event()))
    assert len(calls) == 1 and waits == []


def test_run_bot_stopped_while_waiting_for_auth(monkeypatch):
    monkeypatch.setattr(main, "ENV_DV", "demo")
    monkeypatch.setattr(main.ka, "auth", lambda svr: False)
    monkeypatch.setattr(main.ka, "auth_failure", lambda: NET_FAIL)

    async def stopped(stop_event, seconds):
        return True

    monkeypatch.setattr(main, "_sleep_or_stop", stopped)
    monkeypatch.setattr(main, "run_session", lambda *a, **k: pytest.fail("세션을 열면 안 됨"))
    assert asyncio.run(main.run_bot(asyncio.Event(), daily=True)) == "stopped"
    assert BOT_STATE.status == "stopped"


@pytest.mark.parametrize("fail,tries,needle", [
    (NET_FAIL, 1, "KIS 서버에 연결하지 못했습니다(ConnectionError (dns)). PC 인터넷"),
    ({"kind": "http", "transient": True, "detail": "HTTP 403 EGW00133"}, 11, "잠시 거부했습니다(HTTP 403 EGW00133) - 11번"),
    ({"kind": "http", "transient": False, "detail": "HTTP 401"}, 1, "KIS 인증 실패 (HTTP 401) - config/kis_devlp.yaml 의 앱키/시크릿"),
    ({"kind": "error", "transient": False, "detail": "KeyError: 'my_acct'"}, 1, "실패 (KeyError: 'my_acct') - config"),
    (None, 1, "KIS 인증 실패 - config/kis_devlp.yaml 의 앱키/시크릿·계좌 설정"),
])
def test_auth_fail_message(fail, tries, needle):
    assert needle in main._auth_fail_message(fail, tries)


@pytest.fixture
def bot(monkeypatch, mainlog):
    monkeypatch.setattr(main, "ENV_DV", "demo")
    monkeypatch.setattr(main.ka, "auth", lambda svr: True)
    sleeps: List[float] = []

    async def fast(ev, sec):
        sleeps.append(sec)
        return ev.is_set()

    monkeypatch.setattr(main, "_sleep_or_stop", fast)
    return sleeps


def test_run_bot_propagates_cancel(bot, monkeypatch):
    async def cancelled(stop):
        raise asyncio.CancelledError

    monkeypatch.setattr(main, "run_session", cancelled)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(main.run_bot(asyncio.Event(), daily=True))


def test_run_bot_stop_during_retry_wait(bot, monkeypatch, mainlog):
    async def broken(stop):
        stop.set()
        raise OSError("disk")

    monkeypatch.setattr(main, "run_session", broken)
    assert asyncio.run(main.run_bot(asyncio.Event(), daily=True)) == "stopped"
    assert bot == [main.SESSION_RETRY_SEC[0]] and BOT_STATE.status == "stopped"
    assert any(e["message"] == "세션 오류 OSError: disk - 5분 뒤 재시도" for e in BOT_STATE.snapshot()["events"])


def test_run_bot_retry_backoff_grows_and_caps(bot, monkeypatch):
    n = {"i": 0}

    async def flaky(stop):
        n["i"] += 1
        if n["i"] <= 4:
            raise RuntimeError("boom")
        return "stopped"

    monkeypatch.setattr(main, "run_session", flaky)
    assert asyncio.run(main.run_bot(asyncio.Event(), daily=True)) == "stopped"
    assert bot == [300, 600, 1800, 1800]


def test_run_bot_kill_switch_stops_service(bot, monkeypatch):
    async def ks(stop):
        return "kill_switch"

    monkeypatch.setattr(main, "run_session", ks)
    assert asyncio.run(main.run_bot(asyncio.Event(), daily=True)) == "kill_switch"
    assert BOT_STATE.status == "kill_switch"


def test_run_bot_non_daily_returns_after_market_close(bot, monkeypatch):
    async def closed(stop):
        return "market_closed"

    monkeypatch.setattr(main, "run_session", closed)
    assert asyncio.run(main.run_bot(asyncio.Event(), daily=False)) == "market_closed"
    assert BOT_STATE.status == "stopped" and bot == []


def test_run_bot_daily_runs_next_session_after_midnight(bot, monkeypatch):
    days = iter([date(2026, 9, 29), date(2026, 9, 29), date(2026, 9, 30)])

    class FakeDate(date):
        @classmethod
        def today(cls):
            return next(days)

    reasons = iter(["market_closed", "stopped"])

    async def session(stop):
        return next(reasons)

    monkeypatch.setattr(main, "date", FakeDate)
    monkeypatch.setattr(main, "run_session", session)
    assert asyncio.run(main.run_bot(asyncio.Event(), daily=True)) == "stopped"
    assert bot == [60]  # 자정 전 한 번 대기 후 다음 세션


def test_run_bot_daily_stop_while_waiting_for_next_day(bot, monkeypatch):
    stop_holder = {}

    async def closed(stop):
        stop_holder["ev"] = stop
        return "market_closed"

    async def stop_on_wait(ev, sec):
        bot.append(sec)
        ev.set()
        return True

    monkeypatch.setattr(main, "run_session", closed)
    monkeypatch.setattr(main, "_sleep_or_stop", stop_on_wait)
    assert asyncio.run(main.run_bot(asyncio.Event(), daily=True)) == "stopped"
    assert bot == [60] and BOT_STATE.status == "stopped"


def test_cli_main_installs_file_logging_and_runs_one_session(monkeypatch):
    calls = []
    monkeypatch.setattr(main, "setup_file_logging", lambda: calls.append("logging"))
    monkeypatch.setattr(main, "apply_saved_settings", lambda: calls.append("settings"))

    async def fake_run_bot(stop, *, daily=False):
        calls.append(("run_bot", daily))
        return "stopped"

    monkeypatch.setattr(main, "run_bot", fake_run_bot)
    asyncio.run(main.main())
    assert calls == ["logging", "settings", ("run_bot", False)]


def test_cli_applies_saved_settings_or_profile_defaults(monkeypatch, mainlog):
    """CLI 도 저장된 계좌 설정을 쓰고, 파일이 깨졌으면 계좌 기본값 (대시보드와 같은 규칙)"""
    from strategy_builder.runtime import BotSettings, SettingsError

    saved = BotSettings.from_dict({"watchlist": {"229200": "KODEX 코스닥150"}, "daily_loss_limit": 3000})
    monkeypatch.setattr(BotSettings, "load", classmethod(lambda cls, path=None: saved))
    main.apply_saved_settings()
    assert main.WATCHLIST == {"229200": "KODEX 코스닥150"} and main.DAILY_LOSS_LIMIT == 3000

    def broken(cls, path=None):
        raise SettingsError("깨짐")

    monkeypatch.setattr(BotSettings, "load", classmethod(broken))
    monkeypatch.setenv("KIS_ENV", "real")
    main.apply_saved_settings()
    assert main.MAX_ORDER_AMOUNT == BotSettings.defaults_for("real").max_order_amount > 0
    assert any("설정 파일을 읽지 못해 계좌 기본값을 씁니다: 깨짐" in m for m in mainlog)


def test_active_kill_switch_accessor(monkeypatch):
    ks = main.KillSwitch(DummyExecutor())
    monkeypatch.setattr(main, "_active_kill_switch", ks)
    assert main.get_active_kill_switch() is ks


def test_record_tick_write_failure_is_logged(monkeypatch, caplog):
    class Broken:
        def write_line(self, line):
            raise OSError("disk full")

    monkeypatch.setattr(main, "_tick_writer", Broken())
    with caplog.at_level(logging.ERROR, logger="main"):
        main.record_tick("069500", 100, None)  # 호가 없음도 허용
    assert "틱 기록 실패" in caplog.text


def test_rising_market_gives_no_swing_signal(monkeypatch):
    monkeypatch.setattr(data_fetcher, "get_daily_prices", lambda code, days, env_dv: rising_daily())
    assert main.generate_signal("069500", "K", 60_000) is None


def test_warm_up_pages_cover_longest_ema_and_chase_limit_needs_warm_up(monkeypatch):
    assert main._warm_up_pages([ScalpParams(trend_sec=900, slow_sec=60)]) == 1
    assert main._warm_up_pages([ScalpParams(trend_sec=0, slow_sec=3600)]) == 2
    assert main._warm_up_pages([ScalpParams(trend_sec=900), ScalpParams(trend_sec=7200)]) == main.WARM_UP_MAX_PAGES
    got = []
    monkeypatch.setattr(data_fetcher, "get_intraday_minutes", lambda c, e, pages=1: got.append(pages) or [])
    monkeypatch.setattr(main, "STRATEGY", "scalp")
    monkeypatch.setattr(main, "SHADOW_ENABLED", False)
    monkeypatch.setattr(main, "SCALP_PARAMS", ScalpParams(trend_sec=0, slow_sec=60, max_chase_pct=0.1))
    main.warm_up_scalper(main.SignalClient("069500", "K", _Ex(), None))  # 추격 한도는 추세 EMA 를 쓴다
    monkeypatch.setattr(main, "SCALP_PARAMS", ScalpParams(trend_sec=0, slow_sec=3600))
    main.warm_up_scalper(main.SignalClient("069500", "K", _Ex(), None))
    assert got == [1, 2]
