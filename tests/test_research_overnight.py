"""오버나잇 사전 등록 평가 (scripts/research_overnight.py) - 합성 일봉·분봉, KIS 호출 없음."""

from __future__ import annotations

from pathlib import Path
from typing import Dict, List

import pandas as pd
import pytest

import scripts.research_overnight as ro


def _years(values: Dict[int, float], nights: int = 130) -> pd.Series:
    """해마다 같은 밤 수익을 nights 밤씩 이어 붙인 순수익 (평일 날짜)."""
    parts = [pd.Series(v, index=pd.bdate_range(f"{y}-01-02", periods=nights)) for y, v in values.items()]
    return pd.concat(parts)


def _write_daily(folder: Path, code: str, rows: List[tuple]) -> None:
    """research_allocation 과 같은 형식의 일봉 CSV (date,open,high,low,close,volume)."""
    folder.mkdir(parents=True, exist_ok=True)
    lines = ["date,open,high,low,close,volume"] + [f"{d},{o},{max(o, c)},{min(o, c)},{c},1000" for d, o, c in rows]
    (folder / f"{code}.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_bars(folder: Path, code: str, day: str, bars: Dict[str, tuple]) -> None:
    """1분봉 CSV (t,open,high,low,close,volume,acml_tr_pbmn) - bars = {HHMMSS: (open, close)}."""
    folder.mkdir(parents=True, exist_ok=True)
    lines = ["t,open,high,low,close,volume,acml_tr_pbmn"]
    lines += [f"{t},{o},{max(o, c)},{min(o, c)},{c},10,1000" for t, (o, c) in sorted(bars.items())]
    (folder / f"{code}-{day}.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_night_returns_uses_previous_close():
    ohlc = pd.DataFrame({"open": [100.0, 103.0, 99.0], "close": [102.0, 100.0, 101.0]},
                        index=pd.to_datetime(["2026-01-02", "2026-01-05", "2026-01-06"]))
    r = ro.night_returns(ohlc)
    assert list(r.index) == list(pd.to_datetime(["2026-01-05", "2026-01-06"]))
    assert r.tolist() == pytest.approx([103 / 102 - 1, 99 / 100 - 1])


def test_net_returns_taxes_only_gains():
    r = pd.Series([0.01, -0.01])
    assert ro.net_returns(r, 0.05, True).tolist() == pytest.approx([0.01 - 0.0008 - 0.00154, -0.01 - 0.0008])
    assert ro.net_returns(r, 0.02, False).tolist() == pytest.approx([0.01 - 0.0005, -0.01 - 0.0005])


def test_yearly_sums_drop_short_years():
    net = pd.concat([pd.Series(0.001, index=pd.bdate_range("2024-01-02", periods=130)),
                     pd.Series(0.002, index=pd.bdate_range("2025-01-02", periods=100))])
    ys = ro.yearly_sums(net)
    assert list(ys.index) == [2024]
    assert ys.iloc[0] == pytest.approx(0.13)


def test_passes_needs_both_periods_and_60pct_of_years():
    # 3/5 해가 플러스, 두 기간 평균 모두 양수 → 통과
    assert ro.passes(_years({2014: 0.001, 2015: -0.0005, 2016: 0.001, 2017: 0.001, 2018: -0.0005}), "2016-01-01")
    # 평균은 양수지만 플러스 해가 2/5 → 탈락
    assert not ro.passes(_years({2014: 0.003, 2015: -0.0005, 2016: -0.0005, 2017: 0.003, 2018: -0.0005}),
                         "2016-01-01")
    # 플러스 해 3/5·전체 평균 양수지만 최근 기간 평균이 음수 → 탈락
    assert not ro.passes(_years({2014: 0.003, 2015: 0.003, 2016: 0.0001, 2017: -0.001, 2018: -0.001}),
                         "2016-01-01")
    assert not ro.passes(pd.Series(0.001, index=pd.bdate_range("2024-01-02", periods=50)), "2016-01-01")


def test_select_compares_on_common_period():
    idx_a = pd.bdate_range("2012-01-02", "2021-12-31")
    a = pd.Series([0.002 if d.year < 2020 else 0.0001 for d in idx_a], index=idx_a)
    b = pd.Series(0.0005, index=pd.bdate_range("2020-01-01", "2021-12-31"))
    assert ro.select({"A": a, "B": b}, ["A", "B"]) == "B"
    assert ro.select({"A": a, "B": b}, ["A"]) == "A"
    assert ro.select({"A": a, "B": b}, []) is None


def test_cagr_and_max_drawdown():
    assert ro.cagr(pd.Series([0.01] * 252)) == pytest.approx(1.01 ** 252 - 1)
    assert ro.max_drawdown(pd.Series([0.10, -0.50, 0.20])) == pytest.approx(50.0)
    assert ro.max_drawdown(pd.Series([0.01, 0.02])) == 0.0


def test_cagr_and_max_drawdown_empty_series():
    empty = pd.Series([], dtype=float)
    assert ro.cagr(empty) == 0.0 and ro.max_drawdown(empty) == 0.0


def test_halt_count_resets_peak_after_halt():
    assert ro.halt_count(pd.Series([-0.10, -0.06, 0.30, -0.16]), 15.0) == 2
    assert ro.halt_count(pd.Series([-0.10, 0.05, -0.09]), 15.0) == 0


def test_ma_filtered_keeps_nights_after_close_above_average():
    idx = pd.bdate_range("2026-01-02", periods=6)
    ohlc = pd.DataFrame({"open": [10.0] * 6, "close": [10.0, 10.0, 12.0, 8.0, 8.0, 13.0]}, index=idx)
    net = pd.Series(0.01, index=idx[1:])
    out = ro.ma_filtered(net, ohlc, days=2)
    # 전날 종가 > 전날까지 2일 평균: 1/6 12 > 11 → 1/7 밤만, 1/9 의 전날(8 = 8) 은 아님
    assert out.tolist() == pytest.approx([0.0, 0.0, 0.01, 0.0, 0.0])


def test_load_ohlc_drops_bad_rows(tmp_path):
    _write_daily(tmp_path, "069500", [(20260102, 100.0, 101.0), (20260105, 0.0, 102.0), (20260106, 103.0, 104.0)])
    df = ro.load_ohlc(tmp_path, "069500")
    assert list(df.columns) == ["open", "close"]
    assert list(df.index) == list(pd.to_datetime(["2026-01-02", "2026-01-06"]))


def test_minute_timing_pairs_1515_and_next_0905(tmp_path):
    _write_bars(tmp_path, "069500", "20251010", {"090000": (100, 100), "090500": (101, 101),
                                                  "151500": (102, 102), "153000": (103, 103)})
    _write_bars(tmp_path, "069500", "20251013", {"090000": (104, 104), "090500": (105, 105),
                                                  "151500": (106, 106), "153000": (107, 107)})
    _write_bars(tmp_path, "229200", "20251010", {"090000": (1, 1)})  # 다른 종목은 안 봄
    t = ro.minute_timing(tmp_path, "069500")
    assert t["nights"] == 1
    assert t["close_open_mean"] == pytest.approx(104 / 103 - 1)
    assert t["bot_window_mean"] == pytest.approx(105 / 102 - 1)
    assert t["close_open_cum"] == pytest.approx(104 / 103 - 1)
    assert t["bot_window_cum"] == pytest.approx(105 / 102 - 1)


def test_minute_timing_skips_missing_bars(tmp_path):
    _write_bars(tmp_path, "069500", "20251010", {"090000": (100, 100), "153000": (103, 103)})  # 15:15 없음
    _write_bars(tmp_path, "069500", "20251013", {"090000": (104, 104), "090500": (105, 105),
                                                  "151500": (106, 106), "153000": (107, 107)})
    t = ro.minute_timing(tmp_path, "069500")
    assert t["nights"] == 0
    assert t["close_open_mean"] == 0.0


def test_main_prints_table_and_selection(tmp_path, capsys):
    days = pd.bdate_range("2012-01-02", "2026-10-16")
    rows = []
    px = 100.0
    for d in days:  # 밤마다 +0.3%, 장중 0 → 비과세 069500 만 비용 뒤에도 매년 플러스
        o = px * 1.003
        rows.append((d.strftime("%Y%m%d"), round(o, 4), round(o, 4)))
        px = o
    for code in ro.CANDIDATES:
        _write_daily(tmp_path / "daily", code, rows)
    assert ro.main(["--daily-dir", str(tmp_path / "daily"), "--bars-dir", str(tmp_path / "bars")]) == 0
    out = capsys.readouterr().out
    assert "selected: 069500" in out
    for code in ro.CANDIDATES:
        assert code in out
    assert "분봉 시각 차이" in out


def test_main_reports_none_when_nothing_passes(tmp_path, capsys):
    days = pd.bdate_range("2012-01-02", "2026-10-16")
    rows = [(d.strftime("%Y%m%d"), 100.0, 100.0) for d in days]  # 밤 수익 0 → 비용 뒤 음수
    _write_daily(tmp_path / "daily", "069500", rows)  # 나머지 후보는 파일 없음 → 건너뜀
    assert ro.main(["--daily-dir", str(tmp_path / "daily"), "--bars-dir", str(tmp_path / "none")]) == 0
    out = capsys.readouterr().out
    assert "selected: none" in out
    assert "파일 없음" in out
