"""
캔들스틱 패턴 탐지 모듈

OHLC DataFrame → 패턴 탐지 → +1(bullish) / -1(bearish) / 0(없음)

pandas 기반 직접 구현. 외부 의존성 없음.

- 입력: open/high/low/close 컬럼을 가진 DataFrame (시간 오름차순, 마지막 행이 최근 캔들)
- 모든 탐지기 `_xxx(df) -> int` 는 최근 1~4개 캔들만 보고 +1/-1/0 을 돌려준다.
  추세 문맥(선행 상승/하락)은 확인하지 않는다.
- 탐지기는 데이터 부족 시 IndexError 등을 낼 수 있으며, `detect_pattern` 이 이를 0 으로 삼킨다.
- 허용오차가 필요한 패턴은 최근 10봉 평균 몸통(`_avg_body`)의 비율을 기준으로 한다.
"""

from typing import Callable, Dict, Tuple

import pandas as pd

# 가장 긴 패턴(three_line_strike)에 필요한 캔들 수
MIN_CANDLES = 4


def _body(o: float, c: float) -> float:
    """몸통 길이 |종가 - 시가|"""
    return abs(c - o)


def _upper_shadow(h: float, o: float, c: float) -> float:
    """윗꼬리 길이 (고가 - max(시가, 종가))"""
    return h - max(o, c)


def _lower_shadow(o: float, c: float, l: float) -> float:
    """아래꼬리 길이 (min(시가, 종가) - 저가)"""
    return min(o, c) - l


def _range(h: float, l: float) -> float:
    """캔들 전체 범위 (고가 - 저가)"""
    return h - l


def _is_bullish(o: float, c: float) -> bool:
    """양봉 여부 (종가 > 시가)"""
    return c > o


def _is_bearish(o: float, c: float) -> bool:
    """음봉 여부 (종가 < 시가)"""
    return c < o


def detect_pattern(df: pd.DataFrame, pattern_id: str) -> int:
    """
    최근 캔들에서 패턴 탐지

    Args:
        df: OHLC DataFrame (open, high, low, close 컬럼 필요, 시간 오름차순,
            마지막 행이 최근 캔들). 최소 MIN_CANDLES(4)행 필요.
        pattern_id: 패턴 ID (예: "doji", "hammer") - PATTERN_DETECTORS 키

    Returns:
        +1 (bullish), -1 (bearish), 0 (미감지 / 데이터 부족 / 알 수 없는 패턴)
        탐지기 내부의 IndexError/KeyError/ValueError/TypeError/ZeroDivisionError
        (예: 컬럼 누락)도 0 으로 처리하며 예외를 올리지 않는다.
    """
    if df.empty or len(df) < MIN_CANDLES:
        return 0

    detector = PATTERN_DETECTORS.get(pattern_id)
    if detector is None:
        return 0

    try:
        return int(detector(df))
    except (IndexError, KeyError, ValueError, TypeError, ZeroDivisionError):
        return 0


def _get_ohlc(df: pd.DataFrame, idx: int = -1) -> Tuple[float, float, float, float]:
    """idx 위치 캔들의 (open, high, low, close) float 튜플. 범위 밖이면 IndexError"""
    return (
        float(df["open"].iloc[idx]),
        float(df["high"].iloc[idx]),
        float(df["low"].iloc[idx]),
        float(df["close"].iloc[idx]),
    )


def _avg_body(df: pd.DataFrame, n: int = 10) -> float:
    """최근 n봉 평균 몸통 길이 (빈 입력이거나 0 이면 1.0 — 허용오차 계산용)"""
    bodies = (df["close"].tail(n) - df["open"].tail(n)).abs()
    avg = float(bodies.mean()) if len(bodies) > 0 else 1.0
    return avg if avg > 0 else 1.0


# =============================================================================
# Single Candle Patterns
# =============================================================================


def _doji(df: pd.DataFrame) -> int:
    """도지: 몸통이 범위의 10% 미만 → +1 (방향 중립이지만 감지 표시로 +1)"""
    o, h, l, c = _get_ohlc(df)
    r = _range(h, l)
    if r == 0:
        return 0
    return 1 if _body(o, c) / r < 0.1 else 0


def _dragonfly_doji(df: pd.DataFrame) -> int:
    """잠자리형 도지: 몸통 <10%, 아래꼬리 >60%, 윗꼬리 <10% (범위 대비) → +1"""
    o, h, l, c = _get_ohlc(df)
    r = _range(h, l)
    if r == 0:
        return 0
    if _body(o, c) / r < 0.1 and _lower_shadow(o, c, l) / r > 0.6 and _upper_shadow(h, o, c) / r < 0.1:
        return 1
    return 0


def _gravestone_doji(df: pd.DataFrame) -> int:
    """비석형 도지: 몸통 <10%, 윗꼬리 >60%, 아래꼬리 <10% (범위 대비) → -1"""
    o, h, l, c = _get_ohlc(df)
    r = _range(h, l)
    if r == 0:
        return 0
    if _body(o, c) / r < 0.1 and _upper_shadow(h, o, c) / r > 0.6 and _lower_shadow(o, c, l) / r < 0.1:
        return -1
    return 0


def _long_legged_doji(df: pd.DataFrame) -> int:
    """긴다리 도지: 몸통 <10%, 위·아래꼬리 각각 >30% (범위 대비) → +1"""
    o, h, l, c = _get_ohlc(df)
    r = _range(h, l)
    if r == 0:
        return 0
    if _body(o, c) / r < 0.1 and _upper_shadow(h, o, c) / r > 0.3 and _lower_shadow(o, c, l) / r > 0.3:
        return 1
    return 0


def _hammer(df: pd.DataFrame) -> int:
    """망치형: 긴 아래꼬리(≥ 몸통×2), 작은 윗꼬리(≤ 몸통×0.3) → +1. 몸통 0 이면 0"""
    o, h, l, c = _get_ohlc(df)
    b = _body(o, c)
    r = _range(h, l)
    if r == 0 or b == 0:
        return 0
    ls = _lower_shadow(o, c, l)
    us = _upper_shadow(h, o, c)
    if ls >= 2 * b and us <= b * 0.3:
        return 1
    return 0


def _hanging_man(df: pd.DataFrame) -> int:
    """교수형: 망치형과 같은 모양(긴 아래꼬리, 작은 몸통) → -1. 추세 문맥은 보지 않음"""
    o, h, l, c = _get_ohlc(df)
    b = _body(o, c)
    r = _range(h, l)
    if r == 0 or b == 0:
        return 0
    ls = _lower_shadow(o, c, l)
    us = _upper_shadow(h, o, c)
    if ls >= 2 * b and us <= b * 0.3:
        return -1
    return 0


def _inverted_hammer(df: pd.DataFrame) -> int:
    """역망치형: 긴 윗꼬리(≥ 몸통×2), 작은 아래꼬리(≤ 몸통×0.3) → +1. 몸통 0 이면 0"""
    o, h, l, c = _get_ohlc(df)
    b = _body(o, c)
    if b == 0:
        return 0
    us = _upper_shadow(h, o, c)
    ls = _lower_shadow(o, c, l)
    if us >= 2 * b and ls <= b * 0.3:
        return 1
    return 0


def _shooting_star(df: pd.DataFrame) -> int:
    """유성형: 역망치형과 같은 모양(긴 윗꼬리, 작은 몸통) → -1"""
    o, h, l, c = _get_ohlc(df)
    b = _body(o, c)
    if b == 0:
        return 0
    us = _upper_shadow(h, o, c)
    ls = _lower_shadow(o, c, l)
    if us >= 2 * b and ls <= b * 0.3:
        return -1
    return 0


def _marubozu(df: pd.DataFrame) -> int:
    """마루보즈: 위·아래꼬리 모두 범위의 5% 미만 → 양봉 +1, 그 외 -1"""
    o, h, l, c = _get_ohlc(df)
    r = _range(h, l)
    if r == 0:
        return 0
    us = _upper_shadow(h, o, c)
    ls = _lower_shadow(o, c, l)
    if us / r < 0.05 and ls / r < 0.05:
        return 1 if _is_bullish(o, c) else -1
    return 0


def _closing_marubozu(df: pd.DataFrame) -> int:
    """종가 마루보즈: 양봉이 윗꼬리 <5% 면 +1, 음봉이 아래꼬리 <5% 면 -1"""
    o, h, l, c = _get_ohlc(df)
    r = _range(h, l)
    if r == 0:
        return 0
    if _is_bullish(o, c) and _upper_shadow(h, o, c) / r < 0.05:
        return 1
    if _is_bearish(o, c) and _lower_shadow(o, c, l) / r < 0.05:
        return -1
    return 0


def _opening_marubozu(df: pd.DataFrame) -> int:
    """시가 마루보즈: 양봉이 아래꼬리 <5% 면 +1, 음봉이 윗꼬리 <5% 면 -1"""
    o, h, l, c = _get_ohlc(df)
    r = _range(h, l)
    if r == 0:
        return 0
    if _is_bullish(o, c) and _lower_shadow(o, c, l) / r < 0.05:
        return 1
    if _is_bearish(o, c) and _upper_shadow(h, o, c) / r < 0.05:
        return -1
    return 0


def _spinning_top(df: pd.DataFrame) -> int:
    """팽이형: 몸통 <30% (범위 대비), 위·아래꼬리가 각각 몸통보다 김 → +1"""
    o, h, l, c = _get_ohlc(df)
    r = _range(h, l)
    if r == 0:
        return 0
    b = _body(o, c)
    if b / r < 0.3 and _upper_shadow(h, o, c) > b and _lower_shadow(o, c, l) > b:
        return 1
    return 0


def _belt_hold(df: pd.DataFrame) -> int:
    """띠형(Belt Hold): 몸통 > 최근 10봉 평균 몸통×1.5 이고 양봉·아래꼬리 < 몸통×5% 면 +1, 음봉·윗꼬리 < 몸통×5% 면 -1"""
    o, h, l, c = _get_ohlc(df)
    avg = _avg_body(df)
    b = _body(o, c)
    if b > avg * 1.5:
        if _is_bullish(o, c) and _lower_shadow(o, c, l) < b * 0.05:
            return 1
        if _is_bearish(o, c) and _upper_shadow(h, o, c) < b * 0.05:
            return -1
    return 0


def _high_wave(df: pd.DataFrame) -> int:
    """하이웨이브: 몸통 <15%, 위·아래꼬리 각각 >30% (범위 대비) → +1"""
    o, h, l, c = _get_ohlc(df)
    r = _range(h, l)
    if r == 0:
        return 0
    b = _body(o, c)
    if b / r < 0.15 and _upper_shadow(h, o, c) / r > 0.3 and _lower_shadow(o, c, l) / r > 0.3:
        return 1
    return 0


def _rickshaw_man(df: pd.DataFrame) -> int:
    """인력거꾼형: 긴다리 도지(_long_legged_doji)와 같은 판정"""
    return _long_legged_doji(df)


# =============================================================================
# Double Candle Patterns
# =============================================================================


def _engulfing(df: pd.DataFrame) -> int:
    """장악형: 둘째 몸통이 반대색 첫째 몸통을 감쌈 → 음→양 +1, 양→음 -1"""
    o1, h1, l1, c1 = _get_ohlc(df, -2)
    o2, h2, l2, c2 = _get_ohlc(df, -1)
    if _is_bearish(o1, c1) and _is_bullish(o2, c2) and o2 <= c1 and c2 >= o1:
        return 1
    if _is_bullish(o1, c1) and _is_bearish(o2, c2) and o2 >= c1 and c2 <= o1:
        return -1
    return 0


def _harami(df: pd.DataFrame) -> int:
    """잉태형: 더 작은 반대색 둘째 몸통이 첫째 몸통 안 → 음→양 +1, 양→음 -1"""
    o1, h1, l1, c1 = _get_ohlc(df, -2)
    o2, h2, l2, c2 = _get_ohlc(df, -1)
    b1 = _body(o1, c1)
    b2 = _body(o2, c2)
    if b1 > 0 and b2 < b1:
        if _is_bearish(o1, c1) and _is_bullish(o2, c2) and o2 >= c1 and c2 <= o1:
            return 1
        if _is_bullish(o1, c1) and _is_bearish(o2, c2) and o2 <= c1 and c2 >= o1:
            return -1
    return 0


def _harami_cross(df: pd.DataFrame) -> int:
    """십자잉태형: 둘째가 도지(몸통 <10%)이고 첫째 몸통 안 → 첫째 음봉이면 +1, 아니면 -1"""
    o1, h1, l1, c1 = _get_ohlc(df, -2)
    o2, h2, l2, c2 = _get_ohlc(df, -1)
    b1 = _body(o1, c1)
    r2 = _range(h2, l2)
    if b1 > 0 and r2 > 0 and _body(o2, c2) / r2 < 0.1:
        if min(o2, c2) >= min(o1, c1) and max(o2, c2) <= max(o1, c1):
            return 1 if _is_bearish(o1, c1) else -1
    return 0


def _piercing(df: pd.DataFrame) -> int:
    """관통형: 음봉 뒤 첫째 종가 아래서 시작한 양봉이 첫째 몸통 중간~시가 사이에서 마감 → +1"""
    o1, h1, l1, c1 = _get_ohlc(df, -2)
    o2, h2, l2, c2 = _get_ohlc(df, -1)
    mid1 = (o1 + c1) / 2
    if _is_bearish(o1, c1) and _is_bullish(o2, c2) and o2 < c1 and c2 > mid1 and c2 < o1:
        return 1
    return 0


def _dark_cloud_cover(df: pd.DataFrame) -> int:
    """먹구름형: 양봉 뒤 첫째 종가 위에서 시작한 음봉이 첫째 시가~몸통 중간 사이에서 마감 → -1"""
    o1, h1, l1, c1 = _get_ohlc(df, -2)
    o2, h2, l2, c2 = _get_ohlc(df, -1)
    mid1 = (o1 + c1) / 2
    if _is_bullish(o1, c1) and _is_bearish(o2, c2) and o2 > c1 and c2 < mid1 and c2 > o1:
        return -1
    return 0


def _counterattack(df: pd.DataFrame) -> int:
    """반격형: 반대색 두 봉의 종가 차 < 평균 몸통×5% → 음→양 +1, 양→음 -1"""
    o1, h1, l1, c1 = _get_ohlc(df, -2)
    o2, h2, l2, c2 = _get_ohlc(df, -1)
    avg = _avg_body(df)
    tol = avg * 0.05
    if _is_bearish(o1, c1) and _is_bullish(o2, c2) and abs(c2 - c1) < tol:
        return 1
    if _is_bullish(o1, c1) and _is_bearish(o2, c2) and abs(c2 - c1) < tol:
        return -1
    return 0


def _tweezer_top(df: pd.DataFrame) -> int:
    """족집게 천정: 양봉 뒤 음봉, 두 고가 차 < 평균 몸통×5% → -1"""
    o1, h1, l1, c1 = _get_ohlc(df, -2)
    o2, h2, l2, c2 = _get_ohlc(df, -1)
    tol = _avg_body(df) * 0.05
    if abs(h1 - h2) < tol and _is_bullish(o1, c1) and _is_bearish(o2, c2):
        return -1
    return 0


def _tweezer_bottom(df: pd.DataFrame) -> int:
    """족집게 바닥: 음봉 뒤 양봉, 두 저가 차 < 평균 몸통×5% → +1"""
    o1, h1, l1, c1 = _get_ohlc(df, -2)
    o2, h2, l2, c2 = _get_ohlc(df, -1)
    tol = _avg_body(df) * 0.05
    if abs(l1 - l2) < tol and _is_bearish(o1, c1) and _is_bullish(o2, c2):
        return 1
    return 0


def _on_neck(df: pd.DataFrame) -> int:
    """걸침형: 음봉 뒤 양봉 종가가 첫째 저가 근처(차 < 평균 몸통×5%) → -1 (하락 지속)"""
    o1, h1, l1, c1 = _get_ohlc(df, -2)
    o2, h2, l2, c2 = _get_ohlc(df, -1)
    tol = _avg_body(df) * 0.05
    if _is_bearish(o1, c1) and _is_bullish(o2, c2) and abs(c2 - l1) < tol:
        return -1
    return 0


def _in_neck(df: pd.DataFrame) -> int:
    """진입형: 음봉 뒤 양봉 종가가 첫째 종가 근처(차 < 평균 몸통×5%) → -1 (하락 지속)"""
    o1, h1, l1, c1 = _get_ohlc(df, -2)
    o2, h2, l2, c2 = _get_ohlc(df, -1)
    tol = _avg_body(df) * 0.05
    if _is_bearish(o1, c1) and _is_bullish(o2, c2) and abs(c2 - c1) < tol:
        return -1
    return 0


def _thrusting(df: pd.DataFrame) -> int:
    """공격형: 음봉 뒤 양봉 종가가 첫째 종가 위·첫째 몸통 중간 아래 → -1 (하락 지속)"""
    o1, h1, l1, c1 = _get_ohlc(df, -2)
    o2, h2, l2, c2 = _get_ohlc(df, -1)
    mid1 = (o1 + c1) / 2
    if _is_bearish(o1, c1) and _is_bullish(o2, c2) and c2 > c1 and c2 < mid1:
        return -1
    return 0


def _separating_lines(df: pd.DataFrame) -> int:
    """갈림길형: 반대색 두 봉의 시가 차 < 평균 몸통×5% → 음→양 +1, 양→음 -1"""
    o1, h1, l1, c1 = _get_ohlc(df, -2)
    o2, h2, l2, c2 = _get_ohlc(df, -1)
    tol = _avg_body(df) * 0.05
    if _is_bearish(o1, c1) and _is_bullish(o2, c2) and abs(o1 - o2) < tol:
        return 1
    if _is_bullish(o1, c1) and _is_bearish(o2, c2) and abs(o1 - o2) < tol:
        return -1
    return 0


def _meeting_lines(df: pd.DataFrame) -> int:
    """만남형: 반대색 두 봉의 종가 차 < 평균 몸통×5% → 음→양 +1, 양→음 -1"""
    o1, h1, l1, c1 = _get_ohlc(df, -2)
    o2, h2, l2, c2 = _get_ohlc(df, -1)
    tol = _avg_body(df) * 0.05
    if _is_bearish(o1, c1) and _is_bullish(o2, c2) and abs(c1 - c2) < tol:
        return 1
    if _is_bullish(o1, c1) and _is_bearish(o2, c2) and abs(c1 - c2) < tol:
        return -1
    return 0


def _kicking(df: pd.DataFrame) -> int:
    """박차형: 두 봉 모두 몸통 >범위 90% (마루보즈), 음봉 뒤 더 높은 시가의 양봉 +1, 양봉 뒤 더 낮은 시가의 음봉 -1"""
    o1, h1, l1, c1 = _get_ohlc(df, -2)
    o2, h2, l2, c2 = _get_ohlc(df, -1)
    r1, r2 = _range(h1, l1), _range(h2, l2)
    if r1 == 0 or r2 == 0:
        return 0
    m1 = _body(o1, c1) / r1 > 0.9
    m2 = _body(o2, c2) / r2 > 0.9
    if m1 and m2 and _is_bearish(o1, c1) and _is_bullish(o2, c2) and o2 > o1:
        return 1
    if m1 and m2 and _is_bullish(o1, c1) and _is_bearish(o2, c2) and o2 < o1:
        return -1
    return 0


def _matching_low(df: pd.DataFrame) -> int:
    """동일저가형: 연속 음봉의 종가 차 < 평균 몸통×3% → +1"""
    o1, h1, l1, c1 = _get_ohlc(df, -2)
    o2, h2, l2, c2 = _get_ohlc(df, -1)
    tol = _avg_body(df) * 0.03
    if _is_bearish(o1, c1) and _is_bearish(o2, c2) and abs(c1 - c2) < tol:
        return 1
    return 0


def _matching_high(df: pd.DataFrame) -> int:
    """동일고가형: 연속 양봉의 종가 차 < 평균 몸통×3% → -1"""
    o1, h1, l1, c1 = _get_ohlc(df, -2)
    o2, h2, l2, c2 = _get_ohlc(df, -1)
    tol = _avg_body(df) * 0.03
    if _is_bullish(o1, c1) and _is_bullish(o2, c2) and abs(c1 - c2) < tol:
        return -1
    return 0


def _gap_side_by_side_white(df: pd.DataFrame) -> int:
    """나란히 양봉: 연속 양봉의 시가 차 < 평균 몸통×10% → +1 (갭 여부는 확인 안 함)"""
    o1, _, _, c1 = _get_ohlc(df, -2)
    o2, _, _, c2 = _get_ohlc(df, -1)
    tol = _avg_body(df) * 0.1
    if _is_bullish(o1, c1) and _is_bullish(o2, c2) and abs(o1 - o2) < tol:
        return 1
    return 0


def _homing_pigeon(df: pd.DataFrame) -> int:
    """비둘기형: 연속 음봉에서 둘째 몸통이 첫째 몸통 안에 있고 더 작음 → +1"""
    o1, h1, l1, c1 = _get_ohlc(df, -2)
    o2, h2, l2, c2 = _get_ohlc(df, -1)
    if _is_bearish(o1, c1) and _is_bearish(o2, c2):
        if o2 < o1 and c2 > c1 and _body(o2, c2) < _body(o1, c1):
            return 1
    return 0


def _dojistar(df: pd.DataFrame) -> int:
    """도지스타: 둘째가 도지, 양봉 뒤 첫째 종가 위에서 시작하면 -1, 음봉 뒤 아래서 시작하면 +1"""
    o1, h1, l1, c1 = _get_ohlc(df, -2)
    o2, h2, l2, c2 = _get_ohlc(df, -1)
    r2 = _range(h2, l2)
    if r2 > 0 and _body(o2, c2) / r2 < 0.1:
        if _is_bullish(o1, c1) and o2 > c1:
            return -1
        if _is_bearish(o1, c1) and o2 < c1:
            return 1
    return 0


def _kicking_by_length(df: pd.DataFrame) -> int:
    """박차형(길이 기준): _kicking 과 같은 판정"""
    return _kicking(df)


# =============================================================================
# Triple+ Candle Patterns
# =============================================================================


def _morning_star(df: pd.DataFrame) -> int:
    """샛별형: 음봉, 첫째 몸통 30% 미만의 작은 봉, 첫째 몸통 중간 위에서 마감하는 양봉 → +1"""
    o1, h1, l1, c1 = _get_ohlc(df, -3)
    o2, h2, l2, c2 = _get_ohlc(df, -2)
    o3, h3, l3, c3 = _get_ohlc(df, -1)
    if _is_bearish(o1, c1) and _body(o2, c2) < _body(o1, c1) * 0.3 and _is_bullish(o3, c3) and c3 > (o1 + c1) / 2:
        return 1
    return 0


def _morning_doji_star(df: pd.DataFrame) -> int:
    """샛별 도지형: 가운데가 도지(몸통 <10%)인 샛별형 → +1"""
    o1, h1, l1, c1 = _get_ohlc(df, -3)
    o2, h2, l2, c2 = _get_ohlc(df, -2)
    o3, h3, l3, c3 = _get_ohlc(df, -1)
    r2 = _range(h2, l2)
    if _is_bearish(o1, c1) and r2 > 0 and _body(o2, c2) / r2 < 0.1 and _is_bullish(o3, c3) and c3 > (o1 + c1) / 2:
        return 1
    return 0


def _evening_star(df: pd.DataFrame) -> int:
    """석별형: 양봉, 첫째 몸통 30% 미만의 작은 봉, 첫째 몸통 중간 아래서 마감하는 음봉 → -1"""
    o1, h1, l1, c1 = _get_ohlc(df, -3)
    o2, h2, l2, c2 = _get_ohlc(df, -2)
    o3, h3, l3, c3 = _get_ohlc(df, -1)
    if _is_bullish(o1, c1) and _body(o2, c2) < _body(o1, c1) * 0.3 and _is_bearish(o3, c3) and c3 < (o1 + c1) / 2:
        return -1
    return 0


def _evening_doji_star(df: pd.DataFrame) -> int:
    """석별 도지형: 가운데가 도지(몸통 <10%)인 석별형 → -1"""
    o1, h1, l1, c1 = _get_ohlc(df, -3)
    o2, h2, l2, c2 = _get_ohlc(df, -2)
    o3, h3, l3, c3 = _get_ohlc(df, -1)
    r2 = _range(h2, l2)
    if _is_bullish(o1, c1) and r2 > 0 and _body(o2, c2) / r2 < 0.1 and _is_bearish(o3, c3) and c3 < (o1 + c1) / 2:
        return -1
    return 0


def _three_white_soldiers(df: pd.DataFrame) -> int:
    """적삼병: 연속 양봉 3개, 종가가 차례로 상승 → +1"""
    results = []
    for i in [-3, -2, -1]:
        o, h, l, c = _get_ohlc(df, i)
        results.append((o, h, l, c))
    for i in range(3):
        if not _is_bullish(results[i][0], results[i][3]):
            return 0
    if results[1][3] > results[0][3] and results[2][3] > results[1][3]:
        return 1
    return 0


def _three_black_crows(df: pd.DataFrame) -> int:
    """흑삼병: 연속 음봉 3개, 종가가 차례로 하락 → -1"""
    results = []
    for i in [-3, -2, -1]:
        o, h, l, c = _get_ohlc(df, i)
        results.append((o, h, l, c))
    for i in range(3):
        if not _is_bearish(results[i][0], results[i][3]):
            return 0
    if results[1][3] < results[0][3] and results[2][3] < results[1][3]:
        return -1
    return 0


def _three_inside(df: pd.DataFrame) -> int:
    """삼내부: 앞 두 봉이 잉태형이고 셋째 종가가 첫째 종가를 같은 방향으로 넘음 → +1 / -1"""
    h = _harami(df.iloc[:-1])  # 앞 두 캔들로 harami 판정
    if h == 0:
        return 0
    o3, _, _, c3 = _get_ohlc(df, -1)
    _, _, _, c1 = _get_ohlc(df, -3)
    if h == 1 and c3 > c1:
        return 1
    if h == -1 and c3 < c1:
        return -1
    return 0


def _three_outside(df: pd.DataFrame) -> int:
    """삼외부: 앞 두 봉이 장악형이고 셋째 종가가 둘째 종가보다 같은 방향으로 진행 → +1 / -1"""
    e = _engulfing(df.iloc[:-1])  # 앞 두 캔들로 engulfing 판정
    if e == 0:
        return 0
    _, _, _, c2 = _get_ohlc(df, -2)
    _, _, _, c3 = _get_ohlc(df, -1)
    if e == 1 and c3 > c2:
        return 1
    if e == -1 and c3 < c2:
        return -1
    return 0


def _abandoned_baby(df: pd.DataFrame) -> int:
    """버려진 아기형: 가운데 도지가 앞·뒤 봉과 갭으로 떨어짐. 음봉·도지·양봉(아래 갭) +1, 양봉·도지·음봉(위 갭) -1"""
    o1, h1, l1, c1 = _get_ohlc(df, -3)
    o2, h2, l2, c2 = _get_ohlc(df, -2)
    o3, h3, l3, c3 = _get_ohlc(df, -1)
    r2 = _range(h2, l2)
    if r2 == 0:
        return 0
    is_doji = _body(o2, c2) / r2 < 0.1
    # 갭: 도지 전체가 양옆 봉의 범위 밖에 있어야 한다 (도지 고가 < 셋째 저가 / 도지 저가 > 셋째 고가)
    if _is_bearish(o1, c1) and is_doji and h2 < l1 and h2 < l3 and _is_bullish(o3, c3):
        return 1
    if _is_bullish(o1, c1) and is_doji and l2 > h1 and l2 > h3 and _is_bearish(o3, c3):
        return -1
    return 0


def _simple_triple(df: pd.DataFrame, direction: str) -> int:
    """
    드문 3봉 패턴용 단순화 판정 (정식 정의 대신 근사)

    Args:
        df: OHLC DataFrame (최소 3행)
        direction: "bullish" 면 음·음·양 + 셋째 종가 > 첫째 종가 → +1,
            그 외 값은 bearish 로 보고 양·양·음 + 셋째 종가 < 첫째 종가 → -1

    Returns:
        +1 / -1 / 0 (미감지)
    """
    o1, _, _, c1 = _get_ohlc(df, -3)
    o2, _, _, c2 = _get_ohlc(df, -2)
    o3, _, _, c3 = _get_ohlc(df, -1)
    if direction == "bullish":
        if _is_bearish(o1, c1) and _is_bearish(o2, c2) and _is_bullish(o3, c3) and c3 > c1:
            return 1
    else:
        if _is_bullish(o1, c1) and _is_bullish(o2, c2) and _is_bearish(o3, c3) and c3 < c1:
            return -1
    return 0


def _three_stars_in_south(df: pd.DataFrame) -> int:
    """남쪽의 세 별: _simple_triple 강세 근사: 음·음·양, 셋째 종가 > 첫째 종가 → +1"""
    return _simple_triple(df, "bullish")
def _advance_block(df: pd.DataFrame) -> int:
    """블록 전진형: _simple_triple 약세 근사: 양·양·음, 셋째 종가 < 첫째 종가 → -1"""
    return _simple_triple(df, "bearish")
def _stalled_pattern(df: pd.DataFrame) -> int:
    """정체형: _simple_triple 약세 근사: 양·양·음, 셋째 종가 < 첫째 종가 → -1"""
    return _simple_triple(df, "bearish")
def _deliberation(df: pd.DataFrame) -> int:
    """숙고형: _simple_triple 약세 근사: 양·양·음, 셋째 종가 < 첫째 종가 → -1"""
    return _simple_triple(df, "bearish")


def _tasuki_gap(df: pd.DataFrame) -> int:
    """타스키 갭: 같은 색 두 봉(둘째 시가가 첫째 종가 너머) 뒤 반대색 봉. 양·양·음 +1, 음·음·양 -1"""
    o1, _, _, c1 = _get_ohlc(df, -3)
    o2, _, _, c2 = _get_ohlc(df, -2)
    o3, _, _, c3 = _get_ohlc(df, -1)
    if _is_bullish(o1, c1) and _is_bullish(o2, c2) and o2 > c1 and _is_bearish(o3, c3):
        return 1
    if _is_bearish(o1, c1) and _is_bearish(o2, c2) and o2 < c1 and _is_bullish(o3, c3):
        return -1
    return 0


def _upside_gap_two_crows(df: pd.DataFrame) -> int:
    """상승갭 두 까마귀: 양봉 뒤 첫째 종가 위에서 시작한 음봉 둘, 셋째가 둘째 몸통을 감쌈 → -1"""
    o1, _, _, c1 = _get_ohlc(df, -3)
    o2, _, _, c2 = _get_ohlc(df, -2)
    o3, _, _, c3 = _get_ohlc(df, -1)
    if _is_bullish(o1, c1) and _is_bearish(o2, c2) and o2 > c1 and _is_bearish(o3, c3) and o3 > o2 and c3 < c2:
        return -1
    return 0


def _three_line_strike(df: pd.DataFrame) -> int:
    """삼선타격(4봉): 연속 하락 음봉 3개 뒤 첫째 시가 위로 마감하는 양봉 +1, 연속 상승 양봉 3개 뒤 첫째 시가 아래로 마감하는 음봉 -1. 4봉 미만이면 0"""
    if len(df) < 4:
        return 0
    candles = [_get_ohlc(df, i) for i in [-4, -3, -2, -1]]
    bears = all(_is_bearish(c[0], c[3]) for c in candles[:3])
    if bears and candles[1][3] < candles[0][3] and candles[2][3] < candles[1][3]:
        if _is_bullish(candles[3][0], candles[3][3]) and candles[3][3] > candles[0][0]:
            return 1
    bulls = all(_is_bullish(c[0], c[3]) for c in candles[:3])
    if bulls and candles[1][3] > candles[0][3] and candles[2][3] > candles[1][3]:
        if _is_bearish(candles[3][0], candles[3][3]) and candles[3][3] < candles[0][0]:
            return -1
    return 0


def _unique_three_river(df: pd.DataFrame) -> int:
    """특이 삼천 바닥형: _simple_triple 강세 근사: 음·음·양, 셋째 종가 > 첫째 종가 → +1"""
    return _simple_triple(df, "bullish")
def _breakaway(df: pd.DataFrame) -> int:
    """이탈형: _simple_triple 강세 근사: 음·음·양, 셋째 종가 > 첫째 종가 → +1"""
    return _simple_triple(df, "bullish")
def _mat_hold(df: pd.DataFrame) -> int:
    """매트 홀드: _simple_triple 강세 근사: 음·음·양, 셋째 종가 > 첫째 종가 → +1"""
    return _simple_triple(df, "bullish")
def _rising_three_methods(df: pd.DataFrame) -> int:
    """상승 삼법: _simple_triple 강세 근사: 음·음·양, 셋째 종가 > 첫째 종가 → +1"""
    return _simple_triple(df, "bullish")
def _falling_three_methods(df: pd.DataFrame) -> int:
    """하락 삼법: _simple_triple 약세 근사: 양·양·음, 셋째 종가 < 첫째 종가 → -1"""
    return _simple_triple(df, "bearish")
def _ladder_bottom(df: pd.DataFrame) -> int:
    """사다리 바닥형: _simple_triple 강세 근사: 음·음·양, 셋째 종가 > 첫째 종가 → +1"""
    return _simple_triple(df, "bullish")
def _concealing_baby_swallow(df: pd.DataFrame) -> int:
    """아기 제비 감추기: _simple_triple 강세 근사: 음·음·양, 셋째 종가 > 첫째 종가 → +1"""
    return _simple_triple(df, "bullish")


def _stick_sandwich(df: pd.DataFrame) -> int:
    """막대 샌드위치: 음·양·음, 첫째와 셋째 종가 차 < 평균 몸통×3% → +1"""
    o1, _, _, c1 = _get_ohlc(df, -3)
    o2, _, _, c2 = _get_ohlc(df, -2)
    o3, _, _, c3 = _get_ohlc(df, -1)
    tol = _avg_body(df) * 0.03
    if _is_bearish(o1, c1) and _is_bullish(o2, c2) and _is_bearish(o3, c3) and abs(c1 - c3) < tol:
        return 1
    return 0


def _tristar(df: pd.DataFrame) -> int:
    """삼별형: 세 봉 모두 도지이고 가운데 저가가 가장 낮으면 +1, 가운데 고가가 가장 높으면 -1"""
    for i in [-3, -2, -1]:
        o, h, l, c = _get_ohlc(df, i)
        r = _range(h, l)
        if r == 0 or _body(o, c) / r >= 0.1:
            return 0
    _, _, l2, _ = _get_ohlc(df, -2)
    _, _, l1, _ = _get_ohlc(df, -3)
    _, _, l3, _ = _get_ohlc(df, -1)
    if l2 < l1 and l2 < l3:
        return 1
    _, h2, _, _ = _get_ohlc(df, -2)
    _, h1, _, _ = _get_ohlc(df, -3)
    _, h3, _, _ = _get_ohlc(df, -1)
    if h2 > h1 and h2 > h3:
        return -1
    return 0


def _identical_three_crows(df: pd.DataFrame) -> int:
    """동일 흑삼병: 연속 음봉 3개, 각 시가가 직전 종가 근처(차 < 평균 몸통×3%) → -1"""
    results = [_get_ohlc(df, i) for i in [-3, -2, -1]]
    for o, _, _, c in results:
        if not _is_bearish(o, c):
            return 0
    tol = _avg_body(df) * 0.03
    if abs(results[1][0] - results[0][3]) < tol and abs(results[2][0] - results[1][3]) < tol:
        return -1
    return 0


def _two_crows(df: pd.DataFrame) -> int:
    """두 까마귀: 양봉 뒤 첫째 종가 위에서 시작한 음봉, 셋째 음봉이 첫째 종가 아래 마감 → -1"""
    o1, _, _, c1 = _get_ohlc(df, -3)
    o2, _, _, c2 = _get_ohlc(df, -2)
    o3, _, _, c3 = _get_ohlc(df, -1)
    if _is_bullish(o1, c1) and _is_bearish(o2, c2) and o2 > c1 and _is_bearish(o3, c3) and c3 < c1:
        return -1
    return 0


def _up_down_gap_three_methods(df: pd.DataFrame) -> int:
    """상승/하락 갭 삼법: _tasuki_gap 과 같은 판정"""
    return _tasuki_gap(df)
def _downside_tasuki_gap(df: pd.DataFrame) -> int:
    """하락 타스키 갭: _tasuki_gap 의 -1 만 채택"""
    return -1 if _tasuki_gap(df) == -1 else 0
def _upside_tasuki_gap(df: pd.DataFrame) -> int:
    """상승 타스키 갭: _tasuki_gap 의 +1 만 채택"""
    return 1 if _tasuki_gap(df) == 1 else 0
def _side_by_side_white_lines(df: pd.DataFrame) -> int:
    """나란히 양봉선: _gap_side_by_side_white 와 같은 판정"""
    return _gap_side_by_side_white(df)


# =============================================================================
# Pattern Registry
# =============================================================================

PATTERN_DETECTORS: Dict[str, Callable[[pd.DataFrame], int]] = {
    # Single (15)
    "doji": _doji,
    "dragonfly_doji": _dragonfly_doji,
    "gravestone_doji": _gravestone_doji,
    "long_legged_doji": _long_legged_doji,
    "hammer": _hammer,
    "hanging_man": _hanging_man,
    "inverted_hammer": _inverted_hammer,
    "shooting_star": _shooting_star,
    "marubozu": _marubozu,
    "closing_marubozu": _closing_marubozu,
    "opening_marubozu": _opening_marubozu,
    "spinning_top": _spinning_top,
    "belt_hold": _belt_hold,
    "high_wave": _high_wave,
    "rickshaw_man": _rickshaw_man,
    # Double (20)
    "engulfing": _engulfing,
    "harami": _harami,
    "harami_cross": _harami_cross,
    "piercing": _piercing,
    "dark_cloud_cover": _dark_cloud_cover,
    "counterattack": _counterattack,
    "tweezer_top": _tweezer_top,
    "tweezer_bottom": _tweezer_bottom,
    "on_neck": _on_neck,
    "in_neck": _in_neck,
    "thrusting": _thrusting,
    "separating_lines": _separating_lines,
    "meeting_lines": _meeting_lines,
    "kicking": _kicking,
    "kicking_by_length": _kicking_by_length,
    "matching_low": _matching_low,
    "matching_high": _matching_high,
    "gap_side_by_side_white": _gap_side_by_side_white,
    "homing_pigeon": _homing_pigeon,
    "dojistar": _dojistar,
    # Triple+ (30)
    "morning_star": _morning_star,
    "morning_doji_star": _morning_doji_star,
    "evening_star": _evening_star,
    "evening_doji_star": _evening_doji_star,
    "three_white_soldiers": _three_white_soldiers,
    "three_black_crows": _three_black_crows,
    "three_inside": _three_inside,
    "three_outside": _three_outside,
    "abandoned_baby": _abandoned_baby,
    "three_stars_in_south": _three_stars_in_south,
    "advance_block": _advance_block,
    "stalled_pattern": _stalled_pattern,
    "deliberation": _deliberation,
    "tasuki_gap": _tasuki_gap,
    "upside_gap_two_crows": _upside_gap_two_crows,
    "three_line_strike": _three_line_strike,
    "unique_three_river": _unique_three_river,
    "breakaway": _breakaway,
    "mat_hold": _mat_hold,
    "rising_three_methods": _rising_three_methods,
    "falling_three_methods": _falling_three_methods,
    "ladder_bottom": _ladder_bottom,
    "concealing_baby_swallow": _concealing_baby_swallow,
    "stick_sandwich": _stick_sandwich,
    "tristar": _tristar,
    "identical_three_crows": _identical_three_crows,
    "two_crows": _two_crows,
    "up_down_gap_three_methods": _up_down_gap_three_methods,
    "downside_tasuki_gap": _downside_tasuki_gap,
    "upside_tasuki_gap": _upside_tasuki_gap,
    "side_by_side_white_lines": _side_by_side_white_lines,
}
