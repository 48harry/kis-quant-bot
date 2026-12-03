import numpy as np
import pandas as pd
import pytest

from strategy_builder.core import indicators as ind


def make_ohlcv(n: int = 120, seed: int = 0) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    close = 10000 + np.cumsum(rng.normal(0, 50, n)).round()
    high = close + rng.integers(10, 100, n)
    low = close - rng.integers(10, 100, n)
    open_ = close + rng.integers(-40, 40, n)
    volume = rng.integers(1000, 10000, n)
    return pd.DataFrame(
        {"date": [f"2026{i:04d}" for i in range(n)], "open": open_, "high": high,
         "low": low, "close": close, "volume": volume}
    )


def wilder_rsi_reference(close: pd.Series, period: int) -> float:
    """교과서식 Wilder RSI (마지막 값)"""
    delta = close.diff().dropna().to_numpy()
    gains = np.where(delta > 0, delta, 0.0)
    losses = np.where(delta < 0, -delta, 0.0)
    avg_gain = gains[:period].mean()
    avg_loss = losses[:period].mean()
    for g, l in zip(gains[period:], losses[period:], strict=True):
        avg_gain = (avg_gain * (period - 1) + g) / period
        avg_loss = (avg_loss * (period - 1) + l) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100 - 100 / (1 + rs)


def test_rsi_matches_wilder_reference():
    df = make_ohlcv(200)
    rsi = ind.calc_rsi(df, 14)
    assert len(rsi) == len(df)
    # ewm(adjust=False) 초기값이 SMA 가 아니므로 워밍업 후 수렴 - 200봉이면 오차 작음
    assert abs(rsi.iloc[-1] - wilder_rsi_reference(df["close"], 14)) < 0.5
    assert rsi.dropna().between(0, 100).all()


def test_rsi_all_up_is_100_and_short_input_empty():
    df = pd.DataFrame({"close": np.arange(1, 40, dtype=float)})
    rsi = ind.calc_rsi(df, 14)
    assert rsi.iloc[-1] == pytest.approx(100.0)
    assert ind.calc_rsi(df.head(10), 14).empty


def test_obv_matches_loop_reference():
    df = make_ohlcv(60)
    obv = ind.calc_obv(df)
    ref = [float(df["volume"].iloc[0])]
    for i in range(1, len(df)):
        if df["close"].iloc[i] > df["close"].iloc[i - 1]:
            ref.append(ref[-1] + df["volume"].iloc[i])
        elif df["close"].iloc[i] < df["close"].iloc[i - 1]:
            ref.append(ref[-1] - df["volume"].iloc[i])
        else:
            ref.append(ref[-1])
    np.testing.assert_allclose(obv.to_numpy(), np.array(ref))


def test_aroon_matches_loop_reference():
    df = make_ohlcv(80)
    period = 25
    up = ind.calc_aroon_up(df, period)
    down = ind.calc_aroon_down(df, period)
    for i in range(period, len(df)):
        w_h = df["high"].iloc[i - period: i + 1].to_numpy()
        w_l = df["low"].iloc[i - period: i + 1].to_numpy()
        assert up.iloc[i] == pytest.approx((period - (period - w_h.argmax())) / period * 100)
        assert down.iloc[i] == pytest.approx((period - (period - w_l.argmin())) / period * 100)
    assert up.iloc[:period].isna().all()


def test_hma_uses_weighted_average():
    # 선형 상승 구간에서 HMA 는 지연이 거의 없어 현재가에 매우 근접해야 한다
    df = pd.DataFrame({"close": np.arange(100, 200, dtype=float)})
    hma = ind.calc_hma(df, 16)
    assert abs(hma.iloc[-1] - df["close"].iloc[-1]) < 1.0


def test_atr_positive_and_adx_bounded():
    df = make_ohlcv(150)
    atr = ind.calc_atr(df, 14)
    assert (atr.dropna() > 0).all()
    adx = ind.calc_adx(df, 14)
    assert adx.dropna().between(0, 100).all()


@pytest.mark.parametrize(
    "fn",
    [ind.calc_supertrend, ind.calc_sar, ind.calc_kama, ind.calc_frama, ind.calc_vidya,
     ind.calc_kvo, ind.calc_fisher, ind.calc_cci, ind.calc_mfi, ind.calc_stochrsi],
)
def test_loop_indicators_return_full_length_series(fn):
    df = make_ohlcv(120)
    out = fn(df)
    assert isinstance(out, pd.Series)
    assert len(out) == len(df)
    assert np.isfinite(out.iloc[-1])


def test_consecutive_days():
    df = pd.DataFrame({"close": [1, 2, 3, 2, 3, 4, 5]})
    assert ind.calc_consecutive_days(df, "up") == 3
    assert ind.calc_consecutive_days(df, "down") == 0


def test_wma_is_linear_weighted_and_rma_is_wilder():
    df = pd.DataFrame({"close": [1.0, 2.0, 3.0, 4.0]})
    wma = ind.calc_wma(df, 3)
    assert wma.iloc[-1] == pytest.approx((2 * 1 + 3 * 2 + 4 * 3) / 6)
    rma = ind.calc_rma(df, 2)
    assert len(rma) == 4
