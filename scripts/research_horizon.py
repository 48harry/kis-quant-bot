"""
보유 기간을 늘린 전략 후보 연구 (오프라인, KIS 호출 없음)

    python scripts/research_horizon.py --bars logs/real/bars
    python scripts/research_horizon.py --bars logs/real/bars --ticks-dir logs/real --train-months 6

입력: scripts/fetch_bars.py 가 만든 <코드>-<YYYYMMDD>.csv 1분봉. 하루 단위 특성(시가·09:30·15:00·종가)으로 줄여
미리 정한 후보 5가족을 비용 차감 후 평가한다. 후보와 파라미터 격자는 데이터를 보기 전에 정한 것이다 - 결과를 보고
늘리면 다중검정 보정이 무의미해진다.

평가:
    - 거래 수익 = 진입→청산 수익(%) - 왕복 비용(수수료 + 종목별 스프레드). 같은 날 여러 종목이면 평균(동일 비중).
    - 워크포워드: 매월, 직전 train_months 개월에서 평균이 가장 좋은 파라미터를 골라 그달에 적용(검증). 검증 달만 모아 평가.
    - 날짜 묶음 t = 검증 일별 수익 평균 / 표준오차. 가족 수만큼 Bonferroni 보정한 p < 0.05 면 '통과'.
주의: 종가 진입은 장 마감 동시호가(15:20~15:30) 주문을 가정한다.
"""

from __future__ import annotations

import argparse
import glob
import math
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import pandas as pd  # noqa: E402

from strategy_builder.runtime.log_analysis import parse_jsonl_line  # noqa: E402
from strategy_builder.runtime.logfiles import jsonl_files, open_text  # noqa: E402

FEE_ROUND_TRIP_PCT = 0.03  # 수수료 0.015% × 2 (ETF 거래세 없음)
DEFAULT_SPREAD_PCT = 0.03  # 종목별 실측이 없을 때 쓰는 스프레드
LATEST_OPEN = "100000"  # 첫 봉이 이보다 늦으면 반쪽 데이터로 본다 (늦게 연 날은 10:00 개장)


def _close_before(df: pd.DataFrame, hhmmss: str) -> float:
    """hhmmss 이전 마지막 봉의 종가 (그 시각의 가격 근사). 그 전에 봉이 없으면(늦게 연 날) NaN. df 는 t 오름차순."""
    before = df[df["t"] < hhmmss]["close"]
    return float(before.iloc[-1]) if len(before) else math.nan


def _period_mean(s: pd.Series, lo: pd.Period, hi: pd.Period) -> float:
    """[lo, hi) 월 구간 일별 수익 평균 (거래 없으면 -inf - 학습 구간에서 고르지 않게)."""
    if not len(s):
        return -math.inf
    p = s.index.to_period("M")
    seg = s[(p >= lo) & (p < hi)]
    return seg.mean() if len(seg) else -math.inf


def load_days(bars_dir: str, codes: Optional[List[str]] = None) -> pd.DataFrame:
    """1분봉 CSV 들을 종목·날짜별 하루 특성으로 줄인다.

    Args:
        bars_dir: <코드>-<YYYYMMDD>.csv 폴더.
        codes: 이 종목만 (None/빈 목록이면 전부).

    Returns:
        열 code·date(Timestamp)·open·p0930·p1500·close 의 DataFrame (code, date 순). 봉이 30개 미만이거나
        첫 봉이 10:00 보다 늦은 날은 버린다(반쪽 데이터). 늦게 연 날(수능일 10:00·지연 09:02 등)은 첫 봉 시가를
        시가로 쓴다 - 버리면 전후 날짜가 이어 붙어 오버나이트·갭 거래가 이틀을 건너뛴다.
    """
    rows = []
    for path in sorted(glob.glob(os.path.join(bars_dir, "*-*.csv"))):
        code, day = Path(path).stem.split("-", 1)
        if codes and code not in codes:
            continue
        df = pd.read_csv(path, dtype={"t": str})
        if len(df) < 30:
            continue
        df["t"] = df["t"].str.zfill(6)
        df = df.sort_values("t")
        if df["t"].iloc[0] > LATEST_OPEN:
            continue
        rows.append({"code": code, "date": pd.Timestamp(day), "open": float(df["open"].iloc[0]),
                     "p0930": _close_before(df, "093000"), "p1500": _close_before(df, "150000"),
                     "close": float(df["close"].iloc[-1])})
    if not rows:
        return pd.DataFrame(columns=["code", "date", "open", "p0930", "p1500", "close"])
    return pd.DataFrame(rows).sort_values(["code", "date"]).reset_index(drop=True)


def spreads_from_ticks(ticks_dir: str) -> Dict[str, float]:
    """틱 기록(ticks-*.jsonl, 압축된 .jsonl.gz 포함)에서 종목별 스프레드 중앙값(%).

    Args:
        ticks_dir: logs/<env> 폴더.

    Returns:
        {코드: 스프레드 %}. 파일이 없으면 빈 dict.
    """
    rows = []
    for p in jsonl_files(ticks_dir, "ticks"):
        with open_text(p) as f:  # 봇이 쓰다 끊긴 마지막 줄 등 깨진 줄은 건너뛴다
            rows += [r for r in map(parse_jsonl_line, f) if r is not None]
    t = pd.DataFrame(rows, columns=["code", "bid1", "ask1"])
    t["bid1"] = pd.to_numeric(t["bid1"], errors="coerce")
    t["ask1"] = pd.to_numeric(t["ask1"], errors="coerce")
    t = t[(t["bid1"] > 0) & (t["ask1"] > t["bid1"])]
    if t.empty:
        return {}
    spr = (t["ask1"] - t["bid1"]) / ((t["ask1"] + t["bid1"]) / 2) * 100
    return {str(c).zfill(6): float(v) for c, v in spr.groupby(t["code"]).median().items()}


@dataclass(frozen=True)
class Family:
    """후보 가족: 파라미터 격자 + (하루 특성, 파라미터) → 거래 목록 함수."""

    name: str
    params: List[str]
    trades: Callable[[pd.DataFrame, str], pd.DataFrame]  # → 열 date(청산일)·code·gross(%)


def _shift(days: pd.DataFrame, col: str, n: int) -> pd.Series:
    """같은 종목의 n 거래일 전(n<0 이면 뒤) 값. 거래일은 모든 종목 날짜의 합집합 - 그날 파일이 빠졌으면 NaN.

    행 순서로 shift 하면 빠진 날을 건너뛰어 이틀 이상 떨어진 날이 '전일·다음날'로 붙는다.

    Args:
        days: load_days 결과.
        col: 가져올 열.
        n: 거래일 수 (1 = 전일, -1 = 다음날).

    Returns:
        days 와 같은 인덱스의 Series.
    """
    cal = {d: i for i, d in enumerate(sorted(days["date"].unique()))}
    pos = days["date"].map(cal)
    src = pd.Series(days[col].to_numpy(), index=pd.MultiIndex.from_arrays([days["code"], pos]))
    want = pd.MultiIndex.from_arrays([days["code"], pos - n])
    return pd.Series(src.reindex(want).to_numpy(), index=days.index)


def _with_prev(days: pd.DataFrame) -> pd.DataFrame:
    """종목별 전일 종가·다음날 시가/종가 열을 붙인다 (이웃한 거래일만 - `_shift`)."""
    out = days.copy()
    out["prev_close"] = _shift(days, "close", 1)
    out["next_open"] = _shift(days, "open", -1)
    out["next_close"] = _shift(days, "close", -1)
    out["next_date"] = _shift(days, "date", -1)
    return out


def _tsmom(days: pd.DataFrame, param: str) -> pd.DataFrame:
    """시계열 모멘텀: N일 수익 > 0 이면 종가 매수 → 다음날 종가 매도."""
    n = int(param)
    d = _with_prev(days)
    d["mom"] = d["close"] / _shift(days, "close", n) - 1
    sel = d[(d["mom"] > 0) & d["next_close"].notna()]
    return pd.DataFrame({"date": sel["next_date"], "code": sel["code"],
                         "gross": (sel["next_close"] / sel["close"] - 1) * 100})


def _overnight(days: pd.DataFrame, param: str) -> pd.DataFrame:
    """오버나이트: 종가 매수 → 다음날 시가 매도 (all / 오늘 오른 날만 up / 내린 날만 down)."""
    d = _with_prev(days)
    d = d[d["next_open"].notna()]
    intraday = d["close"] / d["open"] - 1
    sel = d if param == "all" else d[intraday > 0] if param == "up" else d[intraday < 0]
    return pd.DataFrame({"date": sel["next_date"], "code": sel["code"],
                         "gross": (sel["next_open"] / sel["close"] - 1) * 100})


def _gap(days: pd.DataFrame, param: str) -> pd.DataFrame:
    """갭: 'follow:x' 는 시가 갭 ≥ +x% 면, 'revert:x' 는 ≤ -x% 면 시가 매수 → 종가 매도."""
    mode, thr = param.split(":")
    x = float(thr) / 100
    d = _with_prev(days)
    gap = d["open"] / d["prev_close"] - 1
    sel = d[gap >= x] if mode == "follow" else d[gap <= -x]
    return pd.DataFrame({"date": sel["date"], "code": sel["code"], "gross": (sel["close"] / sel["open"] - 1) * 100})


def _last30(days: pd.DataFrame, param: str) -> pd.DataFrame:
    """장중 모멘텀: 전일 종가→09:30 수익 > x% 면 15:00 매수 → 종가 매도 (첫 30분이 마지막 30분을 예측)."""
    x = float(param) / 100
    d = _with_prev(days)
    sel = d[d["p0930"] / d["prev_close"] - 1 > x]
    return pd.DataFrame({"date": sel["date"], "code": sel["code"], "gross": (sel["close"] / sel["p1500"] - 1) * 100})


def _rel_strength(days: pd.DataFrame, param: str) -> pd.DataFrame:
    """상대강도 교체: 매주 첫 거래일에 직전 N일 수익 1위 종목을 시가 매수 → 그 주 마지막 거래일 종가 매도."""
    n = int(param)
    d = days.copy()
    d["mom"] = _shift(days, "close", 1) / _shift(days, "close", n + 1) - 1
    d["week"] = d["date"].dt.to_period("W")
    out = []
    for _, w in d.groupby("week"):
        first = w[w["date"] == w["date"].min()].dropna(subset=["mom"])
        if first.empty:
            continue
        code = first.sort_values("mom").iloc[-1]["code"]
        hold = w[w["code"] == code].sort_values("date")
        out.append({"date": hold["date"].iloc[-1], "code": code,
                    "gross": (hold["close"].iloc[-1] / hold["open"].iloc[0] - 1) * 100})
    return pd.DataFrame(out, columns=["date", "code", "gross"])


FAMILIES = [
    Family("시계열 모멘텀(N일)", ["5", "20", "60"], _tsmom),
    Family("오버나이트", ["all", "up", "down"], _overnight),
    Family("시가 갭", ["follow:0.3", "follow:0.5", "follow:1.0", "revert:0.3", "revert:0.5", "revert:1.0"], _gap),
    Family("장중 모멘텀(마지막 30분)", ["0", "0.3", "0.5"], _last30),
    Family("상대강도 주간 교체(N일)", ["5", "20"], _rel_strength),
]


def daily_net(trades: pd.DataFrame, spreads: Dict[str, float]) -> pd.Series:
    """거래 → 일별 평균 순수익(%) (같은 날 여러 종목이면 동일 비중 평균).

    Args:
        trades: 열 date·code·gross.
        spreads: 종목별 스프레드 % (없으면 DEFAULT_SPREAD_PCT).

    Returns:
        date 인덱스 Series (거래 있는 날만).
    """
    if trades.empty:
        return pd.Series(dtype=float)
    cost = trades["code"].map(lambda c: FEE_ROUND_TRIP_PCT + spreads.get(c, DEFAULT_SPREAD_PCT))
    return (trades["gross"] - cost).groupby(trades["date"]).mean().sort_index()


def t_stat(x: pd.Series) -> float:
    """평균 / 표준오차 (표본 2개 미만이거나 분산 0 이면 0)."""
    if len(x) < 2 or x.std() == 0:
        return 0.0
    return float(x.mean() / (x.std() / math.sqrt(len(x))))


def walk_forward(days: pd.DataFrame, fam: Family, spreads: Dict[str, float], train_months: int) -> Dict:
    """월별 워크포워드: 직전 train_months 개월 평균이 가장 좋은 파라미터로 그달을 검증한다.

    Args:
        days: load_days 결과.
        fam: 후보 가족.
        spreads: 종목별 스프레드.
        train_months: 학습 기간(개월).

    Returns:
        {"oos": 검증 일별 순수익 Series, "picks": {월: 파라미터}, "full": {파라미터: 전체 일별 순수익}}.
    """
    full = {p: daily_net(fam.trades(days, p), spreads) for p in fam.params}
    months = sorted(days["date"].dt.to_period("M").unique())
    oos, picks = [], {}
    for i in range(train_months, len(months)):
        lo, m = months[i - train_months], months[i]
        best = max(fam.params, key=lambda p, lo=lo, m=m: _period_mean(full[p], lo, m))
        picks[str(m)] = best
        s = full[best]
        if len(s):
            oos.append(s[s.index.to_period("M") == m])
    return {"oos": pd.concat(oos) if oos else pd.Series(dtype=float), "picks": picks, "full": full}


def evaluate(days: pd.DataFrame, spreads: Dict[str, float], train_months: int) -> pd.DataFrame:
    """모든 가족을 워크포워드로 평가해 표로 돌려준다.

    Args:
        days: load_days 결과.
        spreads: 종목별 스프레드.
        train_months: 학습 기간(개월).

    Returns:
        가족별 행: 검증 일수·일평균 순수익·t·보정 p·통과 여부·최대낙폭·전체 기간 파라미터별 평균.
    """
    rows = []
    k = len(FAMILIES)
    for fam in FAMILIES:
        r = walk_forward(days, fam, spreads, train_months)
        oos = r["oos"]
        t = t_stat(oos)
        p_adj = min(1.0, k * math.erfc(abs(t) / math.sqrt(2)))  # 양측 정규 근사 × 가족 수
        cum = oos.cumsum()
        mdd = float((cum - cum.cummax().clip(lower=0.0)).min()) if len(cum) else 0.0  # 시작(0)도 고점 - 첫날 손실 포함
        rows.append({"후보": fam.name, "검증일": len(oos), "일평균순%": round(oos.mean(), 4) if len(oos) else None,
                     "t": round(t, 2), "보정p": round(p_adj, 3),
                     "통과": bool(t > 0 and p_adj < 0.05), "누적%": round(float(cum.iloc[-1]), 2) if len(cum) else 0.0,
                     "최대낙폭%": round(mdd, 2),
                     "전체(파라미터:일평균/일수)": " ".join(f"{p}:{s.mean():+.3f}/{len(s)}" if len(s) else f"{p}:-/0"
                                                   for p, s in r["full"].items())})
    return pd.DataFrame(rows)


def main(argv: Optional[List[str]] = None) -> None:
    """CLI 진입점: 분봉을 읽어 후보 가족 평가표를 출력한다.

    Args:
        argv: 인자 목록 (None 이면 sys.argv).

    Raises:
        SystemExit: 분봉이 없을 때.
    """
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bars", default=str(ROOT / "logs" / "real" / "bars"), help="분봉 폴더")
    ap.add_argument("--codes", nargs="*", default=[], help="이 종목만")
    ap.add_argument("--ticks-dir", help="종목별 스프레드를 틱 기록에서 계산 (없으면 모두 0.03%%)")
    ap.add_argument("--train-months", type=int, default=6, help="워크포워드 학습 기간(개월, 0 = 학습 없이 각 가족의 첫 파라미터)")
    args = ap.parse_args(argv)
    sys.stdout.reconfigure(encoding="utf-8")
    days = load_days(args.bars, args.codes)
    if days.empty:
        raise SystemExit(f"분봉이 없습니다: {args.bars}")
    spreads = spreads_from_ticks(args.ticks_dir) if args.ticks_dir else {}
    print(f"{days['code'].nunique()}종목 · {days['date'].nunique()}거래일 ({days['date'].min():%Y-%m-%d} ~ "
          f"{days['date'].max():%Y-%m-%d}), 학습 {args.train_months}개월 워크포워드, 비용 = 수수료 {FEE_ROUND_TRIP_PCT}% + "
          f"스프레드({'틱 실측' if spreads else f'{DEFAULT_SPREAD_PCT}% 가정'})")
    with pd.option_context("display.width", 250, "display.max_columns", 20, "display.max_colwidth", 120):
        print(evaluate(days, spreads, args.train_months).to_string(index=False))


if __name__ == "__main__":
    main()
