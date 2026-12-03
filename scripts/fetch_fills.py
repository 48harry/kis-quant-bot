"""
지난 체결 내역 채우기 - 봇이 장 마감 체결 대조를 하기 전 날들의 KIS 체결 내역을 logs/<env>/fills-날짜.jsonl 로 받고,
보고서와 같은 '실제 vs 봇 추정' 대조를 출력한다.

    python scripts/fetch_fills.py --start 2026-09-28                      # 모의, 어제까지
    python scripts/fetch_fills.py --env real --start 2026-10-12 --end 2026-10-16   # 실전 (조회만)

- 체결 조회 TR 은 기본 새 것(TTTC0081R): 2026-10-18 모의에서 예전 TTTC8001R 은 지난 날짜의 행을 주지 않고 합계만 줬다.
- 주말은 건너뛰고, 체결이 없는 날은 파일을 만들지 않는다. 같은 날 파일이 있으면 덮어쓴다(하루치 전체).
- 주문은 하지 않는다 (조회만). 인증 때 토큰을 새로 받으면 KIS 알림톡이 간다.
- 조회가 하루라도 실패하면 종료 코드 1.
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


def main(argv: Optional[List[str]] = None) -> int:
    """CLI 진입점: 기간의 평일마다 체결 내역을 받아 저장하고 대조 요약을 출력한다.

    Args:
        argv: 인자 목록 (None 이면 sys.argv).

    Returns:
        종료 코드 (모든 날 조회 성공 0, 아니면 1).

    Raises:
        SystemExit: 날짜 형식 오류·시작이 끝보다 늦음, KIS 인증 실패.
    """
    ap = argparse.ArgumentParser(description="지난 체결 내역을 fills 파일로 받고 실제 vs 봇 추정 대조")
    ap.add_argument("--env", choices=("demo", "real"), default="demo", help="계좌 (기본 demo)")
    ap.add_argument("--start", required=True, help="YYYY-MM-DD")
    ap.add_argument("--end", default=(date.today() - timedelta(days=1)).isoformat(), help="YYYY-MM-DD (기본 어제)")
    ap.add_argument("--tr", choices=("new", "old"), default="new", help="체결 조회 TR (기본 new = TTTC0081R)")
    args = ap.parse_args(argv)
    try:
        start, end = date.fromisoformat(args.start), date.fromisoformat(args.end)
    except ValueError as e:
        raise SystemExit(f"날짜 형식 오류: {e}") from None
    if start > end:
        raise SystemExit(f"날짜 순서 오류: 시작 {start} 이 끝 {end} 보다 늦습니다")
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")  # 봇과 같은 LOG_DIR·KIS 조정값 (kis_auth 는 import 때 읽으므로 그 뒤에 import)
    os.environ["KIS_ENV"] = args.env  # 로그 폴더 logs/<env>
    import kis_auth as ka

    from strategy_builder.core import data_fetcher
    from strategy_builder.runtime import fills_report as fr

    if not ka.auth(svr="prod" if args.env == "real" else "vps"):
        raise SystemExit("KIS 인증 실패 - config/kis_devlp.yaml 확인")
    failed = False
    d = start
    while d <= end:
        if d.weekday() < 5:
            got = data_fetcher.get_daily_fills(args.env, d, new_tr=args.tr == "new")
            if got is None:
                failed = True
                print(f"{d}: 조회 실패")
            elif got["fills"] or got["summary"].get("fees_est"):
                fr.write_fills(None, d, got["fills"], got["summary"])
                print(f"{d}: 체결 {len(got['fills'])}건 저장")
            else:
                print(f"{d}: 체결 없음")
        d += timedelta(days=1)
    s = fr.fills_summary(None, days=(end - start).days + 1, end=end)
    print(fr.close_summary_text(s).replace("장 마감 체결 대조", f"{start}~{end} 체결 대조"))
    print("\n".join(fr.render_fills_markdown(s)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
