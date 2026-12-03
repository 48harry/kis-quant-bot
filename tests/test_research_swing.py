"""scripts/research_swing.py - 스윙 연구 (자산배분이 비운 현금으로 며칠 보유) - 합성 자료만, KIS·네트워크 없음."""

from pathlib import Path
from typing import Dict, List, Optional, Sequence

import numpy as np
import pandas as pd
import pytest

import scripts.research_allocation as ra
import scripts.research_swing as rs
import scripts.swing_rules as sr
from strategy_builder.strategies.allocation import scores


def _alloc_px(days: int = 400, seed: int = 1, cash_flat: bool = False) -> pd.DataFrame:
    """UNIVERSE 합성 종가 (영업일, 같은 날 시작)."""
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range("2012-02-22", periods=days)
    cols = {}
    for j, c in enumerate(ra.UNIVERSE):
        drift = 0.0004 * (1 + j % 3) * (1 if j % 2 == 0 else -0.5)
        r = rng.normal(drift, 0.01, days)
        if c == ra.CASH and cash_flat:
            r = np.zeros(days)
        cols[c] = 10_000 * np.cumprod(1 + r)
    return pd.DataFrame(cols, index=idx)


def _write_daily(folder: Path, code: str, dates: Sequence[str], closes: Sequence[float]) -> None:
    """일봉 CSV (open=high=low=close, 거래량 1000)."""
    pd.DataFrame({"date": list(dates), "open": closes, "high": closes, "low": closes, "close": closes,
                  "volume": [1000] * len(dates)}).to_csv(folder / f"{code}.csv", index=False)


# -- Task 2: 자료 읽기와 자산배분 다리 -------------------------------------------------------------


def test_alloc_leg_matches_research_allocation() -> None:
    """기준선 일수익은 research_allocation.simulate 와 같고, 위험 비중은 0~1, 시작일은 점수·공분산 준비 첫날."""
    px = _alloc_px()
    leg = rs.alloc_leg(px)
    ind = ra.Ind(px, px.pct_change())
    ref, _ = ra.simulate(ra.s_alloc(ind, rs.ALLOC_PARAM), ind.ret, rs.ALLOC_BAND, rs.ALLOC_COST)
    pd.testing.assert_series_equal(leg.base_ret, ref, check_names=False)
    assert ((leg.risky_w >= -1e-12) & (leg.risky_w <= 1 + 1e-12)).all()
    assert leg.risky_w.max() > 0.1  # 실제로 위험자산을 산다
    assert leg.start == scores(px[list(rs.RISKY)], "ma120").dropna().index[0] == px.index[119]


def test_alloc_leg_risky_ret_equals_base_when_cash_flat() -> None:
    """현금(153130) 수익이 0 이면 결합에 쓰는 위험 다리 수익 = 기준선 수익 (비용 포함)."""
    leg = rs.alloc_leg(_alloc_px(cash_flat=True))
    np.testing.assert_allclose(leg.risky_ret.values, leg.base_ret.values, rtol=0, atol=1e-15)


def test_load_ohlcv_cuts_after_end(tmp_path: Path) -> None:
    """end 뒤 행은 읽은 직후 버린다."""
    _write_daily(tmp_path, "091160", ["20201230", "20210104"], [100.0, 200.0])
    got = rs.load_ohlcv(tmp_path, ["091160"], rs.DEV_END)["091160"]
    assert list(got.index.strftime("%Y%m%d")) == ["20201230"]
    assert list(got.columns) == ["open", "high", "low", "close", "volume"]


def test_load_ohlcv_missing_file(tmp_path: Path) -> None:
    """파일이 없으면 안내와 함께 멈춘다."""
    with pytest.raises(SystemExit, match="fetch_daily"):
        rs.load_ohlcv(tmp_path, ["091160"], rs.DEV_END)


def test_load_alloc_px_matches_load_prices_and_cuts(tmp_path: Path) -> None:
    """end 전 구간은 research_allocation.load_prices 와 같고, end 뒤 행(이상한 값 포함)은 결과에 영향이 없다."""
    px = _alloc_px(days=30)
    dates = [f"{d:%Y%m%d}" for d in px.index]
    for c in ra.UNIVERSE:
        _write_daily(tmp_path, c, dates, px[c].tolist())
    end = f"{px.index[19]:%Y-%m-%d}"
    clean = rs.load_alloc_px(tmp_path, end)
    pd.testing.assert_frame_equal(clean, ra.load_prices(str(tmp_path), ra.UNIVERSE).loc[:end])
    for c in ra.UNIVERSE:  # end 뒤에 빈 값·터무니없는 값
        vals = px[c].tolist()
        vals[25] = float("nan")
        vals[26] = 1e12
        _write_daily(tmp_path, c, dates, vals)
    pd.testing.assert_frame_equal(rs.load_alloc_px(tmp_path, end), clean)


def test_load_alloc_px_warns_on_long_gap(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    """공통 시작 뒤 한 종목이 5일 넘게 비면 그 날들을 버리고 표준 오류로 알린다."""
    px = _alloc_px(days=30)
    dates = [f"{d:%Y%m%d}" for d in px.index]
    for c in ra.UNIVERSE:
        keep = [i for i in range(30) if c != ra.CASH or not 5 <= i <= 12]  # 153130 만 8일 빔
        _write_daily(tmp_path, c, [dates[i] for i in keep], px[c].iloc[keep].tolist())
    got = rs.load_alloc_px(tmp_path, f"{px.index[-1]:%Y-%m-%d}")
    assert len(got) == 30 - 3  # 앞 채우기 5일 뒤 남은 3일을 버림
    assert "버림" in capsys.readouterr().err


# -- Task 4: 결합 시뮬레이션 엔진 -------------------------------------------------------------------

CODES = ["069500", "091160", "091170", "091180", "114800"]
LONGS = ("069500", "091160", "091170", "091180")


def _idx(n: int) -> pd.DatetimeIndex:
    """합성 달력."""
    return pd.bdate_range("2015-01-05", periods=n)


def _series(v: object, n: int) -> pd.Series:
    """스칼라 또는 목록 → 합성 달력 Series."""
    return pd.Series([float(v)] * n if np.isscalar(v) else [float(x) for x in v], index=_idx(n))


def _leg(n: int, cap: object = 0.4, risky_ret: object = 0.0) -> rs.AllocLeg:
    """빈 현금 cap(스칼라 또는 날짜별 목록)인 합성 자산배분 다리."""
    rr = _series(risky_ret, n)
    return rs.AllocLeg(base_ret=rr.copy(), risky_ret=rr, risky_w=1 - _series(cap, n), start=_idx(n)[0])


def _close(n: int, prices: Optional[Dict[str, object]] = None) -> pd.DataFrame:
    """종목별 종가 (기본 100, prices = {코드: 스칼라 또는 목록})."""
    prices = prices or {}
    return pd.DataFrame({c: _series(prices.get(c, 100.0), n) for c in CODES})


def _sig(n: int, entries: Sequence = (), exits: Sequence = ()) -> sr.Signals:
    """신호 표: entries = [(날 번호, 코드, 세기)], exits = [(날 번호, 코드)]."""
    e = pd.DataFrame(np.nan, index=_idx(n), columns=CODES)
    x = pd.DataFrame(False, index=_idx(n), columns=CODES)
    for i, c, s in entries:
        e.iloc[i, CODES.index(c)] = s
    for i, c in exits:
        x.iloc[i, CODES.index(c)] = True
    return sr.Signals(e, x)


def _cand(slots: int = 4, regime: str = "all", up_exit: bool = False) -> sr.Candidate:
    """엔진 시험용 후보 (규칙 이름은 엔진이 쓰지 않는다)."""
    return sr.Candidate(LONGS, "rsi2_low", {}, regime, "rsi2_high", {}, up_exit, slots)


def _down_ref(n: int) -> List[float]:
    """REF 125일 100 뒤 80 - 125번째 날부터 120일선 아래 (122번째 날은 종가 = 이평이라 아래 아님)."""
    return [100.0] * 125 + [80.0] * (n - 125)


def _run(n: int, sig: sr.Signals, cap: object = 0.4, prices: Optional[Dict[str, object]] = None,
         cand: Optional[sr.Candidate] = None, stress: bool = False, delay: bool = False,
         risky_ret: object = 0.0) -> rs.Combined:
    """엔진 한 번."""
    return rs.simulate_combined(_leg(n, cap, risky_ret), _close(n, prices), sig, cand or _cand(),
                                rs.Costs(stress=stress), delay=delay)


def test_costs_side_pct() -> None:
    """편도 비용 = 수수료 0.015 + 반 스프레드 (스트레스 = 2배 + 미끄러짐 0.02)."""
    assert rs.Costs().side_pct("069500") == pytest.approx(0.025)
    assert rs.Costs().side_pct("091160") == pytest.approx(0.065)
    assert rs.Costs(stress=True).side_pct("091160") == pytest.approx(0.135)
    assert rs.Costs(stress=True).side_pct("114800") == pytest.approx(0.055)


def test_entry_size_and_cost() -> None:
    """빈 현금 0.4·자리 4 → 한 자리 0.1, 진입 날 손익 = −0.1 × 0.065%."""
    res = _run(5, _sig(5, entries=[(1, "091160", 1.0)]))
    assert len(res.trades) == 1 and res.trades[0].weight == pytest.approx(0.1)
    assert res.swing_pnl.iloc[1] == pytest.approx(-0.1 * 0.065 / 100)
    assert res.swing_pnl.iloc[2] == 0.0


def test_stress_costs_used() -> None:
    """스트레스면 진입 비용이 편도 0.135%."""
    res = _run(5, _sig(5, entries=[(1, "091160", 1.0)]), stress=True)
    assert res.swing_pnl.iloc[1] == pytest.approx(-0.1 * 0.135 / 100)


def test_min_hold_and_max_hold() -> None:
    """진입한 날의 청산 신호로는 안 팔고 다음 날 신호로 판다. 신호가 없으면 10거래일째 종가에 max_hold."""
    res = _run(6, _sig(6, entries=[(1, "091160", 1.0)], exits=[(1, "091160"), (2, "091160")]))
    assert [(t.entry, t.exit, t.reason) for t in res.trades] == [(_idx(6)[1], _idx(6)[2], "signal")]
    res = _run(15, _sig(15, entries=[(1, "091160", 1.0)]))
    assert [(t.exit, t.reason) for t in res.trades] == [(_idx(15)[11], "max_hold")]


def test_inverse_only_below_ma120() -> None:
    """REF 가 120일선 아래인 날만 인버스를 산다 (종가 = 이평인 날은 아래가 아님)."""
    n = 135
    res = _run(n, _sig(n, entries=[(122, "114800", 1.0), (127, "114800", 1.0)]), prices={"069500": _down_ref(n)})
    assert [t.entry for t in res.trades if t.code == "114800"] == [_idx(n)[127]]


def test_long_regime_and_inverse_uptrend_exit() -> None:
    """long_regime=down 이면 120일선 위인 날 롱 진입 없음. exit_on_uptrend 면 REF 가 이평 위로 오른 날 인버스를 판다."""
    n = 135
    ref = [100.0] * 125 + [80.0] * 5 + [120.0] * 5
    sig = _sig(n, entries=[(122, "091160", 1.0), (127, "091160", 1.0), (126, "114800", 1.0)])
    res = _run(n, sig, prices={"069500": ref}, cand=_cand(regime="down", up_exit=True))
    got = {(t.code, t.entry, t.exit, t.reason) for t in res.trades}
    assert ("114800", _idx(n)[126], _idx(n)[130], "signal") in got
    assert [t.entry for t in res.trades if t.code == "091160"] == [_idx(n)[127]]


def test_long_regime_up_needs_ref_above_ma() -> None:
    """long_regime=up 이면 이평이 준비되고 REF ≥ 이평인 날만 롱 진입."""
    n = 135
    sig = _sig(n, entries=[(10, "091160", 1.0), (122, "091160", 1.0), (127, "091170", 1.0)])
    res = _run(n, sig, prices={"069500": _down_ref(n)}, cand=_cand(regime="up"))
    assert [(t.code, t.entry) for t in res.trades] == [("091160", _idx(n)[122])]


def _inverse_round_trip(exit_px: float) -> rs.Combined:
    """하락장에서 114800 을 127일에 10원에 사서 128일 exit_px 로 움직인 뒤 129일에 파는 왕복."""
    n = 132
    inv = [10.0] * 128 + [exit_px] * (n - 128)
    return _run(n, _sig(n, entries=[(127, "114800", 1.0)], exits=[(129, "114800")]),
                prices={"069500": _down_ref(n), "114800": inv})


def test_inverse_tax_on_gain_only() -> None:
    """114800 이익 왕복은 이익의 15.4% 를 더 빼고, 손실 왕복은 세금 없음. Costs(tax=False) 면 세금 없음(참고 출력용)."""
    gain = _inverse_round_trip(11.0)
    w = 0.1 * 1.1 / 1.01  # 128일 비중 갱신 (R = 0.1 × 10%)
    assert gain.swing_pnl.iloc[129] == pytest.approx(-w * 0.025 / 100 - 0.154 * 0.1 * 0.1)
    n = 132
    no_tax = rs.simulate_combined(_leg(n), _close(n, {"069500": _down_ref(n), "114800": [10.0] * 128 + [11.0] * 4}),
                                  _sig(n, entries=[(127, "114800", 1.0)], exits=[(129, "114800")]), _cand(),
                                  rs.Costs(tax=False))
    assert no_tax.swing_pnl.iloc[129] == pytest.approx(-w * 0.025 / 100)
    loss = _inverse_round_trip(9.0)
    w = 0.1 * 0.9 / 0.99
    assert loss.swing_pnl.iloc[129] == pytest.approx(-w * 0.025 / 100)


def _overlap(trades: Sequence[rs.SwingTrade], a: str, b: str) -> bool:
    """두 종목을 같은 날 종가에 함께 든 적이 있는가."""
    return any(x.entry < y.exit and y.entry < x.exit for x in trades if x.code == a for y in trades if y.code == b)


def test_ref_and_inverse_never_held_together() -> None:
    """같은 날 둘 다 신호면 세기 큰 쪽(동률은 069500), 하나를 들고 있으면 다른 쪽은 진입 없음."""
    n = 140
    ref = {"069500": _down_ref(n)}
    res = _run(n, _sig(n, entries=[(127, "069500", 1.0), (127, "114800", 2.0), (129, "069500", 5.0)]), prices=ref)
    assert [(t.code, t.entry) for t in res.trades] == [("114800", _idx(n)[127])]
    res = _run(n, _sig(n, entries=[(127, "069500", 1.0), (127, "114800", 1.0), (130, "114800", 3.0)]), prices=ref)
    assert [(t.code, t.entry) for t in res.trades] == [("069500", _idx(n)[127])]
    res = _run(n, _sig(n, entries=[(127, "069500", 1.0), (132, "114800", 1.0)], exits=[(132, "069500")]), prices=ref)
    assert [(t.code, t.entry, t.exit) for t in res.trades if t.code == "069500"] == [
        ("069500", _idx(n)[127], _idx(n)[132])]
    assert [t.entry for t in res.trades if t.code == "114800"] == [_idx(n)[132]]  # 같은 날 판 뒤에는 산다
    assert not _overlap(res.trades, "069500", "114800")


def test_forced_exit_oldest_first_then_no_entry() -> None:
    """빈 현금이 보유보다 작아지면 오래된 자리부터 forced, 남은 빈 현금이 0 이면 그날 진입 없음."""
    n = 8
    cap = [0.4] * 5 + [0.1] * 3
    sig = _sig(n, entries=[(1, "091160", 1.0), (2, "091170", 1.0), (3, "069500", 1.0), (5, "091180", 9.0)])
    res = _run(n, sig, cap=cap)
    assert [(t.code, t.exit) for t in res.trades if t.reason == "forced"] == [
        ("091160", _idx(n)[5]), ("091170", _idx(n)[5])]
    assert "091180" not in {t.code for t in res.trades}
    assert [t.reason for t in res.trades if t.code == "069500"] == ["end"]


def test_forced_exit_skips_position_without_price() -> None:
    """강제 청산 날 종가가 없는 자리는 건너뛰고 다음으로 오래된 자리를 판다."""
    n = 8
    cap = [0.4] * 5 + [0.1] * 3
    sig = _sig(n, entries=[(1, "091160", 1.0), (2, "091170", 1.0), (3, "069500", 1.0)])
    px = [100.0] * 5 + [float("nan")] + [100.0] * 2
    res = _run(n, sig, cap=cap, prices={"091160": px})
    assert [(t.code, t.exit) for t in res.trades if t.reason == "forced"] == [
        ("091170", _idx(n)[5]), ("069500", _idx(n)[5])]


def test_forced_entry_limited_by_remaining_cash() -> None:
    """강제 청산 뒤 남은 빈 현금이 있으면 min(빈 현금/자리, 남은 빈 현금) 만큼만 들어간다."""
    n = 8
    cap = [0.4] * 5 + [0.15] * 3
    sig = _sig(n, entries=[(1, "091160", 1.0), (2, "091170", 1.0), (3, "069500", 1.0), (5, "091180", 9.0)])
    res = _run(n, sig, cap=cap)
    assert [t.weight for t in res.trades if t.code == "091180"] == [pytest.approx(0.15 / 4)]


def test_missing_close_holds_position_without_trading() -> None:
    """보유 종목 종가가 빈 날은 수익 0·거래 없음, 다음 날 청산 신호면 그날 그 가격에 판다."""
    n = 6
    px = [100.0, 100.0, float("nan"), 110.0, 110.0, 110.0]
    res = _run(n, _sig(n, entries=[(1, "091160", 1.0)], exits=[(2, "091160"), (3, "091160")]), prices={"091160": px})
    assert [(t.exit, t.exit_px, t.reason) for t in res.trades] == [(_idx(n)[3], 110.0, "signal")]
    assert res.swing_pnl.iloc[2] == 0.0
    w = 0.1 * 1.1 / 1.01
    assert res.swing_pnl.iloc[3] == pytest.approx(0.1 * 0.1 - w * 0.065 / 100)


def test_no_entry_on_missing_close() -> None:
    """진입하는 날 종가가 없으면 사지 않는다."""
    px = [100.0, float("nan"), 100.0, 100.0]
    res = _run(4, _sig(4, entries=[(1, "091160", 1.0)]), prices={"091160": px})
    assert res.trades == []


def test_end_uses_last_price_when_close_missing() -> None:
    """마지막 날 종가가 비면 마지막으로 본 가격으로 닫는다."""
    px = [100.0, 100.0, 105.0, float("nan")]
    res = _run(4, _sig(4, entries=[(1, "091160", 1.0)]), prices={"091160": px})
    assert [(t.exit_px, t.reason) for t in res.trades] == [(105.0, "end")]


def test_delay_shifts_signal_trades_only() -> None:
    """지연이면 신호 진입·청산이 하루 뒤, max_hold·forced 는 그날 그대로."""
    res = _run(8, _sig(8, entries=[(1, "091160", 1.0)], exits=[(4, "091160")]), delay=True)
    assert [(t.entry, t.exit, t.reason) for t in res.trades] == [(_idx(8)[2], _idx(8)[5], "signal")]
    res = _run(8, _sig(8, entries=[(1, "091160", 1.0)]), cap=[0.4] * 6 + [0.0] * 2, delay=True)
    assert [(t.exit, t.reason) for t in res.trades] == [(_idx(8)[6], "forced")]
    res = _run(15, _sig(15, entries=[(1, "091160", 1.0)]), delay=True)
    assert [(t.entry, t.exit, t.reason) for t in res.trades] == [(_idx(15)[2], _idx(15)[12], "max_hold")]


def test_slots_limit_entries() -> None:
    """자리 수를 넘는 신호는 세기 순으로 자른다 (동률은 코드 오름차순)."""
    sig = _sig(4, entries=[(1, "091170", 1.0), (1, "091160", 1.0), (1, "091180", 2.0)])
    res = _run(4, sig, cand=_cand(slots=2))
    assert sorted(t.code for t in res.trades) == ["091160", "091180"]


def test_end_closes_open_positions() -> None:
    """마지막 날 남은 자리는 end 로 비용을 내고 닫힌다."""
    res = _run(4, _sig(4, entries=[(1, "091160", 1.0)]))
    assert [(t.exit, t.reason) for t in res.trades] == [(_idx(4)[3], "end")]
    assert res.swing_pnl.iloc[3] == pytest.approx(-0.1 * 0.065 / 100)


def _comb(ret: pd.Series, trades: Sequence[rs.SwingTrade] = (), pnl: Optional[pd.Series] = None) -> rs.Combined:
    """판정 시험용 결합 결과."""
    return rs.Combined(ret, pnl if pnl is not None else ret * 0, list(trades))


def _trade(entry: pd.Timestamp) -> rs.SwingTrade:
    """판정 시험용 거래 한 건."""
    return rs.SwingTrade("091160", entry, entry, 0.1, 100.0, 100.0, "signal")


def test_cagr_mdd_unrounded() -> None:
    """연복리·최대 낙폭은 research_allocation.metrics 의 반올림 전 값 (245일/년, 시작 자산 1 도 고점)."""
    r = pd.Series(np.random.default_rng(5).normal(0.0003, 0.01, 600))
    years = len(r) / 245
    assert rs.cagr_pct(r) == pytest.approx(((1 + r).prod() ** (1 / years) - 1) * 100, rel=1e-12)
    m = ra.metrics(r)
    assert round(rs.cagr_pct(r), 2) == m["cagr"] and round(rs.mdd_pct(r), 2) == m["mdd"]
    assert rs.mdd_pct(pd.Series([-0.1, 0.05])) == pytest.approx(-10.0)  # 첫날 손실도 낙폭
    assert rs.cagr_pct(pd.Series(dtype=float)) == 0.0 and rs.mdd_pct(pd.Series(dtype=float)) == 0.0


def test_t_stat() -> None:
    """t = 평균 ÷ (표준편차(ddof=1) ÷ √N), 표준편차 0 이면 0."""
    d = pd.Series([0.01, 0.02, 0.03, 0.04])
    assert rs.t_stat(d) == pytest.approx(d.mean() / (d.std(ddof=1) / 2))
    assert rs.t_stat(pd.Series([0.1] * 5)) == 0.0 and rs.t_stat(pd.Series([0.1])) == 0.0


def _window_case(start: str, end: str, won_years: Sequence[int], n_trades: int) -> Dict[str, object]:
    """기준선 0, 결합은 won_years 해에 +0.01%/일 나머지 해 −0.01%/일, 거래 n_trades 건 (모두 창 안)."""
    idx = pd.bdate_range(start, end)
    base = pd.Series(0.0, index=idx)
    comb = pd.Series([0.0001 if d.year in won_years else -0.0001 for d in idx], index=idx)
    trades = [_trade(idx[k % len(idx)]) for k in range(n_trades)]
    c = _comb(comb, trades)
    return rs.criteria(c, base, c, c, idx[0], idx[-1])


def test_criteria_boundaries() -> None:
    """V3 정확히 연 50회 통과·49 미달, V6 6개 중 4개 통과·3개 미달, 9개 중 6개 통과, 15% 하락은 V2 미달."""
    idx = pd.bdate_range("2021-01-04", periods=245)
    base = pd.Series(0.0, index=idx)
    ok = _comb(pd.Series(0.0001, index=idx), [_trade(idx[k]) for k in range(50)])
    assert rs.criteria(ok, base, ok, ok, idx[0], idx[-1])["V3"] is True
    short = _comb(ok.ret, ok.trades[:49])
    assert rs.criteria(short, base, short, short, idx[0], idx[-1])["V3"] is False
    assert _window_case("2021-01-04", "2026-10-16", [2021, 2022, 2023, 2024], 10)["V6"] is True
    assert _window_case("2021-01-04", "2026-10-16", [2021, 2022, 2023], 10)["V6"] is False
    nine = _window_case("2012-03-02", "2020-12-30", [2012, 2013, 2014, 2015, 2016, 2017], 10)
    assert nine["V6"] is True and nine["years"] == 9 and nine["years_won"] == 6
    drop = pd.Series(0.0, index=idx)
    drop.iloc[10] = -0.15
    d = _comb(drop)
    assert rs.criteria(d, base, d, d, idx[0], idx[-1])["V2"] is False
    drop.iloc[10] = -0.1499
    assert rs.criteria(_comb(drop), base, d, d, idx[0], idx[-1])["V2"] is True


def test_criteria_v1_v4_v5() -> None:
    """V1 = 연복리 차이 > 0 이고 t ≥ 1.65, V4 = 스트레스 연복리 차이 > 0, V5 = 지연 스윙 손익 합 ≥ 0."""
    idx = pd.bdate_range("2021-01-04", periods=490)
    rng = np.random.default_rng(7)
    base = pd.Series(rng.normal(0.0002, 0.005, 490), index=idx)
    strong = _comb(base + 0.001)  # 날마다 +0.1%p - t 매우 큼
    weak = _comb(base + pd.Series(rng.normal(0.00001, 0.002, 490), index=idx))
    c = rs.criteria(strong, base, strong, _comb(strong.ret, pnl=pd.Series(0.0, index=idx)), idx[0], idx[-1])
    assert c["V1"] and c["V4"] and c["V5"] and c["t"] > 1.65 and c["cagr_comb"] > c["cagr_base"]
    assert rs.criteria(weak, base, weak, weak, idx[0], idx[-1])["t"] < 1.65
    worse = _comb(base - 0.0001, pnl=pd.Series(-0.0001, index=idx))
    c = rs.criteria(strong, base, worse, worse, idx[0], idx[-1])
    assert c["V4"] is False and c["V5"] is False and c["delayed_pnl"] == pytest.approx(-0.049)


def test_trades_counted_by_entry_in_window() -> None:
    """창 시작 전에 진입한 거래는 V3 에 세지 않는다."""
    idx = pd.bdate_range("2020-12-01", periods=300)
    base = pd.Series(0.0, index=idx)
    start = pd.Timestamp("2021-01-04")
    trades = [_trade(idx[0])] * 10 + [_trade(start)] * 5
    c = rs.criteria(_comb(base, trades), base, _comb(base), _comb(base), start, idx[-1])
    n = int(((idx >= start) & (idx <= idx[-1])).sum())
    assert c["trades"] == 5 and c["trades_per_year"] == pytest.approx(5 / (n / 245))


def test_verdict_requires_all() -> None:
    """V1~V6 가 모두 참이어야 PASS."""
    allv = {f"V{k}": True for k in range(1, 7)}
    assert rs.verdict(allv) == "PASS"
    for k in range(1, 7):
        assert rs.verdict({**allv, f"V{k}": False}) == "FAIL"


def test_combined_ret_identity() -> None:
    """결합 일수익 = 위험 다리 수익 + 스윙 손익 (모든 날)."""
    n = 20
    rng = np.random.default_rng(3)
    prices: Dict[str, object] = {c: list(100 * np.cumprod(1 + rng.normal(0, 0.01, n))) for c in CODES}
    rr = list(rng.normal(0, 0.005, n))
    sig = _sig(n, entries=[(1, "091160", 1.0), (3, "091170", 2.0), (6, "069500", 1.0)], exits=[(8, "091160")])
    res = _run(n, sig, prices=prices, risky_ret=rr)
    np.testing.assert_allclose(res.ret.values, np.array(rr) + res.swing_pnl.values, rtol=0, atol=1e-15)
    assert len(res.trades) == 3 and (res.swing_pnl != 0).sum() > 5


# -- Task 6: 개발·판정 실행과 실행 기록 -------------------------------------------------------------

DAILY_CODES = sorted(set(ra.UNIVERSE) | {"069500", "114800", "091160"})
CAND_OBJ = {"long": {"rule": "rsi2_low", "params": {"rsi_max": 15, "exit_rsi_min": 60}, "codes": ["069500", "091160"],
                     "regime": "all"},
            "inverse": {"rule": "rsi2_high", "params": {"rsi_min": 85, "exit_rsi_max": 40}, "exit_on_uptrend": True},
            "slots": 2}


def _daily_folder(folder: Path, end: str, poison_after: Optional[str] = None) -> Path:
    """2011-01-03 ~ end 합성 일봉 (poison_after 뒤 행은 1e9·빈 값이 섞인 이상한 값)."""
    folder.mkdir(parents=True, exist_ok=True)
    idx = pd.bdate_range("2011-01-03", end)
    for k, c in enumerate(DAILY_CODES):
        rng = np.random.default_rng(100 + k)
        closes = 10_000 * np.cumprod(1 + rng.normal(0.0002, 0.012, len(idx)))
        if poison_after:
            late = idx > pd.Timestamp(poison_after)
            closes = np.where(late, np.where(np.arange(len(idx)) % 2 == 0, 1e9, np.nan), closes)
        _write_daily(folder, c, [f"{d:%Y%m%d}" for d in idx], list(closes))
    return folder


def _cand_file(folder: Path, obj: Optional[Dict[str, object]] = None) -> Path:
    """후보 JSON 파일."""
    import json
    p = folder / "swing_candidate.json"
    p.write_text(json.dumps(obj or CAND_OBJ), encoding="utf-8")
    return p


@pytest.fixture
def verdict_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Path]:
    """판정 실행 환경: 합성 일봉(판정 구간 끝까지)·후보·research-log·실행 기록을 임시 폴더로."""
    daily = _daily_folder(tmp_path / "daily", rs.DATA_END)
    cand = _cand_file(tmp_path)
    log = tmp_path / "research-log.md"
    log.write_text(f"동결 SHA-256 `{rs.file_sha256(cand)}`\n", encoding="utf-8")
    monkeypatch.setattr(rs, "SECTOR_CODES", ("091160",))
    monkeypatch.setattr(rs, "CANDIDATE_PATH", cand)
    monkeypatch.setattr(rs, "RESEARCH_LOG", log)
    monkeypatch.setattr(rs, "RUNS_LOG", tmp_path / "research" / "swing-runs.jsonl")
    monkeypatch.setattr(rs, "uncommitted", lambda paths: [])
    monkeypatch.setattr(rs, "git_head", lambda: "abc123")
    return {"daily": daily, "cand": cand, "log": log, "runs": tmp_path / "research" / "swing-runs.jsonl"}


def test_dev_ignores_rows_after_dev_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                        capsys: pytest.CaptureFixture) -> None:
    """개발 실행은 2020-12-30 뒤 행이 있어도(이상한 값이라도) 출력·결과가 한 글자도 같다."""
    monkeypatch.setattr(rs, "SECTOR_CODES", ("091160",))
    cand = _cand_file(tmp_path)
    clean = _daily_folder(tmp_path / "clean", rs.DEV_END)
    dirty = _daily_folder(tmp_path / "dirty", "2022-06-30", poison_after=rs.DEV_END)
    outs = []
    for folder in (clean, dirty):
        assert rs.main(["--dev", "--daily", str(folder), "--candidate", str(cand)]) == 0
        outs.append(capsys.readouterr().out)
    assert outs[0] == outs[1] and "V1" in outs[0] and "VERDICT" not in outs[0]
    c = sr.load_candidate(cand, ("069500", "091160"), rs.MAX_SLOTS, rs.MAX_FREE_PARAMS)
    a = rs.evaluate(clean, c, rs.DEV_END, (None, rs.DEV_END))
    b = rs.evaluate(dirty, c, rs.DEV_END, (None, rs.DEV_END))
    assert a == b and a["crit"]["trades"] > 0 and a["window"][1] == "2020-12-30"


def test_dev_bad_candidate(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    """후보를 읽지 못하면 2 (SECTOR_CODES 가 비면 업종 종목은 허용 밖)."""
    assert rs.main(["--dev", "--candidate", str(_cand_file(tmp_path))]) == 2
    assert "후보" in capsys.readouterr().out


def test_verdict_refuses_unlogged_candidate(verdict_env: Dict[str, Path], capsys: pytest.CaptureFixture) -> None:
    """후보 SHA 가 research-log 에 없으면 2, 실행 기록 없음."""
    verdict_env["log"].write_text("아직 동결 안 함\n", encoding="utf-8")
    assert rs.main(["--verdict", "--daily", str(verdict_env["daily"])]) == 2
    assert "research-log" in capsys.readouterr().out and not verdict_env["runs"].exists()


def test_verdict_refuses_uncommitted(verdict_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    """판정 파일이 커밋되지 않았으면 2."""
    monkeypatch.setattr(rs, "uncommitted", lambda paths: [" M scripts/research_swing.py"])
    assert rs.main(["--verdict", "--daily", str(verdict_env["daily"])]) == 2
    assert not verdict_env["runs"].exists()


def test_verdict_refuses_other_candidate_path(verdict_env: Dict[str, Path], tmp_path: Path) -> None:
    """판정은 커밋된 CANDIDATE_PATH 로만 돈다."""
    other = tmp_path / "other"
    other.mkdir()
    assert rs.main(["--verdict", "--daily", str(verdict_env["daily"]), "--candidate", str(_cand_file(other))]) == 2


def test_verdict_runs_once(verdict_env: Dict[str, Path], capsys: pytest.CaptureFixture) -> None:
    """첫 판정은 start·result 두 줄과 결과 파일, 두 번째는 --rerun 없이 2, --rerun 사유가 있으면 다시 돈다."""
    args = ["--verdict", "--daily", str(verdict_env["daily"])]
    assert rs.main(args + ["--rerun", "버그"]) == 2  # 앞선 판정이 없으면 다시 돌리기가 아님
    assert rs.main(args) == 0
    out = capsys.readouterr().out
    assert out.strip().splitlines()[-1] in ("VERDICT: PASS", "VERDICT: FAIL")
    runs = rs.read_runs(verdict_env["runs"])
    assert [r["event"] for r in runs] == ["start", "result"]
    keys = {"head", "candidate_sha", "script_sha", "rules_sha", "python", "numpy", "pandas", "rerun", "event", "verdict",
            "result_file", "result_sha256"}
    assert keys <= set(runs[1]) and runs[1]["head"] == "abc123"
    result = verdict_env["runs"].parent / runs[1]["result_file"]
    assert result.exists() and rs.file_sha256(result) == runs[1]["result_sha256"]
    assert "notes" in result.read_text(encoding="utf-8")
    assert rs.main(args) == 2
    assert rs.main(args + ["--rerun", "결과를 바꾸는 버그 수정"]) == 0
    assert rs.read_runs(verdict_env["runs"])[-2]["rerun"] == "결과를 바꾸는 버그 수정"


def test_verdict_result_file_not_overwritten(verdict_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    """같은 초에 다시 돌려도 앞 결과 파일을 덮어쓰지 않는다 (-2 를 붙임)."""
    from datetime import datetime as real_dt

    class _Fixed:
        """고정 시각."""

        @staticmethod
        def now() -> real_dt:
            """늘 같은 시각."""
            return real_dt(2026, 11, 20, 9, 0, 0)

    monkeypatch.setattr(rs, "datetime", _Fixed)
    args = ["--verdict", "--daily", str(verdict_env["daily"])]
    assert rs.main(args) == 0 and rs.main(args + ["--rerun", "버그 수정"]) == 0
    files = [r["result_file"] for r in rs.read_runs(verdict_env["runs"]) if r["event"] == "result"]
    assert files == ["swing-verdict-20261120T090000.json", "swing-verdict-20261120T090000-2.json"]


def test_verdict_prints_only_locked_window(verdict_env: Dict[str, Path], capsys: pytest.CaptureFixture) -> None:
    """판정 출력에 나오는 날짜는 모두 판정 구간 시작 이후."""
    import re
    assert rs.main(["--verdict", "--daily", str(verdict_env["daily"])]) == 0
    dates = re.findall(r"\d{4}-\d{2}-\d{2}", capsys.readouterr().out)
    assert dates and all(d >= rs.LOCKED_START for d in dates)
