"""초단타 마지막 시험 스크립트(scripts/research_intraday.py) 테스트 - 합성 1분봉·합성 틱만 쓴다(실제 자료 없음)."""

import json
import math
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd
import pytest

import scripts.research_intraday as ri
from scripts import scalp_backtest as sb


@pytest.fixture(autouse=True)
def _runs_log(tmp_path, monkeypatch):
    """실행 기록을 임시 폴더로 (실제 logs/research 에 쓰지 않게)."""
    monkeypatch.setattr(ri, "RUNS_LOG", tmp_path / "runs" / "scalp-final-test-runs.jsonl")


# -- 합성 자료 도우미 -----------------------------------------------------------


def _label(minute: int) -> str:
    """격자 분 번호 → HHMMSS 라벨 (0 = 090000)."""
    return f"{9 + minute // 60:02d}{minute % 60:02d}00"


def _bars(prices: Dict[int, Tuple[float, float, float, float]], extra: Sequence[Tuple[str, float]] = ()) -> pd.DataFrame:
    """분 번호 → (O, H, L, C) 로 1분봉 표를 만든다. extra 는 (라벨, 가격) 봉(15:30 단일가 등)."""
    rows = [{"t": _label(m), "open": o, "high": h, "low": low, "close": c, "volume": 1, "acml_tr_pbmn": 1}
            for m, (o, h, low, c) in sorted(prices.items())]
    rows += [{"t": t, "open": p, "high": p, "low": p, "close": p, "volume": 1, "acml_tr_pbmn": 1} for t, p in extra]
    return pd.DataFrame(rows)


def _flat_day(price: float = 10_000.0, start: int = 0, end: int = 380, close: Optional[float] = None,
              overrides: Optional[Dict[int, Tuple[float, float, float, float]]] = None) -> pd.DataFrame:
    """평평한 하루 (start~end-1 분 봉, 15:30 단일가 close)."""
    prices = {m: (price, price, price, price) for m in range(start, end)}
    prices.update(overrides or {})
    return _bars(prices, extra=[("153000", close if close is not None else price)])


def _write(folder: Path, code: str, day: str, df: pd.DataFrame) -> None:
    """합성 분봉을 <코드>-<날짜>.csv 로 쓴다."""
    folder.mkdir(parents=True, exist_ok=True)
    df.to_csv(folder / f"{code}-{day}.csv", index=False)


# -- 상수 (사전 등록 고정) ------------------------------------------------------


def test_constants_match_spec():
    assert ri.CODES == ("069500", "091160", "229200", "305720", "449450", "487240", "494670")
    assert (ri.E_START, ri.E_END) == ("20260831", "20260929")
    assert ri.SPREAD_TABLE == {
        "069500": (0.016, 0.012), "091160": (0.043, 0.042), "229200": (0.041, 0.041), "305720": (0.076, 0.074),
        "449450": (0.134, 0.091), "487240": (0.063, 0.057), "494670": (0.148, 0.102)}
    assert ri.FEE_ROUND_TRIP_PCT == 0.03 and ri.STRESS_SLIP_PCT == 0.02
    assert (ri.OPEN_FIRST_MIN, ri.OPEN_FIRST_MULT) == (5, 2.0)
    assert (ri.SPREAD_FROM, ri.SPREAD_TO) == ("2026-09-28", "2026-11-13")
    assert (ri.NO_TRADE_FROM, ri.NO_TRADE_TO, ri.NORMAL_DAY_BARS) == ("152000", "152959", 381)
    assert ri.MAX_RERUNS == 2 and ri.RUNS_LOG.name == "scalp-final-test-runs.jsonl"
    assert (ri.GRID_N, ri.OPEN_SEG_END, ri.EOD_MIN) == (380, 30, 375)
    assert (ri.VALID_FIRST_MAX, ri.VALID_LATE_BAR, ri.VALID_MIN_BARS, ri.VALID_MAX_JUMP) == ("090200", "151500", 190, 0.10)
    assert ri.GAP_SKIP_AFTER_OPEN == "093000"
    assert (ri.MIN_SIGNAL_DAYS, ri.P_ADJ_MAX, ri.MIN_EFFECT_PCT, ri.BASELINE_T) == (30, 0.05, 0.05, 1.65)
    assert (ri.BOOT_B, ri.BOOT_CHUNK, ri.BOOT_SEED, ri.BOOT_MIN_N) == (10_000, 500, 20261114, 10)
    assert ri.SPEC_PATH.name == "2026-11-14-scalp-final-test-design.md" and ri.SPEC_PATH.exists()


def test_fifty_configs_by_family():
    ids = [c.id for c in ri.CONFIGS]
    assert len(ids) == len(set(ids)) == 50
    fam = pd.Series([c.family for c in ri.CONFIGS]).value_counts().to_dict()
    assert fam == {"ORB": 8, "GAP": 12, "MORN": 24, "DROP": 6}
    assert {"ORB15-H30", "ORB30-HEOD", "GAPUP-0.5-H15", "GAPDN-1.0-H60", "MORNUP-1000-0.5-H60",
            "MORNDN-1100-1.0-HEOD", "DROP-0.5-H15"} <= set(ids)
    assert not [c for c in ri.CONFIGS if c.family == "GAP" and c.hold is None]  # GAP × EOD 없음
    assert {c.hold for c in ri.CONFIGS if c.family == "ORB"} == {15, 30, 60, None}
    assert {c.t0 for c in ri.CONFIGS if c.family == "MORN"} == {60, 120}


# -- 격자·유효성 ---------------------------------------------------------------


def test_minute_index():
    assert ri.minute_index("090000") == 0 and ri.minute_index("091500") == 15 and ri.minute_index("151900") == 379
    assert ri.minute_index("151500") == ri.EOD_MIN


def test_minute_grid_fills_before_first_and_gaps():
    df = _bars({1: (100, 102, 99, 101), 3: (103, 104, 103, 104)}, extra=[("153000", 105), ("085900", 90)])
    g = ri.minute_grid(df)
    assert g.shape == (380, 4)
    assert g[0].tolist() == [100, 100, 100, 100]  # 첫 봉 앞 = 첫 봉 시가
    assert g[1].tolist() == [100, 102, 99, 101]
    assert g[2].tolist() == [101, 101, 101, 101]  # 빈 분 = 직전 종가
    assert g[3].tolist() == [103, 104, 103, 104]
    assert g[379].tolist() == [104, 104, 104, 104]
    assert ri.minute_grid(_bars({}, extra=[("153000", 1.0)])) is None


def test_day_invalid_reasons():
    ok = _flat_day()
    assert ri.day_invalid(ok) is None
    assert ri.day_invalid(_flat_day(start=3)) == "늦은 첫 봉"  # 09:03 첫 봉
    assert ri.day_invalid(_flat_day(start=2)) is None  # 09:02 까지는 유효
    early = _bars({m: (1.0, 1.0, 1.0, 1.0) for m in range(0, 370)})  # 15:09 까지, 15:30 봉 없음
    assert ri.day_invalid(early) == "일찍 끝남"
    sparse = _bars({m: (1.0, 1.0, 1.0, 1.0) for m in range(0, 380, 3)}, extra=[("153000", 1.0)])  # 127개
    assert ri.day_invalid(sparse) == "봉 부족"
    zero = _flat_day(overrides={50: (0.0, 1.0, 1.0, 1.0)})
    assert ri.day_invalid(zero) == "가격 0 이하"
    jump = _flat_day(price=100.0, overrides={50: (100.0, 111.0, 100.0, 111.0)})  # +11%
    assert ri.day_invalid(jump) == "1분 변화 10% 초과"
    assert ri.day_check(jump) == ("1분 변화 10% 초과", "095000")  # 처음 넘은 봉의 라벨
    assert ri.day_check(ok) == (None, None)
    assert ri.day_invalid(_bars({})) == "봉 없음"
    auction_zero = _flat_day(close=0.0)  # 15:30 단일가 봉의 0 은 09:00~15:19 밖이라 보지 않는다
    assert ri.day_invalid(auction_zero) is None


def test_bar_close_matches_scalp_backtest(tmp_path):
    df = _flat_day(close=123.0)
    df.loc[len(df)] = {"t": "153500", "open": 999, "high": 999, "low": 999, "close": 999, "volume": 1, "acml_tr_pbmn": 1}
    _write(tmp_path, "069500", "20260102", df)
    assert ri.bar_close(df) == sb._bars_close(tmp_path / "069500-20260102.csv") == 123.0


# -- 신호 -----------------------------------------------------------------------


def _grid_from(prices: Dict[int, Tuple[float, float, float, float]], base: float = 100.0) -> np.ndarray:
    """평평한 base 하루에 몇 분만 바꾼 격자."""
    p = {m: (base, base, base, base) for m in range(380)}
    p.update(prices)
    return ri.minute_grid(_bars(p))


def test_orb_signal_strictly_above_range_and_window():
    g = _grid_from({5: (100, 101, 100, 100), 20: (100, 101, 100, 101)})  # 범위 고가 101, 20분 종가 101(같음)
    assert ri.orb_signal(g, 15) is None
    g = _grid_from({5: (100, 101, 100, 100), 20: (100, 102, 100, 101.5), 25: (100, 103, 100, 102)})
    assert ri.orb_signal(g, 15) == 21  # 첫 신호 봉 20 → 다음 분
    assert ri.orb_signal(g, 30) is None  # 30분 범위엔 20·25분 고가가 들어가 범위 고가 103
    late = _grid_from({5: (100, 101, 100, 100), 150: (100, 102, 100, 102)})  # 11:30 봉 - 창 밖
    assert ri.orb_signal(late, 15) is None
    edge = _grid_from({5: (100, 101, 100, 100), 149: (100, 102, 100, 102)})  # 11:29 봉 - 창 안
    assert ri.orb_signal(edge, 15) == 150


def test_gap_signal_inclusive_boundaries():
    g = _grid_from({0: (100.5, 100.5, 100.5, 100.5)})
    assert ri.gap_signal(g, 100.0, +1, 0.5) == 1  # +0.5% 정확히 - 포함
    assert ri.gap_signal(g, 100.0, +1, 1.0) is None
    assert ri.gap_signal(g, 100.0, -1, 0.5) is None
    d = _grid_from({0: (99.5, 99.5, 99.5, 99.5)})
    assert ri.gap_signal(d, 100.0, -1, 0.5) == 1
    assert ri.gap_signal(d, None, -1, 0.5) is None
    assert ri.gap_signal(_grid_from({0: (100.49, 100.49, 100.49, 100.49)}), 100.0, +1, 0.5) is None


def test_morn_signal_uses_previous_minute_close():
    low = {m: (90.0, 90.0, 90.0, 90.0) for m in range(60, 120)}
    g = _grid_from({0: (100, 100, 100, 100), 59: (100, 100, 100, 100.6), **low})
    assert ri.morn_signal(g, 60, +1, 0.5) == 60  # 09:59 종가 100.6 / 시가 100 = +0.6%
    assert ri.morn_signal(g, 60, -1, 0.5) is None
    assert ri.morn_signal(g, 120, +1, 0.5) is None  # 10:59 종가 90 → -10%
    assert ri.morn_signal(g, 120, -1, 1.0) == 120
    edge = _grid_from({59: (100, 100, 100, 99.5)})
    assert ri.morn_signal(edge, 60, -1, 0.5) == 60  # -0.5% 정확히 - 포함


def test_drop_signal_first_in_window():
    g = _grid_from({9: (100, 100, 99, 99.4)})  # 09:09 - 창(09:10~) 밖이고 10분 전이 없음
    assert ri.drop_signal(g, 0.5) is None
    g = _grid_from({40: (100, 100, 99.5, 99.5), 41: (99.4, 99.4, 99.4, 99.4), 80: (100, 100, 98, 98.9)})
    assert ri.drop_signal(g, 0.5) == 41  # 40분: 99.5/100 = -0.5% 포함 → 다음 분
    assert ri.drop_signal(g, 1.0) == 81
    late = _grid_from({301: (100, 100, 98, 98)})  # 14:01 - 창 밖
    assert ri.drop_signal(late, 0.5) is None


def test_exit_minutes_and_delay():
    orb = next(c for c in ri.CONFIGS if c.id == "ORB15-H30")
    eod = next(c for c in ri.CONFIGS if c.id == "ORB15-HEOD")
    assert ri.exit_minute(orb, 21) == 51 and ri.exit_minute(eod, 21) == ri.EOD_MIN
    assert ri.delayed(orb, 21) == (22, 52) and ri.delayed(eod, 21) == (22, ri.EOD_MIN)


# -- 비용 -----------------------------------------------------------------------


def test_spread_segment_and_tick_floor():
    assert ri.spread_pct("494670", 0, 50_000) == pytest.approx(0.148 * 2)  # 09:00~09:04 = 개장 값 2배
    assert ri.spread_pct("494670", 4, 50_000) == pytest.approx(0.296) and ri.spread_pct("494670", 5, 50_000) == 0.148
    assert ri.spread_pct("069500", 1, 2_000) == pytest.approx(5 / 2_000 * 100)  # 1칸 하한이 2배보다 크면 1칸
    assert ri.spread_pct("069500", 29, 90_000) == 0.016  # 개장
    assert ri.spread_pct("069500", 30, 90_000) == 0.012  # 그 밖
    assert ri.spread_pct("069500", 100, 20_000) == pytest.approx(5 / 20_000 * 100)  # 1칸 0.025% > 0.012%
    assert ri.spread_pct("069500", 100, 1_500) == pytest.approx(1 / 1_500 * 100)  # 2,000원 미만 1원


def test_trade_cost_base_and_stress():
    base = ri.trade_cost("494670", 1, 50_000, 31, 50_000)  # GAP 진입 09:01 = 첫 5분 (개장 값 2배)
    assert base == pytest.approx(0.03 + 0.296 / 2 + 0.102 / 2)
    stress = ri.trade_cost("494670", 1, 50_000, 31, 50_000, stress=True)
    assert stress == pytest.approx(0.03 + 0.296 + 0.102 + 0.02)
    assert ri.trade_cost("494670", 10, 50_000, 31, 50_000) == pytest.approx(0.03 + 0.148 / 2 + 0.102 / 2)


# -- 자료 읽기·달력·거래 --------------------------------------------------------


def _folder(tmp_path: Path, days: Dict[str, Dict[str, pd.DataFrame]]) -> Path:
    """{날짜: {코드: 분봉}} → 분봉 폴더."""
    folder = tmp_path / "bars"
    for day, by_code in days.items():
        for code, df in by_code.items():
            _write(folder, code, day, df)
    return folder


def test_load_marks_late_open_and_gap_skip(tmp_path):
    folder = _folder(tmp_path, {
        "20251010": {"069500": _flat_day(close=100.0), "229200": _flat_day(close=50.0)},
        "20251013": {"069500": _flat_day(start=60, close=100.0), "229200": _flat_day(close=50.0)},  # 10:00 개장
        "20251014": {"069500": _flat_day(), "229200": _flat_day()},
    })
    data = ri.load_bars(folder, ("069500", "229200"))
    assert data.calendar == ["20251010", "20251013", "20251014"]
    assert data.days[("229200", "20251013")].invalid == "늦게 연 날"
    assert data.days[("069500", "20251013")].invalid == "늦은 첫 봉"
    assert data.gap_skip == {"20251014"}
    assert data.prev_close("229200", "20251013") == 50.0
    assert data.prev_close("229200", "20251014") is None  # 앞날이 무효
    assert data.prev_close("229200", "20251010") is None  # 표본 첫날


def test_gap_trade_uses_e_close_but_e_days_excluded(tmp_path):
    up = {0: (101.0, 101.0, 101.0, 101.0)}  # 시가 101 → 전일 100 대비 +1%
    days = {
        "20260929": {"069500": _flat_day(price=100.0, close=100.0)},  # E 마지막 날
        "20260930": {"069500": _flat_day(price=100.0, overrides={**up, 1: (101.0, 101.0, 101.0, 101.0),
                                                                     16: (102.0, 102.0, 102.0, 102.0)})},
    }
    data = ri.load_bars(_folder(tmp_path, days), ("069500",))
    cfg = next(c for c in ri.CONFIGS if c.id == "GAPUP-1.0-H15")
    trades_c = ri.config_trades(cfg, data, ri.sample_days(data, "C"))
    assert len(trades_c) == 1
    t = trades_c[0]
    assert (t.day, t.code, t.entry, t.exit) == ("20260930", "069500", 1, 16)
    assert t.gross == pytest.approx((102.0 / 101.0 - 1) * 100)
    assert t.net == pytest.approx(t.gross - ri.trade_cost("069500", 1, 101.0, 16, 102.0))
    assert ri.config_trades(cfg, data, ri.sample_days(data, "E")) == []
    assert ri.sample_days(data, "E") == ["20260929"] and ri.sample_days(data, "C") == ["20260930"]


def test_load_ignores_other_files_and_counts_invalid(tmp_path):
    folder = _folder(tmp_path, {
        "20251010": {"069500": _flat_day(), "229200": _flat_day(start=5)},  # 229200 늦은 첫 봉
        "20251013": {"229200": _flat_day(), "114800": _flat_day()},  # 기준 종목 파일 없음, 114800 은 달력에만
    })
    (folder / "notes.csv").write_text("t,open\n", encoding="utf-8")
    pd.DataFrame(columns=["t", "open", "high", "low", "close"]).to_csv(folder / "069500-20251014.csv", index=False)
    data = ri.load_bars(folder, ("069500", "229200"))
    assert data.calendar == ["20251010", "20251013", "20251014"] and data.files == 5
    assert ("114800", "20251013") not in data.days
    assert data.days[("069500", "20251014")].invalid == "봉 없음" and data.days[("069500", "20251014")].grid is None
    res = ri.evaluate(data, "C", b=20)
    assert res["harness"]["invalid_reasons"] == {"늦은 첫 봉": 1, "봉 없음": 1}
    assert ri.minute_grid(pd.DataFrame()) is None and ri.bar_close(pd.DataFrame()) is None


def test_sample_days_skip_days_without_valid_code(tmp_path):
    days = {"20251010": {"069500": _flat_day()}, "20251013": {"069500": _flat_day(start=60)}}
    data = ri.load_bars(_folder(tmp_path, days), ("069500",))
    assert ri.sample_days(data, "C") == ["20251010"]


def test_gap_needs_a_real_0900_bar_but_morn_uses_filled_open(tmp_path):
    late = {m: (101.0, 101.0, 101.0, 101.0) for m in range(1, 380)}  # 첫 실제 봉 09:01 시가 101 (+1%)
    late[59] = (101.0, 101.0, 101.0, 102.0)  # 09:59 종가 102 → 채운 O[09:00] 101 대비 +0.99%
    days = {
        "20251010": {"069500": _flat_day(price=100.0, close=100.0), "229200": _flat_day(price=100.0, close=100.0)},
        "20251013": {"069500": _flat_day(price=100.0, overrides={0: (101.0, 101.0, 101.0, 101.0)}),
                     "229200": _bars(late, extra=[("153000", 101.0)])},
    }
    data = ri.load_bars(_folder(tmp_path, days), ("069500", "229200"))
    assert data.days[("229200", "20251013")].open_bar is False and data.days[("069500", "20251013")].open_bar
    gap = next(c for c in ri.CONFIGS if c.id == "GAPUP-1.0-H15")
    assert [(t.code, t.day) for t in ri.config_trades(gap, data, ["20251013"])] == [("069500", "20251013")]
    morn = next(c for c in ri.CONFIGS if c.id == "MORNUP-1000-0.5-H30")
    assert [t.code for t in ri.config_trades(morn, data, ["20251013"])] == ["229200"]  # 채운 칸은 신호 시각 전에 안다
    h = ri.build_harness(data, "C")
    assert h["gap_no_open"] == ["229200:20251013"]


def test_harness_lists_invalid_days_and_label_checks(tmp_path):
    jump = _flat_day(price=100.0, overrides={50: (100.0, 111.0, 100.0, 111.0)})
    odd = _flat_day()
    odd.loc[len(odd)] = {"t": "152000", "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1, "acml_tr_pbmn": 1}
    days = {
        "20251010": {"069500": _flat_day(), "229200": jump},
        "20251013": {"069500": _flat_day(start=40), "229200": _flat_day()},  # 09:40 개장 → 다음 날 GAP 제외
        "20251014": {"069500": _flat_day(), "229200": odd},
        "20260901": {"069500": _flat_day(start=10), "229200": _flat_day()},  # E 구간 - C 하네스에 안 나옴
    }
    data = ri.load_bars(_folder(tmp_path, days), ("069500", "229200"))
    h = ri.build_harness(data, "C")
    assert h["invalid"] == {"1분 변화 10% 초과": ["229200:20251010@095000"],
                            "늦게 연 날": ["229200:20251013"], "늦은 첫 봉": ["069500:20251013"]}
    assert h["invalid_reasons"] == {"1분 변화 10% 초과": 1, "늦게 연 날": 1, "늦은 첫 봉": 1}
    assert h["gap_skip"] == ["20251014"] and h["days"] == 2
    assert h["labels"] == {"loaded": 8, "no_trade_window": 1, "normal_bars": 5}  # 381봉 아닌 날: 09:40·09:10 개장, 15:20 봉
    e = ri.build_harness(data, "E")
    assert e["invalid"] == {"늦게 연 날": ["229200:20260901"], "늦은 첫 봉": ["069500:20260901"]}
    assert e["gap_skip"] == []


def test_gap_skip_day_has_no_gap_trade(tmp_path):
    jump = {0: (110.0, 110.0, 110.0, 110.0)}
    days = {
        "20251010": {"069500": _flat_day(price=100.0, close=100.0)},
        "20251013": {"069500": _flat_day(price=100.0, close=100.0), "229200": _flat_day(close=100.0)},
        "20251014": {"069500": _flat_day(price=100.0, overrides=jump)},
    }
    data = ri.load_bars(_folder(tmp_path, days), ("069500", "229200"))
    data.gap_skip.add("20251014")  # 앞날이 09:30 넘어 연 날이었다고 표시
    cfg = next(c for c in ri.CONFIGS if c.id == "GAPUP-1.0-H15")
    assert ri.config_trades(cfg, data, ri.sample_days(data, "C")) == []


def test_only_first_signal_per_code_day_and_delay_values(tmp_path):
    prices = {m: (100.0, 100.0, 100.0, 100.0) for m in range(380)}
    prices.update({5: (100, 101, 100, 100), 20: (100, 102, 100, 102), 21: (102, 102, 102, 102),
                   22: (103, 103, 103, 103), 40: (100, 105, 100, 105), 51: (104, 104, 104, 104),
                   52: (106, 106, 106, 106)})
    data = ri.load_bars(_folder(tmp_path, {"20251010": {"069500": _bars(prices, extra=[("153000", 100)])}}),
                        ("069500",))
    cfg = next(c for c in ri.CONFIGS if c.id == "ORB15-H30")
    (t,) = ri.config_trades(cfg, data, ["20251010"])
    assert (t.entry, t.exit) == (21, 51)
    assert t.gross == pytest.approx((104 / 102 - 1) * 100)
    assert t.delay_net == pytest.approx((106 / 103 - 1) * 100 - ri.trade_cost("069500", 22, 103, 52, 106))
    assert t.stress == pytest.approx(t.gross - ri.trade_cost("069500", 21, 102, 51, 104, stress=True))


def test_loo_baseline_excess(tmp_path):
    def day(entry_px: float, exit_px: float) -> pd.DataFrame:
        p = {m: (100.0, 100.0, 100.0, 100.0) for m in range(380)}
        p[60] = (entry_px, entry_px, entry_px, entry_px)
        p[90] = (exit_px, exit_px, exit_px, exit_px)
        p[59] = (100.0, 100.0, 100.0, 100.6)  # 오전 +0.6% → MORNUP-1000-0.5 신호
        return _bars(p, extra=[("153000", 100.0)])

    days = {"20251010": {"069500": day(100.0, 101.0)}, "20251013": {"069500": day(100.0, 103.0)},
            "20251014": {"069500": day(100.0, 99.0)}}
    data = ri.load_bars(_folder(tmp_path, days), ("069500",))
    cfg = next(c for c in ri.CONFIGS if c.id == "MORNUP-1000-0.5-H30")
    trades = ri.config_trades(cfg, data, ri.sample_days(data, "C"))
    by_day = {t.day: t for t in trades}
    # 20251010 의 기준선 = 다른 두 날 (+3%, -1%) 평균 = +1% → 초과 0
    assert by_day["20251010"].excess == pytest.approx(1.0 - 1.0)
    assert by_day["20251013"].excess == pytest.approx(3.0 - 0.0)
    assert by_day["20251014"].excess == pytest.approx(-1.0 - 2.0)


# -- 통계 -----------------------------------------------------------------------


def test_maxt_pvalues_reproducible_and_shape():
    rng = np.random.default_rng(1)
    m = rng.normal(0, 1, size=(60, 4))
    m[rng.random(m.shape) < 0.3] = np.nan
    t_obs = np.array([ri.daily_t(pd.Series(m[:, j]).dropna()) for j in range(4)])
    p1 = ri.maxt_pvalues(m, t_obs, b=300, seed=7, chunk=100)
    p2 = ri.maxt_pvalues(m, t_obs, b=300, seed=7, chunk=100)
    assert np.array_equal(p1, p2) and p1.shape == (4,) and ((p1 > 0) & (p1 <= 1)).all()
    strong = m.copy()
    strong[:, 0] = np.where(np.isnan(m[:, 0]), np.nan, 5.0 + rng.normal(0, 0.1, 60))
    t_strong = t_obs.copy()
    t_strong[0] = ri.daily_t(pd.Series(strong[:, 0]).dropna())
    assert ri.maxt_pvalues(strong, t_strong, b=300, seed=7, chunk=100)[0] == pytest.approx(1 / 301)


def test_resample_t_marks_thin_and_flat_columns():
    sample = np.array([[[1.0, 2.0, np.nan], [3.0, 2.0, np.nan], [5.0, 2.0, 7.0]]])  # 추출 1번 × 날 3 × 조합 3
    t = ri.resample_t(sample, np.array([2.0, 2.0, 7.0]), min_n=2)
    assert t[0, 0] == pytest.approx((3.0 - 2.0) / (2.0 / math.sqrt(3)))
    assert t[0, 1] == -np.inf  # 표준편차 0
    assert t[0, 2] == -np.inf  # 추출 N 1 < 2
    assert ri.resample_t(sample, np.array([2.0, 2.0, 7.0]), min_n=4)[0, 0] == -np.inf


def test_maxt_family_wise_error_near_nominal():
    rng = np.random.default_rng(11)
    false_pos = 0
    sims = 120
    for _ in range(sims):
        m = rng.normal(0, 1, size=(80, 8))
        t_obs = np.array([ri.daily_t(pd.Series(m[:, j])) for j in range(8)])
        if (ri.maxt_pvalues(m, t_obs, b=400, seed=int(rng.integers(1 << 30)), chunk=200) < 0.05).any():
            false_pos += 1
    assert false_pos / sims < 0.12  # 명목 5% (모의 잡음 감안)


def test_daily_t_and_bonferroni():
    assert ri.daily_t(pd.Series([1.0])) == 0.0
    assert ri.daily_t(pd.Series([2.0, 2.0])) == 0.0
    assert ri.daily_t(pd.Series([1.0, 3.0])) == pytest.approx(2.0 / (math.sqrt(2) / math.sqrt(2)))
    assert ri.bonferroni_p(2.0, 10) == pytest.approx(min(1.0, 10 * 0.5 * math.erfc(2.0 / math.sqrt(2))))
    assert ri.bonferroni_p(0.0, 0) == 1.0


def _trades(rows: List[Tuple[str, str, float]], **over: float) -> List["ri.Trade"]:
    """(날짜, 종목, 순수익) → 거래 목록 (stress·delay·excess 는 기본으로 순수익과 같게, over 로 바꿈)."""
    out = []
    for day, code, net in rows:
        out.append(ri.Trade(day=day, code=code, entry=1, exit=16, gross=net, net=net,
                            stress=over.get("stress", net), delay_net=over.get("delay", net),
                            excess=over.get("excess", net)))
    return out


def _good_rows(n: int = 40) -> List[Tuple[str, str, float]]:
    """모든 조건을 넘는 거래 (n 일, 두 종목씩, 날마다 조금씩 다름 - 2025-10 ~ 2026-07 에 고르게)."""
    days = pd.bdate_range("2025-10-10", periods=n * 5, freq="B")[::5]
    rows = []
    for i, d in enumerate(days):
        ds = d.strftime("%Y%m%d")
        rows += [(ds, "069500", 0.30 + 0.01 * (i % 7)), (ds, "229200", 0.25 + 0.01 * (i % 5))]
    return rows


def test_criteria_all_pass_and_each_failure():
    trades = _trades(_good_rows())
    c = ri.criteria(trades, p_adj=0.01)
    assert all(c.values()) and set(c) == {f"P{i}" for i in range(1, 10)}
    assert not ri.criteria(trades, p_adj=0.06)["P2"]
    small = _trades([(d, k, 0.04) for d, k, _ in _good_rows()])
    assert not ri.criteria(small, p_adj=0.01)["P3"]
    assert not ri.criteria(_trades(_good_rows(), stress=-0.1), p_adj=0.01)["P4"]
    assert not ri.criteria(_trades(_good_rows(), excess=-0.1), p_adj=0.01)["P5"]
    assert not ri.criteria(_trades(_good_rows(), delay=-0.1), p_adj=0.01)["P6"]
    assert not ri.criteria(_trades(_good_rows(29)), p_adj=0.01)["P1"]


def test_criteria_p7_p8_p9():
    rows = [(d, k, -0.05) for d, k, _ in _good_rows()]
    rows[0] = (rows[0][0], rows[0][1], 30.0)  # 하루가 전부
    c = ri.criteria(_trades(rows), p_adj=0.01)
    assert c["P3"] and not c["P7"]
    half = _good_rows()
    rows = [(d, k, (0.4 if i < len(half) // 2 else -0.1)) for i, (d, k, _) in enumerate(half)]
    c = ri.criteria(_trades(rows), p_adj=0.01)
    assert not c["P8"]
    rows = [(d, k, (0.9 if k == "069500" else -0.2)) for d, k, _ in _good_rows()]
    c = ri.criteria(_trades(rows), p_adj=0.01)
    assert c["P3"] and not c["P9"]


def test_criteria_p7_month_and_tiny_samples():
    rows = []
    for d, k, _ in _good_rows():
        rows.append((d, k, 3.0 if d.startswith("202510") else -0.2))
    c = ri.criteria(_trades(rows), p_adj=0.01)
    assert c["P3"] and not c["P7"]  # 가장 큰 하루를 빼면 넘지만 10월을 통째로 빼면 음수
    one = ri.criteria(_trades([("20251010", "069500", 1.0)]), p_adj=None)
    assert not one["P1"] and not one["P2"] and not one["P5"] and not one["P7"] and not one["P8"]
    assert ri.criteria(_trades(_good_rows(5)), p_adj=0.01, min_days=5)["P1"]


def test_verdict_selection_order():
    rows = [
        {"id": "A-H60", "pass": True, "p_adj": 0.01, "t": 3.0, "hold": 60},
        {"id": "B-H15", "pass": True, "p_adj": 0.01, "t": 3.0, "hold": 15},
        {"id": "C-H15", "pass": True, "p_adj": 0.02, "t": 9.0, "hold": 15},
        {"id": "D-HEOD", "pass": False, "p_adj": 0.001, "t": 9.0, "hold": None},
    ]
    assert ri.verdict(rows) == ("PASS", "B-H15")
    rows[1]["t"] = 2.9
    assert ri.verdict(rows) == ("PASS", "A-H60")
    assert ri.verdict([{**r, "pass": False} for r in rows]) == ("FAIL", None)
    assert ri.verdict([]) == ("FAIL", None)


# -- 평가 전체 (합성 폴더) ------------------------------------------------------


def _signal_folder(tmp_path: Path, n_days: int, edge: float, alternate: bool = False) -> Path:
    """069500·229200 이 갭 +1.2% 로 열고 09:16 에 edge% 만큼 더 오르는 날이 이어지는 폴더 (첫날은 평평).

    alternate 면 짝수 날은 갭 없이 평평하고, 갭 날은 09:00~09:15 를 시가로, 09:16~09:20 을 오른 값으로 둔다(1분 지연에도
    같은 거래). 아니면 09:00·09:01 만 시가, 09:16 만 오른 값이라 1분 늦으면 0 이다.
    """
    days: Dict[str, Dict[str, pd.DataFrame]] = {}
    cal = [d.strftime("%Y%m%d") for d in pd.bdate_range("2025-10-10", periods=n_days + 1, freq="B")]
    rng = np.random.default_rng(5)
    base = 10_000.0
    for i, day in enumerate(cal):
        by_code = {}
        for code in ("069500", "229200"):
            if i == 0 or (alternate and i % 2 == 0):
                by_code[code] = _flat_day(price=base, close=base)
                continue
            o = base * 1.012
            up = o * (1 + (edge + rng.normal(0, 0.05)) / 100)
            if alternate:
                over = {m: (o, o, o, o) for m in range(0, 16)}
                over.update({m: (up, up, up, up) for m in range(16, 21)})
            else:
                over = {0: (o, o, o, o), 1: (o, o, o, o), 16: (up, up, up, up)}
            by_code[code] = _flat_day(price=base, close=base, overrides=over)
        days[day] = by_code
    return _folder(tmp_path, days)


def test_evaluate_passes_planted_edge(tmp_path):
    data = ri.load_bars(_signal_folder(tmp_path, 24, edge=1.0, alternate=True), ("069500", "229200"))
    res = ri.evaluate(data, "C", min_days=5, b=200)
    row = next(r for r in res["configs"] if r["id"] == "GAPUP-1.0-H15")
    assert row["n_days"] == 12 and row["n_trades"] == 24 and row["eligible"] and row["t"] > 5
    assert row["p_adj"] == pytest.approx(1 / 201) and row["pass"]
    assert res["verdict"] == "PASS" and res["selected"] == "GAPUP-0.5-H15"  # 같은 거래 - ID 순서
    assert res["harness"]["days"] == 25 and res["harness"]["valid_days"]["069500"] == 25
    assert res["harness"]["signal_days"]["GAPUP-1.0-H15"] == 12
    assert next(r for r in res["configs"] if r["id"] == "ORB30-H15")["n_days"] == 0


def test_evaluate_fails_when_delay_kills_edge(tmp_path):
    data = ri.load_bars(_signal_folder(tmp_path, 12, edge=1.0), ("069500", "229200"))
    res = ri.evaluate(data, "C", min_days=5, b=200)
    row = next(r for r in res["configs"] if r["id"] == "GAPUP-1.0-H15")
    assert row["criteria"]["P1"] and row["criteria"]["P2"] and row["criteria"]["P3"]
    assert not row["criteria"]["P6"] and not row["pass"]
    assert res["verdict"] == "FAIL" and res["selected"] is None


def test_evaluate_no_eligible_config_is_fail(tmp_path):
    data = ri.load_bars(_signal_folder(tmp_path, 3, edge=1.0), ("069500", "229200"))
    res = ri.evaluate(data, "C", b=50)
    assert res["verdict"] == "FAIL" and res["selected"] is None
    assert not any(r["eligible"] for r in res["configs"])


# -- 스프레드 표 ----------------------------------------------------------------


def test_spread_table_reads_only_pinned_files(tmp_path):
    rec = {"ts": "2026-10-01T10:00:00", "code": "069500", "bid1": 9_995, "ask1": 10_000}
    for day in ("2026-09-27", "2026-09-28", "2026-11-13", "2026-11-16"):
        (tmp_path / f"ticks-{day}.jsonl").write_text(json.dumps(rec) + "\n", encoding="utf-8")
    (tmp_path / "ticks-x.jsonl").write_text(json.dumps(rec) + "\n", encoding="utf-8")
    assert ri.spread_table(tmp_path)["069500"][3] == 2  # 2026-09-28 · 11-13 두 파일만
    assert ri.spread_table(tmp_path, "2026-09-27", "2026-11-16")["069500"][3] == 4


def test_spread_table_reads_quotes_only(tmp_path):
    lines = [
        {"ts": "2026-10-01T09:00:05.000", "code": "069500", "price": 1, "bid1": 9_990, "ask1": 10_000},
        {"ts": "2026-10-01T09:29:59.000", "code": "069500", "price": 1, "bid1": 9_990, "ask1": 10_010},
        {"ts": "2026-10-01T09:30:00.000", "code": "069500", "price": 1, "bid1": 9_995, "ask1": 10_000},
        {"ts": "2026-10-01T15:20:00.000", "code": "069500", "price": 1, "bid1": 9_000, "ask1": 11_000},  # 범위 밖
        {"ts": "2026-10-01T10:00:00.000", "code": "069500", "price": 1, "bid1": 10_000, "ask1": 10_000},  # 잘못된 호가
        {"ts": "2026-10-01T10:00:01.000", "code": "229200", "price": 1, "bid1": 0, "ask1": 5},
    ]
    (tmp_path / "ticks-2026-10-01.jsonl").write_text("\n".join(json.dumps(x) for x in lines) + "\n{broken",
                                                     encoding="utf-8")
    table = ri.spread_table(tmp_path)
    assert set(table) == {"069500"}
    open_med, rest_med, n_open, n_rest = table["069500"]
    assert (n_open, n_rest) == (2, 1)
    assert open_med == pytest.approx(20 / 10_000 * 100)  # 위쪽 중앙값 (0.1·0.2 → 0.2)
    assert rest_med == pytest.approx(5 / 9_997.5 * 100)
    assert ri.round_up(0.0155) == 0.016 and ri.round_up(0.012) == 0.012


# -- CLI ------------------------------------------------------------------------


def test_main_spreads_prints_table_and_does_not_touch_bars(tmp_path, capsys):
    (tmp_path / "ticks-2026-10-01.jsonl").write_text(
        json.dumps({"ts": "2026-10-01T10:00:00", "code": "069500", "bid1": 9_995, "ask1": 10_000}) + "\n",
        encoding="utf-8")
    assert ri.main(["--spreads", "--ticks-dir", str(tmp_path), "--bars", str(tmp_path / "nope")]) == 0
    out = capsys.readouterr().out
    assert "069500" in out and "0.051" in out


def test_main_sample_c_refuses_uncommitted(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(ri, "uncommitted", lambda paths: [" M scripts/research_intraday.py"])
    assert ri.main(["--sample", "C", "--bars", str(tmp_path), "--out-dir", str(tmp_path / "out")]) == 2
    assert "커밋" in capsys.readouterr().out
    assert not (tmp_path / "out").exists()


def _ledger() -> List[dict]:
    return [json.loads(x) for x in ri.RUNS_LOG.read_text(encoding="utf-8").splitlines()]


def test_main_runs_and_records(tmp_path, monkeypatch, capsys):
    folder = _signal_folder(tmp_path, 3, edge=1.0)
    monkeypatch.setattr(ri, "uncommitted", lambda paths: [])
    monkeypatch.setattr(ri, "git_head", lambda: "abc123")
    monkeypatch.setattr(ri, "BOOT_B", 50)  # 합성 자료라 추출 수만 줄인다 (C 는 이 값만 받는다)
    out_dir = tmp_path / "out"
    assert ri.main(["--sample", "C", "--bars", str(folder), "--out-dir", str(out_dir)]) == 0
    out = capsys.readouterr().out
    assert "VERDICT: FAIL" in out and "GAPUP-1.0-H15" in out and "abc123" in out and "판정 실행" in out
    assert out.index("라벨 규약") < out.index("| 조합 |")  # 하네스가 결과보다 먼저
    start, result_line = _ledger()
    assert (start["event"], result_line["event"]) == ("start", "result")
    assert result_line["sample"] == "C" and result_line["verdict"] == "FAIL" and result_line["head"] == "abc123"
    assert result_line["spec_sha256"] == ri.file_sha256(ri.SPEC_PATH) and result_line["boot"] == 50
    assert result_line["official"] is True and result_line["numpy"] == np.__version__
    (result,) = list(out_dir.glob("scalp-final-test-C-*.json"))
    assert result_line["result_sha256"] == ri.file_sha256(result)
    data = json.loads(result.read_text(encoding="utf-8"))
    assert data["verdict"] == "FAIL" and len(data["configs"]) == 50


def test_main_c_counts_every_run_and_limits_reruns(tmp_path, monkeypatch, capsys):
    folder = _signal_folder(tmp_path, 3, edge=1.0)
    monkeypatch.setattr(ri, "uncommitted", lambda paths: [])
    monkeypatch.setattr(ri, "BOOT_B", 50)
    args = ["--sample", "C", "--bars", str(folder), "--out-dir", str(tmp_path / "out")]
    assert ri.main(args + ["--boot", "60"]) == 2  # B 를 바꾼 C 실행은 없다
    assert ri.main(args + ["--rerun", "버그"]) == 2  # 첫 실행 전 다시 돌리기 아님
    assert ri.main(args) == 0
    capsys.readouterr()
    assert ri.main(args) == 2  # 두 번째는 --rerun 으로만
    assert "--rerun" in capsys.readouterr().out
    assert ri.main(args + ["--rerun", "GAP 이 09:00 봉 없는 날을 셈"]) == 0
    assert ri.main(args + ["--rerun", "두 번째 버그"]) == 0
    assert ri.main(args + ["--rerun", "세 번째"]) == 2  # 최대 2번
    assert "미통과" in capsys.readouterr().out
    starts = [r for r in _ledger() if r["event"] == "start"]
    assert [r["rerun"] for r in starts] == [None, "GAP 이 09:00 봉 없는 날을 셈", "두 번째 버그"]


def test_main_sample_e_prints_reference_not_verdict(tmp_path, monkeypatch, capsys):
    folder = _signal_folder(tmp_path, 3, edge=1.0)
    monkeypatch.setattr(ri, "uncommitted", lambda paths: pytest.fail("E 는 커밋 확인을 하지 않는다"))
    assert ri.main(["--sample", "E", "--bars", str(folder), "--out-dir", str(tmp_path / "out"), "--boot", "30"]) == 0
    out = capsys.readouterr().out
    assert "REFERENCE:" in out and "VERDICT" not in out and "참고 실행" in out
    assert [r["sample"] for r in _ledger()] == ["E", "E"] and _ledger()[-1]["verdict"] == "REFERENCE"
    assert ri.read_runs(tmp_path / "none.jsonl") == []


def test_main_sample_e_needs_no_commit_and_empty_folder_errors(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(ri, "uncommitted", lambda paths: pytest.fail("E 는 커밋 확인을 하지 않는다"))
    assert ri.main(["--sample", "E", "--bars", str(tmp_path / "empty"), "--out-dir", str(tmp_path / "o")]) == 2
    assert "분봉" in capsys.readouterr().out


def test_git_helpers_tolerate_missing_git(monkeypatch):
    def boom(*a, **k):
        raise OSError("no git")

    monkeypatch.setattr(ri.subprocess, "run", boom)
    assert ri.git_head() == "unknown"
    assert ri.uncommitted([Path("x")]) == ["git 상태를 확인하지 못함: no git"]


def test_git_helpers_read_git_output(monkeypatch):
    calls = []

    def fake(cmd, **kw):
        calls.append(cmd)
        if cmd[:2] == ["git", "rev-parse"]:
            return ri.subprocess.CompletedProcess(cmd, 0, "deadbeef\n", "")
        if "bad" in cmd[-1]:
            return ri.subprocess.CompletedProcess(cmd, 128, "", "fatal: not a git repository\n")
        return ri.subprocess.CompletedProcess(cmd, 0, " M scripts/x.py\n\n?? docs/y.md\n", "")

    monkeypatch.setattr(ri.subprocess, "run", fake)
    assert ri.git_head() == "deadbeef"
    assert ri.uncommitted([Path("ok")]) == [" M scripts/x.py", "?? docs/y.md"]
    assert ri.uncommitted([Path("bad")]) == ["git 상태를 확인하지 못함: fatal: not a git repository"]
    assert calls[1][:4] == ["git", "status", "--porcelain", "--"]


def test_main_without_mode_is_usage_error():
    with pytest.raises(SystemExit):
        ri.main([])


def test_guarded_paths_cover_spec_script_and_reused_modules():
    names = {p.name for p in ri.GUARDED_PATHS}
    assert names == {"2026-11-14-scalp-final-test-design.md", "research_intraday.py", "test_research_intraday.py",
                     "research_horizon.py", "scalp_backtest.py", "ticks.py", "logfiles.py", "log_analysis.py"}
    assert all(p.exists() for p in ri.GUARDED_PATHS)
