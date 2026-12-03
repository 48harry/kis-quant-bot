"""
스윙 연구 - 자산배분이 비운 현금으로 며칠 보유 매매 (스펙 docs/superpowers/specs/2026-11-16-swing-research-design.md)

    python scripts/research_swing.py --dev                      # 개발 구간(~2020-12-30)만 - 자료를 읽은 직후 자른다
    python scripts/research_swing.py --verdict                  # 잠근 판정 구간 한 번 (동결 후보·실행 기록 필요)

KIS API 호출 없음. 입력은 logs/daily/<코드>.csv 일봉(scripts/fetch_daily.py). 자산배분 다리는
scripts/research_allocation.py 의 운영 로직(s_alloc "ma120:20:12")·simulate 규칙을 그대로 쓴다.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from scripts import research_allocation as ra  # noqa: E402
from scripts.research_intraday import append_run, file_sha256, git_head, read_runs, uncommitted  # noqa: E402
from scripts.swing_rules import Candidate, Signals, build_signals, load_candidate  # noqa: E402
from strategy_builder.strategies.allocation import scores  # noqa: E402

# -- 고정 값 (스펙 §2~§5 - 개발이 바꾸지 못함) ----------------------------------------------------------

DEV_END = "2020-12-30"
LOCKED_START = "2021-01-04"
DATA_END = "2026-10-16"
DAYS_PER_YEAR = 245

ALLOC_PARAM = "ma120:20:12"
ALLOC_BAND = 5.0  # 재조정 폭 %p
ALLOC_COST = 0.05  # 자산배분 편도 비용 %
ALLOC_COV_DAYS = 20
RISKY: Tuple[str, ...] = ("069500", "143850", "133690", "132030")  # 자산배분 위험자산 (주식 3 + 금)

REF = "069500"  # 코스피200 - 롱 대상이자 하락장 판단 기준
INVERSE = "114800"  # KODEX 인버스 (1배)
INV_MA_DAYS = 120
SECTOR_CODES: Tuple[str, ...] = ()  # 업종 ETF 6개 - 운영 단계 A(swing_pool select) 뒤 채워 커밋한다
MAX_HOLD_DAYS = 10
MAX_SLOTS = 4
MAX_FREE_PARAMS = 8

COMMISSION_PCT = 0.015  # 편도 수수료 %
HALF_SPREAD_PCT = {REF: 0.01, INVERSE: 0.01}  # 반 스프레드 %
SECTOR_HALF_SPREAD_PCT = 0.05  # 업종 ETF 반 스프레드 % (과거 모름 - 보수)
STRESS_SLIP_PCT = 0.02  # 스트레스 미끄러짐 % (편도)
INVERSE_TAX = 0.154  # 114800 왕복 이익의 15.4% (손실 상계 없음 - 보수 가정)

MIN_TRADES_PER_YEAR = 50
T_MIN = 1.65
MDD_FLOOR_PCT = -15.0

DEFAULT_DAILY = ROOT / "logs" / "daily"
OHLCV = ["open", "high", "low", "close", "volume"]

# -- 실행 기록 (스펙 §5 실행 지킴) --
RUNS_LOG = ROOT / "logs" / "research" / "swing-runs.jsonl"
CANDIDATE_PATH = ROOT / "scripts" / "swing_candidate.json"
RESEARCH_LOG = ROOT / "docs" / "research-log.md"
SPEC_PATH = ROOT / "docs" / "superpowers" / "specs" / "2026-11-16-swing-research-design.md"
RULES_PATH = ROOT / "scripts" / "swing_rules.py"
GUARDED_PATHS = (Path(__file__).resolve(), RULES_PATH, ROOT / "scripts" / "swing_pool.py", CANDIDATE_PATH, SPEC_PATH,
                 ROOT / "tests" / "test_research_swing.py", ROOT / "tests" / "test_swing_rules.py")
NOTES = [
    "1일 지연 변형(V5)은 신호 진입·청산·국면만 하루 미룬다 - max_hold 와 forced 는 그날 처리한다(스펙 §3-2 레버리지 없음이 "
    "§3-4 보다 우선, 계획 Task 4 해석).",
    "강제 청산 날 종가가 없는 자리는 건너뛰고 다음으로 오래된 자리를 판다. 마지막 날 종가가 없으면 마지막으로 본 가격으로 닫는다.",
    "개발 구간 시작 = 120일선 점수와 20일 공분산이 준비된 첫날 (계획 Task 2 해석).",
]


# -- 자료 ---------------------------------------------------------------------------------------------


def _read_cut(daily_dir: Path, code: str, end: str) -> pd.DataFrame:
    """<코드>.csv 를 읽고 end 뒤 행을 곧바로 버린다 (날짜 인덱스, 오름차순).

    Raises:
        SystemExit: 파일이 없을 때.
    """
    path = os.path.join(str(daily_dir), f"{code}.csv")
    if not os.path.exists(path):
        raise SystemExit(f"일봉 파일이 없습니다: {path} (scripts/fetch_daily.py 로 받기)")
    d = pd.read_csv(path, dtype={"date": str})
    d.index = pd.to_datetime(d["date"], format="%Y%m%d")
    d = d[d.index <= pd.Timestamp(end)].sort_index()
    return d


def load_ohlcv(daily_dir: Path, codes: Sequence[str], end: str) -> Dict[str, pd.DataFrame]:
    """스윙 종목 일봉 (end 뒤 행은 읽은 직후 버림).

    Args:
        daily_dir: <코드>.csv 폴더.
        codes: 종목코드.
        end: 마지막 날 (YYYY-MM-DD, 포함).

    Returns:
        코드 → 날짜 인덱스 open·high·low·close·volume (float).
    """
    return {c: _read_cut(daily_dir, c, end)[OHLCV].astype(float) for c in codes}


def load_alloc_px(daily_dir: Path, end: str) -> pd.DataFrame:
    """자산배분 다리 종가 표 = research_allocation.load_prices 와 같은 규칙을 end 로 자른 자료에 적용.

    end 뒤 행을 먼저 버려 그 행이 앞 채우기·결측 경고에 끼어들지 않게 한다.

    Args:
        daily_dir: <코드>.csv 폴더.
        end: 마지막 날 (포함).

    Returns:
        날짜 × UNIVERSE 종가 (모든 종목이 상장된 날부터, 빈 날은 앞 값으로 최대 5일).
    """
    cols = {c: _read_cut(daily_dir, c, end)["close"].astype(float) for c in ra.UNIVERSE}
    px = pd.DataFrame(cols).sort_index().ffill(limit=5)
    common = max(s.index[0] for s in cols.values())
    gaps = px[(px.index >= common) & px.isna().any(axis=1)]
    if len(gaps):
        print(f"경고: 공통 시작일 뒤 {len(gaps)}일을 버림 - 일봉을 다시 받으세요", file=sys.stderr)
    return px.dropna()


# -- 자산배분 다리 --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class AllocLeg:
    """자산배분 다리 (모든 비중·수익은 포트폴리오 총자산 대비).

    Attributes:
        base_ret: 기준선 일수익 (자산배분 + 남는 비중 153130, 비용 차감) - research_allocation.simulate 와 같음.
        risky_ret: 위험자산 몫 일수익 = Σ 위험 비중(t−1) × 수익(t) − 그날 자산배분 비용 전부.
        risky_w: 그날 종가(재조정 뒤) 실제 위험 비중 합 - 빈 현금 = 1 − 이 값.
        start: 개발 구간 시작 = 120일선 점수와 20일 공분산이 모두 준비된 첫날.
    """

    base_ret: pd.Series
    risky_ret: pd.Series
    risky_w: pd.Series
    start: pd.Timestamp


def alloc_leg(px: pd.DataFrame) -> AllocLeg:
    """운영 자산배분(ma120:20:12)을 research_allocation.simulate 규칙(어제 결정 → 오늘 종가, 폭 5%p, 편도 0.05%)으로
    따라가며 날마다의 실제 비중을 기록한다.

    Args:
        px: load_alloc_px 결과 (UNIVERSE 열).

    Returns:
        AllocLeg.
    """
    ind = ra.Ind(px, px.pct_change())
    target = ra.s_alloc(ind, ALLOC_PARAM)
    cols = list(target.columns)
    risky_idx = [cols.index(c) for c in RISKY]
    tgt = target.shift(1).values
    r = ind.ret.fillna(0.0).values
    w = np.zeros(r.shape[1])
    w[cols.index(ra.CASH)] = 1.0
    n = len(r)
    base, risky, risky_w = np.zeros(n), np.zeros(n), np.zeros(n)
    for i in range(n):
        gross = float(w @ r[i])
        risky_part = float(w[risky_idx] @ r[i][risky_idx])
        w = w * (1 + r[i]) / (1 + gross)
        cost = 0.0
        if not np.isnan(tgt[i]).any() and np.abs(w - tgt[i]).max() * 100 > ALLOC_BAND:
            cost = float(np.abs(w - tgt[i]).sum()) * ALLOC_COST / 100
            w = tgt[i].copy()
        base[i] = gross - cost
        risky[i] = risky_part - cost
        risky_w[i] = float(w[risky_idx].sum())
    ready = scores(px[list(RISKY)], "ma120").dropna().index
    start = max(ready[0], px.index[ALLOC_COV_DAYS])
    idx = target.index
    return AllocLeg(pd.Series(base, index=idx), pd.Series(risky, index=idx), pd.Series(risky_w, index=idx), start)


# -- 스윙 다리 (스펙 §3-2~§3-4) --------------------------------------------------------------------------

EPS = 1e-12


@dataclass(frozen=True)
class Costs:
    """스윙 비용 모형 (편도 %, tax=False 는 참고 출력 '세금 0' 용 - 판정은 언제나 세금 있음)."""

    stress: bool = False
    tax: bool = True

    def side_pct(self, code: str) -> float:
        """편도 비용 % = 수수료 + 반 스프레드 (스트레스면 반 스프레드 2배 + 미끄러짐)."""
        h = HALF_SPREAD_PCT.get(code, SECTOR_HALF_SPREAD_PCT)
        return COMMISSION_PCT + (2 * h + STRESS_SLIP_PCT if self.stress else h)


@dataclass
class SwingTrade:
    """스윙 왕복 한 건 (weight = 진입 때 총자산 대비 비중, reason = signal / max_hold / forced / end)."""

    code: str
    entry: pd.Timestamp
    exit: pd.Timestamp
    weight: float
    entry_px: float
    exit_px: float
    reason: str


@dataclass(frozen=True)
class Combined:
    """결합 시뮬레이션 결과 (ret = 위험 다리 수익 + swing_pnl, 날마다)."""

    ret: pd.Series
    swing_pnl: pd.Series
    trades: List[SwingTrade]


@dataclass
class _Pos:
    """보유 중인 스윙 자리 (w = 지금 총자산 대비 비중, held = 진입 뒤 지난 거래일 수)."""

    code: str
    entry: pd.Timestamp
    entry_px: float
    last_px: float
    w: float
    entry_w: float
    held: int = 0


def _regime_ok(regime: str, above: bool, below: bool) -> bool:
    """롱 국면 조건 (all / up = REF ≥ 120일선 / down = REF < 120일선, 이평 준비 전은 up·down 모두 아님)."""
    return regime == "all" or (regime == "up" and above) or (regime == "down" and below)


def simulate_combined(leg: AllocLeg, close: pd.DataFrame, sig: Signals, cand: Candidate, costs: Costs,
                      delay: bool = False) -> Combined:
    """자산배분 다리 + 빈 현금 스윙 다리를 날마다 종가로 따라간다 (스펙 §3).

    순서(그날 종가): 1) 보유 자리 수익·비중 갱신 → 2) 청산(max_hold → 신호 → 빈 현금보다 많으면 오래된 자리부터 forced)
    → 3) 진입(세기 내림차순·코드 오름차순, 롱 국면·인버스 하락장·069500/114800 동시 보유 금지, 자리 = min(빈 현금/자리 수,
    남은 빈 현금)) → 4) 비용·세금 → 5) 마지막 날 남은 자리 end. 종가가 빈 종목은 그날 사고팔지 않는다.
    delay 면 신호(진입·청산·국면)는 하루 전 값을 쓴다 - max_hold·forced 는 미루지 않는다(레버리지 없음이 우선).

    Args:
        leg: 자산배분 다리 (risky_ret·risky_w 로 빈 현금 = 1 − risky_w).
        close: 스윙 종목과 REF 종가 (빈 날 NaN).
        sig: 진입 세기·청산 신호 (열 = 롱 종목 + INVERSE).
        cand: 후보 (slots·long_regime·inverse_exit_on_uptrend).
        costs: 비용 모형.
        delay: 1일 지연 변형 (스펙 §3-4).

    Returns:
        Combined.
    """
    idx = leg.risky_ret.index
    close = close.reindex(idx)
    px = {c: close[c].to_numpy(dtype=float) for c in close.columns}
    ref = close[REF]
    ma = ref.rolling(INV_MA_DAYS).mean()
    below, above = (ref < ma).to_numpy(), (ref >= ma).to_numpy()
    entry = {c: v.to_numpy(dtype=float) for c, v in sig.entry.reindex(idx).items()}
    exits = {c: v.to_numpy(dtype=bool) for c, v in sig.exit.reindex(idx, fill_value=False).astype(bool).items()}
    risky_ret = leg.risky_ret.to_numpy(dtype=float)
    cap = (1 - leg.risky_w).to_numpy(dtype=float)
    n = len(idx)
    pnl = np.zeros(n)
    trades: List[SwingTrade] = []
    pos: List[_Pos] = []

    def close_pos(p: _Pos, i: int, price: float, reason: str) -> float:
        """자리를 닫고 그 비용 + 세금(총자산 대비)을 돌려준다."""
        cost = p.w * costs.side_pct(p.code) / 100
        tax = (INVERSE_TAX * max(0.0, p.entry_w * (price / p.entry_px - 1))
               if p.code == INVERSE and costs.tax else 0.0)
        trades.append(SwingTrade(p.code, p.entry, idx[i], p.entry_w, p.entry_px, price, reason))
        return cost + tax

    for i in range(n):
        rets = []
        for p in pos:
            c = px[p.code][i]
            rets.append(c / p.last_px - 1 if np.isfinite(c) else 0.0)
            if np.isfinite(c):
                p.last_px = c
        gross = float(sum(p.w * r for p, r in zip(pos, rets, strict=True)))
        total = risky_ret[i] + gross
        for p, r in zip(pos, rets, strict=True):
            p.w = p.w * (1 + r) / (1 + total)
            p.held += 1
        spent = 0.0
        j = i - 1 if delay else i
        keep: List[_Pos] = []
        for p in pos:
            c = px[p.code][i]
            if not np.isfinite(c):
                keep.append(p)
            elif p.held >= MAX_HOLD_DAYS:
                spent += close_pos(p, i, c, "max_hold")
            elif j >= 0 and p.held >= 1 and (bool(exits[p.code][j])
                                             or (p.code == INVERSE and cand.inverse_exit_on_uptrend and above[j])):
                spent += close_pos(p, i, c, "signal")
            else:
                keep.append(p)
        pos = keep
        for p in sorted(pos, key=lambda q: (q.entry, q.code)):
            if sum(q.w for q in pos) <= cap[i] + EPS:
                break
            if np.isfinite(px[p.code][i]):
                spent += close_pos(p, i, px[p.code][i], "forced")
                pos.remove(p)
        if j >= 0:
            ranked = sorted(((float(v[j]), c) for c, v in entry.items() if np.isfinite(v[j])), key=lambda x: (-x[0], x[1]))
            for _, code in ranked:
                held = {p.code for p in pos}
                if len(pos) >= cand.slots:
                    break
                if code in held or not np.isfinite(px[code][i]):
                    continue
                if code == INVERSE and (REF in held or not below[j]):
                    continue
                if code != INVERSE and (not _regime_ok(cand.long_regime, above[j], below[j])
                                        or (code == REF and INVERSE in held)):
                    continue
                size = min(cap[i] / cand.slots, cap[i] - sum(p.w for p in pos))
                if size <= EPS:
                    break
                spent += size * costs.side_pct(code) / 100
                pos.append(_Pos(code, idx[i], px[code][i], px[code][i], size, size))
        if i == n - 1:
            for p in pos:
                price = px[p.code][i] if np.isfinite(px[p.code][i]) else p.last_px
                spent += close_pos(p, i, price, "end")
            pos = []
        pnl[i] = gross - spent
    swing = pd.Series(pnl, index=idx)
    return Combined(pd.Series(risky_ret, index=idx) + swing, swing, trades)


# -- 지표와 판정 (스펙 §5 - 반올림하지 않은 값으로 비교) -------------------------------------------------


def cagr_pct(r: pd.Series) -> float:
    """연복리 수익(%) - 245거래일/년, 반올림 없음 (빈 열이면 0)."""
    if len(r) == 0:
        return 0.0
    return float(((1 + r).prod() ** (DAYS_PER_YEAR / len(r)) - 1) * 100)


def mdd_pct(r: pd.Series) -> float:
    """최대 낙폭(%) - research_allocation.metrics 와 같은 정의(시작 자산 1 도 고점), 반올림 없음 (빈 열이면 0)."""
    if len(r) == 0:
        return 0.0
    eq = (1 + r).cumprod()
    return float((eq / eq.cummax().clip(lower=1.0) - 1).min() * 100)


def t_stat(d: pd.Series) -> float:
    """평균 ÷ (표준편차(ddof=1) ÷ √N) - 값이 2개 미만이거나 표준편차 0 이면 0."""
    if len(d) < 2:
        return 0.0
    sd = float(d.std(ddof=1))
    return float(d.mean() / (sd / np.sqrt(len(d)))) if sd > 0 else 0.0


def criteria(comb: Combined, base: pd.Series, stress: Combined, delayed: Combined, start: pd.Timestamp,
             end: pd.Timestamp) -> Dict[str, Any]:
    """판정 조건 V1~V6 (스펙 §5) - 모든 값은 start ≤ 날짜 ≤ end 창의 일수익으로.

    Args:
        comb: 기본 비용 결합 결과.
        base: 기준선 일수익 (자산배분 + 153130).
        stress: 스트레스 비용 결합 결과 (V4).
        delayed: 1일 지연 결합 결과 (V5).
        start: 창 시작.
        end: 창 끝.

    Returns:
        V1~V6 (bool) 와 값: cagr_comb·cagr_base·t·mdd·trades·trades_per_year·stress_diff·delayed_pnl·years_won·
        years·days.
    """
    def win(s: pd.Series) -> pd.Series:
        """창으로 자름."""
        return s[(s.index >= start) & (s.index <= end)]

    rc, rb = win(comb.ret), win(base)
    n = len(rc)
    cagr_c, cagr_b = cagr_pct(rc), cagr_pct(rb)
    t = t_stat(rc - rb)
    mdd = mdd_pct(rc)
    trades = sum(1 for tr in comb.trades if start <= tr.entry <= end)
    per_year = trades / (n / DAYS_PER_YEAR) if n else 0.0
    stress_diff = cagr_pct(win(stress.ret)) - cagr_b
    delayed_pnl = float(win(delayed.swing_pnl).sum())
    yc = (1 + rc).groupby(rc.index.year).prod()
    yb = (1 + rb).groupby(rb.index.year).prod()
    years, won = len(yc), int((yc > yb).sum())
    return {
        "V1": bool(cagr_c - cagr_b > 0 and t >= T_MIN),
        "V2": bool(mdd > MDD_FLOOR_PCT),
        "V3": bool(per_year >= MIN_TRADES_PER_YEAR),
        "V4": bool(stress_diff > 0),
        "V5": bool(delayed_pnl >= 0),
        "V6": bool(years > 0 and 3 * won >= 2 * years),
        "cagr_comb": cagr_c, "cagr_base": cagr_b, "t": t, "mdd": mdd, "trades": trades, "trades_per_year": per_year,
        "stress_diff": stress_diff, "delayed_pnl": delayed_pnl, "years_won": won, "years": years, "days": n,
    }


def verdict(crit: Mapping[str, Any]) -> str:
    """V1~V6 가 모두 참이면 PASS, 아니면 FAIL."""
    return "PASS" if all(bool(crit[f"V{k}"]) for k in range(1, 7)) else "FAIL"


# -- 실행 (스펙 §4 개발·§5 판정) -------------------------------------------------------------------------


def _side_stats(trades: Sequence[SwingTrade], idx: pd.DatetimeIndex) -> Dict[str, Dict[str, float]]:
    """롱·인버스 따로 거래 수·승률·평균 수익(%)·평균 보유일 (참고 출력)."""
    at = {d: k for k, d in enumerate(idx)}
    out: Dict[str, Dict[str, float]] = {}
    for side, is_inv in (("long", False), ("inverse", True)):
        ts = [t for t in trades if (t.code == INVERSE) == is_inv]
        rets = [t.exit_px / t.entry_px - 1 for t in ts]
        holds = [at[t.exit] - at[t.entry] for t in ts]
        out[side] = {"trades": len(ts), "win_rate": sum(r > 0 for r in rets) / len(ts) if ts else 0.0,
                     "avg_ret_pct": float(np.mean(rets)) * 100 if ts else 0.0,
                     "avg_hold_days": float(np.mean(holds)) if ts else 0.0}
    return out


def evaluate(daily_dir: Path, cand: Candidate, end: str, window: Tuple[Optional[str], str]) -> Dict[str, Any]:
    """자료를 end 로 자른 뒤 기본·스트레스·지연(·세금 0 참고) 시뮬레이션을 돌려 창에서 판정 값을 낸다.

    Args:
        daily_dir: <코드>.csv 폴더.
        cand: 후보.
        end: 자료 마지막 날 (개발 DEV_END, 판정 DATA_END) - 이 뒤 행은 읽은 직후 버린다.
        window: (창 시작 또는 None = 개발 구간 시작, 창 끝).

    Returns:
        {"window": [시작, 끝], "crit": criteria 결과, "verdict": PASS/FAIL, "reference": 참고 값, "notes": 해석 목록}.
    """
    leg = alloc_leg(load_alloc_px(daily_dir, end))
    idx = leg.risky_ret.index
    ohlcv = load_ohlcv(daily_dir, sorted(set(cand.long_codes) | {REF, INVERSE}), end)
    close = pd.DataFrame({c: d["close"] for c, d in ohlcv.items()}).reindex(idx)
    sig = build_signals(ohlcv, cand, idx, REF, INVERSE)
    comb = simulate_combined(leg, close, sig, cand, Costs())
    stress = simulate_combined(leg, close, sig, cand, Costs(stress=True))
    delayed = simulate_combined(leg, close, sig, cand, Costs(), delay=True)
    no_tax = simulate_combined(leg, close, sig, cand, Costs(tax=False))
    start = pd.Timestamp(window[0]) if window[0] else leg.start
    stop = pd.Timestamp(window[1])
    crit = criteria(comb, leg.base_ret, stress, delayed, start, stop)
    w = (idx >= start) & (idx <= stop)
    in_win = [t for t in comb.trades if start <= t.entry <= stop]
    reference = {"no_tax_diff": cagr_pct(no_tax.ret[w]) - crit["cagr_base"],
                 "alloc_cash0_cagr": cagr_pct(leg.risky_ret[w]),
                 "idle_cash_median": float((1 - leg.risky_w[w]).median()) if w.any() else 0.0,
                 "sides": _side_stats(in_win, idx),
                 "reasons": dict(sorted(Counter(t.reason for t in in_win).items()))}
    return {"window": [f"{start:%Y-%m-%d}", f"{stop:%Y-%m-%d}"], "crit": crit, "verdict": verdict(crit),
            "reference": reference, "notes": list(NOTES)}


def render(res: Mapping[str, Any], label: str) -> str:
    """판정 값 표 (날짜는 창 시작·끝만 - 판정 구간 밖 날짜를 내지 않는다)."""
    c, ref = res["crit"], res["reference"]

    def ok(b: bool) -> str:
        """통과 여부 글자."""
        return "통과" if b else "미달"

    lines = [
        f"[{label}] 창 {res['window'][0]} ~ {res['window'][1]} ({c['days']}거래일)",
        f"V1 초과 수익: 연복리 결합 {c['cagr_comb']:.2f}% − 기준선 {c['cagr_base']:.2f}% = "
        f"{c['cagr_comb'] - c['cagr_base']:+.2f}%p, t {c['t']:.2f} (≥ {T_MIN}) → {ok(c['V1'])}",
        f"V2 낙폭: {c['mdd']:.2f}% (> {MDD_FLOOR_PCT}%) → {ok(c['V2'])}",
        f"V3 빈도: 연 {c['trades_per_year']:.1f}회 (거래 {c['trades']}건, ≥ {MIN_TRADES_PER_YEAR}) → {ok(c['V3'])}",
        f"V4 스트레스 비용: 연복리 차이 {c['stress_diff']:+.2f}%p (> 0) → {ok(c['V4'])}",
        f"V5 1일 지연: 스윙 손익 합 {c['delayed_pnl'] * 100:+.2f}% (≥ 0) → {ok(c['V5'])}",
        f"V6 연도: {c['years_won']}/{c['years']}해에서 결합 > 기준선 (2/3 이상) → {ok(c['V6'])}",
        f"참고: 세금 0 연복리 차이 {ref['no_tax_diff']:+.2f}%p · 자산배분+예수금 연복리 {ref['alloc_cash0_cagr']:.2f}% · "
        f"빈 현금 중앙값 {ref['idle_cash_median'] * 100:.0f}%",
    ]
    for side, s in ref["sides"].items():
        lines.append(f"  {side}: {s['trades']}건 · 승률 {s['win_rate'] * 100:.0f}% · 평균 {s['avg_ret_pct']:+.2f}% · "
                     f"평균 보유 {s['avg_hold_days']:.1f}일")
    lines.append(f"  청산 사유: {ref['reasons']}")
    return "\n".join(lines)


def _verdict_refusal(cand_path: Path, rerun: Optional[str]) -> Optional[str]:
    """판정 실행을 거부할 사유 (스펙 §5 실행 지킴) - 돌려도 되면 None."""
    if Path(cand_path).resolve() != Path(CANDIDATE_PATH).resolve():
        return f"판정은 동결 후보 파일 {CANDIDATE_PATH} 로만 돈다 (--candidate 를 빼세요)"
    sha = file_sha256(cand_path)
    if sha not in Path(RESEARCH_LOG).read_text(encoding="utf-8"):
        return f"동결 후보 SHA-256 {sha} 이 research-log 에 없습니다 - 동결 절을 먼저 적고 커밋하세요"
    dirty = uncommitted(GUARDED_PATHS)
    if dirty:
        return "판정 파일이 커밋된 상태에서만 돈다 - 먼저 커밋하세요:\n  " + "\n  ".join(dirty)
    done = [r for r in read_runs(RUNS_LOG) if r.get("event") == "result"]
    has_reason = bool(rerun and rerun.strip())
    if done and not has_reason:
        return (f"판정이 이미 있다 ({done[0].get('ts')}, {done[0].get('verdict')}) - 결과를 바꾸는 버그가 확인되고 사용자가 "
                "허락했을 때만 --rerun \"사유\" 로 다시 돌린다")
    if not done and rerun is not None:
        return "앞선 판정이 없어 다시 돌리기가 아니다 - --rerun 없이 돌린다"
    return None


def main(argv: Optional[List[str]] = None) -> int:
    """CLI 진입점: --dev(기본, 개발 구간만) / --verdict(잠근 판정 구간 한 번).

    Args:
        argv: 명령줄 인자 (None 이면 sys.argv).

    Returns:
        종료 코드 (0 실행함, 2 후보 오류·판정 거부).
    """
    ap = argparse.ArgumentParser(description="스윙 연구 - 개발·판정 (KIS 호출 없음)")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--dev", action="store_true", help="개발 구간(~2020-12-30)만 (기본)")
    mode.add_argument("--verdict", action="store_true", help="잠근 판정 구간 한 번 (동결 후보·실행 기록 필요)")
    ap.add_argument("--rerun", default=None, help="다시 돌리는 사유 (결과를 바꾸는 버그·사용자 허락)")
    ap.add_argument("--candidate", default=None, help=f"후보 JSON (기본 {CANDIDATE_PATH.name})")
    ap.add_argument("--daily", default=str(DEFAULT_DAILY), help="일봉 폴더")
    a = ap.parse_args(argv)
    cand_path = Path(a.candidate) if a.candidate else Path(CANDIDATE_PATH)
    try:
        cand = load_candidate(cand_path, (REF, *SECTOR_CODES), MAX_SLOTS, MAX_FREE_PARAMS)
    except (OSError, ValueError) as e:
        print(f"후보를 읽지 못함: {e}")
        return 2
    if not a.verdict:
        res = evaluate(Path(a.daily), cand, DEV_END, (None, DEV_END))
        print(render(res, "개발"))
        print(f"개발 구간 조건: {res['verdict']} (판정이 아님 - 통과해야 동결 후보가 된다)")
        return 0
    why = _verdict_refusal(cand_path, a.rerun)
    if why:
        print(why)
        return 2
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    run = {"ts": stamp, "head": git_head(), "candidate_sha": file_sha256(cand_path),
           "script_sha": file_sha256(Path(__file__)), "rules_sha": file_sha256(RULES_PATH),
           "python": platform.python_version(), "numpy": np.__version__, "pandas": pd.__version__, "rerun": a.rerun}
    append_run(RUNS_LOG, {**run, "event": "start"})
    res = evaluate(Path(a.daily), cand, DATA_END, (LOCKED_START, DATA_END))
    out = Path(RUNS_LOG).parent / f"swing-verdict-{stamp}.json"
    k = 1
    while out.exists():
        k += 1
        out = Path(RUNS_LOG).parent / f"swing-verdict-{stamp}-{k}.json"
    out.write_text(json.dumps(res, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    append_run(RUNS_LOG, {**run, "event": "result", "verdict": res["verdict"], "result_file": out.name,
                          "result_sha256": file_sha256(out)})
    print(render(res, "판정"))
    print(f"VERDICT: {res['verdict']}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
