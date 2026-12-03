import pandas as pd

from strategy_builder.core.candlestick import MIN_CANDLES, PATTERN_DETECTORS, detect_pattern


def candles(*rows):
    """rows: (open, high, low, close)"""
    return pd.DataFrame(rows, columns=["open", "high", "low", "close"])


BASE = [(100, 105, 95, 102)] * 5  # 패딩용 평범한 캔들


def test_unknown_pattern_and_short_input_return_zero():
    df = candles(*BASE)
    assert detect_pattern(df, "no_such_pattern") == 0
    assert detect_pattern(df.head(MIN_CANDLES - 1), "doji") == 0
    assert detect_pattern(pd.DataFrame(), "doji") == 0


def test_doji_and_hammer():
    doji = candles(*BASE, (100, 110, 90, 100.5))
    assert detect_pattern(doji, "doji") == 1

    hammer = candles(*BASE, (100, 101, 80, 102))  # 긴 아래꼬리, 짧은 몸통/위꼬리
    assert detect_pattern(hammer, "hammer") == 1
    assert detect_pattern(hammer, "hanging_man") == -1


def test_engulfing_bullish_and_bearish():
    bull = candles(*BASE, (105, 106, 99, 100), (99, 108, 98, 107))
    assert detect_pattern(bull, "engulfing") == 1
    bear = candles(*BASE, (100, 106, 99, 105), (106, 107, 98, 99))
    assert detect_pattern(bear, "engulfing") == -1


def test_three_white_soldiers_and_three_outside():
    df = candles(*BASE, (100, 104, 99, 103), (103, 107, 102, 106), (106, 110, 105, 109))
    assert detect_pattern(df, "three_white_soldiers") == 1

    # bullish engulfing + 다음 봉 종가가 더 높음 → three_outside up
    df2 = candles(*BASE, (105, 106, 99, 100), (99, 108, 98, 107), (107, 112, 106, 111))
    assert detect_pattern(df2, "three_outside") == 1


def test_every_registered_pattern_returns_int_in_range():
    df = candles(*BASE, (100, 104, 99, 103), (103, 107, 102, 106), (106, 110, 105, 109))
    for pattern_id in PATTERN_DETECTORS:
        result = detect_pattern(df, pattern_id)
        assert result in (-1, 0, 1), pattern_id


def test_detector_exception_is_swallowed():
    df = candles(*BASE).drop(columns=["high"])  # 필수 컬럼 누락 → KeyError
    assert detect_pattern(df, "doji") == 0
