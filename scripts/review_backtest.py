"""
검토기 오프라인 리플레이 - "검토기가 RSI 매수 신호를 잘 거르는가?" 를 과거 일봉으로 확인한다.

각 영업일 종가 기준으로 RSI(14) <= 임계값이면 매수 신호로 보고, 그 시점까지의 데이터만으로
TradeContext 를 만들어 검토기에 묻는다. 이후 N일 수익률을 전체/승인/거절 그룹별로 비교한다.

    python scripts/review_backtest.py --csv data/005930.csv --reviewer local
    python scripts/review_backtest.py --synthetic --reviewer local

CSV: date,open,high,low,close,volume (헤더 유무 무관, date=YYYYMMDD 또는 YYYY-MM-DD).
     backtester/.lean-workspace/data/equity/krx/daily/*.csv 형식도 읽는다.

주의: 뉴스·수급·호가는 과거값이 없어 리플레이에서는 비어 있다(가격 지표만 사용).
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import List

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from strategy_builder.core import indicators  # noqa: E402
from strategy_builder.review import TradeReviewer, build_trade_context, create_reviewer  # noqa: E402

HORIZONS = (5, 10, 20)


def load_csv(path: str) -> pd.DataFrame:
    """일봉 CSV 를 읽어 date(YYYYMMDD 문자열)·open·high·low·close·volume 으로 정규화한다.

    첫 줄 첫 칸에 글자가 있으면 헤더로 본다. 앞 6열만 쓰고, 숫자로 못 바꾸는 행은 버린 뒤
    날짜순으로 정렬한다.

    Args:
        path: CSV 경로 (UTF-8).

    Returns:
        정규화된 일봉 DataFrame (비어 있을 수 있음).
    """
    cols = ["date", "open", "high", "low", "close", "volume"]
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    if not lines:  # 0바이트 파일: 호출부가 '데이터가 비어 있습니다' 로 종료하게 빈 표를 돌려준다
        return pd.DataFrame(columns=cols)
    first = lines[0]
    has_header = any(c.isalpha() for c in first.split(",")[0])
    df = pd.read_csv(path, header=0 if has_header else None)
    df = df.iloc[:, :6]
    df.columns = cols
    df["date"] = df["date"].astype(str).str.replace("-", "").str.slice(0, 8)
    for c in cols[1:]:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    return df.dropna().sort_values("date").reset_index(drop=True)


def synthetic(n: int = 750, seed: int = 7) -> pd.DataFrame:
    """레짐(상승/하락/횡보)이 섞인 합성 일봉 - 스크립트 동작 확인용

    50영업일마다 추세(상승/하락/횡보)를 무작위로 바꾸며, 같은 seed 면 같은 데이터가 나온다.
    성과 판단 근거로 쓰지 않는다.

    Args:
        n: 봉 수 (2023-01-02 부터 영업일).
        seed: 난수 시드.

    Returns:
        load_csv 와 같은 열의 DataFrame.
    """
    rng = np.random.default_rng(seed)
    drift = np.repeat(rng.choice([0.0015, -0.002, 0.0], size=n // 50 + 1), 50)[:n]
    ret = drift + rng.normal(0, 0.018, n)
    close = 50000 * np.exp(np.cumsum(ret))
    high = close * (1 + np.abs(rng.normal(0, 0.008, n)))
    low = close * (1 - np.abs(rng.normal(0, 0.008, n)))
    open_ = close * (1 + rng.normal(0, 0.004, n))
    vol = rng.integers(100_000, 400_000, n) * (1 + (ret < -0.03) * 2)
    dates = pd.bdate_range("2023-01-02", periods=n).strftime("%Y%m%d")
    return pd.DataFrame({"date": dates, "open": open_, "high": high, "low": low, "close": close, "volume": vol})


def replay(df: pd.DataFrame, reviewer: TradeReviewer, rsi_threshold: float, max_calls: int,
           code: str) -> pd.DataFrame:
    """RSI(14) <= 임계값인 날마다 그 날까지의 데이터로 검토기를 부르고 이후 수익률을 붙인다.

    실시간과 같은 ``build_trade_context`` 로 피처를 만들어 학습/운영 불일치를 막는다. 처음 60봉과
    마지막 max(HORIZONS) 봉은 건너뛴다. 뉴스·수급·호가는 과거값이 없어 비어 있다.

    Args:
        df: load_csv/synthetic 형식 일봉.
        reviewer: 검토기.
        rsi_threshold: 매수 신호 RSI 임계값.
        max_calls: 검토 호출 상한 (넘으면 중단).
        code: 표시용 종목코드.

    Returns:
        신호별 행 (date, price, rsi, approved, confidence, source, reasons, fwd_<N>d_pct).
    """
    rsi = indicators.calc_rsi(df, 14)
    rows: List[dict] = []
    calls = 0
    for t in range(60, len(df) - max(HORIZONS)):
        if pd.isna(rsi.iloc[t]) or rsi.iloc[t] > rsi_threshold:
            continue
        if calls >= max_calls:
            break
        hist = df.iloc[: t + 1]
        price = float(hist["close"].iloc[-1])
        ctx = build_trade_context(code, code, hist, price, signal_reason=f"RSI(14)={rsi.iloc[t]:.1f}")
        d = reviewer.review(ctx)
        calls += 1
        row = {"date": ctx.as_of, "price": price, "rsi": round(float(rsi.iloc[t]), 1),
               "approved": d.approved, "confidence": d.confidence, "source": d.source,
               "reasons": "; ".join(d.reasons)}
        for h in HORIZONS:
            row[f"fwd_{h}d_pct"] = round((df["close"].iloc[t + h] / price - 1) * 100, 2)
        rows.append(row)
    return pd.DataFrame(rows)


def summarize(res: pd.DataFrame) -> pd.DataFrame:
    """전체 신호/승인/거절 그룹별 건수와 N일 뒤 평균 수익률·승률(%) 표.

    Args:
        res: replay 결과 (비어 있지 않아야 함).

    Returns:
        그룹당 한 행. 건수가 0 인 그룹의 수치는 None.
    """
    groups = {"전체 신호": res, "승인": res[res["approved"]], "거절": res[~res["approved"]]}
    out = []
    for name, g in groups.items():
        r = {"그룹": name, "건수": len(g)}
        for h in HORIZONS:
            col = f"fwd_{h}d_pct"
            r[f"{h}일 평균%"] = round(g[col].mean(), 2) if len(g) else None
            r[f"{h}일 승률%"] = round((g[col] > 0).mean() * 100, 1) if len(g) else None
        out.append(r)
    return pd.DataFrame(out)


def main() -> None:
    """CLI 진입점: 데이터를 읽어 검토기 리플레이를 돌리고 그룹별 요약을 출력한다.

    - 입력은 ``--csv`` 또는 ``--synthetic``. CSV 가 없거나 비었으면 종료한다.
    - .env 를 읽어(python-dotenv 가 있으면 - LOCAL_REVIEW_THRESHOLD) ``--reviewer`` 로 검토기를 만든다.
    - ``--max-calls`` 로 검토 호출 수를 제한한다.
    - ``--out`` 이 있으면 신호별 결과를 UTF-8 BOM CSV 로 저장한다(폴더 자동 생성).
    KIS 를 호출하지 않으며 주문도 내지 않는다.
    """
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--csv", help="일봉 CSV 경로")
    src.add_argument("--synthetic", action="store_true", help="합성 데이터로 실행")
    ap.add_argument("--code", default="000000", help="종목코드(표시용)")
    ap.add_argument("--reviewer", default="local", choices=["off", "local"])
    ap.add_argument("--rsi", type=float, default=30.0, help="매수 신호 RSI 임계값")
    ap.add_argument("--max-calls", type=int, default=10_000, help="검토 호출 상한")
    ap.add_argument("--out", help="신호별 결과 CSV 저장 경로")
    args = ap.parse_args()

    try:
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env")
    except ImportError:
        pass

    if args.csv and not Path(args.csv).is_file():
        ap.error(f"파일이 없습니다: {args.csv}")
    df = synthetic() if args.synthetic else load_csv(args.csv)
    if df.empty:
        raise SystemExit("데이터가 비어 있습니다 (date·close 열이 있는 일봉 CSV 필요)")
    reviewer = create_reviewer(args.reviewer)

    res = replay(df, reviewer, args.rsi, args.max_calls, args.code)
    print(f"데이터 {len(df)}봉 ({df['date'].iloc[0]}~{df['date'].iloc[-1]}), 검토기 {reviewer.name}, 신호 {len(res)}건\n")
    if res.empty:
        print("RSI 신호가 없습니다. --rsi 값을 높여 보세요.")
        return
    with pd.option_context("display.width", 160, "display.max_columns", 20):
        print(summarize(res).to_string(index=False))
    if args.out:
        os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
        res.to_csv(args.out, index=False, encoding="utf-8-sig")
        print(f"\n신호별 결과 저장: {args.out}")


if __name__ == "__main__":
    main()
