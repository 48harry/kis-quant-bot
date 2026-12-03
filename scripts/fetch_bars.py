"""
과거 1분봉 수집 (연구용, KIS 주식일별분봉 FHKST03010230 - 서버 보관 최대 1년)

    # 모의 앱키로 (시세 TR 은 실전/모의 공통 - 실전 계좌는 쓰지 않는다)
    python scripts/fetch_bars.py --env demo --codes 069500 091160 --start 2025-10-01
    # 이미 있는 종목만 이어 받기 (코드 생략 시 --out 폴더의 기존 파일 종목)
    python scripts/fetch_bars.py --env demo

결과: --out/<코드>-<YYYYMMDD>.csv (t,open,high,low,close,volume,acml_tr_pbmn). 이미 있는 파일은 건너뛴다.
최근 날짜부터 거슬러 받고, 평일 연속 MAX_EMPTY_STREAK 일이 비면 보관 기간 밖으로 보고 그 종목을 멈춘다.
주문은 내지 않는다. 인증(ka.auth)은 토큰이 없을 때 KIS 알림톡을 보낼 수 있다.
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Iterator, List, Optional

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

MAX_EMPTY_STREAK = 10  # 휴장 연휴(최대 약 5평일)보다 길게 비면 보관 기간 밖


def weekdays_back(start: date, end: date) -> Iterator[date]:
    """end 부터 start 까지 거꾸로 평일만 (휴장일은 조회 결과가 비는 것으로 거른다).

    Args:
        start: 가장 이른 날짜(포함).
        end: 가장 늦은 날짜(포함).

    Yields:
        날짜.
    """
    d = end
    while d >= start:
        if d.weekday() < 5:
            yield d
        d -= timedelta(days=1)


def existing_codes(out: Path) -> List[str]:
    """out 폴더에 이미 있는 CSV 의 종목코드 (정렬).

    Args:
        out: 분봉 폴더.

    Returns:
        종목코드 목록 (없으면 빈 목록).
    """
    return sorted({p.name.split("-")[0] for p in out.glob("*-*.csv")}) if out.is_dir() else []


def fetch_code(code: str, days: List[date], out: Path, env_dv: str) -> dict:
    """한 종목의 날짜들을 받아 저장한다 (있는 파일은 건너뜀, 실패한 날은 저장하지 않음).

    Args:
        code: 종목코드.
        days: 최근→과거 순 날짜.
        out: 저장 폴더 (있어야 함).
        env_dv: 환경 구분.

    Returns:
        {"saved", "skipped", "empty", "failed"} 횟수.
    """
    from strategy_builder.core import data_fetcher

    n = {"saved": 0, "skipped": 0, "empty": 0, "failed": 0}
    streak = 0
    for d in days:
        path = out / f"{code}-{d:%Y%m%d}.csv"
        if path.exists():
            n["skipped"] += 1
            streak = 0
            continue
        df = data_fetcher.get_minutes_on(code, f"{d:%Y%m%d}", env_dv)
        if df is None:
            n["failed"] += 1
            continue
        if df.empty:
            n["empty"] += 1
            streak += 1
            if streak >= MAX_EMPTY_STREAK:
                print(f"  {code}: 평일 {streak}일 연속 데이터 없음 - {d} 이전은 보관 기간 밖으로 보고 멈춤")
                break
            continue
        streak = 0
        df.to_csv(path, index=False)
        n["saved"] += 1
    return n


def main(argv: Optional[List[str]] = None) -> None:
    """CLI 진입점: 인증 후 종목 × 날짜 분봉을 받아 CSV 로 저장하고 종목별 결과를 출력한다.

    Args:
        argv: 인자 목록 (None 이면 sys.argv).

    Raises:
        SystemExit: 종목이 없거나 날짜 형식 오류, KIS 인증 실패.
    """
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--env", choices=["demo", "real"], default="demo", help="앱키 환경 (기본 demo)")
    ap.add_argument("--codes", nargs="*", default=[], help="종목코드 (생략 시 --out 폴더의 기존 종목)")
    ap.add_argument("--start", default=(date.today() - timedelta(days=365)).isoformat(), help="YYYY-MM-DD (기본 1년 전)")
    ap.add_argument("--end", default=(date.today() - timedelta(days=1)).isoformat(), help="YYYY-MM-DD (기본 어제)")
    ap.add_argument("--out", default=str(ROOT / "logs" / "real" / "bars"), help="저장 폴더 (시세는 계좌와 무관)")
    args = ap.parse_args(argv)
    sys.stdout.reconfigure(encoding="utf-8")
    out = Path(args.out)
    codes = [c.strip().upper() for c in args.codes if c.strip()] or existing_codes(out)
    if not codes:
        raise SystemExit("종목이 없습니다: --codes 를 주거나 --out 폴더에 기존 CSV 가 있어야 합니다")
    try:
        start, end = date.fromisoformat(args.start), date.fromisoformat(args.end)
    except ValueError as e:
        raise SystemExit(f"날짜 형식 오류: {e}") from None
    end = min(end, date.today())  # 미래 날짜는 받을 것이 없다 (오늘은 장이 끝난 뒤에만 받는다 - get_minutes_on)
    days = list(weekdays_back(start, end))
    out.mkdir(parents=True, exist_ok=True)

    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
    os.environ["KIS_ENV"] = args.env
    import kis_auth as ka

    if not ka.auth("prod" if args.env == "real" else "vps"):
        raise SystemExit("KIS 인증 실패 - config/kis_devlp.yaml 확인")
    print(f"{len(codes)}종목 × 평일 {len(days)}일 ({start} ~ {end}) → {out}  [{datetime.now():%H:%M:%S}]")
    for code in codes:
        n = fetch_code(code, days, out, args.env)
        print(f"  {code}: 저장 {n['saved']} · 있음 {n['skipped']} · 빈 날 {n['empty']} · 실패 {n['failed']}"
              f"  [{datetime.now():%H:%M:%S}]")


if __name__ == "__main__":
    main()
