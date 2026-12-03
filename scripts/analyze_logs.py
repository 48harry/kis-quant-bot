"""
봇 로그 분석 보고서 생성 (에러 피드백 루프)

    python scripts/analyze_logs.py                 # 오늘
    python scripts/analyze_logs.py --days 7        # 최근 7일
    python scripts/analyze_logs.py --date 2026-09-28
    python scripts/analyze_logs.py --json          # 기계 판독용 JSON 출력

보고서는 <로그 폴더>/reports/report-<날짜>.md (기본 logs/<계좌>/reports/) 에 저장되고 화면에도 출력된다.
보고서에는 시세 수집 상태(틱 간격·공백·호가 조회 거부율·끊김 후보) 절도 들어가고, 하루 보고서면 그날 기록이 있을 때
자산배분·오버나잇 절을 끝에 붙인다(세션 종료 보고서와 같은 내용 - 다시 써도 절이 빠지지 않는다).
오류를 고칠 때는 이 보고서의 "다음 조치 제안"과 스택 트레이스부터 본다.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from strategy_builder.runtime.log_analysis import analyze, write_report_text  # noqa: E402


def main() -> None:
    """CLI 진입점: 인자를 검사하고 로그를 분석해 보고서를 저장·출력한다.

    - ``--days``(1 이상)·``--date``(마지막 날짜, 기본 오늘) 범위의 bot/errors/events JSONL 을 분석한다.
    - 로그 폴더: ``--log-dir``(상대 경로는 지금 폴더 기준) > ``--env``(logs/<env>) > LOG_DIR 또는 logs/<KIS_ENV>.
      지정한 폴더가 없으면 오류로 끝낸다(오타 경로에 reports/ 를 만들지 않게).
    - ``--json``: 분석 결과(시세 수집 상태 ``feed`` 포함)를 JSON 으로 출력만 하고 파일은 저장하지 않는다.
    - 기본: <로그 폴더>/reports/report-<날짜>.md 에 저장하고 저장한 마크다운을 출력한다.
    출력은 JSON·마크다운 모두 UTF-8 이다(파이프·리다이렉트의 기본 cp949 로는 이모지를 못 쓴다).
    잘못된 인자는 argparse 오류(종료 코드 2)로 끝난다.
    """
    ap = argparse.ArgumentParser(description="봇 로그 분석")
    ap.add_argument("--days", type=int, default=1, help="마지막 날짜부터 거슬러 올라갈 일수")
    ap.add_argument("--date", help="마지막 날짜 (YYYY-MM-DD, 기본 오늘)")
    ap.add_argument("--log-dir", help="로그 폴더 (기본 LOG_DIR 또는 logs/<KIS_ENV>)")
    ap.add_argument("--env", choices=["demo", "real"], help="logs/<env> 를 분석 (--log-dir 대신)")
    ap.add_argument("--json", action="store_true", help="JSON 으로 출력 (파일 저장 안 함)")
    args = ap.parse_args()

    try:
        end = date.fromisoformat(args.date) if args.date else None
    except ValueError:
        ap.error(f"--date 는 YYYY-MM-DD 형식이어야 합니다: {args.date}")
    if args.days < 1:
        ap.error("--days 는 1 이상")
    if args.env and not args.log_dir:
        args.log_dir = str(ROOT / "logs" / args.env)
    if args.log_dir:  # 상대 경로는 지금 폴더 기준 - 폴더 검사와 분석·저장이 같은 폴더를 보게 절대 경로로 넘긴다
        args.log_dir = str(Path(args.log_dir).resolve())
        if not Path(args.log_dir).is_dir():  # 오타 경로에 reports/ 를 만들고 빈 보고서를 내지 않게
            ap.error(f"로그 폴더가 없습니다: {args.log_dir}")
    sys.stdout.reconfigure(encoding="utf-8")  # 파이프·리다이렉트면 cp949 라 제안 문구의 이모지에서 죽는다 (JSON 도)
    if args.json:
        print(json.dumps(analyze(args.log_dir, args.days, end, feed=True), ensure_ascii=False, indent=2, default=str))
        return
    result = analyze(args.log_dir, args.days, end, shadow=True)
    path, text = write_report_text(args.log_dir, args.days, end, result=result)
    print(text)  # 저장한 그대로 (하루 보고서면 자산배분·오버나잇 절 포함 - 파일을 다시 읽지 않는다)
    print(f"\n보고서 저장: {path}")


if __name__ == "__main__":
    main()
