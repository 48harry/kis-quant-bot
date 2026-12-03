"""
기술적 지표 계산 모듈

Applied Skills: skills/investment-strategy-framework.md
- 모든 지표는 pandas DataFrame/Series 기반
- 입력 df 는 open/high/low/close/volume 컬럼을 가진 시간 오름차순 OHLCV DataFrame
- 기간 부족/빈 입력 시 에러 대신 Series 함수는 빈 Series(`pd.Series(dtype=float)`),
  스칼라 함수는 None 반환 (에러 발생 금지)
- RSI/ATR/ADX(및 RMA)는 Wilder 평활(`_wilder`, alpha=1/period)
"""

import math
from typing import Optional

import numpy as np
import pandas as pd


def _wilder(series: pd.Series, period: int) -> pd.Series:
    """Wilder 평활 (RMA): alpha = 1/period. RSI/ATR/ADX 표준 계산에 사용"""
    return series.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()


def _wma(series: pd.Series, period: int) -> pd.Series:
    """선형 가중 이동평균 (최근 값에 큰 가중치)"""
    weights = np.arange(1, period + 1, dtype=float)
    return series.rolling(window=period).apply(lambda x: np.dot(x, weights) / weights.sum(), raw=True)


def calc_ma(df: pd.DataFrame, period: int, column: str = "close") -> pd.Series:
    """
    단순 이동평균 (SMA) 계산

    Args:
        df: OHLCV DataFrame (column 으로 지정한 컬럼 필요)
        period: 기간
        column: 대상 컬럼 (기본: close)

    Returns:
        이동평균 Series (df 와 같은 인덱스, 앞 period-1 개는 NaN)
        데이터가 period 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period:
        return pd.Series(dtype=float)

    return df[column].rolling(window=period).mean()


def calc_std(df: pd.DataFrame, period: int, column: str = "close") -> pd.Series:
    """
    이동 표준편차 계산 (표본 표준편차, ddof=1)

    Args:
        df: OHLCV DataFrame (column 으로 지정한 컬럼 필요)
        period: 기간
        column: 대상 컬럼 (기본: close)

    Returns:
        표준편차 Series (앞 period-1 개는 NaN)
        데이터가 period 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period:
        return pd.Series(dtype=float)

    return df[column].rolling(window=period).std()


def calc_returns(df: pd.DataFrame, period: int) -> pd.Series:
    """
    기간 수익률 계산

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)
        period: 기간 (봉 수)

    Returns:
        수익률 Series (소수, 예: 0.05 = 5%, 앞 period 개는 NaN)
        데이터가 period 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period:
        return pd.Series(dtype=float)

    return df["close"].ffill().pct_change(periods=period, fill_method=None)


def calc_disparity(df: pd.DataFrame, period: int = 20) -> pd.Series:
    """
    이격도 계산: 현재가 / 이동평균 * 100

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)
        period: 이동평균 기간 (기본: 20)

    Returns:
        이격도 Series
        - 100 초과: 이동평균 위 (과매수 쪽)
        - 100 미만: 이동평균 아래 (과매도 쪽)
        데이터가 period 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period:
        return pd.Series(dtype=float)

    ma = calc_ma(df, period)
    return (df["close"] / ma) * 100


def calc_volatility(df: pd.DataFrame, period: int = 10) -> pd.Series:
    """
    변동성 계산 (일간 수익률의 이동 표준편차)

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)
        period: 기간 (기본: 10)

    Returns:
        변동성 Series (소수 단위, 앞 period 개는 NaN)
        데이터가 period+1 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period + 1:
        return pd.Series(dtype=float)

    daily_returns = df["close"].ffill().pct_change(fill_method=None)
    return daily_returns.rolling(window=period).std()


def calc_consecutive_days(df: pd.DataFrame, direction: str = "up") -> int:
    """
    최근 봉부터 거슬러 센 연속 상승/하락 일수

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)
        direction: "up" (종가 상승) 또는 그 외 값 (종가 하락으로 처리)

    Returns:
        연속 일수 (정수, 0 이상). 보합(변화 0)에서 끊긴다.
        데이터가 2개 미만이면 0.
    """
    if df.empty or len(df) < 2:
        return 0

    changes = df["close"].diff()

    if direction == "up":
        condition = (changes > 0).to_numpy()
    else:
        condition = (changes < 0).to_numpy()

    # 최근부터 역순으로 연속 카운트 (인덱스 0은 diff 가 NaN 이므로 제외)
    count = 0
    for i in range(len(condition) - 1, 0, -1):
        if condition[i]:
            count += 1
        else:
            break

    return count


def calc_daily_change(df: pd.DataFrame) -> Optional[float]:
    """
    전일 대비 등락률 계산

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)

    Returns:
        등락률 (%, 예: 5.0 = 5%)
        데이터가 2개 미만이거나 전일 종가가 0 이면 None
    """
    if df.empty or len(df) < 2:
        return None

    prev_close = df["close"].iloc[-2]
    curr_close = df["close"].iloc[-1]

    if prev_close == 0:
        return None

    return (curr_close - prev_close) / prev_close * 100


def calc_strong_close_ratio(df: pd.DataFrame) -> Optional[float]:
    """
    강한 종가 비율 계산: 당일 봉에서 종가가 고가에 얼마나 가까운지

    계산식: (Close - Low) / (High - Low)

    Args:
        df: OHLCV DataFrame (high/low/close 컬럼 필요, 마지막 행 사용)

    Returns:
        비율 (0.0 ~ 1.0)
        - 1.0에 가까움: 종가가 고가 근처 (강한 매수세)
        - 0.0에 가까움: 종가가 저가 근처 (강한 매도세)
        고가 = 저가(변동 없음)이면 0.5, 빈 입력이면 None

    Note:
        장마감 후 확정된 일봉 데이터로 계산해야 정확함
    """
    if df.empty:
        return None

    high = df["high"].iloc[-1]
    low = df["low"].iloc[-1]
    close = df["close"].iloc[-1]

    # 고가 = 저가인 경우 (변동 없음)
    if high == low:
        return 0.5

    return (close - low) / (high - low)


def calc_high_since(df: pd.DataFrame, days: int) -> Optional[int]:
    """
    최근 N일간 최고가 조회

    Args:
        df: OHLCV DataFrame (high 컬럼 필요)
        days: 조회 기간 (최근 days 행)

    Returns:
        최고가 (정수로 절사). 데이터가 days 개 미만이면 None
    """
    if df.empty or len(df) < days:
        return None

    return int(df["high"].tail(days).max())


def calc_low_since(df: pd.DataFrame, days: int) -> Optional[int]:
    """
    최근 N일간 최저가 조회

    Args:
        df: OHLCV DataFrame (low 컬럼 필요)
        days: 조회 기간 (최근 days 행)

    Returns:
        최저가 (정수로 절사). 데이터가 days 개 미만이면 None
    """
    if df.empty or len(df) < days:
        return None

    return int(df["low"].tail(days).min())


def get_latest_close(df: pd.DataFrame) -> Optional[int]:
    """
    최근 종가 조회

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)

    Returns:
        마지막 행의 종가 (정수로 절사). 빈 입력이면 None
    """
    if df.empty:
        return None

    return int(df["close"].iloc[-1])


def get_prev_close(df: pd.DataFrame) -> Optional[int]:
    """
    전일 종가 조회

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)

    Returns:
        마지막에서 두 번째 행의 종가 (정수로 절사). 데이터가 2개 미만이면 None
    """
    if df.empty or len(df) < 2:
        return None

    return int(df["close"].iloc[-2])


# =============================================================================
# 확장 지표 (Extended Indicators)
# =============================================================================


def calc_ema(df: pd.DataFrame, period: int, column: str = "close") -> pd.Series:
    """
    지수이동평균 (EMA) 계산 (span=period, adjust=False)

    Args:
        df: OHLCV DataFrame (column 으로 지정한 컬럼 필요)
        period: 기간
        column: 대상 컬럼 (기본: close)

    Returns:
        EMA Series (첫 행부터 값이 있음, 워밍업 NaN 없음)
        데이터가 period 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period:
        return pd.Series(dtype=float)

    return df[column].ewm(span=period, adjust=False).mean()


def calc_rsi(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """
    RSI (Relative Strength Index) 계산 - Wilder 평활

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)
        period: 기간 (기본: 14)

    Returns:
        RSI Series (0~100, 앞 period 개는 NaN)
        - 70 이상: 과매수
        - 30 이하: 과매도
        - 하락이 전혀 없는 구간(평균 손실 0)은 100
        데이터가 period+1 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period + 1:
        return pd.Series(dtype=float)

    delta = df["close"].diff()

    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)

    # Wilder 평활 (alpha=1/period) - HTS/TradingView 표준 RSI 와 일치
    avg_gain = _wilder(gain, period)
    avg_loss = _wilder(loss, period)

    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    rsi = 100 - (100 / (1 + rs))

    # 하락이 전혀 없는 구간(avg_loss=0)은 RSI=100
    rsi = rsi.where(avg_loss != 0.0, 100.0)
    rsi[avg_gain.isna()] = np.nan  # 워밍업 구간은 NaN 유지

    return rsi


def calc_macd(
    df: pd.DataFrame,
    fast_period: int = 12,
    slow_period: int = 26,
    signal_period: int = 9
) -> pd.Series:
    """
    MACD 라인 계산

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)
        fast_period: 단기 EMA 기간 (기본: 12)
        slow_period: 장기 EMA 기간 (기본: 26)
        signal_period: 시그널 EMA 기간 (기본: 9, 이 함수에서는 사용하지 않음)

    Returns:
        MACD 라인 Series (fast EMA - slow EMA)
        데이터가 slow_period 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < slow_period:
        return pd.Series(dtype=float)

    fast_ema = calc_ema(df, fast_period)
    slow_ema = calc_ema(df, slow_period)

    return fast_ema - slow_ema


def calc_macd_signal(
    df: pd.DataFrame,
    fast_period: int = 12,
    slow_period: int = 26,
    signal_period: int = 9
) -> pd.Series:
    """
    MACD 시그널 라인 계산

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)
        fast_period: 단기 EMA 기간 (기본: 12)
        slow_period: 장기 EMA 기간 (기본: 26)
        signal_period: 시그널 EMA 기간 (기본: 9)

    Returns:
        시그널 라인 Series (MACD 의 EMA)
        데이터가 slow_period 개 미만이면 빈 Series.
    """
    macd = calc_macd(df, fast_period, slow_period, signal_period)

    if macd.empty:
        return pd.Series(dtype=float)

    return macd.ewm(span=signal_period, adjust=False).mean()


def calc_macd_histogram(
    df: pd.DataFrame,
    fast_period: int = 12,
    slow_period: int = 26,
    signal_period: int = 9
) -> pd.Series:
    """
    MACD 히스토그램 계산

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)
        fast_period: 단기 EMA 기간 (기본: 12)
        slow_period: 장기 EMA 기간 (기본: 26)
        signal_period: 시그널 EMA 기간 (기본: 9)

    Returns:
        MACD 히스토그램 Series (MACD - Signal)
        데이터가 slow_period 개 미만이면 빈 Series.
    """
    macd = calc_macd(df, fast_period, slow_period, signal_period)
    signal = calc_macd_signal(df, fast_period, slow_period, signal_period)

    if macd.empty or signal.empty:
        return pd.Series(dtype=float)

    return macd - signal


def calc_bb_middle(df: pd.DataFrame, period: int = 20) -> pd.Series:
    """
    볼린저밴드 중심선 (SMA, calc_ma 와 동일)

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)
        period: 기간 (기본: 20)

    Returns:
        중심선 Series (앞 period-1 개는 NaN)
        데이터가 period 개 미만이면 빈 Series.
    """
    return calc_ma(df, period)


def calc_bb_upper(df: pd.DataFrame, period: int = 20, std_dev: float = 2.0) -> pd.Series:
    """
    볼린저밴드 상단선 (중심선 + 표준편차 × std_dev)

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)
        period: 기간 (기본: 20)
        std_dev: 표준편차 배수 (기본: 2.0)

    Returns:
        상단선 Series (앞 period-1 개는 NaN)
        데이터가 period 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period:
        return pd.Series(dtype=float)

    middle = calc_bb_middle(df, period)
    std = calc_std(df, period)

    return middle + (std * std_dev)


def calc_bb_lower(df: pd.DataFrame, period: int = 20, std_dev: float = 2.0) -> pd.Series:
    """
    볼린저밴드 하단선 (중심선 - 표준편차 × std_dev)

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)
        period: 기간 (기본: 20)
        std_dev: 표준편차 배수 (기본: 2.0)

    Returns:
        하단선 Series (앞 period-1 개는 NaN)
        데이터가 period 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period:
        return pd.Series(dtype=float)

    middle = calc_bb_middle(df, period)
    std = calc_std(df, period)

    return middle - (std * std_dev)


def calc_bb_width(df: pd.DataFrame, period: int = 20, std_dev: float = 2.0) -> pd.Series:
    """
    볼린저밴드 폭 (밴드 수축/확장 판단)

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)
        period: 기간 (기본: 20)
        std_dev: 표준편차 배수 (기본: 2.0)

    Returns:
        밴드 폭 Series (상단 - 하단, 가격 단위)
        데이터가 period 개 미만이면 빈 Series.
    """
    upper = calc_bb_upper(df, period, std_dev)
    lower = calc_bb_lower(df, period, std_dev)

    if upper.empty or lower.empty:
        return pd.Series(dtype=float)

    return upper - lower


def calc_bb_percent(df: pd.DataFrame, period: int = 20, std_dev: float = 2.0) -> pd.Series:
    """
    볼린저밴드 %B (밴드 안 현재가 위치)

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)
        period: 기간 (기본: 20)
        std_dev: 표준편차 배수 (기본: 2.0)

    Returns:
        %B Series (0이면 하단, 1이면 상단, 밴드 밖이면 0~1 을 벗어남).
        밴드 폭이 0 인 구간은 NaN/inf
        데이터가 period 개 미만이면 빈 Series.
    """
    upper = calc_bb_upper(df, period, std_dev)
    lower = calc_bb_lower(df, period, std_dev)

    if upper.empty or lower.empty:
        return pd.Series(dtype=float)

    return (df["close"] - lower) / (upper - lower)


def calc_stochastic_k(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """
    스토캐스틱 %K 계산 (Fast %K)

    Args:
        df: OHLCV DataFrame (high/low/close 컬럼 필요)
        period: 기간 (기본: 14)

    Returns:
        %K Series (0~100, 앞 period-1 개는 NaN, 기간 고저가 같으면 NaN/inf)
        데이터가 period 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period:
        return pd.Series(dtype=float)

    lowest_low = df["low"].rolling(window=period).min()
    highest_high = df["high"].rolling(window=period).max()

    k = ((df["close"] - lowest_low) / (highest_high - lowest_low)) * 100

    return k


def calc_stochastic_d(df: pd.DataFrame, k_period: int = 14, d_period: int = 3) -> pd.Series:
    """
    스토캐스틱 %D 계산 (%K 의 단순 이동평균)

    Args:
        df: OHLCV DataFrame (high/low/close 컬럼 필요)
        k_period: %K 기간 (기본: 14)
        d_period: %D 기간 (기본: 3)

    Returns:
        %D Series
        데이터가 k_period 개 미만이면 빈 Series.
    """
    k = calc_stochastic_k(df, k_period)

    if k.empty:
        return pd.Series(dtype=float)

    return k.rolling(window=d_period).mean()


def calc_atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """
    ATR (Average True Range) 계산 - True Range 의 Wilder 평활

    Args:
        df: OHLCV DataFrame (high/low/close 컬럼 필요)
        period: 기간 (기본: 14)

    Returns:
        ATR Series (가격 단위, 앞 period-1 개는 NaN)
        데이터가 period+1 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period + 1:
        return pd.Series(dtype=float)

    high = df["high"]
    low = df["low"]
    close = df["close"]

    # True Range 계산
    tr1 = high - low
    tr2 = abs(high - close.shift(1))
    tr3 = abs(low - close.shift(1))

    tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)

    # ATR = TR의 Wilder 평활 (alpha=1/period)
    return _wilder(tr, period)


def calc_cci(df: pd.DataFrame, period: int = 20) -> pd.Series:
    """
    CCI (Commodity Channel Index) 계산

    Args:
        df: OHLCV DataFrame (high/low/close 컬럼 필요)
        period: 기간 (기본: 20)

    Returns:
        CCI Series
        - +100 이상: 과매수
        - -100 이하: 과매도
        평균 편차가 0 인 구간은 NaN
        데이터가 period 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period:
        return pd.Series(dtype=float)

    # Typical Price
    tp = (df["high"] + df["low"] + df["close"]) / 3

    # SMA of TP
    tp_sma = tp.rolling(window=period).mean()

    # Mean Deviation
    mean_dev = tp.rolling(window=period).apply(lambda x: np.abs(x - x.mean()).mean(), raw=True)

    # CCI
    return (tp - tp_sma) / (0.015 * mean_dev.replace(0, np.nan))


def calc_williams_r(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """
    윌리엄스 %R 계산

    Args:
        df: OHLCV DataFrame (high/low/close 컬럼 필요)
        period: 기간 (기본: 14)

    Returns:
        %R Series (-100~0)
        - -20 이상: 과매수
        - -80 이하: 과매도
        데이터가 period 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period:
        return pd.Series(dtype=float)

    highest_high = df["high"].rolling(window=period).max()
    lowest_low = df["low"].rolling(window=period).min()

    wr = ((highest_high - df["close"]) / (highest_high - lowest_low)) * -100

    return wr


def calc_obv(df: pd.DataFrame) -> pd.Series:
    """
    OBV (On-Balance Volume) 계산

    Args:
        df: OHLCV DataFrame (close/volume 컬럼 필요)

    Returns:
        OBV Series (첫 값은 첫날 거래량, 이후 종가 상승 +거래량 / 하락 -거래량 / 보합 0 누적)
        데이터가 2개 미만이면 빈 Series.
    """
    if df.empty or len(df) < 2:
        return pd.Series(dtype=float)

    # 벡터화: 종가 방향(+1/-1/0) × 거래량의 누적합, 첫 값은 첫날 거래량
    direction = np.sign(df["close"].diff()).fillna(0.0)
    signed_volume = direction * df["volume"].astype(float)
    signed_volume.iloc[0] = float(df["volume"].iloc[0])

    return signed_volume.cumsum()


def calc_volume_ma(df: pd.DataFrame, period: int = 20) -> pd.Series:
    """
    거래량 이동평균

    Args:
        df: OHLCV DataFrame (volume 컬럼 필요)
        period: 기간 (기본: 20)

    Returns:
        거래량 MA Series (앞 period-1 개는 NaN)
        데이터가 period 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period:
        return pd.Series(dtype=float)

    return df["volume"].rolling(window=period).mean()


def calc_vwap(df: pd.DataFrame) -> pd.Series:
    """
    VWAP (Volume Weighted Average Price) 계산

    Args:
        df: OHLCV DataFrame (high/low/close/volume 컬럼 필요)

    Returns:
        VWAP Series (df 첫 행부터 누적, 일자별 리셋 없음. 누적 거래량 0 이면 NaN)
        빈 입력이면 빈 Series.
    """
    if df.empty:
        return pd.Series(dtype=float)

    tp = (df["high"] + df["low"] + df["close"]) / 3
    cumulative_tp_vol = (tp * df["volume"]).cumsum()
    cumulative_vol = df["volume"].cumsum()

    return cumulative_tp_vol / cumulative_vol


def calc_mfi(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """
    MFI (Money Flow Index) 계산 - 거래량 가중 RSI

    Args:
        df: OHLCV DataFrame (high/low/close/volume 컬럼 필요)
        period: 기간 (기본: 14)

    Returns:
        MFI Series (0~100)
        - 80 이상: 과매수
        - 20 이하: 과매도
        데이터가 period+1 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period + 1:
        return pd.Series(dtype=float)

    # Typical Price
    tp = (df["high"] + df["low"] + df["close"]) / 3

    # Raw Money Flow
    rmf = tp * df["volume"]

    # Money Flow Direction
    tp_diff = tp.diff()

    positive_mf = rmf.where(tp_diff > 0, 0.0)
    negative_mf = rmf.where(tp_diff < 0, 0.0)

    # Money Ratio
    positive_sum = positive_mf.rolling(window=period).sum()
    negative_sum = negative_mf.rolling(window=period).sum()

    mr = positive_sum / negative_sum

    # MFI
    mfi = 100 - (100 / (1 + mr))

    return mfi


def calc_adx(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """
    ADX (Average Directional Index) 계산 - 추세 강도, Wilder 평활

    Args:
        df: OHLCV DataFrame (high/low/close 컬럼 필요)
        period: 기간 (기본: 14)

    Returns:
        ADX Series (0~100)
        - 25 이상: 추세 존재
        - 20 이하: 추세 없음 (횡보)
        데이터가 period*2 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period * 2:
        return pd.Series(dtype=float)

    high = df["high"]
    low = df["low"]

    # +DM, -DM (원본 diff 로 비교 후 0 처리 - 두 번째 where 가 첫 번째 결과에 영향받지 않도록)
    up_move = high.diff()
    down_move = -low.diff()

    plus_dm = up_move.where((up_move > down_move) & (up_move > 0), 0.0)
    minus_dm = down_move.where((down_move > up_move) & (down_move > 0), 0.0)

    # ATR (Wilder)
    atr = calc_atr(df, period).replace(0.0, np.nan)

    # +DI, -DI (Wilder 평활)
    plus_di = 100 * (_wilder(plus_dm, period) / atr)
    minus_di = 100 * (_wilder(minus_dm, period) / atr)

    # DX
    di_sum = (plus_di + minus_di).replace(0.0, np.nan)
    dx = 100 * (plus_di - minus_di).abs() / di_sum

    # ADX = DX의 Wilder 평활
    return _wilder(dx, period)


def calc_roc(df: pd.DataFrame, period: int = 10) -> pd.Series:
    """
    ROC (Rate of Change) 계산 - 변화율

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)
        period: 기간 (기본: 10)

    Returns:
        ROC Series (%, 예: 5.0 = 5% 상승, 앞 period 개는 NaN)
        데이터가 period+1 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period + 1:
        return pd.Series(dtype=float)

    return df["close"].ffill().pct_change(periods=period, fill_method=None) * 100


# =============================================================================
# Phase 2 Tier 1 지표 (12개 추가)
# =============================================================================


def calc_momentum(df: pd.DataFrame, period: int = 10) -> pd.Series:
    """
    모멘텀 (현재가 - N일전 가격)

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)
        period: 기간 (기본: 10)

    Returns:
        모멘텀 Series (가격 단위, 앞 period 개는 NaN)
        데이터가 period+1 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period + 1:
        return pd.Series(dtype=float)
    return df["close"] - df["close"].shift(period)


def calc_stochrsi(
    df: pd.DataFrame, rsi_period: int = 14, stoch_period: int = 14
) -> pd.Series:
    """
    스토캐스틱 RSI (%K): RSI 에 스토캐스틱을 적용

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)
        rsi_period: RSI 기간 (기본: 14)
        stoch_period: 스토캐스틱 기간 (기본: 14)

    Returns:
        StochRSI Series (0~100, 기간 내 RSI 가 일정하면 NaN)
        RSI 가 비었거나 유효 RSI 값이 stoch_period 개 미만이면 빈 Series.
    """
    rsi = calc_rsi(df, rsi_period)
    if rsi.empty or len(rsi.dropna()) < stoch_period:
        return pd.Series(dtype=float)
    lowest_rsi = rsi.rolling(window=stoch_period).min()
    highest_rsi = rsi.rolling(window=stoch_period).max()
    return ((rsi - lowest_rsi) / (highest_rsi - lowest_rsi)) * 100


def calc_aroon_up(df: pd.DataFrame, period: int = 25) -> pd.Series:
    """
    아룬 업: 100 × (period - 최고가 이후 경과일) / period

    Args:
        df: OHLCV DataFrame (high 컬럼 필요)
        period: 기간 (기본: 25)

    Returns:
        Aroon Up Series (0~100, 앞 period 개는 NaN)
        데이터가 period+1 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period + 1:
        return pd.Series(dtype=float)
    # 윈도우(period+1개) 내 최고가 위치(argmax) / period × 100 과 동일
    return df["high"].rolling(window=period + 1).apply(
        lambda x: x.argmax() / period * 100, raw=True
    )


def calc_aroon_down(df: pd.DataFrame, period: int = 25) -> pd.Series:
    """
    아룬 다운: 100 × (period - 최저가 이후 경과일) / period

    Args:
        df: OHLCV DataFrame (low 컬럼 필요)
        period: 기간 (기본: 25)

    Returns:
        Aroon Down Series (0~100, 앞 period 개는 NaN)
        데이터가 period+1 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period + 1:
        return pd.Series(dtype=float)
    return df["low"].rolling(window=period + 1).apply(
        lambda x: x.argmin() / period * 100, raw=True
    )


def calc_natr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """
    정규화 ATR (ATR / Close * 100)

    Args:
        df: OHLCV DataFrame (high/low/close 컬럼 필요)
        period: ATR 기간 (기본: 14)

    Returns:
        NATR Series (%)
        데이터가 period+1 개 미만이면 빈 Series.
    """
    atr = calc_atr(df, period)
    if atr.empty:
        return pd.Series(dtype=float)
    return (atr / df["close"]) * 100


def calc_keltner_upper(
    df: pd.DataFrame, ema_period: int = 20, atr_period: int = 10, multiplier: float = 2.0
) -> pd.Series:
    """
    켈트너 채널 상단 (EMA + ATR × multiplier)

    Args:
        df: OHLCV DataFrame (high/low/close 컬럼 필요)
        ema_period: 중심 EMA 기간 (기본: 20)
        atr_period: ATR 기간 (기본: 10)
        multiplier: ATR 배수 (기본: 2.0)

    Returns:
        상단선 Series
        데이터가 ema_period 개 미만이거나 atr_period+1 개 미만이면 빈 Series.
    """
    ema = calc_ema(df, ema_period)
    atr = calc_atr(df, atr_period)
    if ema.empty or atr.empty:
        return pd.Series(dtype=float)
    return ema + (atr * multiplier)


def calc_keltner_lower(
    df: pd.DataFrame, ema_period: int = 20, atr_period: int = 10, multiplier: float = 2.0
) -> pd.Series:
    """
    켈트너 채널 하단 (EMA - ATR × multiplier)

    Args:
        df: OHLCV DataFrame (high/low/close 컬럼 필요)
        ema_period: 중심 EMA 기간 (기본: 20)
        atr_period: ATR 기간 (기본: 10)
        multiplier: ATR 배수 (기본: 2.0)

    Returns:
        하단선 Series
        데이터가 ema_period 개 미만이거나 atr_period+1 개 미만이면 빈 Series.
    """
    ema = calc_ema(df, ema_period)
    atr = calc_atr(df, atr_period)
    if ema.empty or atr.empty:
        return pd.Series(dtype=float)
    return ema - (atr * multiplier)


def calc_donchian_upper(df: pd.DataFrame, period: int = 20) -> pd.Series:
    """
    돈치안 채널 상단 (N일 최고가)

    Args:
        df: OHLCV DataFrame (high 컬럼 필요)
        period: 기간 (기본: 20)

    Returns:
        상단선 Series (당일 포함 period 봉 최고가)
        데이터가 period 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period:
        return pd.Series(dtype=float)
    return df["high"].rolling(window=period).max()


def calc_donchian_lower(df: pd.DataFrame, period: int = 20) -> pd.Series:
    """
    돈치안 채널 하단 (N일 최저가)

    Args:
        df: OHLCV DataFrame (low 컬럼 필요)
        period: 기간 (기본: 20)

    Returns:
        하단선 Series (당일 포함 period 봉 최저가)
        데이터가 period 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period:
        return pd.Series(dtype=float)
    return df["low"].rolling(window=period).min()


def calc_supertrend(
    df: pd.DataFrame, period: int = 10, multiplier: float = 3.0
) -> pd.Series:
    """
    슈퍼트렌드 (1=상승추세, -1=하락추세)

    Args:
        df: OHLCV DataFrame (high/low/close 컬럼 필요)
        period: ATR 기간 (기본: 10)
        multiplier: ATR 배수 (기본: 3.0)

    Returns:
        방향 Series (float 1.0/-1.0, 첫 값 1). 종가가 직전 봉의 상단 밴드(hl2 + ATR×multiplier)를
        넘으면 1, 하단 밴드 아래면 -1, 그 외(밴드 NaN 워밍업 포함)는 직전 방향 유지.
        밴드 래칫(최종 밴드 고정)이 없는 단순화 구현
        데이터가 period+1 개 미만이면 빈 Series.
    """
    atr = calc_atr(df, period)
    if atr.empty:
        return pd.Series(dtype=float)

    hl2 = (df["high"] + df["low"]) / 2
    upper = (hl2 + (multiplier * atr)).to_numpy(dtype=float)
    lower = (hl2 - (multiplier * atr)).to_numpy(dtype=float)
    close = df["close"].to_numpy(dtype=float)

    direction = np.ones(len(close))
    for i in range(1, len(close)):
        if close[i] > upper[i - 1]:
            direction[i] = 1
        elif close[i] < lower[i - 1]:
            direction[i] = -1
        else:
            direction[i] = direction[i - 1]

    return pd.Series(direction, index=df.index)


def calc_sar(
    df: pd.DataFrame, af_start: float = 0.02, af_max: float = 0.2
) -> pd.Series:
    """
    파라볼릭 SAR

    Args:
        df: OHLCV DataFrame (high/low 컬럼 필요)
        af_start: 가속 계수 초기값·증가폭 (기본: 0.02)
        af_max: 가속 계수 상한 (기본: 0.2)

    Returns:
        SAR Series (가격 단위). 상승 추세·SAR=첫 저가로 시작하며, 가격이 SAR 을 뚫으면
        추세를 뒤집고 SAR 을 극점(EP)으로 재설정
        데이터가 2개 미만이면 빈 Series.
    """
    if df.empty or len(df) < 2:
        return pd.Series(dtype=float)

    high = df["high"].to_numpy(dtype=float)
    low = df["low"].to_numpy(dtype=float)
    sar = np.empty(len(df))
    trend = 1
    ep = high[0]
    af = af_start
    sar[0] = low[0]

    for i in range(1, len(df)):
        sar[i] = sar[i - 1] + af * (ep - sar[i - 1])

        if trend == 1:
            if low[i] < sar[i]:
                trend = -1
                sar[i] = ep
                ep = low[i]
                af = af_start
            elif high[i] > ep:
                ep = high[i]
                af = min(af + af_start, af_max)
        else:
            if high[i] > sar[i]:
                trend = 1
                sar[i] = ep
                ep = high[i]
                af = af_start
            elif low[i] < ep:
                ep = low[i]
                af = min(af + af_start, af_max)

    return pd.Series(sar, index=df.index)


def calc_ichimoku_tenkan(df: pd.DataFrame, period: int = 9) -> pd.Series:
    """
    이치모쿠 전환선 (Tenkan-sen): 기간 (최고가 + 최저가) / 2

    Args:
        df: OHLCV DataFrame (high/low 컬럼 필요)
        period: 기간 (기본: 9)

    Returns:
        전환선 Series (앞 period-1 개는 NaN)
        데이터가 period 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period:
        return pd.Series(dtype=float)
    return (df["high"].rolling(window=period).max() + df["low"].rolling(window=period).min()) / 2


def calc_ichimoku_kijun(df: pd.DataFrame, period: int = 26) -> pd.Series:
    """
    이치모쿠 기준선 (Kijun-sen): 기간 (최고가 + 최저가) / 2

    Args:
        df: OHLCV DataFrame (high/low 컬럼 필요)
        period: 기간 (기본: 26)

    Returns:
        기준선 Series (앞 period-1 개는 NaN)
        데이터가 period 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period:
        return pd.Series(dtype=float)
    return (df["high"].rolling(window=period).max() + df["low"].rolling(window=period).min()) / 2


def calc_hma(df: pd.DataFrame, period: int = 20) -> pd.Series:
    """
    헐 이동평균 (Hull Moving Average): WMA(2·WMA(n/2) − WMA(n), √n)

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)
        period: 기간 (기본: 20)

    Returns:
        HMA Series (앞쪽 약 period+√period-2 개는 NaN)
        데이터가 period 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period:
        return pd.Series(dtype=float)
    half_period = max(1, int(period / 2))
    sqrt_period = max(1, int(round(math.sqrt(period))))
    wma_half = _wma(df["close"], half_period)
    wma_full = _wma(df["close"], period)
    diff = 2 * wma_half - wma_full
    return _wma(diff, sqrt_period)


def calc_dema(df: pd.DataFrame, period: int = 20) -> pd.Series:
    """
    이중 지수이동평균 (Double EMA): 2·EMA − EMA(EMA)

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)
        period: 기간 (기본: 20)

    Returns:
        DEMA Series
        데이터가 period 개 미만이면 빈 Series.
    """
    ema1 = calc_ema(df, period)
    if ema1.empty:
        return pd.Series(dtype=float)
    ema2_series = ema1.ewm(span=period, adjust=False).mean()
    return 2 * ema1 - ema2_series


def calc_cmf(df: pd.DataFrame, period: int = 20) -> pd.Series:
    """
    차이킨 머니 플로우 (Chaikin Money Flow)

    Args:
        df: OHLCV DataFrame (high/low/close/volume 컬럼 필요)
        period: 기간 (기본: 20)

    Returns:
        CMF Series (-1~1, 고가=저가인 봉의 승수는 0 처리)
        데이터가 period 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period:
        return pd.Series(dtype=float)
    mfm = ((df["close"] - df["low"]) - (df["high"] - df["close"])) / (df["high"] - df["low"])
    mfm = mfm.fillna(0)
    mfv = mfm * df["volume"]
    return mfv.rolling(window=period).sum() / df["volume"].rolling(window=period).sum()


# ──────────────────────────────────────────────────────────────
# Tier 2 지표 (48개 추가)
# ──────────────────────────────────────────────────────────────

# ── 이동평균 (10개) ──────────────────────────────────────────

def calc_tema(df: pd.DataFrame, period: int = 20) -> pd.Series:
    """
    삼중 EMA (Triple EMA): 3·E1 − 3·E2 + E3

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)
        period: 기간 (기본: 20)

    Returns:
        TEMA Series
        데이터가 period 개 미만이면 빈 Series.
    """
    ema1 = calc_ema(df, period)
    if ema1.empty:
        return pd.Series(dtype=float)
    ema2 = ema1.ewm(span=period, adjust=False).mean()
    ema3 = ema2.ewm(span=period, adjust=False).mean()
    return 3 * ema1 - 3 * ema2 + ema3


def calc_kama(df: pd.DataFrame, period: int = 20) -> pd.Series:
    """
    카우프만 적응형 이동평균 (Kaufman Adaptive MA, fast=2, slow=30)

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)
        period: 효율비(ER) 기간 (기본: 20)

    Returns:
        KAMA Series (period-1 번째 행을 종가로 시작, 그 앞은 NaN)
        데이터가 period 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period:
        return pd.Series(dtype=float)
    close = df["close"]
    direction = (close - close.shift(period)).abs()
    volatility = close.diff().abs().rolling(window=period).sum()
    er = (direction / volatility.replace(0, np.nan)).fillna(0.0)  # 변동 없음 → ER=0 (slow)
    fast_sc, slow_sc = 2 / 3, 2 / 31
    sc = ((er * (fast_sc - slow_sc) + slow_sc) ** 2).to_numpy(dtype=float)

    c = close.to_numpy(dtype=float)
    kama = np.full(len(c), np.nan)
    kama[period - 1] = c[period - 1]
    for i in range(period, len(c)):
        kama[i] = kama[i - 1] + sc[i] * (c[i] - kama[i - 1])
    return pd.Series(kama, index=close.index)


def calc_alma(df: pd.DataFrame, period: int = 20, sigma: float = 6.0, offset: float = 0.85) -> pd.Series:
    """
    아르노 르구 이동평균 (Arnaud Legoux MA) - 가우시안 가중

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)
        period: 기간 (기본: 20)
        sigma: 가우시안 폭 계수 (기본: 6.0)
        offset: 가중 중심 위치 0~1, 1 에 가까울수록 최근 봉 쪽 (기본: 0.85)

    Returns:
        ALMA Series (앞 period-1 개는 NaN)
        데이터가 period 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period:
        return pd.Series(dtype=float)
    close = df["close"]
    m = offset * (period - 1)
    s = period / sigma
    w = np.exp(-((np.arange(period) - m) ** 2) / (2 * s * s))
    w /= w.sum()
    return close.rolling(window=period).apply(lambda x: np.dot(x, w), raw=True)


def calc_lwma(df: pd.DataFrame, period: int = 20) -> pd.Series:
    """
    선형 가중 이동평균 (Linear Weighted MA)

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)
        period: 기간 (기본: 20)

    Returns:
        LWMA Series (앞 period-1 개는 NaN)
        데이터가 period 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period:
        return pd.Series(dtype=float)
    return _wma(df["close"], period)


def calc_trima(df: pd.DataFrame, period: int = 20) -> pd.Series:
    """
    삼각 이동평균 (Triangular MA) — SMA의 SMA

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)
        period: 기간 (기본: 20)

    Returns:
        TRIMA Series (두 번의 (period+1)//2 SMA)
        데이터가 period 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period:
        return pd.Series(dtype=float)
    half = (period + 1) // 2
    sma1 = df["close"].rolling(window=half).mean()
    return sma1.rolling(window=half).mean()


def calc_t3(df: pd.DataFrame, period: int = 20, volume_factor: float = 0.7) -> pd.Series:
    """
    T3 이동평균 (Tillson T3) - 6중 EMA 조합

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)
        period: EMA 기간 (기본: 20)
        volume_factor: 볼륨 팩터 v (기본: 0.7)

    Returns:
        T3 Series
        데이터가 period 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period:
        return pd.Series(dtype=float)
    close = df["close"]
    v = volume_factor
    c1 = -(v ** 3)
    c2 = 3 * v * v + 3 * v * v * v
    c3 = -6 * v * v - 3 * v - 3 * v * v * v
    c4 = 1 + 3 * v + v * v * v + 3 * v * v
    e1 = close.ewm(span=period, adjust=False).mean()
    e2 = e1.ewm(span=period, adjust=False).mean()
    e3 = e2.ewm(span=period, adjust=False).mean()
    e4 = e3.ewm(span=period, adjust=False).mean()
    e5 = e4.ewm(span=period, adjust=False).mean()
    e6 = e5.ewm(span=period, adjust=False).mean()
    return c1 * e6 + c2 * e5 + c3 * e4 + c4 * e3


def calc_zlema(df: pd.DataFrame, period: int = 20) -> pd.Series:
    """
    제로 래그 EMA (Zero Lag EMA): EMA(2·close − close[lag])

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)
        period: 기간 (기본: 20), lag = (period-1)//2

    Returns:
        ZLEMA Series
        데이터가 period 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period:
        return pd.Series(dtype=float)
    lag = (period - 1) // 2
    adjusted = 2 * df["close"] - df["close"].shift(lag)
    return adjusted.ewm(span=period, adjust=False).mean()


def calc_wma(df: pd.DataFrame, period: int = 20) -> pd.Series:
    """
    가중 이동평균 (Weighted MA) — 선형 가중 (calc_lwma 와 동일)

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)
        period: 기간 (기본: 20)

    Returns:
        WMA Series (앞 period-1 개는 NaN)
        데이터가 period 개 미만이면 빈 Series.
    """
    return calc_lwma(df, period)


def calc_rma(df: pd.DataFrame, period: int = 20) -> pd.Series:
    """
    Wilder 평활 이동평균 (RMA, alpha=1/period). 과거 calc_wma 가 이 계산을 했음

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)
        period: 기간 (기본: 20)

    Returns:
        RMA Series (앞 period-1 개는 NaN)
        데이터가 period 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period:
        return pd.Series(dtype=float)
    return _wilder(df["close"], period)


def calc_frama(df: pd.DataFrame, period: int = 20) -> pd.Series:
    """
    프랙탈 적응형 이동평균 (Fractal Adaptive MA) — 근사 구현

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)
        period: 기간 (기본: 20, 절반 구간 = period//2)

    Returns:
        FRAMA Series (period-1 번째 행을 종가로 시작, 그 앞은 NaN. alpha 는 0.01~1.0, 계산 불가 시 0.5)
        데이터가 period 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period:
        return pd.Series(dtype=float)
    close = df["close"]
    half = period // 2
    h1 = close.rolling(half).max()
    l1 = close.rolling(half).min()
    h2 = close.shift(half).rolling(half).max()
    l2 = close.shift(half).rolling(half).min()
    h_all = close.rolling(period).max()
    l_all = close.rolling(period).min()
    n1 = (h1 - l1) / half
    n2 = (h2 - l2) / half
    n3 = (h_all - l_all) / period
    with np.errstate(divide="ignore", invalid="ignore"):
        d = (np.log(n1 + n2) - np.log(n3)) / np.log(2)
    alpha = np.exp(-4.6 * (d - 1)).clip(0.01, 1.0).fillna(0.5).to_numpy(dtype=float)

    c = close.to_numpy(dtype=float)
    frama = np.full(len(c), np.nan)
    start = period - 1
    frama[start] = c[start]
    for i in range(start + 1, len(c)):
        frama[i] = alpha[i] * c[i] + (1 - alpha[i]) * frama[i - 1]
    return pd.Series(frama, index=close.index)


def calc_vidya(df: pd.DataFrame, period: int = 20) -> pd.Series:
    """
    가변 인덱스 동적 평균 (Variable Index Dynamic Average) - CMO 로 평활 계수 조절

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)
        period: EMA·CMO 기간 (기본: 20)

    Returns:
        VIDYA Series (period-1 번째 행을 종가로 시작, 그 앞은 NaN)
        데이터가 period 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period:
        return pd.Series(dtype=float)
    close = df["close"]
    cmo_abs = (calc_cmo(df, period).abs() / 100).fillna(0.0).to_numpy(dtype=float)
    sc = 2 / (period + 1)

    c = close.to_numpy(dtype=float)
    vidya = np.full(len(c), np.nan)
    vidya[period - 1] = c[period - 1]
    for i in range(period, len(c)):
        k = sc * cmo_abs[i]
        vidya[i] = k * c[i] + (1 - k) * vidya[i - 1]
    return pd.Series(vidya, index=close.index)


# ── 오실레이터 (11개) ───────────────────────────────────────

def calc_apo(df: pd.DataFrame, fast: int = 12, slow: int = 26) -> pd.Series:
    """
    절대 가격 오실레이터 (Absolute Price Oscillator): EMA(fast) − EMA(slow)

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)
        fast: 단기 EMA 기간 (기본: 12)
        slow: 장기 EMA 기간 (기본: 26)

    Returns:
        APO Series (가격 단위)
        데이터가 slow 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < slow:
        return pd.Series(dtype=float)
    ema_fast = df["close"].ewm(span=fast, adjust=False).mean()
    ema_slow = df["close"].ewm(span=slow, adjust=False).mean()
    return ema_fast - ema_slow


def calc_ppo(df: pd.DataFrame, fast: int = 12, slow: int = 26) -> pd.Series:
    """
    백분율 가격 오실레이터 (Percentage Price Oscillator)

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)
        fast: 단기 EMA 기간 (기본: 12)
        slow: 장기 EMA 기간 (기본: 26)

    Returns:
        PPO Series (%, (EMA(fast) − EMA(slow)) / EMA(slow) × 100)
        데이터가 slow 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < slow:
        return pd.Series(dtype=float)
    ema_fast = df["close"].ewm(span=fast, adjust=False).mean()
    ema_slow = df["close"].ewm(span=slow, adjust=False).mean()
    return ((ema_fast - ema_slow) / ema_slow) * 100


def calc_cmo(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """
    샹데 모멘텀 오실레이터 (Chande Momentum Oscillator)

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)
        period: 기간 (기본: 14)

    Returns:
        CMO Series (-100~100, 기간 내 변화가 없으면 NaN)
        데이터가 period 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period:
        return pd.Series(dtype=float)
    diff = df["close"].diff()
    gain = diff.clip(lower=0).rolling(window=period).sum()
    loss = (-diff.clip(upper=0)).rolling(window=period).sum()
    return ((gain - loss) / (gain + loss).replace(0, np.nan)) * 100


def calc_ao(df: pd.DataFrame) -> pd.Series:
    """
    어썸 오실레이터 (Awesome Oscillator): SMA5(hl2) − SMA34(hl2)

    Args:
        df: OHLCV DataFrame (high/low 컬럼 필요)

    Returns:
        AO Series (가격 단위, 앞 33개는 NaN)
        데이터가 34개 미만이면 빈 Series.
    """
    if df.empty or len(df) < 34:
        return pd.Series(dtype=float)
    hl2 = (df["high"] + df["low"]) / 2
    return hl2.rolling(window=5).mean() - hl2.rolling(window=34).mean()


def calc_cho(df: pd.DataFrame, fast: int = 3, slow: int = 10) -> pd.Series:
    """
    차이킨 오실레이터 (Chaikin Oscillator) — ADL의 EMA 차이

    Args:
        df: OHLCV DataFrame (high/low/close/volume 컬럼 필요)
        fast: 단기 EMA 기간 (기본: 3)
        slow: 장기 EMA 기간 (기본: 10)

    Returns:
        Chaikin Oscillator Series
        데이터가 slow 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < slow:
        return pd.Series(dtype=float)
    adl = calc_adl(df)
    if adl.empty:
        return pd.Series(dtype=float)
    return adl.ewm(span=fast, adjust=False).mean() - adl.ewm(span=slow, adjust=False).mean()


def calc_ultosc(df: pd.DataFrame, p1: int = 7, p2: int = 14, p3: int = 28) -> pd.Series:
    """
    궁극 오실레이터 (Ultimate Oscillator)

    Args:
        df: OHLCV DataFrame (high/low/close 컬럼 필요)
        p1: 단기 기간 (기본: 7)
        p2: 중기 기간 (기본: 14)
        p3: 장기 기간 (기본: 28)

    Returns:
        UO Series (0~100, 가중치 4:2:1)
        데이터가 p3 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < p3:
        return pd.Series(dtype=float)
    prev_close = df["close"].shift(1)
    tl = pd.concat([df["low"], prev_close], axis=1).min(axis=1)
    bp = df["close"] - tl
    tr = pd.concat([df["high"], prev_close], axis=1).max(axis=1) - tl
    avg1 = bp.rolling(p1).sum() / tr.rolling(p1).sum()
    avg2 = bp.rolling(p2).sum() / tr.rolling(p2).sum()
    avg3 = bp.rolling(p3).sum() / tr.rolling(p3).sum()
    return 100 * (4 * avg1 + 2 * avg2 + avg3) / 7


def calc_trix(df: pd.DataFrame, period: int = 15) -> pd.Series:
    """
    TRIX — 삼중 EMA의 ROC

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)
        period: EMA 기간 (기본: 15)

    Returns:
        TRIX Series (%, 첫 값은 NaN)
        데이터가 period 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period:
        return pd.Series(dtype=float)
    e1 = df["close"].ewm(span=period, adjust=False).mean()
    e2 = e1.ewm(span=period, adjust=False).mean()
    e3 = e2.ewm(span=period, adjust=False).mean()
    return e3.ffill().pct_change(fill_method=None) * 100


def calc_tsi(df: pd.DataFrame, long: int = 25, short: int = 13) -> pd.Series:
    """
    참강도지수 (True Strength Index)

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)
        long: 1차 EMA 기간 (기본: 25)
        short: 2차 EMA 기간 (기본: 13)

    Returns:
        TSI Series (-100~100)
        데이터가 long 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < long:
        return pd.Series(dtype=float)
    diff = df["close"].diff()
    smooth1 = diff.ewm(span=long, adjust=False).mean().ewm(span=short, adjust=False).mean()
    smooth2 = diff.abs().ewm(span=long, adjust=False).mean().ewm(span=short, adjust=False).mean()
    return (smooth1 / smooth2.replace(0, np.nan)) * 100


def calc_rvi(df: pd.DataFrame, period: int = 10) -> pd.Series:
    """
    상대활력지수 (Relative Vigor Index)

    Args:
        df: OHLCV DataFrame (open/high/low/close 컬럼 필요)
        period: 기간 (기본: 10)

    Returns:
        RVI Series (시그널 라인 없이 본선만)
        데이터가 period+3 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period + 3:
        return pd.Series(dtype=float)
    co = df["close"] - df["open"]
    hl = df["high"] - df["low"]
    num = (co + 2 * co.shift(1) + 2 * co.shift(2) + co.shift(3)) / 6
    den = (hl + 2 * hl.shift(1) + 2 * hl.shift(2) + hl.shift(3)) / 6
    return num.rolling(window=period).mean() / den.rolling(window=period).mean().replace(0, np.nan)


def calc_dpo(df: pd.DataFrame, period: int = 20) -> pd.Series:
    """
    가격추세제거 오실레이터 (Detrended Price Oscillator)

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)
        period: 기간 (기본: 20)

    Returns:
        DPO Series (close − (period//2+1) 봉 전 SMA)
        데이터가 period 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period:
        return pd.Series(dtype=float)
    shift = period // 2 + 1
    return df["close"] - df["close"].rolling(window=period).mean().shift(shift)


def calc_kvo(df: pd.DataFrame, fast: int = 34, slow: int = 55) -> pd.Series:
    """
    클링거 볼륨 오실레이터 (Klinger Volume Oscillator)

    Args:
        df: OHLCV DataFrame (high/low/close/volume 컬럼 필요)
        fast: 단기 EMA 기간 (기본: 34)
        slow: 장기 EMA 기간 (기본: 55)

    Returns:
        KVO Series (Volume Force 의 EMA(fast) − EMA(slow))
        데이터가 slow 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < slow:
        return pd.Series(dtype=float)
    hlc = df["high"] + df["low"] + df["close"]
    trend = np.where(hlc > hlc.shift(1), 1, -1)
    dm_s = df["high"] - df["low"]
    dm = dm_s.to_numpy(dtype=float)

    cm = np.empty(len(dm))
    cm[0] = dm[0]
    for i in range(1, len(dm)):
        cm[i] = cm[i - 1] + dm[i] if trend[i] == trend[i - 1] else dm[i - 1] + dm[i]
    cm_s = pd.Series(cm, index=df.index).replace(0, np.nan)

    vf = df["volume"] * (2 * dm_s / cm_s - 1).abs() * trend * 100
    return vf.ewm(span=fast, adjust=False).mean() - vf.ewm(span=slow, adjust=False).mean()


# ── 추세 (9개) ──────────────────────────────────────────────

def calc_adxr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """
    ADXR — ADX 와 period 봉 전 ADX 의 평균

    Args:
        df: OHLCV DataFrame (high/low/close 컬럼 필요)
        period: 기간 (기본: 14)

    Returns:
        ADXR Series (0~100)
        데이터가 period*2 개 미만이면 빈 Series.
    """
    adx = calc_adx(df, period)
    if adx.empty:
        return pd.Series(dtype=float)
    return (adx + adx.shift(period)) / 2


def calc_vortex_plus(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """
    Vortex Indicator + (VI+)

    Args:
        df: OHLCV DataFrame (high/low/close 컬럼 필요)
        period: 기간 (기본: 14)

    Returns:
        VI+ Series (합계 VM+ / 합계 TR)
        데이터가 period+1 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period + 1:
        return pd.Series(dtype=float)
    vm_plus = (df["high"] - df["low"].shift(1)).abs()
    tr = pd.concat([df["high"] - df["low"],
                    (df["high"] - df["close"].shift(1)).abs(),
                    (df["low"] - df["close"].shift(1)).abs()], axis=1).max(axis=1)
    return vm_plus.rolling(period).sum() / tr.rolling(period).sum()


def calc_vortex_minus(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """
    Vortex Indicator - (VI-)

    Args:
        df: OHLCV DataFrame (high/low/close 컬럼 필요)
        period: 기간 (기본: 14)

    Returns:
        VI- Series (합계 VM- / 합계 TR)
        데이터가 period+1 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period + 1:
        return pd.Series(dtype=float)
    vm_minus = (df["low"] - df["high"].shift(1)).abs()
    tr = pd.concat([df["high"] - df["low"],
                    (df["high"] - df["close"].shift(1)).abs(),
                    (df["low"] - df["close"].shift(1)).abs()], axis=1).max(axis=1)
    return vm_minus.rolling(period).sum() / tr.rolling(period).sum()


def calc_chop(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """
    Choppiness Index - 횡보/추세 판별

    Args:
        df: OHLCV DataFrame (high/low/close 컬럼 필요)
        period: 기간 (기본: 14)

    Returns:
        CHOP Series (0~100, 높을수록 횡보, 기간 고저가 같으면 NaN)
        데이터가 period 개 미만 또는 2개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period:
        return pd.Series(dtype=float)
    atr = calc_atr(df, 1)
    if atr.empty:
        return pd.Series(dtype=float)
    atr_sum = atr.rolling(period).sum()
    high_max = df["high"].rolling(period).max()
    low_min = df["low"].rolling(period).min()
    return 100 * np.log10(atr_sum / (high_max - low_min).replace(0, np.nan)) / np.log10(period)


def calc_kst(df: pd.DataFrame) -> pd.Series:
    """
    KST 오실레이터 (Know Sure Thing) - ROC 10/15/20/30 의 가중 합

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)

    Returns:
        KST Series (시그널 라인 없이 본선만)
        데이터가 30개 미만이면 빈 Series.
    """
    if df.empty or len(df) < 30:
        return pd.Series(dtype=float)
    roc1 = df["close"].ffill().pct_change(10, fill_method=None) * 100
    roc2 = df["close"].ffill().pct_change(15, fill_method=None) * 100
    roc3 = df["close"].ffill().pct_change(20, fill_method=None) * 100
    roc4 = df["close"].ffill().pct_change(30, fill_method=None) * 100
    return (roc1.rolling(10).mean() * 1 +
            roc2.rolling(10).mean() * 2 +
            roc3.rolling(10).mean() * 3 +
            roc4.rolling(15).mean() * 4)


def calc_coppock(df: pd.DataFrame) -> pd.Series:
    """
    코폭 커브 (Coppock Curve): EMA10(ROC14 + ROC11)

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)

    Returns:
        Coppock Series
        데이터가 14개 미만이면 빈 Series.
    """
    if df.empty or len(df) < 14:
        return pd.Series(dtype=float)
    roc14 = df["close"].ffill().pct_change(14, fill_method=None) * 100
    roc11 = df["close"].ffill().pct_change(11, fill_method=None) * 100
    return (roc14 + roc11).ewm(span=10, adjust=False).mean()


def calc_mass_index(df: pd.DataFrame, period: int = 25) -> pd.Series:
    """
    Mass Index - (고가−저가) EMA9 비율의 합

    Args:
        df: OHLCV DataFrame (high/low 컬럼 필요)
        period: 합산 기간 (기본: 25)

    Returns:
        Mass Index Series
        데이터가 period 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period:
        return pd.Series(dtype=float)
    hl = df["high"] - df["low"]
    ema1 = hl.ewm(span=9, adjust=False).mean()
    ema2 = ema1.ewm(span=9, adjust=False).mean()
    ratio = ema1 / ema2.replace(0, np.nan)
    return ratio.rolling(window=period).sum()


def calc_schaff(df: pd.DataFrame, period: int = 23, fast: int = 10, slow: int = 50) -> pd.Series:
    """
    Schaff Trend Cycle - MACD 에 스토캐스틱을 두 번 적용

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)
        period: 스토캐스틱 기간 (기본: 23)
        fast: MACD 단기 EMA 기간 (기본: 10)
        slow: MACD 장기 EMA 기간 (기본: 50)

    Returns:
        STC Series (0~100)
        데이터가 slow 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < slow:
        return pd.Series(dtype=float)
    close = df["close"]
    macd_line = close.ewm(span=fast, adjust=False).mean() - close.ewm(span=slow, adjust=False).mean()
    ll = macd_line.rolling(period).min()
    hh = macd_line.rolling(period).max()
    stoch1 = ((macd_line - ll) / (hh - ll).replace(0, np.nan)) * 100
    pf = stoch1.ewm(com=1, adjust=False).mean()
    ll2 = pf.rolling(period).min()
    hh2 = pf.rolling(period).max()
    stoch2 = ((pf - ll2) / (hh2 - ll2).replace(0, np.nan)) * 100
    return stoch2.ewm(com=1, adjust=False).mean()


def calc_fisher(df: pd.DataFrame, period: int = 9) -> pd.Series:
    """
    Fisher Transform (Ehlers)

    Args:
        df: OHLCV DataFrame (high/low 컬럼 필요)
        period: 기간 (기본: 9)

    Returns:
        Fisher Series (앞 period 개는 0, 정규화 값이 NaN 이면 직전 값 유지)
        데이터가 period 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period:
        return pd.Series(dtype=float)
    hl2 = (df["high"] + df["low"]) / 2
    highest = hl2.rolling(period).max()
    lowest = hl2.rolling(period).min()
    val = 2 * ((hl2 - lowest) / (highest - lowest).replace(0, np.nan)) - 1
    val = val.clip(-0.999, 0.999).to_numpy(dtype=float)

    # Ehlers: Fish = 0.5·ln((1+v)/(1−v)) + 0.5·Fish[-1]
    fisher = np.zeros(len(val))
    for i in range(period, len(val)):
        v = val[i]
        if np.isnan(v):
            fisher[i] = fisher[i - 1]
            continue
        fisher[i] = 0.5 * np.log((1 + v) / (1 - v)) + 0.5 * fisher[i - 1]
    return pd.Series(fisher, index=df.index)


# ── 거래량 (8개) ────────────────────────────────────────────

def calc_ad(df: pd.DataFrame) -> pd.Series:
    """
    축적/분배 (Accumulation/Distribution) — 단일 바

    Args:
        df: OHLCV DataFrame (high/low/close/volume 컬럼 필요)

    Returns:
        봉별 Money Flow Volume Series (고가=저가인 봉은 0)
        빈 입력이면 빈 Series.
    """
    if df.empty:
        return pd.Series(dtype=float)
    hl = (df["high"] - df["low"]).replace(0, np.nan)
    mfm = ((df["close"] - df["low"]) - (df["high"] - df["close"])) / hl
    return mfm.fillna(0) * df["volume"]


def calc_adl(df: pd.DataFrame) -> pd.Series:
    """
    축적/분배선 (A/D Line) — AD의 누적합

    Args:
        df: OHLCV DataFrame (high/low/close/volume 컬럼 필요)

    Returns:
        ADL Series
        빈 입력이면 빈 Series.
    """
    ad = calc_ad(df)
    if ad.empty:
        return pd.Series(dtype=float)
    return ad.cumsum()


def calc_force(df: pd.DataFrame, period: int = 13) -> pd.Series:
    """
    Force Index: EMA(종가 변화 × 거래량)

    Args:
        df: OHLCV DataFrame (close/volume 컬럼 필요)
        period: EMA 기간 (기본: 13)

    Returns:
        Force Index Series
        데이터가 period 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period:
        return pd.Series(dtype=float)
    fi = df["close"].diff() * df["volume"]
    return fi.ewm(span=period, adjust=False).mean()


def calc_vwma(df: pd.DataFrame, period: int = 20) -> pd.Series:
    """
    거래량 가중 이동평균 (Volume Weighted MA)

    Args:
        df: OHLCV DataFrame (close/volume 컬럼 필요)
        period: 기간 (기본: 20)

    Returns:
        VWMA Series (앞 period-1 개는 NaN)
        데이터가 period 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period:
        return pd.Series(dtype=float)
    pv = df["close"] * df["volume"]
    return pv.rolling(window=period).sum() / df["volume"].rolling(window=period).sum()


def calc_eom(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """
    이동 용이성 (Ease of Movement)

    Args:
        df: OHLCV DataFrame (high/low/volume 컬럼 필요)
        period: 평활 기간 (기본: 14)

    Returns:
        EOM Series (고가=저가인 봉은 NaN 으로 처리)
        데이터가 period 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period:
        return pd.Series(dtype=float)
    dm = ((df["high"] + df["low"]) / 2) - ((df["high"].shift(1) + df["low"].shift(1)) / 2)
    br = df["volume"] / (df["high"] - df["low"]).replace(0, np.nan)
    return (dm / br).rolling(window=period).mean()



# ── 변동성 (5개) ────────────────────────────────────────────

def calc_variance(df: pd.DataFrame, period: int = 20) -> pd.Series:
    """
    이동 분산 (Variance, 표본 분산 ddof=1)

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)
        period: 기간 (기본: 20)

    Returns:
        분산 Series (앞 period-1 개는 NaN)
        데이터가 period 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period:
        return pd.Series(dtype=float)
    return df["close"].rolling(window=period).var()


def calc_accbands_upper(df: pd.DataFrame, period: int = 20) -> pd.Series:
    """
    가속밴드 상단 (Acceleration Bands Upper)

    Args:
        df: OHLCV DataFrame (high/low 컬럼 필요)
        period: 기간 (기본: 20)

    Returns:
        상단선 Series
        데이터가 period 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period:
        return pd.Series(dtype=float)
    factor = df["high"] * (1 + 2 * ((df["high"] - df["low"]) / (df["high"] + df["low"]).replace(0, np.nan)))
    return factor.rolling(window=period).mean()


def calc_accbands_lower(df: pd.DataFrame, period: int = 20) -> pd.Series:
    """
    가속밴드 하단 (Acceleration Bands Lower)

    Args:
        df: OHLCV DataFrame (high/low 컬럼 필요)
        period: 기간 (기본: 20)

    Returns:
        하단선 Series
        데이터가 period 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period:
        return pd.Series(dtype=float)
    factor = df["low"] * (1 - 2 * ((df["high"] - df["low"]) / (df["high"] + df["low"]).replace(0, np.nan)))
    return factor.rolling(window=period).mean()


def calc_beta(df: pd.DataFrame, benchmark: pd.Series, period: int = 20) -> pd.Series:
    """
    베타 (Beta) — 벤치마크 대비 일간 수익률의 이동 베타

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)
        benchmark: 벤치마크 가격 Series (df 와 같은 인덱스로 정렬됨을 가정)
        period: 기간 (기본: 20)

    Returns:
        베타 Series (벤치마크 분산이 0 이면 NaN)
        df 또는 benchmark 가 period 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period or len(benchmark) < period:
        return pd.Series(dtype=float)
    stock_ret = df["close"].ffill().pct_change(fill_method=None)
    bench_ret = benchmark.ffill().pct_change(fill_method=None)
    covar = stock_ret.rolling(period).cov(bench_ret)
    var = bench_ret.rolling(period).var()
    return covar / var.replace(0, np.nan)


def calc_alpha(df: pd.DataFrame, benchmark: pd.Series, period: int = 20) -> pd.Series:
    """
    알파 (Alpha) — 벤치마크 대비 (기간 평균 수익률 기준)

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)
        benchmark: 벤치마크 가격 Series (df 와 같은 인덱스로 정렬됨을 가정)
        period: 기간 (기본: 20)

    Returns:
        알파 Series (평균 수익률 − 베타 × 벤치마크 평균 수익률, 소수 단위)
        df 또는 benchmark 가 period 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period or len(benchmark) < period:
        return pd.Series(dtype=float)
    beta = calc_beta(df, benchmark, period)
    stock_ret = df["close"].ffill().pct_change(fill_method=None).rolling(period).mean()
    bench_ret = benchmark.ffill().pct_change(fill_method=None).rolling(period).mean()
    return stock_ret - beta * bench_ret


# ── 기타 (8개) ──────────────────────────────────────────────

def calc_midpoint(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """
    중간점 — 기간 내 종가 (최고+최저)/2

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)
        period: 기간 (기본: 14)

    Returns:
        중간점 Series
        데이터가 period 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period:
        return pd.Series(dtype=float)
    return (df["close"].rolling(period).max() + df["close"].rolling(period).min()) / 2


def calc_midprice(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """
    중간가격 — 기간 내 (high_max + low_min)/2

    Args:
        df: OHLCV DataFrame (high/low 컬럼 필요)
        period: 기간 (기본: 14)

    Returns:
        중간가격 Series
        데이터가 period 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period:
        return pd.Series(dtype=float)
    return (df["high"].rolling(period).max() + df["low"].rolling(period).min()) / 2


def calc_logr(df: pd.DataFrame) -> pd.Series:
    """
    로그 수익률 ln(close / 직전 close)

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)

    Returns:
        로그 수익률 Series (첫 값은 NaN)
        빈 입력이면 빈 Series.
    """
    if df.empty:
        return pd.Series(dtype=float)
    return np.log(df["close"] / df["close"].shift(1))


def calc_bop(df: pd.DataFrame) -> pd.Series:
    """
    매수/매도 파워 (Balance of Power): (close − open) / (high − low)

    Args:
        df: OHLCV DataFrame (open/high/low/close 컬럼 필요)

    Returns:
        BOP Series (-1~1, 고가=저가인 봉은 NaN)
        빈 입력이면 빈 Series.
    """
    if df.empty:
        return pd.Series(dtype=float)
    return (df["close"] - df["open"]) / (df["high"] - df["low"]).replace(0, np.nan)


def calc_regression_slope(df: pd.DataFrame, period: int = 20) -> pd.Series:
    """
    회귀 기울기 (Linear Regression Slope) - 기간 내 종가의 최소제곱 기울기

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)
        period: 기간 (기본: 20)

    Returns:
        기울기 Series (봉당 가격 변화, 앞 period-1 개는 NaN)
        데이터가 period 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period:
        return pd.Series(dtype=float)
    x = np.arange(period, dtype=float)
    x_mean = x.mean()
    x_var = ((x - x_mean) ** 2).sum()
    def _slope(y: np.ndarray) -> float:
        """윈도우 값 y 의 최소제곱 기울기"""
        return np.sum((x - x_mean) * (y - y.mean())) / x_var
    return df["close"].rolling(window=period).apply(_slope, raw=True)


def calc_regression_intercept(df: pd.DataFrame, period: int = 20) -> pd.Series:
    """
    회귀 절편 (Linear Regression Intercept) - 윈도우 첫 봉(x=0) 기준

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)
        period: 기간 (기본: 20)

    Returns:
        절편 Series (앞 period-1 개는 NaN)
        데이터가 period 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period:
        return pd.Series(dtype=float)
    x = np.arange(period, dtype=float)
    x_mean = x.mean()
    x_var = ((x - x_mean) ** 2).sum()
    def _intercept(y: np.ndarray) -> float:
        """윈도우 값 y 의 최소제곱 절편 (x=0 기준)"""
        slope = np.sum((x - x_mean) * (y - y.mean())) / x_var
        return y.mean() - slope * x_mean
    return df["close"].rolling(window=period).apply(_intercept, raw=True)


def calc_pivot(df: pd.DataFrame) -> pd.Series:
    """
    피봇 포인트 (Pivot Point): (high + low + close) / 3 (같은 봉 기준)

    Args:
        df: OHLCV DataFrame (high/low/close 컬럼 필요)

    Returns:
        피봇 Series
        빈 입력이면 빈 Series.
    """
    if df.empty:
        return pd.Series(dtype=float)
    return (df["high"] + df["low"] + df["close"]) / 3


def calc_augen(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """
    오겐 가격 스파이크 (Augen Price Spike) - 로그 수익률 / 기간 표준편차

    Args:
        df: OHLCV DataFrame (close 컬럼 필요)
        period: 기간 (기본: 14)

    Returns:
        스파이크 Series (표준편차 배수, 표준편차 0 이면 NaN)
        데이터가 period 개 미만이면 빈 Series.
    """
    if df.empty or len(df) < period:
        return pd.Series(dtype=float)
    log_ret = np.log(df["close"] / df["close"].shift(1))
    return log_ret / log_ret.rolling(window=period).std().replace(0, np.nan)

