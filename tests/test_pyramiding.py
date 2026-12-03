"""추세 보유(트레일링으로만 청산)와 추가매수(피라미딩)"""

from dataclasses import replace

import pytest

import main
from strategy_builder.core.signal import Action
from strategy_builder.runtime import BOT_STATE, BotSettings, SettingsError
from strategy_builder.strategies import ScalpEngine
from tests.test_safety_fixes import PM, Exec, clock  # noqa: F401 (fixture)
from tests.test_scalper import T0, P, feed, run_ticks, scalp_env  # noqa: F401 (fixture)

PT = replace(P, trend_sec=60, breakout_sec=20, cooldown_sec=5, max_hold_sec=120, take_profit_pct=0.3,
             trailing_pct=0.1, trail_activate_pct=0.15, trend_hold=True, max_adds=2, add_trigger_pct=0.15,
             add_ratio=0.5, max_position_amount=0, order_amount=1_000_000)
WARM = [100_000] * 30
RISE = [100_050 + 50 * i for i in range(150)]  # 틱당 +0.05%, 150초


def actions(out):
    return [(d.action, d.qty, d.reason.split()[0]) for _, d in out]


def test_trend_rides_past_take_profit_and_hold_time_then_trails_out():
    eng = ScalpEngine(replace(PT, max_adds=0))
    out = feed(eng, WARM + RISE)
    assert actions(out) == [("BUY", 9, "모멘텀")]  # 0.3% 익절·120초 보유시간에도 팔지 않음
    assert eng.riding_trend(T0 + len(WARM + RISE), RISE[-1])
    out = feed(eng, [RISE[-1] - 200], start=T0 + len(WARM + RISE))  # 고점 대비 -0.19% → 트레일링
    assert out and out[0][1].reason.startswith("트레일링") and eng.trades[-1].net_pct > 5


def test_without_trend_hold_takes_profit_early():
    eng = ScalpEngine(replace(PT, max_adds=0, trend_hold=False))
    out = feed(eng, WARM + RISE[:20])
    assert [a[2] for a in actions(out)][:2] == ["모멘텀", "익절"]  # 익절 뒤 재진입은 이 테스트의 관심 밖


def test_hold_time_still_applies_when_not_trending():
    eng = ScalpEngine(replace(PT, max_adds=0))
    out = feed(eng, WARM + [100_050] + [100_040] * 130)  # 산 뒤 소폭 손실로 횡보 → 보유시간 청산
    assert [a[2] for a in actions(out)] == ["모멘텀", "보유시간"]


def test_adds_on_strength_with_shrinking_size_and_limit():
    eng = ScalpEngine(PT)
    out = feed(eng, WARM + RISE[:40])
    buys = [a for a in actions(out) if a[0] == "BUY"]
    assert [b[1] for b in buys] == [9, 4, 2] and buys[1][2] == "추가매수"  # 9주 → 4주 → 2주, 최대 2회
    pos = eng.position
    assert pos.qty == 15 and pos.adds == 2 and pos.stop_floor is not None
    assert pos.qty * RISE[39] <= eng.position_limit_amount()
    assert eng.trades_today == 1  # 추가매수는 거래 횟수에 넣지 않음


def test_stop_moves_to_breakeven_after_add():
    eng = ScalpEngine(replace(PT, max_adds=1))
    feed(eng, WARM + RISE[:6])  # 매수 100,050 → 5초 뒤 100,300 에서 추가
    pos = eng.position
    assert pos.adds == 1 and pos.qty == 13
    assert pos.entry < pos.stop_floor < 100_300
    out = feed(eng, [100_150], start=T0 + 36)  # 원래 손절(-0.15%)보다 훨씬 위지만 본전 아래
    assert out and out[0][1].reason.startswith("본전 청산")
    assert eng.trades[-1].qty == 13 and abs(eng.trades[-1].net_pct) < 0.05


def test_no_add_when_limit_is_one_lot():
    eng = ScalpEngine(replace(PT, max_position_amount=1_000_000))
    out = feed(eng, WARM + RISE[:30])
    assert [a[0] for a in actions(out)] == ["BUY"]


def test_no_add_without_profit_or_in_reversion():
    eng = ScalpEngine(PT)
    feed(eng, WARM + [100_050] + [100_060] * 20)  # 수익 0.01% - 조건 미달
    assert eng.position.adds == 0
    rev = ScalpEngine(replace(PT, mode="reversion"))
    assert not rev.riding_trend(T0, 1)


def test_failed_add_keeps_position_and_waits():
    eng = ScalpEngine(PT)
    out = []
    for i, px in enumerate(WARM + RISE[:6]):
        d = eng.on_tick(T0 + i, px)
        if d and d.action == "BUY" and eng.position is None:
            eng.confirm_buy(d.qty, px, T0 + i)
        elif d:
            out.append(d)
            eng.order_failed(T0 + i, retry_after_sec=10, reason="추가매수 거절")
    assert out and out[0].reason.startswith("추가매수")
    assert eng.position.qty == 9 and eng.pending is None
    assert eng.on_tick(T0 + 37, 100_400) is None  # 10초 동안 다시 추가하지 않음


def test_signal_client_add_event(clock, monkeypatch):  # noqa: F811
    monkeypatch.setattr(main, "SCALP_PARAMS", replace(PT, max_adds=1))
    ex = Exec(PM(fresh=0))
    c = main.SignalClient("069500", "KODEX 200", ex, main.KillSwitch(ex), None)
    run_ticks(c, clock, WARM + RISE[:8])
    assert ex.calls.count(Action.BUY) == 2 and c.scalper.position.qty == 13
    events = [e["message"] for e in BOT_STATE.snapshot()["events"]]
    assert any("추가매수" in m and "손절선" in m for m in events)
    row = next(s for s in BOT_STATE.snapshot()["stocks"] if s["code"] == "069500")
    assert row["position"]["adds"] == 1 and row["position"]["stop_floor"]


def test_settings_fields():
    s = BotSettings.from_dict({"scalp_trend_hold": "false", "scalp_max_adds": 2, "scalp_add_ratio": 0.5})
    p = s.scalp_params()
    assert p.trend_hold is False and p.max_adds == 2
    with pytest.raises(SettingsError):
        BotSettings.from_dict({"scalp_trend_hold": "maybe"})
    with pytest.raises(SettingsError):
        BotSettings.from_dict({"scalp_max_position_amount": 10_000})  # 1회 매수 금액보다 작음
