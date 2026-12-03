"""
strategy_builder/core/indicators.py 전 함수 커버리지 테스트

- 공통 계약(빈 입력/기간 부족 → 빈 float Series, 경계 길이, NaN 입력, 상수 가격)을 표 기반으로 검사
- 개별 지표는 손계산 또는 테스트 내 독립 구현과 비교
tests/test_indicators.py 의 Wilder RSI 수렴·OBV·Aroon 루프 비교는 중복하지 않는다.
"""

from typing import Callable, Optional

import numpy as np
import pandas as pd
import pytest

from strategy_builder.core import indicators as ind

COLS = ["open", "high", "low", "close", "volume"]


@pytest.fixture(autouse=True)
def _isolated_log_dir():
    """conftest 의 LOG_DIR 격리(테스트마다 tmp_path 생성)를 이 모듈에서만 생략한다.
    지표 함수는 순수 계산이라 파일 로그를 쓰지 않으며, 수백 개 파라미터 케이스의 setup 비용을 없앤다."""
    yield


def make_ohlcv(n: int = 80, seed: int = 7) -> pd.DataFrame:
    """결정적 랜덤 OHLCV (high > max(open, close), low < min(open, close), volume > 0)"""
    rng = np.random.default_rng(seed)
    close = 10000 + np.cumsum(rng.normal(0, 50, n)).round()
    open_ = close + rng.integers(-40, 40, n)
    high = np.maximum(open_, close) + rng.integers(5, 80, n)
    low = np.minimum(open_, close) - rng.integers(5, 80, n)
    volume = rng.integers(1000, 10000, n)
    return pd.DataFrame({"open": open_.astype(float), "high": high.astype(float), "low": low.astype(float),
                         "close": close.astype(float), "volume": volume.astype(float)})


def const_df(n: int = 60, price: float = 100.0, volume: float = 1000.0) -> pd.DataFrame:
    """모든 가격이 같은 (고가 = 저가 = 종가) DataFrame"""
    return pd.DataFrame({c: [price] * n for c in COLS[:4]} | {"volume": [volume] * n})


def from_close(close: list, spread: float = 1.0, volume: float = 1000.0) -> pd.DataFrame:
    close = np.asarray(close, dtype=float)
    return pd.DataFrame({"open": close, "high": close + spread, "low": close - spread, "close": close,
                         "volume": np.full(len(close), volume)})


def _bench(df: pd.DataFrame) -> pd.Series:
    """df 와 같은 길이의 결정적 벤치마크 (close 컬럼이 없으면 빈 Series)"""
    if "close" not in df:
        return pd.Series(dtype=float)
    return df["close"] * 0.5 + 100 + np.arange(len(df)) % 3


def _beta(df: pd.DataFrame, period: int = 5) -> pd.Series:
    return ind.calc_beta(df, _bench(df), period)


def _alpha(df: pd.DataFrame, period: int = 5) -> pd.Series:
    return ind.calc_alpha(df, _bench(df), period)


MACD_KW = {"fast_period": 3, "slow_period": 6, "signal_period": 3}

# (id, 함수, kwargs, 문서상 최소 길이)
SERIES_FUNCS: list[tuple[str, Callable, dict, int]] = [
    ("ma", ind.calc_ma, {"period": 5}, 5),
    ("std", ind.calc_std, {"period": 5}, 5),
    ("returns", ind.calc_returns, {"period": 5}, 5),
    ("disparity", ind.calc_disparity, {"period": 5}, 5),
    ("volatility", ind.calc_volatility, {"period": 5}, 6),
    ("ema", ind.calc_ema, {"period": 5}, 5),
    ("rsi", ind.calc_rsi, {"period": 5}, 6),
    ("macd", ind.calc_macd, MACD_KW, 6),
    ("macd_signal", ind.calc_macd_signal, MACD_KW, 6),
    ("macd_hist", ind.calc_macd_histogram, MACD_KW, 6),
    ("bb_middle", ind.calc_bb_middle, {"period": 5}, 5),
    ("bb_upper", ind.calc_bb_upper, {"period": 5}, 5),
    ("bb_lower", ind.calc_bb_lower, {"period": 5}, 5),
    ("bb_width", ind.calc_bb_width, {"period": 5}, 5),
    ("bb_percent", ind.calc_bb_percent, {"period": 5}, 5),
    ("stoch_k", ind.calc_stochastic_k, {"period": 5}, 5),
    ("stoch_d", ind.calc_stochastic_d, {"k_period": 5, "d_period": 3}, 5),
    ("atr", ind.calc_atr, {"period": 5}, 6),
    ("cci", ind.calc_cci, {"period": 5}, 5),
    ("williams_r", ind.calc_williams_r, {"period": 5}, 5),
    ("obv", ind.calc_obv, {}, 2),
    ("volume_ma", ind.calc_volume_ma, {"period": 5}, 5),
    ("vwap", ind.calc_vwap, {}, 1),
    ("mfi", ind.calc_mfi, {"period": 5}, 6),
    ("adx", ind.calc_adx, {"period": 5}, 10),
    ("roc", ind.calc_roc, {"period": 5}, 6),
    ("momentum", ind.calc_momentum, {"period": 5}, 6),
    ("stochrsi", ind.calc_stochrsi, {"rsi_period": 5, "stoch_period": 5}, 10),
    ("aroon_up", ind.calc_aroon_up, {"period": 5}, 6),
    ("aroon_down", ind.calc_aroon_down, {"period": 5}, 6),
    ("natr", ind.calc_natr, {"period": 5}, 6),
    ("keltner_upper", ind.calc_keltner_upper, {"ema_period": 5, "atr_period": 5}, 6),
    ("keltner_lower", ind.calc_keltner_lower, {"ema_period": 5, "atr_period": 5}, 6),
    ("donchian_upper", ind.calc_donchian_upper, {"period": 5}, 5),
    ("donchian_lower", ind.calc_donchian_lower, {"period": 5}, 5),
    ("supertrend", ind.calc_supertrend, {"period": 5}, 6),
    ("sar", ind.calc_sar, {}, 2),
    ("tenkan", ind.calc_ichimoku_tenkan, {"period": 5}, 5),
    ("kijun", ind.calc_ichimoku_kijun, {"period": 5}, 5),
    ("hma", ind.calc_hma, {"period": 4}, 4),
    ("dema", ind.calc_dema, {"period": 5}, 5),
    ("cmf", ind.calc_cmf, {"period": 5}, 5),
    ("tema", ind.calc_tema, {"period": 5}, 5),
    ("kama", ind.calc_kama, {"period": 5}, 5),
    ("alma", ind.calc_alma, {"period": 5}, 5),
    ("lwma", ind.calc_lwma, {"period": 5}, 5),
    ("trima", ind.calc_trima, {"period": 5}, 5),
    ("t3", ind.calc_t3, {"period": 5}, 5),
    ("zlema", ind.calc_zlema, {"period": 5}, 5),
    ("wma", ind.calc_wma, {"period": 5}, 5),
    ("rma", ind.calc_rma, {"period": 5}, 5),
    ("frama", ind.calc_frama, {"period": 6}, 6),
    ("vidya", ind.calc_vidya, {"period": 5}, 5),
    ("apo", ind.calc_apo, {"fast": 3, "slow": 6}, 6),
    ("ppo", ind.calc_ppo, {"fast": 3, "slow": 6}, 6),
    ("cmo", ind.calc_cmo, {"period": 5}, 5),
    ("ao", ind.calc_ao, {}, 34),
    ("cho", ind.calc_cho, {"fast": 3, "slow": 6}, 6),
    ("ultosc", ind.calc_ultosc, {"p1": 2, "p2": 3, "p3": 6}, 6),
    ("trix", ind.calc_trix, {"period": 5}, 5),
    ("tsi", ind.calc_tsi, {"long": 6, "short": 3}, 6),
    ("rvi", ind.calc_rvi, {"period": 5}, 8),
    ("dpo", ind.calc_dpo, {"period": 5}, 5),
    ("kvo", ind.calc_kvo, {"fast": 3, "slow": 6}, 6),
    ("adxr", ind.calc_adxr, {"period": 5}, 10),
    ("vortex_plus", ind.calc_vortex_plus, {"period": 5}, 6),
    ("vortex_minus", ind.calc_vortex_minus, {"period": 5}, 6),
    ("chop", ind.calc_chop, {"period": 5}, 5),
    ("kst", ind.calc_kst, {}, 30),
    ("coppock", ind.calc_coppock, {}, 14),
    ("mass_index", ind.calc_mass_index, {"period": 5}, 5),
    ("schaff", ind.calc_schaff, {"period": 3, "fast": 3, "slow": 6}, 6),
    ("fisher", ind.calc_fisher, {"period": 5}, 5),
    ("ad", ind.calc_ad, {}, 1),
    ("adl", ind.calc_adl, {}, 1),
    ("force", ind.calc_force, {"period": 5}, 5),
    ("vwma", ind.calc_vwma, {"period": 5}, 5),
    ("eom", ind.calc_eom, {"period": 5}, 5),
    ("variance", ind.calc_variance, {"period": 5}, 5),
    ("accbands_upper", ind.calc_accbands_upper, {"period": 5}, 5),
    ("accbands_lower", ind.calc_accbands_lower, {"period": 5}, 5),
    ("beta", _beta, {"period": 5}, 5),
    ("alpha", _alpha, {"period": 5}, 5),
    ("midpoint", ind.calc_midpoint, {"period": 5}, 5),
    ("midprice", ind.calc_midprice, {"period": 5}, 5),
    ("logr", ind.calc_logr, {}, 1),
    ("bop", ind.calc_bop, {}, 1),
    ("reg_slope", ind.calc_regression_slope, {"period": 5}, 5),
    ("reg_intercept", ind.calc_regression_intercept, {"period": 5}, 5),
    ("pivot", ind.calc_pivot, {}, 1),
    ("augen", ind.calc_augen, {"period": 5}, 5),
]
SERIES_IDS = [s[0] for s in SERIES_FUNCS]
BY_ID = {s[0]: s for s in SERIES_FUNCS}


def _assert_empty_float(out: pd.Series) -> None:
    assert isinstance(out, pd.Series)
    assert out.empty
    assert out.dtype == float


# =============================================================================
# 공통 계약 (표 기반)
# =============================================================================


@pytest.mark.parametrize("name,fn,kwargs,min_len", SERIES_FUNCS, ids=SERIES_IDS)
def test_length_contract(name, fn, kwargs, min_len):
    # 빈 입력(컬럼 있음/없음) → 빈 float Series
    _assert_empty_float(fn(pd.DataFrame(columns=COLS, dtype=float), **kwargs))
    _assert_empty_float(fn(pd.DataFrame(), **kwargs))
    # 최소 길이보다 1 짧으면 빈 Series
    if min_len > 1:
        _assert_empty_float(fn(make_ohlcv(min_len - 1), **kwargs))
    # 정확히 최소 길이면 같은 인덱스의 전체 길이 Series
    df = make_ohlcv(min_len)
    out = fn(df, **kwargs)
    assert isinstance(out, pd.Series)
    assert len(out) == min_len
    assert out.index.equals(df.index)


# pct_change 의 fill_method 기본값 폐기 경고(pandas 2.x)는 소스 쪽 문제라 여기서는 무시
@pytest.mark.filterwarnings("ignore:The default fill_method:FutureWarning")
@pytest.mark.parametrize("name,fn,kwargs,min_len", SERIES_FUNCS, ids=SERIES_IDS)
def test_data_robustness(name, fn, kwargs, min_len):
    # 랜덤 데이터: 전체 길이, 마지막 값 유한, inf 없음
    df = make_ohlcv(80)
    out = fn(df, **kwargs)
    assert len(out) == 80
    assert np.isfinite(out.iloc[-1])
    assert not np.isinf(out.dropna().to_numpy(dtype=float)).any()
    # 중간 NaN 입력: 예외 없이 같은 길이
    df.loc[30, ["close", "high", "low"]] = np.nan
    out = fn(df, **kwargs)
    assert isinstance(out, pd.Series) and len(out) == 80
    # period=1: 예외 없음
    if "period" in kwargs:
        out = fn(make_ohlcv(20), **{**kwargs, "period": 1})
        assert isinstance(out, pd.Series) and len(out) in (0, 20)


# 상수 가격 (고가 = 저가 = 종가 = 100, 거래량 1000): 마지막 값 기대치. "nan" 은 0 나눗셈 → NaN
CONST_EXPECT = {
    **{k: 100.0 for k in ["ma", "ema", "bb_middle", "bb_upper", "bb_lower", "keltner_upper", "keltner_lower",
                          "donchian_upper", "donchian_lower", "sar", "tenkan", "kijun", "hma", "dema", "tema",
                          "kama", "alma", "lwma", "trima", "t3", "zlema", "wma", "rma", "frama", "vidya", "vwap",
                          "vwma", "accbands_upper", "accbands_lower", "midpoint", "midprice", "reg_intercept",
                          "pivot", "disparity", "rsi"]},
    **{k: 0.0 for k in ["std", "returns", "volatility", "macd", "macd_signal", "macd_hist", "bb_width", "atr",
                        "roc", "momentum", "natr", "cmf", "apo", "ppo", "ao", "cho", "trix", "dpo", "kst",
                        "coppock", "fisher", "ad", "adl", "force", "variance", "logr", "reg_slope", "aroon_up",
                        "aroon_down"]},
    **{k: "nan" for k in ["bb_percent", "stoch_k", "stoch_d", "cci", "williams_r", "mfi", "adx", "stochrsi",
                          "cmo", "ultosc", "tsi", "rvi", "kvo", "adxr", "vortex_plus", "vortex_minus", "chop",
                          "mass_index", "schaff", "eom", "beta", "alpha", "bop", "augen"]},
    "obv": 1000.0,
    "volume_ma": 1000.0,
    "supertrend": 1.0,
}


def test_const_table_covers_every_series_function():
    assert set(CONST_EXPECT) == set(SERIES_IDS)


@pytest.mark.parametrize("name", SERIES_IDS)
def test_constant_prices(name):
    _, fn, kwargs, _ = BY_ID[name]
    df = const_df(60)
    if name in ("beta", "alpha"):
        # 벤치마크도 상수 → 분산 0 → NaN
        out = getattr(ind, f"calc_{name}")(df, pd.Series([50.0] * 60), 5)
    else:
        out = fn(df, **kwargs)
    last = out.iloc[-1]
    expected = CONST_EXPECT[name]
    if expected == "nan":
        assert np.isnan(last)
    else:
        assert last == pytest.approx(expected, abs=1e-9)


# (id, 하한, 상한) - 랜덤 데이터에서 NaN 제외 값이 범위 안
BOUNDED = [
    ("rsi", 0, 100), ("stoch_k", 0, 100), ("stoch_d", 0, 100), ("williams_r", -100, 0), ("mfi", 0, 100),
    ("stochrsi", 0, 100), ("aroon_up", 0, 100), ("aroon_down", 0, 100), ("cmf", -1, 1), ("cmo", -100, 100),
    ("ultosc", 0, 100), ("tsi", -100, 100), ("adx", 0, 100), ("adxr", 0, 100), ("schaff", 0, 100),
    ("bop", -1, 1), ("supertrend", -1, 1), ("vortex_plus", 0, np.inf), ("vortex_minus", 0, np.inf),
    ("atr", 0, np.inf), ("natr", 0, np.inf), ("bb_width", 0, np.inf), ("std", 0, np.inf),
    ("variance", 0, np.inf), ("volatility", 0, np.inf), ("chop", 0, np.inf), ("mass_index", 0, np.inf),
]


@pytest.mark.parametrize("name,lo,hi", BOUNDED, ids=[b[0] for b in BOUNDED])
def test_bounded_outputs(name, lo, hi):
    _, fn, kwargs, _ = BY_ID[name]
    for seed in (1, 2, 3):
        vals = fn(make_ohlcv(120, seed), **kwargs).dropna()
        assert len(vals) > 0
        assert ((vals >= lo - 1e-9) & (vals <= hi + 1e-9)).all(), seed


# =============================================================================
# 참조 구현 / 손계산
# =============================================================================


def ewm_adjust_false(x: np.ndarray, alpha: float, min_periods: int = 0) -> np.ndarray:
    """pandas ewm(adjust=False) 와 같은 재귀 (NaN 선행값은 건너뜀)"""
    out = np.full(len(x), np.nan)
    prev: Optional[float] = None
    seen = 0
    for i, v in enumerate(x):
        if np.isnan(v):
            if prev is not None:
                out[i] = prev if seen >= min_periods else np.nan
            continue
        prev = v if prev is None else (1 - alpha) * prev + alpha * v
        seen += 1
        if seen >= min_periods:
            out[i] = prev
    return out


def true_range(df: pd.DataFrame) -> np.ndarray:
    h, lo, c = (df[k].to_numpy() for k in ("high", "low", "close"))
    tr = h - lo
    tr[1:] = np.maximum.reduce([h[1:] - lo[1:], np.abs(h[1:] - c[:-1]), np.abs(lo[1:] - c[:-1])])
    return tr


class TestMovingAverages:
    def test_ma_std_variance_match_numpy(self):
        df = make_ohlcv(40)
        c = df["close"].to_numpy()
        ma, std, var = ind.calc_ma(df, 7), ind.calc_std(df, 7), ind.calc_variance(df, 7)
        for i in range(6, 40):
            w = c[i - 6: i + 1]
            assert ma.iloc[i] == pytest.approx(w.mean())
            assert std.iloc[i] == pytest.approx(w.std(ddof=1))
            assert var.iloc[i] == pytest.approx(w.var(ddof=1))
        assert ma.iloc[:6].isna().all()

    def test_ma_custom_column_and_missing_column(self):
        df = make_ohlcv(20)
        assert ind.calc_ma(df, 3, column="volume").iloc[-1] == pytest.approx(df["volume"].tail(3).mean())
        assert ind.calc_ema(df, 3, column="open").iloc[0] == df["open"].iloc[0]
        with pytest.raises(KeyError):
            ind.calc_ma(df.drop(columns="close"), 3)

    def test_std_period_one_is_all_nan_ddof1(self):
        # 표본 표준편차(ddof=1)라 표본 1개는 정의되지 않음 → 전부 NaN
        assert ind.calc_std(make_ohlcv(10), 1).isna().all()

    def test_ema_matches_recursion_and_has_no_warmup(self):
        df = make_ohlcv(30)
        ema = ind.calc_ema(df, 6)
        ref = ewm_adjust_false(df["close"].to_numpy(), 2 / 7)
        np.testing.assert_allclose(ema.to_numpy(), ref)
        assert ema.notna().all()

    def test_rma_matches_wilder_recursion(self):
        df = make_ohlcv(30)
        rma = ind.calc_rma(df, 5)
        np.testing.assert_allclose(rma.to_numpy(), ewm_adjust_false(df["close"].to_numpy(), 1 / 5, 5),
                                   equal_nan=True)
        assert rma.iloc[:4].isna().all() and rma.iloc[4:].notna().all()

    def test_lwma_hand_value(self):
        df = from_close([1, 2, 3, 4, 5])
        assert ind.calc_lwma(df, 3).iloc[-1] == pytest.approx((3 * 1 + 4 * 2 + 5 * 3) / 6)
        assert ind.calc_lwma(df, 3).iloc[:2].isna().all()

    def test_hma_is_exact_on_linear_series(self):
        df = from_close(np.arange(10, 40, dtype=float))
        hma = ind.calc_hma(df, 4)
        np.testing.assert_allclose(hma.dropna().to_numpy(), df["close"][hma.notna()].to_numpy())

    def test_dema_tema_zlema_track_linear_trend_better_than_ema(self):
        df = from_close(np.arange(100, 160, dtype=float))
        last = df["close"].iloc[-1]
        lag_ema = last - ind.calc_ema(df, 10).iloc[-1]
        for fn in (ind.calc_dema, ind.calc_tema, ind.calc_zlema):
            assert abs(last - fn(df, 10).iloc[-1]) < lag_ema

    def test_dema_tema_formulas(self):
        df = make_ohlcv(40)
        e1 = df["close"].ewm(span=5, adjust=False).mean()
        e2 = e1.ewm(span=5, adjust=False).mean()
        e3 = e2.ewm(span=5, adjust=False).mean()
        pd.testing.assert_series_equal(ind.calc_dema(df, 5), 2 * e1 - e2, check_names=False)
        pd.testing.assert_series_equal(ind.calc_tema(df, 5), 3 * e1 - 3 * e2 + e3, check_names=False)

    def test_trima_is_sma_of_sma(self):
        df = from_close([1, 2, 3, 4, 5, 6])
        # period 3 → half 2: sma2 = [nan,1.5,2.5,3.5,4.5,5.5] → sma2 again → last = 5.0
        assert ind.calc_trima(df, 3).iloc[-1] == pytest.approx(5.0)

    def test_alma_matches_gaussian_reference(self):
        df = make_ohlcv(30)
        period, sigma, offset = 6, 6.0, 0.85
        m, s = offset * (period - 1), period / sigma
        w = np.array([np.exp(-((i - m) ** 2) / (2 * s * s)) for i in range(period)])
        w /= w.sum()
        ref = float(np.dot(df["close"].to_numpy()[-period:], w))
        assert ind.calc_alma(df, period, sigma, offset).iloc[-1] == pytest.approx(ref)

    def test_t3_coefficients_sum_to_one(self):
        # 상수 입력이면 계수 합(=1) × 상수
        assert ind.calc_t3(const_df(30, 55.0), 5, 0.3).iloc[-1] == pytest.approx(55.0)

    def test_kama_matches_loop_reference(self):
        df = make_ohlcv(40)
        period = 5
        c = df["close"].to_numpy()
        fast, slow = 2 / 3, 2 / 31
        ref = np.full(len(c), np.nan)
        ref[period - 1] = c[period - 1]
        for i in range(period, len(c)):
            vol = np.abs(np.diff(c[i - period: i + 1])).sum()
            er = abs(c[i] - c[i - period]) / vol if vol else 0.0
            sc = (er * (fast - slow) + slow) ** 2
            ref[i] = ref[i - 1] + sc * (c[i] - ref[i - 1])
        np.testing.assert_allclose(ind.calc_kama(df, period).to_numpy(), ref, equal_nan=True)

    def test_kama_frama_vidya_start_at_period_minus_one(self):
        df = make_ohlcv(30)
        for fn in (ind.calc_kama, ind.calc_frama, ind.calc_vidya):
            out = fn(df, 6)
            assert out.iloc[:5].isna().all()
            assert out.iloc[5] == df["close"].iloc[5]
            assert out.iloc[6:].notna().all()

    def test_frama_stays_within_price_envelope(self):
        df = make_ohlcv(60)
        out = ind.calc_frama(df, 10).dropna()
        assert out.min() >= df["close"].min() - 1e-9
        assert out.max() <= df["close"].max() + 1e-9

    def test_vidya_flat_cmo_keeps_start_value(self):
        # 상승과 하락이 같아 CMO=0 이면 k=0 → 시작값 유지
        df = from_close([10, 11, 10, 11, 10, 11, 10, 11, 10])
        out = ind.calc_vidya(df, 4)
        assert out.iloc[3] == 11.0
        assert (out.iloc[4:] == 11.0).all()

    def test_vwma_equal_volume_equals_sma_and_weighting(self):
        df = make_ohlcv(20)
        df["volume"] = 5.0
        pd.testing.assert_series_equal(ind.calc_vwma(df, 4), ind.calc_ma(df, 4), check_names=False)
        df2 = pd.DataFrame({"close": [10.0, 20.0], "volume": [1.0, 3.0]})
        assert ind.calc_vwma(df2, 2).iloc[-1] == pytest.approx(17.5)


class TestMomentumOscillators:
    def test_rsi_period_one_hand_values(self):
        df = from_close([10, 11, 9, 9, 12])
        rsi = ind.calc_rsi(df, 1)
        assert np.isnan(rsi.iloc[0])
        assert rsi.iloc[1:].tolist() == [100.0, 0.0, 100.0, 100.0]

    def test_rsi_matches_exact_ewm_recursion(self):
        df = make_ohlcv(50)
        delta = df["close"].diff().to_numpy()
        g = ewm_adjust_false(np.where(np.isnan(delta), np.nan, np.clip(delta, 0, None)), 1 / 7, 7)
        lo = ewm_adjust_false(np.where(np.isnan(delta), np.nan, np.clip(-delta, 0, None)), 1 / 7, 7)
        ref = 100 - 100 / (1 + g / lo)
        np.testing.assert_allclose(ind.calc_rsi(df, 7).to_numpy(), ref, equal_nan=True)

    def test_rsi_all_down_is_zero_and_flat_is_100(self):
        assert ind.calc_rsi(from_close(np.arange(40, 0, -1)), 14).iloc[-1] == pytest.approx(0.0)
        rsi_flat = ind.calc_rsi(const_df(20), 5)
        assert rsi_flat.iloc[:5].isna().all()
        assert (rsi_flat.iloc[5:] == 100.0).all()

    def test_rsi_exact_boundary_single_value(self):
        rsi = ind.calc_rsi(make_ohlcv(6), 5)
        assert rsi.iloc[:5].isna().all() and np.isfinite(rsi.iloc[5])

    def test_macd_family_identities(self):
        df = make_ohlcv(60)
        macd = ind.calc_macd(df, 4, 9, 3)
        ref = (df["close"].ewm(span=4, adjust=False).mean() - df["close"].ewm(span=9, adjust=False).mean())
        pd.testing.assert_series_equal(macd, ref, check_names=False)
        sig = ind.calc_macd_signal(df, 4, 9, 3)
        pd.testing.assert_series_equal(sig, macd.ewm(span=3, adjust=False).mean(), check_names=False)
        pd.testing.assert_series_equal(ind.calc_macd_histogram(df, 4, 9, 3), macd - sig, check_names=False)
        pd.testing.assert_series_equal(ind.calc_apo(df, 4, 9), macd, check_names=False)
        ppo = ind.calc_ppo(df, 4, 9)
        slow = df["close"].ewm(span=9, adjust=False).mean()
        pd.testing.assert_series_equal(ppo, macd / slow * 100, check_names=False)

    def test_stochastic_hand_values_and_williams_identity(self):
        df = pd.DataFrame({"high": [10.0, 12.0, 11.0, 13.0], "low": [8.0, 9.0, 7.0, 10.0],
                           "close": [9.0, 11.0, 8.0, 13.0]})
        k = ind.calc_stochastic_k(df, 3)
        # 마지막 3봉: HH=13, LL=7 → (13-7)/(13-7)=100; 직전: HH=12, LL=7, close=8 → 20
        assert k.iloc[-1] == pytest.approx(100.0)
        assert k.iloc[-2] == pytest.approx(20.0)
        wr = ind.calc_williams_r(df, 3)
        np.testing.assert_allclose(wr.dropna(), (k - 100).dropna())
        d = ind.calc_stochastic_d(df, 3, 2)
        assert d.iloc[-1] == pytest.approx(60.0)

    def test_cci_matches_loop_reference(self):
        df = make_ohlcv(40)
        tp = ((df["high"] + df["low"] + df["close"]) / 3).to_numpy()
        cci = ind.calc_cci(df, 8)
        for i in range(7, 40):
            w = tp[i - 7: i + 1]
            md = np.abs(w - w.mean()).mean()
            assert cci.iloc[i] == pytest.approx((tp[i] - w.mean()) / (0.015 * md))

    def test_mfi_extremes(self):
        up = from_close(np.arange(100, 130, dtype=float))
        down = from_close(np.arange(130, 100, -1, dtype=float))
        assert ind.calc_mfi(up, 5).iloc[-1] == pytest.approx(100.0)
        assert ind.calc_mfi(down, 5).iloc[-1] == pytest.approx(0.0)

    def test_mfi_hand_value(self):
        # tp 가 +,+,-: 양 MF = 11*1+12*1, 음 MF = 11*2 → MR=23/22
        df = pd.DataFrame({"high": [10.0, 11, 12, 11], "low": [10.0, 11, 12, 11], "close": [10.0, 11, 12, 11],
                           "volume": [1.0, 1, 1, 2]})
        mr = 23 / 22
        assert ind.calc_mfi(df, 3).iloc[-1] == pytest.approx(100 - 100 / (1 + mr))

    def test_roc_momentum_returns_hand_values(self):
        df = from_close([100, 110, 121])
        assert ind.calc_returns(df, 1).iloc[-1] == pytest.approx(0.1)
        assert ind.calc_roc(df, 1).iloc[-1] == pytest.approx(10.0)
        assert ind.calc_roc(df, 2).iloc[-1] == pytest.approx(21.0)
        assert ind.calc_momentum(df, 1).tolist()[1:] == [10.0, 11.0]
        assert np.isnan(ind.calc_momentum(df, 2).iloc[1])
        # calc_returns 는 정확히 period 개면 Series(전부 NaN)
        assert ind.calc_returns(df, 3).isna().all() and len(ind.calc_returns(df, 3)) == 3

    def test_disparity_and_volatility(self):
        df = from_close([10, 10, 13])
        assert ind.calc_disparity(df, 3).iloc[-1] == pytest.approx(13 / 11 * 100)
        df2 = make_ohlcv(30)
        r = df2["close"].pct_change().to_numpy()
        vol = ind.calc_volatility(df2, 6)
        assert vol.iloc[:6].isna().all()
        assert vol.iloc[-1] == pytest.approx(np.std(r[-6:], ddof=1))

    def test_stochrsi_boundary_and_hand(self):
        df = make_ohlcv(10)
        out = ind.calc_stochrsi(df, 5, 5)
        assert out.iloc[:9].isna().all() and np.isfinite(out.iloc[9])
        rsi = ind.calc_rsi(df, 5).iloc[5:]
        assert out.iloc[9] == pytest.approx((rsi.iloc[-1] - rsi.min()) / (rsi.max() - rsi.min()) * 100)

    def test_cmo_hand_value(self):
        df = from_close([10, 11, 12, 11])
        # 3봉 합: 이익 2, 손실 1 → (2-1)/3*100
        assert ind.calc_cmo(df, 3).iloc[-1] == pytest.approx(100 / 3)

    def test_ao_matches_rolling(self):
        df = make_ohlcv(50)
        hl2 = (df["high"] + df["low"]) / 2
        assert ind.calc_ao(df).iloc[-1] == pytest.approx(hl2.tail(5).mean() - hl2.tail(34).mean())
        assert ind.calc_ao(df).iloc[:33].isna().all()

    def test_cho_is_ema_diff_of_adl(self):
        df = make_ohlcv(40)
        adl = ind.calc_adl(df)
        ref = adl.ewm(span=3, adjust=False).mean() - adl.ewm(span=10, adjust=False).mean()
        pd.testing.assert_series_equal(ind.calc_cho(df), ref, check_names=False)

    def test_ultosc_all_closes_at_high_is_100(self):
        n = 20
        close = np.arange(100, 100 + n, dtype=float)
        df = pd.DataFrame({"high": close, "low": close - 2, "close": close})
        assert ind.calc_ultosc(df, 2, 3, 6).iloc[-1] == pytest.approx(100.0)

    def test_trix_first_nan_and_zero_on_constant(self):
        out = ind.calc_trix(make_ohlcv(20), 5)
        assert np.isnan(out.iloc[0]) and out.iloc[1:].notna().all()

    def test_tsi_monotonic_up_is_100(self):
        out = ind.calc_tsi(from_close(np.arange(1, 40, dtype=float)), 6, 3)
        assert out.iloc[-1] == pytest.approx(100.0)

    def test_rvi_close_at_high_open_at_low_is_one(self):
        n = 20
        low = np.arange(n, dtype=float) + 10
        df = pd.DataFrame({"open": low, "high": low + 3, "low": low, "close": low + 3})
        assert ind.calc_rvi(df, 5).iloc[-1] == pytest.approx(1.0)

    def test_dpo_hand_value(self):
        df = from_close([1, 2, 3, 4, 5, 6, 7, 8])
        # period 4 → shift 3: close[7] - SMA4 at index 4 (=(2+3+4+5)/4=3.5)
        assert ind.calc_dpo(df, 4).iloc[-1] == pytest.approx(8 - 3.5)

    def test_kvo_matches_loop_reference(self):
        df = make_ohlcv(40)
        h, lo, c, v = (df[k].to_numpy() for k in ("high", "low", "close", "volume"))
        hlc = h + lo + c
        trend = np.array([-1] + [1 if hlc[i] > hlc[i - 1] else -1 for i in range(1, len(hlc))])
        dm = h - lo
        cm = np.empty(len(dm))
        cm[0] = dm[0]
        for i in range(1, len(dm)):
            cm[i] = cm[i - 1] + dm[i] if trend[i] == trend[i - 1] else dm[i - 1] + dm[i]
        vf = pd.Series(v * np.abs(2 * dm / cm - 1) * trend * 100)
        ref = vf.ewm(span=3, adjust=False).mean() - vf.ewm(span=6, adjust=False).mean()
        np.testing.assert_allclose(ind.calc_kvo(df, 3, 6).to_numpy(), ref.to_numpy())

    def test_schaff_all_nan_on_constant_but_bounded_on_random(self):
        out = ind.calc_schaff(make_ohlcv(120))
        assert out.dropna().between(0, 100).all()

    def test_fisher_warmup_zero_and_nan_holds_previous(self):
        df = make_ohlcv(30)
        f = ind.calc_fisher(df, 5)
        assert (f.iloc[:5] == 0).all()
        assert f.iloc[5:].ne(0).any()
        # 뒤쪽을 평평하게 만들면 정규화 값이 NaN → 직전 값 유지
        flat = df.copy()
        flat.loc[20:, ["high", "low"]] = 100.0
        f2 = ind.calc_fisher(flat, 5)
        assert (f2.iloc[24:] == f2.iloc[24]).all()


class TestTrendVolatility:
    def test_atr_period_one_equals_true_range(self):
        df = pd.DataFrame({"high": [10.0, 12.0, 11.0], "low": [9.0, 10.0, 7.0], "close": [9.5, 11.5, 8.0]})
        np.testing.assert_allclose(ind.calc_atr(df, 1).to_numpy(), [1.0, 2.5, 4.5])
        np.testing.assert_allclose(true_range(df), [1.0, 2.5, 4.5])

    def test_atr_matches_wilder_recursion_and_warmup(self):
        df = make_ohlcv(40)
        atr = ind.calc_atr(df, 7)
        np.testing.assert_allclose(atr.to_numpy(), ewm_adjust_false(true_range(df), 1 / 7, 7), equal_nan=True)
        assert atr.iloc[:6].isna().all() and atr.iloc[6:].notna().all()

    def test_natr_is_atr_over_close(self):
        df = make_ohlcv(30)
        pd.testing.assert_series_equal(ind.calc_natr(df, 5), ind.calc_atr(df, 5) / df["close"] * 100,
                                       check_names=False)

    def test_adx_strong_trend_high_and_adxr_formula(self):
        n = 60
        close = np.arange(100, 100 + 2 * n, 2, dtype=float)
        df = pd.DataFrame({"high": close + 1, "low": close - 1, "close": close})
        adx = ind.calc_adx(df, 5)
        assert adx.iloc[-1] > 90
        adxr = ind.calc_adxr(df, 5)
        pd.testing.assert_series_equal(adxr, (adx + adx.shift(5)) / 2, check_names=False)

    def test_adx_choppy_is_lower_than_trending(self):
        df = make_ohlcv(150, seed=11)
        trend = df.copy()
        trend[["open", "high", "low", "close"]] = trend[["open", "high", "low", "close"]].add(
            np.arange(150) * 100.0, axis=0)
        assert ind.calc_adx(trend, 14).iloc[-1] > ind.calc_adx(df, 14).iloc[-1]

    def test_bands_ordering(self):
        df = make_ohlcv(100)
        up, mid, lo = ind.calc_bb_upper(df, 10), ind.calc_bb_middle(df, 10), ind.calc_bb_lower(df, 10)
        m = up.notna()
        assert (up[m] >= mid[m]).all() and (mid[m] >= lo[m]).all()
        std = ind.calc_std(df, 10)
        np.testing.assert_allclose((up - mid)[m], 2 * std[m])
        np.testing.assert_allclose(ind.calc_bb_width(df, 10)[m], 4 * std[m])
        pct = ind.calc_bb_percent(df, 10)
        np.testing.assert_allclose(pct[m], ((df["close"] - lo) / (up - lo))[m])
        ku, kl = ind.calc_keltner_upper(df, 10, 5), ind.calc_keltner_lower(df, 10, 5)
        ema = ind.calc_ema(df, 10)
        k = ku.notna()
        assert (ku[k] >= kl[k]).all()
        np.testing.assert_allclose((ku - ema)[k], (ema - kl)[k])
        du, dl = ind.calc_donchian_upper(df, 10), ind.calc_donchian_lower(df, 10)
        d = du.notna()
        assert (du[d] >= df["close"][d]).all() and (df["close"][d] >= dl[d]).all()
        au, al = ind.calc_accbands_upper(df, 10), ind.calc_accbands_lower(df, 10)
        a = au.notna()
        assert (au[a] > al[a]).all()

    def test_keltner_empty_when_atr_short(self):
        # ema_period 충족, atr_period+1 미충족 → 빈 Series
        df = make_ohlcv(6)
        _assert_empty_float(ind.calc_keltner_upper(df, 3, 6))
        _assert_empty_float(ind.calc_keltner_lower(df, 3, 6))

    def test_bb_percent_hand_value(self):
        df = from_close([1, 2, 3])
        # mid=2, std=1 → upper 4, lower 0 → %B(3)=0.75
        assert ind.calc_bb_percent(df, 3).iloc[-1] == pytest.approx(0.75)

    def test_donchian_ichimoku_midprice_hand_values(self):
        df = pd.DataFrame({"high": [5.0, 9.0, 7.0], "low": [1.0, 4.0, 3.0], "close": [2.0, 8.0, 6.0]})
        assert ind.calc_donchian_upper(df, 2).iloc[-1] == 9.0
        assert ind.calc_donchian_lower(df, 2).iloc[-1] == 3.0
        assert ind.calc_ichimoku_tenkan(df, 3).iloc[-1] == 5.0
        assert ind.calc_ichimoku_kijun(df, 2).iloc[-1] == 6.0
        assert ind.calc_midprice(df, 3).iloc[-1] == 5.0
        assert ind.calc_midpoint(df, 3).iloc[-1] == 5.0

    def test_supertrend_switches_direction(self):
        close = list(np.arange(100, 130, dtype=float)) + list(np.arange(130, 60, -5, dtype=float))
        df = from_close(close, spread=0.5)
        st = ind.calc_supertrend(df, 3, 1.0)
        assert st.iloc[0] == 1.0
        assert set(st.unique()) <= {1.0, -1.0}
        assert st.iloc[-1] == -1.0
        # 다시 급등하면 상승 전환
        df2 = from_close(close + [200.0, 260.0], spread=0.5)
        assert ind.calc_supertrend(df2, 3, 1.0).iloc[-1] == 1.0

    def test_supertrend_holds_direction_inside_band(self):
        st = ind.calc_supertrend(from_close([100.0] * 10, spread=1.0), 3, 3.0)
        assert (st == 1.0).all()

    def test_sar_hand_steps_and_reversals(self):
        df = pd.DataFrame({"high": [10.0, 11.0, 12.0, 8.0, 7.0, 6.0, 15.0],
                           "low": [9.0, 10.0, 11.0, 5.0, 4.0, 3.0, 12.0]})
        sar = ind.calc_sar(df)
        assert sar.iloc[0] == 9.0
        assert sar.iloc[1] == pytest.approx(9.02)
        assert sar.iloc[2] == pytest.approx(9.02 + 0.04 * (11 - 9.02))
        # i=3: 저가 5 < SAR → 하락 전환, SAR = 직전 EP(12)
        assert sar.iloc[3] == 12.0
        # 하락 추세 중 SAR 은 고가 위, EP 갱신(저가 4, 3)
        assert sar.iloc[4] == pytest.approx(12 + 0.02 * (5 - 12))
        assert sar.iloc[4] > df["high"].iloc[4]
        s5 = sar.iloc[4] + 0.04 * (4 - sar.iloc[4])
        assert sar.iloc[5] == pytest.approx(s5)
        # i=6: 고가 15 > SAR → 상승 전환, SAR = 직전 EP(3)
        assert sar.iloc[6] == 3.0

    def test_sar_af_capped(self):
        close = np.arange(100, 200, dtype=float)
        df = pd.DataFrame({"high": close + 1, "low": close - 1})
        sar = ind.calc_sar(df, 0.05, 0.1).to_numpy()
        # 캡 이후 SAR 증가는 af_max × (EP − SAR)
        i = 50
        ep = df["high"].iloc[i - 1]
        assert sar[i] == pytest.approx(sar[i - 1] + 0.1 * (ep - sar[i - 1]))

    def test_vortex_formula(self):
        df = make_ohlcv(30)
        tr = pd.Series(true_range(df))
        tr.iloc[0] = df["high"].iloc[0] - df["low"].iloc[0]
        vmp = (df["high"] - df["low"].shift(1)).abs()
        vmm = (df["low"] - df["high"].shift(1)).abs()
        assert ind.calc_vortex_plus(df, 5).iloc[-1] == pytest.approx(vmp.tail(5).sum() / tr.tail(5).sum())
        assert ind.calc_vortex_minus(df, 5).iloc[-1] == pytest.approx(vmm.tail(5).sum() / tr.tail(5).sum())

    def test_chop_period_one_single_row_is_empty(self):
        # period 1 은 길이 조건을 통과하지만 ATR(1) 에 2봉이 필요 → 빈 Series
        _assert_empty_float(ind.calc_chop(make_ohlcv(1), 1))

    def test_chop_trending_lower_than_choppy(self):
        trend = from_close(np.arange(100, 160, dtype=float), spread=0.5)
        choppy = from_close([100, 105] * 30, spread=0.5)
        assert ind.calc_chop(trend, 14).iloc[-1] < ind.calc_chop(choppy, 14).iloc[-1]
        # 선형 상승: TR=1.5 × 14, 고저 범위 = 13 + 1 → 100·log10(21/14)/log10(14)
        assert ind.calc_chop(trend, 14).iloc[-1] == pytest.approx(100 * np.log10(21 / 14) / np.log10(14))

    def test_kst_and_coppock_formulas(self):
        df = make_ohlcv(60)
        c = df["close"]
        kst = (c.pct_change(10).mul(100).rolling(10).mean() + 2 * c.pct_change(15).mul(100).rolling(10).mean()
               + 3 * c.pct_change(20).mul(100).rolling(10).mean() + 4 * c.pct_change(30).mul(100).rolling(15).mean())
        assert ind.calc_kst(df).iloc[-1] == pytest.approx(kst.iloc[-1])
        cop = (c.pct_change(14) * 100 + c.pct_change(11) * 100).ewm(span=10, adjust=False).mean()
        assert ind.calc_coppock(df).iloc[-1] == pytest.approx(cop.iloc[-1])

    def test_mass_index_constant_range_equals_period(self):
        assert ind.calc_mass_index(from_close(np.arange(50, dtype=float) + 100), 7).iloc[-1] == pytest.approx(7.0)

    def test_regression_slope_intercept_on_line(self):
        close = 3 * np.arange(20, dtype=float) + 5
        df = from_close(close)
        slope = ind.calc_regression_slope(df, 6)
        icpt = ind.calc_regression_intercept(df, 6)
        assert slope.iloc[:5].isna().all()
        np.testing.assert_allclose(slope.dropna(), 3.0)
        for i in range(5, 20):
            assert icpt.iloc[i] == pytest.approx(3 * (i - 5) + 5)

    def test_augen_hand_value(self):
        df = make_ohlcv(30)
        lr = np.log(df["close"] / df["close"].shift(1))
        assert ind.calc_augen(df, 5).iloc[-1] == pytest.approx(lr.iloc[-1] / lr.tail(5).std())


class TestVolume:
    def test_obv_flat_and_first_value(self):
        df = pd.DataFrame({"close": [10.0, 10.0, 11.0, 9.0], "volume": [5.0, 7.0, 3.0, 2.0]})
        assert ind.calc_obv(df).tolist() == [5.0, 5.0, 8.0, 6.0]

    def test_volume_ma(self):
        df = make_ohlcv(20)
        assert ind.calc_volume_ma(df, 4).iloc[-1] == pytest.approx(df["volume"].tail(4).mean())

    def test_vwap_hand_and_zero_volume(self):
        df = pd.DataFrame({"high": [12.0, 15.0], "low": [6.0, 9.0], "close": [9.0, 12.0], "volume": [1.0, 3.0]})
        # tp = 9, 12 → (9*1 + 12*3)/4
        assert ind.calc_vwap(df).tolist() == pytest.approx([9.0, 11.25])
        df["volume"] = 0.0
        assert ind.calc_vwap(df).isna().all()

    def test_ad_adl_cmf_hand(self):
        df = pd.DataFrame({"high": [10.0, 10.0, 10.0, 5.0], "low": [0.0, 0.0, 0.0, 5.0],
                           "close": [10.0, 0.0, 5.0, 5.0], "volume": [2.0, 3.0, 4.0, 6.0]})
        # MFM = +1, -1, 0, (고가=저가)0
        assert ind.calc_ad(df).tolist() == [2.0, -3.0, 0.0, 0.0]
        assert ind.calc_adl(df).tolist() == [2.0, -1.0, -1.0, -1.0]
        assert ind.calc_cmf(df, 2).iloc[1] == pytest.approx(-1 / 5)
        assert ind.calc_cmf(df, 2).iloc[-1] == pytest.approx(0.0)

    def test_force_period_one_is_raw(self):
        df = pd.DataFrame({"close": [10.0, 12.0, 11.0], "volume": [1.0, 2.0, 3.0]})
        out = ind.calc_force(df, 1)
        assert np.isnan(out.iloc[0])
        assert out.iloc[1:].tolist() == [4.0, -3.0]

    def test_eom_hand_and_zero_range(self):
        df = pd.DataFrame({"high": [10.0, 12.0, 12.0], "low": [8.0, 10.0, 12.0], "volume": [100.0, 200.0, 50.0]})
        eom = ind.calc_eom(df, 1)
        # dm = 11-9 = 2, br = 200/2 = 100 → 0.02
        assert eom.iloc[1] == pytest.approx(0.02)
        assert np.isnan(eom.iloc[2])

    def test_accbands_hand(self):
        df = pd.DataFrame({"high": [11.0], "low": [9.0]})
        assert ind.calc_accbands_upper(df, 1).iloc[0] == pytest.approx(11 * (1 + 2 * 2 / 20))
        assert ind.calc_accbands_lower(df, 1).iloc[0] == pytest.approx(9 * (1 - 2 * 2 / 20))


class TestBenchmark:
    def _pair(self, k: float) -> tuple[pd.DataFrame, pd.Series]:
        rng = np.random.default_rng(3)
        r = rng.normal(0, 0.01, 40)
        bench = pd.Series(100 * np.cumprod(1 + r))
        stock = pd.DataFrame({"close": 50 * np.cumprod(1 + k * r)})
        return stock, bench

    @pytest.mark.parametrize("k", [1.0, 2.0, -0.5])
    def test_beta_scaled_returns_and_zero_alpha(self, k):
        stock, bench = self._pair(k)
        assert ind.calc_beta(stock, bench, 10).iloc[-1] == pytest.approx(k)
        assert ind.calc_alpha(stock, bench, 10).iloc[-1] == pytest.approx(0.0, abs=1e-12)

    def test_short_benchmark_returns_empty(self):
        stock, bench = self._pair(1.0)
        _assert_empty_float(ind.calc_beta(stock, bench.head(5), 10))
        _assert_empty_float(ind.calc_alpha(stock, bench.head(5), 10))

    def test_constant_benchmark_beta_nan(self):
        stock, _ = self._pair(1.0)
        assert ind.calc_beta(stock, pd.Series([7.0] * 40), 10).dropna().empty


class TestMisc:
    def test_logr_bop_pivot_hand(self):
        df = pd.DataFrame({"open": [10.0, 11.0], "high": [12.0, 11.0], "low": [8.0, 11.0], "close": [11.0, 11.0]})
        logr = ind.calc_logr(df)
        assert np.isnan(logr.iloc[0]) and logr.iloc[1] == pytest.approx(0.0)
        bop = ind.calc_bop(df)
        assert bop.iloc[0] == pytest.approx(0.25) and np.isnan(bop.iloc[1])
        assert ind.calc_pivot(df).tolist() == pytest.approx([31 / 3, 11.0])


# =============================================================================
# 스칼라 함수
# =============================================================================

EMPTY = pd.DataFrame(columns=COLS, dtype=float)
ONE = from_close([100.0])


@pytest.mark.parametrize(
    "fn,args,expected",
    [
        (ind.calc_consecutive_days, (EMPTY,), 0),
        (ind.calc_consecutive_days, (ONE,), 0),
        (ind.calc_daily_change, (EMPTY,), None),
        (ind.calc_daily_change, (ONE,), None),
        (ind.calc_strong_close_ratio, (EMPTY,), None),
        (ind.calc_high_since, (EMPTY, 1), None),
        (ind.calc_high_since, (ONE, 2), None),
        (ind.calc_low_since, (EMPTY, 1), None),
        (ind.calc_low_since, (ONE, 2), None),
        (ind.get_latest_close, (EMPTY,), None),
        (ind.get_prev_close, (EMPTY,), None),
        (ind.get_prev_close, (ONE,), None),
    ],
)
def test_scalar_short_input(fn, args, expected):
    assert fn(*args) == expected


class TestScalars:
    @pytest.mark.parametrize(
        "closes,direction,expected",
        [
            ([5, 4, 3, 2], "down", 3),
            ([5, 4, 3, 2], "up", 0),
            ([1, 2, 2, 3], "up", 1),  # 보합에서 끊김
            ([1, 2, 3], "sideways", 0),  # up 이 아니면 하락으로 처리
            ([3, 2, 1], "anything", 2),
            ([1, 2, 3, 4], "up", 3),  # 첫 봉(diff NaN)은 세지 않음
        ],
    )
    def test_consecutive_days(self, closes, direction, expected):
        assert ind.calc_consecutive_days(from_close(closes), direction) == expected

    def test_daily_change(self):
        assert ind.calc_daily_change(from_close([100, 105])) == pytest.approx(5.0)
        assert ind.calc_daily_change(from_close([100, 90])) == pytest.approx(-10.0)
        assert ind.calc_daily_change(pd.DataFrame({"close": [0.0, 5.0]})) is None

    def test_strong_close_ratio(self):
        df = pd.DataFrame({"high": [1.0, 20.0], "low": [0.0, 10.0], "close": [1.0, 17.5]})
        assert ind.calc_strong_close_ratio(df) == pytest.approx(0.75)
        assert ind.calc_strong_close_ratio(pd.DataFrame({"high": [5.0], "low": [5.0], "close": [5.0]})) == 0.5

    def test_high_low_since_truncate_to_int(self):
        df = pd.DataFrame({"high": [100.0, 250.9, 120.4], "low": [10.0, 55.7, 80.2]})
        assert ind.calc_high_since(df, 2) == 250
        assert ind.calc_high_since(df, 3) == 250
        assert ind.calc_high_since(df.tail(1).reset_index(drop=True), 1) == 120
        assert ind.calc_low_since(df, 2) == 55
        assert ind.calc_low_since(df, 3) == 10
        assert isinstance(ind.calc_high_since(df, 2), int)

    def test_latest_and_prev_close(self):
        df = pd.DataFrame({"close": [100.7, 200.2, 300.9]})
        assert ind.get_latest_close(df) == 300
        assert ind.get_prev_close(df) == 200
        assert isinstance(ind.get_latest_close(df), int)
        assert ind.get_latest_close(pd.DataFrame({"close": [7.0]})) == 7
