"""자산배분 세션 루프 (alloc_runner.run_alloc_session) - 가짜 실행기·가짜 시계."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import List, Optional, Tuple

from strategy_builder.runtime import BOT_STATE
from strategy_builder.runtime import alloc_runner as ar
from strategy_builder.runtime.alloc_state import AllocState
from strategy_builder.strategies.allocation import AllocLimits, AllocParams

DAY = datetime(2026, 10, 22)


class Market:
    """루프 한 번마다 시계를 step 초 앞으로, close 시각이 되면 장 마감."""

    def __init__(self, start: str, close: str, step: float, jump: Optional[Tuple[str, str]] = None) -> None:
        self.t = self._at(start)
        self.close = self._at(close)
        self.step = timedelta(seconds=step)
        self.first = True
        self.jump = (self._at(jump[0]), self._at(jump[1])) if jump else None  # PC 대기: 이 시각에 닿으면 깬 시각으로

    @staticmethod
    def _at(hms: str) -> datetime:
        return datetime.combine(DAY.date(), datetime.strptime(hms, "%H:%M:%S").time())

    def now(self) -> datetime:
        return self.t

    def market_open(self) -> bool:
        if not self.first:
            self.t += self.step
            if self.jump and self.t >= self.jump[0]:
                self.t, self.jump = self.jump[1], None
        self.first = False
        return self.t < self.close


class FakeRunner:
    """실행기 가짜 - 호출 시각을 기록하고 정해 둔 결과를 돌려준다."""

    def __init__(self, tmp_path, market: Market, plans: Optional[list] = None, statuses: Optional[list] = None,
                 dd: Optional[list] = None) -> None:
        self.state = AllocState(tmp_path / "s.json")
        self.params, self.limits = AllocParams(), AllocLimits()
        self.m = market
        self.plans = list(plans) if plans is not None else ["plan"]
        self.statuses = list(statuses or ["done"])
        self.dd = list(dd or [])
        self.reason: Optional[str] = None  # retry 결과에 실을 사유 (None 이면 사유 없음)
        self.calls: List[tuple] = []

    def note_outside_holdings(self) -> None:
        self.calls.append(("outside", self.m.t))

    def make_plan(self):
        self.calls.append(("plan", self.m.t))
        return self.plans.pop(0) if self.plans else "plan"

    def rebalance(self, plan):
        self.calls.append(("rebalance", self.m.t))
        status = self.statuses.pop(0) if self.statuses else "done"
        if status != "retry":
            self.state.mark_rebalanced(self.m.t.date().isoformat())
        elif self.reason:
            return {"status": status, "reason": self.reason}
        return {"status": status}

    def check_drawdown(self) -> Optional[bool]:
        self.calls.append(("dd", self.m.t))
        return self.dd.pop(0) if self.dd else False

    def end_of_day(self) -> None:
        self.calls.append(("eod", self.m.t))

    def times(self, kind: str) -> List[str]:
        return [t.strftime("%H:%M:%S") for k, t in self.calls if k == kind]


def _run(runner: FakeRunner, market: Market, stop: Optional[asyncio.Event] = None,
         kill: Optional[asyncio.Event] = None, refresh=None, on_tick=None) -> str:
    async def go() -> str:
        return await ar.run_alloc_session(runner, stop or asyncio.Event(), kill or asyncio.Event(),
                                          market_open=market.market_open, now=market.now, refresh=refresh,
                                          on_tick=on_tick, tick_sec=0)
    return asyncio.run(asyncio.wait_for(go(), timeout=10))


def _messages() -> List[str]:
    return [e["message"] for e in BOT_STATE.snapshot()["events"]]


def test_session_runs_once_at_exec_time_then_end_of_day(tmp_path):
    m = Market("15:09:56", "15:12:00", 2)
    r = FakeRunner(tmp_path, m)
    seen = []
    assert _run(r, m, refresh=lambda x: seen.append(1), on_tick=lambda: seen.append(2)) == "market_closed"
    assert r.times("rebalance") == ["15:10:00"]
    assert r.times("eod") == ["15:12:00"] and r.times("plan") == ["15:09:56"] and r.times("outside")
    assert 1 in seen and 2 in seen
    assert BOT_STATE.snapshot()["alloc"]["exec_time"] == "15:10"


def test_restart_same_day_does_not_rebalance_again(tmp_path):
    m = Market("15:11:00", "15:12:00", 2)
    r = FakeRunner(tmp_path, m)
    r.state.mark_rebalanced("2026-10-22")
    _run(r, m)
    assert r.times("rebalance") == [] and r.times("plan") == ["15:11:00"]  # 계획은 화면 표시용으로 만든다


def test_session_started_after_deadline_skips(tmp_path):
    m = Market("15:19:00", "15:19:10", 2)
    r = FakeRunner(tmp_path, m)
    _run(r, m)
    assert r.times("rebalance") == []
    assert any("재조정 시각" in x and "지나" in x for x in _messages())


def test_session_started_late_before_deadline(tmp_path):
    m = Market("15:15:00", "15:15:10", 2)
    r = FakeRunner(tmp_path, m)
    _run(r, m)
    assert r.times("rebalance") == ["15:15:00"]


def test_plan_retry_every_600s_and_error_when_never_ready(tmp_path):
    m = Market("09:01:00", "09:30:00", 300)
    r = FakeRunner(tmp_path, m, plans=[None, None, "plan"])
    _run(r, m)
    assert r.times("plan") == ["09:01:00", "09:11:00", "09:21:00"]
    m = Market("15:05:00", "15:19:30", 120)
    r = FakeRunner(tmp_path, m, plans=[None] * 10)
    _run(r, m)
    assert r.times("rebalance") == []
    errors = [e for e in BOT_STATE.snapshot()["events"] if e["kind"] == "error"]
    assert errors and "계획" in errors[0]["message"]


def test_rebalance_retry_after_60s(tmp_path):
    m = Market("15:10:00", "15:13:00", 20)
    r = FakeRunner(tmp_path, m, statuses=["retry", "done"])
    _run(r, m)
    assert r.times("rebalance") == ["15:10:00", "15:11:00"]


def test_rebalance_never_finished_is_an_error(tmp_path):
    m = Market("15:17:00", "15:19:00", 30)
    r = FakeRunner(tmp_path, m, statuses=["retry"] * 10)
    _run(r, m)
    errors = [e["message"] for e in BOT_STATE.snapshot()["events"] if e["kind"] == "error"]
    assert any("마치지 못했습니다" in x for x in errors)


def test_rebalance_never_finished_names_last_retry_reason(tmp_path):
    """마감까지 retry 로 끝나면 마지막 retry 사유로 알린다 (미체결 조회 실패를 계좌 조회 실패로 적지 않게)."""
    m = Market("15:17:00", "15:19:00", 30)
    r = FakeRunner(tmp_path, m, statuses=["retry"] * 10)
    r.reason = "미체결 조회 실패"
    _run(r, m)
    errors = [e["message"] for e in BOT_STATE.snapshot()["events"] if e["kind"] == "error"]
    assert any("마치지 못했습니다 (미체결 조회 실패 반복)" in x for x in errors)


def _notified(monkeypatch) -> List[tuple]:
    """BOT_STATE 알림기를 가짜로 - (kind, message, notify) 를 모은다."""
    seen: List[tuple] = []
    monkeypatch.setattr(BOT_STATE, "_notifier", lambda ev, notify: seen.append((ev["kind"], ev["message"], notify)))
    return seen


def test_paused_through_window_waking_before_close_is_a_notified_system_note(tmp_path, monkeypatch):
    """15:04 대기 → 15:20 깸: 재조정을 한 번도 부르지 않았으니 '계좌 조회 실패 반복' error 가 아니라 멈춤 안내 (§2-36)."""
    seen = _notified(monkeypatch)
    m = Market("15:04:00", "15:21:00", 30, jump=("15:04:30", "15:20:00"))
    r = FakeRunner(tmp_path, m)
    assert _run(r, m) == "market_closed"
    assert r.times("rebalance") == []
    notes = [(k, msg, n) for k, msg, n in seen if "멈춰" in msg]
    assert len(notes) == 1 and notes[0][0] == "system" and notes[0][2] is True
    assert "15:10~15:18" in notes[0][1]
    assert not [msg for k, msg, _ in seen if k == "error"]


def test_paused_past_close_notes_missed_rebalance_after_session(tmp_path, monkeypatch):
    """15:04 대기 → 16:06 깸(장 마감 뒤): 반복문이 곧바로 끝나도 놓친 재조정을 알린다 (§2-35, 11/20)."""
    seen = _notified(monkeypatch)
    m = Market("15:04:00", "15:30:00", 30, jump=("15:04:30", "16:06:00"))
    r = FakeRunner(tmp_path, m)
    assert _run(r, m) == "market_closed"
    assert r.times("rebalance") == [] and r.times("eod") == ["16:06:00"]
    notes = [(k, n) for k, msg, n in seen if "멈춰" in msg]
    assert notes == [("system", True)]


def test_missed_rebalance_note_once_and_not_after_done_or_stop(tmp_path, monkeypatch):
    """15:18~15:30 사이에 깨서 안내한 날은 마감 뒤 다시 알리지 않고, 마친 날·정지한 날은 알리지 않는다."""
    seen = _notified(monkeypatch)
    m = Market("15:04:00", "15:30:00", 30, jump=("15:04:30", "15:25:00"))
    _run(FakeRunner(tmp_path / "a", m), m)
    assert len([1 for _, msg, _ in seen if "멈춰" in msg]) == 1
    seen.clear()
    m = Market("15:09:00", "15:30:00", 30)
    _run(FakeRunner(tmp_path / "b", m), m)  # 15:10 에 마침
    stop = asyncio.Event()
    m = Market("15:04:00", "15:30:00", 30)
    assert _run(FakeRunner(tmp_path / "c", m), m, stop=stop, on_tick=stop.set) == "stopped"  # 첫 회에 정지 요청
    assert not [msg for _, msg, _ in seen if "재조정" in msg and ("멈춰" in msg or "못" in msg)]


def test_plan_ready_only_after_window_is_a_plan_error(tmp_path, monkeypatch):
    """계획이 마감 시각에야 만들어지면 '계좌 조회 실패 반복' 이 아니라 계획 실패로 알린다 (재조정은 한 번도 안 불림)."""
    seen = _notified(monkeypatch)
    m = Market("15:08:00", "15:19:30", 60)
    r = FakeRunner(tmp_path, m, plans=[None, "plan"])  # 15:08 실패 → 600초 뒤 15:18 성공 (마감 판단과 같은 회)
    _run(r, m)
    assert r.times("rebalance") == []
    errors = [msg for k, msg, _ in seen if k == "error"]
    assert len(errors) == 1 and "계획" in errors[0]


class _OvernightMarket(Market):
    """15:04:30 에 PC 대기 → 다음 날 09:05 깸. 장중 판단은 시각만 본다 (main.is_market_open 처럼 09:00~15:30)."""

    def market_open(self) -> bool:
        if not self.first:
            self.t += self.step
            if self.t.date() == DAY.date() and self.t >= self._at("15:04:30"):
                self.t = self._at("09:05:00") + timedelta(days=1)
        self.first = False
        return self._at("09:00:00").time() <= self.t.time() <= self._at("15:30:00").time()


def test_overnight_sleep_ends_previous_day_session(tmp_path, monkeypatch):
    """15:04 대기 → 다음 날 09:05 깸: 전날 계획·전날 날짜로 이어 가며 재조정을 매 회 되풀이하지 않고 전날 세션을 끝낸다
    (놓친 재조정 안내 → 마감 정리 → "market_closed" - 다음 날은 run_bot 이 새 세션·새 계획으로, research-log §2-41)."""
    seen = _notified(monkeypatch)
    m = _OvernightMarket("15:04:00", "15:30:00", 30)
    r = FakeRunner(tmp_path, m)
    assert _run(r, m) == "market_closed"
    assert r.times("rebalance") == []  # 다음 날 재조정은 새 세션(새 계획)이 한다
    assert [x for k, x in r.calls if k == "eod"] == [datetime(2026, 10, 23, 9, 5)]
    assert [k for k, msg, _ in seen if "멈춰" in msg] == ["system"]


def test_stop_while_waiting(tmp_path):
    m = Market("10:00:00", "11:00:00", 2)
    stop = asyncio.Event()

    async def go() -> str:
        return await ar.run_alloc_session(FakeRunner(tmp_path, m), stop, asyncio.Event(), market_open=m.market_open,
                                          now=m.now, on_tick=stop.set, tick_sec=1)
    assert asyncio.run(asyncio.wait_for(go(), timeout=10)) == "stopped"


def test_halted_state_returns_drawdown_halt(tmp_path):
    m = Market("09:01:00", "15:30:00", 2)
    r = FakeRunner(tmp_path, m)
    r.state.halt("낙폭", "2026-10-21T10:00:00")
    assert _run(r, m) == "drawdown_halt" and r.calls == []
    assert any("재개" in x for x in _messages())


def test_drawdown_check_interval_and_halt(tmp_path):
    m = Market("10:00:00", "11:00:00", 120)
    r = FakeRunner(tmp_path, m, dd=[False, False, True])
    assert _run(r, m) == "drawdown_halt"
    assert r.times("dd") == ["10:00:00", "10:10:00", "10:20:00"] and r.times("eod") == []


def test_drawdown_check_retries_after_60s_on_account_failure(tmp_path):
    """계좌 조회 실패(None)면 10분이 아니라 1분 뒤 다시 - 깬 직후·Wi-Fi 끊김 뒤 보호가 10분 늦지 않게 (research-log §2-39).

    실패가 이어지면 1분마다, 성공하면 다시 10분 간격.
    """
    m = Market("10:00:00", "10:30:00", 30)
    r = FakeRunner(tmp_path, m, dd=[None, None, False, False])
    assert _run(r, m) == "market_closed"
    assert r.times("dd") == ["10:00:00", "10:01:00", "10:02:00", "10:12:00", "10:22:00"]


def test_session_start_uses_latest_setting_before_first_read(tmp_path):
    """세션 시작 알림(첫 계좌 조회) 전에 refresh 로 최신 설정을 넣는다 - 자정에 끔으로 만든 실행기라도 세션 전에 다시 켰으면
    고점(켬으로 잼)을 조정하지 않는다 (예전: 시작 때 끔으로 한 번, 첫 루프에서 켬으로 또 한 번 - 반대 방향 고점 조정 알림 2번)."""
    from tests.test_alloc_runner import NEWS_PRICES, SAT_HELD, FakeBroker, _rebase_events, _session

    fake = FakeBroker(SAT_HELD, 400_000, NEWS_PRICES)
    AllocState(tmp_path / "state.json").update_peak(1_100_000, "2026-10-20", True)
    runner = _session(fake, tmp_path, False)  # 자정 재시작 때 설정(끔)으로 만든 실행기
    setting = {"news": True}  # 세션 시작 전에 다시 켬
    m = Market("10:00:00", "10:00:04", 2)
    assert _run(runner, m, refresh=lambda r: r.request_news_enabled(setting["news"])) == "market_closed"
    assert _rebase_events() == [] and runner.news_enabled is True
    assert runner.state.peak == 1_100_000 and runner.state.peak_news_enabled is True
    assert any(x.startswith("뉴스 위성 보유") and "PLUS K방산 10주" in x for x in _messages())
    assert not any(x.startswith("자산배분 대상 밖 보유") for x in _messages())


def test_stop_and_kill_events(tmp_path):
    m = Market("10:00:00", "11:00:00", 2)
    stop = asyncio.Event()
    stop.set()
    assert _run(FakeRunner(tmp_path, m), m, stop=stop) == "stopped"
    kill = asyncio.Event()
    kill.set()
    assert _run(FakeRunner(tmp_path, Market("10:00:00", "11:00:00", 2)), m, kill=kill) == "kill_switch"
