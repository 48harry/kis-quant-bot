"""오버나잇 main 연결 - 초단타 세션에 오버나잇 작업 붙이기·정리, 설정 반영, 보고서 절 (가짜 세션, KIS 호출 없음)."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from datetime import date, datetime
from typing import Any, List, Optional

import pytest

import main
from strategy_builder.runtime import BOT_STATE, alloc_runner, overnight
from strategy_builder.runtime.logfiles import resolve_log_dir
from tests.test_integration_session import LONG, _events, _run_session, session  # noqa: F401 (fixture)

LIMITS = overnight.OvernightLimits(codes=("102110",), budget=1_000_000, max_order_amount=100_000, dry_run=True)


class FakeWriter:
    """기록기 가짜 - 닫혔는지만 본다."""

    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


class FakeRunner:
    """오버나잇 실행기 가짜 - stop() 과 기록기 닫기를 본다."""

    def __init__(self, limits: overnight.OvernightLimits = LIMITS, order: Optional[List[str]] = None) -> None:
        self.limits = limits
        self.writer = FakeWriter()
        self.stopped = False
        self.order = order if order is not None else []

    def stop(self) -> None:
        self.stopped = True
        self.order.append("stop")


def _enable(monkeypatch, runner: Optional[FakeRunner] = None) -> FakeRunner:
    """오버나잇을 켜고 `_overnight_runner` 가 가짜 실행기를 돌려주게."""
    runner = runner or FakeRunner()
    monkeypatch.setattr(main, "OVERNIGHT_ENABLED", True)
    monkeypatch.setattr(main, "OVERNIGHT_LIMITS", LIMITS)
    monkeypatch.setattr(main, "_overnight_runner", lambda executor, watchlist: runner)
    return runner


def _texts() -> List[str]:
    return [e["message"] for e in _events()]


def test_session_starts_overnight_task_when_enabled(session, monkeypatch):  # noqa: F811
    session({"069500": LONG})
    runner = _enable(monkeypatch)
    calls: List[tuple] = []

    async def fake_run(r: Any, stop_event: asyncio.Event, kill_event: asyncio.Event, **kw: Any) -> str:
        calls.append((r, stop_event, kill_event, kw))
        return "done"

    monkeypatch.setattr(overnight, "run_overnight", fake_run)
    stop = asyncio.Event()
    assert asyncio.run(_run_session(stop)) == "market_closed"
    assert len(calls) == 1
    r, stop_event, kill_event, kw = calls[0]
    assert r is runner and stop_event is stop and kill_event is main.KILL_SWITCH_EVENT
    assert kw["now"] is main._alloc_clock and kw["refresh"] is main._overnight_refresh
    assert runner.stopped and runner.writer.closed


def test_no_overnight_when_disabled_or_not_scalp(monkeypatch):
    made: List[Any] = []
    monkeypatch.setattr(main, "_overnight_broker_factory", lambda ex: made.append(ex))
    monkeypatch.setattr(main, "OVERNIGHT_LIMITS", LIMITS)
    monkeypatch.setattr(main, "STRATEGY", "scalp")
    monkeypatch.setattr(main, "OVERNIGHT_ENABLED", False)
    assert main._overnight_runner(object(), {}) is None
    monkeypatch.setattr(main, "OVERNIGHT_ENABLED", True)
    for strategy in ("alloc", "swing_rsi"):
        monkeypatch.setattr(main, "STRATEGY", strategy)
        assert main._overnight_runner(object(), {}) is None
    monkeypatch.setattr(main, "STRATEGY", "scalp")
    monkeypatch.setattr(main, "OVERNIGHT_LIMITS", dataclasses.replace(LIMITS, codes=()))
    assert main._overnight_runner(object(), {}) is None
    assert made == []


def test_overnight_runner_built_on_shared_executor(monkeypatch):
    broker, seen = object(), []
    monkeypatch.setattr(main, "_overnight_broker_factory", lambda ex: seen.append(ex) or broker)
    monkeypatch.setattr(main, "OVERNIGHT_ENABLED", True)
    monkeypatch.setattr(main, "OVERNIGHT_LIMITS", LIMITS)
    monkeypatch.setattr(main, "STRATEGY", "scalp")
    executor = object()
    r = main._overnight_runner(executor, {"069500": "KODEX 200"})
    assert isinstance(r, overnight.OvernightRunner) and seen == [executor] and r.broker is broker
    assert r.limits is LIMITS and r.now is main._alloc_clock and r.state.broken is False
    assert r.writer.prefix == "overnight" and r.writer.log_dir == resolve_log_dir()
    r.writer.close()


def test_overnight_broker_factory_uses_overnight_reason(monkeypatch):
    monkeypatch.setattr(main, "ENV_DV", "demo")
    executor = object()
    b = main._overnight_broker_factory(executor)
    assert isinstance(b, alloc_runner.KisAllocBroker) and b.executor is executor and b.reason == "오버나잇"


def test_overnight_runner_gets_catalog_names(monkeypatch):
    monkeypatch.setattr(main, "_overnight_broker_factory", lambda ex: object())
    monkeypatch.setattr(main, "OVERNIGHT_ENABLED", True)
    monkeypatch.setattr(main, "OVERNIGHT_LIMITS", dataclasses.replace(LIMITS, codes=("466920",)))
    monkeypatch.setattr(main, "STRATEGY", "scalp")
    r = main._overnight_runner(object(), {"069500": "KODEX 200"})
    assert r.names["466920"] == "SOL 조선TOP3플러스" and r.names["102110"] == "TIGER 200"  # ETF 호가 단위·화면 이름
    r.writer.close()


def test_overlap_with_recorded_codes_disables_too(monkeypatch):
    BOT_STATE.reset()
    monkeypatch.setattr(main, "_overnight_broker_factory", lambda ex: pytest.fail("겹치면 만들지 않는다"))
    monkeypatch.setattr(main, "OVERNIGHT_ENABLED", True)
    monkeypatch.setattr(main, "STRATEGY", "scalp")
    monkeypatch.setattr(main, "OVERNIGHT_LIMITS", LIMITS)
    overnight.OvernightState().load().record_buy("069500", 3, 300_000)  # 예전 설정의 종목 - 아침에 같이 판다
    assert main._overnight_runner(object(), {"069500": "KODEX 200"}) is None
    assert [e["kind"] for e in BOT_STATE.snapshot()["events"]] == ["error"]
    BOT_STATE.reset()


def test_alloc_factories_build_real_objects(monkeypatch):
    monkeypatch.setattr(main, "ENV_DV", "demo")
    executor = object()
    b = main._alloc_broker_factory(executor)
    assert isinstance(b, alloc_runner.KisAllocBroker) and b.executor is executor
    assert abs((main._alloc_clock() - datetime.now()).total_seconds()) < 5


def test_overlap_with_watchlist_disables_with_error_event(monkeypatch):
    BOT_STATE.reset()
    made: List[Any] = []
    monkeypatch.setattr(main, "_overnight_broker_factory", lambda ex: made.append(ex))
    monkeypatch.setattr(main, "OVERNIGHT_ENABLED", True)
    monkeypatch.setattr(main, "STRATEGY", "scalp")
    monkeypatch.setattr(main, "OVERNIGHT_LIMITS", dataclasses.replace(LIMITS, codes=("102110", "069500")))
    assert main._overnight_runner(object(), {"069500": "KODEX 200"}) is None
    ev = BOT_STATE.snapshot()["events"]
    assert len(ev) == 1 and ev[0]["kind"] == "error"
    assert ev[0]["message"] == "오버나잇 종목이 관심종목과 겹쳐 이번 세션은 오버나잇을 쓰지 않습니다: 069500"
    assert made == []
    BOT_STATE.reset()


def test_session_end_stops_and_awaits_overnight_task(session, monkeypatch):  # noqa: F811
    session({"069500": LONG})
    runner = _enable(monkeypatch)

    async def slow_run(r: Any, stop_event: asyncio.Event, kill_event: asyncio.Event, **kw: Any) -> str:
        while not r.stopped:  # 장 마감 - 세션이 runner.stop() 을 부를 때까지 (정지 요청은 없음)
            await asyncio.sleep(0.001)
        await asyncio.sleep(0.02)  # 진행 중이던 라운드 마무리
        BOT_STATE.add_event("system", "오버나잇 작업 끝")
        return "stopped"

    monkeypatch.setattr(overnight, "run_overnight", slow_run)
    assert asyncio.run(_run_session()) == "market_closed"
    texts = _texts()
    assert texts.index("오버나잇 작업 끝") < texts.index("세션 종료 (market_closed)")
    assert runner.writer.closed


def test_session_end_stops_runner_before_polling_and_waits_after(session, monkeypatch):  # noqa: F811
    session({"069500": LONG})
    order: List[str] = []
    runner = _enable(monkeypatch, FakeRunner(order=order))

    async def run(r: Any, *a: Any, **kw: Any) -> str:
        while not r.stopped:
            await asyncio.sleep(0.001)
        return "stopped"

    orig_inflight, orig_stop = main._wait_inflight, main._stop_overnight

    async def inflight(clients: Any) -> None:
        order.append("inflight")
        await orig_inflight(clients)

    async def stop_overnight(r: Any, task: Any) -> None:
        order.append("wait_overnight")
        await orig_stop(r, task)

    monkeypatch.setattr(overnight, "run_overnight", run)
    monkeypatch.setattr(main, "_wait_inflight", inflight)
    monkeypatch.setattr(main, "_stop_overnight", stop_overnight)
    assert asyncio.run(_run_session()) == "market_closed"
    assert order[:3] == ["stop", "inflight", "wait_overnight"]  # 새 라운드를 막고 → 폴링·처리 중 틱 → 오버나잇 마무리
    assert runner.writer.closed


def test_overnight_wait_cancelled_still_cleans_up(session, monkeypatch):  # noqa: F811
    session({"069500": LONG})
    runner = _enable(monkeypatch)

    async def run(r: Any, *a: Any, **kw: Any) -> str:
        while not r.stopped:
            await asyncio.sleep(0.001)
        return "stopped"

    async def cancelled(r: Any, task: Any) -> None:
        raise asyncio.CancelledError()

    monkeypatch.setattr(overnight, "run_overnight", run)
    monkeypatch.setattr(main, "_stop_overnight", cancelled)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(_run_session())
    assert runner.writer.closed and "세션 종료 (market_closed)" in _texts()
    assert any("오버나잇 작업 정리 중 취소됨" in m for m in session.log)


def test_overnight_task_timeout_is_logged_not_raised(session, monkeypatch):  # noqa: F811
    session({"069500": LONG})
    runner = _enable(monkeypatch)
    monkeypatch.setattr(main, "INFLIGHT_WAIT_SEC", 0.05)
    cancelled: List[bool] = []

    async def stuck(r: Any, *a: Any, **kw: Any) -> str:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise
        return "done"  # pragma: no cover - 시간 초과로 취소된다

    monkeypatch.setattr(overnight, "run_overnight", stuck)
    assert asyncio.run(_run_session()) == "market_closed"
    assert cancelled == [True] and runner.writer.closed
    assert any("오버나잇 작업이" in m and "끝나지 않았습니다" in m for m in session.log)  # 픽스처가 모은 main 로그


def test_overnight_task_error_does_not_break_session(session, monkeypatch):  # noqa: F811
    session({"069500": LONG})
    runner = _enable(monkeypatch)

    async def boom(*a: Any, **kw: Any) -> str:
        raise RuntimeError("오버나잇 터짐")

    monkeypatch.setattr(overnight, "run_overnight", boom)
    closed: List[int] = []
    monkeypatch.setattr(main, "close_of_day", lambda: closed.append(1))
    assert asyncio.run(_run_session()) == "market_closed"
    assert closed == [1] and runner.writer.closed and "세션 종료 (market_closed)" in _texts()


def test_no_overnight_task_when_runner_is_none(session, monkeypatch):  # noqa: F811
    session({"069500": LONG})
    monkeypatch.setattr(main, "_overnight_runner", lambda executor, watchlist: None)
    started: List[int] = []

    async def fake_run(*a: Any, **kw: Any) -> str:
        started.append(1)  # pragma: no cover - 불리면 안 된다
        return "done"  # pragma: no cover

    monkeypatch.setattr(overnight, "run_overnight", fake_run)
    assert asyncio.run(_run_session()) == "market_closed"
    assert started == []


LEFTOVER = ("오버나잇을 쓰지 않는 세션인데 지난 기록의 보유가 남아 있습니다: TIGER 200 10주 - 오버나잇을 다시 켜면 "
            "다음 아침에 팔고, 아니면 직접 파세요 (판 뒤 다음 초단타 세션이 기록을 지웁니다 - 상태 파일은 지우지 마세요)")
CLEANED = "오버나잇 기록 정리: TIGER 200 10주는 계좌에 없어 기록만 지웁니다 (손익 모름)"


def test_leftover_warning_reads_state_only(monkeypatch):
    BOT_STATE.reset()
    main._overnight_leftover_warning()  # 상태 파일 없음 - 조용히
    assert BOT_STATE.snapshot()["events"] == []
    overnight.OvernightState().load().record_buy("102110", 10, 950_050)
    main._overnight_leftover_warning()
    ev = BOT_STATE.snapshot()["events"]
    assert [(e["kind"], e["message"]) for e in ev] == [("system", LEFTOVER)]
    BOT_STATE.reset()
    overnight.OvernightState().path.write_text("{oops", encoding="utf-8")
    main._overnight_leftover_warning()  # 깨진 파일은 모른다 (오버나잇을 켠 세션이 따로 알린다)
    assert BOT_STATE.snapshot()["events"] == []


def test_leftover_warning_reconciles_with_start_holdings():
    BOT_STATE.reset()
    overnight.OvernightState().load().record_buy("102110", 10, 950_050)
    main._overnight_leftover_warning({"102110": 10})  # 계좌에 있다 → 경고
    assert [e["message"] for e in BOT_STATE.snapshot()["events"]] == [LEFTOVER]
    BOT_STATE.reset()
    main._overnight_leftover_warning({"069500": 3})  # 계좌에 없다 → 기록만 지우고 경고 없음
    assert [e["message"] for e in BOT_STATE.snapshot()["events"]] == [CLEANED]
    assert overnight.OvernightState().load().codes() == []
    BOT_STATE.reset()


def test_scalp_session_without_overnight_warns_about_leftover(session, monkeypatch):  # noqa: F811
    session({"069500": LONG}, pos={"102110": 10})
    monkeypatch.setattr(main, "OVERNIGHT_ENABLED", False)
    overnight.OvernightState().load().record_buy("102110", 10, 950_050)
    assert asyncio.run(_run_session()) == "market_closed"
    assert _texts().count(LEFTOVER) == 1


def test_scalp_session_forgets_leftover_sold_by_hand(session, monkeypatch):  # noqa: F811
    session({"069500": LONG})  # 계좌에 102110 없음 (손으로 팔았다)
    monkeypatch.setattr(main, "OVERNIGHT_ENABLED", False)
    overnight.OvernightState().load().record_buy("102110", 10, 950_050)
    assert asyncio.run(_run_session()) == "market_closed"
    assert CLEANED in _texts() and LEFTOVER not in _texts()
    assert overnight.OvernightState().load().codes() == []


def test_overnight_session_does_not_warn_about_its_own_holdings(session, monkeypatch):  # noqa: F811
    session({"069500": LONG})
    _enable(monkeypatch)

    async def fake_run(*a: Any, **kw: Any) -> str:
        return "done"

    monkeypatch.setattr(overnight, "run_overnight", fake_run)
    overnight.OvernightState().load().record_buy("102110", 10, 950_050)
    assert asyncio.run(_run_session()) == "market_closed"
    assert LEFTOVER not in _texts()


def test_alloc_session_warns_about_overnight_leftover(monkeypatch):
    from tests.test_alloc_main import _setup
    from tests.test_alloc_runner import A, B, FakeBroker as AllocBroker, _series
    from tests.test_alloc_session import Market

    fake = AllocBroker({}, 1_000_000, {A: 100_000, B: 100_000})
    fake.closes = {A: _series(), B: _series()}
    _setup(monkeypatch, fake, Market("15:09:58", "15:10:30", 2), [])
    overnight.OvernightState().load().record_buy("102110", 10, 950_050)
    assert asyncio.run(main.run_session(asyncio.Event())) == "market_closed"
    assert [e["message"] for e in BOT_STATE.snapshot()["events"]].count(LEFTOVER) == 1


def test_refresh_keeps_codes_and_takes_new_limits(monkeypatch):
    runner = FakeRunner(LIMITS)
    monkeypatch.setattr(main, "OVERNIGHT_LIMITS",
                        dataclasses.replace(LIMITS, codes=("360750",), dry_run=False, budget=500_000))
    monkeypatch.setattr(main, "OVERNIGHT_ENABLED", True)
    monkeypatch.setattr(main, "STRATEGY", "scalp")
    main._overnight_refresh(runner)
    assert runner.limits.codes == ("102110",)  # 종목은 세션 시작 때 값 (RESTART_FIELDS)
    assert runner.limits.dry_run is False and runner.limits.budget == 500_000 and runner.enabled is True


def test_refresh_turning_overnight_off_stops_todays_buy(monkeypatch):
    runner = FakeRunner(LIMITS)
    monkeypatch.setattr(main, "OVERNIGHT_ENABLED", False)
    monkeypatch.setattr(main, "STRATEGY", "scalp")
    main._overnight_refresh(runner)
    assert runner.enabled is False  # 다음 세션이 아침 매도를 안 하니 오늘 밤 보유를 만들지 않는다
    monkeypatch.setattr(main, "OVERNIGHT_ENABLED", True)
    monkeypatch.setattr(main, "STRATEGY", "alloc")
    main._overnight_refresh(runner)
    assert runner.enabled is False


def test_write_daily_report_appends_overnight_section(monkeypatch, tmp_path):
    log_dir = resolve_log_dir()
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / f"overnight-{date.today().isoformat()}.jsonl").write_text(
        json.dumps({"kind": "result", "side": "SELL", "status": "none"}) + "\n", encoding="utf-8")
    main.write_daily_report()
    text = (log_dir / "reports" / f"report-{date.today().isoformat()}.md").read_text(encoding="utf-8")
    assert "\n\n## 오버나잇\n" in text and "- 아침 매도: 팔 것 없음" in text
    assert text.count("## 오버나잇") == 1  # write_report 가 붙인다 - 두 번 붙이지 않게


def test_session_end_report_before_close_keeps_fetch_failure_wording(monkeypatch):
    # 2026-11-20 검증: 킬 스위치로 15:30 전에 끝난 세션의 종료 보고서는 체결 조회를 이미 한 뒤다 - 파일이 없으면 '아직' 이 아니라
    # 실패. 그 전에 점검·대시보드가 다시 쓴 하루 보고서만 '아직'
    from datetime import time as dtime

    from strategy_builder.runtime import log_analysis, overnight_report

    class Morning(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.combine(date.today(), dtime(11, 0))

    monkeypatch.setattr(overnight_report, "datetime", Morning)
    log_dir = resolve_log_dir()
    log_dir.mkdir(parents=True, exist_ok=True)
    today = date.today().isoformat()
    (log_dir / f"overnight-{today}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in [
        {"kind": "order", "code": "102110", "side": "SELL", "qty": 1, "price": 1, "ok": True},
        {"kind": "result", "side": "SELL", "status": "done", "sold": {"102110": 1}}]), encoding="utf-8")
    report = log_dir / "reports" / f"report-{today}.md"
    main.write_daily_report()
    text = report.read_text(encoding="utf-8")
    assert "- 실제 체결: 체결 내역 파일이 없습니다 (세션 종료 때 봇이 돌지 않았거나 조회 실패)" in text
    log_analysis.write_report(days=1)  # 장 마감 전 점검·대시보드
    assert "- 실제 체결: 아직 체결 내역이 없습니다" in report.read_text(encoding="utf-8")
