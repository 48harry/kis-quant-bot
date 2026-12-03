"""
ScalpEngine 경계 조건 (기존 test_scalper/test_pyramiding/test_safety_fixes 이외의 분기).

날짜 전환 초기화(손익 포함), 입력 무시, 모멘텀·되돌림 차단 사유, 시각 경계(no_entry_after·flatten_at 정확한 분),
스프레드 상한 경계, 되돌림 평균 회복 청산, 연속 손실 중지·해제, order_failed 조합, 대조, 청산 폭 계산.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime

import pytest

from strategy_builder.strategies import ScalpEngine, ScalpParams
from strategy_builder.strategies.scalper import (
    Position,
    _fmt_left,
    summarize_trades,
)
from tests.test_scalper import FLAT, T0, P, feed

DAY2 = datetime(2026, 9, 30, 10, 0, 0).timestamp()


def at(h: int, m: int, s: int = 0) -> float:
    return datetime(2026, 9, 29, h, m, s).timestamp()


# ---------------------------------------------------------------------------
# 상태·입력
# ---------------------------------------------------------------------------

def test_day_rollover_resets_counters_pnl_pause_and_indicators():
    eng = ScalpEngine(replace(P, max_consecutive_losses=1, pause_after_losses_sec=10_000, cooldown_sec=0))
    feed(eng, FLAT)
    eng.confirm_buy(10, 100_000, T0 + 30)
    eng.confirm_sell(99_000, T0 + 31)  # 손실 → 즉시 중지
    assert eng.realized_pnl_today() < 0 and eng._pause_until > T0 and eng.trades_today == 1
    eng.on_tick(DAY2, 100_000)
    assert eng.realized_pnl_today() == 0 and eng.trades_today == 0
    assert eng._pause_until == 0 and eng._consec_losses == 0
    assert eng.indicators == {"ema_fast": 100_000, "ema_slow": 100_000, "ema_trend": 100_000}
    assert eng.last_block.startswith("지표 준비 중")  # 지표도 새로 준비
    assert len(eng.trades) == 1  # 세션 기록은 유지


def test_sell_confirmed_on_other_day_not_added_to_today_pnl():
    eng = ScalpEngine(P)
    eng.on_tick(T0, 100_000)
    eng.confirm_buy(10, 100_000, T0)
    t = eng.confirm_sell(101_000, DAY2)  # 날짜가 바뀐 뒤 확인 (첫 틱 전)
    assert t.pnl > 0 and eng.realized_pnl_today() == 0


@pytest.mark.parametrize("price", [0, -1, None])
def test_invalid_price_is_ignored(price):
    eng = ScalpEngine(P)
    assert eng.on_tick(T0, price) is None
    assert eng._last_ts is None and eng.indicators["ema_fast"] is None


def test_unrealized_and_riding_without_position():
    eng = ScalpEngine(P)
    assert eng.unrealized_pct(100_000) is None
    assert eng.riding_trend(T0, 100_000) is False
    eng.confirm_buy(1, 100_000, T0)
    assert eng.unrealized_pct(100_500) == pytest.approx(0.5)


def test_seed_after_live_tick_returns_zero_and_seed_filters_bad_points():
    eng = ScalpEngine(P)
    now = datetime.now().timestamp()
    assert eng.seed([(now - 120, 100.0), (now - 60, 0), (now - 30, None)]) == 1
    eng.on_tick(now, 101.0)
    assert eng.seed([(now - 10, 100.0)]) == 0


def test_params_to_dict_and_position_limit():
    d = P.to_dict()
    assert d["mode"] == "momentum" and d["order_amount"] == 1_000_000
    assert ScalpEngine(replace(P, max_position_amount=0)).position_limit_amount() == 2_000_000
    assert ScalpEngine(replace(P, max_position_amount=1_500_000)).position_limit_amount() == 1_500_000


@pytest.mark.parametrize("sec,text", [(0, "0초"), (-5, "0초"), (59.4, "59초"), (59.6, "1분 0초"), (125, "2분 5초")])
def test_fmt_left(sec, text):
    assert _fmt_left(sec) == text


def test_summarize_empty_and_mixed():
    assert summarize_trades([]) == {"trades": 0, "win_rate": 0.0, "avg_net_pct": 0.0, "total_pnl": 0.0,
                                    "avg_hold_sec": 0.0, "avg_mfe_pct": 0.0, "avg_mae_pct": 0.0}
    eng = ScalpEngine(P)
    eng.confirm_buy(10, 100_000, T0)
    eng.confirm_sell(100_500, T0 + 10)
    eng.confirm_buy(10, 100_000, T0 + 20)
    eng.confirm_sell(99_500, T0 + 50)
    s = summarize_trades(eng.trades)
    assert s["trades"] == 2 and s["win_rate"] == 50.0 and s["avg_hold_sec"] == 20.0


# ---------------------------------------------------------------------------
# 진입 차단 사유
# ---------------------------------------------------------------------------

def test_momentum_blocked_when_fast_ema_below_slow():
    eng = ScalpEngine(replace(P, breakout_sec=5))
    falling = [100_500 - 20 * i for i in range(25)]  # 느린 EMA 가 위에 남는다
    feed(eng, falling + [falling[-1]] * 6 + [falling[-1] + 10])
    assert eng.last_block == "추세 약함 (빠른 EMA ≤ 느린 EMA)" and eng.position is None


def test_momentum_blocked_by_orderbook_imbalance():
    eng = ScalpEngine(replace(P, min_imbalance=1.0))
    out = feed(eng, FLAT + [100_100], bid_volume=50, ask_volume=100)
    assert out == [] and eng.last_block == "매수잔량 부족 (0.50)"
    eng2 = ScalpEngine(replace(P, min_imbalance=1.0))
    assert feed(eng2, FLAT + [100_100], bid_volume=100, ask_volume=100)  # 정확히 1.0 이면 통과


def test_spread_exactly_at_cap_is_allowed():
    eng = ScalpEngine(replace(P, max_spread_pct=0.1))
    assert eng._spread_too_wide(100_000, 99_950, 100_050) is False  # 0.1% 정확히
    assert eng._spread_too_wide(100_000, 99_949, 100_050) is True
    assert eng._spread_too_wide(100_000, None, 100_050) is False  # 호가 없음
    assert eng._spread_too_wide(100_000, 100_050, 100_000) is False  # 역전 호가는 무시
    wide = ScalpEngine(replace(P, max_spread_pct=0.05))
    feed(wide, FLAT + [100_100], best_bid=99_950, best_ask=100_050)
    assert wide.last_block == "스프레드 과대"


def test_no_entry_after_exact_minute_boundary():
    before = ScalpEngine(P)
    out = feed(before, FLAT + [100_100], start=at(15, 9, 59) - len(FLAT))
    assert out and out[0][1].action == "BUY"  # 15:09:59 진입 가능
    exact = ScalpEngine(P)
    out = feed(exact, FLAT + [100_100], start=at(15, 10, 0) - len(FLAT))
    assert out == [] and exact.last_block == "15:10 이후 신규 진입 금지"


def test_flatten_at_exact_minute_boundary():
    eng = ScalpEngine(P)
    eng.on_tick(at(15, 18), 100_000)
    eng.confirm_buy(5, 100_000, at(15, 18, 30))
    assert eng.on_tick(at(15, 19, 59), 100_010) is None
    d = eng.on_tick(at(15, 20, 0), 100_010)
    assert d and d.action == "SELL" and d.reason.startswith("장 마감 정리 (+0.01%)")


def test_reversion_blocked_by_falling_trend_slope():
    p = replace(P, mode="reversion", trend_sec=60, window_sec=30, reversion_z=1.0)
    eng = ScalpEngine(p)
    feed(eng, [100_000 - 30 * i for i in range(60)])
    assert eng.last_block == "하락 추세 (추세 EMA 하락 중)"


def test_reversion_trend_filter_passes_while_slope_unknown():
    eng = ScalpEngine(replace(P, mode="reversion", slow_sec=5, trend_sec=60, window_sec=30))
    feed(eng, [100_000] * 21)  # 준비(20초)는 끝났지만 기울기 기록이 아직 짧으면 막지 않음
    assert eng.last_block in ("변동 없음", "틱 부족")


def test_reversion_needs_ticks_and_variation():
    sparse = ScalpEngine(replace(P, mode="reversion", window_sec=30))
    feed(sparse, [100_000] * 8, step=5)  # 30초 창에 5초 간격 → 틱 부족
    assert sparse.last_block == "틱 부족"
    flat = ScalpEngine(replace(P, mode="reversion", window_sec=30))
    feed(flat, [100_000] * 40)
    assert flat.last_block == "변동 없음"


def test_reversion_waits_for_bounce():
    eng = ScalpEngine(replace(P, mode="reversion", window_sec=60, reversion_z=2.0))
    base = [100_000 + (5 if i % 2 else -5) for i in range(70)]
    out = feed(eng, base + [99_900, 99_880])
    assert out == [] and eng.last_block == "반등 확인 대기"


def test_trend_slope_needs_history_and_uptrend_without_slope():
    eng = ScalpEngine(replace(P, trend_sec=600))
    assert eng._trend_slope(T0) is None
    eng.on_tick(T0, 100_000)
    assert eng._trend_slope(T0 + 1) is None  # 기록 1개
    eng.on_tick(T0 + 2, 100_100)
    assert eng._trend_slope(T0 + 2) is None  # trend_sec/6 = 100초 미만
    assert eng.in_uptrend(T0 + 2, 100_200) is True  # 기울기 모름 → 가격 조건만
    assert eng.in_uptrend(T0 + 2, 99_000) is False
    assert ScalpEngine(P).in_uptrend(T0, 1) is False  # 추세 필터 끔


# ---------------------------------------------------------------------------
# 청산
# ---------------------------------------------------------------------------

def test_reversion_exit_on_mean_recovery():
    p = replace(P, mode="reversion", window_sec=60, take_profit_pct=0.5, trail_activate_pct=0.5)
    eng = ScalpEngine(p)
    base = [100_000 + (5 if i % 2 else -5) for i in range(70)]
    feed(eng, base)
    eng.confirm_buy(10, 99_900, T0 + 70)
    d = eng.on_tick(T0 + 71, 100_010)  # 평균(≈100,000) 회복, 익절·트레일 전
    assert d and d.reason.startswith("평균 회복 +0.11%")


def test_reversion_no_mean_exit_while_losing():
    p = replace(P, mode="reversion", window_sec=60)
    eng = ScalpEngine(p)
    feed(eng, [100_000] * 70)
    eng.confirm_buy(10, 100_050, T0 + 70)
    assert eng.on_tick(T0 + 71, 100_020) is None  # 평균 위지만 손실 중


def test_exit_uses_targets_when_position_has_none():
    eng = ScalpEngine(P)
    feed(eng, FLAT)
    eng.position = Position(qty=3, entry=100_000, entry_ts=T0 + 25, peak=100_000)  # 예전 형식(폭 없음)
    d = eng.on_tick(T0 + 26, 100_310)
    assert d and d.reason.startswith("익절")


def test_hold_time_cap_even_when_riding_trend():
    p = replace(P, trend_sec=60, trend_hold=True, max_hold_sec=10, take_profit_pct=0.3)
    eng = ScalpEngine(p)
    rise = [100_000 + 20 * i for i in range(200)]
    for i, px in enumerate(rise[:100]):
        eng.on_tick(T0 + i, px)  # 돌파 결정이 나도 체결하지 않음 (pending 은 아래 confirm_buy 가 푼다)
    eng.confirm_buy(5, rise[99], T0 + 99)
    assert eng.position.adds == 0
    out = feed(eng, rise[100:], start=T0 + 100)
    assert out and out[0][1].reason.startswith("보유시간 초과")
    held = out[0][0] - (T0 + 99)
    assert held == pytest.approx(10 * p.trend_hold_mult)


# ---------------------------------------------------------------------------
# 한도 · 주문 결과
# ---------------------------------------------------------------------------

def test_loss_pause_blocks_then_releases_and_win_resets_streak():
    p = replace(P, max_consecutive_losses=2, pause_after_losses_sec=100, cooldown_sec=0)
    eng = ScalpEngine(p)
    feed(eng, FLAT)
    eng.confirm_buy(10, 100_000, T0 + 25)
    eng.confirm_sell(99_000, T0 + 26)
    eng.confirm_buy(10, 100_000, T0 + 27)
    eng.confirm_sell(101_000, T0 + 28)  # 수익 → 연속 손실 초기화
    assert eng._consec_losses == 0
    eng.confirm_buy(10, 100_000, T0 + 29)
    eng.confirm_sell(99_000, T0 + 30)
    eng.confirm_buy(10, 100_000, T0 + 31)
    eng.confirm_sell(99_000, T0 + 32)
    assert eng._pause_until == T0 + 132
    feed(eng, [100_000] * 5 + [100_500], start=T0 + 33)
    assert "일시 중지" in eng.last_block
    out = feed(eng, [100_000] * 25 + [100_600], start=T0 + 140)
    assert out and out[0][1].action == "BUY"


def test_order_failed_shorter_than_cooldown_keeps_cooldown_reason():
    eng = ScalpEngine(replace(P, cooldown_sec=30))
    eng.confirm_buy(1, 100_000, T0)
    eng.confirm_sell(100_000, T0 + 1)
    eng.order_failed(T0 + 2, retry_after_sec=1, reason="잠깐")
    assert eng._cooldown_until == T0 + 31 and eng._cooldown_reason == "청산 후 대기"
    assert eng.last_block == "잠깐"


def test_order_failed_while_holding_without_pending_delays_exit():
    eng = ScalpEngine(P)
    feed(eng, FLAT)
    eng.confirm_buy(10, 100_000, T0 + 25)
    eng.order_failed(T0 + 26, retry_after_sec=20, reason="확인 불가")
    assert eng._exit_retry_until == T0 + 46
    assert eng.on_tick(T0 + 30, 98_000) is None  # 손절 조건이어도 대기
    d = eng.on_tick(T0 + 46, 98_000)
    assert d and d.reason.startswith("손절")


def test_order_failed_add_keeps_position_and_buy_resets_pending():
    eng = ScalpEngine(P)
    eng.confirm_buy(9, 100_000, T0)
    eng.pending = "ADD"
    eng.order_failed(T0 + 1, retry_after_sec=7, reason="추가 거절")
    assert eng.position.qty == 9 and eng._add_retry_until == T0 + 8 and eng._exit_retry_until == 0
    eng2 = ScalpEngine(P)
    eng2.pending = "BUY"
    eng2.order_failed(T0, retry_after_sec=4)
    assert eng2.pending is None and eng2.position is None and eng2._exit_retry_until == 0
    assert eng2._cooldown_reason == "주문 실패 후 대기"


def test_reconcile_partial_and_pending_is_ignored():
    eng = ScalpEngine(P)
    assert eng.reconcile(0) is False  # 포지션 없음
    eng.confirm_buy(10, 100_000, T0)
    eng.pending = "SELL"
    assert eng.reconcile(3) is False and eng.position.qty == 10
    eng.pending = None
    assert eng.reconcile(10) is False
    assert eng.reconcile(3) is True and eng.position.qty == 3
    assert eng.reconcile(-1) is True and eng.position is None


def test_add_decision_guards():
    p = replace(P, max_adds=2, cooldown_sec=0, add_trigger_pct=0.15)
    eng = ScalpEngine(p)
    rise = [100_000 + 10 * i for i in range(30)]
    feed(eng, rise)
    eng.position = Position(qty=9, entry=100_000, entry_ts=T0, peak=100_300, last_lot=9)
    late = at(15, 11)
    assert eng._add_decision(late, 100_400, 100_390, None, None, None, None) is None  # 신규 금지 시각
    ts = T0 + 30
    assert eng._add_decision(ts, 100_400, 100_390, None, None, 100_000, 100_400) is None  # 스프레드 과대
    ok = eng._add_decision(ts, 100_400, 100_390, None, None, None, None)
    assert ok is not None and ok.qty == 4 and ok.reason.startswith("추가매수 1/2")
    trend = ScalpEngine(replace(p, trend_sec=60))
    feed(trend, rise)
    trend.position = Position(qty=9, entry=100_000, entry_ts=T0, peak=100_300, last_lot=9)
    trend._ema_trend = 200_000.0  # 추세선 아래
    assert trend._add_decision(ts, 100_400, 100_390, None, None, None, None) is None
    rev = ScalpEngine(replace(p, mode="reversion"))
    rev.position = Position(qty=9, entry=100_000, entry_ts=T0, peak=100_000)
    assert rev._add_decision(ts, 100_400, None, None, None, None, None) is None


# ---------------------------------------------------------------------------
# 청산 폭
# ---------------------------------------------------------------------------

def test_exit_targets_without_trailing():
    t = ScalpEngine(replace(ScalpParams(), trailing_pct=0)).exit_targets(14_245)
    assert t.trail_pct == 0
    assert t.trail_activate_pct == pytest.approx(max(0.10, 2 * 5 / 14_245 * 100))


def test_exit_targets_hold_scaling_is_capped_at_four_times():
    p = replace(ScalpParams(), min_tp_ticks=10, max_hold_sec=300)
    t = ScalpEngine(p).exit_targets(994)  # 익절 10칸 ≈ 1.0% → 배율 4 초과 → 4배 상한
    assert t.tp_pct == pytest.approx(10 / 994 * 100)
    assert t.max_hold_sec == 1200
    mid = ScalpEngine(replace(ScalpParams(), min_tp_ticks=3)).exit_targets(4_000)  # 3칸 = 0.375%
    assert 300 < mid.max_hold_sec < 1200
