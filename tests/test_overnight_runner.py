"""오버나잇 실행기 (runtime/overnight.py 2부: OvernightRunner·run_overnight) - 가짜 브로커·가짜 시계, KIS 호출 없음."""

from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, List, Optional

import pandas as pd
import pytest

from strategy_builder.runtime import BOT_STATE
from strategy_builder.runtime import alloc_runner as ar
from strategy_builder.runtime import overnight as on
from strategy_builder.runtime.logfiles import DailyJsonlWriter
from tests.test_alloc_runner import Clock, FakeBroker

DAY = date(2026, 10, 22)
MORNING = datetime(2026, 10, 22, 9, 1)
AFTERNOON = datetime(2026, 10, 22, 15, 12)


@pytest.fixture(autouse=True)
def _fresh_bot_state():
    """테스트마다 BOT_STATE 이벤트·스냅샷을 비운다."""
    BOT_STATE.reset()
    yield


class AvgBroker(FakeBroker):
    """계좌 평균단가도 돌려주는 가짜 브로커."""

    def __init__(self, *args: Any, avg: Optional[Dict[str, float]] = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.avg = dict(avg or {})

    def account(self) -> Optional[ar.Account]:
        acct = super().account()
        if acct is not None:
            acct.avg = dict(self.avg)
        return acct


def _closes(px: float, n: int = 150, end: str = "2026-10-21") -> pd.Series:
    """어제(DAY 전날)까지 n 거래일 같은 종가 일봉 (120일선 판단용)."""
    return pd.Series([float(px)] * n, index=pd.bdate_range(end=end, periods=n))


def _runner(broker: FakeBroker, clock: Clock, tmp_path, *, codes=("OVN",), budget=1_000_000, cap=100_000,
            dd=15.0, dry_run=False, writer: Optional[DailyJsonlWriter] = None,
            trend_px: Optional[float] = 50_000.0) -> on.OvernightRunner:
    """실행기 - trend_px 를 주면 일봉이 없는 종목에 그 값의 일봉을 깐다(지금 가격이 그보다 높으면 120일선 위)."""
    if trend_px is not None:
        for c in codes:
            broker.closes.setdefault(c, _closes(trend_px))
    lim = on.OvernightLimits(codes=tuple(codes), budget=budget, max_order_amount=cap, max_drawdown_pct=dd,
                             dry_run=dry_run, commission_pct=0.015)
    r = on.OvernightRunner(broker, lim, on.OvernightState(tmp_path / "s.json").load(), writer=writer,
                           now=clock.now, names={"OVN": "TIGER 200"})
    r.sleep = clock.sleep  # 정지로 깨는 대기 대신 가짜 시계
    return r


def _events() -> List[Dict[str, Any]]:
    return BOT_STATE.snapshot()["events"]


def _texts() -> List[str]:
    return [e["message"] for e in _events()]


def _records(tmp_path) -> List[Dict[str, Any]]:
    return [json.loads(x) for f in sorted(tmp_path.glob("overnight-*.jsonl"))
            for x in f.read_text(encoding="utf-8").splitlines()]


# -- 아침 매도 -----------------------------------------------------------------

def test_sell_all_sells_settings_and_recorded_codes_only(tmp_path):
    b = FakeBroker({"OVN": 10, "OLD": 3, "229200": 5}, cash=0, prices={"OVN": 95_000, "OLD": 50_000, "229200": 12_000})
    r = _runner(b, Clock(MORNING), tmp_path)
    r.state.record_buy("OLD", 3, 150_000)  # 설정에서 빠진 예전 종목의 기록
    res = r.sell_all()
    assert res["status"] == "done"
    assert {p[0] for p in b.placed()} == {"OVN", "OLD"} and {p[1] for p in b.placed()} == {"SELL"}
    assert b.qty["229200"] == 5 and b.qty["OVN"] == 0 and b.qty["OLD"] == 0
    assert r.state.codes() == []
    assert res["sold"] == {"OVN": 10, "OLD": 3}


def test_sell_all_pnl_goes_to_state_and_event(tmp_path):
    b = FakeBroker({"OVN": 10}, cash=0, prices={"OVN": 96_000})  # 매수1 95,995
    r = _runner(b, Clock(MORNING), tmp_path)
    r.state.record_buy("OVN", 10, 950_050)
    res = r.sell_all()
    want = on.night_pnl(950_050, 959_950, 0.015, False)
    assert res["pnl"] == pytest.approx(want) and res["proceeds"] == pytest.approx(959_950)
    assert r.state.cum_pnl == pytest.approx(want)
    assert any("오버나잇 아침 매도 TIGER 200 10주" in t and "지난밤" in t for t in _texts())
    assert BOT_STATE.snapshot()["overnight"]["cum_pnl"] == round(want)


def test_sell_all_extra_shares_use_account_avg(tmp_path):
    b = AvgBroker({"OVN": 12}, cash=0, prices={"OVN": 96_000}, avg={"OVN": 94_000.0})
    r = _runner(b, Clock(MORNING), tmp_path)
    r.state.record_buy("OVN", 10, 950_050)
    res = r.sell_all()
    assert res["pnl"] == pytest.approx(on.night_pnl(950_050 + 2 * 94_000, 12 * 95_995, 0.015, False))


def test_sell_all_taxes_taxed_codes(tmp_path):
    b = FakeBroker({"133690": 1}, cash=0, prices={"133690": 110_000})
    r = _runner(b, Clock(MORNING), tmp_path, codes=("133690",), cap=200_000)
    r.state.record_buy("133690", 1, 100_000)
    res = r.sell_all()
    assert res["pnl"] == pytest.approx(on.night_pnl(100_000, 109_995, 0.015, True))


def test_sell_all_forgets_records_missing_in_account(tmp_path):
    b = FakeBroker({}, cash=1_000_000, prices={"OVN": 95_000})
    r = _runner(b, Clock(MORNING), tmp_path, writer=DailyJsonlWriter(tmp_path, "overnight", 0))
    r.state.record_buy("OVN", 10, 950_050)
    res = r.sell_all()
    assert res["status"] == "none" and b.placed() == []
    assert r.state.codes() == [] and r.state.cum_pnl == 0.0
    assert [x["kind"] for x in _records(tmp_path)] == ["reconcile", "result"]


def test_sell_all_retry_when_account_fails(tmp_path):
    b = FakeBroker({"OVN": 10}, cash=0, prices={"OVN": 95_000})
    b.account_fail = True
    assert _runner(b, Clock(MORNING), tmp_path).sell_all()["status"] == "retry"


def test_sell_all_dry_run_records_only(tmp_path):
    b = FakeBroker({"OVN": 10}, cash=0, prices={"OVN": 95_000})
    r = _runner(b, Clock(MORNING), tmp_path, dry_run=True, writer=DailyJsonlWriter(tmp_path, "overnight", 0))
    res = r.sell_all()
    assert res["status"] == "dry_run" and b.placed() == []
    kinds = [x["kind"] for x in _records(tmp_path)]
    assert kinds == ["sell_plan", "dry_order", "result"]
    assert _records(tmp_path)[1] == {**_records(tmp_path)[1], "code": "OVN", "side": "SELL", "qty": 10, "price": 94_995}


def test_sell_all_partial_keeps_rest_and_halts_on_drawdown(tmp_path):
    b = FakeBroker({"OVN": 10}, cash=0, prices={"OVN": 84_000})  # 매수1 83,995
    r = _runner(b, Clock(MORNING), tmp_path)
    r.state.record_buy("OVN", 10, 1_000_000)
    res = r.sell_all()
    assert res["pnl"] < -160_000
    assert r.state.halted is True and "15" in r.state.halt_reason
    ev = [e for e in _events() if "오버나잇 낙폭 한도" in e["message"]]
    assert len(ev) == 1 and ev[0]["kind"] == "system"
    assert BOT_STATE.snapshot()["overnight"]["halted"] is True


def test_sell_all_partial_when_orders_do_not_fill(tmp_path):
    b = FakeBroker({"OVN": 4}, cash=0, prices={"OVN": 95_000}, fill_ratio=0.0)
    res = _runner(b, Clock(MORNING), tmp_path).sell_all()
    assert res["status"] == "partial" and res["left"] == {"OVN": 4}


def test_result_records_carry_cumulative_and_drawdown(tmp_path):
    """보고서 절이 마지막 result 줄로 누적·낙폭을 쓴다 (상태 파일을 읽지 않게)."""
    b = FakeBroker({"OVN": 10}, cash=1_000_000, prices={"OVN": 94_000})  # 매수1 93,995 → 손실
    clock = Clock(MORNING)
    r = _runner(b, clock, tmp_path, writer=DailyJsonlWriter(tmp_path, "overnight", 0))
    r.state.record_buy("OVN", 10, 950_050)
    r.state.cum_pnl = r.state.peak_pnl = 5_000.0
    pnl = r.sell_all()["pnl"]
    clock.t = AFTERNOON
    r.buy()
    sell, buy = [x for x in _records(tmp_path) if x["kind"] == "result"]
    want = {"cum_pnl": round(5_000 + pnl), "peak_pnl": 5_000,
            "drawdown": round(r.state.drawdown_pct(1_000_000), 2), "dd_limit": 15.0}
    assert {k: sell[k] for k in want} == want and {k: buy[k] for k in want} == want
    assert want["drawdown"] > 0
    assert "cum_pnl" not in r.last_sell  # 돌려주는 결과·화면 값은 그대로


# -- 15:12 매수 ----------------------------------------------------------------

def test_buy_splits_orders_under_cap(tmp_path):
    b = FakeBroker({}, cash=997_230, prices={"OVN": 95_000})  # 매도1 95,005
    r = _runner(b, Clock(AFTERNOON), tmp_path, writer=DailyJsonlWriter(tmp_path, "overnight", 0))
    res = r.buy()
    assert res["status"] == "done"
    assert b.placed() == [("OVN", "BUY", 1, 95_005)] * 10
    assert r.state.qty == {"OVN": 10} and r.state.cost["OVN"] == pytest.approx(950_050)
    assert r.state.last_buy_day == DAY.isoformat()
    assert res["bought"] == {"OVN": 10} and res["cost"] == pytest.approx(950_050)
    kinds = [x["kind"] for x in _records(tmp_path)]
    assert kinds[0] == "buy_plan" and kinds[-1] == "result" and kinds.count("order") == 10
    assert any(t.startswith("오버나잇 매수 [done]") for t in _texts())


def test_buy_unlimited_cap_when_zero(tmp_path):
    b = FakeBroker({}, cash=997_230, prices={"OVN": 95_000})
    r = _runner(b, Clock(AFTERNOON), tmp_path, cap=0)
    assert r.order_cap == 10 ** 12
    r.buy()
    assert b.placed() == [("OVN", "BUY", 10, 95_005)]


def test_buy_skips_when_halted_broken_or_done_today(tmp_path):
    b = FakeBroker({}, cash=997_230, prices={"OVN": 95_000})
    r = _runner(b, Clock(AFTERNOON), tmp_path)
    r.state.halt("낙폭", "2026-10-22T09:05:00")
    assert r.buy()["status"] == "halted" and r.buy()["status"] == "halted"
    assert len([t for t in _texts() if "낙폭 한도로 정지 중" in t]) == 1  # 60초마다 다시 불려도 알림은 한 번
    r.state.resume()
    r.state.mark_bought(DAY.isoformat())
    assert r.buy()["status"] == "done_today"
    (tmp_path / "s.json").write_text("{oops", encoding="utf-8")
    r.state = on.OvernightState(tmp_path / "s.json").load()
    assert r.buy()["status"] == "blocked"
    assert b.placed() == []


def test_buy_share_pricier_than_cap_is_noted(tmp_path):
    b = FakeBroker({}, cash=1_000_000, prices={"OVN": 120_000})  # 매도1 120,005
    r = _runner(b, Clock(AFTERNOON), tmp_path)
    res = r.buy()
    assert b.placed() == [] and res["status"] == "partial"
    assert "1회 주문 상한" in res["notes"]["OVN"]
    assert r.state.last_buy_day == DAY.isoformat()


def test_buy_retries_when_every_quote_is_missing_or_wide(tmp_path):
    b = FakeBroker({}, cash=1_000_000, prices={"OVN": 100_000})
    b.spread["OVN"] = 600  # 0.6%
    r = _runner(b, Clock(AFTERNOON), tmp_path)
    res = r.buy()
    assert res["status"] == "retry" and "스프레드" in res["notes"]["OVN"]
    assert b.placed() == [] and r.state.last_buy_day is None
    b.account_fail = True
    assert r.buy()["status"] == "retry"


def test_buy_dry_run_skips_missing_quote_and_full_codes(tmp_path):
    b = FakeBroker({"OVN": 10}, cash=500_000, prices={"OVN": 95_000, "TWO": 50_000})  # NOQ 는 호가 없음
    b.closes["TWO"] = _closes(40_000)  # TWO 도 120일선 위
    r = _runner(b, Clock(AFTERNOON), tmp_path, codes=("OVN", "TWO", "NOQ"), dry_run=True,
                writer=DailyJsonlWriter(tmp_path, "overnight", 0))
    res = r.buy()
    assert res["status"] == "dry_run" and res["notes"] == {"NOQ": "호가 없음"}
    assert res["targets"] == {"OVN": 0, "TWO": 6, "NOQ": 0}  # 예산 1/3 = 333,333 - OVN 은 이미 넘게 들고 있다
    assert [(x["code"], x["qty"]) for x in _records(tmp_path) if x["kind"] == "dry_order"] == [("TWO", 6)]


def test_buy_none_when_nothing_affordable(tmp_path):
    b = FakeBroker({}, cash=50_000, prices={"OVN": 95_000})
    r = _runner(b, Clock(AFTERNOON), tmp_path)
    assert r.buy()["status"] == "none" and b.placed() == []
    assert r.state.last_buy_day == DAY.isoformat()


def test_buy_dry_run_places_nothing(tmp_path):
    b = FakeBroker({}, cash=997_230, prices={"OVN": 95_000})
    r = _runner(b, Clock(AFTERNOON), tmp_path, dry_run=True, writer=DailyJsonlWriter(tmp_path, "overnight", 0))
    res = r.buy()
    assert res["status"] == "dry_run" and b.placed() == []
    assert [x["kind"] for x in _records(tmp_path)] == ["buy_plan", "dry_order", "result"]
    assert r.state.last_buy_day == DAY.isoformat() and r.state.qty == {}


def test_buy_stopped_midway_then_rebuy_tops_up_within_budget(tmp_path):
    clock = Clock(AFTERNOON)
    b = FakeBroker({}, cash=1_000_000, prices={"OVN": 95_000}, fill_ratio=0.5)
    r = _runner(b, clock, tmp_path, cap=0)

    def sleep(sec: float) -> None:
        clock.sleep(sec)
        r.stop()

    r.sleep = sleep
    res = r.buy()
    assert res["status"] == "stopped"
    assert b.qty["OVN"] == 5 and b.orders == {}  # 반은 체결, 나머지 미체결은 취소
    assert r.state.qty == {"OVN": 5} and r.state.last_buy_day is None
    b.fill_ratio = 1.0
    again = _runner(b, clock, tmp_path, cap=0)
    assert again.buy()["status"] == "done"
    assert b.qty["OVN"] == 10 and again.state.qty == {"OVN": 10}  # 예산 안 남은 몫만 (두 배가 아님)


def test_buy_leaves_other_codes_pending_orders(tmp_path):
    b = FakeBroker({"229200": 3}, cash=1_000_000, prices={"OVN": 95_000, "229200": 12_000}, fill_ratio=0.5)
    b.orders["99999"] = ar.Pending("99999", "org", "229200", "SELL", 3)  # 초단타의 미체결 매도
    r = _runner(b, Clock(AFTERNOON), tmp_path, cap=0)
    r.buy()
    assert "99999" in b.orders
    assert [o for o in b.orders.values() if o.code == "OVN"] == []


# -- 120일선 필터 ---------------------------------------------------------------

def _daily_calls(b: FakeBroker) -> List[tuple]:
    return [c for c in b.calls if c[0] == "daily"]


class CheckedBroker(FakeBroker):
    """매수가능 조회 실패를 None 으로 구분하는 브로커 (KisAllocBroker.buyable_checked 와 같은 모양)."""

    def __init__(self, *args: Any, fails: Optional[List[bool]] = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.fails = list(fails or [])

    def buyable_checked(self, code: str, price: int) -> Optional[int]:
        self.calls.append(("buyable", code))
        if self.fails and self.fails.pop(0):
            return None
        return self.buyable(code, price)


def test_buy_trend_off_when_price_not_above_ma(tmp_path):
    b = FakeBroker({}, cash=1_000_000, prices={"OVN": 95_000})
    r = _runner(b, Clock(AFTERNOON), tmp_path, trend_px=100_000.0)
    res = r.buy()
    assert res["status"] == "trend_off" and b.placed() == []
    assert res["trend"] == {"OVN": {"price": 95_000, "ma": pytest.approx(99_958.33), "above": False}}
    assert r.state.last_buy_day == DAY.isoformat()  # 그날 확정 - 다시 사지 않는다
    assert "오버나잇 매수 없음 - 120일선 아래 (TIGER 200 95,000원 ≤ 120일 평균 99,958원)" in _texts()


def test_buy_trend_fetch_failure_retries_and_notes_once(tmp_path):
    b = FakeBroker({}, cash=997_230, prices={"OVN": 95_000})
    r = _runner(b, Clock(AFTERNOON), tmp_path, trend_px=None)
    first, second = r.buy(), r.buy()
    assert first["status"] == second["status"] == "retry"
    assert first["notes"] == {"OVN": "일봉 조회 실패 - 120일선 판단 못 함"}
    assert len([t for t in _texts() if "일봉 조회 실패" in t]) == 1  # 60초마다 다시 불려도 이벤트는 한 번
    assert len(_daily_calls(b)) == 2 and r.state.last_buy_day is None and b.placed() == []
    b.closes["OVN"] = _closes(50_000)
    assert r.buy()["status"] == "done" and b.qty["OVN"] == 10


def test_buy_short_history_is_final_not_retry(tmp_path):
    b = FakeBroker({}, cash=997_230, prices={"OVN": 95_000})
    b.closes["OVN"] = _closes(50_000, n=100)
    r = _runner(b, Clock(AFTERNOON), tmp_path)
    res = r.buy()
    assert res["status"] == "trend_off" and b.placed() == []
    assert res["trend"]["OVN"] == {"price": 95_000, "ma": None, "above": False,
                                   "reason": "일봉 100개 < 119개 - 판단 못 함"}
    assert any("TIGER 200 일봉 100개 < 119개" in t for t in _texts())


def test_buy_stale_or_empty_daily_bars_retry(tmp_path):
    b = FakeBroker({}, cash=997_230, prices={"OVN": 95_000})
    b.closes["OVN"] = _closes(50_000, end="2026-10-09")  # 13일 전에 끝난 일봉 (STALE_DAYS 넘음)
    r = _runner(b, Clock(AFTERNOON), tmp_path)
    assert r.buy()["status"] == "retry"
    b.closes["OVN"] = pd.Series([], dtype=float)
    assert r.buy()["status"] == "retry"  # 빈 일봉도 판단 못 함
    b.closes["OVN"] = pd.Series([90_000.0], index=pd.DatetimeIndex([pd.Timestamp(DAY)]))
    assert r.buy()["status"] == "retry"  # 오늘 봉뿐이면 어제까지 종가가 없다
    assert b.placed() == []


def test_prev_closes_drops_todays_bar_and_asks_window(tmp_path):
    b = FakeBroker({}, cash=997_230, prices={"OVN": 95_000})
    today_bar = pd.Series([10_000_000.0], index=pd.DatetimeIndex([pd.Timestamp(DAY)]))
    b.closes["OVN"] = pd.concat([today_bar, _closes(50_000)])  # 순서가 섞여 와도 정렬한다
    r = _runner(b, Clock(AFTERNOON), tmp_path)
    assert r.buy()["status"] == "done"  # 오늘 봉(천만 원)이 섞였다면 120일선 아래로 봤을 것
    start = (DAY - timedelta(days=on.TREND_LOOKBACK_DAYS)).strftime("%Y%m%d")
    assert _daily_calls(b) == [("daily", "OVN", start, "20261021")]
    assert len(r._closes["OVN"][1]) == 150


def test_daily_closes_fetched_once_per_day(tmp_path):
    clock = Clock(AFTERNOON)
    b = FakeBroker({}, cash=997_230, prices={"OVN": 95_000})
    r = _runner(b, clock, tmp_path)
    assert r._prev_closes("OVN") == r._prev_closes("OVN")
    assert len(_daily_calls(b)) == 1
    clock.t = AFTERNOON + timedelta(days=1)
    r._prev_closes("OVN")
    assert len(_daily_calls(b)) == 2


def test_unknown_code_name_comes_from_daily_lookup(tmp_path):
    b = FakeBroker({"NEW1": 2}, cash=0, prices={"NEW1": 10_000})
    b.closes["NEW1"] = _closes(9_000)
    r = _runner(b, Clock(MORNING), tmp_path, codes=("NEW1",), trend_px=None)
    r.names.pop("NEW1", None)
    r.sell_all()
    assert r.names["NEW1"] == "NEW1" and len(_daily_calls(b)) == 1  # 가짜 브로커는 모르는 이름을 코드로 돌려준다
    r2 = _runner(FakeBroker({"NEW2": 2}, cash=0, prices={"NEW2": 10_000}), Clock(MORNING), tmp_path,
                 codes=("NEW2",), trend_px=None)
    assert r2.sell_all()["status"] == "done"  # 일봉 조회가 실패해도 아침 매도는 한다
    assert "NEW2" not in r2.names


def test_buy_one_code_below_ma_leaves_its_slot_in_cash(tmp_path):
    b = FakeBroker({}, cash=1_000_000, prices={"OVN": 95_000, "TWO": 50_000})
    b.closes["TWO"] = _closes(60_000)  # TWO 는 120일선 아래
    r = _runner(b, Clock(AFTERNOON), tmp_path, codes=("OVN", "TWO"))
    res = r.buy()
    assert res["status"] == "done" and res["targets"] == {"OVN": 5, "TWO": 0}  # TWO 몫(절반)은 현금
    assert b.qty == {"OVN": 5} and res["trend"]["TWO"]["above"] is False
    assert {p[0] for p in b.placed()} == {"OVN"}


def test_buy_dry_run_applies_trend_filter(tmp_path):
    b = FakeBroker({}, cash=997_230, prices={"OVN": 95_000})
    r = _runner(b, Clock(AFTERNOON), tmp_path, dry_run=True, trend_px=100_000.0)
    assert r.buy()["status"] == "trend_off" and b.placed() == []


def test_buy_guards_come_before_any_lookup(tmp_path):
    b = FakeBroker({}, cash=997_230, prices={"OVN": 95_000})
    r = _runner(b, Clock(AFTERNOON), tmp_path)
    r.enabled = False
    assert r.buy()["status"] == r.buy()["status"] == "disabled"
    assert len([t for t in _texts() if "설정에서 꺼져" in t]) == 1
    assert r.snapshot()["enabled"] is False
    r.enabled = True
    r.state.mark_bought(DAY.isoformat())
    assert r.buy()["status"] == "done_today"
    assert _daily_calls(b) == [] and b.placed() == [] and ("account",) not in b.calls


def test_buy_dry_run_notes_share_pricier_than_cap(tmp_path):
    b = FakeBroker({}, cash=1_000_000, prices={"OVN": 120_000})
    r = _runner(b, Clock(AFTERNOON), tmp_path, dry_run=True, writer=DailyJsonlWriter(tmp_path, "overnight", 0))
    res = r.buy()
    assert res["status"] == "partial" and "1회 주문 상한" in res["notes"]["OVN"]  # dry run 도 계획 때 상한을 본다
    assert [x for x in _records(tmp_path) if x["kind"] == "dry_order"] == []


def test_buy_retries_when_buyable_lookup_fails(tmp_path):
    b = CheckedBroker({}, cash=997_230, prices={"OVN": 95_000}, fails=[True])
    r = _runner(b, Clock(AFTERNOON), tmp_path)
    res = r.buy()
    assert res["status"] == "retry" and res["notes"] == {"매수가능": ar.BUYABLE_FAIL_NOTE}
    assert b.placed() == [] and r.state.last_buy_day is None
    assert r.buy()["status"] == "done" and b.qty["OVN"] == 10


def test_buy_retries_when_round_buyable_lookup_fails(tmp_path):
    b = CheckedBroker({}, cash=997_230, prices={"OVN": 95_000}, fails=[False, True])
    r = _runner(b, Clock(AFTERNOON), tmp_path)
    res = r.buy()
    assert res["status"] == "retry" and res["notes"] == {"OVN": ar.BUYABLE_FAIL_NOTE}
    assert b.placed() == [] and r.state.last_buy_day is None  # 0원(살 돈 없음)과 달리 그날 매수를 마치지 않는다


def _fail_account_after_round(r: on.OvernightRunner, b: FakeBroker, clock: Clock) -> None:
    """라운드 대기 뒤 계좌 조회가 실패하게 한다."""

    def sleep(sec: float) -> None:
        clock.sleep(sec)
        b.account_fail = True

    r.sleep = sleep


def test_unconfirmed_morning_sell_is_settled_next_try(tmp_path):
    clock = Clock(MORNING)
    b = FakeBroker({"OVN": 10}, cash=0, prices={"OVN": 96_000})
    r = _runner(b, clock, tmp_path, writer=DailyJsonlWriter(tmp_path, "overnight", 0))
    r.state.record_buy("OVN", 10, 950_050)
    _fail_account_after_round(r, b, clock)
    res = r.sell_all()
    assert res["status"] == "retry" and res["sold"] == {} and b.qty["OVN"] == 0
    assert r.state.qty == {"OVN": 10}  # 아직 정산 전 (팔렸는지 모른다)
    assert any("체결 확인 못 함" in t for t in _texts())
    b.account_fail = False
    r.sleep = clock.sleep
    n_orders = len(b.placed())
    res = r.sell_all()
    assert res["status"] == "done" and res["sold"] == {"OVN": 10} and len(b.placed()) == n_orders  # 정산만, 새 주문 없음
    assert res["pnl"] == pytest.approx(on.night_pnl(950_050, 959_950, 0.015, False))
    assert r.state.codes() == [] and r.state.cum_pnl == pytest.approx(res["pnl"])
    assert any(x["kind"] == "reconcile" and x.get("sold") == {"OVN": 10} for x in _records(tmp_path))


def test_unconfirmed_sell_unsold_is_dropped_without_pnl(tmp_path):
    clock = Clock(MORNING)
    b = FakeBroker({"OVN": 10}, cash=0, prices={"OVN": 96_000}, fill_ratio=0.0)
    r = _runner(b, clock, tmp_path)
    r.state.record_buy("OVN", 10, 950_050)
    _fail_account_after_round(r, b, clock)
    assert r.sell_all()["status"] == "retry"
    b.account_fail = False
    r.sleep = clock.sleep
    b.fill_ratio = 1.0
    res = r.sell_all()  # 그 라운드는 안 팔렸다 (정산 0) → 이번에 판다
    assert res["status"] == "done" and res["sold"] == {"OVN": 10} and r._unconfirmed == {}


def test_unconfirmed_sell_settled_before_buy_rechecks_drawdown(tmp_path):
    clock = Clock(MORNING)
    b = FakeBroker({"OVN": 10}, cash=0, prices={"OVN": 84_000})
    r = _runner(b, clock, tmp_path)
    r.state.record_buy("OVN", 10, 1_000_000)
    _fail_account_after_round(r, b, clock)
    assert r.sell_all()["status"] == "retry"
    b.account_fail = False
    r.sleep = clock.sleep
    clock.t = AFTERNOON
    n_orders = len(b.placed())
    assert r.buy()["status"] == "halted" and r.state.halted
    assert r.last_sell["sold"] == {"OVN": 10} and len(b.placed()) == n_orders
    b2 = FakeBroker({"OVN": 10}, cash=0, prices={"OVN": 96_000})
    r2 = _runner(b2, Clock(MORNING), tmp_path / "x")
    r2.state.record_buy("OVN", 10, 950_050)
    r2._unconfirmed = {"OVN": (10, 95_995, None)}  # 확인 못 한 라운드가 사실은 안 팔렸다
    r2.now = Clock(AFTERNOON).now
    assert r2.buy()["status"] == "none" and r2._unconfirmed == {}  # 정산 0 → 남은 보유가 예산을 채워 살 것 없음
    assert r2.state.qty == {"OVN": 10} and r2.state.cum_pnl == 0.0


def test_retry_after_filled_round_then_partial_next_try(tmp_path):
    clock = Clock(MORNING)
    b = FakeBroker({"OVN": 10}, cash=0, prices={"OVN": 96_000}, fill_ratio=0.5)
    r = _runner(b, clock, tmp_path, cap=0)
    r.state.record_buy("OVN", 10, 950_050)
    waits: List[float] = []

    def sleep(sec: float) -> None:
        """두 번째 라운드 뒤 계좌 조회가 실패한다 (첫 라운드 5주는 확인됨)."""
        clock.sleep(sec)
        waits.append(sec)
        if len(waits) == 2:
            b.account_fail = True

    r.sleep = sleep
    res = r.sell_all()
    assert res["status"] == "retry" and res["sold"] == {"OVN": 5} and r._unconfirmed == {"OVN": (5, 95_995, None)}
    assert any("TIGER 200 5주" in t and "계좌를 다시 조회해 확인합니다" in t for t in _texts())
    b.account_fail = False
    r.sleep = clock.sleep
    res = r.sell_all()  # 확인 못 한 라운드 2주 정산 + 남은 3주 중 2주 체결, 1주 못 팜
    assert res["status"] == "partial" and res["sold"] == {"OVN": 4} and res["left"] == {"OVN": 1}
    assert any("TIGER 200 4주" in t and "못 판 TIGER 200 1주 - 다시 시도" in t for t in _texts())
    assert r.state.qty == {"OVN": 1} and b.qty["OVN"] == 1  # 못 판 1주는 기록에 남아 다음 시도에서 판다


def test_unconfirmed_sell_settled_at_buy_then_buys(tmp_path):
    b = FakeBroker({}, cash=997_230, prices={"OVN": 95_000})
    r = _runner(b, Clock(AFTERNOON), tmp_path)
    r.state.record_buy("OVN", 10, 940_000)
    r._unconfirmed = {"OVN": (10, 95_995, None)}  # 아침 마지막 라운드가 사실은 다 팔렸다 (계좌 0주)
    res = r.buy()
    assert r.last_sell["sold"] == {"OVN": 10} and r.state.cum_pnl > 0 and not r.state.halted
    assert res["status"] == "done" and b.qty["OVN"] == 10 and r.state.qty == {"OVN": 10}


def test_daily_lookup_without_name_keeps_code(tmp_path):
    b = FakeBroker({}, cash=997_230, prices={"NEW3": 10_000})
    b.daily_closes = lambda code, start, end: ("", _closes(9_000))  # type: ignore[method-assign]
    r = _runner(b, Clock(AFTERNOON), tmp_path, codes=("NEW3",), trend_px=None)
    r.names.pop("NEW3", None)
    assert r._prev_closes("NEW3") is not None and "NEW3" not in r.names


@pytest.mark.parametrize("px,alert", [(98_000, True), (98_600, False)])
def test_night_loss_alert_is_relative_to_cost(tmp_path, px, alert):
    sent: List[tuple] = []
    BOT_STATE.set_notifier(lambda ev, notify: sent.append((ev["message"], notify)))
    try:
        b = FakeBroker({"OVN": 10}, cash=0, prices={"OVN": px})
        r = _runner(b, Clock(MORNING), tmp_path)
        r.state.record_buy("OVN", 10, 1_000_000)
        r.sell_all()
    finally:
        BOT_STATE.set_notifier(None)
    assert [n for m, n in sent if m.startswith("오버나잇 아침 매도")] == [alert]  # 원가의 2% 이상 손실만 외부 알림


def test_zero_fill_sell_noted_once_without_alert(tmp_path):
    sent: List[tuple] = []
    BOT_STATE.set_notifier(lambda ev, notify: sent.append((ev["message"], notify)))
    try:
        b = FakeBroker({"OVN": 4}, cash=0, prices={"OVN": 95_000}, fill_ratio=0.0)
        r = _runner(b, Clock(MORNING), tmp_path)
        r.state.record_buy("OVN", 4, 400_000)
        r.sell_all()
        r.sell_all()
    finally:
        BOT_STATE.set_notifier(None)
    assert [x for x in sent if "아침 매도" in x[0]] == [("오버나잇 아침 매도 체결 없음 - TIGER 200 4주 다시 시도합니다", False)]


def test_snapshot_fields(tmp_path):
    r = _runner(FakeBroker({}, cash=0, prices={}), Clock(AFTERNOON), tmp_path)
    snap = r.snapshot()
    assert set(snap) >= {"codes", "held", "cum_pnl", "peak_pnl", "drawdown", "dd_limit", "halted", "halt_reason",
                         "last_buy_day", "last_sell", "last_buy", "dry_run", "broken", "names"}
    assert snap["codes"] == ["OVN"] and snap["names"]["OVN"] == "TIGER 200" and snap["dd_limit"] == 15.0


def test_bot_state_update_overnight_snapshot_and_reset():
    BOT_STATE.update_overnight(cum_pnl=100, halted=False)
    BOT_STATE.update_overnight(halted=True)
    assert BOT_STATE.snapshot()["overnight"] == {"cum_pnl": 100, "halted": True}
    BOT_STATE.set_session("demo", "local", {"069500": "KODEX 200"}, "scalp")
    assert BOT_STATE.snapshot()["overnight"] == {}
    BOT_STATE.update_overnight(cum_pnl=1)
    BOT_STATE.reset()
    assert BOT_STATE.snapshot()["overnight"] == {}


# -- 세션 루프 (run_overnight) -------------------------------------------------

class Ticker:
    """now() 를 부를 때마다 step 초씩 가는 시계."""

    def __init__(self, start: str, step: float) -> None:
        self.t = datetime.combine(DAY, datetime.strptime(start, "%H:%M:%S").time())
        self.step = timedelta(seconds=step)

    def now(self) -> datetime:
        t = self.t
        self.t += self.step
        return t


class FakeRunner:
    """실행기 가짜 - 정해 둔 결과를 돌려주고 부른 시각을 남긴다."""

    def __init__(self, tmp_path, clock: Ticker, sells: Optional[list] = None, buys: Optional[list] = None,
                 on_sell: Optional[Callable[[], None]] = None) -> None:
        self.state = on.OvernightState(tmp_path / "s.json").load()
        self.limits = on.OvernightLimits(codes=("OVN",))
        self.names = {"OVN": "TIGER 200"}
        self.clock = clock
        self.sells = list(sells or [{"status": "done"}])
        self.buys = list(buys or [{"status": "done"}])
        self.on_sell = on_sell
        self.calls: List[tuple] = []
        self.stopped = False

    def stop(self) -> None:
        self.stopped = True

    def stop_requested(self) -> bool:
        return self.stopped

    def sell_all(self) -> Dict[str, Any]:
        self.calls.append(("sell", self.clock.t))
        if self.on_sell is not None:
            self.on_sell()
        return self.sells.pop(0) if len(self.sells) > 1 else self.sells[0]

    def buy(self) -> Dict[str, Any]:
        self.calls.append(("buy", self.clock.t))
        return self.buys.pop(0) if len(self.buys) > 1 else self.buys[0]

    def snapshot(self) -> Dict[str, Any]:
        return {"codes": ["OVN"]}

    def kinds(self) -> List[str]:
        return [c[0] for c in self.calls]


def _go(runner: Any, clock: Ticker, stop: Optional[asyncio.Event] = None, kill: Optional[asyncio.Event] = None,
        refresh: Optional[Callable[[Any], None]] = None) -> str:
    async def go() -> str:
        return await on.run_overnight(runner, stop or asyncio.Event(), kill or asyncio.Event(), now=clock.now,
                                      refresh=refresh, tick_sec=0)
    return asyncio.run(asyncio.wait_for(go(), timeout=20))


def test_run_overnight_sells_then_buys_once(tmp_path):
    clock = Ticker("09:01:00", 300)
    r = FakeRunner(tmp_path, clock)
    refreshed: List[int] = []
    assert _go(r, clock, refresh=lambda x: refreshed.append(1)) == "done"
    assert r.kinds() == ["sell", "buy"]
    assert r.calls[1][1].strftime("%H:%M") >= "15:12"
    assert refreshed
    assert BOT_STATE.snapshot()["overnight"] == {"codes": ["OVN"]}


def test_run_overnight_late_start_sells_without_alarm(tmp_path):
    clock = Ticker("09:40:00", 300)
    r = FakeRunner(tmp_path, clock)
    assert _go(r, clock) == "done"
    assert r.kinds() == ["sell", "buy"]
    assert not [t for t in _texts() if "다 팔지 못했습니다" in t]


def test_run_overnight_deadline_alarm_once(tmp_path):
    clock = Ticker("09:01:00", 60)
    r = FakeRunner(tmp_path, clock, sells=[{"status": "partial", "left": {"OVN": 3}}])
    assert _go(r, clock) == "done"
    alarms = [e for e in _events() if "09:30까지 다 팔지 못했습니다" in e["message"]]
    assert len(alarms) == 1 and alarms[0]["kind"] == "error" and "TIGER 200 3주" in alarms[0]["message"]
    sell_times = [t for k, t in r.calls if k == "sell"]
    assert len(sell_times) > 2 and all(b - a >= timedelta(seconds=on.SELL_RETRY_SEC)
                                       for a, b in zip(sell_times, sell_times[1:], strict=False))


def test_run_overnight_retry_sell_after_account_failure(tmp_path):
    clock = Ticker("09:01:00", 30)
    r = FakeRunner(tmp_path, clock, sells=[{"status": "retry"}, {"status": "done"}])
    assert _go(r, clock) == "done"
    sells = [t for k, t in r.calls if k == "sell"]
    assert len(sells) == 2 and sells[1] - sells[0] >= timedelta(seconds=on.ACCOUNT_RETRY_SEC)


def test_run_overnight_stop_and_kill_before_buy(tmp_path):
    clock = Ticker("09:01:00", 300)
    stop = asyncio.Event()
    r = FakeRunner(tmp_path, clock, on_sell=stop.set)
    assert _go(r, clock, stop=stop) == "stopped"
    assert r.kinds() == ["sell"]
    kill = asyncio.Event()
    kill.set()
    r2 = FakeRunner(tmp_path, Ticker("09:01:00", 300))
    assert _go(r2, r2.clock, kill=kill) == "kill_switch"
    assert r2.kinds() == []


def test_run_overnight_ends_when_runner_stopped(tmp_path):
    """장이 일찍 끝나 세션이 runner.stop() 만 부른 경우(정지 요청 없음) - 15:12 까지 돌지 않고 바로 끝난다."""
    clock = Ticker("09:01:00", 300)
    r = FakeRunner(tmp_path, clock)
    r.on_sell = r.stop
    assert _go(r, clock) == "stopped"
    assert r.kinds() == ["sell"]


def test_run_overnight_buy_retry_then_done(tmp_path):
    clock = Ticker("15:12:00", 10)
    r = FakeRunner(tmp_path, clock, buys=[{"status": "retry"}, {"status": "done"}])
    assert _go(r, clock) == "done"
    buys = [t for k, t in r.calls if k == "buy"]
    assert len(buys) == 2 and buys[1] - buys[0] >= timedelta(seconds=on.ACCOUNT_RETRY_SEC)
    assert "sell" not in r.kinds()  # 15:12 뒤 시작이면 아침 매도 없음 (남은 보유는 매수 목표에 포함)


def test_run_overnight_after_deadline_returns_late(tmp_path):
    clock = Ticker("15:19:00", 10)
    r = FakeRunner(tmp_path, clock)
    assert _go(r, clock) == "late"
    assert r.kinds() == []
    assert any("지나 오늘은 사지 않습니다" in t for t in _texts())


def test_run_overnight_exception_returns_error(tmp_path):
    clock = Ticker("09:01:00", 300)
    r = FakeRunner(tmp_path, clock)

    def boom() -> Dict[str, Any]:
        raise RuntimeError("boom")

    r.sell_all = boom  # type: ignore[method-assign]
    assert _go(r, clock) == "error"
    assert any(e["kind"] == "error" and "오버나잇 작업 오류" in e["message"] for e in _events())


def test_run_overnight_broken_state_event(tmp_path):
    (tmp_path / "s.json").write_text("{oops", encoding="utf-8")
    clock = Ticker("09:01:00", 300)
    r = FakeRunner(tmp_path, clock, buys=[{"status": "blocked"}])
    assert _go(r, clock) == "blocked"
    assert any("상태 파일이 깨져" in t for t in _texts())
