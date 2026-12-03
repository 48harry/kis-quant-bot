"""
자산배분 연구용 장기 일봉 수집 (KIS 기간별 시세 FHKST03010100, 수정주가)

    # 모의 앱키로 (시세 TR 은 실전/모의 공통 - 실전 계좌는 쓰지 않는다)
    python scripts/fetch_daily.py --env demo
    python scripts/fetch_daily.py --env demo --codes 069500 148070 --start 2005-01-01

결과: --out/<코드>.csv (date,open,high,low,close,volume) 와 --out/names.csv (code,name,first,last,rows).
기존 파일과 날짜로 합친다 - 겹치는 날은 새 값(수정주가가 바뀌었을 수 있음), 받은 범위 밖의 기존 날은 그대로 둔다
(짧은 기간만 다시 받아도 오래된 기록이 지워지지 않게). 분배금(배당)은 가격에 없다 - TR(분배금 재투자) ETF 가 아니면
수익이 실제보다 낮게 나온다(특히 채권 ETF).
주문은 내지 않는다. 인증(ka.auth)은 토큰이 없을 때 KIS 알림톡을 보낼 수 있다.
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import List, Optional

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import pandas as pd  # noqa: E402

# 후보: 주식(국내·미국), 채권(장기·중기·단기), 금, 달러. 이름은 조회 결과로 확인한다(names.csv)
DEFAULT_CODES = [
    "069500",  # KODEX 200
    "133690",  # TIGER 미국나스닥100
    "143850",  # TIGER 미국S&P500선물(H)
    "360750",  # TIGER 미국S&P500
    "148070",  # KOSEF 국고채10년
    "114260",  # KODEX 국고채3년
    "153130",  # KODEX 단기채권
    "305080",  # TIGER 미국채10년선물
    "132030",  # KODEX 골드선물(H)
    "138230",  # KOSEF 미국달러선물
    "261240",  # KODEX 미국달러선물
]


ADJ_TOLERANCE = 0.002  # 겹치는 날 종가가 이 비율 넘게 다르면 수정주가 기준이 바뀐 것으로 본다


def merge_daily(path: Path, new: pd.DataFrame) -> pd.DataFrame:
    """기존 CSV(있으면)와 새로 받은 일봉을 날짜로 합친다 (겹치는 날은 새 값).

    수정주가는 분할·병합 뒤 과거 값이 모두 바뀐다. 겹치는 가장 이른 날의 종가가 다르면 기존 행의 가격을 새 기준으로
    맞춘다(비율 곱, 거래량은 나눔) - 두 기준이 섞이면 그 날짜에 가짜 급등락이 생긴다.

    Args:
        path: 기존 <코드>.csv 경로.
        new: 새로 받은 일봉 (DAILY_COLUMNS).

    Returns:
        날짜 오름차순으로 합친 DataFrame.
    """
    new = new.astype({"date": str})
    if not path.exists():
        return new.reset_index(drop=True)
    old = pd.read_csv(path, dtype={"date": str})
    both = old.merge(new, on="date", suffixes=("_old", "_new")).sort_values("date")
    both = both[(both["close_old"] > 0) & (both["close_new"] > 0)]
    if len(both):
        ratio = float(both["close_new"].iloc[0] / both["close_old"].iloc[0])
        if abs(ratio - 1) > ADJ_TOLERANCE:
            print(f"  {path.stem}: 수정주가 기준 변경 감지 (겹치는 날 종가 비율 {ratio:.4f}) - 기존 행을 새 기준으로 맞춤")
            old = old.copy()
            for col in ("open", "high", "low", "close"):
                old[col] = old[col] * ratio
            old["volume"] = (old["volume"] / ratio).round().astype("int64")
    merged = pd.concat([old[~old["date"].isin(new["date"])], new])
    return merged.sort_values("date").reset_index(drop=True)


def main(argv: Optional[List[str]] = None) -> None:
    """CLI 진입점: 인증 후 종목별 장기 일봉을 받아 CSV 와 이름표를 저장하고 결과를 출력한다.

    Args:
        argv: 인자 목록 (None 이면 sys.argv).

    Raises:
        SystemExit: 날짜 형식 오류, KIS 인증 실패.
    """
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--env", choices=["demo", "real"], default="demo", help="앱키 환경 (기본 demo)")
    ap.add_argument("--codes", nargs="*", default=DEFAULT_CODES, help="종목코드 (기본: 자산배분 후보)")
    ap.add_argument("--start", default="2002-01-01", help="YYYY-MM-DD")
    ap.add_argument("--end", default=(date.today() - timedelta(days=1)).isoformat(), help="YYYY-MM-DD (기본 어제)")
    ap.add_argument("--out", default=str(ROOT / "logs" / "daily"), help="저장 폴더 (시세는 계좌와 무관)")
    args = ap.parse_args(argv)
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        start, end = date.fromisoformat(args.start), date.fromisoformat(args.end)
    except ValueError as e:
        raise SystemExit(f"날짜 형식 오류: {e}") from None
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
    os.environ["KIS_ENV"] = args.env
    import kis_auth as ka

    from strategy_builder.core import data_fetcher

    if not ka.auth("prod" if args.env == "real" else "vps"):
        raise SystemExit("KIS 인증 실패 - config/kis_devlp.yaml 확인")
    names = []
    for code in args.codes:
        got = data_fetcher.get_daily_range(code, f"{start:%Y%m%d}", f"{end:%Y%m%d}", args.env)
        if got is None:
            print(f"  {code}: 실패 (저장 안 함)")
            continue
        name, df = got
        if df.empty:
            print(f"  {code}: 데이터 없음 ({name or '이름 없음'})")
            continue
        path = out / f"{code}.csv"
        merged = merge_daily(path, df)
        merged.to_csv(path, index=False)
        names.append({"code": code, "name": name, "first": merged["date"].iloc[0], "last": merged["date"].iloc[-1],
                      "rows": len(merged)})
        print(f"  {code} {name}: 받음 {df['date'].iloc[0]} ~ {df['date'].iloc[-1]} ({len(df)}일), "
              f"파일 {merged['date'].iloc[0]} ~ {merged['date'].iloc[-1]} ({len(merged)}일)")
    if names:
        path = out / "names.csv"
        old = pd.read_csv(path, dtype=str) if path.exists() else pd.DataFrame(columns=["code"])
        new = pd.DataFrame(names).astype(str)
        pd.concat([old[~old["code"].isin(new["code"])], new]).sort_values("code").to_csv(path, index=False)


if __name__ == "__main__":
    main()
