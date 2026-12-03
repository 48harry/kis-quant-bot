"""자산배분 실행기 (runtime/alloc_runner.py) - 가짜 브로커·가짜 시계, KIS 호출 없음."""

from __future__ import annotations

import json
import math
from datetime import date, datetime, timedelta
from typing import Callable, Dict, List, Optional, Set, Tuple

import numpy as np
import pandas as pd
import pytest

from strategy_builder.runtime import BOT_STATE
from strategy_builder.runtime import alloc_runner as ar
from strategy_builder.runtime.alloc_state import AllocState
from strategy_builder.runtime.logfiles import DailyJsonlWriter
from strategy_builder.runtime.news_stance import StanceView
from strategy_builder.strategies import news as news_mod
from strategy_builder.strategies.allocation import AllocLimits, AllocParams, rotation_pick
from strategy_builder.strategies.news import SATELLITE_NAMES, SATELLITES, SEOUL, NewsLimits, parse_stance
from tests.news_samples import sample_stance

A, B, OUT = "069500", "133690", "229200"
G = "132030"  # 골드 - 지정학 긴장이면 늘어나는 기존 종목
DEF, OIL, BOND, USD = (SATELLITES[k] for k in ("defense", "oil", "bond", "usd"))
NAMES = {A: "KODEX 200", B: "TIGER 미국나스닥100", OUT: "KODEX 코스닥150", G: "KODEX 골드선물(H)"}
TODAY = datetime(2026, 10, 22, 15, 10)


@pytest.fixture(autouse=True)
def _fresh_bot_state():
    """테스트마다 BOT_STATE 이벤트·스냅샷을 비운다 (앞 테스트의 이벤트가 '뉴스 스탠스' 이벤트 검사에 섞이지 않게)."""
    BOT_STATE.reset()
    yield


class Clock:
    """가짜 시계 - sleep 은 시각만 앞으로."""

    def __init__(self, t: datetime = TODAY) -> None:
        self.t = t
        self.sleeps: List[float] = []

    def now(self) -> datetime:
        return self.t

    def sleep(self, sec: float) -> None:
        self.sleeps.append(sec)
        self.t += timedelta(seconds=sec)


class FakeBroker:
    """단순 시장: 주문하면 fill_ratio 만큼 즉시 체결, 나머지는 미체결로 남는다."""

    def __init__(self, qty: Dict[str, int], cash: int, prices: Dict[str, int], fill_ratio: float = 1.0) -> None:
        self.qty = dict(qty)
        self.cash = cash
        self.prices = dict(prices)
        self.fill_ratio = fill_ratio
        self.spread: Dict[str, int] = {}  # 코드 → 매수1·매도1 간격(원), 기본 10원
        self.calls: List[tuple] = []
        self.quoted: List[str] = []  # 호가를 물은 종목 (순서대로)
        self.orders: Dict[str, ar.Pending] = {}
        self.closes: Dict[str, pd.Series] = {}
        self.uncertain_codes: Set[str] = set()  # 첫 주문이 결과 불명으로 돌아올 종목
        self.uncertain_lands = True  # 결과 불명 주문이 실제로는 접수됐는지
        self.pending_fail = False
        self.account_fail = False
        self.buyable_cap: Optional[int] = None
        self.halted = False
        self._seq = 0

    # -- 조회 --
    def daily_closes(self, code: str, start: str, end: str):
        self.calls.append(("daily", code, start, end))
        s = self.closes.get(code)
        return None if s is None else (NAMES.get(code, code), s)

    def account(self) -> Optional[ar.Account]:
        self.calls.append(("account",))
        if self.account_fail:
            return None
        value = {c: q * self.prices[c] for c, q in self.qty.items() if q > 0}
        return ar.Account(qty={c: q for c, q in self.qty.items() if q > 0}, value=value,
                          total_eval=self.cash + sum(value.values()))

    def quote(self, code: str) -> Optional[ar.Quote]:
        self.quoted.append(code)
        p = self.prices.get(code)
        if not p:
            return None
        half = self.spread.get(code, 10) // 2
        return ar.Quote(bid=p - half, ask=p + half, price=p)

    def buyable(self, code: str, price: int) -> int:
        return self.cash if self.buyable_cap is None else min(self.cash, self.buyable_cap)

    def pending(self) -> Optional[List[ar.Pending]]:
        self.calls.append(("pending",))
        return None if self.pending_fail else list(self.orders.values())

    # -- 주문 --
    def place(self, code: str, side: str, qty: int, price: int, name: str) -> ar.Placed:
        self.calls.append(("place", code, side, qty, price))
        self._seq += 1
        no = f"{self._seq:05d}"
        if code in self.uncertain_codes:
            self.uncertain_codes.discard(code)
            if self.uncertain_lands:
                self.orders[no] = ar.Pending(no, "org", code, side, qty)
            return ar.Placed(ok=False, uncertain=True, order_no="", error="timeout")
        filled = math.floor(qty * self.fill_ratio)
        sign = 1 if side == "BUY" else -1
        self.qty[code] = self.qty.get(code, 0) + sign * filled
        self.cash -= sign * filled * price
        if qty - filled:
            self.orders[no] = ar.Pending(no, "org", code, side, qty - filled)
        return ar.Placed(ok=True, uncertain=False, order_no=no, error="")

    def cancel(self, p: ar.Pending) -> bool:
        self.calls.append(("cancel", p.order_no))
        return self.orders.pop(p.order_no, None) is not None

    def halt_buys(self) -> None:
        self.halted = True

    def placed(self) -> List[tuple]:
        return [c[1:] for c in self.calls if c[0] == "place"]


def _runner(broker: FakeBroker, clock: Clock, tmp_path, *, params: Optional[AllocParams] = None,
            limits: Optional[AllocLimits] = None, writer: Optional[DailyJsonlWriter] = None,
            stance: Optional[Callable[[], StanceView]] = None, news_enabled: bool = True) -> ar.AllocRunner:
    return ar.AllocRunner(broker, params or AllocParams(assets=(A, B)),
                          limits or AllocLimits(dry_run=False), AllocState(tmp_path / "state.json"),
                          writer=writer, now=clock.now, sleep=clock.sleep, stance=stance, news_enabled=news_enabled)


def _plan(wa: float, wb: float) -> ar.Plan:
    return ar.Plan(day="2026-10-22", weights={A: wa, B: wb}, scores={A: 1.0, B: 1.0},
                   signals={A: {"ma120": 1}, B: {"ma120": 1}}, names=dict(NAMES), last_bar="2026-10-21")


def _series(n: int = 300, end: str = "2026-10-21", start_px: float = 100.0, drift: float = 0.001) -> pd.Series:
    """상승 추세 + 작은 잡음 일봉 (잡음이 없으면 변동성 0 이라 변동성 목표가 비중을 0 으로 만든다 - 연구 코드와 같은 규칙)."""
    idx = pd.bdate_range(end=end, periods=n)
    r = np.random.default_rng(len(end) + n).normal(drift, 0.005, n)
    return pd.Series(start_px * np.cumprod(1 + r), index=idx)


# ---------------------------------------------------------------------------- 계획


def test_plan_uses_yesterday_bars_and_records(tmp_path):
    fake = FakeBroker({}, 1_000_000, {A: 100_000, B: 100_000})
    today_bar = pd.Series([999.0], index=[pd.Timestamp("2026-10-22")])
    fake.closes = {A: pd.concat([_series(), today_bar]), B: _series()}
    w = DailyJsonlWriter(tmp_path / "logs", "alloc", 0)
    plan = _runner(fake, Clock(TODAY.replace(hour=9, minute=1)), tmp_path, writer=w).make_plan()
    w.close()
    assert plan is not None and plan.last_bar == "2026-10-21"
    assert plan.weights[A] > 0 and plan.signals[A] == {"ma120": 1} and plan.names[A] == "KODEX 200"
    daily = [c for c in fake.calls if c[0] == "daily"]
    assert daily[0][2:] == ("20250729", "20261021")  # 오늘 - 450일 ~ 어제
    lines = [json.loads(x) for x in (tmp_path / "logs").glob("alloc-*.jsonl").__next__().read_text("utf-8").splitlines()]
    assert lines[0]["kind"] == "plan" and lines[0]["weights"][A] == plan.weights[A]
    assert BOT_STATE.snapshot()["alloc"]["plan"]["last_bar"] == "2026-10-21"


def test_plan_records_close_and_sma120(tmp_path):
    """계획 기록에 마지막 종가와 120일선을 남긴다 - 점검이 공개 시세 없이 120일선 위치를 본다 (research-log §2-36·§2-38)."""
    fake = FakeBroker({}, 1_000_000, {A: 100_000, B: 100_000})
    fake.closes = {A: _series(), B: _series(drift=-0.002)}
    w = DailyJsonlWriter(tmp_path / "logs", "alloc", 0)
    plan = _runner(fake, Clock(PLAN_TIME), tmp_path, writer=w).make_plan()
    w.close()
    assert plan is not None
    for c in (A, B):
        s = fake.closes[c]
        assert plan.close[c] == round(float(s.iloc[-1]), 2)
        assert plan.sma120[c] == round(float(s.iloc[-120:].mean()), 2)
    assert plan.close[B] < plan.sma120[B] and plan.signals[B] == {"ma120": 0}  # 신호와 같은 값으로 계산
    row = next(x for x in _alloc_rows(tmp_path) if x["kind"] == "plan")
    assert row["close"] == plan.close and row["sma120"] == plan.sma120


def test_price_levels_without_enough_bars():
    """120일선을 낼 봉이 모자라면 None (종가는 그대로)."""
    px = pd.DataFrame({A: [10.0] * 50, B: [20.0] * 50})
    assert ar.price_levels(px) == ({A: 10.0, B: 20.0}, {A: None, B: None})


@pytest.mark.parametrize("closes,why", [
    ({A: _series(end="2026-10-09"), B: _series(end="2026-10-09")}, "오래된"),
    ({A: _series(end="2026-10-21"), B: _series(end="2026-10-20")}, "날짜"),
    ({A: pd.concat([_series(end="2026-10-20"), pd.Series([200.0], index=[pd.Timestamp("2026-10-21")])]),
      B: _series()}, "급변"),
    ({A: _series()}, "일봉 조회 실패"),
])
def test_plan_rejects_bad_data(tmp_path, closes, why):
    fake = FakeBroker({}, 1_000_000, {A: 1, B: 1})
    fake.closes = closes
    assert _runner(fake, Clock(), tmp_path).make_plan() is None
    assert why in BOT_STATE.snapshot()["events"][0]["message"]


# ---------------------------------------------------------------------------- 재조정


def test_rebalance_sells_before_buys(tmp_path):
    fake = FakeBroker({A: 8}, 200_000, {A: 100_000, B: 100_000})  # 자산 100만: A 80%, B 0%
    r = _runner(fake, Clock(), tmp_path)
    res = r.rebalance(_plan(0.25, 0.25))
    # 매도 6주는 1회 상한 30만원(매수1 99,995원 × 3주)씩 나눠 같은 날, 매수는 매도 뒤
    assert fake.placed() == [(A, "SELL", 3, 99_995), (A, "SELL", 3, 99_995), (B, "BUY", 2, 100_005)]
    assert res["status"] == "done" and fake.qty == {A: 2, B: 2}
    assert r.state.last_rebalance == "2026-10-22"


def test_no_rebalance_within_band(tmp_path):
    """B 가 반올림 목표(8주)보다 1주(3%p) 많아도 폭 5%p 안이면 주문 없음."""
    fake = FakeBroker({A: 2, B: 9}, 530_000, {A: 100_000, B: 30_000})
    res = _runner(fake, Clock(), tmp_path).rebalance(_plan(0.25, 0.25))
    assert res["target"] == {A: 2, B: 8}
    assert res["status"] == "none" and fake.placed() == []


def test_partial_fill_reorders_up_to_three(tmp_path):
    fake = FakeBroker({}, 1_000_000, {A: 100_000, B: 100_000}, fill_ratio=0.0)
    clock = Clock()
    res = _runner(fake, clock, tmp_path, limits=AllocLimits(dry_run=False, max_order_amount=1_000_000)) \
        .rebalance(_plan(0.25, 0.0))
    assert [p[0] for p in fake.placed()] == [A] * 4  # 첫 주문 + 재주문 3번
    assert len([c for c in fake.calls if c[0] == "cancel"]) == 4 and not fake.orders
    assert res["status"] == "partial"


def test_over_fill_summary_says_over_not_unfilled(tmp_path):
    """목표보다 더 체결되면 결과는 partial, 요약은 '목표보다 더 체결 이름 N주' (예전: '못 채움 {코드: N}' - research-log §2-43)."""
    fake = FakeBroker({}, 1_000_000, {A: 100_000, B: 100_000})
    place = fake.place

    def doubled(code: str, side: str, qty: int, price: int, name: str) -> ar.Placed:
        """1주 더 체결된다 (늦게 보인 앞 주문)."""
        res = place(code, side, qty, price, name)
        fake.qty[code] += 1
        return res

    fake.place = doubled  # type: ignore[method-assign]
    res = _runner(fake, Clock(), tmp_path).rebalance(_plan(0.25, 0.0))
    assert fake.qty == {A: 3} and res["target"][A] == 2
    assert res["status"] == "partial" and res["buy"]["over"] == {A: 1} and res["buy"]["left"] == {}
    msg = next(e["message"] for e in BOT_STATE.snapshot()["events"] if "재조정 [" in e["message"])
    assert "목표보다 더 체결 KODEX 200 1주" in msg and "못 채움" not in msg


def test_deadline_stops_reorders(tmp_path):
    fake = FakeBroker({}, 1_000_000, {A: 100_000, B: 100_000}, fill_ratio=0.0)
    clock = Clock(TODAY.replace(minute=17, second=50))
    _runner(fake, clock, tmp_path).rebalance(_plan(0.25, 0.0))
    assert len(fake.placed()) == 1 and not fake.orders  # 15:18 넘으면 재주문 없이 취소


def test_uncertain_order_landed_is_cancelled_then_resent(tmp_path):
    """결과 불명 주문이 미체결에 보이면 취소 대상 → 다음 라운드에 다시 낸다 (두 배 주문 없음)."""
    fake = FakeBroker({}, 1_000_000, {A: 100_000, B: 100_000})
    fake.uncertain_codes = {A}
    _runner(fake, Clock(), tmp_path).rebalance(_plan(0.25, 0.0))
    assert [p[0] for p in fake.placed()] == [A, A] and fake.qty == {A: 2}  # 30만원 상한 → 2주
    assert not fake.orders


def test_uncertain_order_not_seen_waits_once_more_before_resend(tmp_path):
    """미체결에도 없고 잔고도 그대로면 한 번 더 기다려 확인한 뒤에야 '안 나감'으로 보고 다시 낸다."""
    fake = FakeBroker({}, 1_000_000, {A: 100_000, B: 100_000})
    fake.uncertain_codes, fake.uncertain_lands = {A}, False
    clock = Clock()
    _runner(fake, clock, tmp_path).rebalance(_plan(0.25, 0.0))
    assert clock.sleeps[:2] == [ar.FILL_WAIT_SEC, ar.FILL_WAIT_SEC]
    assert [p[0] for p in fake.placed()] == [A, A] and fake.qty == {A: 2}


def test_pending_matched_even_if_order_number_format_differs(tmp_path):
    """주문 응답(ODNO)과 미체결 조회(odno)의 번호 표기가 달라도(앞자리 0) 우리 미체결로 보고 취소한다 - 아니면 다시 내서 두 배."""
    fake = FakeBroker({}, 1_000_000, {A: 100_000, B: 100_000}, fill_ratio=0.0)
    real_place = fake.place

    def place_short_no(*a):
        p = real_place(*a)
        for k in list(fake.orders):  # 미체결 쪽은 10자리 0 채움
            o = fake.orders.pop(k)
            fake.orders[k.zfill(10)] = ar.Pending(k.zfill(10), o.org_no, o.code, o.side, o.unfilled)
        return ar.Placed(p.ok, p.uncertain, p.order_no.lstrip("0"), p.error)
    fake.place = place_short_no
    _runner(fake, Clock(), tmp_path).rebalance(_plan(0.25, 0.0))
    assert not fake.orders  # 매 라운드 취소돼 남은 미체결 없음
    assert len([c for c in fake.calls if c[0] == "cancel"]) == len(fake.placed())


def test_unconfirmable_order_blocks_the_code(tmp_path):
    """미체결 조회가 계속 실패하면 그 종목은 그날 더 보내지 않는다 (재조정 전 남은 미체결 확인은 성공한 뒤)."""
    fake = FakeBroker({}, 1_000_000, {A: 100_000, B: 100_000})
    fake.uncertain_codes = {A}
    real = fake.pending
    calls = {"n": 0}

    def fails_after_first() -> Optional[List[ar.Pending]]:
        """첫 조회(재조정 전 남은 미체결 확인)만 성공하고 그 뒤로는 실패."""
        calls["n"] += 1
        return real() if calls["n"] == 1 else None
    fake.pending = fails_after_first
    res = _runner(fake, Clock(), tmp_path).rebalance(_plan(0.25, 0.0))
    assert len(fake.placed()) == 1 and res["status"] == "partial"


def test_buy_capped_by_order_amount_and_buyable(tmp_path):
    fake = FakeBroker({}, 1_000_000, {A: 100_000, B: 100_000})
    fake.buyable_cap = 150_000
    res = _runner(fake, Clock(), tmp_path).rebalance(_plan(0.5, 0.0))
    assert fake.placed()[0] == (A, "BUY", 1, 100_005)  # 목표 5주 → 상한 30만원 3주 → 매수가능 15만원 1주씩
    assert "1회 주문 상한" in json.dumps(res, ensure_ascii=False)


def test_sell_split_into_capped_chunks(tmp_path):
    fake = FakeBroker({A: 5}, 500_000, {A: 100_000, B: 100_000})
    _runner(fake, Clock(), tmp_path).rebalance(_plan(0.0, 0.0))
    assert fake.placed() == [(A, "SELL", 3, 99_995), (A, "SELL", 2, 99_995)]  # 30만원 이하씩, 같은 날
    assert fake.qty == {A: 0}


def test_trade_total_cap(tmp_path):
    """총 매매 한도 100%: 6주 매도(60만) 뒤 매수는 40만원까지 (목표 5주 → 4주, 나머지는 다음 날)."""
    fake = FakeBroker({A: 6}, 400_000, {A: 100_000, B: 100_000})
    lim = AllocLimits(dry_run=False, max_order_amount=1_000_000)
    res = _runner(fake, Clock(), tmp_path, limits=lim).rebalance(_plan(0.0, 0.5))
    buys = [p for p in fake.placed() if p[1] == "BUY"]
    assert sum(p[2] for p in buys) == 4
    assert "총 매매 한도" in json.dumps(res, ensure_ascii=False)
    fake = FakeBroker({A: 6}, 400_000, {A: 100_000, B: 100_000})  # 한도 60%: 매도가 다 쓰면 매수는 다음 날
    lim = AllocLimits(dry_run=False, max_order_amount=1_000_000, max_trade_pct=60)
    _runner(fake, Clock(), tmp_path, limits=lim).rebalance(_plan(0.0, 0.5))
    assert [p[1] for p in fake.placed()] == ["SELL"]


def test_wide_spread_skipped(tmp_path):
    fake = FakeBroker({}, 1_000_000, {A: 100_000, B: 100_000})
    fake.spread[B] = 600
    res = _runner(fake, Clock(), tmp_path).rebalance(_plan(0.25, 0.25))
    assert all(p[0] == A for p in fake.placed()) and "스프레드" in res["skipped"][B]


def test_outside_holdings_ignored(tmp_path):
    fake = FakeBroker({OUT: 50}, 500_000, {A: 100_000, B: 100_000, OUT: 10_000})
    r = _runner(fake, Clock(), tmp_path)
    acct = fake.account()
    assert r.equity(acct) == 500_000
    r.rebalance(_plan(0.25, 0.25))
    assert all(p[0] != OUT for p in fake.placed()) and fake.qty[OUT] == 50
    r.note_outside_holdings()
    assert "229200" in BOT_STATE.snapshot()["events"][0]["message"]


def test_dry_run_records_only(tmp_path):
    fake = FakeBroker({}, 1_000_000, {A: 100_000, B: 100_000})
    w = DailyJsonlWriter(tmp_path / "logs", "alloc", 0)
    r = _runner(fake, Clock(), tmp_path, limits=AllocLimits(dry_run=True), writer=w)
    res = r.rebalance(_plan(0.25, 0.25))
    w.close()
    assert res["status"] == "dry_run" and fake.placed() == [] and r.state.last_rebalance == "2026-10-22"
    text = next((tmp_path / "logs").glob("alloc-*.jsonl")).read_text("utf-8")
    assert '"kind": "dry_order"' in text


def test_account_failure_returns_retry(tmp_path):
    fake = FakeBroker({}, 1_000_000, {A: 100_000, B: 100_000})
    fake.account_fail = True
    r = _runner(fake, Clock(), tmp_path)
    assert r.rebalance(_plan(0.25, 0.25))["status"] == "retry" and r.state.last_rebalance is None


def test_rebalance_cancels_leftover_orders_before_ordering(tmp_path, monkeypatch):
    """같은 날 앞선 실행(재조정 도중 재시작)이 남긴 대상 종목 미체결은 새 주문 전에 취소한다 - 모른 채 다시 내면
    두 주문이 다 체결돼 두 배가 된다. 대상 밖 종목의 미체결(사용자 주문)은 건드리지 않는다."""
    fake = FakeBroker({}, 1_000_000, {A: 100_000, B: 100_000, OUT: 10_000})
    fake.orders["00099"] = ar.Pending("00099", "org", A, "BUY", 2)  # 앞선 실행이 낸 매수 (아직 미체결)
    fake.orders["00077"] = ar.Pending("00077", "org", OUT, "BUY", 3)  # 대상 밖 - 사용자 주문
    seen = _notified(monkeypatch)
    w = DailyJsonlWriter(tmp_path / "logs", "alloc", 0)
    res = _runner(fake, Clock(), tmp_path, writer=w).rebalance(_plan(0.2, 0.0))
    w.close()
    first_place = next(i for i, c in enumerate(fake.calls) if c[0] == "place")
    assert ("cancel", "00099") in fake.calls[:first_place]
    assert ("cancel", "00077") not in fake.calls and "00077" in fake.orders
    assert res["status"] == "done" and fake.placed() == [(A, "BUY", 2, 100_005)] and fake.qty[A] == 2
    row = next(x for x in _alloc_rows(tmp_path) if x["kind"] == "leftover_cancel")
    assert [o["order_no"] for o in row["orders"]] == ["00099"]
    note = next(x for x in seen if "미체결 1건 취소" in x[1])
    assert note[0] == "system" and note[2] is True and "KODEX 200 매수 2주" in note[1]


def test_leftover_filled_before_cancel_counts_in_new_holdings(tmp_path):
    """취소가 닿기 전에 체결된 앞선 주문 몫은 새 잔고로 세어 그만큼 덜 산다 (취소 뒤 계좌를 다시 읽는다)."""
    fake = FakeBroker({}, 1_000_000, {A: 100_000, B: 100_000})
    fake.orders["00099"] = ar.Pending("00099", "org", A, "BUY", 2)
    real_cancel = fake.cancel

    def fill_then_cancel(p: ar.Pending) -> bool:
        """취소 직전에 앞선 주문 1주가 체결된 시장."""
        if p.order_no == "00099":
            fake.qty[A] = fake.qty.get(A, 0) + 1
            fake.cash -= 100_000
        return real_cancel(p)
    fake.cancel = fill_then_cancel
    res = _runner(fake, Clock(), tmp_path).rebalance(_plan(0.2, 0.0))
    assert fake.placed() == [(A, "BUY", 1, 100_005)] and fake.qty[A] == 2 and res["status"] == "done"


def test_leftover_sell_is_cancelled_and_new_holdings_used(tmp_path, monkeypatch):
    """앞선 실행이 남긴 매도 미체결도 취소하고, 취소 전에 체결된 몫을 새 잔고로 세어 그만큼 덜 판다."""
    fake = FakeBroker({A: 5}, 500_000, {A: 100_000, B: 100_000})  # 자산 100만: A 50%
    fake.orders["00099"] = ar.Pending("00099", "org", A, "SELL", 3)
    real_cancel = fake.cancel

    def fill_then_cancel(p: ar.Pending) -> bool:
        """취소 직전에 앞선 매도 1주가 체결된 시장."""
        if p.order_no == "00099":
            fake.qty[A] -= 1
            fake.cash += 100_000
        return real_cancel(p)
    fake.cancel = fill_then_cancel
    seen = _notified(monkeypatch)
    res = _runner(fake, Clock(), tmp_path).rebalance(_plan(0.2, 0.0))
    assert fake.placed() == [(A, "SELL", 2, 99_995)] and fake.qty[A] == 2 and res["status"] == "done"  # 목표 2주
    assert any("KODEX 200 매도 3주" in m for _, m, _ in seen)


@pytest.mark.parametrize("news_on", [True, False])
def test_leftover_satellite_follows_news_setting(tmp_path, news_on):
    """위성 미체결은 뉴스를 켠 계좌에서만 대상 종목이라 취소한다 - 끈 계좌에서는 대상 밖이라 건드리지 않는다."""
    fake = FakeBroker({}, 1_000_000, {A: 100_000, B: 100_000, DEF: 10_000})
    fake.orders["00088"] = ar.Pending("00088", "org", DEF, "BUY", 1)
    res = _runner(fake, Clock(), tmp_path, news_enabled=news_on).rebalance(_plan(0.2, 0.0))
    assert (("cancel", "00088") in fake.calls) is news_on
    assert ("00088" in fake.orders) is (not news_on) and res["status"] == "done"


def test_leftover_check_failure_retries_without_orders(tmp_path):
    """미체결 조회가 실패하면 남은 주문을 모르므로 주문 없이 잠시 뒤 다시 한다 (계좌 조회 실패와 같은 retry)."""
    fake = FakeBroker({}, 1_000_000, {A: 100_000, B: 100_000})
    fake.pending_fail = True
    r = _runner(fake, Clock(), tmp_path)
    assert r.rebalance(_plan(0.2, 0.0)) == {"status": "retry", "reason": "미체결 조회 실패"}
    assert fake.placed() == [] and r.state.last_rebalance is None
    assert any("재조정 보류 - 미체결 조회 실패" in e["message"] for e in BOT_STATE.snapshot()["events"])


def test_leftover_cancel_failure_retries_without_orders(tmp_path):
    """남은 미체결을 취소하지 못하면 그 주문이 아직 살아 있을 수 있어 주문 없이 잠시 뒤 다시 한다."""
    fake = FakeBroker({}, 1_000_000, {A: 100_000, B: 100_000})
    fake.orders["00099"] = ar.Pending("00099", "org", A, "BUY", 2)

    def cancel_fails(p: ar.Pending) -> bool:
        """취소 거부."""
        return False
    fake.cancel = cancel_fails
    r = _runner(fake, Clock(), tmp_path)
    assert r.rebalance(_plan(0.2, 0.0)) == {"status": "retry", "reason": "미체결 취소 실패"}
    assert fake.placed() == [] and r.state.last_rebalance is None


def test_account_failure_after_leftover_cancel_retries(tmp_path):
    """남은 미체결을 취소한 뒤 계좌를 다시 읽지 못하면 새 잔고를 모르므로 주문 없이 잠시 뒤 다시 한다."""
    fake = FakeBroker({}, 1_000_000, {A: 100_000, B: 100_000})
    fake.orders["00099"] = ar.Pending("00099", "org", A, "BUY", 2)
    real_cancel = fake.cancel

    def cancel_then_account_fails(p: ar.Pending) -> bool:
        """취소는 되고 그 뒤 계좌 조회가 실패하는 시장."""
        fake.account_fail = True
        return real_cancel(p)
    fake.cancel = cancel_then_account_fails
    r = _runner(fake, Clock(), tmp_path)
    assert r.rebalance(_plan(0.2, 0.0)) == {"status": "retry", "reason": "계좌 조회 실패"}
    assert fake.placed() == [] and r.state.last_rebalance is None and not fake.orders


def test_dry_run_leaves_pending_orders_alone(tmp_path):
    """dry run 은 주문을 내지 않는 모드라 미체결 취소도 하지 않는다."""
    fake = FakeBroker({}, 1_000_000, {A: 100_000, B: 100_000})
    fake.orders["00099"] = ar.Pending("00099", "org", A, "BUY", 2)
    res = _runner(fake, Clock(), tmp_path, limits=AllocLimits(dry_run=True)).rebalance(_plan(0.2, 0.0))
    assert res["status"] == "dry_run" and "00099" in fake.orders
    assert not any(c[0] in ("pending", "cancel") for c in fake.calls)


# ---------------------------------------------------------------------------- 낙폭


def test_drawdown_triggers_liquidation_and_halt(tmp_path):
    fake = FakeBroker({A: 4, B: 2}, 240_000, {A: 100_000, B: 100_000}, fill_ratio=1.0)  # 자산 84만
    r = _runner(fake, Clock(), tmp_path)
    r.state.update_peak(1_000_000, "2026-10-20", r.news_enabled)
    assert r.check_drawdown() is True
    assert fake.qty == {A: 0, B: 0} and fake.halted and r.state.halted
    snap = BOT_STATE.snapshot()
    assert any(e["kind"] == "kill_switch" for e in snap["events"]) and "낙폭" in r.state.halt_reason


def test_drawdown_dry_run_halts_without_orders(tmp_path):
    fake = FakeBroker({A: 4}, 440_000, {A: 100_000, B: 100_000})
    r = _runner(fake, Clock(), tmp_path, limits=AllocLimits(dry_run=True))
    r.state.update_peak(1_000_000, "2026-10-20", r.news_enabled)
    assert r.check_drawdown() is True and fake.placed() == [] and r.state.halted


def test_drawdown_first_peak_and_warning_chip(tmp_path):
    fake = FakeBroker({}, 1_000_000, {A: 100_000, B: 100_000})
    r = _runner(fake, Clock(), tmp_path)
    assert r.check_drawdown() is False and r.state.peak == 1_000_000
    fake.cash = 910_000  # -9% = 한도 15% 의 60%
    assert r.check_drawdown() is False
    chips = {a["key"]: a["level"] for a in BOT_STATE.snapshot()["alerts"]}
    assert chips.get("alloc_dd") == "warning"
    fake.cash = 1_000_000
    r.check_drawdown()
    assert "alloc_dd" not in {a["key"] for a in BOT_STATE.snapshot()["alerts"]}


def test_drawdown_account_failure_is_not_a_trigger(tmp_path):
    """계좌 조회 실패는 발동이 아니고 '모름'(None) - 세션 루프가 1분 뒤 다시 점검한다 (False = 점검해서 한도 아래)."""
    fake = FakeBroker({}, 1, {A: 1, B: 1})
    fake.account_fail = True
    r = _runner(fake, Clock(), tmp_path)
    assert r.check_drawdown() is None and not r.state.halted and fake.placed() == []


def test_end_of_day_raises_peak(tmp_path):
    fake = FakeBroker({A: 5}, 600_000, {A: 100_000, B: 100_000})
    r = _runner(fake, Clock(), tmp_path)
    r.state.update_peak(1_000_000, "2026-10-20", r.news_enabled)
    r.end_of_day()
    assert r.state.peak == 1_100_000 and r.state.peak_date == "2026-10-22"


# ---------------------------------------------------------------------------- 그 밖의 경로


def test_plan_holds_when_only_today_bar_or_bad_weights(tmp_path, monkeypatch):
    fake = FakeBroker({}, 1, {A: 1, B: 1})
    fake.closes = {A: pd.Series([1.0], index=[pd.Timestamp("2026-10-22")]), B: _series()}
    assert _runner(fake, Clock(), tmp_path).make_plan() is None
    assert "어제까지 봉 없음" in BOT_STATE.snapshot()["events"][0]["message"]
    fake.closes = {A: _series(), B: _series()}
    monkeypatch.setattr(ar, "target_weights", lambda px, p: pd.DataFrame({A: [0.9], B: [0.9]}))
    assert _runner(fake, Clock(), tmp_path).make_plan() is None
    assert "목표 비중 이상" in BOT_STATE.snapshot()["events"][0]["message"]


def test_record_failure_does_not_stop_trading(tmp_path, caplog):
    class Broken:
        def write_line(self, line):
            raise OSError("disk full")

    fake = FakeBroker({}, 1_000_000, {A: 100_000, B: 100_000})
    res = _runner(fake, Clock(), tmp_path, writer=Broken()).rebalance(_plan(0.25, 0.0))
    assert res["status"] == "done" and "자산배분 기록 실패" in caplog.text


def test_cash_etf_takes_the_rest(tmp_path):
    C = "153130"
    fake = FakeBroker({}, 1_000_000, {A: 100_000, B: 100_000, C: 100_000})
    p = AllocParams(assets=(A, B), cash_code=C)
    res = _runner(fake, Clock(), tmp_path, params=p).rebalance(_plan(0.25, 0.25))
    assert res["weights"][C] == pytest.approx(0.5) and res["target"][C] == 5
    assert (C, "BUY", 2, 100_005) in fake.placed()  # 30만원 상한 → 오늘은 2주, 나머지는 다음 날


def test_missing_quote_keeps_holding(tmp_path):
    """호가가 없는 종목은 0주 목표로 읽혀 팔리지 않고 그대로 둔다."""
    fake = FakeBroker({A: 9}, 100_000, {A: 100_000, B: 100_000})
    fake.prices[A] = 0  # 호가 없음 (평가는 계좌값으로)
    fake.qty = {A: 9}
    r = _runner(fake, Clock(), tmp_path)
    fake.prices[A] = 100_000
    real_quote = fake.quote
    fake.quote = lambda code: None if code == A else real_quote(code)
    res = r.rebalance(_plan(0.0, 0.25))
    assert res["skipped"][A] == "호가 없음" and res["target"][A] == 9
    assert all(p[0] != A for p in fake.placed())


def test_result_records_quote_prices(tmp_path):
    """결과 기록에 목표 주식 수를 낸 호가 중간가를 남긴다 (호가가 없어 건너뛴 종목은 빼고) - 주문 없음도 기록만으로 검산."""
    fake = FakeBroker({A: 2, B: 9}, 530_000, {A: 100_000, B: 30_000})
    real_quote = fake.quote
    fake.quote = lambda code: None if code == A else real_quote(code)
    w = DailyJsonlWriter(tmp_path / "logs", "alloc", 0)
    res = _runner(fake, Clock(), tmp_path, writer=w).rebalance(_plan(0.25, 0.25))
    w.close()
    assert res["status"] == "none" and res["prices"] == {B: 30_000.0}
    row = next(x for x in _alloc_rows(tmp_path) if x["kind"] == "result")
    assert row["prices"] == {B: 30_000.0}


def test_account_failure_after_sells_skips_buys(tmp_path):
    fake = FakeBroker({A: 8}, 200_000, {A: 100_000, B: 100_000})
    real = fake.account
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        # 1 rebalance, 2 매도 시작, 3 라운드 정리(접수 주문 체결 확인), 4 매도 라운드 뒤, 5 매도 뒤 확인
        return None if calls["n"] == 5 else real()
    fake.account = flaky
    res = _runner(fake, Clock(), tmp_path).rebalance(_plan(0.25, 0.25))
    assert res["status"] == "partial" and "매수 생략" in res["notes"][B]
    assert all(p[1] == "SELL" for p in fake.placed())


def test_trade_account_failure_mid_way(tmp_path):
    fake = FakeBroker({}, 1_000_000, {A: 100_000, B: 100_000}, fill_ratio=0.0)
    real = fake.account
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        return None if calls["n"] >= 4 else real()  # 1 재조정, 2 매도 뒤(매도 없음), 3 매수 시작, 4 라운드 뒤 확인부터 실패
    fake.account = flaky
    res = _runner(fake, Clock(), tmp_path).rebalance(_plan(0.25, 0.0))
    assert len(fake.placed()) == 1 and res["status"] == "partial"
    r = _runner(FakeBroker({}, 1, {A: 1, B: 1}), Clock(), tmp_path)
    r.broker.account_fail = True
    log = r._trade("BUY", {A: 1}, TODAY)
    assert log.notes[A] == "계좌 조회 실패"


def test_rejected_order_and_no_cash_block_the_code(tmp_path):
    fake = FakeBroker({}, 1_000_000, {A: 100_000, B: 100_000})
    fake.place = lambda code, side, qty, price, name: ar.Placed(False, False, "", "[APBK1622] 적정성")
    res = _runner(fake, Clock(), tmp_path).rebalance(_plan(0.25, 0.0))
    assert "주문 거부" in res["buy"]["notes"][A]
    assert BOT_STATE.snapshot()["events"][1]["ok"] is False
    fake2 = FakeBroker({}, 1_000_000, {A: 100_000, B: 100_000})
    fake2.buyable_cap = 0
    res = _runner(fake2, Clock(), tmp_path).rebalance(_plan(0.25, 0.0))
    assert res["buy"]["notes"][A] == "매수가능금액 부족" and fake2.placed() == []


def test_spread_widens_during_trading(tmp_path):
    fake = FakeBroker({}, 1_000_000, {A: 100_000, B: 100_000}, fill_ratio=0.0)
    r = _runner(fake, Clock(), tmp_path)
    real_place = fake.place

    def place_and_widen(*a):
        fake.spread[A] = 700  # 첫 주문 뒤 호가가 벌어짐 → 재주문 안 함
        return real_place(*a)
    fake.place = place_and_widen
    res = r.rebalance(_plan(0.25, 0.0))
    assert len(fake.placed()) == 1 and "스프레드" in res["buy"]["notes"][A]


def test_drawdown_critical_chip_and_unsold_leftovers(tmp_path):
    fake = FakeBroker({A: 4}, 440_000, {A: 100_000, B: 100_000}, fill_ratio=0.0)  # 팔리지 않는 시장
    fake.orders["x"] = ar.Pending("x", "o", A, "BUY", 1)  # 걸려 있던 매수는 먼저 취소
    r = _runner(fake, Clock(), tmp_path)
    r.state.update_peak(1_000_000, "2026-10-20", r.news_enabled)
    assert r.check_drawdown() is True
    assert ("cancel", "x") in fake.calls
    assert {a["key"]: a["level"] for a in BOT_STATE.snapshot()["alerts"]}["alloc_dd"] == "critical"
    assert any("수동 매도 필요" in e["message"] and A in e["message"] for e in BOT_STATE.snapshot()["events"])
    fake.orders["y"] = ar.Pending("y", "o", OUT, "BUY", 1)  # 대상 밖 미체결은 건드리지 않는다
    fake.account_fail = True
    assert r.liquidate() == sorted([A, B, *SATELLITES.values()])  # 계좌를 모르면 대상 종목(뉴스 위성 포함) 전부
    assert ("cancel", "y") not in fake.calls
    r.end_of_day()  # 계좌 조회 실패면 건너뜀
    r.note_outside_holdings()
    fake.account_fail = False
    n_events = BOT_STATE.snapshot()["event_seq"]
    r.note_outside_holdings()  # 대상 밖 보유 없음 → 알림 없음
    assert BOT_STATE.snapshot()["event_seq"] == n_events


def test_hidden_uncertain_then_pending_fails_blocks(tmp_path):
    """결과 불명 주문이 첫 확인에 안 보이고, 다시 확인할 때 미체결 조회가 실패하면 그 종목은 막는다."""
    fake = FakeBroker({}, 1_000_000, {A: 100_000, B: 100_000})
    fake.uncertain_codes, fake.uncertain_lands = {A}, False
    real = fake.pending
    calls = {"n": 0}

    def flaky() -> Optional[List[ar.Pending]]:
        """재조정 전 남은 미체결 확인과 라운드 뒤 첫 확인은 성공, 다시 확인할 때부터 실패."""
        calls["n"] += 1
        return real() if calls["n"] <= 2 else None
    fake.pending = flaky
    res = _runner(fake, Clock(), tmp_path).rebalance(_plan(0.25, 0.0))
    assert len(fake.placed()) == 1 and res["status"] == "partial"


# ---------------------------------------------------------------------------- 뉴스 스탠스 (설계 2026-10-22 §5)

P = 10_000  # 1주 = 예산 100만원의 1%
NEWS_PRICES = {A: P, G: P, DEF: P, OIL: P, BOND: P, USD: P}
GEO = {"geopolitics": 1.95}  # 설계 예시 세기 → KODEX 200 -3.9%p, 골드 +4.875%p, 방산 3.9%
GEO_TILT = "KODEX 골드선물(H) +4.9%p, KODEX 200 -3.9%p, PLUS K방산 3.9%"
CREATED = "2026-10-23T09:14:05+09:00"  # sample_stance 작성 시각


def _view(g: Dict[str, float], status: str = "active", reason: str = "") -> StanceView:
    """sample_stance(사건 1건 mideast) 를 실은 보기 - 자산배분 요인 세기는 g 그대로."""
    stance = parse_stance(sample_stance(), datetime(2026, 10, 23, 10, 0, tzinfo=SEOUL))
    return StanceView(status, reason=reason, stance=stance, alloc=dict(g))


def _news_plan(weights: Optional[Dict[str, float]] = None) -> ar.Plan:
    """위험자산 A·G (기본 25%씩) 계획."""
    w = weights or {A: 0.25, G: 0.25}
    return ar.Plan(day="2026-10-22", weights=w, scores={c: 1.0 for c in w}, signals={c: {"ma120": 1} for c in w},
                   names={c: NAMES.get(c, SATELLITE_NAMES.get(c, c)) for c in w}, last_bar="2026-10-21")


def _news_runner(fake: FakeBroker, tmp_path, view: Optional[StanceView] = None, *, source: bool = True,
                 params: Optional[AllocParams] = None, **kw: object) -> ar.AllocRunner:
    """위험자산 (A, G) 실행기 - source 면 스탠스 소스가 view 를 돌려준다."""
    return _runner(fake, Clock(), tmp_path, params=params or AllocParams(assets=(A, G)),
                   stance=(lambda: view) if source else None, **kw)


def _alloc_rows(tmp_path) -> List[dict]:
    """tmp_path/logs 의 alloc 기록 줄 전부."""
    return [json.loads(x) for f in sorted((tmp_path / "logs").glob("alloc-*.jsonl"))
            for x in f.read_text("utf-8").splitlines()]


def _notified(monkeypatch) -> List[tuple]:
    """BOT_STATE 알림기를 가짜로 - (kind, message, notify) 를 모은다."""
    seen: List[tuple] = []
    monkeypatch.setattr(BOT_STATE, "_notifier", lambda ev, notify: seen.append((ev["kind"], ev["message"], notify)))
    return seen


def _news_events() -> List[str]:
    """'뉴스 스탠스' 로 시작하는 이벤트 문구 (최신이 앞)."""
    return [e["message"] for e in BOT_STATE.snapshot()["events"] if e["message"].startswith("뉴스 스탠스")]


def test_no_stance_matches_old_behavior(tmp_path):
    """스탠스 소스가 없으면(위성 보유도 없음) 호가를 묻는 종목·목표·주문·결과가 지금과 같고 stance 줄도 없다."""
    fake = FakeBroker({A: 8}, 200_000, {A: 100_000, B: 100_000, **{c: P for c in SATELLITES.values()}})
    w = DailyJsonlWriter(tmp_path / "logs", "alloc", 0)
    res = _runner(fake, Clock(), tmp_path, writer=w).rebalance(_plan(0.25, 0.25))
    w.close()
    assert fake.quoted[:2] == [A, B] and not set(fake.quoted) & set(SATELLITES.values())
    assert fake.placed() == [(A, "SELL", 3, 99_995), (A, "SELL", 3, 99_995), (B, "BUY", 2, 100_005)]
    assert set(res) == {"status", "day", "budget", "equity", "held", "target", "skipped", "weights", "orders", "notes",
                        "after", "sell", "buy", "prices"}  # prices 는 2026-11-25 기록 필드 (동작과 무관)
    assert res["prices"] == {A: 100_000.0, B: 100_000.0}
    assert (res["held"], res["target"], res["weights"], res["after"]) == (
        {A: 8, B: 0}, {A: 2, B: 2}, {A: 0.25, B: 0.25}, {A: 2, B: 2})
    assert all(r["kind"] != "stance" for r in _alloc_rows(tmp_path)) and not _news_events()


def test_inactive_source_records_identical_weights(tmp_path):
    """소스는 있지만 적용 안 되는 상태(none)면 결과는 소스가 없을 때와 같고, stance 줄은 기본 = 조정·이벤트 없음."""
    fake = FakeBroker({A: 8}, 200_000, {A: 100_000, B: 100_000})
    w = DailyJsonlWriter(tmp_path / "logs", "alloc", 0)
    res = _runner(fake, Clock(), tmp_path, writer=w, stance=lambda: StanceView("none")).rebalance(_plan(0.25, 0.25))
    w.close()
    assert fake.quoted[:2] == [A, B]
    assert fake.placed() == [(A, "SELL", 3, 99_995), (A, "SELL", 3, 99_995), (B, "BUY", 2, 100_005)]
    assert (res["target"], res["weights"]) == ({A: 2, B: 2}, {A: 0.25, B: 0.25})
    assert res["news"] == {"status": "none", "reason": "", "created_at": None, "tilt": ""}
    rows = [r for r in _alloc_rows(tmp_path) if r["kind"] == "stance"]
    assert len(rows) == 1
    row = rows[0]
    assert (row["status"], row["reason"], row["created_at"], row["source"], row["events"], row["g"]) == (
        "none", "", None, None, [], {})
    assert row["base_weights"] == row["weights"] == {A: 0.25, B: 0.25} and row["sats"] == {}
    assert row["base_orders"] == row["orders"] == [
        {"code": A, "side": "SELL", "qty": 6}, {"code": B, "side": "BUY", "qty": 2}]
    assert not _news_events()


def test_active_stance_tilts_and_buys_satellite(tmp_path, monkeypatch):
    """지정학 1.95 → 골드 늘고 KODEX 200 줄고 방산 위성 진입 - 기존 종목은 폭(5%p) 안이어도 위성 진입이 재조정을 일으킨다."""
    seen = _notified(monkeypatch)
    fake = FakeBroker({A: 25, G: 25}, 500_000, NEWS_PRICES)
    res = _news_runner(fake, tmp_path, _view(GEO)).rebalance(_news_plan())
    assert fake.quoted[:3] == [A, G, DEF] and not {OIL, BOND, USD} & set(fake.quoted)
    # 늘린 종목은 내림 (골드 29.875주 → 29주, 방산 3.9주 → 3주 - 반올림으로 조정 비중을 넘지 않게), 줄인 KODEX 200 은 반올림
    assert res["target"] == {A: 21, G: 29, DEF: 3}
    assert res["weights"] == {A: 0.211, G: 0.29875, DEF: 0.039}
    assert fake.placed() == [(A, "SELL", 4, 9_995), (G, "BUY", 4, 10_005), (DEF, "BUY", 3, 10_005)]
    assert res["status"] == "done" and fake.qty == {A: 21, G: 29, DEF: 3} and res["after"] == {A: 21, G: 29, DEF: 3}
    assert res["news"] == {"status": "active", "reason": "", "created_at": CREATED, "tilt": GEO_TILT}
    assert ("system", f"뉴스 스탠스 반영: {GEO_TILT} (사건 1건)", True) in seen
    assert any(m == "자산배분 매수 PLUS K방산 3주 @10,005" for _, m, _ in seen)  # 위성 이름표로 이름을 보인다


def test_stance_record_has_counterfactual_orders(tmp_path):
    """stance 줄: 스탠스 없었으면 냈을 주문(base_orders = 없음) vs 실제 주문, 사건 id·G·기본/조정 비중."""
    fake = FakeBroker({A: 25, G: 25}, 500_000, NEWS_PRICES)
    w = DailyJsonlWriter(tmp_path / "logs", "alloc", 0)
    _news_runner(fake, tmp_path, _view(GEO), writer=w).rebalance(_news_plan())
    w.close()
    rows = _alloc_rows(tmp_path)
    assert rows[0]["kind"] == "stance" and rows[-1]["kind"] == "result"  # 주문보다 먼저 남긴다
    row = rows[0]
    assert (row["status"], row["reason"], row["created_at"], row["source"], row["events"], row["g"]) == (
        "active", "", CREATED, "scheduled", ["mideast"], GEO)
    assert row["base_weights"] == {A: 0.25, G: 0.25} and row["weights"] == {A: 0.211, G: 0.29875}
    assert row["sats"] == {DEF: 0.039, OIL: 0.0, BOND: 0.0, USD: 0.0} and row["tilt"] == GEO_TILT
    assert row["base_orders"] == []
    assert row["orders"] == [{"code": A, "side": "SELL", "qty": 4}, {"code": G, "side": "BUY", "qty": 4},
                             {"code": DEF, "side": "BUY", "qty": 3}]


@pytest.mark.parametrize("source", [True, False])
def test_disabled_today_sells_held_satellite(tmp_path, source):
    """뉴스 켬 + 오늘 끔(또는 소스 없음)이면 기본 비중 → 들고 있던 위성은 폭과 무관하게 판다 (위성은 대상 종목이라 흡수)."""
    fake = FakeBroker({A: 25, G: 25, DEF: 4}, 460_000, NEWS_PRICES)
    res = _news_runner(fake, tmp_path, _view(GEO, status="disabled_today"), source=source).rebalance(_news_plan())
    assert fake.placed() == [(DEF, "SELL", 4, 9_995)] and fake.qty[DEF] == 0
    assert res["weights"] == {A: 0.25, G: 0.25, DEF: 0.0} and res["target"] == {A: 25, G: 25, DEF: 0}
    assert ("news" in res) is source and not _news_events()
    if source:
        assert res["news"] == {"status": "disabled_today", "reason": "", "created_at": CREATED, "tilt": ""}


@pytest.mark.parametrize("source", [True, False])
def test_news_disabled_setting_leaves_satellite_alone(tmp_path, source):
    """설정 news_enabled 끔이면 위성은 대상 밖 보유 - 호가도 안 묻고 보유·목표·주문·자산·청산에서 빠지고 대상 밖으로 알린다."""
    fake = FakeBroker({A: 25, G: 25, DEF: 4}, 500_000, NEWS_PRICES)  # 총평가 104만, 위성 4만은 대상 밖
    r = _news_runner(fake, tmp_path, _view(GEO, status="disabled"), source=source, news_enabled=False)
    assert r.universe() == [A, G] and r.equity(fake.account()) == 1_000_000
    res = r.rebalance(_news_plan())
    assert set(fake.quoted) == {A, G} and DEF not in res["held"] and DEF not in res["target"]
    assert res["status"] == "none" and fake.placed() == [] and fake.qty[DEF] == 4
    assert res["weights"] == {A: 0.25, G: 0.25}
    r.note_outside_holdings()
    msgs = [e["message"] for e in BOT_STATE.snapshot()["events"]]
    assert any(m.startswith("자산배분 대상 밖 보유") and f"{DEF} 4주" in m for m in msgs)
    assert not any(m.startswith("뉴스 위성 보유") for m in msgs)
    fake.orders["s"] = ar.Pending("s", "o", DEF, "BUY", 1)  # 위성 미체결도 대상 밖이라 취소하지 않는다
    r.state.update_peak(2_000_000, "2026-10-20", r.news_enabled)
    assert r.check_drawdown() is True
    assert fake.qty == {A: 0, G: 0, DEF: 4} and ("cancel", "s") not in fake.calls
    assert all(p[0] != DEF for p in fake.placed())


def test_held_satellite_announced_at_session_start(tmp_path):
    """뉴스 켬이면 세션 시작 때 보유 위성을 한 번 알린다 (재조정 때 스탠스 목표로 맞추고, 없거나 꺼지면 판다)."""
    fake = FakeBroker({A: 3, OIL: 2, DEF: 4}, 500_000, NEWS_PRICES)
    r = _news_runner(fake, tmp_path, source=False)
    r.note_outside_holdings()
    msgs = [e["message"] for e in BOT_STATE.snapshot()["events"]]
    assert msgs == ["뉴스 위성 보유 - 재조정 때 스탠스 목표로 맞춤 (스탠스가 없거나 꺼지면 매도): "
                    "PLUS K방산 4주, KODEX WTI원유선물(H) 2주"]  # 위성 순서(방산·원유·채권·달러), 대상 밖 보유 없음
    r.request_news_enabled(False)  # 세션이 설정을 바꿔 넣으면 다음 계좌 조회(세션 시작 알림 포함)부터 대상 밖
    r.note_outside_holdings()
    assert BOT_STATE.snapshot()["events"][0]["message"] == f"자산배분 대상 밖 보유 (건드리지 않음): {OIL} 2주, {DEF} 4주"


def test_fallback_note_failure_still_rebalances_with_base(tmp_path, caplog):
    """첫 기록(stance 줄 만들기)도 대체 기록도 실패하면 stance 기록 없이 기본 비중의 목표·주문으로 재조정을 마친다."""
    fake = FakeBroker({A: 25, G: 25, DEF: 4}, 460_000, NEWS_PRICES)
    w = DailyJsonlWriter(tmp_path / "logs", "alloc", 0)
    r = _news_runner(fake, tmp_path, _view(GEO), writer=w)
    notes = {"n": 0}

    def always_fails(*a, **k):
        notes["n"] += 1
        raise KeyError("기록 고장")

    r._stance_note = always_fails
    res = r.rebalance(_news_plan())
    w.close()
    assert notes["n"] == 2  # 첫 기록 + 대체 기록
    assert res["status"] == "done" and fake.placed() == [(DEF, "SELL", 4, 9_995)]  # 기본 비중: 위성 목표 0
    assert res["weights"] == {A: 0.25, G: 0.25, DEF: 0.0} and res["target"] == {A: 25, G: 25, DEF: 0}
    assert "news" not in res and [x["kind"] for x in _alloc_rows(tmp_path)] == ["order", "result"]
    assert "대체 기록 실패" in caplog.text and "기록 고장" in caplog.text
    assert not any(m.startswith("뉴스 스탠스 반영") for m in _news_events())


def test_satellite_spread_too_wide_kept(tmp_path):
    """위성 스프레드 0.6% → 건너뛰고 목표 = 보유 (진입·청산 전환이 아니라 재조정도 안 일어남)."""
    fake = FakeBroker({A: 25, G: 25, DEF: 2}, 480_000, NEWS_PRICES)
    fake.spread[DEF] = 60  # 9,970 / 10,030 → 0.60%
    res = _news_runner(fake, tmp_path, _view(GEO)).rebalance(_news_plan())
    assert res["skipped"][DEF].startswith("스프레드 0.60%") and res["target"][DEF] == 2
    assert res["status"] == "none" and fake.placed() == []


def test_quoted_list_includes_held_satellite_with_zero_target(tmp_path):
    """목표 0 이어도 보유 중인 위성(원유)은 호가를 물어 판다 - 보유도 목표도 없는 위성(채권·달러)은 묻지 않는다."""
    fake = FakeBroker({A: 25, G: 25, OIL: 2}, 480_000, NEWS_PRICES)
    res = _news_runner(fake, tmp_path, _view(GEO)).rebalance(_news_plan())
    assert fake.quoted[:4] == [A, G, DEF, OIL] and not {BOND, USD} & set(fake.quoted)
    assert res["held"] == {A: 25, G: 25, DEF: 0, OIL: 2} and res["target"][OIL] == 0
    assert fake.placed() == [(A, "SELL", 4, 9_995), (OIL, "SELL", 2, 9_995), (G, "BUY", 4, 10_005),
                             (DEF, "BUY", 3, 10_005)]


def test_check_failure_falls_back_to_base(tmp_path, monkeypatch):
    """조정 비중 검사 실패 → 그날은 기본 비중으로 재조정 + 오류 이벤트 (재조정 전체를 거르지 않음)."""
    def fail(*a, **k):
        raise ValueError("위성 합계 0.2000 이 상한 0.1000 을 넘습니다")

    monkeypatch.setattr(news_mod, "check_adjusted", fail)
    fake = FakeBroker({A: 25, G: 25}, 500_000, NEWS_PRICES)
    w = DailyJsonlWriter(tmp_path / "logs", "alloc", 0)
    res = _news_runner(fake, tmp_path, _view(GEO), writer=w).rebalance(_news_plan())
    w.close()
    assert fake.quoted == [A, G] and res["weights"] == {A: 0.25, G: 0.25} and res["status"] == "none"
    errors = [e["message"] for e in BOT_STATE.snapshot()["events"] if e["kind"] == "error"]
    assert errors == ["뉴스 스탠스 비중 검사 실패 - 기본 비중으로 재조정: 위성 합계 0.2000 이 상한 0.1000 을 넘습니다"]
    assert not any(m.startswith("뉴스 스탠스 반영") for m in _news_events())
    assert res["news"]["status"] == "active" and res["news"]["tilt"] == ""
    assert "위성 합계 0.2000" in res["news"]["reason"]
    row = next(r for r in _alloc_rows(tmp_path) if r["kind"] == "stance")
    assert row["weights"] == row["base_weights"] and row["sats"] == {} and row["base_orders"] == row["orders"] == []


def test_stance_source_exception_is_neutral(tmp_path, caplog):
    """스탠스 소스가 예외를 내도 재조정은 기본 비중으로 그대로 (로그·오류 이벤트, 결과 news 는 invalid)."""
    def boom() -> StanceView:
        raise RuntimeError("스탠스 고장")

    fake = FakeBroker({A: 25, G: 25, DEF: 1}, 490_000, NEWS_PRICES)
    r = _runner(fake, Clock(), tmp_path, params=AllocParams(assets=(A, G)), stance=boom)
    res = r.rebalance(_news_plan())
    assert fake.placed() == [(DEF, "SELL", 1, 9_995)] and res["weights"] == {A: 0.25, G: 0.25, DEF: 0.0}
    assert "뉴스 스탠스 처리 실패" in caplog.text and "스탠스 고장" in caplog.text
    assert res["news"]["status"] == "invalid" and "스탠스 고장" in res["news"]["reason"]
    assert any(e["kind"] == "error" and "스탠스 고장" in e["message"] for e in BOT_STATE.snapshot()["events"])


def test_stance_exception_mid_way_uses_base(tmp_path, monkeypatch, caplog):
    """조정 비중을 계산한 뒤(설명 문구·조정 목표 계산)에 예외가 나도 기본 비중의 목표·주문으로 재조정한다."""
    with monkeypatch.context() as m:
        m.setattr(ar, "describe_tilt", lambda *a: 1 / 0)
        fake = FakeBroker({A: 25, G: 25}, 500_000, NEWS_PRICES)
        res = _news_runner(fake, tmp_path, _view(GEO)).rebalance(_news_plan())
    assert fake.quoted == [A, G] and res["status"] == "none" and res["weights"] == {A: 0.25, G: 0.25}
    assert "ZeroDivisionError" in caplog.text
    assert res["news"]["status"] == "active" and "ZeroDivisionError" in res["news"]["reason"]
    real = ar.target_shares
    calls = {"n": 0}

    def second_fails(*a, **k):
        calls["n"] += 1
        if calls["n"] == 2:  # 1 = 기본 비중, 2 = 조정 비중
            raise RuntimeError("조정 목표 고장")
        return real(*a, **k)

    monkeypatch.setattr(ar, "target_shares", second_fails)
    fake = FakeBroker({A: 25, G: 25}, 500_000, NEWS_PRICES)
    res = _news_runner(fake, tmp_path, _view(GEO)).rebalance(_news_plan())
    assert res["status"] == "none" and fake.placed() == [] and res["target"] == {A: 25, G: 25, DEF: 0}
    assert res["weights"] == {A: 0.25, G: 0.25, DEF: 0.0} and "조정 목표 고장" in caplog.text
    assert res["news"]["status"] == "active" and res["news"]["tilt"] == ""
    assert "조정 목표 고장" in res["news"]["reason"]
    monkeypatch.setattr(ar, "target_shares", real)
    fake = FakeBroker({A: 25, G: 25}, 500_000, NEWS_PRICES)
    r = _news_runner(fake, tmp_path, _view(GEO))
    real_note = r._stance_note
    notes = {"n": 0}

    def first_note_fails(*a, **k):
        notes["n"] += 1
        if notes["n"] == 1:  # 기록·이벤트를 만들다 실패 → 기본 비중으로 다시 만든다
            raise KeyError("기록 고장")
        return real_note(*a, **k)

    r._stance_note = first_note_fails
    res = r.rebalance(_news_plan())
    assert res["status"] == "none" and fake.placed() == [] and res["weights"] == {A: 0.25, G: 0.25, DEF: 0.0}
    assert "기록 고장" in res["news"]["reason"] and not any(m.startswith("뉴스 스탠스 반영") for m in _news_events())


def test_cash_etf_recomputed_after_tilt(tmp_path):
    """현금 ETF 비중은 조정 뒤 1 - Σ기존 - Σ위성 으로 다시 계산한다 (기본은 1 - Σ기본)."""
    C = "153130"
    fake = FakeBroker({}, 1_000_000, {**NEWS_PRICES, C: P})
    w = DailyJsonlWriter(tmp_path / "logs", "alloc", 0)
    r = _news_runner(fake, tmp_path, _view(GEO), params=AllocParams(assets=(A, G), cash_code=C),
                     limits=AllocLimits(dry_run=True), writer=w)
    res = r.rebalance(_news_plan())
    w.close()
    assert res["weights"][C] == pytest.approx(1 - 0.211 - 0.29875 - 0.039) and res["weights"][DEF] == 0.039
    row = next(x for x in _alloc_rows(tmp_path) if x["kind"] == "stance")
    assert row["base_weights"][C] == pytest.approx(0.5) and row["weights"][C] == pytest.approx(0.45125)


def test_satellite_configured_as_core_or_cash_counted_once(tmp_path):
    """위성 코드를 위험자산·현금 ETF 로 설정했으면 그쪽으로만 센다 - 대상 목록에 두 번 나오지 않고 위성 비중도 없다."""
    params = AllocParams(assets=(A, DEF), cash_code=BOND)
    fake = FakeBroker({}, 1_000_000, NEWS_PRICES)
    r = _news_runner(fake, tmp_path, _view({"geopolitics": 1.95, "rates": -2.0}), params=params,
                     limits=AllocLimits(dry_run=True))
    assert r.universe() == [A, DEF, BOND, OIL, USD]
    res = r.rebalance(_news_plan({A: 0.25, DEF: 0.25}))
    # 방산은 위험자산(기울기 0), 채권은 현금 ETF 라 위성 5% 가 아니라 나머지 전부
    assert res["weights"] == {A: 0.211, DEF: 0.25, BOND: pytest.approx(0.539)}
    assert fake.quoted[:3] == [A, DEF, BOND] and OIL not in fake.quoted


def test_no_adjustment_event_is_not_notified(tmp_path, monkeypatch):
    """적용 중이지만 조정이 없으면 '뉴스 스탠스: 조정 없음' (외부 알림 없음)."""
    seen = _notified(monkeypatch)
    fake = FakeBroker({A: 25, G: 25}, 500_000, NEWS_PRICES)
    res = _news_runner(fake, tmp_path, _view({})).rebalance(_news_plan())
    assert res["status"] == "none" and res["news"]["tilt"] == "조정 없음"
    assert ("system", "뉴스 스탠스: 조정 없음 (사건 1건)", False) in seen


def test_dry_run_records_stance_too(tmp_path):
    """dry run 도 stance 줄을 남기고, 가상 주문에 위성이 들어간다."""
    fake = FakeBroker({A: 25, G: 25}, 500_000, NEWS_PRICES)
    w = DailyJsonlWriter(tmp_path / "logs", "alloc", 0)
    res = _news_runner(fake, tmp_path, _view(GEO), limits=AllocLimits(dry_run=True), writer=w).rebalance(_news_plan())
    w.close()
    assert res["status"] == "dry_run" and fake.placed() == [] and res["news"]["status"] == "active"
    rows = _alloc_rows(tmp_path)
    assert [r["kind"] for r in rows] == ["stance", "dry_order", "dry_order", "dry_order", "result"]
    assert rows[3]["code"] == DEF and rows[3]["side"] == "BUY" and rows[3]["qty"] == 3
    assert rows[0]["orders"] != rows[0]["base_orders"]


def test_liquidate_includes_satellites(tmp_path):
    """낙폭 한도 청산은 위성 보유도 판다 (위성은 대상 종목 - 자산·낙폭에 들어간다)."""
    fake = FakeBroker({A: 4, DEF: 3}, 300_000, NEWS_PRICES)
    r = _news_runner(fake, tmp_path, source=False)
    assert r.equity(fake.account()) == 370_000
    r.state.update_peak(1_000_000, "2026-10-20", r.news_enabled)
    assert r.check_drawdown() is True
    assert fake.qty == {A: 0, DEF: 0}
    assert (DEF, "SELL", 3, 9_995) in fake.placed()


def test_satellite_not_outside_holding(tmp_path):
    """위성 보유는 '대상 밖 보유'로 알리지 않고 자산에 넣는다 (대상 밖 종목만 뺀다)."""
    fake = FakeBroker({DEF: 3, OUT: 50}, 500_000, {**NEWS_PRICES, OUT: P})
    r = _news_runner(fake, tmp_path, source=False)
    assert r.universe() == [A, G, DEF, OIL, BOND, USD]
    assert r.equity(fake.account()) == 530_000
    r.note_outside_holdings()
    msgs = [e["message"] for e in BOT_STATE.snapshot()["events"]]
    outside = next(m for m in msgs if m.startswith("자산배분 대상 밖 보유"))
    assert OUT in outside and DEF not in outside
    assert any(m.startswith("뉴스 위성 보유") and "PLUS K방산 3주" in m for m in msgs)


def test_plan_event_has_preview(tmp_path, monkeypatch, caplog):
    """아침 계획 이벤트 끝에 '지금 스탠스라면' 미리보기 (적용 중이고 검사를 통과할 때만), 위성 이름표를 화면에 싣는다."""
    def plan_message(view: Optional[StanceView], source: bool = True) -> Tuple[str, ar.Plan]:
        fake = FakeBroker({}, 1_000_000, NEWS_PRICES)
        fake.closes = {A: _series(), G: _series()}
        r = _runner(fake, Clock(TODAY.replace(hour=9, minute=1)), tmp_path, params=AllocParams(assets=(A, G)),
                    stance=(lambda: view) if source else None)
        plan = r.make_plan()
        assert plan is not None
        return BOT_STATE.snapshot()["events"][0]["message"], plan

    msg, plan = plan_message(_view(GEO))
    core, sats, error = news_mod.stance_weights(plan.weights, GEO, NewsLimits())
    assert error == ""
    assert msg.endswith(" · 뉴스 스탠스 반영 시: " + news_mod.describe_tilt(plan.weights, core, sats, plan.names))
    assert BOT_STATE.snapshot()["alloc"]["satellites"] == SATELLITE_NAMES
    for view, source in ((None, False), (_view(GEO, status="stale"), True)):
        assert "뉴스 스탠스" not in plan_message(view, source)[0]

    def boom() -> StanceView:
        raise RuntimeError("미리보기 고장")

    fake = FakeBroker({}, 1_000_000, NEWS_PRICES)
    fake.closes = {A: _series(), G: _series()}
    r = _runner(fake, Clock(TODAY.replace(hour=9, minute=1)), tmp_path, params=AllocParams(assets=(A, G)), stance=boom)
    assert r.make_plan() is not None and "미리보기 고장" in caplog.text
    assert "뉴스 스탠스" not in BOT_STATE.snapshot()["events"][0]["message"]

    def fail(*a, **k):
        raise ValueError("검사 실패")

    monkeypatch.setattr(news_mod, "check_adjusted", fail)
    assert "뉴스 스탠스" not in plan_message(_view(GEO))[0]


def test_news_disabled_flag_skips_stance_source(tmp_path):
    """설정 끔이면 소스를 부르지 않고 disabled(기본 비중) - 소스가 적용 중을 돌려줘도 기존 종목이 기울지 않는다."""
    calls: List[int] = []

    def source() -> StanceView:
        calls.append(1)
        return _view(GEO)

    fake = FakeBroker({A: 25, G: 25}, 500_000, NEWS_PRICES)
    w = DailyJsonlWriter(tmp_path / "logs", "alloc", 0)
    r = _runner(fake, Clock(), tmp_path, params=AllocParams(assets=(A, G)), stance=source, news_enabled=False,
                writer=w)
    res = r.rebalance(_news_plan())
    w.close()
    assert calls == [] and res["status"] == "none" and res["weights"] == {A: 0.25, G: 0.25}
    assert res["news"] == {"status": "disabled", "reason": "", "created_at": None, "tilt": ""}
    row = next(x for x in _alloc_rows(tmp_path) if x["kind"] == "stance")
    assert (row["status"], row["events"], row["sats"], row["base_orders"], row["orders"]) == ("disabled", [], {}, [], [])
    assert row["base_weights"] == row["weights"] == {A: 0.25, G: 0.25} and not _news_events()


def test_plan_satellite_names_follow_news_setting(tmp_path):
    """계획 스냅샷의 위성 이름표: 뉴스 끔이면 빈 dict(소스도 안 부르고 미리보기 없음), 위험자산으로 설정한 위성은 뺀다."""
    calls: List[int] = []

    def source() -> StanceView:
        calls.append(1)
        return _view(GEO)

    def plan_with(params: AllocParams, news_enabled: bool) -> str:
        fake = FakeBroker({}, 1_000_000, NEWS_PRICES)
        fake.closes = {c: _series() for c in params.assets}
        r = _runner(fake, Clock(TODAY.replace(hour=9, minute=1)), tmp_path, params=params, stance=source,
                    news_enabled=news_enabled)
        assert r.make_plan() is not None
        return BOT_STATE.snapshot()["events"][0]["message"]

    msg = plan_with(AllocParams(assets=(A, G)), False)
    assert BOT_STATE.snapshot()["alloc"]["satellites"] == {} and calls == [] and "뉴스 스탠스" not in msg
    msg = plan_with(AllocParams(assets=(A, DEF)), True)
    assert BOT_STATE.snapshot()["alloc"]["satellites"] == {c: SATELLITE_NAMES[c] for c in (OIL, BOND, USD)}
    assert calls == [1] and "뉴스 스탠스 반영 시" in msg


def test_news_limits_used_for_tilt(tmp_path):
    """news_limits(세션이 설정으로 바꿔 넣음)가 조정 한도다 - 기울기 0·위성 0 이면 기본 비중 그대로."""
    fake = FakeBroker({A: 25, G: 25}, 500_000, NEWS_PRICES)
    r = _news_runner(fake, tmp_path, _view(GEO))
    assert r.news_limits == NewsLimits()
    r.news_limits = NewsLimits(tilt_max_pct=0.0, sat_each_pct=0.0, sat_max_pct=0.0)
    res = r.rebalance(_news_plan())
    assert res["weights"] == {A: 0.25, G: 0.25} and res["news"]["tilt"] == "조정 없음" and fake.placed() == []


def _sequence_source(*views: StanceView) -> Tuple[Callable[[], StanceView], List[int]]:
    """부를 때마다 views 를 차례로 돌려주는 스탠스 소스 (끝나면 마지막 것) + 부른 횟수 목록."""
    calls: List[int] = []

    def source() -> StanceView:
        calls.append(1)
        return views[min(len(calls), len(views)) - 1]
    return source, calls


def test_invalid_view_rechecked_once_before_fallback(tmp_path):
    """15:10 스탠스가 invalid(쓰는 도중 읽기 같은 일시 실패)면 0.5초 뒤 한 번 더 읽는다 - 이번엔 적용 중이면 반영(위성 유지)."""
    source, calls = _sequence_source(StanceView("invalid", reason="JSON 깨짐"), _view(GEO))
    fake = FakeBroker({A: 25, G: 25, DEF: 3}, 470_000, NEWS_PRICES)
    clock = Clock()
    r = _runner(fake, clock, tmp_path, params=AllocParams(assets=(A, G)), stance=source,
                limits=AllocLimits(dry_run=True))
    res = r.rebalance(_news_plan())
    assert len(calls) == 2 and clock.sleeps == [ar.STANCE_RETRY_SEC] and ar.STANCE_RETRY_SEC == 0.5
    assert res["news"]["status"] == "active" and res["target"][DEF] == 3  # 일시 실패로 위성을 팔지 않는다


@pytest.mark.parametrize("second, called", [(StanceView("invalid", reason="JSON 깨짐"), 2), (None, 1)])
def test_invalid_twice_falls_back_and_other_status_not_rechecked(tmp_path, second, called):
    """다시 읽어도 invalid 면 기본 비중(위성 매도) - 더 기다리지 않는다. invalid 가 아니면(none) 다시 읽지 않는다."""
    first = StanceView("invalid", reason="JSON 깨짐") if second is not None else StanceView("none")
    source, calls = _sequence_source(first, *([second] if second is not None else []))
    fake = FakeBroker({A: 25, G: 25, DEF: 3}, 470_000, NEWS_PRICES)
    clock = Clock()
    r = _runner(fake, clock, tmp_path, params=AllocParams(assets=(A, G)), stance=source,
                limits=AllocLimits(dry_run=True))
    res = r.rebalance(_news_plan())
    assert len(calls) == called and clock.sleeps == [ar.STANCE_RETRY_SEC] * (called - 1)
    assert res["news"]["status"] == first.status and res["target"][DEF] == 0


def test_tilt_never_rounds_above_adjusted_weight(tmp_path):
    """1주 17.7% 종목(나스닥 177,000원, 예산 100만)을 +9.5%p 늘리면 반올림 1주(17.7%)가 아니라 내림 0주 - 기울기 한도를 넘지 않는다.

    다른 늘린 종목(KODEX 200 32.5% → 32주, 채권 위성 2.5% → 2주)은 내림이 반올림과 같아 그대로다.
    """
    G_UP = {"us_market": 2.5, "geopolitics": -2.5, "rates": -1.0}  # A +7.5%p, B +9.5%p, 채권 위성 2.5%
    fake = FakeBroker({A: 25}, 750_000, {A: P, B: 177_000, **{c: P for c in SATELLITES.values()}})
    r = _runner(fake, Clock(), tmp_path, stance=lambda: _view(G_UP), limits=AllocLimits(dry_run=True))
    res = r.rebalance(_plan(0.25, 0.0))
    assert res["weights"] == {A: 0.325, B: 0.095, BOND: 0.025}
    assert res["target"] == {A: 32, B: 0, BOND: 2}  # 예전: B 1주 (17.7% > 기본 0% + 한도 10%p)
    assert res["orders"] == [{"code": A, "side": "BUY", "qty": 7}, {"code": BOND, "side": "BUY", "qty": 2}]


def test_tilt_cap_keeps_base_target_and_skips_reduced(tmp_path):
    """늘린 종목의 상한은 max(기본 목표, 내림) - 내림이 기본 목표보다 작으면 기본 목표, 줄인 종목은 반올림 그대로."""
    r = _runner(FakeBroker({}, 1, {}), Clock(), tmp_path, params=AllocParams(assets=(A,)))
    prices = {A: 100_000.0}

    def target(w: float, base: Optional[Tuple[Dict[str, float], Dict[str, int]]]) -> int:
        return r._targets({A: w}, prices, prices, {}, {A: 0}, 1_000_000, [], base=base)[0][A]

    base_w = {A: 0.26}
    base_t = {A: target(0.26, None)}
    assert base_t == {A: 3}  # 2.6주 → 반올림 3주
    assert target(0.29, (base_w, base_t)) == 3  # 내림 2주 < 기본 3주 → 기본 목표 (늘렸는데 줄이지 않는다)
    assert (target(0.36, None), target(0.36, (base_w, base_t))) == (4, 3)  # 반올림 4주(40%) 대신 내림 3주
    assert (target(0.17, None), target(0.17, (base_w, base_t))) == (2, 2)  # 줄인 종목은 상한 없음


# ---- 뉴스 설정 전환 - 위성 보유만큼 낙폭 고점 조정 (최종 리뷰 F1) ------------------------------------------

SAT_HELD = {A: 25, G: 25, DEF: 10}  # 총평가 100만 = 25만 + 25만 + 위성 10만 + 예수금 40만


def _toggle_runner(tmp_path, news_enabled: bool, **kw: object) -> Tuple[FakeBroker, ar.AllocRunner]:
    """위성 10만원을 들고 있는 계좌의 실행기 (스탠스 소스 없음)."""
    fake = FakeBroker(SAT_HELD, 400_000, NEWS_PRICES)
    return fake, _news_runner(fake, tmp_path, source=False, news_enabled=news_enabled, **kw)


def _rebase_events() -> List[str]:
    """'뉴스 스탠스 설정 변경' 이벤트 문구 (최신이 앞)."""
    return [e["message"] for e in BOT_STATE.snapshot()["events"] if e["message"].startswith("뉴스 스탠스 설정 변경")]


def test_news_off_with_satellites_rebases_peak_no_fake_drawdown(tmp_path, monkeypatch):
    """켬(위성 보유 중 고점) → 설정 끔: 다음 낙폭 점검은 위성을 뺀 자산으로 재지만 고점도 같은 비율로 낮춰 낙폭이 그대로다.

    고점을 그대로 두면 90만 / 110만 = 낙폭 18.2% ≥ 한도 15% 로 설정 전환만으로 대상 종목을 전량 매도했다.
    낙폭 한도 기준(실제 돈의 안전장치)이 바뀌므로 이벤트는 외부 알림도 보낸다. 상태 파일에는 고점을 잰 설정(끔)을 남긴다.
    """
    seen = _notified(monkeypatch)
    w = DailyJsonlWriter(tmp_path / "logs", "alloc", 0)
    fake, r = _toggle_runner(tmp_path, True, writer=w)
    r.state.update_peak(1_100_000, "2026-10-20", r.news_enabled)
    assert r.check_drawdown() is False
    before = BOT_STATE.snapshot()["alloc"]["drawdown"]
    assert before == pytest.approx(9.09)
    r.request_news_enabled(False)
    assert r.news_enabled is True and r.news_enabled_wanted is False  # 계좌를 읽을 때까지는 예전 설정
    assert r.check_drawdown() is False
    w.close()
    assert r.news_enabled is False and r.universe() == [A, G]
    assert (r.state.peak, r.state.peak_date) == (pytest.approx(990_000), "2026-10-22")
    saved = AllocState(tmp_path / "state.json").load()  # 바로 저장
    assert (saved.peak, saved.peak_news_enabled) == (pytest.approx(990_000), False)
    snap = BOT_STATE.snapshot()["alloc"]
    assert (snap["drawdown"], snap["equity"], snap["peak"]) == (before, 900_000, pytest.approx(990_000))
    assert fake.placed() == [] and not fake.halted and not r.state.halted
    msg = "뉴스 스탠스 설정 변경(끔) - 위성 보유 반영해 낙폭 고점 조정: 1,100,000 → 990,000원"
    assert _rebase_events() == [msg] and ("system", msg, True) in seen
    row = next(x for x in _alloc_rows(tmp_path) if x["kind"] == "peak_rebase")
    assert (row["enabled"], row["old_peak"], row["new_peak"], row["equity_before"], row["equity_after"]) == (
        False, 1_100_000, pytest.approx(990_000), 1_000_000, 900_000)
    r.check_drawdown()  # 바뀐 뒤에는 다시 조정하지 않는다
    assert len(_rebase_events()) == 1 and r.state.peak == pytest.approx(990_000)


def test_news_on_with_outside_satellites_rebases_peak_up(tmp_path):
    """끔 → 켬 (대상 밖 위성 보유가 대상 종목이 됨): 자산에 더해지는 만큼 고점도 올려 낙폭이 그대로다 (가짜 회복 없음)."""
    fake, r = _toggle_runner(tmp_path, False)
    r.state.update_peak(990_000, "2026-10-20", r.news_enabled)
    r.check_drawdown()
    before = BOT_STATE.snapshot()["alloc"]["drawdown"]
    r.request_news_enabled(True)
    assert r.check_drawdown() is False
    assert r.news_enabled is True and DEF in r.universe() and r.state.peak == pytest.approx(1_100_000)
    assert BOT_STATE.snapshot()["alloc"]["drawdown"] == before == pytest.approx(9.09)
    assert _rebase_events() == ["뉴스 스탠스 설정 변경(켬) - 위성 보유 반영해 낙폭 고점 조정: 990,000 → 1,100,000원"]


def test_news_toggle_waits_for_account_read(tmp_path):
    """계좌 조회가 실패하면 예전 설정 그대로 (대상 종목·고점 불변, 다음 조회 때 다시) - 낙폭 점검·재조정·마감 모두."""
    fake, r = _toggle_runner(tmp_path, True)
    r.state.update_peak(1_100_000, "2026-10-20", r.news_enabled)
    r.request_news_enabled(False)
    fake.account_fail = True
    assert r.check_drawdown() is None  # 조회 실패 = 모름 (세션이 1분 뒤 다시)
    assert r.rebalance(_news_plan())["status"] == "retry"
    r.end_of_day()
    assert r.news_enabled is True and DEF in r.universe() and r.state.peak == 1_100_000 and not _rebase_events()
    fake.account_fail = False
    r.end_of_day()  # 마감 고점 갱신도 조정한 고점·바뀐 대상 종목 기준 (90만 < 99만이라 그대로)
    assert r.news_enabled is False and r.state.peak == pytest.approx(990_000) and len(_rebase_events()) == 1


def test_news_toggle_applied_at_rebalance(tmp_path):
    """재조정도 계좌를 읽은 뒤 설정을 바꿔 그 재조정부터 새 대상 종목으로 - 켜면 스탠스로 위성까지 맞춘다."""
    fake = FakeBroker({A: 25, G: 25, DEF: 2}, 480_000, NEWS_PRICES)  # 위성 2만원은 끔 상태에서 대상 밖
    r = _news_runner(fake, tmp_path, _view(GEO), news_enabled=False, limits=AllocLimits(dry_run=True))
    r.state.update_peak(980_000, "2026-10-20", r.news_enabled)
    r.request_news_enabled(True)
    res = r.rebalance(_news_plan())
    assert r.news_enabled is True and res["held"][DEF] == 2 and res["news"]["status"] == "active"
    assert res["equity"] == 1_000_000 and r.state.peak == pytest.approx(1_000_000)
    assert _rebase_events() == ["뉴스 스탠스 설정 변경(켬) - 위성 보유 반영해 낙폭 고점 조정: 980,000 → 1,000,000원"]


def test_news_toggle_without_satellites_is_silent(tmp_path):
    """위성 보유가 없으면 자산이 같아 고점·이벤트·기록 모두 그대로 설정만 바뀐다. 고점이 없을 때도 조정 없이 바꾼다."""
    w = DailyJsonlWriter(tmp_path / "logs", "alloc", 0)
    fake = FakeBroker({A: 25, G: 25}, 500_000, NEWS_PRICES)
    r = _news_runner(fake, tmp_path, source=False, writer=w)
    r.state.update_peak(1_100_000, "2026-10-20", r.news_enabled)
    r.request_news_enabled(False)
    r.check_drawdown()
    assert r.news_enabled is False and (r.state.peak, r.state.peak_date) == (1_100_000, "2026-10-20")
    assert AllocState(tmp_path / "state.json").load().peak_news_enabled is False  # 고점은 그대로, 잰 설정만 바뀜
    fake.qty[DEF] = 3
    r.state.peak = None  # 고점이 없으면 조정할 것이 없다 (지금 자산이 고점이 된다)
    r.request_news_enabled(True)
    r.check_drawdown()
    w.close()
    assert r.news_enabled is True and (r.state.peak, r.state.peak_news_enabled) == (1_030_000, True)
    assert not _rebase_events() and all(x["kind"] != "peak_rebase" for x in _alloc_rows(tmp_path))


def test_news_off_when_only_satellites_clears_peak(tmp_path):
    """끄면 자산이 0 이 되는 계좌(위성만 보유, 예수금 0)는 고점을 비운다 - 0원 대비 낙폭 100% 로 정지·청산하지 않는다."""
    fake = FakeBroker({DEF: 10}, 0, NEWS_PRICES)
    r = _news_runner(fake, tmp_path, source=False)
    r.state.update_peak(110_000, "2026-10-20", r.news_enabled)
    r.request_news_enabled(False)
    assert r.check_drawdown() is False and not r.state.halted and fake.placed() == []
    assert _rebase_events() == ["뉴스 스탠스 설정 변경(끔) - 위성 보유 반영해 낙폭 고점 조정: 110,000원 → 없음 (다음 측정값이 고점)"]
    # 비운 뒤에는 같은 점검의 측정값(위성 뺀 0원)이 끔으로 잰 새 고점이 된다
    assert (r.state.peak, r.state.peak_news_enabled) == (0, False)


# ---- 세션 사이 뉴스 설정 전환 - 고점을 잰 설정을 상태 파일에 남긴다 (F1 세션 사이) ---------------------------------


def _session(fake: FakeBroker, tmp_path, news_enabled: bool, **kw: object) -> ar.AllocRunner:
    """main·대시보드처럼 상태 파일을 새로 읽어 만든 실행기 (세션마다 새 실행기 - 위험자산 A·G, 스탠스 소스 없음)."""
    clock = Clock()
    return ar.AllocRunner(fake, AllocParams(assets=(A, G)), AllocLimits(dry_run=False),
                          AllocState(tmp_path / "state.json").load(), now=clock.now, sleep=clock.sleep,
                          news_enabled=news_enabled, **kw)


def test_news_off_between_sessions_no_fake_halt(tmp_path, monkeypatch):
    """리뷰 재현: 켬(위성 보유 중) 세션이 고점을 남기고, 봇이 멈춘 사이(마감 뒤·자정 재시작) 설정을 끈 뒤 새 세션의 첫 낙폭 점검.

    예전: 새 실행기가 처음부터 끔이라 위성 포함으로 잰 고점 110만을 위성 뺀 자산 90만과 비교 → 낙폭 18.2% ≥ 15% →
    대상 종목 전량 매도·정지. 이제 상태 파일의 '고점을 잰 설정'(켬)에서 시작해 첫 계좌 조회 때 고점을 같은 비율로 낮춘다.
    """
    seen = _notified(monkeypatch)
    fake = FakeBroker(SAT_HELD, 400_000, NEWS_PRICES)
    r1 = _session(fake, tmp_path, True)
    r1.state.update_peak(1_100_000, "2026-10-20", r1.news_enabled)
    assert r1.check_drawdown() is False
    before = BOT_STATE.snapshot()["alloc"]["drawdown"]
    assert before == pytest.approx(9.09) and AllocState(tmp_path / "state.json").load().peak_news_enabled is True
    r2 = _session(fake, tmp_path, False)  # 봇이 멈춘 사이 끔 → 다음 세션은 상태 파일을 읽어 새 실행기
    assert (r2.news_enabled, r2.news_enabled_wanted) == (True, False)  # 고점을 잰 설정에서 시작
    assert r2.check_drawdown() is False
    assert BOT_STATE.snapshot()["alloc"]["drawdown"] == before
    assert fake.placed() == [] and not fake.halted and not r2.state.halted
    assert r2.news_enabled is False and r2.universe() == [A, G]
    saved = AllocState(tmp_path / "state.json").load()
    assert (saved.peak, saved.peak_date, saved.peak_news_enabled) == (pytest.approx(990_000), "2026-10-22", False)
    msg = "뉴스 스탠스 설정 변경(끔) - 위성 보유 반영해 낙폭 고점 조정: 1,100,000 → 990,000원"
    assert _rebase_events() == [msg] and ("system", msg, True) in seen  # 낙폭 한도 기준이 바뀌니 외부 알림
    r3 = _session(fake, tmp_path, False)  # 그다음 세션은 이미 끔으로 잰 고점 - 다시 조정하지 않는다
    assert r3.news_enabled is False and r3.check_drawdown() is False and len(_rebase_events()) == 1


def test_news_on_between_sessions_rebases_peak_up(tmp_path):
    """끔 세션 마감 고점(위성은 대상 밖) → 멈춘 사이 켬: 새 세션 첫 조회에서 위성 몫만큼 고점을 올려 낙폭이 그대로다."""
    fake = FakeBroker(SAT_HELD, 400_000, NEWS_PRICES)
    r1 = _session(fake, tmp_path, False)
    r1.end_of_day()  # 마감 고점 = 위성 뺀 자산 90만 (끔으로 잼)
    assert (r1.state.peak, r1.state.peak_news_enabled) == (900_000, False)
    fake.cash = 390_000  # 다음 날 1만원 하락 - 끔 기준 낙폭 1.11%
    r2 = _session(fake, tmp_path, True)
    assert (r2.news_enabled, r2.news_enabled_wanted) == (False, True)
    assert r2.check_drawdown() is False
    assert r2.news_enabled is True and DEF in r2.universe()
    assert r2.state.peak == pytest.approx(900_000 * 990_000 / 890_000) and r2.state.peak_news_enabled is True
    assert BOT_STATE.snapshot()["alloc"]["drawdown"] == pytest.approx(round((1 - 890_000 / 900_000) * 100, 2))
    assert len(_rebase_events()) == 1


def test_pre_feature_state_with_user_satellites_rebased_up(tmp_path):
    """기능 이전 상태 파일(고점을 잰 설정 기록 없음 = 위성 없이 잰 고점) + 뉴스 켬 + 사용자가 들고 있던 위성:
    첫 조회에서 위성이 대상 종목이 되는 만큼 고점을 올린다 (가짜 회복으로 진짜 낙폭을 놓치지 않게)."""
    (tmp_path / "state.json").write_text(json.dumps({"peak": 990_000, "peak_date": "2026-10-20", "halted": False,
                                                     "last_rebalance": "2026-10-21"}), encoding="utf-8")
    fake = FakeBroker(SAT_HELD, 400_000, NEWS_PRICES)
    r = _session(fake, tmp_path, True)
    assert (r.state.peak_news_enabled, r.news_enabled, r.news_enabled_wanted) == (False, False, True)
    assert r.check_drawdown() is False
    assert r.state.peak == pytest.approx(1_100_000) and r.state.peak_news_enabled is True
    assert BOT_STATE.snapshot()["alloc"]["drawdown"] == pytest.approx(9.09)
    assert _rebase_events() == ["뉴스 스탠스 설정 변경(켬) - 위성 보유 반영해 낙폭 고점 조정: 990,000 → 1,100,000원"]


def test_between_sessions_without_satellites_silent_but_flag_updated(tmp_path):
    """위성 보유가 없으면 세션 사이에 바꿔도 자산이 같아 고점·이벤트·기록은 그대로, 상태 파일의 잰 설정만 지금 설정으로."""
    w = DailyJsonlWriter(tmp_path / "logs", "alloc", 0)
    fake = FakeBroker({A: 25, G: 25}, 500_000, NEWS_PRICES)
    r1 = _session(fake, tmp_path, True)
    r1.state.update_peak(1_100_000, "2026-10-20", r1.news_enabled)
    r2 = _session(fake, tmp_path, False, writer=w)
    assert r2.check_drawdown() is False
    w.close()
    saved = AllocState(tmp_path / "state.json").load()
    assert (saved.peak, saved.peak_date, saved.peak_news_enabled) == (1_100_000, "2026-10-20", False)
    assert r2.news_enabled is False and not _rebase_events()
    assert all(x["kind"] != "peak_rebase" for x in _alloc_rows(tmp_path))


def test_session_start_applies_setting_before_announcing(tmp_path):
    """세션 시작 알림(그 세션의 첫 계좌 조회)에서 바뀐 설정을 먼저 반영 - 끈 뒤 새 세션이면 위성은 '대상 밖 보유'로 알리고
    고점을 조정한다 (아침 계획의 위성 이름표도 바뀐 설정으로)."""
    fake = FakeBroker(SAT_HELD, 400_000, NEWS_PRICES)
    r1 = _session(fake, tmp_path, True)
    r1.state.update_peak(1_100_000, "2026-10-20", r1.news_enabled)
    r2 = _session(fake, tmp_path, False)
    r2.note_outside_holdings()
    msgs = [e["message"] for e in BOT_STATE.snapshot()["events"]]
    assert r2.news_enabled is False and r2.state.peak == pytest.approx(990_000)
    assert f"자산배분 대상 밖 보유 (건드리지 않음): {DEF} 10주" in msgs
    assert not any(m.startswith("뉴스 위성 보유") for m in msgs) and len(_rebase_events()) == 1
    fake.account_fail = True  # 조회 실패면 예전 설정 그대로 알릴 것도 없다
    r3 = _session(fake, tmp_path, True)
    r3.note_outside_holdings()
    assert r3.news_enabled is False and len(_rebase_events()) == 1


# ---- 늘린 종목의 이미 보유한 주식은 반올림이 지키는 동안 유지 (위성 매매 반복 완화) ---------------------------------


def test_tilt_floor_only_limits_new_buys(tmp_path):
    """늘린 종목 목표 = min(반올림, max(기본 목표, 내림, min(보유, 반올림))) - 내림은 새로 사는 것만 막고 줄이기는 반올림대로."""
    r = _runner(FakeBroker({}, 1, {}), Clock(), tmp_path, params=AllocParams(assets=(A,)))
    prices = {A: 100_000.0}

    def target(held: int, w: float) -> int:
        return r._targets({A: w}, prices, prices, {}, {A: held}, 1_000_000, [], base=({A: 0.0}, {A: 0}))[0][A]

    assert target(0, 0.09) == 0  # 0.9주: 반올림 1주, 내림 0주 → 새로 사지 않는다
    assert target(1, 0.09) == 1  # 이미 1주면 그대로 (팔지 않는다)
    assert target(2, 0.09) == 1  # 반올림보다 많이 들고 있으면 반올림까지 줄인다
    assert target(2, 0.29) == 2  # 2.9주: 반올림 3주, 내림 2주 - 2주 보유면 더 사지 않고 그대로
    assert target(3, 0.29) == 3  # 3주 보유면 반올림이 지키는 만큼 그대로
    assert target(5, 0.29) == 3


def test_held_satellite_kept_while_nearest_rounding_keeps_it(tmp_path):
    """방산 1주 = 3.902%(39,020원, 예산 100만)에 목표 3.9%: 내림은 0주지만 이미 1주 들고 있으면 그대로 - 날마다 사고팔지 않는다.

    0주면 사지 않는다(내림 - 기울기 한도). 예전에는 들고 있는 1주를 팔아 보유 → 0주 전환이 폭과 무관한 전체 재조정을 일으켰다
    (가격·자산이 조금씩 움직이면 매수 ↔ 매도가 번갈아 났다).
    """
    prices = {**NEWS_PRICES, DEF: 39_020}
    for held, want in ((1, 1), (0, 0)):
        fake = FakeBroker({A: 25, G: 25, DEF: held}, 500_000 - held * 39_020, prices)
        res = _news_runner(fake, tmp_path, _view(GEO)).rebalance(_news_plan())
        assert res["weights"][DEF] == 0.039 and res["target"][DEF] == want
        assert res["target"][G] == 29  # 늘린 기존 종목도 새로 사는 몫은 내림 (25주 보유, 반올림 30주)
        assert res["status"] == "none" and fake.placed() == []


# ---------------------------------------------------------------------------- KisAllocBroker (data_fetcher·실행기 가짜)


class _Exec:
    """execute_signal 가짜 - 받은 Signal 을 기록하고 정해 둔 결과를 돌려준다."""

    def __init__(self, result: pd.DataFrame) -> None:
        self.result = result
        self.signals = []
        self.verify = []
        self.halt_buys = False

    def execute_signal(self, signal, verify_holding=True):
        self.signals.append(signal)
        self.verify.append(verify_holding)
        return self.result


def test_kis_broker_daily_and_account(monkeypatch):
    from strategy_builder.core import data_fetcher as df_mod

    df = pd.DataFrame({"date": ["20261020", "20261021"], "open": 1, "high": 1, "low": 1, "close": [100, 101],
                       "volume": 1})
    monkeypatch.setattr(df_mod, "get_daily_range", lambda c, s, e, env: ("KODEX 200", df) if c == A else None)
    b = ar.KisAllocBroker("demo", _Exec(pd.DataFrame()))
    name, s = b.daily_closes(A, "20250101", "20261021")
    assert name == "KODEX 200" and list(s.values) == [100.0, 101.0] and s.index[-1] == pd.Timestamp("2026-10-21")
    assert b.daily_closes(B, "x", "y") is None
    holdings = pd.DataFrame({"stock_code": [A], "quantity": [3], "eval_amount": [300_000]})
    monkeypatch.setattr(df_mod, "get_holdings_checked", lambda env, fresh=False: holdings)
    monkeypatch.setattr(df_mod, "get_deposit", lambda env: {"total_eval": 1_000_000})
    acct = b.account()
    assert (acct.qty, acct.value, acct.total_eval) == ({A: 3}, {A: 300_000}, 1_000_000)
    monkeypatch.setattr(df_mod, "get_deposit", lambda env: {})
    assert b.account() is None
    monkeypatch.setattr(df_mod, "get_holdings_checked", lambda env, fresh=False: None)
    assert b.account() is None
    monkeypatch.setattr(df_mod, "get_holdings_checked", lambda env, fresh=False: pd.DataFrame())
    monkeypatch.setattr(df_mod, "get_deposit", lambda env: {"total_eval": 5})
    assert b.account().qty == {}


def test_kis_broker_quote_buyable_pending_cancel(monkeypatch):
    from strategy_builder.core import data_fetcher as df_mod

    b = ar.KisAllocBroker("demo", _Exec(pd.DataFrame()))
    monkeypatch.setattr(df_mod, "get_orderbook", lambda c, env: {"bid_prices": [99_995], "ask_prices": [100_005],
                                                                 "current_price": 100_000})
    assert b.quote(A) == ar.Quote(99_995, 100_005, 100_000)
    monkeypatch.setattr(df_mod, "get_orderbook", lambda c, env: {})
    assert b.quote(A) is None
    monkeypatch.setattr(df_mod, "get_buyable_amount", lambda c, p, env: {"amount": 123, "quantity": 0})
    assert b.buyable(A, 1) == 123
    rows = pd.DataFrame({"order_no": ["1"], "org_no": ["9"], "stock_code": [A], "order_type": ["현금매수"],
                         "unfilled_qty": [2]})
    monkeypatch.setattr(df_mod, "get_pending_orders", lambda env: (rows, True))
    assert b.pending() == [ar.Pending("1", "9", A, "BUY", 2)]
    monkeypatch.setattr(df_mod, "get_pending_orders", lambda env: (pd.DataFrame(), True))
    assert b.pending() == []
    monkeypatch.setattr(df_mod, "get_pending_orders", lambda env: (pd.DataFrame(), False))
    assert b.pending() is None
    seen = []
    monkeypatch.setattr(df_mod, "cancel_order",
                        lambda no, code, qty, org, env: seen.append((no, qty, org)) or {"success": True})
    assert b.cancel(ar.Pending("1", "9", A, "BUY", 2)) is True and seen == [("1", 2, "9")]


def test_kis_broker_place_limit_and_uncertain():
    from strategy_builder.core.signal import Action

    ok = _Exec(pd.DataFrame([{"ODNO": "0000123", "KRX_FWDG_ORD_ORGNO": "9"}]))
    b = ar.KisAllocBroker("demo", ok)
    p = b.place(A, "BUY", 2, 100_005, "KODEX 200")
    s = ok.signals[0]
    assert p == ar.Placed(True, False, "0000123", "")
    assert (s.action, s.quantity, s.target_price, s.is_strong(), ok.verify[0]) == (Action.BUY, 2, 100_005, False, False)
    timeout = pd.DataFrame()
    timeout.attrs.update(error_code="", error_msg="read timeout", uncertain=True)
    assert ar.KisAllocBroker("demo", _Exec(timeout)).place(A, "SELL", 1, 1, "x").uncertain is True
    rejected = pd.DataFrame()
    rejected.attrs.update(error_code="APBK0013", error_msg="잔고 부족")
    p = ar.KisAllocBroker("demo", _Exec(rejected)).place(A, "SELL", 1, 1, "x")
    assert (p.ok, p.uncertain) == (False, False) and "APBK0013" in p.error
    ex = _Exec(pd.DataFrame())
    ar.KisAllocBroker("demo", ex).halt_buys()
    assert ex.halt_buys is True


# ---------------------------------------------------------------------------- 추세 순환 rotation (설계 2026-11-20 §2)

ROT = AllocParams(assets=(A, B, G), signal="rotation")
ROT_DRIFT = {A: 0.002, B: 0.0015, G: 0.0005}  # 같은 잡음(시드 = n·end)에 추세만 달라 blend 순위는 늘 A > B > G
ROT_PRICES = {A: 76_210, B: 71_455, G: 19_815}  # 100만원 50/50 → A 6주(매도1 76,215 → 3+3), B 7주(71,460 → 4+3)
PLAN_TIME = TODAY.replace(hour=9, minute=1)


def _rot_closes(n: int = 300, end: str = "2026-10-21") -> Dict[str, pd.Series]:
    """위험자산 A·B·G 일봉 (blend 순위 A > B > G)."""
    return {c: _series(n=n, end=end, drift=d) for c, d in ROT_DRIFT.items()}


def _rot_plan(weights: Dict[str, float], signal: str = "rotation") -> ar.Plan:
    """위험자산 A·B·G 계획 (재조정은 계획 비중을 다시 검사하지 않는다)."""
    return ar.Plan(day="2026-10-22", weights=dict(weights), scores={c: 0.0 for c in weights}, signals={},
                   names=dict(NAMES), last_bar="2026-10-21", signal=signal)


def _watch_split(fake: FakeBroker, r: ar.AllocRunner) -> List[bool]:
    """주문을 낼 때마다 실행기의 split_buys 를 모은다 (주문 라운드가 본 모드)."""
    seen: List[bool] = []
    real = fake.place

    def place(code: str, side: str, qty: int, price: int, name: str) -> ar.Placed:
        """그때의 split_buys 를 남기고 원래 주문."""
        seen.append(r.split_buys)
        return real(code, side, qty, price, name)
    fake.place = place
    return seen


def _rot_rebalance(fake: FakeBroker, tmp_path, weights: Dict[str, float], *, signal: str = "rotation",
                   max_order: int = 300_000) -> dict:
    """signal 모드(위험자산 A·B·G) 실행기로 실주문 재조정 한 번 (1회 주문 상한 max_order).

    주문 라운드가 보는 나눠 사기(`split_buys`)는 실행하는 계획의 모드이고, 재조정 밖은 추세 규칙(끔)이다.
    """
    r = _runner(fake, Clock(), tmp_path, params=AllocParams(assets=(A, B, G), signal=signal),
                limits=AllocLimits(dry_run=False, max_order_amount=max_order))
    seen = _watch_split(fake, r)
    res = r.rebalance(_rot_plan(weights, signal))
    assert set(seen) <= {signal == "rotation"} and r.split_buys is False
    return res


def _buys(fake: FakeBroker, code: str) -> List[int]:
    """그 종목에 보낸 매수 주문 수량 (보낸 순서)."""
    return [p[2] for p in fake.placed() if p[0] == code and p[1] == "BUY"]


def test_rotation_plan_records_decision_and_momentum(tmp_path):
    """10/22 아침 계획은 9/30 월말 결정(상위 2개 50%씩) - 결정일·모멘텀(결정일 값)·순위를 기록·화면·이벤트에 남긴다."""
    fake = FakeBroker({}, 1_000_000, ROT_PRICES)
    fake.closes = _rot_closes()
    w = DailyJsonlWriter(tmp_path / "logs", "alloc", 0)
    plan = _runner(fake, Clock(PLAN_TIME), tmp_path, params=ROT, writer=w).make_plan()
    w.close()
    assert plan is not None
    assert (plan.signal, plan.decided_on, plan.last_bar) == ("rotation", "2026-09-30", "2026-10-21")
    assert plan.weights == {A: 0.5, B: 0.5, G: 0.0}  # 종목당 1/2 - 추세 모드 상한 1/3 이 아니라 rotation 상한
    assert plan.rank == {A: 1, B: 2, G: 3} and plan.signals == {}
    assert set(plan.momentum[A]) == {"m63", "m126", "m252", "blend"}
    assert plan.scores == {c: plan.momentum[c]["blend"] for c in (A, B, G)}
    s = fake.closes[A]
    at = s.index.get_loc(pd.Timestamp("2026-09-30"))
    assert plan.momentum[A]["m63"] == round(float(s.iloc[at] / s.iloc[at - 63] - 1), 4)  # 마지막 봉이 아니라 결정일 값
    row = next(x for x in _alloc_rows(tmp_path) if x["kind"] == "plan")
    assert (row["signal"], row["decided_on"], row["rank"]) == ("rotation", "2026-09-30", {A: 1, B: 2, G: 3})
    assert row["momentum"][B] == plan.momentum[B] and row["params"]["signal"] == "rotation"
    assert set(row["close"]) == set(row["sma120"]) == {A, B, G}  # rotation 도 종가·120일선을 남긴다
    snap = BOT_STATE.snapshot()
    assert snap["alloc"]["plan"]["decided_on"] == "2026-09-30" and snap["alloc"]["signal"] == "rotation"
    assert snap["events"][0]["message"] == ("자산배분 계획 (rotation, 2026-10-21 종가 · 결정 2026-09-30): "
                                            "KODEX 200 50%, TIGER 미국나스닥100 50%, KODEX 골드선물(H) 0%")


def test_rotation_plan_first_day_after_month_end(tmp_path):
    """10/30(금) 종가까지로 11/2(월) 아침 계획: 오늘이 다른 달이라 마지막 봉이 월말 - 그 종가로 새로 결정한다.

    10월에 골드가 날마다 2% 오르면 9/30 선택 {A,B} 가 10/30 에 {A,G} 로 바뀌어 이벤트에 교체를 붙인다 (같으면 안 붙인다).
    교체 문구는 그달 모든 계획에 붙는다 - 다음 날(11/3, 결정일 ≠ 마지막 봉)도 같은 결정이라 또 붙인다 (2026-11-21 최종 검토:
    예전에는 그달 첫 계획에서만 붙여 첫 거래일을 놓치면 교체가 이벤트에 보이지 않았다).
    """
    def plan_on(closes: Dict[str, pd.Series], day: datetime = datetime(2026, 11, 2, 9, 1)) -> Tuple[ar.Plan, str]:
        """day 아침 계획과 그 이벤트 문구."""
        fake = FakeBroker({}, 1_000_000, ROT_PRICES)
        fake.closes = closes
        plan = _runner(fake, Clock(day), tmp_path, params=ROT).make_plan()
        assert plan is not None
        return plan, BOT_STATE.snapshot()["events"][0]["message"]

    closes = _rot_closes(end="2026-10-30")
    plan, msg = plan_on(closes)
    assert (plan.decided_on, plan.weights) == ("2026-10-30", {A: 0.5, B: 0.5, G: 0.0}) and "교체" not in msg
    gold = closes[G]
    closes[G] = gold * 1.02 ** (gold.index >= pd.Timestamp("2026-10-01")).cumsum()  # 10월 거래일마다 2% 복리
    plan, msg = plan_on(closes)
    assert (plan.decided_on, plan.last_bar) == ("2026-10-30", "2026-10-30")
    assert plan.weights == {A: 0.5, B: 0.0, G: 0.5} and plan.weights[G] == 0.5 and plan.rank[G] == 1
    assert msg == ("자산배분 계획 (rotation, 2026-10-30 종가 · 결정 2026-10-30): KODEX 200 50%, TIGER 미국나스닥100 0%, "
                   "KODEX 골드선물(H) 50% · 이번 달 교체: KODEX 200, TIGER 미국나스닥100 → KODEX 200, KODEX 골드선물(H)")
    assert "이번 달 교체" in msg
    nov2 = pd.Timestamp("2026-11-02")
    plan, msg = plan_on({c: pd.concat([s, pd.Series([s.iloc[-1] * 1.001], index=[nov2])]) for c, s in closes.items()},
                        datetime(2026, 11, 3, 9, 1))
    assert (plan.decided_on, plan.last_bar, plan.weights) == ("2026-10-30", "2026-11-02", {A: 0.5, B: 0.0, G: 0.5})
    assert msg.startswith("자산배분 계획 (rotation, 2026-11-02 종가 · 결정 2026-10-30): ")
    assert msg.endswith(" · 이번 달 교체: KODEX 200, TIGER 미국나스닥100 → KODEX 200, KODEX 골드선물(H)")


def _rot_plan_on(tmp_path, closes: Dict[str, pd.Series], day: datetime) -> Tuple[ar.Plan, str]:
    """day 아침 rotation 계획(위험자산 A·B·G)과 그 계획 이벤트 문구."""
    fake = FakeBroker({}, 1_000_000, ROT_PRICES)
    fake.closes = closes
    plan = _runner(fake, Clock(day), tmp_path, params=ROT).make_plan()
    assert plan is not None
    return plan, BOT_STATE.snapshot()["events"][0]["message"]


def test_rotation_swap_note_on_mid_month_plan(tmp_path):
    """'이번 달 교체'는 그달 첫 계획만이 아니라 그달 모든 계획에 붙는다 (2026-11-21 최종 검토 - 첫 거래일을 놓쳐도 보이게).

    11/5(목) 아침 계획은 결정일(10/30)이 3봉 전이어도, 10월에 골드가 날마다 2% 올라 9/30 선택 {A,B} 가 {A,G} 로 바뀌었으면 붙인다.
    """
    closes = _rot_closes(end="2026-11-04")
    gold = closes[G]
    october = (gold.index >= pd.Timestamp("2026-10-01")) & (gold.index <= pd.Timestamp("2026-10-30"))
    closes[G] = gold * 1.02 ** october.cumsum()  # 10월 거래일마다 2% 복리, 11월은 그대로
    plan, msg = _rot_plan_on(tmp_path, closes, datetime(2026, 11, 5, 9, 1))
    assert (plan.decided_on, plan.last_bar, plan.weights) == ("2026-10-30", "2026-11-04", {A: 0.5, B: 0.0, G: 0.5})
    assert msg == ("자산배분 계획 (rotation, 2026-11-04 종가 · 결정 2026-10-30): KODEX 200 50%, TIGER 미국나스닥100 0%, "
                   "KODEX 골드선물(H) 50% · 이번 달 교체: KODEX 200, TIGER 미국나스닥100 → KODEX 200, KODEX 골드선물(H)")


def test_rotation_swap_note_absent_for_same_picks_or_first_decision(tmp_path):
    """지난 월말과 같은 선택이면(월 중간 계획도) 교체를 붙이지 않고, 첫 결정(지난 월말은 일봉이 모자라 결정 없음)에도 붙이지 않는다."""
    closes = _rot_closes(end="2026-11-04")
    assert rotation_pick(pd.DataFrame(closes), [A, B, G], next_day=date(2026, 11, 5)).previous == (A, B)  # 9/30 도 같은 선택
    plan, msg = _rot_plan_on(tmp_path, closes, datetime(2026, 11, 5, 9, 1))
    assert (plan.decided_on, plan.weights) == ("2026-10-30", {A: 0.5, B: 0.5, G: 0.0}) and "교체" not in msg
    closes = _rot_closes(n=270)  # 9/30 이 252일 수익률을 낼 수 있는 첫 월말 - 8/31 결정은 무효
    assert rotation_pick(pd.DataFrame(closes), [A, B, G], next_day=PLAN_TIME.date()).previous == ()
    plan, msg = _rot_plan_on(tmp_path, closes, PLAN_TIME)
    assert (plan.decided_on, plan.weights) == ("2026-09-30", {A: 0.5, B: 0.5, G: 0.0}) and "교체" not in msg


@pytest.mark.parametrize("short", [(A, B, G), (G,)], ids=["all_short", "new_etf"])
def test_rotation_plan_holds_when_momentum_not_ready(tmp_path, short):
    """결정일(9/30)에 252일 수익률을 낼 일봉이 모자라면 보류 - 아무것도 사지 않는다.

    new_etf: A·B 는 300봉이고 새로 상장한 G 만 200봉이어도 계획은 공통 날짜(dropna)만 쓰므로 계산 구간 전체가 200봉이다.
    """
    fake = FakeBroker({}, 1_000_000, ROT_PRICES)
    fake.closes = {c: _series(n=200 if c in short else 300, drift=d) for c, d in ROT_DRIFT.items()}
    w = DailyJsonlWriter(tmp_path / "logs", "alloc", 0)
    assert _runner(fake, Clock(PLAN_TIME), tmp_path, params=ROT, writer=w).make_plan() is None
    w.close()
    rows = _alloc_rows(tmp_path)
    assert [x["kind"] for x in rows] == ["plan_failed"]
    assert "모멘텀 준비 전" in rows[0]["reason"]
    assert rows[0]["reason"] == "모멘텀 준비 전 - 일봉 부족 (결정일 2026-09-30)"
    snap = BOT_STATE.snapshot()
    assert snap["events"][0]["message"] == "자산배분 계획 보류 - 모멘텀 준비 전 - 일봉 부족 (결정일 2026-09-30)"
    assert "plan" not in snap["alloc"]


def test_rotation_plan_holds_without_month_end(tmp_path):
    """일봉이 이번 달(10/1~10/21)에만 있으면 월말 결정이 없어 보류."""
    fake = FakeBroker({}, 1_000_000, ROT_PRICES)
    fake.closes = _rot_closes(n=15)
    assert _runner(fake, Clock(PLAN_TIME), tmp_path, params=ROT).make_plan() is None
    assert BOT_STATE.snapshot()["events"][0]["message"] == "자산배분 계획 보류 - 모멘텀 준비 전 - 일봉 부족 (월말 결정 없음)"


def test_rotation_plan_rejects_weight_above_half(tmp_path, monkeypatch):
    """rotation 비중 검사는 종목당 1/2 (check_weights cap=max_share) - 넘으면 보류 (추세 모드 검사 문구 1/N 이 아니다)."""
    fake = FakeBroker({}, 1_000_000, ROT_PRICES)
    fake.closes = _rot_closes()
    monkeypatch.setattr(ar, "target_weights",
                        lambda px, p, next_day=None: pd.DataFrame({A: [0.6], B: [0.4], G: [0.0]}))
    assert _runner(fake, Clock(PLAN_TIME), tmp_path, params=ROT).make_plan() is None
    msg = BOT_STATE.snapshot()["events"][0]["message"]
    assert msg.startswith("자산배분 계획 보류 - 목표 비중 이상: 자산 비중이 상한 0.5000 을 넘음")


def test_trend_plan_records_signal_and_keeps_event_text(tmp_path):
    """추세 모드 계획도 signal 을 채운다 (결정일·모멘텀·순위는 빈 값) - 이벤트 문구는 예전 그대로 (결정·교체 없음)."""
    fake = FakeBroker({}, 1_000_000, {A: 100_000, B: 100_000})
    fake.closes = {A: _series(), B: _series()}
    w = DailyJsonlWriter(tmp_path / "logs", "alloc", 0)
    plan = _runner(fake, Clock(PLAN_TIME), tmp_path, writer=w).make_plan()
    w.close()
    assert plan is not None and (plan.signal, plan.decided_on, plan.momentum, plan.rank) == ("ma120", None, {}, {})
    assert plan.signals == {A: {"ma120": 1}, B: {"ma120": 1}} and plan.weights[A] > 0
    row = next(x for x in _alloc_rows(tmp_path) if x["kind"] == "plan")
    assert (row["signal"], row["decided_on"], row["momentum"], row["rank"]) == ("ma120", None, {}, {})
    assert BOT_STATE.snapshot()["events"][0]["message"] == (
        f"자산배분 계획 (ma120, 2026-10-21 종가): KODEX 200 {plan.weights[A]:.0%}, "
        f"TIGER 미국나스닥100 {plan.weights[B]:.0%}")


def test_rotation_rebalance_buys_all_same_day_in_chunks(tmp_path):
    """rotation 은 매수도 1회 상한(30만원) 이하 여러 주문으로 나눠 그날 다 산다 - '나머지는 다음 날' 없음."""
    fake = FakeBroker({}, 1_000_000, ROT_PRICES)
    res = _rot_rebalance(fake, tmp_path, {A: 0.5, B: 0.5, G: 0.0})
    assert _buys(fake, A) == [3, 3] and _buys(fake, B) == [4, 3] and _buys(fake, G) == []
    assert all(qty * price <= 300_000 for _, _, qty, price in fake.placed())  # 주문 하나는 상한 이하
    assert res["orders"] == [{"code": A, "side": "BUY", "qty": 6}, {"code": B, "side": "BUY", "qty": 7}]
    assert res["status"] == "done" and fake.qty == {A: 6, B: 7} and res["notes"] == {}
    assert "나머지는 다음 날" not in json.dumps(res, ensure_ascii=False)


def test_rotation_split_buy_stops_after_uncertain_chunk(tmp_path):
    """나눠 사기 중 결과 불명 조각이 나오면 그 종목의 남은 조각은 보내지 않고, 확인·취소한 뒤 그날 그 종목은 막는다 (두 배 매수 방지)."""
    fake = FakeBroker({}, 1_000_000, ROT_PRICES)
    fake.uncertain_codes = {A}
    res = _rot_rebalance(fake, tmp_path, {A: 0.5, B: 0.5, G: 0.0})
    assert _buys(fake, A) == [3] and _buys(fake, B) == [4, 3]
    assert fake.qty.get(A, 0) == 0 and not fake.orders  # 늦게 접수된 조각은 취소
    assert res["status"] == "partial" and res["buy"]["left"] == {A: 6}


def test_rotation_split_buy_blocks_share_above_cap(tmp_path):
    """1주가 1회 상한보다 비싸면 나눠 사기도 사지 않는다 (위험을 늘리는 주문).

    계획 호가로 넘으면 주문 목록에서 빼고(`_apply_caps` - dry run 과 같은 판단), 주문 직전 호가가 올라 넘으면 주문 라운드가
    막는다 (`_place_round` 두 번째 검사) - 문구는 같다.
    """
    fake = FakeBroker({}, 1_000_000, ROT_PRICES)
    res = _rot_rebalance(fake, tmp_path, {A: 0.5, B: 0.5, G: 0.0}, max_order=50_000)
    assert _buys(fake, A) == [] and fake.placed() == [] and res["orders"] == []
    assert "1회 주문 상한" in res["notes"][A]
    assert res["notes"] == {A: "1주 가격 76,215원 > 1회 주문 상한 50,000원", B: "1주 가격 71,460원 > 1회 주문 상한 50,000원"}
    assert res["status"] == "partial"
    fake = FakeBroker({}, 1_000_000, ROT_PRICES)
    real_quote = fake.quote

    def quote_rises(code: str) -> Optional[ar.Quote]:
        """재조정의 첫 호가 뒤(주문 라운드부터) A 가 80,000원으로 오른다."""
        if code == A and A in fake.quoted:
            fake.prices[A] = 80_000
        return real_quote(code)
    fake.quote = quote_rises
    res = _rot_rebalance(fake, tmp_path, {A: 0.5, B: 0.5, G: 0.0}, max_order=78_000)
    assert res["orders"][0] == {"code": A, "side": "BUY", "qty": 6} and _buys(fake, A) == []
    assert res["buy"]["notes"][A] == "1주 가격 80,005원 > 1회 주문 상한 78,000원" and _buys(fake, B) == [1] * 7


def test_trend_buy_still_capped_to_next_day(tmp_path):
    """추세 모드(ma120)는 그대로 - 같은 계좌·계획이어도 매수는 한 주문(1회 상한)으로 줄이고 나머지는 다음 날 (회귀)."""
    fake = FakeBroker({}, 1_000_000, ROT_PRICES)
    res = _rot_rebalance(fake, tmp_path, {A: 0.5, B: 0.5, G: 0.0}, signal="ma120")
    assert _buys(fake, A) == [3] and _buys(fake, B) == [4]
    assert "나머지는 다음 날" in res["notes"][A]
    assert res["notes"] == {A: "1회 주문 상한 300,000원 - 6주 → 3주 (나머지는 다음 날)",
                            B: "1회 주문 상한 300,000원 - 7주 → 4주 (나머지는 다음 날)"}
    assert res["status"] == "partial" and fake.qty == {A: 3, B: 4}


def test_rotation_bearish_stance_stays_invested(tmp_path):
    """약세 스탠스(미국 시장 -2)에도 rotation 은 현금을 만들지 않는다 - 줄인 몫을 고른 두 종목에 되돌려 합 1, 검사 실패 없음.

    아침 계획 미리보기와 재조정이 같은 조정을 보인다. 같은 스탠스라도 추세 모드는 지금처럼 현금이 남는다 (회귀).
    """
    view = _view({"us_market": -2.0})
    prices = {A: P, B: P, G: P}
    fake = FakeBroker({}, 1_000_000, prices)
    fake.closes = _rot_closes()
    r = _runner(fake, Clock(PLAN_TIME), tmp_path, params=ROT, stance=lambda: view, limits=AllocLimits(dry_run=True))
    plan = r.make_plan()
    assert plan is not None and plan.weights == {A: 0.5, B: 0.5, G: 0.0}
    res = r.rebalance(plan)
    assert abs(sum(res["weights"].values()) - 1) < 1e-6 and res["weights"] == {A: 0.51, B: 0.49, G: 0.0}
    tilt = "KODEX 200 +1.0%p, TIGER 미국나스닥100 -1.0%p"
    assert res["news"] == {"status": "active", "reason": "", "created_at": CREATED, "tilt": tilt}
    assert not any("비중 검사 실패" in m for m in _news_events())
    assert not any(e["kind"] == "error" for e in BOT_STATE.snapshot()["events"])
    plan_msg = next(e["message"] for e in BOT_STATE.snapshot()["events"] if e["message"].startswith("자산배분 계획"))
    assert plan_msg.endswith(" · 뉴스 스탠스 반영 시: " + tilt)
    trend = _runner(FakeBroker({}, 1_000_000, prices), Clock(), tmp_path, params=AllocParams(assets=(A, B, G)),
                    stance=lambda: view, limits=AllocLimits(dry_run=True))
    res = trend.rebalance(_rot_plan({A: 0.25, B: 0.25, G: 0.0}, "ma120"))
    assert res["weights"] == {A: 0.23, B: 0.21, G: 0.0} and sum(res["weights"].values()) < 1


def test_rotation_single_swap_day_sells_and_buys_in_chunks(tmp_path):
    """한 종목만 바뀌는 달(가장 흔한 순환) {A,B} → {A,G}: 빠진 B 를 나눠 팔고 새 G 를 나눠 사 그날 끝낸다 - 남는 A 는 주문 없음.

    매도 B 500,150원 + 매수 G 495,500원 = 예산의 99.6% 라 기본 총 매매 한도(100%) 안이다. 남는 A 가 1주라도 어긋나 있으면
    그 주문까지 한도를 넘어 G 는 남은 한도만큼만 산다 (나머지는 다음 날 - 폭이 넘는 동안 이어서 산다).
    """
    fake = FakeBroker({A: 6, B: 7}, 42_555, ROT_PRICES)  # 총평가 100만 = A 457,260 + B 500,185 + 예수금 42,555 (목표 그대로)
    res = _rot_rebalance(fake, tmp_path, {A: 0.5, B: 0.0, G: 0.5})
    assert res["orders"] == [{"code": B, "side": "SELL", "qty": 7}, {"code": G, "side": "BUY", "qty": 25}]
    assert [p for p in fake.placed() if p[1] == "SELL"] == [(B, "SELL", 4, 71_450), (B, "SELL", 3, 71_450)]
    assert _buys(fake, G) == [15, 10] and not [p for p in fake.placed() if p[0] == A]  # 1회 상한 30만원 ÷ 매도1 19,820원
    assert res["status"] == "done" and res["notes"] == {} and fake.qty == {A: 6, B: 0, G: 25}
    fake = FakeBroker({A: 5, B: 7}, 118_765, ROT_PRICES)  # A 가 목표(6주)보다 1주 적다 - 총평가 100만 그대로
    res = _rot_rebalance(fake, tmp_path, {A: 0.5, B: 0.0, G: 0.5})
    assert res["orders"] == [{"code": B, "side": "SELL", "qty": 7}, {"code": A, "side": "BUY", "qty": 1},
                             {"code": G, "side": "BUY", "qty": 21}]
    assert "총 매매 한도" in res["notes"][G]
    assert res["notes"] == {G: "총 매매 한도(예산의 100%) - 25주 → 21주 (나머지는 다음 날)"}
    assert _buys(fake, A) == [1] and _buys(fake, G) == [15, 6]
    assert res["status"] == "partial" and fake.qty == {A: 6, B: 0, G: 21}


def test_rotation_mid_month_rebalance_follows_band(tmp_path):
    """월 중간(결정 그대로) 재조정은 폭 5%p 규칙 그대로 (예산 1000만원, 1주 = 1%p).

    가격이 움직여 두 종목이 56/44 로 벌어지면 무거운 쪽을 나눠 팔고 가벼운 쪽을 나눠 사 50/50 으로 되돌린다. 53/47 이면 폭 안이라
    주문하지 않는다.
    """
    prices = {A: 100_000, B: 100_000, G: 100_000}
    lim = AllocLimits(dry_run=False, budget=10_000_000)
    plan = _rot_plan({A: 0.5, B: 0.5, G: 0.0})
    fake = FakeBroker({A: 56, B: 44}, 50_000, prices)  # 예산 1000만 기준 A 56%·B 44% (예수금 5만원은 예산 밖)
    res = _runner(fake, Clock(), tmp_path, params=ROT, limits=lim).rebalance(plan)
    assert res["orders"] == [{"code": A, "side": "SELL", "qty": 6}, {"code": B, "side": "BUY", "qty": 6}]
    assert [p[2] for p in fake.placed() if p[1] == "SELL"] == [3, 3] and _buys(fake, B) == [2, 2, 2]  # 30만원 이하씩
    assert res["status"] == "done" and fake.qty == {A: 50, B: 50}
    fake = FakeBroker({A: 53, B: 47}, 50_000, prices)
    res = _runner(fake, Clock(), tmp_path, params=ROT, limits=lim).rebalance(plan)
    assert res["status"] == "none" and res["target"] == {A: 50, B: 50, G: 0} and fake.placed() == []


def test_rotation_total_trade_cap_still_applies(tmp_path):
    """총 매매 한도는 rotation 에서도 그대로: 한도를 예산의 60% 로 낮추면 한 종목을 바꾸는 날 매도(B 50%)가 한도를 거의 다 써서
    새 종목 G 는 남은 한도만큼만 산다 (나머지는 다음 날)."""
    fake = FakeBroker({A: 6, B: 7}, 42_555, ROT_PRICES)  # 총평가 100만 = A 457,260 + B 500,185 + 예수금 42,555
    lim = AllocLimits(dry_run=False, max_trade_pct=60)
    res = _runner(fake, Clock(), tmp_path, params=ROT, limits=lim).rebalance(_rot_plan({A: 0.5, B: 0.0, G: 0.5}))
    assert [p for p in fake.placed() if p[1] == "SELL"] == [(B, "SELL", 4, 71_450), (B, "SELL", 3, 71_450)]
    assert _buys(fake, G) == [5]  # 남은 한도 99,850원 ÷ 매도1 19,820원
    assert "총 매매 한도" in res["notes"][G]
    assert res["notes"] == {G: "총 매매 한도(예산의 60%) - 25주 → 5주 (나머지는 다음 날)"}
    assert res["status"] == "partial" and fake.qty == {A: 6, B: 0, G: 5}


# ---- 재조정은 실행하는 계획의 모드를 따른다 - 장중 설정 변경은 다음 계획부터 (설계 2026-11-20 §5) -----------------------


def test_mode_switched_after_trend_plan_executes_trend_rules(tmp_path):
    """아침 ma120 계획 뒤 설정을 rotation 으로 바꿔도 그날 재조정은 계획의 모드(추세 규칙)다.

    스탠스(미국 시장 -2)는 현금을 남기는 추세 규칙이라 검사 실패(오류 알림)가 없고, 매수는 한 주문으로 줄이고 나머지는
    다음 날이다 - 설정을 바꾸지 않은 ma120 실행기와 비중·주문이 같다. 예전에는 늘 투자 규칙이 ma120 의 현금 몫까지 A·B 에
    되돌려 상한(1/3 + 10%p)을 넘겨 오류 이벤트를 냈고, 매수도 나눠 샀다.
    """
    view = _view({"us_market": -2.0})
    closes = {A: _series(drift=0.002), B: _series(drift=0.0015), G: _series(drift=-0.002)}  # G 는 120일선 아래

    def run(switch: bool) -> Tuple[dict, FakeBroker, List[bool]]:
        """아침 ma120 계획 → (switch 면 설정을 rotation 으로 바꿔) 15:10 재조정."""
        BOT_STATE.reset()
        fake = FakeBroker({}, 1_000_000, ROT_PRICES)
        fake.closes = closes
        r = _runner(fake, Clock(PLAN_TIME), tmp_path, params=AllocParams(assets=(A, B, G)), stance=lambda: view)
        plan = r.make_plan()
        assert plan is not None and plan.signal == "ma120" and plan.weights[A] > 0 and plan.weights[G] == 0
        if switch:
            r.params = ROT  # 세션 refresh 가 장중 설정 변경을 넣는다
        seen = _watch_split(fake, r)
        return r.rebalance(plan), fake, seen

    res, fake, seen = run(switch=True)
    assert not any("비중 검사 실패" in m for m in _news_events())
    assert not any(e["kind"] == "error" for e in BOT_STATE.snapshot()["events"])
    assert "나머지는 다음 날" in res["notes"][A] and seen and not any(seen)
    assert sum(res["weights"].values()) < 1  # 추세 규칙 - 줄인 몫은 현금
    same, same_fake, _ = run(switch=False)
    assert (res["weights"], res["target"], res["orders"], res["notes"]) == (
        same["weights"], same["target"], same["orders"], same["notes"])
    assert fake.placed() == same_fake.placed() and res["status"] == same["status"]


def test_mode_switched_after_rotation_plan_executes_rotation_rules(tmp_path):
    """반대로 아침 rotation 계획 뒤 ma120 으로 되돌려도 그날은 계획대로 rotation 규칙 - 그날 다 나눠 사고 스탠스도 늘 투자."""
    view = _view({"us_market": -2.0})
    fake = FakeBroker({}, 1_000_000, ROT_PRICES)
    fake.closes = _rot_closes()
    r = _runner(fake, Clock(PLAN_TIME), tmp_path, params=ROT, stance=lambda: view)
    plan = r.make_plan()
    assert plan is not None and plan.signal == "rotation" and plan.weights == {A: 0.5, B: 0.5, G: 0.0}
    r.params = AllocParams(assets=(A, B, G))  # 장중에 ma120 으로 되돌림 (다음 계획부터)
    seen = _watch_split(fake, r)
    res = r.rebalance(plan)
    assert abs(sum(res["weights"].values()) - 1) < 1e-6 and res["weights"] == {A: 0.51, B: 0.49, G: 0.0}
    assert _buys(fake, A) == [3, 3] and _buys(fake, B) == [4, 3] and seen and all(seen)
    assert res["status"] == "done" and "나머지는 다음 날" not in json.dumps(res, ensure_ascii=False)
    assert not any(e["kind"] == "error" for e in BOT_STATE.snapshot()["events"])
    assert r.split_buys is False  # 재조정 밖은 추세 규칙


def test_rotation_dry_run_drops_share_above_cap(tmp_path):
    """dry run 도 실주문과 같은 판단 - 나눠 사기에서 1주가 상한보다 비싼 종목은 가상 주문에서 빼고 사유를 남긴다."""
    fake = FakeBroker({}, 1_000_000, ROT_PRICES)
    w = DailyJsonlWriter(tmp_path / "logs", "alloc", 0)
    r = _runner(fake, Clock(), tmp_path, params=ROT, limits=AllocLimits(dry_run=True, max_order_amount=75_000), writer=w)
    res = r.rebalance(_rot_plan({A: 0.5, B: 0.5, G: 0.0}))
    w.close()
    dry = [(x["code"], x["side"], x["qty"]) for x in _alloc_rows(tmp_path) if x["kind"] == "dry_order"]
    assert dry == [(B, "BUY", 7)]  # A 1주 76,215원 > 상한 75,000원 - B 는 1주씩 7주문으로 그날 다 산다
    assert "1회 주문 상한" in res["notes"][A]
    assert res["notes"] == {A: "1주 가격 76,215원 > 1회 주문 상한 75,000원"}
    assert res["status"] == "dry_run" and res["orders"] == [{"code": B, "side": "BUY", "qty": 7}]
    assert fake.placed() == []
    at_cap = _runner(FakeBroker({}, 1_000_000, ROT_PRICES), Clock(), tmp_path, params=ROT,
                     limits=AllocLimits(dry_run=True, max_order_amount=76_215)).rebalance(_rot_plan({A: 0.5, B: 0.5, G: 0.0}))
    # 1주 = 상한이면 1주씩 살 수 있다 (`_place_round` 와 같은 경계) - 빼지 않는다
    assert at_cap["notes"] == {} and at_cap["orders"] == [{"code": A, "side": "BUY", "qty": 6},
                                                          {"code": B, "side": "BUY", "qty": 7}]


# ---- 정지 요청 - 15:10 재조정 중 '정지' (2026-11-21 최종 검토, 모든 모드) ----------------------------------------------


def _stoppable(fake: FakeBroker, tmp_path, stop: Callable[[], bool], params: AllocParams = ROT) -> ar.AllocRunner:
    """정지 요청 함수 stop 을 넣은 실주문 실행기 (main 은 세션의 stop_event.is_set 을 넣는다)."""
    clock = Clock()
    return ar.AllocRunner(fake, params, AllocLimits(dry_run=False), AllocState(tmp_path / "state.json"),
                          now=clock.now, sleep=clock.sleep, stop=stop)


def test_stop_during_rotation_split_buy_sends_no_more_chunks(tmp_path):
    """나눠 사기 중 정지: 첫 매수 조각을 낸 바로 뒤 정지 요청이면 남은 조각·다른 종목·재주문 라운드를 내지 않는다.

    이미 낸 조각은 30초 뒤 정리에서 미체결을 취소하고, 못 산 몫은 그대로 남긴 채 partial 로 끝낸다.
    """
    fake = FakeBroker({}, 1_000_000, ROT_PRICES, fill_ratio=0.0)  # 낸 조각이 미체결로 남는다 - 정지가 없으면 재주문할 상황
    stop = {"on": False}
    real = fake.place

    def place(code: str, side: str, qty: int, price: int, name: str) -> ar.Placed:
        """원래 주문을 내고, 매수 조각이면 그 바로 뒤 정지 요청."""
        p = real(code, side, qty, price, name)
        stop["on"] = stop["on"] or side == "BUY"
        return p
    fake.place = place
    res = _stoppable(fake, tmp_path, lambda: stop["on"]).rebalance(_rot_plan({A: 0.5, B: 0.5, G: 0.0}))
    assert fake.placed() == [(A, "BUY", 3, 76_215)]  # 첫 조각만 - A 의 둘째 조각·B·재주문 라운드 없음
    assert not fake.orders and ("cancel", "00001") in fake.calls  # 낸 조각은 정리에서 취소
    assert res["status"] == "partial" and res["buy"]["left"] == {A: 6, B: 7}


def test_stop_before_trend_rebalance_sends_sell_first_round_only(tmp_path):
    """추세 모드(ma120)도 같다 - 정지 요청 뒤 재조정은 위험을 줄이는 매도의 첫 라운드만 낸다.

    매도는 체결되지 않아도 재주문하지 않고(30초 뒤 정리에서 취소), 매수는 하나도 내지 않는다.
    """
    fake = FakeBroker({A: 8}, 200_000, {A: 100_000, B: 100_000}, fill_ratio=0.0)  # 자산 100만: A 80% → 25%, B 0 → 25%
    res = _stoppable(fake, tmp_path, lambda: True, AllocParams(assets=(A, B))).rebalance(_plan(0.25, 0.25))
    assert res["orders"] == [{"code": A, "side": "SELL", "qty": 6}, {"code": B, "side": "BUY", "qty": 2}]
    assert fake.placed() == [(A, "SELL", 3, 99_995), (A, "SELL", 3, 99_995)]  # 첫 라운드 (1회 상한 30만원씩)
    assert not fake.orders and fake.qty == {A: 8}  # 미체결 매도는 취소 - 재주문 라운드 없음
    assert res["sell"]["left"] == {A: 6} and res["buy"]["sent"] == {} and res["status"] == "partial"


def test_runner_without_stop_hook_has_no_stop_request(tmp_path):
    """정지 요청 함수 없이 만든 실행기(대시보드 '재개'의 자산 계산 등)는 정지 요청이 없다."""
    assert _runner(FakeBroker({}, 1, {}), Clock(), tmp_path).stop_requested() is False


def test_stop_does_not_interrupt_drawdown_liquidation(tmp_path):
    """낙폭 한도 청산은 정지 요청과 무관하게 재주문까지 끝까지 낸다 (2026-11-21 결정 - 보호 매도, 정지 연결 전과 같음).

    정지 요청 중 첫 매도 라운드가 체결되지 않아도 재주문 라운드로 다 팔고(수동 매도 필요 없음), 청산이 끝나면 다시 정지 요청을 본다.
    """
    fake = FakeBroker({A: 4, B: 2}, 240_000, {A: 100_000, B: 100_000}, fill_ratio=0.0)  # 자산 84만 = 고점 100만의 -16%
    real_cancel = fake.cancel

    def cancel(p: ar.Pending) -> bool:
        """첫 라운드 미체결을 취소한 뒤부터는 체결되는 시장."""
        fake.fill_ratio = 1.0
        return real_cancel(p)
    fake.cancel = cancel
    r = _stoppable(fake, tmp_path, lambda: True, AllocParams(assets=(A, B)))
    r.state.update_peak(1_000_000, "2026-10-20", r.news_enabled)
    assert r.check_drawdown() is True and r.state.halted
    assert [p[2] for p in fake.placed() if p[0] == A] == [3, 1, 3, 1]  # 첫 라운드(미체결 → 취소) + 재주문 라운드
    assert [p[2] for p in fake.placed() if p[0] == B] == [2, 2]
    assert all(p[1] == "SELL" for p in fake.placed()) and fake.qty == {A: 0, B: 0} and not fake.orders
    assert not any("수동 매도 필요" in e["message"] for e in BOT_STATE.snapshot()["events"])
    assert r.stop_requested() is True  # 청산이 끝나면 면제를 되돌린다


def test_liquidation_stop_exemption_reset_after_error(tmp_path):
    """청산이 예외로 끝나도 정지 면제를 되돌린다 (try/finally - 그 뒤 15:10 재조정은 다시 정지를 본다)."""
    fake = FakeBroker({A: 4}, 0, {A: 100_000, B: 100_000})
    r = _stoppable(fake, tmp_path, lambda: True, AllocParams(assets=(A, B)))

    def pending_fails() -> Optional[List[ar.Pending]]:
        """미체결 조회 중 예외."""
        raise RuntimeError("미체결 조회 예외")
    fake.pending = pending_fails
    with pytest.raises(RuntimeError, match="미체결 조회 예외"):
        r.liquidate()
    assert r.stop_requested() is True and fake.placed() == []
