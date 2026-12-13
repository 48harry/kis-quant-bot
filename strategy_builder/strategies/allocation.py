"""
자산배분(alloc) 전략 순수 로직 - 일봉 종가로 목표 비중·주식 수·재조정 주문을 정한다 (KIS 호출·주문 없음).

실시간 실행기(`runtime/alloc_runner.py`)와 연구 스크립트(`scripts/research_allocation.py`)가 같은 함수를 쓴다
(초단타 엔진과 재생 백테스트가 코드를 공유하는 것과 같은 원칙). 설계: docs/superpowers/specs/2026-10-21-alloc-strategy-design.md

시그널 (자산마다, 그날 종가까지의 정보만)
    composite: 종가 > SMA 60/120/200, 63/126/252일 수익률 > 0 - 6개 0/1 신호의 평균 (0, 1/6, …, 1)
    ma120: 종가 > SMA 120 이면 1 (연구 기준선 s_trend_gold_vt 120:20:12)
    rotation: 월말마다 63/126/252일 수익률 평균이 큰 위험자산 상위 2개를 50% 씩, 다음 월말까지 보유 - 항상 100% 투자
        (준비 전·결정 무효면 0)
비중
    점수/N → 최근 cov_days 일 공분산(연환산 245일)으로 포트폴리오 변동성이 vol_target(%) 을 넘으면 같은 비율로 축소
    (레버리지 없음) → 남는 비중은 현금 (cash_code 가 있으면 그 열).
주식 수
    목표 금액을 내림한 뒤, 1주를 더하면 오차가 줄어드는 자산부터 남은 현금으로 1주씩 더한다.
재조정
    반올림한 목표 기준으로 어느 위험자산이든 band(%p) 넘게 어긋나면, 보유 ≠ 목표인 종목을 모두 맞춘다(매도 먼저).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

DAYS_PER_YEAR = 245
ROTATION = "rotation"
TREND_MODES = ("composite", "ma120")
SIGNAL_MODES = TREND_MODES + (ROTATION,)
ROTATION_TOP_K = 2
ROTATION_MOM = (63, 126, 252)
COMPOSITE_MA = (60, 120, 200)
COMPOSITE_MOM = (63, 126, 252)
# KODEX 200, TIGER 미국S&P500선물(H), TIGER 미국나스닥100, KODEX 골드선물(H)
DEFAULT_ASSETS = ("069500", "143850", "133690", "132030")
# 운영 기본 시그널: 2026-10-21 사전 지정 채택 규칙에서 composite 가 기준선보다 0.37%p 낮아 ma120 (research-log §3)
ALLOC_DEFAULT_SIGNAL = "ma120"
_EPS = 1e-9


@dataclass(frozen=True)
class AllocParams:
    """자산배분 전략 파라미터 (설정 `alloc_*` 에서 만든다).

    Attributes:
        assets: 위험자산 종목코드 (비중 상한 1/N).
        cash_code: 남는 비중을 담을 현금 ETF 코드 (빈 값 = 예수금으로 둠).
        signal: "composite", "ma120" 또는 "rotation".
        vol_target: 포트폴리오 연 변동성 목표(%).
        cov_days: 공분산 계산 일수.
        band: 재조정 폭(%p) - 반올림 목표와 이보다 크게 어긋난 위험자산이 있을 때만 재조정.
    """

    assets: Tuple[str, ...] = DEFAULT_ASSETS
    cash_code: str = ""
    signal: str = ALLOC_DEFAULT_SIGNAL
    vol_target: float = 12.0
    cov_days: int = 20
    band: float = 5.0


@dataclass(frozen=True)
class AllocLimits:
    """자산배분 실행 한도·일정 (설정 `alloc_*`, 실행기가 주문 직전에 다시 검사한다).

    Attributes:
        budget: 예산(원) - 실제 예산은 min(이 값, 대상 종목 평가액 + 현금).
        max_order_amount: 1회 주문 상한(원) - 매수는 수량을 줄이고, 매도는 이 금액 이하로 나눠 낸다.
        max_trade_pct: 한 번 재조정의 매도+매수 총액 상한(예산의 %).
        max_drawdown_pct: 고점 대비 낙폭 한도(%) - 넘으면 대상 종목 전량 매도·정지.
        exec_time: 재조정 실행 시각 "HH:MM".
        dry_run: True 면 주문하지 않고 계획·가상 주문만 기록.
    """

    budget: int = 1_000_000
    max_order_amount: int = 300_000
    max_trade_pct: float = 100.0
    max_drawdown_pct: float = 15.0
    exec_time: str = "15:10"
    dry_run: bool = True


@dataclass(frozen=True)
class Order:
    """재조정 주문 하나 (수량은 주, side 는 "SELL"/"BUY")."""

    code: str
    side: str
    qty: int


def signals(closes: pd.DataFrame, mode: str) -> Dict[str, pd.DataFrame]:
    """신호 이름 → 날짜 × 자산 0/1 (계산할 봉이 모자란 날은 NaN).

    Args:
        closes: 날짜 × 자산 종가 (과거 → 최근).
        mode: "composite" 또는 "ma120".

    Returns:
        composite 면 ma60·ma120·ma200·mom63·mom126·mom252, ma120 이면 ma120 하나.

    Raises:
        ValueError: 알 수 없는 시그널 모드, 또는 rotation (rotation_pick 을 쓴다).
    """
    if mode == ROTATION:
        raise ValueError("rotation 은 rotation_pick 으로")
    if mode not in TREND_MODES:
        raise ValueError(f"알 수 없는 시그널 모드: {mode!r} ({'/'.join(SIGNAL_MODES)})")
    ma_days = COMPOSITE_MA if mode == "composite" else (120,)
    mom_days = COMPOSITE_MOM if mode == "composite" else ()
    out: Dict[str, pd.DataFrame] = {}
    for n in ma_days:
        ma = closes.rolling(n).mean()
        out[f"ma{n}"] = (closes > ma).astype(float).where(ma.notna())
    for n in mom_days:
        prev = closes.shift(n)
        out[f"mom{n}"] = (closes > prev).astype(float).where(prev.notna())
    return out


def scores(closes: pd.DataFrame, mode: str) -> pd.DataFrame:
    """신호 평균 = 추세 점수 (0~1). 신호가 하나라도 준비 전이면 NaN.

    Args:
        closes: 날짜 × 자산 종가.
        mode: "composite" 또는 "ma120".

    Returns:
        날짜 × 자산 점수.
    """
    sigs = list(signals(closes, mode).values())
    total = sigs[0].copy()
    for s in sigs[1:]:
        total = total + s  # NaN 이 하나라도 있으면 NaN
    return total / len(sigs)


def blend_momentum(closes: pd.DataFrame) -> pd.DataFrame:
    """63/126/252일 수익률의 평균 (rotation 의 순위 기준). 세 lookback 중 하나라도 없으면 NaN.

    Args:
        closes: 날짜 × 자산 종가 (과거 → 최근).

    Returns:
        날짜 × 자산 blend.
    """
    rets = [closes / closes.shift(n) - 1 for n in ROTATION_MOM]
    return sum(rets[1:], rets[0]) / len(rets)


def month_end_flags(index: pd.DatetimeIndex, next_day: Optional[date] = None) -> np.ndarray:
    """각 봉이 그 달의 마지막 거래일인지 (다음 봉의 달이 다르면 True).

    Args:
        index: 거래일 인덱스 (과거 → 최근).
        next_day: 마지막 봉의 다음 거래일 (모르면 None - 마지막 봉은 월말이 아닌 것으로 본다).

    Returns:
        봉마다 bool 배열.
    """
    ym = np.asarray(index.year * 12 + index.month)
    flags = np.zeros(len(ym), dtype=bool)
    flags[:-1] = ym[1:] != ym[:-1]
    if len(ym) and next_day is not None:
        flags[-1] = next_day.year * 12 + next_day.month != ym[-1]
    return flags


@dataclass(frozen=True)
class RotationPick:
    """rotation 의 가장 최근 월말 결정.

    Attributes:
        decided_on: 가장 최근 월말 (결정 유효 여부와 무관, 월말이 없으면 None).
        picks: 선택한 코드 (결정이 무효 = lookback 부족이면 빈 튜플).
        previous: 바로 전 월말의 선택 (없으면 빈 튜플).
        momentum: 코드 → {"m63","m126","m252","blend"} (decided_on 값).
        rank: 코드 → 1..N (blend 큰 순, 동률은 assets 앞). 결정이 무효면 빈 dict.
    """

    decided_on: Optional[pd.Timestamp]
    picks: Tuple[str, ...]
    previous: Tuple[str, ...]
    momentum: Dict[str, Dict[str, float]]
    rank: Dict[str, int]


def _top_k_mask(blend: np.ndarray, k: int) -> np.ndarray:
    """행마다 blend 상위 k 열 True (동률은 앞 열). NaN 이 있는 행(결정 무효)은 모두 False.

    Args:
        blend: 날짜 × 자산 blend 값.
        k: 고를 개수.

    Returns:
        같은 모양의 bool 배열.
    """
    order = np.argsort(-np.nan_to_num(blend, nan=0.0), axis=1, kind="stable")
    mask = np.zeros(blend.shape, dtype=bool)
    np.put_along_axis(mask, order[:, :k], True, axis=1)
    out: np.ndarray = mask & ~np.isnan(blend).any(axis=1)[:, None]
    return out


def rotation_weights(closes: pd.DataFrame, assets: Sequence[str], next_day: Optional[date] = None,
                     k: int = ROTATION_TOP_K) -> pd.DataFrame:
    """날짜 × 자산 rotation 비중: 각 행 = 그 행 이하 가장 최근 월말에 고른 상위 k 개에 1/k.

    Args:
        closes: 날짜 × 종가 (assets 열이 모두 있어야 함).
        assets: 위험자산 코드 (동률이면 앞 코드가 우선).
        next_day: 마지막 봉의 다음 거래일 (월말 판정용).
        k: 고를 개수.

    Returns:
        assets 열의 비중. 결정이 무효(lookback 부족)이거나 첫 결정 전인 행은 0.
    """
    risky = list(assets)
    px = closes[risky]
    flags = month_end_flags(pd.DatetimeIndex(px.index), next_day)
    mask = _top_k_mask(blend_momentum(px).values, k)
    w = pd.DataFrame(np.where(mask, 1.0 / k, 0.0), index=px.index, columns=risky)
    return w.where(pd.DataFrame(np.repeat(flags[:, None], len(risky), axis=1), index=px.index, columns=risky)).ffill().fillna(0.0)


def rotation_pick(closes: pd.DataFrame, assets: Sequence[str], next_day: Optional[date] = None,
                  k: int = ROTATION_TOP_K) -> RotationPick:
    """가장 최근 월말의 rotation 선택·순위·모멘텀과 그 전 월말의 선택.

    Args:
        closes: 날짜 × 종가 (assets 열이 모두 있어야 함).
        assets: 위험자산 코드.
        next_day: 마지막 봉의 다음 거래일.
        k: 고를 개수.

    Returns:
        RotationPick (월말이 없으면 decided_on None·빈 선택).
    """
    risky = list(assets)
    px = closes[risky]
    ends = np.flatnonzero(month_end_flags(pd.DatetimeIndex(px.index), next_day))
    if len(ends) == 0:
        return RotationPick(None, (), (), {}, {})
    blend = blend_momentum(px)
    mask = _top_k_mask(blend.values, k)

    def chosen(i: int) -> Tuple[str, ...]:
        """i 번째 봉의 선택 코드 (assets 순서)."""
        return tuple(c for c, m in zip(risky, mask[i], strict=True) if m)

    last = int(ends[-1])
    cols = {f"m{n}": px / px.shift(n) - 1 for n in ROTATION_MOM}
    momentum = {c: {**{name: float(df[c].iloc[last]) for name, df in cols.items()}, "blend": float(blend[c].iloc[last])}
                for c in risky}
    rank: Dict[str, int] = {}
    if not blend.iloc[last].isna().any():
        order = np.argsort(-blend.iloc[last].to_numpy(dtype=float), kind="stable")
        rank = {risky[j]: r + 1 for r, j in enumerate(order)}
    previous = chosen(int(ends[-2])) if len(ends) > 1 else ()
    return RotationPick(px.index[last], chosen(last), previous, momentum, rank)


def max_share(params: AllocParams) -> float:
    """자산 하나의 비중 상한: rotation 은 1/ROTATION_TOP_K, 그 밖은 1/N.

    Args:
        params: 전략 파라미터.

    Returns:
        비중 상한.
    """
    return 1 / ROTATION_TOP_K if params.signal == ROTATION else 1 / len(params.assets)


def target_weights(closes: pd.DataFrame, params: AllocParams, next_day: Optional[date] = None) -> pd.DataFrame:
    """날짜 × 자산 목표 비중 (그날 종가까지의 정보만 사용).

    Args:
        closes: 날짜 × 종가 (params.assets 열이 모두 있어야 함, 다른 열은 무시).
        params: 전략 파라미터.
        next_day: 마지막 봉의 다음 거래일 - rotation 의 월말 판정에만 쓰고 다른 모드는 무시한다.

    Returns:
        params.assets (+ cash_code) 열의 비중. 점수·공분산 준비 전은 위험자산 0. cash_code 가 있으면 그 열이
        남는 비중(행 합 1), 없으면 행 합 ≤ 1 (나머지는 예수금).
    """
    risky = list(params.assets)
    px = closes[risky]
    if params.signal == ROTATION:
        out = rotation_weights(px, risky, next_day)
        if params.cash_code:
            out[params.cash_code] = (1 - out.sum(axis=1)).clip(lower=0)
        return out
    raw = scores(px, params.signal).fillna(0.0) / len(risky)
    ret = px.pct_change(fill_method=None)
    k = len(risky)
    cov = (ret.rolling(params.cov_days).cov() * DAYS_PER_YEAR).values.reshape(len(ret), k, k)
    x = raw.values
    pv = np.sqrt(np.clip(np.einsum("ti,tij,tj->t", x, cov, x), 0, None)) * 100
    scale = np.where(np.isnan(pv), 0.0, np.minimum(1.0, params.vol_target / np.where(pv > 0, pv, np.inf)))
    out = pd.DataFrame(x * scale[:, None], index=px.index, columns=risky)
    if params.cash_code:
        out[params.cash_code] = (1 - out.sum(axis=1)).clip(lower=0)
    return out


def check_weights(w: Mapping[str, float], n_assets: int, cap: Optional[float] = None) -> None:
    """목표 비중 검사: 유한한 값, 음수 없음, 합 ≤ 1, 자산마다 ≤ 1/N (cap 을 주면 그 값).

    Args:
        w: 위험자산 코드 → 비중.
        n_assets: 위험자산 수 N.
        cap: 자산 하나의 상한 (None 이면 1/N - rotation 은 `max_share`).

    Raises:
        ValueError: 하나라도 어기면 (실행기는 그날 재조정을 거부한다).
    """
    vals = [float(v) for _, v in w.items()]
    if any(not math.isfinite(v) for v in vals):
        raise ValueError(f"목표 비중에 숫자가 아닌 값: {dict(w)}")
    if any(v < -_EPS for v in vals):
        raise ValueError(f"목표 비중이 음수: {dict(w)}")
    if sum(vals) > 1 + _EPS:
        raise ValueError(f"목표 비중 합이 1 을 넘음: {sum(vals):.4f}")
    if cap is not None:
        if any(v > cap + _EPS for v in vals):
            raise ValueError(f"자산 비중이 상한 {cap:.4f} 을 넘음: {dict(w)}")
    elif any(v > 1 / n_assets + _EPS for v in vals):
        raise ValueError(f"자산 비중이 1/{n_assets} 을 넘음: {dict(w)}")


def target_shares(weights: Mapping[str, float], prices: Mapping[str, float], budget: float) -> Dict[str, int]:
    """목표 비중 → 정수 주식 수. 내림한 뒤, 부족분이 큰 자산부터 1주를 더하면 오차가 줄 때 남은 현금으로 더한다.

    Args:
        weights: 코드 → 목표 비중.
        prices: 코드 → 1주 가격 (weights 의 모든 코드에 양수).
        budget: 예산(원).

    Returns:
        코드 → 주식 수.

    Raises:
        ValueError: 가격이 없거나 0 이하인 종목이 있을 때 (0주 목표로 읽혀 전량 매도되지 않게).
    """
    for c in weights:
        if not prices.get(c, 0) > 0:
            raise ValueError(f"가격 없음: {c}")
    q = {c: int(max(w, 0.0) * budget // prices[c]) for c, w in weights.items()}
    cash = budget - sum(q[c] * prices[c] for c in q)
    while True:
        short = {c: max(weights[c], 0.0) * budget - q[c] * prices[c] for c in q}
        cands = [c for c in sorted(q, key=lambda c: -short[c]) if prices[c] <= cash and short[c] > prices[c] / 2]
        if not cands:
            return q
        q[cands[0]] += 1
        cash -= prices[cands[0]]


def rebalance_orders(held: Mapping[str, int], prices: Mapping[str, float], target: Mapping[str, int],
                     budget: float, band: float, risky: Sequence[str], always: Sequence[str] = ()) -> List[Order]:
    """보유와 반올림 목표 주식 수로 재조정 주문 목록을 만든다.

    Args:
        held: 코드 → 현재 보유 주식 수 (대상 종목만).
        prices: 코드 → 1주 가격.
        target: 코드 → 목표 주식 수 (재조정할 종목 전부 - 위험자산 + 현금 ETF + 뉴스 위성).
        budget: 예산(원) - 비중 계산의 분모.
        band: 재조정 폭(%p).
        risky: 폭 판단에 쓰는 위험자산 코드 (현금 ETF 는 넣지 않는다).
        always: 0주 ↔ 보유 전환(진입·청산)이면 폭과 무관하게 재조정을 일으키는 코드 (뉴스 위성 - 사건이 진정되거나
            스탠스가 꺼지면 작은 비중이어도 다음 재조정에서 판다). 크기 조절은 risky 의 폭 규칙을 따른다.

    Returns:
        어느 위험자산이든 |현재 비중 − 반올림 목표 비중| > band 이거나, always 종목 중 (보유 0) ≠ (목표 0) 인 것이 있으면
        보유 ≠ 목표인 종목의 주문 (매도 먼저, 그다음 매수, 각각 코드순). 아니면 빈 목록.
    """
    def off(code: str) -> float:
        """현재 vs 반올림 목표 비중 차이 (%p)."""
        p = prices.get(code, 0)
        return abs(held.get(code, 0) - target.get(code, 0)) * p / budget * 100 if budget > 0 else 0.0

    flip = any((held.get(c, 0) == 0) != (target.get(c, 0) == 0) for c in always)
    if not flip and not any(off(c) > band for c in risky):
        return []
    sells = [Order(c, "SELL", held.get(c, 0) - n) for c, n in sorted(target.items()) if held.get(c, 0) > n]
    buys = [Order(c, "BUY", n - held.get(c, 0)) for c, n in sorted(target.items()) if held.get(c, 0) < n]
    return sells + buys
