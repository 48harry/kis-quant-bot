"""연구 스크립트의 자산배분(alloc) 가족 - 운영 순수 로직(strategies/allocation.py)과 같은 비중을 내는지."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

import scripts.research_allocation as ra
from tests.test_scripts_cli import _write_daily


def _ind(tmp_path: Path, years: int = 5) -> "ra.Ind":
    """합성 일봉 → 지표 묶음."""
    _write_daily(tmp_path, years=years)
    px = ra.load_prices(str(tmp_path))
    return ra.Ind(px, px.pct_change())


def test_alloc_ma120_equals_research_baseline(tmp_path):
    """같은 일봉으로 운영 로직 ma120 모드 = 연구 기준선 s_trend_gold_vt 120:20:12 (위험자산 열)."""
    ind = _ind(tmp_path)
    a = ra.s_alloc(ind, "ma120:20:12")
    b = ra.s_trend_gold_vt(ind, "120:20:12")
    cols = ra.EQUITIES + [ra.GOLD]
    assert list(a.columns) == list(ind.px.columns)
    assert np.allclose(a[cols].values, b[cols].values, atol=1e-12)
    assert np.allclose(a.sum(axis=1), 1.0)  # 남는 비중은 연구 현금(153130)


def test_alloc_family_registered_with_composite():
    fam = next(f for f in ra.FAMILIES if f.fn is ra.s_alloc)
    assert "composite:20:12" in fam.params and "ma120:20:12" in fam.params


def test_simulate_shares_trades_once_when_nothing_changes():
    """가격·목표가 그대로면 첫날 한 번만 산다 (반올림 목표 기준 폭이라 매일 같은 주문을 내지 않음)."""
    idx = pd.bdate_range("2020-01-01", periods=30)
    px = pd.DataFrame({"A": 176_775.0, "B": 23_370.0, ra.CASH: 100.0}, index=idx)
    target = pd.DataFrame({"A": 0.25, "B": 0.25, ra.CASH: 0.5}, index=idx)
    r, turnover, trade_days = ra.simulate_shares(target, px, 1_000_000, 5.0, 0.05, ["A", "B"])
    assert trade_days == 1
    assert r.iloc[0] == 0.0 and r.iloc[1] < 0  # 첫날은 결정만(하루 지연), 다음 날 매수 비용
    assert (r.iloc[2:] == 0).all()
    assert turnover > 0


def test_simulate_shares_follows_price_moves():
    """보유 주식 가치가 가격을 따라 움직인다 (현금은 0% 수익)."""
    idx = pd.bdate_range("2020-01-01", periods=4)
    px = pd.DataFrame({"A": [1000.0, 1000.0, 1100.0, 1100.0], ra.CASH: 100.0}, index=idx)
    target = pd.DataFrame({"A": 0.5, ra.CASH: 0.5}, index=idx)
    r, _, _ = ra.simulate_shares(target, px, 100_000, 5.0, 0.0, ["A"])
    assert r.iloc[2] == pytest.approx(0.05)  # 절반을 A 로 → A +10% 면 자산 +5%


def test_main_budget_prints_share_table(tmp_path, monkeypatch, capsys):
    _write_daily(tmp_path, years=5)
    monkeypatch.setattr(ra, "FAMILIES", [ra.Family("보유", ra.s_hold, ["069500"], True),
                                         ra.Family("자산배분", ra.s_alloc, ["ma120:20:12"])])
    ra.main(["--daily", str(tmp_path), "--budget", "1000000"])
    out = capsys.readouterr().out
    assert "정수 주식" in out and "ma120:20:12" in out


def test_alloc_rotation_equals_operational_weights(tmp_path):
    """같은 일봉으로 연구 s_alloc rotation = 운영 rotation_weights (위험자산 열), 행 합 1 (나머지 CASH)."""
    from strategy_builder.strategies.allocation import rotation_weights

    ind = _ind(tmp_path, years=5)
    cols = ra.EQUITIES + [ra.GOLD]
    a = ra.s_alloc(ind, "rotation:20:12")
    assert np.allclose(a[cols].values, rotation_weights(ind.px[cols], cols).values, atol=0)
    assert np.allclose(a.sum(axis=1), 1.0)
    assert a[cols].to_numpy().max() > 0  # 합성 일봉에서 실제로 고른 날이 있다


def test_alloc_rotation_ignores_cov_and_sigma(tmp_path):
    """rotation 은 공분산 일수·σ 를 쓰지 않는다 - 'rotation:60:8' 과 'rotation:20:12' 의 비중이 같다 (뒤 두 값은 자리만 채움)."""
    ind = _ind(tmp_path, years=5)
    pd.testing.assert_frame_equal(ra.s_alloc(ind, "rotation:60:8"), ra.s_alloc(ind, "rotation:20:12"))


def test_rotation_family_registered_separately():
    """rotation 가족은 따로 등록하고 기존 운영 자산배분 가족의 목록은 그대로다."""
    fams = [f for f in ra.FAMILIES if f.fn is ra.s_alloc]
    assert [f.params for f in fams] == [["composite:20:12", "composite:60:12", "ma120:20:12"], ["rotation:20:12"]]
