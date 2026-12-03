"""
주문·포지션 정합성 경계 (2026-10-18 1단계 보강)

확정 거부 뒤 계좌가 이미 비어 있는 매도, 일부 체결, 기준 수량을 모르는 매도, 시작 대조 전 매수 보류,
세션 시작 대조의 저장된 결과 불명 매도·추가매수·깨진 저장값·관심종목 밖 기록, 킬 스위치 재시도 경로, 저장 파일 오류.
"""

import asyncio
import json
import logging

import pandas as pd
import pytest

import main
from strategy_builder.core import data_fetcher
from strategy_builder.core.signal import Action
from strategy_builder.runtime import BOT_STATE
from strategy_builder.runtime import positions_store as ps
from strategy_builder.runtime.positions_store import PositionStore
from strategy_builder.strategies.scalper import ExitTargets, Position, position_from_dict, position_to_dict
from tests.test_integration_session import LONG, T0, _events, _run_session, session  # noqa: F401 (fixture)
from tests.test_order_integrity import _SellExec, _holdings_df, _pos, _sides, _store, _write_store
from tests.test_safety_fixes import PM, Exec, _client, clock  # noqa: F401 (fixture)
from tests.test_scalper import FLAT, run_ticks, scalp_env  # noqa: F401 (fixture)


def _messages(kind=None) -> list:
    return [e["message"] for e in _events() if kind is None or e["kind"] == kind]


def _held_position(fake_clock, qty=9, entry=100_000.0) -> Position:
    return Position(qty=qty, entry=entry, entry_ts=fake_clock["t"], peak=entry)


# =============================================================================
# 매도 실패·결과 확인 경계
# =============================================================================

def test_rejected_sell_when_shares_already_gone_books_and_clears(clock):  # noqa: F811
    """확정 거부된 매도인데 계좌가 이미 비었으면(직접 매도 등) 같은 거부를 반복하지 않게 현재가로 정리·기록한다."""
    ex = Exec(PM(fresh=[0, 0]), fail_sell=5, rejected=True)  # 매수 전 0주 → 거부 뒤 잔고도 0주
    c = _client(ex)
    run_ticks(c, clock, FLAT + [100_100, 100_450, 100_450, 100_450])
    assert ex.calls == [Action.BUY, Action.SELL]
    t = c.scalper.trades[-1]
    assert c.scalper.position is None and t.qty == 9 and "잔고 대조" in t.reason


def test_rejected_sell_with_unreadable_balance_just_retries(clock):  # noqa: F811
    ex = Exec(PM(fresh=[0, None]), fail_sell=1, rejected=True)
    c = _client(ex)
    run_ticks(c, clock, FLAT + [100_100] + [100_450] * 3)
    assert ex.calls.count(Action.SELL) == 2 and c.scalper.position is None


def test_uncertain_sell_without_known_baseline_uses_engine_qty(clock):  # noqa: F811
    """마지막 확인 수량을 모르는 매도(응답 없음): 계좌에 다른 보유가 없다고 보고 엔진 수량을 기준으로 판단한다."""
    ex = Exec(PM(fresh=0), fail_sell=1)
    c = _client(ex)
    c.scalper.restore_position(_held_position(clock))
    c._last_reconcile = clock["t"]  # 대조가 먼저 잔고를 읽지 않게
    assert c._last_known_qty is None
    run_ticks(c, clock, [100_400])  # 익절 → 응답 없음 → 잔고 0 = 9주가 팔림
    assert ex.calls == [Action.SELL] and c.scalper.position is None and c.scalper.trades[-1].qty == 9


def test_sell_without_known_baseline_still_goes_out(clock):  # noqa: F811
    ex = Exec(PM(fresh=0))
    c = _client(ex)
    c.scalper.restore_position(_held_position(clock))
    c._last_reconcile = clock["t"]
    run_ticks(c, clock, [100_400])
    assert ex.calls == [Action.SELL] and c.scalper.position is None and c._last_known_qty is None


def test_uncertain_sell_partially_filled_sells_the_rest(clock):  # noqa: F811
    """응답 없는 매도가 일부만 체결: 체결분은 손익으로 기록하고 남은 수량은 다시 판다."""
    ex = Exec(PM(fresh=[0, 4, 0]), fail_sell=1)  # 매수 전 0 → 응답 없음 뒤 4주 남음(5주 체결) → 다시 판 뒤 0
    c = _client(ex)
    run_ticks(c, clock, FLAT + [100_100] + [100_450] * 4)
    assert ex.calls.count(Action.SELL) == 2 and c.scalper.position is None
    assert [t.qty for t in c.scalper.trades] == [5, 4]
    assert any("일부 체결" in e["message"] for e in BOT_STATE.snapshot()["events"])


def test_buy_held_until_account_sync_succeeds(clock):  # noqa: F811
    """세션 시작 대조가 실패한 종목은 틱에서 다시 대조될 때까지 사지 않는다 (저장된 봇 포지션 위에 겹쳐 사지 않게)."""
    pm = PM(fresh=None)
    ex = Exec(pm)
    c = _client(ex)
    c._needs_sync = True
    run_ticks(c, clock, FLAT + [100_100] * 3)
    assert ex.calls == [] and c._needs_sync
    assert any("세션 시작 잔고 확인 전" in e["message"] for e in BOT_STATE.snapshot()["events"] if e["kind"] == "signal")
    pm.fresh = 0
    run_ticks(c, clock, [100_000] * 12 + [100_300])  # 대조되면 평소처럼 매수
    assert not c._needs_sync and Action.BUY in ex.calls


# =============================================================================
# 세션 시작 대조: 저장된 기록의 경계
# =============================================================================

def test_unreadable_saved_position_is_dropped_with_error(session):  # noqa: F811
    _write_store({"positions": {"069500": {"qty": 0, "entry": 110_100.0, "entry_ts": T0, "peak": 110_100.0}}})
    session({"069500": [110_000] * 5}, pos={"069500": 9})

    assert asyncio.run(_run_session()) == "market_closed"

    assert any(m.startswith("저장된 봇 포지션을 읽지 못해 버립니다 (KODEX 200)") for m in session.log)
    assert any("봇 관리 밖 보유: KODEX 200 9주" in m for m in _messages("system"))


def test_saved_unresolved_add_buy_is_merged_into_position(session):  # noqa: F811
    """결과 모르는 추가매수가 저장돼 있고 잔고가 늘었으면 기존 포지션과 합쳐 관리한다 (이후 본전 손절선으로 12주 청산)."""
    _write_store({"positions": {"069500": _pos(9, 110_100.0, T0 - 10)},
                  "unresolved": {"069500": {"side": "BUY", "kind": "ADD", "qty": 3, "price": 110_400, "ts": T0 - 5,
                                            "pre_qty": 9, "reason": "추가매수"}}})
    broker = session({"069500": [110_200] * 5}, pos={"069500": 12})

    assert asyncio.run(_run_session()) == "market_closed"

    assert any("결과 확인 안 된 매수를 잔고로 체결 확인: KODEX 200 3주" in m for m in _messages("system"))
    assert _sides(broker) == [("069500", "SELL", 12)]


def test_saved_unresolved_sell_found_filled_is_booked(session):  # noqa: F811
    _write_store({"positions": {"069500": _pos(9, 110_100.0, T0 - 10)},
                  "unresolved": {"069500": {"side": "SELL", "kind": "SELL", "qty": 9, "price": 110_500, "ts": T0 - 2,
                                            "pre_qty": 9, "reason": "익절 +0.36%"}}})
    broker = session({"069500": [110_000] * 5})  # 계좌 0주 = 팔렸음

    assert asyncio.run(_run_session()) == "market_closed"

    assert broker.orders == []
    assert any("결과 확인 안 된 매도를 잔고로 체결 확인: KODEX 200 9주" in m for m in _messages("system"))
    assert _store()["positions"] == {} and _store()["unresolved"] == {}


def test_saved_unresolved_sell_partially_filled_keeps_the_rest(session):  # noqa: F811
    _write_store({"positions": {"069500": _pos(9, 110_100.0, T0 - 10)},
                  "unresolved": {"069500": {"side": "SELL", "kind": "SELL", "qty": 9, "price": 110_050, "ts": T0 - 2,
                                            "pre_qty": 9, "reason": "손절"}}})
    session({"069500": [110_080] * 3}, pos={"069500": 4})  # 5주만 팔림

    assert asyncio.run(_run_session()) == "market_closed"

    assert _store()["positions"]["069500"]["qty"] == 4


def test_saved_unresolved_order_that_did_not_fill_is_dropped(session):  # noqa: F811
    _write_store({"unresolved": {"069500": {"side": "BUY", "kind": "BUY", "qty": 9, "price": 110_100, "ts": T0 - 5,
                                            "pre_qty": 0, "reason": "돌파"}}})
    session({"069500": [110_000] * 3})

    assert asyncio.run(_run_session()) == "market_closed"

    assert any("결과 확인 안 된 매수 주문은 체결되지 않았습니다" in m for m in _messages("system"))
    assert _store()["unresolved"] == {} and _store()["positions"] == {}


def test_saved_position_outside_watchlist_is_reported_not_deleted(session):  # noqa: F811
    _write_store({"positions": {"114800": _pos(90, 1_000.0)}})
    session({"069500": [110_000] * 3})

    assert asyncio.run(_run_session()) == "market_closed"

    assert any("114800" in m and "관심종목에 없어" in m for m in _messages("error"))
    assert "114800" in _store()["positions"]  # 사람이 확인할 때까지 지우지 않는다


def test_leftover_check_failure_does_not_break_session_end(session, monkeypatch):  # noqa: F811
    session({"069500": LONG[:30]})

    def boom(clients):
        raise RuntimeError("balance API exploded")

    monkeypatch.setattr(main, "_report_leftovers", boom)
    assert asyncio.run(_run_session()) == "market_closed"
    assert any(m.startswith("세션 종료 남은 포지션 확인 실패") for m in session.log)
    assert _events()[-1]["message"] == "세션 종료 (market_closed)"


def test_leftover_alert_cleared_when_nothing_is_left(session):  # noqa: F811
    BOT_STATE.set_alert("leftover", "critical", "지난 세션")
    session({"069500": [110_000] * 3})
    assert asyncio.run(_run_session()) == "market_closed"
    assert not BOT_STATE.snapshot()["alerts"]


# =============================================================================
# 킬 스위치 재시도 경로
# =============================================================================

@pytest.fixture
def ks_env(monkeypatch):
    """킬 스위치 청산 단위 테스트 공통: 미체결 없음, 종료 신호 정리."""
    monkeypatch.setattr(data_fetcher, "get_pending_orders", lambda env: (pd.DataFrame(), True))
    main.KILL_SWITCH_EVENT.clear()
    BOT_STATE.reset()
    yield
    main.KILL_SWITCH_EVENT.clear()


def test_kill_switch_cancel_failure_is_logged_and_selling_continues(ks_env, monkeypatch, caplog):
    held, calls = {"069500": 9}, []
    monkeypatch.setattr(data_fetcher, "get_pending_orders", lambda env: (pd.DataFrame([{
        "order_no": "5", "stock_code": "069500", "unfilled_qty": 1}]), True))
    monkeypatch.setattr(data_fetcher, "cancel_order", lambda *a, **k: {"success": False, "message": "취소 불가"})
    monkeypatch.setattr(data_fetcher, "get_holdings_checked", lambda env: _holdings_df(held))
    with caplog.at_level(logging.ERROR, logger="main"):
        assert main.KillSwitch(_SellExec(held, calls)).trigger_manual() is True
    assert "미체결 주문 취소 실패 5 (069500) - 취소 불가" in caplog.text
    assert calls == [("sell", 9, False)] and held["069500"] == 0


def test_kill_switch_retry_stops_when_shares_are_already_gone(ks_env, monkeypatch):
    """응답은 실패였지만 실제로는 팔린 경우: 다시 본 잔고가 0 이면 더 팔지 않는다."""
    held, calls = {"069500": 9}, []
    monkeypatch.setattr(data_fetcher, "get_holdings_checked", lambda env: _holdings_df(held))
    ex = _SellExec(held, calls, fail=1)
    orig = ex.execute_signal

    def sold_anyway(signal, verify_holding=True):
        res = orig(signal, verify_holding)
        held["069500"] = 0
        return res

    ex.execute_signal = sold_anyway
    ks = main.KillSwitch(ex)
    assert ks.trigger_manual() is True
    assert calls == [("sell", 9, False)] and ks.last_failed == []


def test_kill_switch_retry_keeps_quantity_when_balance_unreadable(ks_env, monkeypatch):
    held, calls = {"069500": 9}, []
    reads = iter([_holdings_df(held), None, None, None])  # 첫 조회만 성공, 재시도 사이 조회는 모두 실패
    monkeypatch.setattr(data_fetcher, "get_holdings_checked", lambda env: next(reads, _holdings_df(held)))
    ks = main.KillSwitch(_SellExec(held, calls, fail=1))
    assert ks.trigger_manual() is True
    assert calls == [("sell", 9, False), ("sell", 9, False)] and ks.last_failed == []


def test_kill_switch_reports_when_final_balance_check_fails(ks_env, monkeypatch):
    held, calls = {"069500": 9}, []
    reads = iter([_holdings_df(held)])
    monkeypatch.setattr(data_fetcher, "get_holdings_checked", lambda env: next(reads, None))
    ks = main.KillSwitch(_SellExec(held, calls))
    assert ks.trigger_manual() is True
    assert any("청산 뒤 잔고 확인 실패" in e["message"] for e in BOT_STATE.snapshot()["events"])


# =============================================================================
# 저장 파일·포지션 직렬화
# =============================================================================

def test_store_tolerates_broken_files_and_save_errors(tmp_path, caplog):
    p = tmp_path / "pos.json"
    p.write_text("{broken", encoding="utf-8")
    with caplog.at_level(logging.ERROR):
        assert PositionStore(p).load().positions == {}
        p.write_text("[1, 2]", encoding="utf-8")
        assert PositionStore(p).load().positions == {}
        p.write_text(json.dumps({"kill_baseline": True, "pnl_today": float("inf"), "day": 3,
                                 "positions": {"069500": "x", "229200": {"qty": 1}}}), encoding="utf-8")
        s = PositionStore(p).load()
        assert s.kill_baseline is None and s.pnl_today == 0.0 and s.day is None and list(s.positions) == ["229200"]
        folder = tmp_path / "is_a_folder"
        folder.mkdir()
        PositionStore(folder).set_kill_baseline(1.0)  # 저장 실패는 로그만 (매매를 멈추지 않음)
    assert "읽지 못해" in caplog.text and "형식이 틀려" in caplog.text and "저장 실패" in caplog.text


def test_store_start_day_resets_only_day_values(tmp_path):
    s = PositionStore(tmp_path / "p.json")
    s.set_code("069500", {"qty": 9}, None)
    s.start_day("2026-10-19")
    s.set_kill_baseline(10_000_000)
    s.set_pnl_today(-1_234)
    s.start_day("2026-10-19")  # 같은 날 - 그대로
    assert s.kill_baseline == 10_000_000 and s.pnl_today == -1_234
    s.start_day("2026-10-20")  # 다음 날 - 그날 값만 비움
    again = PositionStore(tmp_path / "p.json").load()
    assert again.kill_baseline is None and again.pnl_today == 0 and again.positions == {"069500": {"qty": 9}}


def test_store_path_rules(monkeypatch):
    monkeypatch.setenv("BOT_POSITIONS_PATH", "rel/pos.json")
    assert ps.default_path() == ps.PROJECT_ROOT / "rel" / "pos.json"
    monkeypatch.delenv("BOT_POSITIONS_PATH")
    monkeypatch.setenv("KIS_ENV", "real")
    assert ps.default_path() == ps.PROJECT_ROOT / "config" / "bot_positions.real.json"


def test_position_round_trip_and_validation():
    pos = Position(qty=9, entry=100.0, entry_ts=1.0, peak=101.0, low=99.0,
                   targets=ExitTargets(0.3, 0.2, 0.1, 0.15, 120, 0.05, vol_pct=None, trend_hold_sec=720))
    data = {**position_to_dict(pos), "future_field": 1}
    assert position_from_dict(json.loads(json.dumps(data))) == pos  # 모르는 키는 버리고 청산 폭까지 그대로
    with pytest.raises(ValueError):
        position_from_dict({**data, "qty": 0})
    with pytest.raises(TypeError):
        position_from_dict({"qty": 1})
