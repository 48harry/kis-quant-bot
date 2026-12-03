"""
자산배분 전략 연구 (오프라인, KIS 호출 없음) - 목표: 표본 밖 최대 낙폭 MAX_DD 이내에서 연 수익 최대

    python scripts/research_allocation.py
    python scripts/research_allocation.py --daily logs/daily --max-dd 15 --cost 0.05 --band 5

입력: scripts/fetch_daily.py 가 만든 <코드>.csv 일봉(수정주가, 분배금 미포함 - 채권 수익이 연 1~2% 낮게 나옴).
매매 모델: 매일 종가로 목표 비중을 계산하고 **다음 날 종가**에 주문(하루 지연 - 장 마감 전 주문의 근사).
현재 비중과 목표 비중 차이가 band(%p) 를 넘는 자산이 있을 때만 목표로 다시 맞춘다. 비용 = 거래 금액 × cost(%, 편도).
남는 비중은 현금 대용 단기채(CASH).

평가: 해마다 그 전까지의 데이터(최소 TRAIN_MIN_YEARS)로 가족별 파라미터를 고른다 - 학습 구간 낙폭이 한도 안인 것 중
연 수익 최대(없으면 낙폭 최소) - 그리고 다음 1년에 적용. 검증 연도만 이어 붙여 평가한다.
주의: 후보 자산(미국 나스닥 등)은 지금 시점에서 고른 것이라 생존·선택 편향이 남는다. 과거 성과는 미래를 보장하지 않는다.
"""

from __future__ import annotations

import argparse
import itertools
import math
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from strategy_builder.strategies.allocation import (  # noqa: E402
    AllocParams, rebalance_orders, target_shares, target_weights,
)

DAYS_PER_YEAR = 245
CASH = "153130"  # KODEX 단기채권
EQUITIES = ["069500", "143850", "133690"]  # KODEX 200, TIGER 미국S&P500선물(H), TIGER 미국나스닥100
BONDS = ["148070", "114260"]  # 국고채 10년, 3년
GOLD, DOLLAR = "132030", "138230"  # KODEX 골드선물(H), KIWOOM 미국달러선물
UNIVERSE = EQUITIES + BONDS + [GOLD, DOLLAR, CASH]
TRAIN_MIN_YEARS = 3


def load_prices(daily_dir: str, codes: List[str] = UNIVERSE) -> pd.DataFrame:
    """일봉 CSV 들 → 종가 표 (날짜 × 종목). 모든 종목이 상장된 날부터, 빈 날은 앞 값으로 최대 5일 채운다.

    Args:
        daily_dir: <코드>.csv 폴더.
        codes: 읽을 종목.

    Returns:
        DatetimeIndex 종가 DataFrame. 공통 시작일 뒤에 5일 넘게 빈 종목 때문에 버린 날이 있으면 표준 오류로 알린다
        (그다음 날 수익률에 여러 날 움직임이 몰리므로 데이터를 다시 받아야 한다).

    Raises:
        SystemExit: 파일이 없는 종목이 있을 때.
    """
    cols = {}
    for c in codes:
        path = os.path.join(daily_dir, f"{c}.csv")
        if not os.path.exists(path):
            raise SystemExit(f"일봉 파일이 없습니다: {path} (scripts/fetch_daily.py 로 받기)")
        d = pd.read_csv(path, dtype={"date": str})
        cols[c] = pd.Series(d["close"].values, index=pd.to_datetime(d["date"]))
    px = pd.DataFrame(cols).sort_index().ffill(limit=5)
    common = max(s.index[0] for s in cols.values())
    gaps = px[(px.index >= common) & px.isna().any(axis=1)]
    if len(gaps):
        missing = sorted(c for c in px.columns if gaps[c].isna().any())
        sample = ", ".join(f"{d:%Y-%m-%d}" for d in gaps.index[:3])
        print(f"경고: 공통 시작일 뒤 {len(gaps)}일을 버림 (빈 종목 {missing}, 예: {sample}) - 일봉을 다시 받으세요",
              file=sys.stderr)
    return px.dropna()


# ---------------------------------------------------------------------------- 전략 (목표 비중)
# 각 함수는 (지표 묶음, 파라미터) → 목표 비중 DataFrame(날짜 × UNIVERSE, 행 합 1, 그날 종가까지의 정보만 사용)


@dataclass(frozen=True)
class Ind:
    """전략이 쓰는 지표 묶음 (모두 그날 종가까지의 값)."""

    px: pd.DataFrame
    ret: pd.DataFrame
    cache: Dict[Tuple[Tuple[str, ...], int], np.ndarray] = field(default_factory=dict, compare=False, repr=False)

    def cov(self, cols: List[str], n: int) -> np.ndarray:
        """cols 의 n일 연환산 공분산 (날짜 × k × k, 준비 전은 NaN). 같은 (cols, n) 은 한 번만 계산한다."""
        key = (tuple(cols), n)
        if key not in self.cache:
            k = len(cols)
            self.cache[key] = (self.ret[cols].rolling(n).cov() * DAYS_PER_YEAR).values.reshape(len(self.ret), k, k)
        return self.cache[key]

    def mom(self, n: int) -> pd.DataFrame:
        """n일 수익률."""
        return self.px / self.px.shift(n) - 1

    def ma(self, n: int) -> pd.DataFrame:
        """n일 이동평균."""
        return self.px.rolling(n).mean()

    def vol(self, n: int) -> pd.DataFrame:
        """n일 연환산 변동성."""
        return self.ret.rolling(n).std() * math.sqrt(DAYS_PER_YEAR)


def _frame(ind: Ind) -> pd.DataFrame:
    """0 으로 채운 비중 표."""
    return pd.DataFrame(0.0, index=ind.px.index, columns=ind.px.columns)


def _fill_cash(w: pd.DataFrame) -> pd.DataFrame:
    """남는 비중을 현금(CASH)에 넣는다 (지표가 아직 없는 날은 전부 현금)."""
    w = w.fillna(0.0)
    w[CASH] = w[CASH] + (1 - w.sum(axis=1)).clip(lower=0)
    return w


def _vol_target(ind: Ind, w: pd.DataFrame, target: float, n: int = 60) -> pd.DataFrame:
    """포트폴리오 예상 변동성이 target(%) 을 넘으면 위험자산 비중을 줄이고 현금으로 (레버리지 없음).

    Args:
        ind: 지표 묶음 (공분산 캐시).
        w: 목표 비중 (행 합 1).
        target: 연환산 변동성 목표(%).
        n: 공분산 계산 일수.

    Returns:
        위험자산을 같은 비율로 줄이고 남는 비중을 현금에 넣은 비중. 공분산이 아직 없는 날은 전부 현금.
    """
    risky = [c for c in w.columns if c != CASH]
    cov = ind.cov(risky, n)
    x = w[risky].values
    pv = np.sqrt(np.clip(np.einsum("ti,tij,tj->t", x, cov, x), 0, None)) * 100
    scale = np.where(np.isnan(pv), 0.0, np.minimum(1.0, target / np.where(pv > 0, pv, np.inf)))
    out = pd.DataFrame(x * scale[:, None], index=w.index, columns=risky)
    out[CASH] = 0.0
    return _fill_cash(out[list(w.columns)])


def s_hold(ind: Ind, p: str) -> pd.DataFrame:
    """기준선: 한 종목 100% 보유."""
    w = _frame(ind)
    w[p] = 1.0
    return w


def s_static(ind: Ind, p: str) -> pd.DataFrame:
    """고정 비중 'e:b:g' = 주식(3종 균등) e%, 채권(2종 균등) b%, 금 g%, 나머지 현금."""
    e, b, g = (float(x) / 100 for x in p.split(":"))
    w = _frame(ind)
    w[EQUITIES] = e / len(EQUITIES)
    w[BONDS] = b / len(BONDS)
    w[GOLD] = g
    return _fill_cash(w)


def s_trend(ind: Ind, p: str) -> pd.DataFrame:
    """추세 필터 'N:e' = 주식 3종 각 e/3 % 를 N일 이동평균 위일 때만 보유, 채권은 (1-e) 를 N일 이평 위일 때만."""
    n, e = int(p.split(":")[0]), float(p.split(":")[1]) / 100
    ma = ind.ma(n)
    above = (ind.px > ma).astype(float).where(ma.notna())
    w = _frame(ind)
    w[EQUITIES] = above[EQUITIES] * e / len(EQUITIES)
    w[BONDS] = above[BONDS] * (1 - e) / len(BONDS)
    return _fill_cash(w)


def s_trend_vt(ind: Ind, p: str) -> pd.DataFrame:
    """추세 필터 + 변동성 목표 'N:e:σ' = s_trend(N:e) 를 포트폴리오 변동성 σ% 로 축소.

    2026-10-07 첫 평가 뒤 추가한 가족(추세 필터·변동성 목표가 각각 유망) - 사후 추가라 다중검정에 유의.
    """
    n, e, sigma = p.split(":")
    return _vol_target(ind, s_trend(ind, f"{n}:{e}"), float(sigma))


def s_trend_gold_vt(ind: Ind, p: str) -> pd.DataFrame:
    """추세(금 포함) + 변동성 목표 'N:v:σ' = 주식 3종·금을 각 1/4 씩 N일 이평 위일 때만, v일 공분산으로 σ% 목표.

    2026-10-07 2차 연구에서 추가(사후): 금을 넣으면 연 수익은 약 0.8%p 줄고 낙폭은 약 2.5%p 줄며,
    편도 비용 0.10% 에서도 낙폭 -13% 안쪽을 유지했다.
    """
    n, voln, sigma = p.split(":")
    cols = EQUITIES + [GOLD]
    ma = ind.ma(int(n))[cols]
    above = (ind.px[cols] > ma).astype(float).where(ma.notna())
    w = _frame(ind)
    w[cols] = above / len(cols)
    return _vol_target(ind, _fill_cash(w), float(sigma), int(voln))


def s_alloc(ind: Ind, p: str) -> pd.DataFrame:
    """운영 자산배분 로직 'mode:cov:σ' = strategies/allocation.target_weights (주식 3종 + 금, 남는 비중은 CASH).

    2026-10-21 운영 전략(alloc) 채택 판단용: composite(이평 60/120/200 + 3/6/12개월 모멘텀 6개 신호 평균) 와
    ma120(= s_trend_gold_vt 120:v:σ 와 같은 비중 - 테스트로 고정)을 같은 코드로 비교한다.
    2026-11-20 rotation(월말 상위 2 · 항상 투자) 추가: 이 모드는 공분산·σ 를 쓰지 않으므로 'rotation:20:12'
    의 뒤 두 값은 자리만 채운다(무시).
    """
    mode, cov, sigma = p.split(":")
    cols = EQUITIES + [GOLD]
    if mode == "rotation":
        cov, sigma = "20", "12"  # 쓰지 않는 값 - 검사만 통과시킨다
    w = target_weights(ind.px, AllocParams(assets=tuple(cols), signal=mode, cov_days=int(cov), vol_target=float(sigma)))
    out = _frame(ind)
    out[cols] = w[cols]
    return _fill_cash(out)


def s_dual(ind: Ind, p: str) -> pd.DataFrame:
    """듀얼 모멘텀 'L' = 주식 3종 중 L일 수익 1위가 현금보다 좋으면 그것, 아니면 채권·현금 중 L일 수익 1위."""
    m = ind.mom(int(p))
    ok = m.notna().all(axis=1).values
    eq, safe = m[EQUITIES].fillna(0.0).values, m[BONDS + [CASH]].fillna(0.0).values
    best, alt = eq.argmax(axis=1), safe.argmax(axis=1)  # 동률은 앞 종목 (idxmax 와 같음)
    use_eq = ok & (eq[np.arange(len(m)), best] > m[CASH].values)
    w = _frame(ind)
    for j, c in enumerate(EQUITIES):
        w.loc[use_eq & (best == j), c] = 1.0
    for j, c in enumerate(BONDS + [CASH]):
        w.loc[ok & ~use_eq & (alt == j), c] = 1.0
    return _fill_cash(w)


def s_rp(ind: Ind, p: str) -> pd.DataFrame:
    """위험 균형 + 변동성 목표 'σ' = 위험자산 6종을 60일 변동성 역수 비중, 포트폴리오 변동성 σ% 로 축소."""
    risky = EQUITIES + BONDS + [GOLD, DOLLAR]
    inv = 1 / ind.vol(60)[risky]
    w = _frame(ind)
    w[risky] = inv.div(inv.sum(axis=1), axis=0)
    return _vol_target(ind, _fill_cash(w), float(p))


def s_momvt(ind: Ind, p: str) -> pd.DataFrame:
    """모멘텀 + 추세 + 변동성 목표 'L:k:σ' = 위험자산 6종 중 L일 수익이 현금보다 높은 상위 k개를
    변동성 역수 비중으로, 포트폴리오 변동성 σ% 로 축소."""
    n, k, sigma = int(p.split(":")[0]), int(p.split(":")[1]), float(p.split(":")[2])
    risky = EQUITIES + BONDS + [GOLD, DOLLAR]
    m, v = ind.mom(n), ind.vol(60)[risky]
    ready = (m.notna().all(axis=1) & v.notna().all(axis=1)).values
    mr = m[risky].where(m[risky].gt(m[CASH], axis=0))  # 현금보다 나은 것만
    chosen = mr.rank(axis=1, ascending=False, method="first") <= k  # 상위 k (동률은 앞 종목 - nlargest 와 같음)
    inv = (1 / v).where(chosen & ready[:, None])
    w = _frame(ind)
    w[risky] = inv.div(inv.sum(axis=1), axis=0)
    return _vol_target(ind, _fill_cash(w), sigma)


@dataclass(frozen=True)
class Family:
    """전략 가족 = 함수 + 파라미터 격자 (데이터를 보기 전에 정한 것)."""

    name: str
    fn: Callable[[Ind, str], pd.DataFrame]
    params: List[str]
    benchmark: bool = False


FAMILIES = [
    Family("보유: KODEX 200", s_hold, ["069500"], True),
    Family("보유: 미국S&P500(H)", s_hold, ["143850"], True),
    Family("고정 비중(주식:채권:금)", s_static, ["60:40:0", "40:40:20", "30:50:20"]),
    Family("추세 필터(이평일:주식%)", s_trend, [f"{n}:{e}" for n, e in itertools.product([120, 200], [60, 80])]),
    Family("추세+변동성 목표(이평일:주식%:σ%)", s_trend_vt,
           [f"{n}:{e}:{s}" for n, e, s in itertools.product([120, 200], [80, 100], [8, 10, 12])]),
    Family("추세(금 포함)+변동성 목표(이평일:변동성일:σ%)", s_trend_gold_vt,
           [f"{n}:{v}:12" for n, v in itertools.product([90, 120, 150], [20, 60])]),
    # 운영 alloc 전략 채택 판단 (2026-10-21, 사전 지정 3개) - 연구 뒤 추가한 가족이라 다중검정에 유의
    Family("운영 자산배분(신호:공분산일:σ%)", s_alloc, ["composite:20:12", "composite:60:12", "ma120:20:12"]),
    # 운영 rotation 모드 (2026-11-20) - 기존 가족 목록은 그대로 두고 따로 등록
    Family("운영 추세 순환(상위 2·월말)", s_alloc, ["rotation:20:12"]),
    Family("듀얼 모멘텀(일)", s_dual, ["63", "126", "252"]),
    Family("위험 균형+변동성 목표(σ%)", s_rp, ["6", "8", "10"]),
    Family("모멘텀+변동성 목표(일:개수:σ%)", s_momvt,
           [f"{n}:{k}:{s}" for n, k, s in itertools.product([63, 126, 252], [2, 3], [8, 10, 12])]),
]


# ---------------------------------------------------------------------------- 시뮬레이션·지표


def simulate(target: pd.DataFrame, ret: pd.DataFrame, band: float, cost: float) -> Tuple[pd.Series, float]:
    """목표 비중을 하루 늦게 따라가는 포트폴리오의 일별 수익(비용 차감)과 연평균 회전율.

    Args:
        target: 날짜 × 종목 목표 비중 (그날 종가 기준 결정).
        ret: 날짜 × 종목 일간 수익률.
        band: 이 %p 이상 어긋난 종목이 있을 때만 다시 맞춤.
        cost: 편도 비용(%) - 거래 금액 기준.

    Returns:
        (일별 수익 Series, 연평균 회전율(편도, 배)).
    """
    tgt = target.shift(1).values  # 어제 결정 → 오늘 종가 주문
    r = ret.fillna(0.0).values
    w = np.zeros(r.shape[1])
    w[list(target.columns).index(CASH)] = 1.0
    out, turnover = np.zeros(len(r)), 0.0
    for i in range(len(r)):
        gross = float(w @ r[i])
        w = w * (1 + r[i]) / (1 + gross)
        day = gross
        if not np.isnan(tgt[i]).any() and np.abs(w - tgt[i]).max() * 100 > band:
            traded = float(np.abs(w - tgt[i]).sum())
            turnover += traded / 2
            day -= traded * cost / 100
            w = tgt[i].copy()
        out[i] = day
    years = max(len(r) / DAYS_PER_YEAR, 1e-9)
    return pd.Series(out, index=target.index), turnover / years


def simulate_shares(target: pd.DataFrame, px: pd.DataFrame, budget: float, band: float, cost: float,
                    risky: List[str]) -> Tuple[pd.Series, float, int]:
    """정수 주식으로 목표를 하루 늦게 따라가는 포트폴리오 (운영 실행기와 같은 반올림·재조정 규칙).

    매일 종가에 그날 자산(예수금 + 보유 평가)을 예산으로 어제 목표 비중을 `target_shares` 로 반올림하고,
    `rebalance_orders`(반올림 목표 기준 폭)가 낸 주문을 그 종가에 체결한다. 남는 돈은 예수금(수익 0) - 연구 CASH 열은 무시.

    Args:
        target: 날짜 × 종목 목표 비중 (risky 열 사용).
        px: 날짜 × 종가.
        budget: 시작 예산(원).
        band: 재조정 폭(%p).
        cost: 편도 비용(%).
        risky: 위험자산 코드.

    Returns:
        (일별 수익 Series, 연평균 편도 회전율(배), 거래한 날 수).
    """
    tgt = target.shift(1)
    cash, held = float(budget), {c: 0 for c in risky}
    prev_eq, out, traded, days = float(budget), [], 0.0, 0
    for t in px.index:
        prices = {c: float(px.at[t, c]) for c in risky}
        eq = cash + sum(held[c] * prices[c] for c in risky)
        row = tgt.loc[t, risky]
        if not row.isna().any():
            shares = target_shares({c: float(row[c]) for c in risky}, prices, eq)
            orders = rebalance_orders(held, prices, shares, eq, band, risky)
            days += bool(orders)
            for o in orders:
                amt = o.qty * prices[o.code]
                traded += amt / eq
                if o.side == "SELL":
                    held[o.code] -= o.qty
                    cash += amt * (1 - cost / 100)
                else:
                    held[o.code] += o.qty
                    cash -= amt * (1 + cost / 100)
        after = cash + sum(held[c] * prices[c] for c in risky)
        out.append(after / prev_eq - 1)
        prev_eq = after
    years = max(len(px) / DAYS_PER_YEAR, 1e-9)
    return pd.Series(out, index=px.index), traded / 2 / years, days


def share_table(px: pd.DataFrame, budget: float, band: float, cost: float, warmup: int = 260) -> pd.DataFrame:
    """운영 자산배분 가족(s_alloc)의 각 설정을 연속 비중과 정수 주식(예산 budget)으로 비교한 표.

    기간은 워크포워드 검증과 같은 구간(지표 준비 + 학습 TRAIN_MIN_YEARS 년 뒤 첫 1월부터)이다.

    Args:
        px: load_prices 결과.
        budget: 예산(원).
        band: 재조정 폭(%p).
        cost: 편도 비용(%).
        warmup: 지표 준비 일수.

    Returns:
        설정·연속(연수익·낙폭)·정수(연수익·낙폭·거래일/년) 표.
    """
    ind = Ind(px, px.pct_change())
    start = px.index[min(warmup, len(px) - 1)] + pd.DateOffset(years=TRAIN_MIN_YEARS)
    oos = pd.Timestamp(year=start.year + (start.month > 1 or start.day > 1), month=1, day=1)
    rows = []
    for fam in FAMILIES:
        if fam.fn is not s_alloc:
            continue
        for p in fam.params:
            t = s_alloc(ind, p)
            rc, _ = simulate(t, ind.ret, band, cost)
            rs, turn, days = simulate_shares(t, px, budget, band, cost, EQUITIES + [GOLD])
            mc, ms = metrics(rc[rc.index >= oos]), metrics(rs[rs.index >= oos])
            rows.append({"설정": p, "연속 연수익%": mc["cagr"], "연속 낙폭%": mc["mdd"], "정수 연수익%": ms["cagr"],
                         "정수 낙폭%": ms["mdd"], "정수 회전율/년": round(turn, 1),
                         "정수 거래일/년": round(days / (len(px) / DAYS_PER_YEAR), 1)})
    return pd.DataFrame(rows)


def metrics(r: pd.Series) -> Dict[str, float]:
    """연 수익(%)·변동성(%)·최대 낙폭(%)·샤프(무위험 0)."""
    if len(r) == 0:
        return {"cagr": 0.0, "vol": 0.0, "mdd": 0.0, "sharpe": 0.0}
    eq = (1 + r).cumprod()
    years = len(r) / DAYS_PER_YEAR
    cagr = (eq.iloc[-1] ** (1 / years) - 1) * 100
    vol = r.std() * math.sqrt(DAYS_PER_YEAR) * 100
    mdd = float((eq / eq.cummax().clip(lower=1.0) - 1).min() * 100)  # 시작 자산(1)도 고점 - 첫날 손실 포함
    return {"cagr": round(cagr, 2), "vol": round(vol, 2), "mdd": round(mdd, 2),
            "sharpe": round(cagr / vol, 2) if vol else 0.0}


def pick(results: Dict[str, pd.Series], lo: pd.Timestamp, hi: pd.Timestamp, max_dd: float) -> str:
    """학습 구간에서 파라미터를 고른다.

    Args:
        results: 파라미터 → 일별 수익 (각 파라미터를 처음부터 따로 돌린 것).
        lo: 학습 시작(포함).
        hi: 학습 끝(제외).
        max_dd: 낙폭 한도(%, 양수).

    Returns:
        학습 구간 낙폭이 -max_dd 이상인 것 중 연 수익 최대, 하나도 없으면 낙폭이 가장 작은 것.
    """
    stats = {p: metrics(s[(s.index >= lo) & (s.index < hi)]) for p, s in results.items()}
    ok = [p for p, m in stats.items() if m["mdd"] >= -max_dd]
    if ok:
        return max(ok, key=lambda p: stats[p]["cagr"])
    return max(stats, key=lambda p: stats[p]["mdd"])


def walk_forward(results: Dict[str, pd.Series], targets: Dict[str, pd.DataFrame], ret: pd.DataFrame,
                 start: pd.Timestamp, max_dd: float, band: float,
                 cost: float) -> Tuple[pd.Series, Dict[int, str], float]:
    """해마다 그 전 전체(확장 창)로 파라미터를 골라 그해 목표 비중으로 쓰고, 이어 붙인 목표를 한 번에 시뮬레이션한다.

    첫 검증 연도는 1월 1일이 start + TRAIN_MIN_YEARS 이후인 해 (학습이 항상 최소 기간 이상).
    설정이 바뀌는 해에는 포지션을 그대로 이어 받아 다시 맞추므로 그 매매 비용이 들어간다. 첫 검증일은 현금에서 시작.

    Args:
        results: 파라미터 → 일별 수익 (학습 구간 평가용).
        targets: 파라미터 → 목표 비중.
        ret: 일간 수익률.
        start: 데이터(지표 준비 후) 시작일.
        max_dd: 낙폭 한도(%, 양수).
        band: 재조정 폭(%p).
        cost: 편도 비용(%).

    Returns:
        (검증 구간 일별 수익, {연도: 고른 파라미터}, 검증 구간 연평균 회전율).
    """
    any_s = next(iter(results.values()))
    first = start + pd.DateOffset(years=TRAIN_MIN_YEARS)
    years = sorted({t.year for t in any_s.index if pd.Timestamp(year=t.year, month=1, day=1) >= first})
    if not years:
        return pd.Series(dtype=float), {}, 0.0
    picks = {y: pick(results, start, pd.Timestamp(year=y, month=1, day=1), max_dd) for y in years}
    oos_idx = any_s.index[any_s.index.year >= years[0]]
    # simulate 는 목표를 하루 늦게 쓰므로, 검증 전날(학습 마지막 날)의 첫해 목표부터 넣는다
    lead = ret.index[ret.index.get_loc(oos_idx[0]) - 1]
    rows = [targets[picks[years[0]]].loc[[lead]]]
    rows += [targets[picks[y]].loc[oos_idx[oos_idx.year == y]] for y in years]
    stitched = pd.concat(rows)
    r, turnover = simulate(stitched, ret.loc[stitched.index], band, cost)
    return r.iloc[1:], picks, turnover


def evaluate(px: pd.DataFrame, max_dd: float, band: float, cost: float,
             warmup: int = 260) -> Tuple[pd.DataFrame, Dict[str, Dict[int, str]]]:
    """모든 가족을 시뮬레이션·워크포워드 평가한다.

    Args:
        px: load_prices 결과.
        max_dd: 낙폭 한도(%).
        band: 재조정 폭(%p).
        cost: 편도 비용(%).
        warmup: 지표 준비 일수 (이 이후부터 성과를 센다).

    Returns:
        (가족별 검증 성과 표, {가족: {연도: 파라미터}}). 회전율은 검증 구간(설정 전환 포함)의 연평균 편도.
    """
    ind = Ind(px, px.pct_change())
    start = px.index[min(warmup, len(px) - 1)]
    rows, all_picks = [], {}
    for fam in FAMILIES:
        results, targets = {}, {}
        for p in fam.params:
            targets[p] = fam.fn(ind, p)
            r, _ = simulate(targets[p], ind.ret, band, cost)
            results[p] = r[r.index >= start]
        oos, picks, turnover = walk_forward(results, targets, ind.ret, start, max_dd, band, cost)
        all_picks[fam.name] = picks
        m = metrics(oos)
        last = list(picks.values())[-1] if picks else ""
        yearly = (1 + oos).groupby(oos.index.year).prod() - 1 if len(oos) else pd.Series(dtype=float)
        rows.append({"전략": fam.name, "연수익%": m["cagr"], "변동성%": m["vol"], "최대낙폭%": m["mdd"],
                     "샤프": m["sharpe"], "한도내": m["mdd"] >= -max_dd, "최악연도%": round(yearly.min() * 100, 1)
                     if len(yearly) else None, "회전율/년": round(turnover, 1), "최근선택": last})
    return pd.DataFrame(rows), all_picks


def main(argv: Optional[List[str]] = None) -> None:
    """CLI 진입점: 일봉을 읽어 가족별 검증 성과 표와 연도별 선택 파라미터를 출력한다.

    Args:
        argv: 인자 목록 (None 이면 sys.argv).
    """
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--daily", default=str(ROOT / "logs" / "daily"), help="일봉 폴더")
    ap.add_argument("--max-dd", type=float, default=15.0, help="최대 낙폭 한도(%%)")
    ap.add_argument("--band", type=float, default=5.0, help="재조정 폭(%%p)")
    ap.add_argument("--cost", type=float, default=0.05, help="편도 비용(%%, 수수료+스프레드)")
    ap.add_argument("--budget", type=float, default=0.0,
                    help="예산(원) - 주면 운영 자산배분 가족을 정수 주식으로도 시뮬레이션해 비교")
    args = ap.parse_args(argv)
    sys.stdout.reconfigure(encoding="utf-8")
    px = load_prices(args.daily)
    table, picks = evaluate(px, args.max_dd, args.band, args.cost)
    print(f"{px.shape[1]}종목 · {px.index[0]:%Y-%m-%d} ~ {px.index[-1]:%Y-%m-%d}, 낙폭 한도 -{args.max_dd}%, "
          f"재조정 {args.band}%p, 편도 비용 {args.cost}%, 검증 = 연도별 워크포워드(학습 {TRAIN_MIN_YEARS}년 이상)")
    with pd.option_context("display.width", 250, "display.max_columns", 20):
        print(table.to_string(index=False))
    print("\n연도별 선택 파라미터")
    for name, p in picks.items():
        if len(set(p.values())) > 1:
            print(f"  {name}: " + " ".join(f"{y}:{v}" for y, v in p.items()))
    if args.budget > 0:
        print(f"\n정수 주식 (예산 {args.budget:,.0f}원, 예수금 0% - 검증 구간, 고정 설정)")
        with pd.option_context("display.width", 250, "display.max_columns", 20):
            print(share_table(px, args.budget, args.band, args.cost).to_string(index=False))


if __name__ == "__main__":
    main()
