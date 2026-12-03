import json
from dataclasses import replace
from datetime import datetime

import pandas as pd
import pytest

import main
from strategy_builder.core import data_fetcher
from strategy_builder.core.signal import Action
from strategy_builder.runtime import BOT_STATE, BotSettings
from strategy_builder.strategies import ScalpEngine, ScalpParams
from strategy_builder.strategies.scalper import summarize_trades

T0 = datetime(2026, 9, 29, 10, 0, 0).timestamp()
P = ScalpParams(fast_sec=5, slow_sec=20, breakout_sec=20, trend_sec=0, min_imbalance=0,
                order_amount=1_000_000, take_profit_pct=0.3, stop_loss_pct=0.2, trailing_pct=0.1,
                trail_activate_pct=0.15, max_hold_sec=120, cooldown_sec=10)


def feed(eng, prices, start=T0, step=1.0, **kw):
    """가격열을 1초 간격 틱으로 넣고, 결정이 나면 즉시 체결 처리. (ts, decision) 목록 반환"""
    out = []
    for i, px in enumerate(prices):
        ts = start + i * step
        d = eng.on_tick(ts, px, **kw)
        if d:
            out.append((ts, d))
            if d.action == "BUY":
                eng.confirm_buy(d.qty, px, ts)
            else:
                eng.confirm_sell(px, ts, d.reason)
    return out


FLAT = [100_000] * 25  # 워밍업 (slow_sec=20)


# ---------------------------------------------------------------------------
# 엔진
# ---------------------------------------------------------------------------

def test_warmup_then_breakout_buy_with_amount_based_qty():
    eng = ScalpEngine(P)
    assert feed(eng, [100_000] * 10) == []
    assert eng.last_block.startswith("지표 준비 중 (") and "남음" in eng.last_block
    ds = feed(eng, FLAT[10:] + [100_050, 100_100], start=T0 + 10)
    assert len(ds) == 1 and ds[0][1].action == "BUY"
    assert ds[0][1].qty == 9  # 1,000,000 // 100,100
    assert "돌파" in ds[0][1].reason and eng.trades_today == 1


@pytest.mark.parametrize("path,reason", [
    ([100_300, 100_350], "익절"),       # +0.3% 이상
    ([99_900, 99_780], "손절"),         # -0.2% 이하
    ([100_200, 100_080], "트레일링"),   # 고점 +0.2% 후 고점 대비 -0.1%
])
def test_exits(path, reason):
    eng = ScalpEngine(P)
    feed(eng, FLAT + [100_000])
    eng.confirm_buy(10, 100_000, T0 + 30)  # 수동 진입
    ds = feed(eng, path, start=T0 + 31)
    assert ds and ds[-1][1].action == "SELL" and ds[-1][1].reason.startswith(reason)
    assert eng.position is None and len(eng.trades) == 1


def test_time_stop_and_flatten_and_no_entry_after():
    eng = ScalpEngine(P)
    feed(eng, FLAT)
    eng.confirm_buy(5, 100_000, T0 + 25)
    ds = feed(eng, [100_010] * 130, start=T0 + 26)
    assert ds[-1][1].reason.startswith("보유시간")

    late = datetime(2026, 9, 29, 15, 20, 0).timestamp()
    eng2 = ScalpEngine(P)
    eng2.on_tick(late - 100, 100_000)
    eng2.confirm_buy(5, 100_000, late - 50)
    d = eng2.on_tick(late + 1, 100_000)
    assert d and d.reason.startswith("장 마감 정리")

    eng3 = ScalpEngine(P)
    after = datetime(2026, 9, 29, 15, 11, 0).timestamp()
    assert feed(eng3, FLAT + [101_000], start=after) == []
    assert "신규 진입 금지" in eng3.last_block


def test_daily_cap_cooldown_and_loss_pause():
    eng = ScalpEngine(replace(P, max_trades_per_day=1))
    feed(eng, FLAT + [100_100])
    eng.confirm_sell(100_100, T0 + 26)
    feed(eng, [100_500] * 20, start=T0 + 40)
    assert "하루 거래 한도" in eng.last_block

    eng = ScalpEngine(replace(P, max_consecutive_losses=2, pause_after_losses_sec=600, cooldown_sec=0))
    feed(eng, FLAT)
    for i in range(2):
        eng.confirm_buy(10, 100_000, T0 + 30 + i)
        eng.confirm_sell(99_000, T0 + 31 + i)
    feed(eng, [101_000, 101_500], start=T0 + 40)
    assert "일시 중지" in eng.last_block


def test_pending_blocks_and_order_failed_retry():
    eng = ScalpEngine(P)
    ds = []
    for i, px in enumerate(FLAT + [100_100, 100_200, 100_300]):
        d = eng.on_tick(T0 + i, px)
        if d:
            ds.append(d)
    assert len(ds) == 1 and eng.pending == "BUY"  # 결과 전까지 추가 결정 없음
    eng.order_failed(T0 + 28, retry_after_sec=5)
    assert eng.pending is None
    assert eng.on_tick(T0 + 29, 100_400) is None and eng.last_block == "주문 실패 후 대기"


def test_trend_filter_blocks_momentum_below_trend_ema():
    eng = ScalpEngine(replace(P, trend_sec=300))
    falling = [100_000 - i * 20 for i in range(200)]
    ds = feed(eng, falling + [falling[-1] + 150])  # 하락 추세 중 단기 반등 돌파
    assert ds == [] and "하락 추세" in eng.last_block


def test_reversion_entry_on_dip_and_bounce():
    eng = ScalpEngine(replace(P, mode="reversion", window_sec=60, reversion_z=2.0))
    base = [100_000 + (5 if i % 2 else -5) for i in range(70)]
    ds = feed(eng, base + [99_900, 99_920])
    assert ds and ds[0][1].action == "BUY" and "되돌림" in ds[0][1].reason


def test_reconcile_only_decreases():
    eng = ScalpEngine(P)
    eng.confirm_buy(10, 100_000, T0)
    eng.reconcile(25)  # 기존 보유분이 더 있어도 엔진 수량은 그대로
    assert eng.position.qty == 10
    eng.reconcile(4)
    assert eng.position.qty == 4
    eng.reconcile(0)
    assert eng.position is None


def test_new_day_resets_counters():
    eng = ScalpEngine(replace(P, max_trades_per_day=1))
    feed(eng, FLAT + [100_100])
    eng.confirm_sell(100_100, T0 + 26)
    next_day = datetime(2026, 9, 30, 10, 0, 0).timestamp()
    ds = feed(eng, FLAT + [100_100], start=next_day)
    assert ds and eng.trades_today == 1


def test_pnl_includes_costs():
    eng = ScalpEngine(replace(P, commission_pct=0.015, sell_tax_pct=0.18))
    eng.confirm_buy(10, 100_000, T0)
    t = eng.confirm_sell(100_300, T0 + 60)
    assert t.gross_pct == pytest.approx(0.3)
    assert t.net_pct == pytest.approx(0.3 - 0.03 - 0.18)
    assert summarize_trades([t])["trades"] == 1


# ---------------------------------------------------------------------------
# 봇 연동 (SignalClient)
# ---------------------------------------------------------------------------

class Positions:
    def __init__(self, qty=0):
        self.qty = qty

    def get_positions(self, refresh=False):
        return None

    def get_holding_quantity(self, code):
        return self.qty

    def fresh_holding_quantity(self, code):
        return self.qty

    def get_position(self, code):
        return {"eval_amount": 0}


class Exec:
    env_dv = "demo"

    def __init__(self, fail_sell=0):
        self.calls = []
        self.fail_sell = fail_sell
        self.position_manager = Positions(qty=100)

    def execute_signal(self, signal, verify_holding=True):
        self.calls.append((signal.action, signal.quantity, verify_holding, signal.reason))
        if signal.action == Action.SELL and self.fail_sell > 0:
            self.fail_sell -= 1
            failed = pd.DataFrame()
            failed.attrs.update(error_code="APBK0000", error_msg="거부", uncertain=False)  # 확정 거부
            return failed
        return pd.DataFrame([{"ODNO": str(len(self.calls))}])


class Reviewer:
    name = "stub"

    def __init__(self, approve=True):
        self.approve, self.calls = approve, 0

    def review(self, ctx):
        from strategy_builder.review import ReviewDecision
        self.calls += 1
        return ReviewDecision(self.approve, 0.7, "stub", ["t"])


@pytest.fixture
def scalp_env(monkeypatch, tmp_path):
    monkeypatch.setattr(main, "STRATEGY", "scalp")
    monkeypatch.setattr(main, "SCALP_PARAMS", P)
    monkeypatch.setattr(main, "MAX_POSITION_PCT", 50.0)
    monkeypatch.setattr(data_fetcher, "get_deposit", lambda env: {"total_eval": 100_000_000})
    monkeypatch.setattr(data_fetcher, "get_buyable_amount", lambda c, p, e: {"quantity": 1000})
    monkeypatch.setattr(data_fetcher, "get_daily_prices",
                        lambda c, days, env_dv: pd.DataFrame({"date": [f"2026{i:04d}" for i in range(30)],
                                                              "open": 1e5, "high": 1e5, "low": 1e5,
                                                              "close": [1e5 + i for i in range(30)], "volume": 1}))
    monkeypatch.setattr(main._market_extras, "get", lambda c, e: ([], pd.DataFrame()))
    clock = {"t": T0}
    monkeypatch.setattr(main.time, "time", lambda: clock["t"])
    BOT_STATE.reset()
    return clock


def run_ticks(client, clock, prices, start=None, ob=None):
    clock["t"] = start or clock["t"]
    for px in prices:
        client.on_tick(px, ob or {"total_bid_volume": 100, "total_ask_volume": 100,
                                  "bid_prices": [px - 5], "ask_prices": [px + 5]})
        clock["t"] += 1


def test_signal_client_scalp_round_trip(scalp_env):
    ex, rv = Exec(), Reviewer()
    c = main.SignalClient("069500", "KODEX 200", ex, main.KillSwitch(ex), rv)
    run_ticks(c, scalp_env, FLAT + [100_100] + [100_450])  # 돌파 매수 → +0.35% 익절
    buys = [x for x in ex.calls if x[0] == Action.BUY]
    sells = [x for x in ex.calls if x[0] == Action.SELL]
    assert len(buys) == 1 and buys[0][1] == 9
    assert len(sells) == 1 and sells[0][1] == 9 and sells[0][2] is False  # 엔진 수량으로, 잔고 확인 생략
    assert "익절" in sells[0][3] and rv.calls == 1
    row = next(s for s in BOT_STATE.snapshot()["stocks"] if s["code"] == "069500")
    assert row["trades_today"] == 1 and row["pnl_today"] > 0 and row["position"] is None
    kinds = [e["message"] for e in BOT_STATE.snapshot()["events"] if e["kind"] == "order"]
    assert any("초단타 매도" in m for m in kinds)


def test_regime_rejection_blocks_and_is_cached(scalp_env):
    ex, rv = Exec(), Reviewer(approve=False)
    c = main.SignalClient("069500", "K", ex, main.KillSwitch(ex), rv)
    run_ticks(c, scalp_env, FLAT + [100_100, 100_200, 100_300])
    assert ex.calls == [] and rv.calls == 1
    assert c.scalper.last_block == "시장 국면 검토 거절"


def test_regime_daily_fetch_failure_holds_briefly_not_as_rejection(scalp_env, monkeypatch):
    # 2026-10-28 실전: 끊김으로 일봉 조회가 실패하면 검토기를 부르지도 못했는데 '시장 국면 검토 거절'로 남고 300초 막혔다
    monkeypatch.setattr(main, "_daily_cache", {})
    daily = data_fetcher.get_daily_prices
    monkeypatch.setattr(data_fetcher, "get_daily_prices", lambda c, days, env_dv: pd.DataFrame())
    ex, rv = Exec(), Reviewer()
    c = main.SignalClient("069500", "K", ex, main.KillSwitch(ex), rv)
    run_ticks(c, scalp_env, FLAT + [100_100])
    assert ex.calls == [] and rv.calls == 0
    assert c.scalper.last_block == "국면 검토 보류 - 일봉 조회 실패"
    signals = [e["message"] for e in BOT_STATE.snapshot()["events"] if e["kind"] == "signal"]
    assert len(signals) == 1 and "원 - 국면 검토 보류 - 일봉 조회 실패 (신호:" in signals[0]
    monkeypatch.setattr(data_fetcher, "get_daily_prices", daily)  # 조회가 돌아오면 거절처럼 붙들지 않고 곧 다시 검토
    run_ticks(c, scalp_env, [100_100] * main.SCALP_REGIME_RETRY_SEC + [100_200])
    assert rv.calls == 1 and [x[0] for x in ex.calls] == [Action.BUY]


def test_insufficient_buyable_blocks(scalp_env, monkeypatch):
    monkeypatch.setattr(data_fetcher, "get_buyable_amount", lambda c, p, e: {"quantity": 2})
    ex = Exec()
    c = main.SignalClient("069500", "K", ex, main.KillSwitch(ex), None)
    run_ticks(c, scalp_env, FLAT + [100_100])
    assert ex.calls == [] and "매수 가능 수량 부족" in c.scalper.last_block


def test_sell_failure_is_retried(scalp_env):
    ex = Exec(fail_sell=1)
    c = main.SignalClient("069500", "K", ex, main.KillSwitch(ex), None)
    run_ticks(c, scalp_env, FLAT + [100_100, 100_450])
    assert c.scalper.position is not None  # 1차 매도 실패 → 포지션 유지
    run_ticks(c, scalp_env, [100_460] * 4)  # 2초 뒤 재시도
    sells = [x for x in ex.calls if x[0] == Action.SELL]
    assert len(sells) == 2 and c.scalper.position is None


def test_ticks_are_recorded(scalp_env, tmp_path, monkeypatch):
    from strategy_builder.runtime.logfiles import DailyJsonlWriter
    w = DailyJsonlWriter(tmp_path, "ticks", 30)
    monkeypatch.setattr(main, "_tick_writer", w)
    ex = Exec()
    c = main.SignalClient("069500", "K", ex, main.KillSwitch(ex), None)
    run_ticks(c, scalp_env, [100_000, 100_005])
    w.close()
    rows = [json.loads(line) for f in tmp_path.glob("ticks-*.jsonl") for line in f.read_text(encoding="utf-8").splitlines()]
    assert [r["price"] for r in rows] == [100_000, 100_005]
    assert rows[0]["bid1"] == 99_995 and rows[0]["ask_vol"] == 100 and rows[0]["code"] == "069500"


# ---------------------------------------------------------------------------
# 설정
# ---------------------------------------------------------------------------

def test_settings_apply_scalp_params_and_restart_on_strategy(monkeypatch):
    s = BotSettings.from_dict({"scalp_take_profit_pct": 0.4, "scalp_mode": "reversion", "scalp_trend_sec": 0})
    monkeypatch.setattr(main, "SCALP_PARAMS", ScalpParams())
    s.apply(main)
    assert main.SCALP_PARAMS.take_profit_pct == 0.4 and main.SCALP_PARAMS.mode == "reversion"
    assert main.SCALP_PARAMS.trend_sec == 0 and main.STRATEGY == "scalp"
    assert s.diff_requires_restart(replace(s, strategy="swing_rsi"))
    assert not s.diff_requires_restart(replace(s, scalp_take_profit_pct=0.5))


def test_old_settings_file_without_new_fields_loads(tmp_path):
    f = tmp_path / "bot_settings.json"
    f.write_text(json.dumps({"watchlist": {"069500": "KODEX 200"}, "rsi_buy_threshold": 25}), encoding="utf-8")
    s = BotSettings.load(f)
    assert s.rsi_buy_threshold == 25 and s.strategy == "scalp" and s.scalp_order_amount == 1_000_000


@pytest.mark.parametrize("patch", [{"strategy": "hft"}, {"scalp_stop_loss_pct": 0}, {"scalp_trend_sec": 30},
                                   {"scalp_order_amount": 100}])
def test_scalp_settings_validation(patch):
    from strategy_builder.runtime import SettingsError
    with pytest.raises(SettingsError):
        BotSettings.from_dict(patch)


def test_backtest_script_runs_on_bars(tmp_path):
    import sys
    sys.path.insert(0, str(tmp_path))
    from scripts.scalp_backtest import run, ticks_from_bars
    bars = pd.DataFrame({"t": [f"10{m:02d}00" for m in range(40)],
                         "open": [100_000 + m * 30 for m in range(40)], "high": [100_050 + m * 30 for m in range(40)],
                         "low": [99_980 + m * 30 for m in range(40)], "close": [100_030 + m * 30 for m in range(40)]})
    p = tmp_path / "bars.csv"
    bars.to_csv(p, index=False)
    ticks = list(ticks_from_bars(str(p), "2026-09-29"))
    eng = run(ticks, replace(P, slow_sec=60, breakout_sec=60))
    assert len(ticks) == 160 and eng.trades and eng.position is None


# ---------------------------------------------------------------------------
# 호가 칸 하한 (저가 인버스 ETF)
# ---------------------------------------------------------------------------

DEF = ScalpParams()  # 기본값: 익절 0.25 / 손절 0.15 / 트레일 0.10, 3칸 / 2칸


def test_exit_targets_use_tick_floor_for_low_priced_etf():
    t = ScalpEngine(DEF).exit_targets(994)  # KODEX 인버스: 1칸 = 1원 ≈ 0.1%
    assert t.tp_pct == pytest.approx(3 / 994 * 100, abs=1e-3)
    assert t.sl_pct == pytest.approx(2 / 994 * 100, abs=1e-3)
    assert t.trail_activate_pct >= t.trail_pct + 2 * t.tick_pct - 1e-9
    assert t.max_hold_sec > DEF.max_hold_sec


def test_exit_targets_unchanged_for_liquid_etf():
    t = ScalpEngine(DEF).exit_targets(14_245)  # KODEX 코스닥150: 1칸 = 5원 ≈ 0.035%
    assert (t.tp_pct, t.sl_pct, t.trail_pct, t.max_hold_sec) == pytest.approx((0.25, 0.15, 0.10, 300))
    assert t.trail_activate_pct == pytest.approx(0.10 + 2 * 5 / 14_245 * 100, abs=1e-3)  # 본전 청산 방지


def test_tick_floor_can_be_disabled():
    t = ScalpEngine(replace(DEF, min_tp_ticks=0, min_sl_ticks=0)).exit_targets(994)
    assert (t.tp_pct, t.sl_pct) == pytest.approx((0.25, 0.15))


def test_tick_size_learned_from_observed_spread():
    eng = ScalpEngine(DEF)
    eng.on_tick(T0, 30_000, best_bid=29_950, best_ask=30_000)  # 주식 50원 단위
    assert eng.tick_size(30_000) == 50
    assert ScalpEngine(DEF).tick_size(2_375) == 5 and ScalpEngine(DEF).tick_size(994) == 1


def test_one_tick_dip_does_not_stop_out_inverse():
    p = replace(P, take_profit_pct=0.25, stop_loss_pct=0.15, min_tp_ticks=3, min_sl_ticks=2)
    eng = ScalpEngine(p)
    out = feed(eng, [2_375] * 25 + [2_380, 2_375, 2_380, 2_375], best_bid=None)
    assert [d.action for _, d in out] == ["BUY"]  # 2,380 돌파 매수 → 2,375(−0.21%, 1칸)에서 손절 안 함
    assert eng.position.targets.sl_pct == pytest.approx(2 * 5 / 2_380 * 100, abs=1e-3)
    out = feed(eng, [2_370], start=T0 + 30)  # 2칸(−0.42%) 하락 → 손절
    assert out and out[0][1].reason.startswith("손절")


VOL = replace(DEF, vol_window_min=4, min_tp_ticks=0, min_sl_ticks=0)  # 변동성 폭 (호가 칸 하한 끔 - 폭만 본다)


def _bars(eng, minutes, rng=20, mid=10_000, start=T0, per_bar=4):
    """1분마다 per_bar 개 틱 (고가 mid+rng/2, 저가 mid-rng/2) → 1분 고저폭 rng/mid×100 %"""
    for m in range(minutes):
        for i in range(per_bar):
            px = mid + (rng / 2 if i % 2 else -rng / 2)
            eng.on_tick(start + m * 60 + i * 60 / per_bar, px)


def test_recent_vol_needs_switch_and_half_window_of_completed_bars():
    assert ScalpEngine(DEF).recent_vol_pct() is None  # 꺼짐
    eng = ScalpEngine(VOL)
    assert eng.recent_vol_pct() is None  # 봉 없음
    _bars(eng, 2)  # 완성 1개 + 진행 중 1개
    assert eng.recent_vol_pct() is None  # 창 4분의 절반(2개) 미만
    _bars(eng, 1, start=T0 + 120)
    assert eng.recent_vol_pct() == pytest.approx(0.2)  # 완성 2개, 진행 중인 분은 빼고


def test_recent_vol_uses_only_window_and_skips_thin_bars():
    eng = ScalpEngine(VOL)
    _bars(eng, 4, rng=40)  # 10:00~10:03 폭 0.4%
    _bars(eng, 3, rng=10, start=T0 + 240)  # 10:04~10:06 폭 0.1%
    _bars(eng, 1, rng=100, start=T0 + 420, per_bar=2)  # 10:07 틱 2개 - 고저폭 신뢰 못 해 제외
    eng.on_tick(T0 + 480, 10_000)  # 10:08 진행 중
    # 창 10:04~10:07: 0.1% 3개 (10:07 은 틱 부족), 10:03 이전은 창 밖
    assert eng.recent_vol_pct() == pytest.approx(0.1)


def test_recent_vol_resets_next_day_ignores_backward_clock_and_seed():
    eng = ScalpEngine(VOL)
    now = datetime.now().replace(hour=9, minute=0, second=0, microsecond=0).timestamp()
    eng.seed([(now + 60 * i, 10_000 + i) for i in range(30)])  # 1분 종가는 고저가가 없어 봉을 만들지 않는다
    assert not eng._bars
    _bars(eng, 3)
    eng.on_tick(T0 - 3600, 10_500)  # 시계가 뒤로 간 틱은 봉에 넣지 않는다
    assert [b[0] for b in eng._bars] == [int(T0 // 60) + i for i in range(3)]
    eng.on_tick(T0 + 86_400, 10_000)  # 다음 날 첫 틱: 어제 봉은 버린다
    assert len(eng._bars) == 1 and eng.recent_vol_pct() is None


def test_exit_targets_scale_with_recent_volatility():
    eng = ScalpEngine(VOL)
    _bars(eng, 5, rng=10)  # 1분 폭 0.1% (한낮 수준)
    t = eng.exit_targets(10_000)
    # 익절 0.1×3 = 0.3, 손절 0.1×2 = 0.2, 트레일 0.1×1 = 0.1, 발동선도 트레일과 같은 비율(1배)
    assert (t.tp_pct, t.sl_pct, t.trail_pct, t.trail_activate_pct) == pytest.approx((0.3, 0.2, 0.1, 0.1 + 2 * 0.05))  # 1칸 5원 = 0.05%
    assert t.vol_pct == pytest.approx(0.1) and t.max_hold_sec == DEF.max_hold_sec  # 폭과 흔들림이 같이 커져 보유시간 그대로

    calm = ScalpEngine(VOL)
    _bars(calm, 5, rng=2)  # 1분 폭 0.02% → 익절 0.06 이지만 설정 % 의 0.5배(0.125)가 하한
    t = calm.exit_targets(10_000)
    assert (t.tp_pct, t.sl_pct, t.trail_pct) == pytest.approx((0.125, 0.075, 0.05))
    assert t.max_hold_sec == DEF.max_hold_sec

    wild = ScalpEngine(VOL)
    _bars(wild, 5, rng=100)  # 1분 폭 1% → 설정 % 의 3배가 상한
    t = wild.exit_targets(10_000)
    assert (t.tp_pct, t.sl_pct, t.trail_pct) == pytest.approx((0.75, 0.45, 0.3))
    assert t.trail_activate_pct == pytest.approx(0.3 + 2 * 0.05)  # 발동선 ≥ 폭 + 2칸


def test_exit_targets_volatility_keeps_tick_floor_and_no_trailing():
    p = replace(VOL, min_tp_ticks=3, min_sl_ticks=2, trailing_pct=0)
    eng = ScalpEngine(p)
    _bars(eng, 5, rng=2, mid=1_000)  # 1분 폭 0.2%, 1칸 = 0.1% (저가 인버스)
    t = eng.exit_targets(1_000)
    assert t.tp_pct == pytest.approx(0.6)  # 0.2×3 = 0.6 (3칸 0.3 보다 큼)
    assert t.sl_pct == pytest.approx(0.4) and t.trail_pct == 0.0
    eng2 = ScalpEngine(replace(p, vol_tp_mult=0.5))
    _bars(eng2, 5, rng=2, mid=1_000)
    t = eng2.exit_targets(1_000)
    assert t.tp_pct == pytest.approx(0.3)  # 0.1(=0.2×0.5, 하한 0.125) < 3칸 → 3칸, 넓어진 만큼 보유시간 연장
    assert t.max_hold_sec == round(DEF.max_hold_sec * min(4.0, (0.3 / 0.125) ** 2))


def test_exit_targets_fall_back_to_fixed_until_bars_ready():
    t = ScalpEngine(VOL).exit_targets(10_000)
    assert (t.tp_pct, t.sl_pct, t.vol_pct) == (0.25, 0.15, None)


def test_settings_volatility_fields_validated_and_mapped():
    s = BotSettings.from_dict({"scalp_vol_window_min": 5, "scalp_vol_tp_mult": 2.5, "scalp_vol_sl_mult": 1.5,
                               "scalp_vol_trail_mult": 0.8})
    p = s.scalp_params()
    assert (p.vol_window_min, p.vol_tp_mult, p.vol_sl_mult, p.vol_trail_mult) == (5, 2.5, 1.5, 0.8)
    assert BotSettings().scalp_params().vol_window_min == 0  # 기본은 끔
    for bad in ({"scalp_vol_window_min": 1}, {"scalp_vol_window_min": 61}, {"scalp_vol_tp_mult": 0.4},
                {"scalp_vol_sl_mult": 11}, {"scalp_vol_trail_mult": 0.1}):
        with pytest.raises(ValueError):
            BotSettings.from_dict(bad)


def test_entry_any_time_of_day_without_windows():
    """진입 금지 구간 삭제(2026-10-21): 예전 기본 구간(09:30~11:00) 안에서도 진입·추가매수한다, 손절도 그대로"""
    start = datetime(2026, 9, 29, 10, 29, 34).timestamp()  # 26번째 틱(매수)이 10:29:59
    p = replace(P, max_adds=1, add_trigger_pct=0.05, cooldown_sec=0, take_profit_pct=5, trailing_pct=0)
    eng = ScalpEngine(p)
    assert [d.action for _, d in feed(eng, FLAT + [100_100], start=start)] == ["BUY"]
    feed(eng, [100_300, 100_500, 100_700], start=start + 26)
    assert eng.position.adds == 1
    out = feed(eng, [95_000], start=start + 30)
    assert [d.action for _, d in out] == ["SELL"]


def test_max_tick_pct_blocks_expensive_tick_codes():
    p = replace(P, max_tick_pct=0.08)
    inverse = ScalpEngine(p)  # 1,000원대: 1칸 1원 = 0.1%
    out = feed(inverse, [990] * 25 + [995], best_bid=None)
    assert out == [] and inverse.last_block.startswith("호가 1칸 0.10% > 0.08%")
    liquid = ScalpEngine(p)  # 10만원대: 1칸 5원 = 0.005%
    assert [d.action for _, d in feed(liquid, FLAT + [100_100])] == ["BUY"]
    assert ScalpEngine(replace(p, max_tick_pct=0)).params.max_tick_pct == 0  # 0 = 끔
    assert [d.action for _, d in feed(ScalpEngine(replace(p, max_tick_pct=0)), [990] * 25 + [995],
                                      best_bid=None)] == ["BUY"]


def test_settings_entry_gate_fields_validated_and_mapped():
    assert BotSettings().scalp_params().max_tick_pct == 0.08
    assert BotSettings.from_dict({"scalp_max_tick_pct": 0}).scalp_params().max_tick_pct == 0
    for bad in (-0.1, 5.1):
        with pytest.raises(ValueError):
            BotSettings.from_dict({"scalp_max_tick_pct": bad})


OPEN = datetime(2026, 9, 29, 9, 0, 0).timestamp()
RG = replace(P, regime_day_pct=1.0, regime_hour_pct=0.5)


def _minutes(eng, prices, start=OPEN):
    """1분마다 틱 1개."""
    for i, px in enumerate(prices):
        eng.on_tick(start + i * 60, px)


def test_day_regime_blocks_entry_with_hysteresis():
    eng = ScalpEngine(replace(RG, regime_hour_pct=0))
    _minutes(eng, [100_000, 99_500])  # 09:00 첫 틱이 시가
    assert eng.regime is None
    _minutes(eng, [98_950], start=OPEN + 120)  # -1.05%
    assert eng.regime == "일간 하락 (시가 대비 -1.05%)"
    _minutes(eng, [99_400], start=OPEN + 180)  # -0.6%: 기준 절반(-0.5%)까지 회복 전이라 유지
    assert eng.regime.startswith("일간 하락")
    _minutes(eng, [99_600], start=OPEN + 240)  # -0.4%: 풀림
    assert eng.regime is None


def test_day_regime_uses_given_open_and_ignores_pre_market_ticks():
    eng = ScalpEngine(replace(RG, regime_hour_pct=0))
    eng.on_tick(OPEN - 600, 50_000)  # 08:50 틱은 시가가 아님
    assert eng._day_open is None
    eng.set_day_open(0)  # 무시
    eng.set_day_open(101_000)
    eng.on_tick(OPEN + 60, 100_000)  # 시가 101,000 대비 -0.99%
    assert eng.regime is None and eng._day_open == 101_000
    eng.on_tick(OPEN + 120, 99_900)
    assert eng.regime == "일간 하락 (시가 대비 -1.09%)"
    eng.on_tick(OPEN + 86_400, 99_000)  # 다음 날: 국면·시가 초기화 (첫 틱이 새 시가)
    assert eng.regime is None and eng._day_open == 99_000


def test_hour_regime_needs_sixty_minutes_and_compares_with_price_an_hour_ago():
    eng = ScalpEngine(replace(RG, regime_day_pct=0))
    _minutes(eng, [100_000] * 60)  # 09:00~09:59
    _minutes(eng, [99_400], start=OPEN + 59 * 60)  # 09:59 값을 바꿔도 60분 전 기록이 없어 판단 안 함
    assert eng.regime is None
    _minutes(eng, [99_450], start=OPEN + 60 * 60)  # 10:00: 09:00(100,000) 대비 -0.55%
    assert eng.regime == "시간 하락 (60분 -0.55%)"
    _minutes(eng, [99_800], start=OPEN + 61 * 60)  # 09:01 대비 -0.2% → 절반(-0.25%) 넘게 회복해 풀림
    assert eng.regime is None


def test_hour_regime_finds_nearest_earlier_minute_across_gaps():
    eng = ScalpEngine(replace(RG, regime_day_pct=0))
    _minutes(eng, [100_000])  # 09:00
    eng.on_tick(OPEN + 30 * 60, 100_000)  # 09:30 (중간 분 없음)
    eng.on_tick(OPEN + 61 * 60, 99_400)  # 10:01: 60분 전(09:01) 기록 없음 → 그 이전 가장 가까운 09:00 가격
    assert eng.regime == "시간 하락 (60분 -0.60%)"
    eng.on_tick(OPEN + 61 * 60 - 3600 * 5, 1)  # 시계가 뒤로 간 틱은 분 기록에 넣지 않는다
    assert eng._minute_px[-1][0] == int((OPEN + 61 * 60) // 60)


def test_hour_regime_uses_seeded_minutes():
    now = datetime.now().replace(hour=10, minute=0, second=0, microsecond=0).timestamp()
    eng = ScalpEngine(replace(RG, regime_day_pct=0))
    eng.seed([(now - 60 * i, 100_000) for i in range(61, 0, -1)])  # 과거 61분 1분봉 종가
    eng.on_tick(now, 99_400)
    assert eng.regime == "시간 하락 (60분 -0.60%)"


def test_market_regime_blocks_entry_and_regime_turns_off_with_zero_thresholds():
    eng = ScalpEngine(P)  # 종목 자체 국면 끔
    eng.market_regime = "일간 하락 (시가 대비 -1.20%)"
    assert eng.down_regime() == "시장 일간 하락 (시가 대비 -1.20%)"
    assert feed(eng, FLAT + [100_100]) == []
    assert eng.last_block == "하락 국면 - 시장 일간 하락 (시가 대비 -1.20%)"
    eng.market_regime = None
    assert [d.action for _, d in feed(eng, [100_200], start=T0 + 26)] == ["BUY"]
    off = ScalpEngine(replace(P, regime_day_pct=0, regime_hour_pct=0))
    _minutes(off, [100_000] * 61 + [90_000])
    assert off.regime is None


@pytest.mark.parametrize("exit_on,regime,price,sold", [
    (True, True, 99_950, True), (True, True, 100_150, False), (False, True, 99_950, False),
    (True, False, 99_950, False),  # 국면이 정상이면 손실이어도 기존 규칙대로
])
def test_regime_exit_closes_only_losing_positions(exit_on, regime, price, sold):
    eng = ScalpEngine(replace(P, regime_exit=exit_on, take_profit_pct=5, stop_loss_pct=5, trailing_pct=0))
    assert [d.action for _, d in feed(eng, FLAT + [100_100])] == ["BUY"]
    eng.market_regime = "시간 하락 (60분 -0.60%)" if regime else None
    out = feed(eng, [price], start=T0 + 30)
    assert bool(out) is sold
    if sold:
        assert out[0][1].reason == "하락 국면 청산 -0.15% (시장 시간 하락 (60분 -0.60%))"


def test_settings_regime_fields_validated_mapped_and_applied(monkeypatch):
    s = BotSettings()
    p = s.scalp_params()
    assert (p.regime_day_pct, p.regime_hour_pct, p.regime_exit, s.scalp_regime_ref) == (1.0, 0.5, True, "069500")
    s = BotSettings.from_dict({"scalp_regime_day_pct": 0, "scalp_regime_hour_pct": 0, "scalp_regime_exit": False,
                               "scalp_regime_ref": "0091c0"})
    assert (s.scalp_params().regime_day_pct, s.scalp_params().regime_hour_pct) == (0, 0)
    monkeypatch.setattr(main, "REGIME_REF", "069500")
    s.apply(main)
    assert main.REGIME_REF == "0091C0"
    assert BotSettings.from_dict({"scalp_regime_ref": ""}).scalp_regime_ref == ""
    for bad in ({"scalp_regime_day_pct": 0.1}, {"scalp_regime_day_pct": 11}, {"scalp_regime_hour_pct": 0.05},
                {"scalp_regime_hour_pct": 11}, {"scalp_regime_ref": "12345"}, {"scalp_regime_ref": "kospi2"[:5]}):
        with pytest.raises(ValueError):
            BotSettings.from_dict(bad)


def test_settings_tick_floor_fields_validated_and_mapped():
    s = BotSettings.from_dict({"scalp_min_tp_ticks": 4, "scalp_min_sl_ticks": 3})
    assert (s.scalp_params().min_tp_ticks, s.scalp_params().min_sl_ticks) == (4, 3)
    with pytest.raises(ValueError):
        BotSettings.from_dict({"scalp_min_tp_ticks": 21})
