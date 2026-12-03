"""
스윙 연구 - 신호 규칙과 후보 JSON (스펙 docs/superpowers/specs/2026-11-16-swing-research-design.md §4)

개발 단계에서 바뀌는 파일이다. 규칙을 더할 때는 같은 시그니처(한 종목 일봉, params → (진입 세기, 청산 여부))로,
테스트와 함께 더한다. 고정 값(자리 수·자유 파라미터 한도·국면·비용·판정)은 scripts/research_swing.py 에 있고 여기서
바꾸지 않는다. 신호는 일봉 시가·고가·저가·종가·거래량과 그것으로 만든 지표만 쓴다.

후보 JSON:
    {"long": {"rule": "rsi2_low" | null, "params": {...}, "codes": [...], "regime": "all" | "up" | "down"},
     "inverse": {"rule": "rsi2_high" | null, "params": {...}, "exit_on_uptrend": false},
     "slots": 3}
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from strategy_builder.core.indicators import calc_rsi  # noqa: E402

REGIMES = ("all", "up", "down")
RuleFn = Callable[[pd.DataFrame, Mapping[str, float]], Tuple[pd.Series, pd.Series]]


@dataclass(frozen=True)
class Signals:
    """날짜 × 종목 신호.

    Attributes:
        entry: 진입 세기 (클수록 먼저, NaN = 신호 없음).
        exit: 청산 여부 (True 면 들고 있을 때 판다).
    """

    entry: pd.DataFrame
    exit: pd.DataFrame


@dataclass(frozen=True)
class Candidate:
    """스윙 후보 (개발에서 정하고 판정 전에 JSON 으로 동결).

    Attributes:
        long_codes: 롱 대상 종목.
        long_rule: 롱 규칙 이름 (None = 롱 안 함).
        long_params: 롱 규칙 파라미터.
        long_regime: "all" / "up"(REF 120일선 위에서만) / "down"(아래에서만) - 엔진이 적용.
        inverse_rule: 인버스 규칙 이름 (None = 인버스 안 함) - REF 일봉으로 계산.
        inverse_params: 인버스 규칙 파라미터.
        inverse_exit_on_uptrend: 보유 중 REF 가 120일선 위로 올라서면 판다 - 엔진이 적용.
        slots: 동시 보유 최대 자리 수.
    """

    long_codes: Tuple[str, ...]
    long_rule: Optional[str]
    long_params: Mapping[str, float]
    long_regime: str
    inverse_rule: Optional[str]
    inverse_params: Mapping[str, float]
    inverse_exit_on_uptrend: bool
    slots: int


def _rsi2(df: pd.DataFrame) -> pd.Series:
    """RSI(2) (Wilder, 일봉 인덱스에 맞춤 - 계산 못 하는 날은 NaN)."""
    return calc_rsi(df, 2).reindex(df.index)


def rsi2_low(df: pd.DataFrame, p: Mapping[str, float]) -> Tuple[pd.Series, pd.Series]:
    """롱 반등: RSI(2) ≤ rsi_max 면 진입(세기 = rsi_max − RSI), RSI(2) ≥ exit_rsi_min 이면 청산.

    Args:
        df: 한 종목 일봉.
        p: {"rsi_max", "exit_rsi_min"}.

    Returns:
        (진입 세기, 청산 여부).
    """
    rsi = _rsi2(df)
    return (p["rsi_max"] - rsi).where(rsi <= p["rsi_max"]), rsi >= p["exit_rsi_min"]


def rsi2_high(df: pd.DataFrame, p: Mapping[str, float]) -> Tuple[pd.Series, pd.Series]:
    """인버스용 거울: RSI(2) ≥ rsi_min 이면 진입(세기 = RSI − rsi_min), RSI(2) ≤ exit_rsi_max 면 청산.

    Args:
        df: 기준 종목(REF) 일봉.
        p: {"rsi_min", "exit_rsi_max"}.

    Returns:
        (진입 세기, 청산 여부).
    """
    rsi = _rsi2(df)
    return (rsi - p["rsi_min"]).where(rsi >= p["rsi_min"]), rsi <= p["exit_rsi_max"]


RULES: Dict[str, RuleFn] = {"rsi2_low": rsi2_low, "rsi2_high": rsi2_high}


def free_params(c: Candidate) -> int:
    """자유 파라미터 수 = 두 규칙 params 항목 + slots + (long_regime 이 all 이 아니면 1) + (exit_on_uptrend 면 1)."""
    return (len(c.long_params) + len(c.inverse_params) + 1 + (1 if c.long_regime != "all" else 0)
            + (1 if c.inverse_exit_on_uptrend else 0))


def _numbers(params: Mapping[str, Any]) -> Dict[str, float]:
    """params 값이 모두 숫자인지 본다 (bool 은 숫자가 아님)."""
    for k, v in params.items():
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise ValueError(f"params 값은 숫자여야 합니다: {k}={v!r}")
    return {k: float(v) for k, v in params.items()}


def load_candidate(path: Path, allowed_long: Sequence[str], max_slots: int, max_free_params: int) -> Candidate:
    """후보 JSON 을 읽고 검사한다.

    Args:
        path: 후보 JSON.
        allowed_long: 롱으로 허용된 종목 (REF + 선택된 업종 ETF).
        max_slots: 자리 수 상한 (research_swing.MAX_SLOTS).
        max_free_params: 자유 파라미터 상한 (research_swing.MAX_FREE_PARAMS).

    Returns:
        Candidate.

    Raises:
        ValueError: 형식·한도 위반.
    """
    obj = json.loads(Path(path).read_text(encoding="utf-8"))
    try:
        lg, inv, slots = dict(obj["long"]), dict(obj["inverse"]), obj["slots"]
    except (KeyError, TypeError, ValueError) as e:
        raise ValueError(f"후보 JSON 형식이 맞지 않습니다: {e!r}") from e
    long_params, inv_params = _numbers(lg.get("params", {})), _numbers(inv.get("params", {}))
    long_rule, inv_rule = lg.get("rule"), inv.get("rule")
    for rule in (long_rule, inv_rule):
        if rule is not None and rule not in RULES:
            raise ValueError(f"모르는 규칙 {rule!r} (있는 규칙: {sorted(RULES)})")
    codes = tuple(lg.get("codes", []))
    bad = [c for c in codes if c not in allowed_long]
    if bad:
        raise ValueError(f"허용 밖 롱 종목: {bad} (허용: {list(allowed_long)})")
    regime = lg.get("regime", "all")
    if regime not in REGIMES:
        raise ValueError(f"long regime 은 {'/'.join(REGIMES)} 중 하나: {regime!r}")
    up_exit = inv.get("exit_on_uptrend", False)
    if not isinstance(up_exit, bool):
        raise ValueError(f"inverse exit_on_uptrend 는 true/false: {up_exit!r}")
    if isinstance(slots, bool) or not isinstance(slots, int) or not 1 <= slots <= max_slots:
        raise ValueError(f"slots 는 1~{max_slots} 정수: {slots!r}")
    if long_rule is None and inv_rule is None:
        raise ValueError("규칙이 하나도 없습니다 (long·inverse 중 하나는 있어야 함)")
    if long_rule is not None and not codes:
        raise ValueError("롱 규칙에 종목이 없습니다")
    cand = Candidate(codes, long_rule, long_params, regime, inv_rule, inv_params, up_exit, slots)
    n = free_params(cand)
    if n > max_free_params:
        raise ValueError(f"자유 파라미터 {n}개 > 한도 {max_free_params}")
    return cand


def _apply(rule: Optional[str], df: Optional[pd.DataFrame], params: Mapping[str, float],
           index: pd.DatetimeIndex) -> Tuple[pd.Series, pd.Series]:
    """규칙 하나를 달력에 맞춘 (진입 세기, 청산 여부) - 규칙이 없으면 NaN·False."""
    if rule is None or df is None:
        return pd.Series(np.nan, index=index), pd.Series(False, index=index)
    entry, ex = RULES[rule](df, params)
    return entry.reindex(index).astype(float), ex.reindex(index, fill_value=False).astype(bool)


def build_signals(ohlcv: Mapping[str, pd.DataFrame], cand: Candidate, index: pd.DatetimeIndex,
                  ref: str = "069500", inverse: str = "114800") -> Signals:
    """후보의 신호 표 (국면 조건은 넣지 않는다 - 엔진 몫).

    Args:
        ohlcv: 코드 → 일봉 (롱 종목들과 ref).
        cand: 후보.
        index: 달력 (자산배분 다리 날짜).
        ref: 인버스 신호를 계산할 기준 종목.
        inverse: 인버스 종목 (신호를 이 열에 넣는다).

    Returns:
        Signals - 열 = long_codes + [inverse].
    """
    entry: Dict[str, pd.Series] = {}
    exit_: Dict[str, pd.Series] = {}
    for code in cand.long_codes:
        entry[code], exit_[code] = _apply(cand.long_rule, ohlcv.get(code), cand.long_params, index)
    entry[inverse], exit_[inverse] = _apply(cand.inverse_rule, ohlcv.get(ref), cand.inverse_params, index)
    return Signals(pd.DataFrame(entry, index=index), pd.DataFrame(exit_, index=index))
