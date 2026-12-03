"""candlestick.py 전 탐지기 커버리지 테스트 (트리거 / 경계 위반 / 중립 / 엣지 케이스)

탐지기는 PATTERN_DETECTORS 로 직접 호출해 _avg_body 허용오차를 행 구성만으로 통제한다.
행은 (open, high, low, close), 오래된 것 → 최근 순.
"""

import math

import pandas as pd
import pytest

from strategy_builder.core import candlestick as cs
from strategy_builder.core.candlestick import MIN_CANDLES, PATTERN_DETECTORS, detect_pattern


def candles(*rows: tuple) -> pd.DataFrame:
    return pd.DataFrame(list(rows), columns=["open", "high", "low", "close"])


FLAT = (100, 100, 100, 100)  # 범위 0 캔들
NORMAL = (100, 105, 95, 102)  # 평범한 캔들

# 재사용 행
BEAR10 = (110, 111, 99, 100)  # 음봉 몸통 10
BULL10 = (100, 111, 99, 110)  # 양봉 몸통 10

BULL_TRIPLE = [(110, 111, 104, 105), (105, 106, 99, 100), (100, 107, 99, 106)]  # 음·음·양, c3 > c1
BULL_TRIPLE_FAIL = [(110, 111, 104, 105), (105, 106, 99, 100), (100, 105, 99, 104)]  # c3 < c1
BEAR_TRIPLE = [(100, 106, 99, 105), (105, 111, 104, 110), (110, 111, 103, 104)]  # 양·양·음, c3 < c1
BEAR_TRIPLE_FAIL = [(100, 106, 99, 105), (105, 111, 104, 110), (110, 111, 105, 106)]  # c3 > c1

TASUKI_UP = [(100, 106, 99, 105), (107, 113, 106, 112), (111, 112, 107, 108)]
TASUKI_DOWN = [(110, 111, 104, 105), (103, 104, 97, 98), (99, 103, 98, 102)]
TASUKI_NOGAP = [(100, 106, 99, 105), (104, 110, 103, 109), (108, 109, 104, 105)]

SIMPLE_BULLISH = [
    "three_stars_in_south", "unique_three_river", "breakaway", "mat_hold",
    "rising_three_methods", "ladder_bottom", "concealing_baby_swallow",
]
SIMPLE_BEARISH = ["advance_block", "stalled_pattern", "deliberation", "falling_three_methods"]


CASES = [
    # ---- doji: body/range < 0.1
    ("doji", [(100, 110, 90, 100.5)], 1, "hit"),
    ("doji", [(100, 110, 90, 102)], 0, "body_exactly_10pct"),
    ("doji", [(100, 110, 90, 105)], 0, "big_body"),
    ("doji", [FLAT], 0, "zero_range"),
    # ---- dragonfly_doji
    ("dragonfly_doji", [(100, 100.5, 90.5, 100.3)], 1, "hit"),
    ("dragonfly_doji", [(100, 110, 99.5, 100.2)], 0, "upper_shadow"),
    ("dragonfly_doji", [(100, 110, 90, 105)], 0, "big_body"),
    ("dragonfly_doji", [FLAT], 0, "zero_range"),
    # ---- gravestone_doji
    ("gravestone_doji", [(100, 110, 100, 100.2)], -1, "hit"),
    ("gravestone_doji", [(100, 100.5, 90.5, 100.3)], 0, "dragonfly_shape"),
    ("gravestone_doji", [FLAT], 0, "zero_range"),
    # ---- long_legged_doji / rickshaw_man
    ("long_legged_doji", [(100, 110, 90, 100.5)], 1, "hit"),
    ("long_legged_doji", [(100, 110, 99, 100.5)], 0, "short_lower"),
    ("long_legged_doji", [FLAT], 0, "zero_range"),
    ("rickshaw_man", [(100, 110, 90, 100.5)], 1, "hit"),
    ("rickshaw_man", [(100, 110, 99, 100.5)], 0, "short_lower"),
    # ---- hammer: ls >= 2b, us <= 0.3b  (b=10)
    ("hammer", [(100, 113, 80, 110)], 1, "ls_exactly_2b_us_exactly_0.3b"),
    ("hammer", [(100, 113, 81, 110)], 0, "ls_below_2b"),
    ("hammer", [(100, 114, 80, 110)], 0, "us_above_0.3b"),
    ("hammer", [(100, 105, 90, 100)], 0, "zero_body"),
    ("hammer", [FLAT], 0, "zero_range"),
    ("hanging_man", [(100, 113, 80, 110)], -1, "hit"),
    ("hanging_man", [(100, 113, 81, 110)], 0, "ls_below_2b"),
    ("hanging_man", [(100, 105, 90, 100)], 0, "zero_body"),
    ("hanging_man", [FLAT], 0, "zero_range"),
    # ---- inverted_hammer / shooting_star: us >= 2b, ls <= 0.3b
    ("inverted_hammer", [(100, 130, 97, 110)], 1, "boundary_hit"),
    ("inverted_hammer", [(100, 129, 97, 110)], 0, "us_below_2b"),
    ("inverted_hammer", [(100, 130, 96, 110)], 0, "ls_above_0.3b"),
    ("inverted_hammer", [FLAT], 0, "zero_body"),
    ("shooting_star", [(100, 130, 97, 110)], -1, "hit"),
    ("shooting_star", [(100, 129, 97, 110)], 0, "us_below_2b"),
    ("shooting_star", [FLAT], 0, "zero_body"),
    # ---- marubozu
    ("marubozu", [(100, 110, 100, 110)], 1, "bull"),
    ("marubozu", [(110, 110, 100, 100)], -1, "bear"),
    ("marubozu", [(100, 120, 100, 119)], 0, "upper_exactly_5pct"),
    ("marubozu", [(100, 110, 99, 110)], 0, "lower_shadow"),
    ("marubozu", [FLAT], 0, "zero_range"),
    # ---- closing_marubozu
    ("closing_marubozu", [(100, 110, 95, 110)], 1, "bull"),
    ("closing_marubozu", [(110, 115, 100, 100)], -1, "bear"),
    ("closing_marubozu", [(100, 115, 95, 110)], 0, "bull_upper_shadow"),
    ("closing_marubozu", [(110, 115, 95, 100)], 0, "bear_lower_shadow"),
    ("closing_marubozu", [(100, 105, 95, 100)], 0, "doji"),
    ("closing_marubozu", [FLAT], 0, "zero_range"),
    # ---- opening_marubozu
    ("opening_marubozu", [(100, 115, 100, 110)], 1, "bull"),
    ("opening_marubozu", [(110, 110, 95, 100)], -1, "bear"),
    ("opening_marubozu", [(100, 115, 95, 110)], 0, "bull_lower_shadow"),
    ("opening_marubozu", [(110, 115, 95, 100)], 0, "bear_upper_shadow"),
    ("opening_marubozu", [FLAT], 0, "zero_range"),
    # ---- spinning_top
    ("spinning_top", [(100, 110, 90, 102)], 1, "hit"),
    ("spinning_top", [(100, 110, 90, 106)], 0, "body_exactly_30pct"),
    ("spinning_top", [(100, 102, 90, 101)], 0, "upper_equals_body"),
    ("spinning_top", [FLAT], 0, "zero_range"),
    # ---- high_wave
    ("high_wave", [(100, 110, 90, 102)], 1, "hit"),
    ("high_wave", [(100, 110, 90, 103)], 0, "body_exactly_15pct"),
    ("high_wave", [(100, 110, 99, 102)], 0, "short_lower"),
    ("high_wave", [FLAT], 0, "zero_range"),
    # ---- belt_hold: b > 1.5 * avg(10)
    ("belt_hold", [(100, 101, 99, 101)] * 3 + [(100, 110, 100, 110)], 1, "bull"),
    ("belt_hold", [(100, 101, 99, 101)] * 3 + [(110, 110, 100, 100)], -1, "bear"),
    ("belt_hold", [(100, 101, 99, 101)] * 3 + [(100, 110, 95, 110)], 0, "bull_lower_shadow"),
    ("belt_hold", [(100, 101, 99, 101)] * 3 + [(110, 115, 100, 100)], 0, "bear_upper_shadow"),
    ("belt_hold", [(100, 101, 99, 101)] * 4, 0, "small_body"),
    ("belt_hold", [FLAT] * 4, 0, "all_flat_avg_fallback"),
    # ---- engulfing
    ("engulfing", [(105, 106, 99, 100), (100, 106, 99, 105)], 1, "equal_edges_bull"),
    ("engulfing", [(100, 106, 99, 105), (104, 105, 100, 101)], 0, "bear_inside"),
    ("engulfing", [(105, 106, 99, 100), (101, 104, 100, 103)], 0, "bull_inside"),
    # ---- harami
    ("harami", [BEAR10, (102, 106, 101, 105)], 1, "bull"),
    ("harami", [BULL10, (108, 109, 102, 104)], -1, "bear"),
    ("harami", [BEAR10, (100, 112, 99, 110)], 0, "second_not_smaller"),
    ("harami", [(100, 101, 99, 100), (100, 100.5, 99.5, 100.2)], 0, "first_zero_body"),
    ("harami", [BEAR10, (95, 99, 94, 98)], 0, "bull_outside_body"),
    ("harami", [BULL10, (115, 116, 111, 112)], 0, "bear_outside_body"),
    # ---- harami_cross
    ("harami_cross", [BEAR10, (105, 107, 103, 105.1)], 1, "bull"),
    ("harami_cross", [BULL10, (105, 107, 103, 105.1)], -1, "bear"),
    ("harami_cross", [BEAR10, (102, 106, 101, 105)], 0, "not_doji"),
    ("harami_cross", [BEAR10, (115, 117, 113, 115.1)], 0, "doji_outside"),
    ("harami_cross", [(100, 101, 99, 100), (100, 101, 99, 100.05)], 0, "first_zero_body"),
    ("harami_cross", [BEAR10, (105, 105, 105, 105)], 0, "second_zero_range"),
    # ---- piercing (mid1 = 105)
    ("piercing", [BEAR10, (98, 108, 97, 107)], 1, "hit"),
    ("piercing", [BEAR10, (98, 106, 97, 105)], 0, "close_exactly_mid"),
    ("piercing", [BEAR10, (98, 112, 97, 111)], 0, "close_above_open1"),
    ("piercing", [BEAR10, (101, 108, 100, 107)], 0, "no_gap_down"),
    # ---- dark_cloud_cover
    ("dark_cloud_cover", [BULL10, (112, 113, 102, 103)], -1, "hit"),
    ("dark_cloud_cover", [BULL10, (112, 113, 104, 105)], 0, "close_exactly_mid"),
    ("dark_cloud_cover", [BEAR10, (112, 113, 102, 103)], 0, "first_bear"),
    # ---- counterattack / meeting_lines: |c2-c1| < 0.05*avg  (avg 10 → tol 0.5)
    ("counterattack", [BEAR10, (90, 101, 89, 100)], 1, "bull"),
    ("counterattack", [BULL10, (120, 121, 109, 110)], -1, "bear"),
    ("counterattack", [BEAR10, (90.6, 101, 89, 100.6)], 0, "diff_over_tol"),
    ("counterattack", [BEAR10, (90.4, 101, 89, 100.4)], 1, "diff_under_tol"),
    ("counterattack", [BULL10, (100, 111, 99, 110)], 0, "same_colour"),
    ("meeting_lines", [BEAR10, (90, 101, 89, 100)], 1, "bull"),
    ("meeting_lines", [BULL10, (120, 121, 109, 110)], -1, "bear"),
    ("meeting_lines", [BEAR10, (90.6, 101, 89, 100.6)], 0, "diff_over_tol"),
    # ---- tweezer
    ("tweezer_top", [BULL10, (110, 111, 100, 101)], -1, "hit"),
    ("tweezer_top", [BULL10, (110, 115, 100, 101)], 0, "highs_differ"),
    ("tweezer_top", [BULL10, (101, 111, 100, 110)], 0, "second_bull"),
    ("tweezer_bottom", [BEAR10, (100, 110, 99, 109)], 1, "hit"),
    ("tweezer_bottom", [BEAR10, (100, 110, 95, 109)], 0, "lows_differ"),
    # ---- on_neck / in_neck / thrusting
    ("on_neck", [BEAR10, (95, 99.1, 94, 99)], -1, "hit"),
    ("on_neck", [BEAR10, (95, 101, 94, 100)], 0, "close_off_low"),
    ("in_neck", [BEAR10, (95, 100.5, 94, 100)], -1, "hit"),
    ("in_neck", [BEAR10, (95, 103, 94, 102)], 0, "close_off_close"),
    ("thrusting", [BEAR10, (95, 104, 94, 103)], -1, "hit"),
    ("thrusting", [BEAR10, (95, 107, 94, 106)], 0, "above_mid"),
    ("thrusting", [BEAR10, (95, 101, 94, 100)], 0, "close_equals_c1"),
    # ---- separating_lines
    ("separating_lines", [BEAR10, (110, 121, 109, 120)], 1, "bull"),
    ("separating_lines", [BULL10, (100, 101, 89, 90)], -1, "bear"),
    ("separating_lines", [BEAR10, (105, 116, 104, 115)], 0, "opens_differ"),
    # ---- kicking / kicking_by_length
    ("kicking", [(110, 110, 100, 100), (115, 125, 115, 125)], 1, "bull"),
    ("kicking", [(100, 110, 100, 110), (95, 95, 85, 85)], -1, "bear"),
    ("kicking", [(110, 110, 100, 100), (105, 115, 105, 115)], 0, "bull_open_not_higher"),
    ("kicking", [(110, 115, 95, 100), (115, 125, 115, 125)], 0, "first_not_marubozu"),
    ("kicking", [FLAT, (115, 125, 115, 125)], 0, "zero_range"),
    ("kicking_by_length", [(110, 110, 100, 100), (115, 125, 115, 125)], 1, "bull"),
    # ---- matching / side-by-side
    ("matching_low", [BEAR10, (105, 106, 99, 100)], 1, "hit"),
    ("matching_low", [BEAR10, (105, 106, 99, 101)], 0, "closes_differ"),
    ("matching_high", [BULL10, (105, 111, 104, 110)], -1, "hit"),
    ("matching_high", [BULL10, (105, 111, 104, 109)], 0, "closes_differ"),
    ("gap_side_by_side_white", [BULL10, (100, 112, 99, 111)], 1, "hit"),
    ("gap_side_by_side_white", [BULL10, (105, 116, 104, 115)], 0, "opens_differ"),
    ("side_by_side_white_lines", [BULL10, (100, 112, 99, 111)], 1, "hit"),
    ("side_by_side_white_lines", [BEAR10, (100, 112, 99, 111)], 0, "first_bear"),
    # ---- homing_pigeon
    ("homing_pigeon", [BEAR10, (108, 109, 101, 102)], 1, "hit"),
    ("homing_pigeon", [BEAR10, (112, 113, 99, 101)], 0, "outside_body"),
    ("homing_pigeon", [BEAR10, (102, 109, 101, 108)], 0, "second_bull"),
    # ---- dojistar
    ("dojistar", [BULL10, (112, 114, 110, 112.1)], -1, "bear"),
    ("dojistar", [BEAR10, (98, 100, 96, 98.1)], 1, "bull"),
    ("dojistar", [BULL10, (108, 110, 106, 108.1)], 0, "bull_no_gap"),
    ("dojistar", [BEAR10, (102, 104, 100, 102.1)], 0, "bear_no_gap"),
    ("dojistar", [BULL10, (112, 116, 111, 115)], 0, "not_doji"),
    ("dojistar", [BULL10, (112, 112, 112, 112)], 0, "zero_range"),
    # ---- morning / evening star
    ("morning_star", [BEAR10, (98, 99, 96, 97.5), (99, 108, 98, 107)], 1, "hit"),
    ("morning_star", [BEAR10, (98, 99, 96, 97.5), (99, 105, 98, 104)], 0, "below_mid"),
    ("morning_star", [BEAR10, (98, 99, 90, 92), (99, 108, 98, 107)], 0, "middle_too_big"),
    ("morning_doji_star", [BEAR10, (98, 99, 96, 98.1), (99, 108, 98, 107)], 1, "hit"),
    ("morning_doji_star", [BEAR10, (98, 99, 96, 98.5), (99, 108, 98, 107)], 0, "middle_not_doji"),
    ("morning_doji_star", [BEAR10, (98, 98, 98, 98), (99, 108, 98, 107)], 0, "middle_zero_range"),
    ("evening_star", [BULL10, (112, 114, 111, 112.5), (111, 112, 102, 103)], -1, "hit"),
    ("evening_star", [BULL10, (112, 114, 111, 112.5), (111, 112, 105, 106)], 0, "above_mid"),
    ("evening_doji_star", [BULL10, (112, 114, 111, 112.1), (111, 112, 102, 103)], -1, "hit"),
    ("evening_doji_star", [BULL10, (112, 114, 111, 113), (111, 112, 102, 103)], 0, "middle_not_doji"),
    # ---- three soldiers / crows
    ("three_white_soldiers", [(100, 104, 99, 103), (103, 107, 102, 102.5), (106, 110, 105, 109)], 0, "one_bear"),
    ("three_white_soldiers", [(100, 104, 99, 103), (101, 104, 100, 102), (106, 110, 105, 109)], 0, "close_not_rising"),
    ("three_black_crows", [(110, 111, 104, 105), (105, 106, 99, 100), (100, 101, 94, 95)], -1, "hit"),
    ("three_black_crows", [(110, 111, 104, 105), (105, 106, 99, 100), (100, 102, 99, 101)], 0, "third_bull"),
    ("three_black_crows", [(110, 111, 104, 105), (105, 106, 99, 100), (103, 104, 100, 101)], 0, "close_not_falling"),
    # ---- three_inside
    ("three_inside", [BEAR10, (102, 106, 101, 105), (105, 112, 104, 111)], 1, "up"),
    ("three_inside", [BEAR10, (102, 106, 101, 105), (105, 106, 98, 99)], 0, "up_no_confirm"),
    ("three_inside", [BULL10, (108, 109, 102, 104), (104, 105, 98, 99)], -1, "down"),
    ("three_inside", [BULL10, (108, 109, 102, 104), (104, 113, 103, 112)], 0, "down_no_confirm"),
    ("three_inside", [BULL10, BULL10, BULL10], 0, "no_harami"),
    # ---- three_outside
    ("three_outside", [(100, 106, 99, 105), (106, 107, 98, 99), (99, 100, 94, 95)], -1, "down"),
    ("three_outside", [(100, 106, 99, 105), (106, 107, 98, 99), (99, 104, 98, 103)], 0, "down_no_confirm"),
    ("three_outside", [(105, 106, 99, 100), (99, 108, 98, 107), (107, 108, 100, 101)], 0, "up_no_confirm"),
    ("three_outside", [BULL10, BULL10, BULL10], 0, "no_engulfing"),
    # ---- abandoned_baby
    ("abandoned_baby", [(110, 111, 100, 101), (95, 97, 93, 95.1), (99, 106, 98, 105)], 1, "bull"),
    ("abandoned_baby", [(100, 110, 99, 109), (115, 117, 113, 115.1), (111, 112, 104, 105)], -1, "bear"),
    ("abandoned_baby", [(110, 111, 100, 101), (95, 95, 95, 95), (99, 106, 98, 105)], 0, "zero_range_middle"),
    ("abandoned_baby", [(110, 111, 100, 101), (95, 97, 93, 97), (99, 106, 98, 105)], 0, "middle_not_doji"),
    ("abandoned_baby", [(110, 111, 100, 101), (99, 101, 98, 99.1), (99, 106, 98, 105)], 0, "no_first_gap"),
    # ---- tasuki family
    ("tasuki_gap", TASUKI_UP, 1, "up"),
    ("tasuki_gap", TASUKI_DOWN, -1, "down"),
    ("tasuki_gap", TASUKI_NOGAP, 0, "no_gap"),
    ("up_down_gap_three_methods", TASUKI_UP, 1, "up"),
    ("up_down_gap_three_methods", TASUKI_DOWN, -1, "down"),
    ("downside_tasuki_gap", TASUKI_DOWN, -1, "down"),
    ("downside_tasuki_gap", TASUKI_UP, 0, "up_ignored"),
    ("upside_tasuki_gap", TASUKI_UP, 1, "up"),
    ("upside_tasuki_gap", TASUKI_DOWN, 0, "down_ignored"),
    # ---- upside_gap_two_crows / two_crows
    ("upside_gap_two_crows", [(100, 106, 99, 105), (108, 109, 106, 107), (109, 110, 105, 106)], -1, "hit"),
    ("upside_gap_two_crows", [(100, 106, 99, 105), (108, 109, 106, 107), (107.5, 108, 106.5, 107.2)], 0, "no_engulf"),
    ("two_crows", [(100, 106, 99, 105), (108, 109, 103, 104), (104, 105, 102, 103)], -1, "hit"),
    ("two_crows", [(100, 106, 99, 105), (108, 109, 103, 104), (107, 108, 105, 106)], 0, "close_above_c1"),
    # ---- three_line_strike
    ("three_line_strike", [(115, 116, 109, 110), (110, 111, 104, 105), (105, 106, 99, 100), (99, 117, 98, 116)], 1, "bull"),
    ("three_line_strike", [(115, 116, 109, 110), (110, 111, 104, 105), (105, 106, 99, 100), (99, 115, 98, 114)], 0, "bull_short"),
    ("three_line_strike", [(100, 106, 99, 105), (105, 111, 104, 110), (110, 116, 109, 115), (116, 117, 98, 99)], -1, "bear"),
    ("three_line_strike", [(100, 106, 99, 105), (105, 111, 104, 110), (110, 116, 109, 115), (116, 117, 100, 101)], 0, "bear_short"),
    ("three_line_strike", [(115, 116, 109, 110), (110, 111, 104, 105), (105, 106, 99, 100)], 0, "only_3_rows"),
    ("three_line_strike", [BULL10, BEAR10, BULL10, BEAR10], 0, "mixed"),
    # ---- stick_sandwich
    ("stick_sandwich", [BEAR10, (100, 109, 99, 108), (108, 109, 99, 100)], 1, "hit"),
    ("stick_sandwich", [BEAR10, (100, 109, 99, 108), (108, 109, 101, 102)], 0, "closes_differ"),
    # ---- tristar
    ("tristar", [(100, 102, 98, 100.1), (99, 101, 96, 99.1), (100, 102, 98, 100.1)], 1, "bull"),
    ("tristar", [(100, 102, 98, 100.1), (101, 104, 99, 101.1), (100, 102, 98, 100.1)], -1, "bear"),
    ("tristar", [(100, 102, 98, 100.1)] * 3, 0, "flat_dojis"),
    ("tristar", [(100, 102, 98, 100.1), (100, 110, 90, 105), (100, 102, 98, 100.1)], 0, "middle_not_doji"),
    ("tristar", [(100, 102, 98, 100.1), (100, 102, 98, 100.1), FLAT], 0, "zero_range"),
    # ---- identical_three_crows
    ("identical_three_crows", [(110, 111, 104, 105), (105, 106, 99, 100), (100, 101, 94, 95)], -1, "hit"),
    ("identical_three_crows", [(110, 111, 104, 105), (107, 108, 99, 100), (100, 101, 94, 95)], 0, "open_gap"),
    ("identical_three_crows", [(110, 111, 104, 105), (105, 106, 99, 100), (100, 102, 99, 101)], 0, "third_bull"),
]

for _name in SIMPLE_BULLISH:
    CASES += [
        (_name, BULL_TRIPLE, 1, "hit"),
        (_name, BULL_TRIPLE_FAIL, 0, "c3_below_c1"),
        (_name, BEAR_TRIPLE, 0, "wrong_colours"),
    ]
for _name in SIMPLE_BEARISH:
    CASES += [
        (_name, BEAR_TRIPLE, -1, "hit"),
        (_name, BEAR_TRIPLE_FAIL, 0, "c3_above_c1"),
        (_name, BULL_TRIPLE, 0, "wrong_colours"),
    ]


@pytest.mark.parametrize(
    "name,rows,expected",
    [pytest.param(n, r, e, id=f"{n}-{i}") for n, r, e, i in CASES],
)
def test_detector_table(name: str, rows: list, expected: int) -> None:
    assert PATTERN_DETECTORS[name](candles(*rows)) == expected


def test_every_detector_has_a_table_case() -> None:
    covered = {n for n, *_ in CASES}
    assert set(PATTERN_DETECTORS) - covered == set()


def test_registry_has_66_detectors_all_callable() -> None:
    assert len(PATTERN_DETECTORS) == 66
    assert all(callable(f) for f in PATTERN_DETECTORS.values())


# ---------------------------------------------------------------------------
# detect_pattern 엣지 케이스
# ---------------------------------------------------------------------------

DOJI = (100, 110, 90, 100.5)


def test_min_candles_boundary() -> None:
    assert MIN_CANDLES == 4
    assert detect_pattern(candles(*[DOJI] * (MIN_CANDLES - 1)), "doji") == 0
    assert detect_pattern(candles(*[DOJI] * MIN_CANDLES), "doji") == 1


def test_detect_pattern_returns_plain_int() -> None:
    result = detect_pattern(candles(*[NORMAL] * 3, (100, 113, 80, 110)), "hanging_man")
    assert result == -1 and type(result) is int


# 아래 전 패턴 검사는 conftest autouse 픽스처 비용 때문에 파라미터화 대신 루프로 돈다.
_NAN = float("nan")


@pytest.mark.parametrize(
    "rows",
    [
        pytest.param([FLAT] * 5, id="flat_zero_range"),
        pytest.param([(_NAN,) * 4] * 5, id="all_nan"),
        pytest.param([NORMAL] * 4 + [(_NAN,) * 4], id="last_row_nan"),
    ],
)
def test_degenerate_series_is_neutral_for_every_pattern(rows: list) -> None:
    """범위 0(나눗셈 경로)·NaN 입력에서 예외 없이 모든 패턴 0"""
    df = candles(*rows)
    hits = {p: detect_pattern(df, p) for p in PATTERN_DETECTORS}
    assert {p: v for p, v in hits.items() if v != 0} == {}


@pytest.mark.parametrize("missing", ["open", "high", "low", "close"])
def test_missing_column_swallowed_for_every_pattern(missing: str) -> None:
    df = candles(*[NORMAL] * 5).drop(columns=[missing])
    for pattern_id in PATTERN_DETECTORS:
        assert detect_pattern(df, pattern_id) == 0, pattern_id


def test_non_numeric_values_swallowed() -> None:
    df = candles(*[NORMAL] * 4, ("x", "y", "z", "w"))  # float("x") → ValueError
    assert detect_pattern(df, "doji") == 0
    df2 = candles(*[NORMAL] * 4)
    df2["open"] = df2["open"].astype(object)
    df2.at[3, "open"] = {}  # float({}) → TypeError
    assert detect_pattern(df2, "doji") == 0


def test_unexpected_exception_type_propagates() -> None:
    """삼키는 예외 목록 밖(예: RuntimeError)은 그대로 올라간다"""

    def boom(df: pd.DataFrame) -> int:
        raise RuntimeError("boom")

    orig = PATTERN_DETECTORS.copy()
    PATTERN_DETECTORS["_boom"] = boom
    try:
        with pytest.raises(RuntimeError):
            detect_pattern(candles(*[NORMAL] * 4), "_boom")
    finally:
        PATTERN_DETECTORS.clear()
        PATTERN_DETECTORS.update(orig)


def test_doji_heavy_series() -> None:
    df = candles(*[DOJI] * 12)
    assert detect_pattern(df, "doji") == 1
    assert detect_pattern(df, "long_legged_doji") == 1
    assert detect_pattern(df, "high_wave") == 1
    assert detect_pattern(df, "spinning_top") == 1
    assert detect_pattern(df, "marubozu") == 0
    assert detect_pattern(df, "belt_hold") == 0
    assert detect_pattern(df, "engulfing") == 0
    assert detect_pattern(df, "harami") == 0
    # 모두 도지지만 가운데가 가장 낮거나 높지 않음
    assert detect_pattern(df, "tristar") == 0
    # 연속 양봉(0.5 몸통), 시가 동일 → 나란히 양봉
    assert detect_pattern(df, "gap_side_by_side_white") == 1


@pytest.mark.parametrize(
    "name,n_rows",
    [("doji", 0), ("engulfing", 1), ("morning_star", 2), ("tristar", 2), ("three_inside", 2)],
)
def test_detectors_raise_index_error_when_too_short(name: str, n_rows: int) -> None:
    """모듈 docstring: 탐지기는 데이터 부족 시 IndexError 를 낼 수 있다 (detect_pattern 이 삼킴)"""
    with pytest.raises(IndexError):
        PATTERN_DETECTORS[name](candles(*[NORMAL] * n_rows))


# ---------------------------------------------------------------------------
# 보조 함수
# ---------------------------------------------------------------------------


def test_avg_body_fallbacks() -> None:
    assert cs._avg_body(candles()) == 1.0
    assert cs._avg_body(candles(*[FLAT] * 3)) == 1.0
    nan = float("nan")
    assert cs._avg_body(candles((nan, nan, nan, nan))) == 1.0


def test_avg_body_uses_last_n() -> None:
    rows = [(100, 200, 50, 150)] * 5 + [(100, 101, 99, 101)] * 10
    assert cs._avg_body(candles(*rows)) == 1.0
    assert cs._avg_body(candles(*rows), n=15) == pytest.approx((5 * 50 + 10) / 15)


def test_shape_helpers() -> None:
    assert cs._body(100, 90) == 10
    assert cs._upper_shadow(110, 100, 105) == 5
    assert cs._lower_shadow(100, 105, 95) == 5
    assert cs._range(110, 90) == 20
    assert cs._is_bullish(1, 2) and not cs._is_bullish(2, 2)
    assert cs._is_bearish(2, 1) and not cs._is_bearish(2, 2)
    o, h, l, c = cs._get_ohlc(candles(NORMAL, (1, 2, 0.5, 1.5)), -2)
    assert (o, h, l, c) == (100.0, 105.0, 95.0, 102.0)
    assert all(isinstance(v, float) for v in (o, h, l, c))
    assert not math.isnan(h)


# ---------------------------------------------------------------------------
# 버려진 아기형 갭 조건 (2026-09-29 수정: 셋째 봉과도 갭이 있어야 함)
# ---------------------------------------------------------------------------


def test_abandoned_baby_bull_requires_gap_after_doji() -> None:
    rows = [(110, 111, 100, 101), (95, 97, 93, 95.1), (96, 99, 94, 98)]  # l3=94 < h2=97: 갭 없음
    assert PATTERN_DETECTORS["abandoned_baby"](candles(*rows)) == 0


def test_abandoned_baby_bear_requires_gap_after_doji() -> None:
    rows = [(100, 110, 99, 109), (115, 117, 113, 115.1), (114, 116, 104, 105)]  # h3=116 > l2=113
    assert PATTERN_DETECTORS["abandoned_baby"](candles(*rows)) == 0
