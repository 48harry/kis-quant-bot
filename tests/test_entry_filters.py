"""세부 조정 파라미터 (2026-09-30): 돌파 폭·구간 폭·추격 한도, 연속 손실 중지 끄기, 설정 매핑·검증"""

from dataclasses import replace

import pytest

from strategy_builder.runtime import BotSettings, SettingsError
from strategy_builder.runtime.presets import PRESETS
from strategy_builder.runtime.settings import SCALP_FIELD_MAP
from strategy_builder.strategies import ScalpEngine, ScalpParams
from tests.test_pyramiding import PT, RISE, WARM, actions
from tests.test_scalper import FLAT, T0, P, feed

TICK = 5  # 100,000원 ETF 호가 단위 (호가 없이 넣으면 ETF 규칙)


def test_breakout_min_ticks_needs_margin_above_previous_high():
    eng = ScalpEngine(replace(P, breakout_min_ticks=2))
    assert feed(eng, FLAT + [100_000 + TICK]) == []  # 1칸 돌파는 무시
    assert eng.last_block == "돌파 폭 부족 (1칸 < 2칸)"
    out = feed(eng, [100_000 + 3 * TICK], start=T0 + 26)  # 직전 고가(1칸) + 2칸
    assert actions(out) == [("BUY", 9, "모멘텀")]


def test_breakout_min_ticks_one_keeps_old_behavior():
    assert ScalpParams().breakout_min_ticks == 1  # 엔진 기본은 예전과 같음 (설정 기본값은 2)
    eng = ScalpEngine(P)
    assert actions(feed(eng, FLAT + [100_000 + TICK])) == [("BUY", 9, "모멘텀")]


def test_min_range_ticks_skips_breakout_from_narrow_box():
    eng = ScalpEngine(replace(P, min_range_ticks=4))
    assert feed(eng, FLAT + [100_050]) == []  # 직전 20초가 평평 (폭 0칸)
    assert eng.last_block.startswith("돌파 구간 폭 부족 (0칸")
    eng = ScalpEngine(replace(P, min_range_ticks=4))
    box = [100_000, 99_980] * 13  # 폭 4칸
    assert actions(feed(eng, box + [100_050])) == [("BUY", 9, "모멘텀")]


def test_max_chase_blocks_entry_far_above_trend_line():
    eng = ScalpEngine(replace(P, max_chase_pct=0.1))  # trend_sec=0 이어도 추세 EMA 는 계속 갱신된다
    assert feed(eng, FLAT + [100_300]) == []
    assert eng.last_block.startswith("추격 매수 제한 (추세선 +0.30%")
    eng = ScalpEngine(replace(P, max_chase_pct=0.5))
    assert actions(feed(eng, FLAT + [100_300])) == [("BUY", 9, "모멘텀")]


def test_max_chase_does_not_apply_to_adds():
    eng = ScalpEngine(replace(PT, max_chase_pct=0.1))
    out = feed(eng, WARM + RISE[:40])
    assert [b[1] for b in actions(out) if b[0] == "BUY"] == [9, 4, 2]  # 추가매수는 추세선에서 멀어도 진행
    last_add = int(eng.position.last_add_ts - T0)
    probe = ScalpEngine(PT)  # 추세 EMA 는 가격만으로 정해진다 - 같은 가격열로 마지막 추가 시점의 이격 확인
    feed(probe, (WARM + RISE)[:last_add])
    probe.on_tick(T0 + last_add, (WARM + RISE)[last_add])
    assert (WARM + RISE)[last_add] / probe.indicators["ema_trend"] - 1 > 0.001


def test_consecutive_loss_pause_can_be_turned_off():
    def lose(eng, n):
        ts = T0 + 30
        for _ in range(n):
            eng.on_tick(ts, 100_000)
            eng.confirm_buy(5, 100_000, ts)
            eng.confirm_sell(99_000, ts + 1, "손절")
            ts += 100
        return ts

    on = ScalpEngine(P)
    feed(on, FLAT)
    end = lose(on, 3)
    assert on._pause_until > end  # 3연속 손실 → 중지
    off = ScalpEngine(replace(P, max_consecutive_losses=0))
    feed(off, FLAT)
    lose(off, 5)
    assert off._pause_until == 0


def test_settings_fine_tune_fields_mapped_and_in_every_preset():
    s = BotSettings.from_dict({
        "scalp_breakout_min_ticks": 3, "scalp_min_range_ticks": 4, "scalp_max_chase_pct": 0.15,
        "scalp_fast_sec": 5, "scalp_slow_sec": 120, "scalp_window_sec": 300, "scalp_reversion_z": 2.5,
        "scalp_trail_activate_pct": 0.2, "scalp_trend_hold_mult": 4, "scalp_max_consecutive_losses": 0,
        "scalp_pause_after_losses_sec": 900, "scalp_no_entry_after": "14:50"})
    p = s.scalp_params()
    assert (p.breakout_min_ticks, p.min_range_ticks, p.max_chase_pct, p.fast_sec, p.slow_sec) == (3, 4, 0.15, 5, 120)
    assert (p.window_sec, p.reversion_z, p.trail_activate_pct, p.trend_hold_mult) == (300, 2.5, 0.2, 4.0)
    assert (p.max_consecutive_losses, p.pause_after_losses_sec, p.no_entry_after) == (0, 900, "14:50")
    assert {"scalp_breakout_min_ticks", "scalp_max_chase_pct", "scalp_no_entry_after"} <= set(SCALP_FIELD_MAP)
    for pr in PRESETS:  # 진입 마감 시각은 운영 규칙이라 프리셋 밖
        assert "scalp_no_entry_after" not in pr.values and "scalp_breakout_min_ticks" in pr.values


@pytest.mark.parametrize("bad", [
    {"scalp_breakout_min_ticks": 0}, {"scalp_breakout_min_ticks": 21}, {"scalp_min_range_ticks": -1},
    {"scalp_max_chase_pct": 6}, {"scalp_fast_sec": 1}, {"scalp_slow_sec": 5000},
    {"scalp_fast_sec": 60, "scalp_slow_sec": 60}, {"scalp_window_sec": 10}, {"scalp_reversion_z": 0.4},
    {"scalp_trail_activate_pct": -0.1}, {"scalp_trend_hold_mult": 0.5}, {"scalp_max_consecutive_losses": 21},
    {"scalp_pause_after_losses_sec": 7201}, {"scalp_no_entry_after": "8:59"}, {"scalp_no_entry_after": "08:59"},
    {"scalp_no_entry_after": "15:21"}, {"scalp_no_entry_after": "25:00"}, {"scalp_no_entry_after": ""},
])
def test_settings_fine_tune_fields_validated(bad):
    with pytest.raises(SettingsError):
        BotSettings.from_dict(bad)


def test_old_settings_file_gets_filter_defaults():
    s = BotSettings.from_dict({"scalp_breakout_sec": 120})  # 새 필드가 없는 예전 파일
    assert (s.scalp_breakout_min_ticks, s.scalp_max_chase_pct, s.scalp_no_entry_after) == (2, 0.1, "15:10")


def test_entry_width_filters_do_not_block_adds_on_one_tick_rise():
    """돌파 폭·구간 폭 하한은 신규 진입만 - 한 칸씩 오르는 추세에서도 추가매수는 계속된다 (리뷰 지적)"""
    step = [100_015 + TICK * i for i in range(150)]  # 진입 3칸 돌파 뒤 틱마다 1칸
    base = actions(feed(ScalpEngine(PT), WARM + step))
    out = actions(feed(ScalpEngine(replace(PT, breakout_min_ticks=3, min_range_ticks=4)), WARM[:-8] + [99_980] + WARM[-7:] + step))
    assert [b[1] for b in base if b[0] == "BUY"] == [9, 4, 2]
    assert [b[1] for b in out if b[0] == "BUY"] == [9, 4, 2]


def test_turning_loss_pause_off_releases_active_pause_and_stops_counting():
    eng = ScalpEngine(P)
    feed(eng, FLAT)
    ts = T0 + 30
    for _ in range(3):
        eng.confirm_buy(5, 100_000, ts)
        eng.confirm_sell(99_000, ts + 1, "손절")
        ts += 20
    assert eng._pause_until > ts
    eng.params = replace(P, max_consecutive_losses=0)
    assert eng.on_tick(ts, 100_000) is None
    assert "연속" not in (eng.last_block or "")  # 0 으로 끄면 걸려 있던 중지도 풀린다
    for _ in range(5):  # 꺼 둔 동안의 손실은 세지 않는다
        eng.confirm_buy(5, 100_000, ts)
        eng.confirm_sell(99_000, ts + 1, "손절")
        ts += 20
    assert eng._consec_losses == 0
    eng.params = replace(P, max_consecutive_losses=3, cooldown_sec=0)
    assert eng._pause_until == 0.0  # 끈 동안 진입 판단에서 지워져 다시 켜도 중지가 되살아나지 않는다
    eng.confirm_buy(5, 100_000, ts)
    eng.confirm_sell(99_000, ts + 1, "손절")
    assert eng._pause_until == 0.0  # 다시 켜자마자 한 번의 손실로 멈추지 않음


def test_trend_hold_limit_is_fixed_at_entry():
    """보유 중 trend_hold_mult 를 줄여도 그 포지션의 추세 보유 한도는 진입 때 값 (청산 기준 고정)"""
    eng = ScalpEngine(replace(PT, max_adds=0, trend_hold_mult=8.0))
    rise = [100_050 + 10 * i for i in range(700)]
    out = feed(eng, WARM + rise[:620])  # 120초 × 5 = 600초 넘게 추세 보유
    assert actions(out) == [("BUY", 9, "모멘텀")]
    assert eng.position.targets.trend_hold_sec == 960
    eng.params = replace(eng.params, trend_hold_mult=4.0)
    out = feed(eng, rise[620:630], start=T0 + 650)
    assert out == []  # 4배(480초)로 바뀌었다면 바로 '보유시간 초과'


def test_tick_horizon_ignores_window_sec_in_momentum():
    eng = ScalpEngine(replace(P, window_sec=3600))
    feed(eng, [100_000] * 200)
    assert len(eng._ticks) <= P.breakout_sec + 6
    rev = ScalpEngine(replace(P, mode="reversion", window_sec=120))
    feed(rev, [100_000] * 200)
    assert len(rev._ticks) > 120
