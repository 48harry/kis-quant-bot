"""주문 라운드 공용화 (alloc_runner.RoundTrader) - 매수 나눔·라운드 체결 기록·정지·브로커 평균단가/사유. KIS 호출 없음."""

from __future__ import annotations

from datetime import timedelta
from typing import Any, Dict, List, Optional

import pandas as pd
import pytest

from strategy_builder.runtime import alloc_runner as ar
from strategy_builder.runtime.alloc_state import AllocState
from strategy_builder.strategies.allocation import AllocLimits, AllocParams
from tests.test_alloc_runner import TODAY, Clock, FakeBroker

DEADLINE = TODAY + timedelta(hours=1)


class _T(ar.RoundTrader):
    """매수를 1회 상한(10만원) 이하로 나누는 테스트용 실행기."""

    split_buys = True

    @property
    def order_cap(self) -> int:
        """1회 주문 상한 10만원."""
        return 100_000


class _Stoppable(_T):
    """sleep 뒤 정지 요청이 켜지는 실행기."""

    stop = False

    def stop_requested(self) -> bool:
        """정지 요청 여부."""
        return self.stop


def test_split_buys_sends_several_orders_in_one_round():
    clock = Clock()
    b = FakeBroker({}, cash=1_000_000, prices={"OVN": 95_000})  # 매도1 95,005
    log = _T(b, label="오버나잇", now=clock.now, sleep=clock.sleep)._trade("BUY", {"OVN": 5}, DEADLINE)
    assert b.placed() == [("OVN", "BUY", 1, 95_005)] * 5
    assert log.left == {}
    assert clock.sleeps == [ar.FILL_WAIT_SEC]  # 한 라운드에 다 냈다


def test_split_buys_respects_buyable_cash():
    clock = Clock()
    b = FakeBroker({}, cash=200_000, prices={"OVN": 95_000})
    log = _T(b, label="오버나잇", now=clock.now, sleep=clock.sleep)._trade("BUY", {"OVN": 5}, DEADLINE)
    assert b.placed()[:2] == [("OVN", "BUY", 1, 95_005)] * 2
    assert b.qty["OVN"] == 2
    assert log.left == {"OVN": 3}


def test_split_buys_blocks_share_pricier_than_cap():
    clock = Clock()
    b = FakeBroker({}, cash=1_000_000, prices={"OVN": 120_000})
    log = _T(b, label="오버나잇", now=clock.now, sleep=clock.sleep)._trade("BUY", {"OVN": 5}, DEADLINE)
    assert b.placed() == []
    assert "1회 주문 상한" in log.notes["OVN"]
    assert log.left == {"OVN": 5}


def test_trade_records_round_fills_with_price():
    clock = Clock()
    b = FakeBroker({}, cash=1_000_000, prices={"OVN": 95_000})
    log = _T(b, label="오버나잇", now=clock.now, sleep=clock.sleep)._trade("BUY", {"OVN": 3}, DEADLINE)
    assert log.fills == [("OVN", 3, 95_005)]


def test_trade_records_sell_fills_per_round_at_bid():
    clock = Clock()
    b = FakeBroker({"OVN": 4}, cash=0, prices={"OVN": 95_000}, fill_ratio=0.5)
    log = _T(b, label="오버나잇", now=clock.now, sleep=clock.sleep)._trade("SELL", {"OVN": 0}, DEADLINE)
    # 1주씩 4주문 → 0.5 체결은 내림 0주라 매 라운드 미체결 취소 - 체결이 없으면 기록도 없다
    assert log.fills == []
    b2 = FakeBroker({"OVN": 4}, cash=0, prices={"OVN": 95_000})
    log2 = _T(b2, label="오버나잇", now=clock.now, sleep=clock.sleep)._trade("SELL", {"OVN": 0}, DEADLINE)
    assert log2.fills == [("OVN", 4, 94_995)]


def test_stop_requested_ends_after_settling_first_round():
    clock = Clock()
    b = FakeBroker({}, cash=1_000_000, prices={"OVN": 95_000}, fill_ratio=0.0)
    t = _Stoppable(b, label="오버나잇", now=clock.now, sleep=clock.sleep)

    def sleep(sec: float) -> None:
        """시각을 넘기고 정지 요청을 켠다."""
        clock.sleep(sec)
        t.stop = True

    t.sleep = sleep
    log = t._trade("BUY", {"OVN": 5}, DEADLINE)
    assert len(b.placed()) == 5  # 첫 라운드뿐
    assert len([c for c in b.calls if c[0] == "cancel"]) == 5  # 우리 미체결은 취소한 뒤 멈춤
    assert b.orders == {}
    assert log.left == {"OVN": 5}


def test_stop_before_first_buy_round_places_nothing_but_sell_still_goes():
    clock = Clock()
    b = FakeBroker({}, cash=1_000_000, prices={"OVN": 95_000})
    t = _Stoppable(b, label="오버나잇", now=clock.now, sleep=clock.sleep)
    t.stop = True
    log = t._trade("BUY", {"OVN": 5}, DEADLINE)
    assert b.placed() == [] and log.left == {"OVN": 5}
    b2 = FakeBroker({"OVN": 2}, cash=0, prices={"OVN": 95_000})
    t2 = _Stoppable(b2, label="오버나잇", now=clock.now, sleep=clock.sleep)
    t2.stop = True
    t2._trade("SELL", {"OVN": 0}, DEADLINE)
    assert len(b2.placed()) == 2  # 위험을 줄이는 매도는 첫 라운드를 낸다


def test_stop_midway_through_buy_chunks():
    clock = Clock()
    b = FakeBroker({}, cash=1_000_000, prices={"OVN": 95_000, "TWO": 50_000})
    t = _Stoppable(b, label="오버나잇", now=clock.now, sleep=clock.sleep)
    place = b.place

    def placing(*a: Any, **k: Any) -> ar.Placed:
        """두 번째 주문 뒤 정지 요청."""
        res = place(*a, **k)
        if len(b.placed()) == 2:
            t.stop = True
        return res

    b.place = placing  # type: ignore[method-assign]
    t._trade("BUY", {"OVN": 5, "TWO": 3}, DEADLINE)
    assert b.placed() == [("OVN", "BUY", 1, 95_005)] * 2  # 남은 조각·다음 종목 모두 안 냄


def test_split_buy_uncertain_chunk_stops_rest_and_blocks_code():
    clock = Clock()
    b = FakeBroker({}, cash=1_000_000, prices={"OVN": 95_000})
    b.uncertain_codes = {"OVN"}  # 첫 조각이 결과 불명 (실제로는 접수돼 미체결로 보임)
    log = _T(b, label="오버나잇", now=clock.now, sleep=clock.sleep)._trade("BUY", {"OVN": 5}, DEADLINE)
    assert b.placed() == [("OVN", "BUY", 1, 95_005)]  # 남은 조각을 보내지 않고, 다음 라운드도 막음
    assert b.orders == {}  # 미체결로 보인 그 주문은 취소
    assert clock.sleeps == [ar.FILL_WAIT_SEC, ar.FILL_WAIT_SEC]  # 형제 조각과 상관없이 한 번 더 확인
    assert log.left == {"OVN": 5}


def test_split_buy_uncertain_after_sibling_fill_buys_less_not_more():
    clock = Clock()
    b = FakeBroker({}, cash=1_000_000, prices={"OVN": 95_000})
    place = b.place

    def placing(code: str, side: str, qty: int, price: int, name: str) -> ar.Placed:
        """첫 조각은 체결, 두 번째 조각부터 결과 불명."""
        res = place(code, side, qty, price, name)
        b.uncertain_codes.add(code)
        return res

    b.place = placing  # type: ignore[method-assign]
    log = _T(b, label="오버나잇", now=clock.now, sleep=clock.sleep)._trade("BUY", {"OVN": 5}, DEADLINE)
    assert len(b.placed()) == 2 and b.qty["OVN"] == 1 and b.orders == {}
    assert log.fills == [("OVN", 1, 95_005)] and log.left == {"OVN": 4}


def test_alloc_runner_uncertain_buy_still_resent_after_second_check(tmp_path):
    clock = Clock()
    b = FakeBroker({}, cash=1_000_000, prices={"OVN": 95_000})
    b.uncertain_codes = {"OVN"}
    b.uncertain_lands = False  # 실제로는 안 나간 주문 - 자산배분은 두 번 확인 뒤 다시 낸다 (지금 규칙)
    runner = ar.AllocRunner(b, AllocParams(assets=("OVN",)), AllocLimits(dry_run=False, max_order_amount=300_000),
                            AllocState(tmp_path / "state.json"), now=clock.now, sleep=clock.sleep)
    runner._trade("BUY", {"OVN": 3}, DEADLINE)
    assert b.placed() == [("OVN", "BUY", 3, 95_005)] * 2 and b.qty["OVN"] == 3


class _LateBroker(FakeBroker):
    """접수된(주문번호를 받은) 첫 주문이 미체결·잔고 어디에도 바로 안 보이는 브로커 - 조회가 늦게 따라온다 (모의 12/2)."""

    def __init__(self, qty: Dict[str, int], *, clock: Clock, late: str, land_after: Optional[int]) -> None:
        """
        Args:
            qty: 처음 보유.
            clock: 가짜 시계 (`wait` 가 넘긴다).
            late: 첫 주문이 늦게 보일 종목.
            land_after: 몇 번째 대기 뒤 그 체결이 잔고에 보이는지 (None 이면 끝내 안 보임).
        """
        super().__init__(qty, cash=1_000_000, prices={late: 34_800})
        self.clock = clock
        self.late = late
        self.land_after = land_after
        self.held = 0  # 접수됐지만 아직 안 보이는 체결 수량
        self.waits = 0
        self.used = False

    def place(self, code: str, side: str, qty: int, price: int, name: str) -> ar.Placed:
        """첫 주문은 접수(번호)만 돌려주고 체결은 숨긴다."""
        res = super().place(code, side, qty, price, name)
        if code == self.late and not self.used:
            self.used = True
            self.qty[code] -= qty
            self.cash += qty * price
            self.held = qty
        return res

    def wait(self, sec: float) -> None:
        """시각을 넘기고, 정한 번째 대기 뒤 숨긴 체결을 잔고에 보인다."""
        self.clock.sleep(sec)
        self.waits += 1
        if self.waits == self.land_after:
            self.qty[self.late] = self.qty.get(self.late, 0) + self.held
            self.held = 0


def _late_runner(b: _LateBroker, clock: Clock, tmp_path: Any) -> ar.AllocRunner:
    """1회 상한 30만원 자산배분 실행기 (매수를 나누지 않음 - 실전 재조정과 같은 경로)."""
    return ar.AllocRunner(b, AllocParams(assets=(b.late,)), AllocLimits(dry_run=False, max_order_amount=300_000),
                          AllocState(tmp_path / "state.json"), now=clock.now, sleep=b.wait)


def test_accepted_order_seen_late_is_not_bought_twice(tmp_path):
    """접수된 주문이 30초 뒤 미체결·잔고 어디에도 없으면 한 번 더 기다려 본다 - 모의 12/2 K방산 1주 → 2주 (research-log §2-43)."""
    clock = Clock()
    b = _LateBroker({}, clock=clock, late="OVN", land_after=2)
    log = _late_runner(b, clock, tmp_path)._trade("BUY", {"OVN": 1}, DEADLINE)
    assert b.placed() == [("OVN", "BUY", 1, 34_805)] and b.qty["OVN"] == 1
    assert clock.sleeps == [ar.FILL_WAIT_SEC] * 2
    assert log.fills == [("OVN", 1, 34_805)] and log.left == {} and log.notes == {}


def test_accepted_order_never_seen_blocks_code_instead_of_rebuying(tmp_path):
    """한 번 더 기다려도 체결·미체결 어디에도 없으면 그날 그 종목은 다시 내지 않는다 (덜 사는 쪽이 안전)."""
    clock = Clock()
    b = _LateBroker({}, clock=clock, late="OVN", land_after=None)
    log = _late_runner(b, clock, tmp_path)._trade("BUY", {"OVN": 1}, DEADLINE)
    assert b.placed() == [("OVN", "BUY", 1, 34_805)]
    assert log.left == {"OVN": 1} and "안 보임" in log.notes["OVN"]


def test_accepted_order_filled_needs_no_second_wait(tmp_path):
    """바로 체결돼 잔고가 움직였으면 더 기다리지 않는다."""
    clock = Clock()
    b = FakeBroker({}, cash=1_000_000, prices={"OVN": 34_800})
    runner = ar.AllocRunner(b, AllocParams(assets=("OVN",)), AllocLimits(dry_run=False, max_order_amount=300_000),
                            AllocState(tmp_path / "state.json"), now=clock.now, sleep=clock.sleep)
    runner._trade("BUY", {"OVN": 1}, DEADLINE)
    assert clock.sleeps == [ar.FILL_WAIT_SEC] and b.qty["OVN"] == 1


def test_accepted_order_seen_pending_on_second_check_is_cancelled(tmp_path):
    """두 번째 확인에서 미체결로 보이면 취소하고, 다음 라운드가 새 잔고로 다시 낸다."""
    clock = Clock()
    b = _LateBroker({}, clock=clock, late="OVN", land_after=None)

    def wait(sec: float) -> None:
        """두 번째 대기 뒤에야 미체결 목록에 보인다."""
        _LateBroker.wait(b, sec)
        if b.waits == 2:
            b.orders["late"] = ar.Pending("late", "org", "OVN", "BUY", 1)

    log = ar.AllocRunner(b, AllocParams(assets=("OVN",)), AllocLimits(dry_run=False, max_order_amount=300_000),
                         AllocState(tmp_path / "state.json"), now=clock.now, sleep=wait)._trade("BUY", {"OVN": 1}, DEADLINE)
    assert ("cancel", "late") in b.calls and b.orders == {}
    assert b.placed() == [("OVN", "BUY", 1, 34_805)] * 2 and b.qty["OVN"] == 1 and log.left == {}


def test_trade_reports_over_fill_apart_from_unfilled():
    """목표보다 더 체결되면 '못 채움'(left)이 아니라 '초과'(over) - 모의 12/2 는 1주 초과가 '못 채움 1' 로 보였다."""
    clock = Clock()
    b = FakeBroker({}, cash=1_000_000, prices={"OVN": 95_000})
    t = _T(b, label="오버나잇", now=clock.now, sleep=clock.sleep)

    def doubled(sec: float) -> None:
        """라운드 중 같은 종목이 1주 더 들어온다 (늦게 보인 앞 주문)."""
        clock.sleep(sec)
        b.qty["OVN"] += 1

    t.sleep = doubled
    log = t._trade("BUY", {"OVN": 2}, DEADLINE)
    assert b.qty["OVN"] == 3 and log.left == {} and log.over == {"OVN": 1}
    b2 = FakeBroker({"OVN": 4}, cash=0, prices={"OVN": 95_000})
    t2 = _T(b2, label="오버나잇", now=clock.now, sleep=clock.sleep)

    def drained(sec: float) -> None:
        """라운드 중 1주가 더 팔린다 (손으로 판 경우)."""
        clock.sleep(sec)
        b2.qty["OVN"] -= 1

    t2.sleep = drained
    log2 = t2._trade("SELL", {"OVN": 2}, DEADLINE)
    assert b2.qty["OVN"] == 1 and log2.left == {} and log2.over == {"OVN": 1}


def test_round_fills_ignore_opposite_direction_changes():
    clock = Clock()
    b = FakeBroker({"OVN": 5}, cash=1_000_000, prices={"OVN": 95_000}, fill_ratio=0.0)
    t = _T(b, label="오버나잇", now=clock.now, sleep=clock.sleep)

    def drained(sec: float) -> None:
        """라운드 중 다른 경로(킬 스위치 등)가 보유를 판다."""
        clock.sleep(sec)
        b.qty["OVN"] = 0

    t.sleep = drained
    assert t._trade("BUY", {"OVN": 8}, DEADLINE).fills == []
    b2 = FakeBroker({"OVN": 2}, cash=0, prices={"OVN": 95_000}, fill_ratio=0.0)
    t2 = _T(b2, label="오버나잇", now=clock.now, sleep=clock.sleep)

    def grown(sec: float) -> None:
        """라운드 중 보유가 늘어난다 (손으로 산 경우)."""
        clock.sleep(sec)
        b2.qty["OVN"] = b2.qty.get("OVN", 0) + 3

    t2.sleep = grown
    assert t2._trade("SELL", {"OVN": 0}, DEADLINE).fills == []


def test_unconfirmed_round_when_account_fails_after_round():
    clock = Clock()
    b = FakeBroker({"OVN": 3}, cash=0, prices={"OVN": 95_000})
    t = _T(b, label="오버나잇", now=clock.now, sleep=clock.sleep)

    def sleep(sec: float) -> None:
        """라운드 뒤 계좌 조회가 실패한다."""
        clock.sleep(sec)
        b.account_fail = True

    t.sleep = sleep
    log = t._trade("SELL", {"OVN": 0}, DEADLINE)
    assert log.unconfirmed == {"OVN": (3, 94_995)} and log.fills == []
    assert log.notes == {"OVN": "계좌 조회 실패 - 확인 못 함"}


def test_split_buy_buyable_failure_is_noted_apart_from_zero():
    class _Checked(_T):
        """매수가능 조회가 실패하는 실행기."""

        def _buyable(self, code: str, price: int) -> None:
            """실패."""
            return None

    clock = Clock()
    b = FakeBroker({}, cash=1_000_000, prices={"OVN": 95_000})
    log = _Checked(b, label="오버나잇", now=clock.now, sleep=clock.sleep)._trade("BUY", {"OVN": 2}, DEADLINE)
    assert b.placed() == [] and log.notes == {"OVN": ar.BUYABLE_FAIL_NOTE}
    assert _T(b, label="x")._buyable("OVN", 95_005) == 1_000_000  # 기본은 브로커 값 그대로


def test_kis_broker_buyable_checked(monkeypatch):
    got: List[Any] = [None, {"amount": 500, "quantity": 0}]
    monkeypatch.setattr(ar.data_fetcher, "get_buyable_amount_checked", lambda c, p, env: got.pop(0))
    broker = ar.KisAllocBroker("demo", executor=None)
    assert broker.buyable_checked("069500", 1) is None
    assert broker.buyable_checked("069500", 1) == 500


def test_alloc_runner_buy_round_still_single_order(tmp_path):
    clock = Clock()
    b = FakeBroker({}, cash=1_000_000, prices={"OVN": 95_000})
    runner = ar.AllocRunner(b, AllocParams(assets=("OVN",)), AllocLimits(dry_run=False, max_order_amount=300_000),
                            AllocState(tmp_path / "state.json"), now=clock.now, sleep=clock.sleep)
    assert runner.order_cap == 300_000
    log = runner._trade("BUY", {"OVN": 5}, DEADLINE)
    assert b.placed() == [("OVN", "BUY", 3, 95_005), ("OVN", "BUY", 2, 95_005)]  # 라운드마다 한 주문 (지금 규칙)
    assert log.fills == [("OVN", 3, 95_005), ("OVN", 2, 95_005)]


def test_round_trader_requires_order_cap():
    with pytest.raises(NotImplementedError):
        _ = ar.RoundTrader(FakeBroker({}, cash=0, prices={}), label="x").order_cap
    assert ar.RoundTrader(FakeBroker({}, cash=0, prices={}), label="x").stop_requested() is False


def test_kis_broker_account_reads_avg_price(monkeypatch):
    h = pd.DataFrame({"stock_code": ["069500"], "stock_name": ["KODEX 200"], "quantity": [3],
                      "avg_price": [94_000.0], "eval_amount": [282_000]})
    monkeypatch.setattr(ar.data_fetcher, "get_holdings_checked", lambda env, fresh=False: h)
    monkeypatch.setattr(ar.data_fetcher, "get_deposit", lambda env: {"total_eval": 1_000_000})
    acct = ar.KisAllocBroker("demo", executor=None).account()
    assert acct is not None
    assert acct.avg == {"069500": 94_000.0}
    assert acct.qty == {"069500": 3}


class _Exec:
    """주문 신호를 잡아 두는 가짜 실행기."""

    def __init__(self) -> None:
        self.signals: List[Any] = []

    def execute_signal(self, sig: Any, verify_holding: bool = True) -> pd.DataFrame:
        """신호를 남기고 접수 응답을 돌려준다."""
        self.signals.append(sig)
        return pd.DataFrame([{"ODNO": "0001"}])


def test_kis_broker_reason_goes_to_signal():
    ex = _Exec()
    assert ar.KisAllocBroker("demo", ex, reason="오버나잇").place("102110", "BUY", 1, 95_000, "TIGER 200").ok
    ar.KisAllocBroker("demo", ex).place("069500", "SELL", 1, 94_000, "KODEX 200")
    assert [s.reason for s in ex.signals] == ["오버나잇", "자산배분 재조정"]
