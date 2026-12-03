"""scripts/swing_rules.py - 스윙 연구 신호 규칙·후보 JSON (합성 자료)."""

import json
from pathlib import Path
from typing import Any, Dict, Sequence

import pandas as pd
import pytest

import scripts.swing_rules as sr
from strategy_builder.core.indicators import calc_rsi


def _ohlcv(closes: Sequence[float], start: str = "2015-01-05") -> pd.DataFrame:
    """종가만 의미 있는 합성 일봉."""
    idx = pd.bdate_range(start, periods=len(closes))
    c = pd.Series(list(closes), index=idx, dtype=float)
    return pd.DataFrame({"open": c, "high": c, "low": c, "close": c, "volume": 1000.0})


def test_rsi2_low_rule() -> None:
    """RSI(2) ≤ rsi_max 면 진입(세기 = rsi_max − RSI), RSI(2) ≥ exit_rsi_min 이면 청산."""
    df = _ohlcv([100, 99, 98, 97, 99, 101])
    entry, ex = sr.RULES["rsi2_low"](df, {"rsi_max": 10, "exit_rsi_min": 70})
    rsi = calc_rsi(df, 2)
    assert (rsi <= 10).any() and (rsi >= 70).any()  # 시나리오가 두 경우를 모두 담는다
    assert entry.notna().equals(rsi <= 10)
    assert (entry.dropna() == 10 - rsi[rsi <= 10]).all()
    assert ex.equals((rsi >= 70).fillna(False))


def test_rsi2_high_is_mirror() -> None:
    """인버스용: RSI(2) ≥ rsi_min 이면 진입(세기 = RSI − rsi_min), RSI(2) ≤ exit_rsi_max 면 청산."""
    df = _ohlcv([100, 101, 102, 103, 101, 99])
    entry, ex = sr.RULES["rsi2_high"](df, {"rsi_min": 90, "exit_rsi_max": 30})
    rsi = calc_rsi(df, 2)
    assert (rsi >= 90).any() and (rsi <= 30).any()
    assert entry.notna().equals(rsi >= 90)
    assert (entry.dropna() == rsi[rsi >= 90] - 90).all()
    assert ex.equals((rsi <= 30).fillna(False))


def test_rule_on_too_short_series() -> None:
    """RSI 를 계산할 수 없는 짧은 자료는 신호 없음 (같은 인덱스)."""
    df = _ohlcv([100, 99])
    entry, ex = sr.RULES["rsi2_low"](df, {"rsi_max": 10, "exit_rsi_min": 70})
    assert entry.isna().all() and not ex.any() and list(entry.index) == list(df.index)


def _cand_json(**over: Any) -> Dict[str, Any]:
    """기본 후보 JSON (덮어쓸 키만 바꿈)."""
    base: Dict[str, Any] = {"long": {"rule": "rsi2_low", "params": {"rsi_max": 10, "exit_rsi_min": 70},
                                     "codes": ["069500", "091160"], "regime": "all"},
                            "inverse": {"rule": "rsi2_high", "params": {"rsi_min": 90, "exit_rsi_max": 30},
                                        "exit_on_uptrend": False},
                            "slots": 3}
    base.update(over)
    return base


def _write(tmp_path: Path, obj: Dict[str, Any]) -> Path:
    """후보 JSON 파일."""
    p = tmp_path / "cand.json"
    p.write_text(json.dumps(obj), encoding="utf-8")
    return p


ALLOWED = ["069500", "091160", "091170"]


def test_load_candidate_ok(tmp_path: Path) -> None:
    """정상 후보를 읽고 자유 파라미터를 센다 (params 4 + slots 1)."""
    c = sr.load_candidate(_write(tmp_path, _cand_json()), ALLOWED, max_slots=4, max_free_params=8)
    assert c.long_codes == ("069500", "091160") and c.slots == 3 and c.long_regime == "all"
    assert c.inverse_rule == "rsi2_high" and c.inverse_exit_on_uptrend is False
    assert sr.free_params(c) == 5


def test_free_params_counts_regime_and_uptrend_exit(tmp_path: Path) -> None:
    """long_regime 이 all 이 아니면 +1, inverse exit_on_uptrend 면 +1."""
    obj = _cand_json(long={"rule": "rsi2_low", "params": {"rsi_max": 10, "exit_rsi_min": 70}, "codes": ["069500"],
                           "regime": "down"},
                     inverse={"rule": "rsi2_high", "params": {"rsi_min": 90, "exit_rsi_max": 30},
                              "exit_on_uptrend": True})
    c = sr.load_candidate(_write(tmp_path, obj), ALLOWED, max_slots=4, max_free_params=8)
    assert sr.free_params(c) == 7


@pytest.mark.parametrize("obj, msg", [
    (_cand_json(slots=5), "slots"),
    (_cand_json(slots=0), "slots"),
    (_cand_json(long={"rule": "rsi2_low", "params": {}, "codes": ["999999"], "regime": "all"}), "허용"),
    (_cand_json(long={"rule": "nope", "params": {}, "codes": ["069500"], "regime": "all"}), "규칙"),
    (_cand_json(long={"rule": "rsi2_low", "params": {}, "codes": ["069500"], "regime": "side"}), "regime"),
    (_cand_json(long={"rule": "rsi2_low", "params": {"a": 1, "b": 2, "c": 3, "d": 4, "e": 5, "f": 6},
                      "codes": ["069500"], "regime": "all"}), "자유 파라미터"),  # 6 + 인버스 2 + slots 1 = 9
    (_cand_json(long={"rule": "rsi2_low", "params": {}, "codes": [], "regime": "all"}), "종목이 없"),
    (_cand_json(slots=True), "slots"),
    ({"long": {}}, "형식"),
    (_cand_json(long={"rule": None, "params": {}, "codes": [], "regime": "all"},
                inverse={"rule": None, "params": {}, "exit_on_uptrend": False}), "규칙이 하나도"),
    (_cand_json(long={"rule": "rsi2_low", "params": {"rsi_max": "x"}, "codes": ["069500"], "regime": "all"}), "숫자"),
    (_cand_json(inverse={"rule": "rsi2_high", "params": {}, "exit_on_uptrend": "yes"}), "exit_on_uptrend"),
])
def test_load_candidate_rejects(tmp_path: Path, obj: Dict[str, Any], msg: str) -> None:
    """한도·형식 위반은 ValueError (자유 파라미터 9 = params 8 + slots 1 도 포함)."""
    with pytest.raises(ValueError, match=msg):
        sr.load_candidate(_write(tmp_path, obj), ALLOWED, max_slots=4, max_free_params=8)


def test_build_signals_inverse_from_ref(tmp_path: Path) -> None:
    """인버스 열은 ref 일봉으로 계산한 규칙 값, 롱 열은 각 종목 일봉. 인덱스는 주어진 달력."""
    ref = _ohlcv([100, 101, 102, 103, 101, 99, 98])
    sec = _ohlcv([50, 49, 48, 47, 49, 51, 52])
    cand = sr.load_candidate(_write(tmp_path, _cand_json()), ALLOWED, max_slots=4, max_free_params=8)
    idx = ref.index
    sig = sr.build_signals({"069500": ref, "091160": sec}, cand, idx)
    assert list(sig.entry.columns) == ["069500", "091160", "114800"] == list(sig.exit.columns)
    inv_entry, inv_exit = sr.RULES["rsi2_high"](ref, cand.inverse_params)
    pd.testing.assert_series_equal(sig.entry["114800"], inv_entry.reindex(idx), check_names=False)
    pd.testing.assert_series_equal(sig.exit["114800"], inv_exit.reindex(idx, fill_value=False).astype(bool),
                                   check_names=False)
    long_entry, _ = sr.RULES["rsi2_low"](sec, cand.long_params)
    pd.testing.assert_series_equal(sig.entry["091160"], long_entry.reindex(idx), check_names=False)


def test_build_signals_without_long_rule(tmp_path: Path) -> None:
    """long_rule 이 없으면 롱 열은 모두 NaN·False, inverse_rule 이 없으면 인버스 열도."""
    obj = _cand_json(long={"rule": None, "params": {}, "codes": ["069500"], "regime": "all"})
    cand = sr.load_candidate(_write(tmp_path, obj), ALLOWED, max_slots=4, max_free_params=8)
    ref = _ohlcv([100, 101, 102, 103, 101, 99])
    sig = sr.build_signals({"069500": ref}, cand, ref.index)
    assert sig.entry["069500"].isna().all() and not sig.exit["069500"].any()
    obj2 = _cand_json(inverse={"rule": None, "params": {}, "exit_on_uptrend": False})
    cand2 = sr.load_candidate(_write(tmp_path, obj2), ALLOWED, max_slots=4, max_free_params=8)
    sig2 = sr.build_signals({"069500": ref, "091160": ref}, cand2, ref.index)
    assert sig2.entry["114800"].isna().all() and not sig2.exit["114800"].any()
