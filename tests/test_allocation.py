"""자산배분 순수 로직 (strategies/allocation.py) 테스트 - 합성 시계열, KIS 호출 없음."""

from datetime import date

import numpy as np
import pandas as pd
import pytest

from strategy_builder.strategies.allocation import (
    DAYS_PER_YEAR, ROTATION, ROTATION_MOM, ROTATION_TOP_K, SIGNAL_MODES, TREND_MODES, AllocParams, Order,
    blend_momentum, check_weights, max_share, month_end_flags, rebalance_orders, rotation_pick, rotation_weights,
    scores, signals, target_shares, target_weights,
)


def _df(cols: dict) -> pd.DataFrame:
    """열 이름 → 가격 배열로 영업일 인덱스 DataFrame."""
    n = len(next(iter(cols.values())))
    return pd.DataFrame(cols, index=pd.bdate_range("2024-01-01", periods=n))


def _noisy_uptrend(n: int = 320, vol: float = 0.03, seed: int = 0) -> pd.DataFrame:
    """두 자산 A·B: 하루 +0.3% 추세 + 큰 잡음(연 변동성 약 47%)."""
    rng = np.random.default_rng(seed)
    r = 0.003 + rng.normal(0, vol, size=(n, 2))
    px = 100 * np.cumprod(1 + r, axis=0)
    return _df({"A": px[:, 0], "B": px[:, 1]})


def test_composite_score_counts_six_signals():
    """꾸준한 상승은 6개 신호 모두 1, 252일이 차기 전에는 점수 없음(NaN)."""
    px = _df({"A": np.linspace(100, 200, 300)})
    sc = scores(px, "composite")["A"]
    assert sc.iloc[-1] == 1.0
    assert np.isnan(sc.iloc[251]) and not np.isnan(sc.iloc[252])
    assert set(signals(px, "composite")) == {"ma60", "ma120", "ma200", "mom63", "mom126", "mom252"}


def test_composite_score_partial():
    """상승 뒤 최근 급락: 짧은 신호만 꺼져 점수가 0 과 1 사이."""
    up = np.linspace(100, 200, 280)
    down = np.linspace(200, 170, 20)
    sc = scores(_df({"A": np.concatenate([up, down])}), "composite")["A"].iloc[-1]
    assert 0 < sc < 1 and sc * 6 == round(sc * 6)


def test_ma120_mode_is_single_binary_signal():
    """기준선 모드: 120일선 위 1 / 아래 0."""
    px = _df({"A": np.concatenate([np.linspace(100, 200, 200), np.linspace(200, 100, 60)])})
    assert list(signals(px, "ma120")) == ["ma120"]
    sc = scores(px, "ma120")["A"]
    assert sc.iloc[199] == 1.0 and sc.iloc[-1] == 0.0 and np.isnan(sc.iloc[118])


def test_unknown_signal_mode_rejected():
    with pytest.raises(ValueError):
        scores(_df({"A": np.ones(10)}), "rsi")


def test_vol_target_scales_down_to_target_and_no_leverage():
    """연 변동성 47% 자산 둘을 각 1/2 → 포트폴리오 변동성이 12% 가 되도록 같은 비율로 줄인다."""
    px = _noisy_uptrend()
    p = AllocParams(assets=("A", "B"), signal="ma120", cov_days=20, vol_target=12.0)
    w = target_weights(px, p)
    last = w.iloc[-1]
    assert (last >= 0).all() and last.sum() <= 1 + 1e-9 and last.max() <= 0.5 + 1e-9
    ret = px.pct_change(fill_method=None)
    cov = ret.iloc[-20:].cov().values * DAYS_PER_YEAR
    x = last[["A", "B"]].values
    assert np.sqrt(x @ cov @ x) * 100 == pytest.approx(12.0, abs=1e-6)


def test_weights_zero_before_indicators_ready():
    """점수·공분산이 준비되기 전에는 위험자산 0."""
    w = target_weights(_noisy_uptrend(), AllocParams(assets=("A", "B"), signal="composite"))
    assert (w.iloc[:252].fillna(0) == 0).all().all()
    w = target_weights(_noisy_uptrend(), AllocParams(assets=("A", "B"), signal="ma120"))
    assert (w.iloc[:119] == 0).all().all() and w.iloc[-1].sum() > 0


def test_cash_code_column_takes_the_rest():
    """현금 ETF 코드를 주면 남는 비중이 그 열로 간다(행 합 1)."""
    w = target_weights(_noisy_uptrend(), AllocParams(assets=("A", "B"), cash_code="C"))
    assert list(w.columns) == ["A", "B", "C"]
    assert np.allclose(w.sum(axis=1), 1.0)


def test_low_vol_assets_not_scaled():
    """변동성이 목표보다 낮으면 축소하지 않는다 (점수/N 그대로)."""
    rng = np.random.default_rng(1)
    r = 0.001 + rng.normal(0, 0.002, size=(320, 2))
    px = _df({"A": 100 * np.cumprod(1 + r[:, 0]), "B": 100 * np.cumprod(1 + r[:, 1])})
    w = target_weights(px, AllocParams(assets=("A", "B"), signal="ma120")).iloc[-1]
    assert w["A"] == pytest.approx(0.5) and w["B"] == pytest.approx(0.5)


def test_check_weights_rejects_bad_targets():
    with pytest.raises(ValueError):
        check_weights(pd.Series({"A": -0.1}), 4)
    with pytest.raises(ValueError):
        check_weights(pd.Series({"A": 0.3, "B": 0.3, "C": 0.3, "D": 0.3}), 4)  # 각 > 1/4
    with pytest.raises(ValueError):
        check_weights(pd.Series({"A": float("nan")}), 4)
    with pytest.raises(ValueError, match="1/4"):
        check_weights(pd.Series({"A": 0.3}), 4)  # 합은 괜찮아도 한 자산이 1/N 초과
    check_weights(pd.Series({"A": 0.25, "B": 0.25, "C": 0.0, "D": 0.1}), 4)


def test_target_shares_rounds_by_largest_shortfall():
    """예산 100만: 나스닥 176,775 목표 25% → 1주(2주는 오차가 커짐), 금 23,370 목표 25% → 10주 + 1주."""
    got = target_shares({"133690": 0.25, "132030": 0.25}, {"133690": 176775, "132030": 23370}, 1_000_000)
    assert got == {"133690": 1, "132030": 11}


def test_target_shares_respects_cash():
    """남은 현금으로 살 수 없으면 더하지 않는다, 비중 0 은 0주, 1주가 오차를 줄이면 목표를 조금 넘어도 산다."""
    assert target_shares({"A": 0.5, "B": 0.0}, {"A": 1_200, "B": 100}, 1_000) == {"A": 0, "B": 0}
    assert target_shares({"A": 0.5, "B": 0.0}, {"A": 600, "B": 100}, 1_000) == {"A": 1, "B": 0}  # 60% (오차 10 < 50)
    assert target_shares({"A": 0.25}, {"A": 600}, 1_000) == {"A": 0}  # 1주 = 60% 는 오차 35 > 25


def test_target_shares_rejects_missing_price():
    with pytest.raises(ValueError):
        target_shares({"A": 0.5}, {"A": 0}, 1_000)


def test_rounded_target_does_not_churn():
    """나스닥 1주(17.7%)가 이상적 25% 와 7.3%p 어긋나도, 반올림 목표(1주)와 같으면 주문 없음."""
    assert rebalance_orders({"133690": 1}, {"133690": 176775}, {"133690": 1}, 1_000_000, 5, ["133690"]) == []


def test_small_drift_within_band_no_orders():
    """반올림 목표와 5%p 안으로 어긋나면 주문 없음."""
    assert rebalance_orders({"A": 10}, {"A": 1000}, {"A": 12}, 100_000, 5, ["A"]) == []


def test_rebalance_sells_first_and_only_changed():
    o = rebalance_orders({"A": 10, "B": 0, "C": 3}, {"A": 1000, "B": 1000, "C": 1000}, {"A": 2, "B": 5, "C": 3},
                         10_000, 5, ["A", "B", "C"])
    assert o == [Order("A", "SELL", 8), Order("B", "BUY", 5)]


def test_rebalance_cash_etf_trades_but_does_not_trigger():
    """현금 ETF 는 폭 판단에 안 들어가지만, 재조정할 때는 함께 맞춘다."""
    prices = {"A": 1000, "CASH": 100}
    assert rebalance_orders({"A": 10, "CASH": 0}, prices, {"A": 10, "CASH": 50}, 20_000, 5, ["A"]) == []
    o = rebalance_orders({"A": 10, "CASH": 0}, prices, {"A": 5, "CASH": 50}, 20_000, 5, ["A"])
    assert o == [Order("A", "SELL", 5), Order("CASH", "BUY", 50)]


def test_rebalance_orders_always_triggers_entry_and_exit():
    """위성(always)은 0주 ↔ 보유 전환(진입·청산)이면 폭 안이어도 재조정을 일으킨다 - 크기 조절만 폭 규칙."""
    prices = {"A": 1000, "S": 3000}
    # 보유 0 → 목표 1주 (3%p < 폭 5) → 위성 매수 + 어긋난 다른 종목도 함께 (매도 먼저)
    o = rebalance_orders({"A": 10, "S": 0}, prices, {"A": 9, "S": 1}, 100_000, 5, ["A", "S"], always=["S"])
    assert o == [Order("A", "SELL", 1), Order("S", "BUY", 1)]
    # 보유 1 → 목표 0 → 매도
    o = rebalance_orders({"A": 10, "S": 1}, prices, {"A": 10, "S": 0}, 100_000, 5, ["A", "S"], always=("S",))
    assert o == [Order("S", "SELL", 1)]
    # 크기 조절(1 → 2주, 3%p)은 폭 규칙대로 - 주문 없음
    assert rebalance_orders({"A": 10, "S": 1}, prices, {"A": 10, "S": 2}, 100_000, 5, ["A", "S"], always=["S"]) == []
    # 보유 0·목표 0 은 전환이 아니다 (목표 목록에 없어도 0 으로 본다)
    assert rebalance_orders({"A": 10, "S": 0}, prices, {"A": 10}, 100_000, 5, ["A"], always=["S"]) == []


def test_rebalance_orders_always_default_unchanged():
    """always 를 주지 않으면 지금 규칙 그대로 (폭 안의 진입·청산은 주문 없음)."""
    prices = {"A": 1000, "S": 3000}
    assert rebalance_orders({"A": 10, "S": 0}, prices, {"A": 10, "S": 1}, 100_000, 5, ["A", "S"]) == []
    assert rebalance_orders({"A": 10, "S": 1}, prices, {"A": 10, "S": 0}, 100_000, 5, ["A", "S"]) == []
    o = rebalance_orders({"A": 10, "S": 1}, prices, {"A": 2, "S": 0}, 100_000, 5, ["A", "S"])
    assert o == [Order("A", "SELL", 8), Order("S", "SELL", 1)]


def _trend(n: int, **rates: float) -> pd.DataFrame:
    """자산 이름 → 일 수익률의 결정적 등비 추세 종가 (영업일 인덱스)."""
    t = np.arange(n)
    return _df({c: 100 * (1 + r) ** t for c, r in rates.items()})


def test_rotation_constants():
    assert ROTATION in SIGNAL_MODES
    assert ROTATION_TOP_K == 2
    assert ROTATION_MOM == (63, 126, 252)
    assert TREND_MODES == ("composite", "ma120")


def test_blend_momentum_mean_of_three_lookbacks():
    """blend = 63/126/252일 수익률의 평균, 252봉이 차기 전에는 NaN."""
    px = _df({"A": 1.001 ** np.arange(300)})
    b = blend_momentum(px)["A"]
    assert b.iloc[-1] == pytest.approx(np.mean([1.001 ** 63 - 1, 1.001 ** 126 - 1, 1.001 ** 252 - 1]), rel=1e-12)
    assert np.isnan(b.iloc[251]) and not np.isnan(b.iloc[252])


def test_month_end_flags_uses_next_day_for_last_bar():
    idx = pd.DatetimeIndex(["2026-10-29", "2026-10-30", "2026-11-02"])
    assert list(month_end_flags(idx)) == [False, True, False]
    assert list(month_end_flags(idx, date(2026, 11, 3))) == [False, True, False]
    idx2 = pd.DatetimeIndex(["2026-11-27", "2026-11-30"])
    assert list(month_end_flags(idx2, date(2026, 12, 1))) == [False, True]


def test_month_end_flags_year_end_holiday():
    """12/31 이 휴장이라 12/30 이 마지막 거래일 - 다음 거래일이 1월이면 월말."""
    idx = pd.DatetimeIndex(["2026-12-29", "2026-12-30"])
    assert list(month_end_flags(idx, date(2027, 1, 4))) == [False, True]


def test_rotation_pick_top2_and_tie_prefers_earlier():
    px = _trend(300, A=0.004, B=0.003, C=0.002, D=0.001)
    pick = rotation_pick(px, ["A", "B", "C", "D"])
    assert pick.picks == ("A", "B")
    assert pick.rank == {"A": 1, "B": 2, "C": 3, "D": 4}
    tie = px.copy()
    tie["C"] = tie["B"]
    pick = rotation_pick(tie, ["A", "C", "B", "D"])
    assert pick.picks == ("A", "C")


def _switching() -> pd.DataFrame:
    """앞 200봉은 A·B 가 강하고 뒤는 C·D 가 강해 선택이 바뀌는 데이터 (400봉)."""
    t = np.arange(400)
    up = lambda r: 100 * (1 + r) ** t  # noqa: E731
    flip = lambda r1, r2: 100 * np.where(t < 300, (1 + r1) ** t, (1 + r1) ** 300 * (1 + r2) ** (t - 300))  # noqa: E731
    return _df({"A": flip(0.003, -0.01), "B": flip(0.002, -0.01), "C": up(0.0005), "D": flip(0.0001, 0.01)})


def test_rotation_weights_hold_between_month_ends():
    px = _switching()
    assets = list(px.columns)
    w = rotation_weights(px, assets)
    flags = month_end_flags(px.index)
    first = int(np.argmax(flags & (np.arange(len(px)) >= 252)))
    assert (w.iloc[:first] == 0).all().all()  # 첫 결정 전
    after = w.iloc[first:]
    assert np.allclose(after.sum(axis=1), 1.0)
    # 선택이 바뀌는 행은 월말 행뿐 (그날 종가로 결정)
    changed = ~(w.diff().abs().sum(axis=1) < 1e-12)
    changed.iloc[:first + 1] = False
    assert set(w.index[changed]) <= set(px.index[flags])
    assert changed.any()
    # 월 중간 행 = 직전 월말 행 (월말 행의 값이 다음 월말 전날까지 이어진다)
    ends = np.flatnonzero(flags & (np.arange(len(px)) >= first))
    for lo, hi in zip(ends[:-1], ends[1:], strict=True):
        for i in range(lo + 1, hi):
            assert w.iloc[i].equals(w.iloc[lo])


def test_rotation_not_ready_is_zero():
    px = _trend(250, A=0.004, B=0.003, C=0.002, D=0.001)
    assert (rotation_weights(px, list(px.columns)) == 0).all().all()
    assert rotation_pick(px, list(px.columns)).picks == ()


def test_rotation_pick_previous_and_momentum():
    px = _switching()
    assets = list(px.columns)
    w = rotation_weights(px, assets)
    flags = month_end_flags(px.index)
    ends = [i for i in np.flatnonzero(flags) if i > 0]
    # 선택이 바뀐 첫 월말 (바로 전 월말과 다른 선택)
    cut = next(i for j, i in enumerate(ends) if j > 0 and w.iloc[i].gt(0).any()
               and not w.iloc[i].equals(w.iloc[ends[j - 1]]))
    pick = rotation_pick(px.iloc[:cut + 1], assets, next_day=date(2100, 1, 1))
    assert pick.decided_on == px.index[cut]
    assert pick.picks == tuple(c for c in assets if w.iloc[cut][c] > 0)
    prev_end = max(i for i in ends if i < cut)
    assert pick.previous == tuple(c for c in assets if w.iloc[prev_end][c] > 0)
    assert pick.picks != pick.previous
    assert set(pick.momentum["A"]) == {"m63", "m126", "m252", "blend"}


def test_target_weights_rotation_ignores_vol_and_fills_cash_column():
    px = _trend(300, A=0.004, B=0.003, C=0.002, D=0.001, E=0.0)
    kw = dict(assets=("A", "B", "C", "D"), signal="rotation", cash_code="E")
    a = target_weights(px, AllocParams(vol_target=1.0, **kw), next_day=date(2100, 1, 1))
    b = target_weights(px, AllocParams(vol_target=50.0, **kw), next_day=date(2100, 1, 1))
    assert a.equals(b)
    assert a["E"].iloc[-1] == 0 and a[["A", "B"]].iloc[-1].eq(0.5).all()
    assert (a["E"].iloc[:200] == 1).all()


def test_signals_and_scores_reject_rotation():
    px = _df({"A": np.ones(10)})
    with pytest.raises(ValueError, match="rotation_pick"):
        signals(px, "rotation")
    with pytest.raises(ValueError, match="rotation_pick"):
        scores(px, "rotation")


def test_check_weights_cap():
    with pytest.raises(ValueError):
        check_weights({"A": .5, "B": .5, "C": 0, "D": 0}, 4)
    cap = max_share(AllocParams(assets=("A", "B", "C", "D"), signal="rotation"))
    assert cap == 0.5
    check_weights({"A": .5, "B": .5, "C": 0, "D": 0}, 4, cap=cap)
    with pytest.raises(ValueError, match="상한"):
        check_weights({"A": .6, "B": .4, "C": 0, "D": 0}, 4, cap=0.5)
    assert max_share(AllocParams(assets=("A", "B", "C", "D"), signal="ma120")) == 0.25


def test_trend_target_weights_ignore_next_day():
    px = _noisy_uptrend()
    p = AllocParams(assets=("A", "B"), signal="ma120")
    assert target_weights(px, p).equals(target_weights(px, p, next_day=date(2026, 12, 1)))
