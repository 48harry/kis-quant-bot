"""
주문·포지션 정합성 (2026-10-18 점검 1단계)

- 결과가 불확실한 주문(응답 타임아웃·연결 끊김)은 확정될 때까지 그 종목을 '주문 중'으로 묶는다: 다시 사거나 다시
  팔지 않고, 잔고·미체결 주문으로 체결 여부를 확인한 뒤 엔진에 알린다. 2분 넘게 모르면 한 번 경고한다.
- 매도 직전에는 잔고를 조회하지 않는다(마지막으로 확인한 수량이 기준) - 손절이 잔고 조회 줄에 서지 않게.
- 잔고 대조로 포지션이 사라지면 그 손익도 기록한다 (하루 손실 한도 합계에서 빠지지 않게).
- 봇 포지션·확정 안 된 주문·킬 스위치 기준·오늘 실현손익을 저장해 재시작해도 이어 간다 (세션 시작 때 잔고와 대조,
  봇 기록에 없는 보유분은 건드리지 않음).
- 킬 스위치: 미체결 취소 → 매도(실패 시 재시도) → 남은 보유 보고. 시세가 끊겨도 세션 루프에서 점검하고,
  세션 밖(장 마감 뒤 등)에서 수동으로 누르면 봇도 멈춘다.
"""

import asyncio
import json
import os
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

import main
from dashboard import controller as ctl_mod
from strategy_builder.core import data_fetcher
from strategy_builder.core.signal import Action
from strategy_builder.runtime import BOT_STATE
from tests.test_dashboard_controller import _FakeKS, _wait_run_bot, ctl  # noqa: F401 (fixture)
from tests.test_integration_session import LONG, T0, _events, _run_session, session  # noqa: F401 (fixture)
from tests.test_safety_fixes import PM, Exec, _client, clock  # noqa: F401 (fixture)
from tests.test_scalper import FLAT, scalp_env  # noqa: F401 (fixture)


def _store() -> dict:
    p = Path(os.environ["BOT_POSITIONS_PATH"])
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def _write_store(data: dict) -> None:
    p = Path(os.environ["BOT_POSITIONS_PATH"])
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data), encoding="utf-8")


def _pos(qty: int = 9, entry: float = 110_100.0, entry_ts: float = T0 - 10) -> dict:
    """저장 파일의 봇 포지션 한 건 (엔진 Position 필드)."""
    return {"qty": qty, "entry": entry, "entry_ts": entry_ts, "peak": entry, "targets": None, "adds": 0,
            "last_lot": qty, "last_add_ts": 0.0, "stop_floor": None, "low": entry}


def _sides(broker) -> list:
    return [(c, s, q) for c, s, q, _, _ in broker.orders]


def _messages(kind=None) -> list:
    return [e["message"] for e in _events() if kind is None or e["kind"] == kind]


# =============================================================================
# 요청이 나갔는지: 확실히 안 나감(연결 단계 실패) vs 나갔을 수도 있음(응답 대기 중 실패)
# =============================================================================

def _conn_error(reason):
    import requests
    from urllib3.exceptions import MaxRetryError
    return requests.exceptions.ConnectionError(MaxRetryError(None, "/uapi/x", reason=reason))


@pytest.mark.parametrize("make_exc, sent", [
    (lambda: __import__("requests").exceptions.ConnectTimeout("connect timed out"), False),
    (lambda: _conn_error(__import__("urllib3").exceptions.NameResolutionError("openapi", None, OSError(11001))), False),
    (lambda: _conn_error(__import__("urllib3").exceptions.NewConnectionError(None, "refused")), False),
    (lambda: __import__("requests").exceptions.ReadTimeout("read timed out"), None),
    (lambda: __import__("requests").exceptions.ConnectionError(
        __import__("urllib3").exceptions.ProtocolError("Connection aborted.", ConnectionResetError(10054))), None),
    (lambda: __import__("requests").exceptions.ChunkedEncodingError("IncompleteRead"), None),
])
def test_network_failure_marks_whether_request_may_have_been_sent(real_ka, monkeypatch, make_exc, sent):
    def boom(*a, **k):
        raise make_exc()

    monkeypatch.setattr(real_ka.requests, "post", boom)
    res = real_ka._url_fetch("/uapi/domestic-stock/v1/trading/order-cash", "TTTC0802U", "", {}, postFlag=True)
    assert not res.isOK() and res.sent is sent


def test_server_response_counts_as_received(real_ka, monkeypatch):
    from tests.conftest import HttpResp
    monkeypatch.setattr(real_ka.requests, "post", lambda *a, **k: HttpResp(500, {"rt_cd": "1", "msg_cd": "APBK0013",
                                                                                 "msg1": "주문가능금액 부족"}))
    res = real_ka._url_fetch("/uapi/domestic-stock/v1/trading/order-cash", "TTTC0802U", "", {}, postFlag=True)
    assert res.sent is True and res.getErrorCode() == "APBK0013"


@pytest.mark.parametrize("resp, uncertain", [
    ("timeout", True),      # 나갔을 수도 있음 → 체결됐을 수 있다
    ("not_sent", False),    # 연결 단계 실패 → 확실히 안 나감
    ("rejected", False),    # 거부 응답 → 처리 안 됨
])
def test_order_executor_marks_uncertain_results(fake_ka, resp, uncertain):
    from strategy_builder.core.order_executor import OrderExecutor
    from strategy_builder.core.signal import Signal
    from tests.conftest import FakeResp

    class NetError(FakeResp):
        def __init__(self, sent):
            super().__init__(ok=False, msg_cd="0", msg1="network")
            self.sent = sent

    fake_ka._state["responder"] = lambda url, tr, params: {
        "timeout": NetError(None), "not_sent": NetError(False),
        "rejected": FakeResp(ok=False, msg_cd="APBK0013", msg1="거부")}[resp]
    res = OrderExecutor("demo").execute_signal(Signal("069500", "K", Action.BUY, 0.9, "t", quantity=1))
    assert res.empty and res.attrs["uncertain"] is uncertain


def test_order_skipped_before_sending_is_not_uncertain():
    from strategy_builder.core.order_executor import OrderExecutor
    from strategy_builder.core.signal import Signal
    ex = OrderExecutor("demo")
    ex.halt_buys = True
    res = ex.execute_signal(Signal("069500", "K", Action.BUY, 0.9, "t", quantity=1))
    assert res.empty and res.attrs["uncertain"] is False


# =============================================================================
# 결과가 불확실한 주문
# =============================================================================

def test_uncertain_buy_that_filled_is_adopted_without_rebuy(session):  # noqa: F811
    """응답은 타임아웃인데 실제로는 체결된 매수: 잔고를 읽을 수 있을 때까지 '주문 중'으로 묶었다가 포지션으로 받아들이고
    그 사이 다시 사지 않으며 익절 규칙으로 청산한다 (예전엔 60초 뒤 잊어 손절 없는 주식이 남고 다시 샀다)."""
    broker = session({"069500": LONG + [110_300] * 20})
    broker.order_modes[("069500", "BUY")] = ["timeout_filled"]
    broker.fail_holdings_after_side[("069500", "BUY")] = 3  # 주문 뒤 잔고 조회 3번 실패 (확인 1회 + 재확인 2회)

    assert asyncio.run(_run_session()) == "market_closed"

    assert _sides(broker) == [("069500", "BUY", 9), ("069500", "SELL", 9)]
    assert broker.pos["069500"] == 0
    msgs = _messages("order")
    assert any("결과 확인 중" in m for m in msgs)
    assert any(m.startswith("초단타 매수 KODEX 200 9주") and "잔고로 체결 확인" in m for m in msgs)
    assert any(m.startswith("초단타 매도 KODEX 200 9주") for m in msgs)


def test_uncertain_buy_left_open_is_not_rebought_until_it_fills(session):  # noqa: F811
    """응답 없이 미체결로 남은 매수(VI 등): 미체결 주문이 있는 동안 다시 사지 않고, 체결되면 받아들여 관리한다
    (예전엔 잔고가 그대로면 10초 뒤 다시 사서 나중에 두 배가 됐다)."""
    broker = session({"069500": LONG + [110_300] * 20})
    broker.order_modes[("069500", "BUY")] = ["timeout_open"]
    broker.open_fill_at = 45  # 주문 18초 뒤 체결

    assert asyncio.run(_run_session()) == "market_closed"

    assert [o for o in _sides(broker) if o[1] == "BUY"] == [("069500", "BUY", 9)]
    assert ("069500", "SELL", 9) in _sides(broker)
    assert broker.pos["069500"] == 0


def test_uncertain_buy_not_filled_is_released_after_open_order_check(session):  # noqa: F811
    """응답 없음 + 잔고 그대로 + 미체결 주문도 없음: 체결 안 된 것으로 확정하고 엔진이 다시 판단하게 놓아준다."""
    broker = session({"069500": LONG[:48] + [110_500] * 3 + [110_900] * 5})  # 놓아준 뒤 다시 돌파 → 익절
    broker.order_modes[("069500", "BUY")] = ["timeout_none"]

    assert asyncio.run(_run_session()) == "market_closed"

    assert _sides(broker) == [("069500", "BUY", 9), ("069500", "BUY", 9), ("069500", "SELL", 9)]
    assert broker.pos["069500"] == 0
    assert any("미체결 확인" in m for m in _messages("order"))
    snap = BOT_STATE.snapshot()
    assert not any(a["key"].startswith("unresolved") for a in snap["alerts"])


def test_uncertain_sell_is_not_resent_and_spares_other_shares(session):  # noqa: F811
    """응답은 타임아웃인데 실제로 체결된 매도: 확인 전까지 다시 팔지 않는다. 사용자가 따로 산 100주는 그대로
    (예전엔 10초 뒤 같은 수량을 다시 보내 사용자 보유분을 팔았다)."""
    broker = session({"069500": LONG + [110_300] * 30}, pos={"069500": 100})
    broker.order_modes[("069500", "SELL")] = ["timeout_filled"]
    broker.fail_holdings_after_side[("069500", "SELL")] = 3

    assert asyncio.run(_run_session()) == "market_closed"

    assert _sides(broker) == [("069500", "BUY", 9), ("069500", "SELL", 9)]
    assert broker.pos["069500"] == 100
    assert any(m.startswith("초단타 매도 KODEX 200 9주") and "잔고로 체결 확인" in m for m in _messages("order"))


# =============================================================================
# 매도 지연·잔고 대조 손익
# =============================================================================

def test_sell_is_sent_without_waiting_for_a_balance_query(clock):  # noqa: F811
    """매수 전에는 결과 확인 기준으로 잔고를 읽지만, 매도 전에는 읽지 않는다 (손절이 잔고 조회 줄에 서지 않게)."""
    log = []

    class LoggingPM(PM):
        def fresh_holding_quantity(self, code):
            log.append("balance")
            return super().fresh_holding_quantity(code)

    class LoggingExec(Exec):
        def execute_signal(self, signal, verify_holding=True):
            log.append(signal.action.name)
            return super().execute_signal(signal, verify_holding)

    c = _client(LoggingExec(LoggingPM(fresh=0)))
    from tests.test_scalper import run_ticks
    run_ticks(c, clock, FLAT + [100_100, 100_450])  # 매수 → 다음 틱 익절
    assert log == ["balance", "BUY", "SELL"]


def test_reconcile_removal_books_estimated_pnl(clock):  # noqa: F811
    """잔고 대조로 포지션이 사라지면(사용자가 직접 매도 등) 현재가 기준 추정 손익을 거래로 남긴다
    (예전엔 기록 없이 지워져 하루 손실 한도 합계에서 빠졌다)."""
    pm = PM(fresh=0)
    c = _client(Exec(pm))
    from tests.test_scalper import run_ticks
    run_ticks(c, clock, FLAT + [100_100])  # 돌파 매수 9주 (매수 전 0주)
    assert c.scalper.position.qty == 9
    run_ticks(c, clock, [100_050] * 70)  # 계좌는 계속 0주 → 30초 대조 두 번 연속 → 정리
    assert c.scalper.position is None
    t = c.scalper.trades[-1]
    assert t.qty == 9 and t.exit == 100_050 and "잔고 대조" in t.reason
    assert t.pnl < 0 and c.scalper.realized_pnl_today() == pytest.approx(t.pnl)


def test_unresolved_order_alerts_once_after_two_minutes(clock):  # noqa: F811
    """잔고를 계속 못 읽어 2분 넘게 결과를 모르면 오류 이벤트·경고 칩을 한 번 남긴다 (그동안 다시 사지 않음)."""
    pm = PM(fresh=[0, None])  # 매수 전 0주 → 그 뒤 잔고 조회가 계속 실패
    ex = Exec(pm, fail_buy=1)  # 응답 없음 (결과 불명)
    c = _client(ex)
    from tests.test_scalper import run_ticks
    run_ticks(c, clock, FLAT + [100_100] + [100_000] * 130)
    assert ex.calls.count(Action.BUY) == 1 and c.scalper.position is None and c.scalper.pending == "BUY"
    errors = [e["message"] for e in BOT_STATE.snapshot()["events"]
              if e["kind"] == "error" and "주문 결과 확인 안 됨" in e["message"]]
    assert len(errors) == 1
    assert [a["key"] for a in BOT_STATE.snapshot()["alerts"]] == ["unresolved:069500"]


# =============================================================================
# 재시작 뒤 이어 가기 (봇 포지션 저장)
# =============================================================================

def test_restart_resumes_saved_position_and_manages_exit(session):  # noqa: F811
    """같은 날 재시작: 저장된 봇 포지션을 원래 진입가로 되돌려 규칙대로 청산한다 (새로 사지 않음)."""
    _write_store({"positions": {"069500": _pos(9, 110_100.0, T0 - 10)}})
    broker = session({"069500": [110_100] * 5 + [110_500] + [110_300] * 5}, pos={"069500": 9})

    assert asyncio.run(_run_session()) == "market_closed"

    assert _sides(broker) == [("069500", "SELL", 9)]
    assert broker.pos["069500"] == 0
    assert any("이어서 관리" in m and "KODEX 200 9주" in m for m in _messages("system"))
    assert _store()["positions"] == {}


def test_overnight_leftover_is_flattened_right_after_start(session):  # noqa: F811
    """전날 남은 봇 포지션은 보유시간 초과로 장 시작 직후 정리된다."""
    _write_store({"positions": {"069500": _pos(9, 110_100.0, T0 - 86_400)}})
    broker = session({"069500": [110_000] * 5}, pos={"069500": 9})

    assert asyncio.run(_run_session()) == "market_closed"

    assert _sides(broker) == [("069500", "SELL", 9)] and "보유시간 초과" in broker.orders[0][3]
    assert broker.pos["069500"] == 0


def test_unknown_holdings_are_left_alone_and_reported(session):  # noqa: F811
    """봇 기록에 없는 보유분(사용자가 산 주식)은 알리기만 하고 건드리지 않는다 - 매매는 평소대로."""
    broker = session({"069500": LONG}, pos={"069500": 100})

    assert asyncio.run(_run_session()) == "market_closed"

    assert _sides(broker) == [("069500", "BUY", 9), ("069500", "SELL", 9)]
    assert broker.pos["069500"] == 100
    assert any("봇 관리 밖 보유: KODEX 200 100주" in m for m in _messages("system"))


def test_saved_position_missing_from_account_is_dropped(session):  # noqa: F811
    """저장된 봇 포지션이 계좌에 없으면(직접 매도·킬 스위치 등) 팔려고 하지 않고 기록에서 지운다."""
    _write_store({"positions": {"069500": _pos()}})
    broker = session({"069500": [110_000] * 5})

    assert asyncio.run(_run_session()) == "market_closed"

    assert broker.orders == []
    assert any("계좌에 없어 지웁니다" in m for m in _messages("system"))
    assert _store()["positions"] == {}


def test_unresolved_buy_persisted_and_settled_at_next_start(session):  # noqa: F811
    """결과를 모른 채 세션이 끝난 매수는 저장되고, 다음 세션 시작 때 잔고로 확정해 이어서 관리한다."""
    broker = session({"069500": LONG[:30]})
    broker.order_modes[("069500", "BUY")] = ["timeout_filled"]
    broker.fail_holdings_after_side[("069500", "BUY")] = 10_000  # 세션 끝까지 잔고 확인 불가
    assert asyncio.run(_run_session()) == "market_closed"
    saved = _store()["unresolved"]["069500"]
    assert saved["side"] == "BUY" and saved["qty"] == 9 and saved["pre_qty"] == 0
    assert any("결과 확인 안 된 주문" in m for m in _messages("error"))

    broker2 = session({"069500": [110_100] * 3 + [110_500] + [110_300] * 3}, pos={"069500": 9})
    assert asyncio.run(_run_session()) == "market_closed"
    assert _sides(broker2) == [("069500", "SELL", 9)]
    assert _store()["unresolved"] == {} and _store()["positions"] == {}


def test_session_start_sync_failure_retries_before_buying(session):  # noqa: F811
    """세션 시작 잔고 대조가 실패하면 그 종목은 대조가 될 때까지 사지 않고, 된 뒤 저장된 포지션을 관리한다."""
    _write_store({"positions": {"069500": _pos(9, 110_100.0, T0 - 10)}})
    broker = session({"069500": LONG + [110_300] * 5}, pos={"069500": 9})
    broker.fail_holdings = 4  # 시작 대조 3번 + 첫 틱 재시도 1번 실패

    assert asyncio.run(_run_session()) == "market_closed"

    assert _sides(broker) == [("069500", "SELL", 9)]
    assert broker.pos["069500"] == 0


def test_kill_switch_baseline_survives_restart_same_day(session):  # noqa: F811
    """같은 날 재시작해도 킬 스위치 기준 자산은 그날 첫 값 (예전엔 재시작 때 지금 자산으로 리셋돼 손실이 사라졌다)."""
    session({"069500": [110_000] * 5})
    assert asyncio.run(_run_session()) == "market_closed"
    assert _store()["kill_baseline"] == 10_000_000 and _store()["day"] == date.today().isoformat()

    session({"069500": [110_000] * 50}, deposit=lambda b: 9_600_000)  # 같은 날 재시작, 기준 대비 -4%
    assert asyncio.run(_run_session()) == "kill_switch"


def test_daily_loss_from_earlier_session_carries_over(session, monkeypatch):  # noqa: F811
    """하루 손실 한도는 같은 날 앞 세션의 실현손익까지 합친다 (예전엔 재시작하면 0 부터)."""
    monkeypatch.setattr(main, "DAILY_LOSS_LIMIT", 1_000)
    loss = [110_000] * 26 + [110_100] + [109_870] + [110_000] * 10
    b1 = session({"069500": loss})
    asyncio.run(_run_session())
    assert _sides(b1) == [("069500", "BUY", 9), ("069500", "SELL", 9)]
    assert _store()["pnl_today"] < -1_000

    b2 = session({"069500": LONG})  # 같은 날 재시작 → 돌파가 나도 매수 안 함
    asyncio.run(_run_session())
    assert _sides(b2) == []
    assert any("하루 손실 한도" in m for m in _messages())


def test_session_end_with_open_position_reports_and_keeps_it(session):  # noqa: F811
    """정지 등으로 포지션이 남은 채 끝나면 오류 이벤트·경고 칩을 남기고 저장해 둔다 (다음 세션에서 이어서 관리)."""
    broker = session({"069500": LONG})

    async def run():
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        broker.on_tick = lambda code, idx: loop.call_soon_threadsafe(stop.set) if idx == 35 else None
        return await _run_session(stop)

    assert asyncio.run(run()) == "stopped"
    assert any(m.startswith("초단타 포지션이 남은 채 세션 종료: KODEX 200 9주") for m in _messages("error"))
    assert _store()["positions"]["069500"]["qty"] == 9
    assert any(a["key"] == "leftover" for a in BOT_STATE.snapshot()["alerts"])


def test_session_cleanup_finishes_when_cancelled_during_inflight_wait(session, monkeypatch):  # noqa: F811
    """정지 대기 시간이 넘어 취소돼도(처리 중 틱 대기 도중) 세션 종료 기록·정리는 끝까지 한다."""
    session({"069500": LONG})

    async def slow_wait(clients):
        await asyncio.sleep(10)

    monkeypatch.setattr(main, "_wait_inflight", slow_wait)

    async def run():
        main._main_loop = asyncio.get_running_loop()
        task = asyncio.create_task(main.run_session(asyncio.Event()))
        while BOT_STATE.status != "stopping":
            await asyncio.sleep(0.005)
        await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    assert _events()[-1]["message"].startswith("세션 종료") and main._active_clients == {}


# =============================================================================
# 킬 스위치
# =============================================================================

def test_kill_switch_checked_by_session_loop_without_quotes(session):  # noqa: F811
    """시세 조회가 계속 실패해도(틱 없음) 세션 루프가 킬 스위치를 점검한다."""
    equity = iter([10_000_000] + [9_600_000] * 100_000)
    broker = session({"069500": [None] * 400}, deposit=lambda b: next(equity))

    assert asyncio.run(_run_session()) == "kill_switch"
    assert broker.served["069500"] < 400


def _holdings_df(held: dict) -> pd.DataFrame:
    return pd.DataFrame([{"stock_code": c, "stock_name": "KODEX 200", "quantity": q} for c, q in held.items() if q > 0],
                        columns=["stock_code", "stock_name", "quantity"])


class _SellExec:
    """킬 스위치 청산용 실행기 가짜: fail 번 실패 후 체결 (held 를 줄인다)."""

    env_dv = "demo"
    halt_buys = False

    def __init__(self, held: dict, calls: list, fail: int = 0):
        self.held, self.calls, self.fail = held, calls, fail

    def execute_signal(self, signal, verify_holding=True):
        self.calls.append(("sell", signal.quantity, verify_holding))
        if self.fail:
            self.fail -= 1
            return pd.DataFrame()
        self.held[signal.stock_code] -= signal.quantity
        return pd.DataFrame([{"ODNO": "1"}])


def test_kill_switch_cancels_open_orders_then_retries_failed_sell(monkeypatch):
    held, calls = {"069500": 9}, []
    monkeypatch.setattr(data_fetcher, "get_pending_orders", lambda env: (pd.DataFrame([{
        "order_no": "77", "org_no": "00950", "stock_code": "069500", "unfilled_qty": 9}]), True))
    monkeypatch.setattr(data_fetcher, "cancel_order",
                        lambda order_no, stock_code, qty, org_no="", env_dv="real":
                        calls.append(("cancel", order_no, org_no)) or {"success": True})
    monkeypatch.setattr(data_fetcher, "get_holdings_checked", lambda env: _holdings_df(held))
    main.KILL_SWITCH_EVENT.clear()
    ks = main.KillSwitch(_SellExec(held, calls, fail=1))

    assert ks.trigger_manual("테스트") is True

    assert calls == [("cancel", "77", "00950"), ("sell", 9, False), ("sell", 9, False)]
    assert held["069500"] == 0 and ks.last_failed == []
    main.KILL_SWITCH_EVENT.clear()


def test_kill_switch_retries_holdings_query(monkeypatch):
    held, calls = {"069500": 9}, []
    answers = [None, None]
    monkeypatch.setattr(data_fetcher, "get_pending_orders", lambda env: (pd.DataFrame(), True))
    monkeypatch.setattr(data_fetcher, "get_holdings_checked",
                        lambda env: answers.pop(0) if answers else _holdings_df(held))
    main.KILL_SWITCH_EVENT.clear()
    ks = main.KillSwitch(_SellExec(held, calls))

    assert ks.trigger_manual() is True

    assert calls == [("sell", 9, False)] and held["069500"] == 0 and ks.last_failed == []
    main.KILL_SWITCH_EVENT.clear()


def test_kill_switch_reports_shares_it_could_not_sell(monkeypatch):
    held, calls = {"069500": 9}, []
    monkeypatch.setattr(data_fetcher, "get_pending_orders", lambda env: (pd.DataFrame(), False))
    monkeypatch.setattr(data_fetcher, "get_holdings_checked", lambda env: _holdings_df(held))
    main.KILL_SWITCH_EVENT.clear()
    BOT_STATE.reset()
    ks = main.KillSwitch(_SellExec(held, calls, fail=99))

    assert ks.trigger_manual() is True

    assert len(calls) == 3  # 3번 시도
    assert ks.last_failed == ["KODEX 200(069500)"]
    assert any(e["kind"] == "error" and "수동 매도 필요" in e["message"] and "KODEX 200(069500) 9주" in e["message"]
               for e in BOT_STATE.snapshot()["events"])
    main.KILL_SWITCH_EVENT.clear()


def test_manual_kill_switch_between_sessions_stops_bot(ctl, monkeypatch):  # noqa: F811
    """세션 밖(장 마감 뒤 다음 날 대기·장 시작 대기)에서 누르면 매도와 함께 봇도 멈추고 '킬 스위치 정지'로 남는다
    (예전엔 종료 신호를 아무도 보지 않아 다음 날 정상 매매했다)."""
    monkeypatch.setattr(main, "run_bot", _wait_run_bot)
    ks = _FakeKS(result=True)
    monkeypatch.setattr(main, "get_active_kill_switch", lambda: None)
    monkeypatch.setattr(main, "OrderExecutor", lambda env_dv: "EXEC")
    monkeypatch.setattr(main, "KillSwitch", lambda ex: ks)

    async def scenario():
        await ctl.start()
        await asyncio.sleep(0)
        assert ctl.running
        assert await ctl.manual_kill_switch() == "triggered"
        assert not ctl.running

    asyncio.run(scenario())
    assert BOT_STATE.status == "kill_switch"


def test_kill_switch_api_reports_failed_sells(client, monkeypatch):
    class KS:
        last_failed = ["KODEX 200(069500)"]

        def trigger_manual(self, reason):
            return True

    monkeypatch.setattr(main, "get_active_kill_switch", lambda: KS())
    r = client.post("/api/kill-switch", json={"confirm": "전량매도"}).json()
    assert r["ok"] is False and "KODEX 200(069500)" in r["message"] and "직접" in r["message"]


def test_stop_waits_for_inflight_ticks_before_cancelling(ctl, monkeypatch):  # noqa: F811
    """정지 대기 시간은 처리 중 틱 대기(INFLIGHT_WAIT_SEC)보다 길어야 한다 - 짧으면 주문·체결 확인 중에 취소돼
    세션 정리(남은 포지션 기록)가 끊긴다. 기본값은 INFLIGHT_WAIT_SEC + STOP_GRACE_SEC."""
    monkeypatch.setattr(main, "INFLIGHT_WAIT_SEC", 0)
    monkeypatch.setattr(ctl_mod, "STOP_GRACE_SEC", 0.3)

    def slow_bot(delay):
        async def run_bot(stop_event, *, daily=False):
            BOT_STATE.set_status("running")
            await stop_event.wait()
            await asyncio.sleep(delay)  # 정지 요청 뒤 정리에 걸리는 시간
            BOT_STATE.set_status("stopped", "정상 정지")
        return run_bot

    async def scenario(delay):
        monkeypatch.setattr(main, "run_bot", slow_bot(delay))
        await ctl.start()
        await asyncio.sleep(0)
        await ctl.stop()
        return BOT_STATE.snapshot()["status_msg"]

    assert asyncio.run(scenario(0.05)) == "정상 정지"
    assert asyncio.run(scenario(2.0)) == "강제 취소"
