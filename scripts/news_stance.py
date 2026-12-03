"""
뉴스 스탠스 CLI - Claude Code `/news` 명령어가 초안을 저장하고(write) 효과를 미리 본다(show). 설계 §1·§7.

    python scripts/news_stance.py write <초안.json> [--source scheduled|manual]
    python scripts/news_stance.py show [--env demo|real] [--json]
    python scripts/news_stance.py when [--json]

- when: `/news` 명령어가 날짜를 손으로 계산하지 않게 지금 시각(서울, 초 단위)·분석 구간 시작(지금보다 엄격히 앞선 가장 가까운
  평일 15:30)·평가 대상 거래일(`assessed_for`)을 `now=…`/`window_start=…`/`assessed_day=…` 세 줄로(`--json` 이면 같은 세 키의
  JSON 객체로) 낸다. 시계는 `_now()` 하나이고 파일·KIS 접근은 없다.
- write: 초안을 봇과 같은 검증 코드로 확인해 통과해야 저장한다(원자 저장 + 이력 한 줄). 거부 메시지는 어느 항목이 왜 틀렸는지
  적어, 명령어가 그 문구대로 초안을 고쳐 다시 낼 수 있게 한다.
  종료 코드: 저장 0 / 초안 거부(파일 없음·JSON 깨짐·검증 실패·해석 불가) 2 / 저장 실패(디스크·권한) 1.
- show: 지금 스탠스의 상태·자산배분 요인 세기 G, 그 계좌의 마지막 자산배분 계획에 G 를 적용한 비중 조정 미리보기
  (뉴스 스탠스는 자산배분 전용 - 초단타는 2026-10-29 부터 그날 시세로 정하는 시장 스탠스). `--json` 이면 현재 스탠스
  파일을 저장된 그대로(없거나 무효면 {"status", "reason"}) 출력한다.
  켜짐(news_enabled)·한도는 그 계좌의 설정 파일(config/bot_settings.<env>.json)에서 읽는다 - 파일이 없거나 못 읽으면 기본 한도를
  쓰고 미리보기 앞에 그 사실을 한 줄로 알린다.
- 봇과 같은 .env 를 읽는다(NEWS_STANCE_PATH·LOG_DIR 등 경로가 봇과 같아야 같은 파일을 본다). KIS 호출은 없다.
- 출력은 PYTHONIOENCODING 없이도 UTF-8 로 나간다(한글이 깨지지 않게).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from strategy_builder.runtime.logfiles import jsonl_files, open_text, resolve_log_dir  # noqa: E402
from strategy_builder.runtime.news_stance import (  # noqa: E402
    STATUS_LABELS, NewsStanceStore, StanceView, stance_path, write_stance,
)
from strategy_builder.runtime.profile import current, legacy_settings_path  # noqa: E402
from strategy_builder.runtime.settings import BotSettings, resolve_path  # noqa: E402
from strategy_builder.strategies.news import (  # noqa: E402
    ASSESS_CUTOFF, SEOUL, NewsLimits, StanceError, assessed_for, describe_tilt, factor_intensities, format_intensities,
    stance_weights,
)

# 자산배분 계획 기록: (종목 코드 → 기본 비중, 코드 → 이름, 계획 날짜, 시그널 모드 - 기록에 없으면 "")
PlanRow = Tuple[Dict[str, float], Dict[str, str], str, str]


def _now() -> datetime:
    """지금 시각 (서울, 시간대 포함). 테스트가 시계를 바꿔 끼우는 자리."""
    return datetime.now(SEOUL)


def _use_utf8() -> None:
    """표준 출력·오류를 UTF-8 로 맞춘다 (Windows 콘솔·파이프 기본 인코딩이 한글을 못 담을 수 있다). 바꿀 수 없는 스트림은 그대로 둔다."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            with contextlib.suppress(OSError, ValueError):
                stream.reconfigure(encoding="utf-8")


def _limits_text(limits: NewsLimits) -> str:
    """한도를 한 줄 표시로 (예: "기울기 ±10%p · 위성 종목당 5% · 합계 10%")."""
    return f"기울기 ±{limits.tilt_max_pct:g}%p · 위성 종목당 {limits.sat_each_pct:g}% · 합계 {limits.sat_max_pct:g}%"


def _account_news(env: str) -> Tuple[bool, NewsLimits, str]:
    """이 계좌의 (뉴스 스탠스 켜짐 여부, 자산배분 한도, 안내) - 계좌 설정을 읽는 단 한 곳.

    `BotSettings.load()` 로 그 계좌(`KIS_ENV`)의 설정 파일 `news_enabled`·`news_tilt_max_pct`·`news_sat_each_pct`·
    `news_sat_max_pct` 를 읽는다 - 봇이 쓰는 값 그대로다. 파일이 없거나(모의는 예전 공용 파일도 확인) 읽을 수 없으면
    봇이 계좌 기본값으로 도는 것과 같게 켜짐과 기본 한도(`NewsLimits()`)를 쓰고 그 사실을 안내 문구로 돌려준다.

    Args:
        env: 계좌 (demo 또는 real).

    Returns:
        (켜짐 여부, 한도, 안내). 안내는 설정을 정상적으로 읽었으면 빈 문자열, 기본값을 썼으면 한 줄 문장.
    """
    path = resolve_path()
    name = path.name
    if not path.exists() and not (env == "demo" and legacy_settings_path().exists()):
        return True, NewsLimits(), f"한도: 계좌 설정 파일({name})이 없어 기본값 사용 ({_limits_text(NewsLimits())})"
    try:
        settings = BotSettings.load()
    except Exception as e:  # 깨진 JSON·검증 실패·읽기 실패 - 봇처럼 기본값으로 (show 가 설정 파일 때문에 죽지 않게)
        return True, NewsLimits(), (f"한도: 계좌 설정 파일({name})을 읽지 못해 기본값 사용 - {type(e).__name__}: {e} "
                                    f"({_limits_text(NewsLimits())})")
    return settings.news_enabled, settings.news_limits(), ""


# ---- write ----------------------------------------------------------------------------------------


def _reject(message: str) -> int:
    """초안 거부 메시지를 표준 오류에 내고 종료 코드 2 를 돌려준다.

    Args:
        message: 거부 이유 (명령어가 이 문구로 초안을 고친다).

    Returns:
        2.
    """
    print(f"거부: {message}", file=sys.stderr)
    return 2


def _cmd_write(args: argparse.Namespace) -> int:
    """초안 파일을 읽어 검증하고 저장한다.

    초안을 읽거나 검증하다 난 오류(StanceError 든 터무니없는 연도의 OverflowError 든)는 모두 거부(2)이고, 저장하다 난
    OSError 만 저장 실패(1)다.

    Args:
        args: 파싱된 인자 (path, source).

    Returns:
        종료 코드 (0 저장, 1 저장 실패, 2 거부).
    """
    path = Path(args.path)
    try:
        raw: Any = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return _reject(f"초안 파일을 찾을 수 없음: {path}")
    except OSError as e:
        return _reject(f"초안 파일을 읽지 못했습니다: {path} ({e})")
    except (ValueError, RecursionError) as e:  # JSONDecodeError·UnicodeDecodeError, 너무 깊게 중첩된 JSON
        return _reject(f"초안이 올바른 JSON(UTF-8) 이 아닙니다: {e}")
    if args.source and isinstance(raw, dict):
        raw = {**raw, "source": args.source}  # 출처는 호출 쪽이 정한다 (초안의 값을 덮음)
    now = _now()
    try:
        stance = write_stance(raw, now=now)
    except OSError as e:
        print(f"저장 실패: {e}", file=sys.stderr)
        return 1
    except StanceError as e:
        return _reject(str(e))
    except Exception as e:  # 예: 터무니없는 연도의 OverflowError - 검증하다 난 오류는 초안 문제다
        return _reject(f"초안을 해석하지 못했습니다 ({type(e).__name__}: {e}) - 값(특히 날짜·시각)을 확인하세요")
    active = sum(1 for event in stance.events if event.status == "active")
    g = factor_intensities(stance, now.date())
    print(f"저장함: {stance_path()} - 사건 {len(stance.events)}건 (진행 중 {active}건), 요인 세기(자산배분) {format_intensities(g)}")
    return 0


# ---- show -----------------------------------------------------------------------------------------


def _stance_text(path: Path) -> Optional[str]:
    """스탠스 파일 내용을 저장된 그대로 읽는다 (BOM 은 뗀다).

    Args:
        path: 스탠스 파일.

    Returns:
        내용. 읽지 못하면(방금 지워짐 등) None.
    """
    try:
        return path.read_text(encoding="utf-8-sig")
    except OSError:
        return None


def _print_json(view: StanceView) -> int:
    """`show --json`: 스탠스가 있으면(상태가 무엇이든) 파일 내용 그대로, 없으면 {"status", "reason"}.

    Args:
        view: 지금 스탠스 보기.

    Returns:
        0.
    """
    text = _stance_text(stance_path()) if view.stance is not None else None
    if text is None:
        text = json.dumps({"status": view.status, "reason": view.reason}, ensure_ascii=False)
    sys.stdout.write(text if text.endswith("\n") else text + "\n")
    return 0


def _plan_from_line(line: str) -> Optional[PlanRow]:
    """alloc 기록 한 줄이 쓸 만한 `plan` 줄이면 (기본 비중, 이름, 날짜)로 바꾼다.

    Args:
        line: alloc-날짜.jsonl 의 한 줄.

    Returns:
        kind 가 plan 이고 weights 가 비지 않은 {코드: 유한한 수} 인 줄만. 그 밖(깨진 줄·다른 종류·이상한 비중)은 None.
    """
    try:
        row = json.loads(line)
    except ValueError:
        return None
    if not isinstance(row, dict) or row.get("kind") != "plan":
        return None
    weights = row.get("weights")
    if not isinstance(weights, dict) or not weights:
        return None
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in weights.values()):
        return None
    names = row.get("names")
    params = row.get("params")  # 예전 기록은 최상위 signal 이 없고 params.signal 만 있다
    signal = row.get("signal") or (params.get("signal") if isinstance(params, dict) else None)
    return ({str(k): float(v) for k, v in weights.items()},
            {str(k): str(v) for k, v in names.items()} if isinstance(names, dict) else {},
            str(row.get("day") or ""), str(signal or ""))


def _last_plan(log_dir: Path) -> Optional[PlanRow]:
    """자산배분 기록(alloc-날짜.jsonl[.gz])을 최신 파일부터 훑어 마지막 `plan` 줄을 찾는다.

    같은 날 계획이 여러 번 기록됐으면(보류 뒤 재시도) 그 파일의 마지막 것이다. 읽지 못하는 파일은 건너뛴다.

    Args:
        log_dir: 그 계좌의 로그 폴더.

    Returns:
        (기본 비중, 이름, 계획 날짜, 시그널 모드). 계획 기록이 없으면 None.
    """
    for path in reversed(jsonl_files(log_dir, "alloc")):
        found: Optional[PlanRow] = None
        try:
            with open_text(path) as fh:
                for line in fh:
                    found = _plan_from_line(line) or found
        except (OSError, EOFError):  # 읽을 수 없는 파일·끊긴 압축 파일
            continue
        if found is not None:
            return found
    return None


def _preview(env: str, g: Dict[str, float], limits: NewsLimits) -> str:
    """그 계좌의 마지막 계획에 자산배분 요인 세기 G 를 적용한 비중 조정 미리보기 한 줄.

    봇처럼 조정 결과가 한도 검사를 못 넘으면 기본 비중 그대로라고 알린다.

    Args:
        env: 계좌 (demo 또는 real) - 로그 폴더를 정하는 프로필은 호출부가 이미 맞췄다.
        g: 자산배분 요인 세기.
        limits: 기울기·위성 한도.

    Returns:
        "미리보기(<env>): …" 한 줄. 계획 기록이 없으면 "계획 기록 없음".
    """
    head = f"미리보기({env}): "
    plan = _last_plan(resolve_log_dir())
    if plan is None:
        return head + "계획 기록 없음"
    base, names, day, signal = plan
    # 봇(자산배분 실행기)과 같은 조정·검사·되돌림 - rotation 계획은 늘 100% 투자
    core, sats, error = stance_weights(base, g, limits, fully_invested=signal == "rotation")
    body = f"한도 검사 실패 - 기본 비중 그대로 ({error})" if error else describe_tilt(base, core, sats, names)
    return head + body + (f" (계획 {day} 기준)" if day else "")


def _show_lines(env: str, view: StanceView, limits: NewsLimits, note: str = "") -> List[str]:
    """`show` 의 출력 줄들.

    상태(+사유), 작성 시각·출처·사건 수, 자산배분 G, (계좌 설정 대신 기본 한도를 썼다는 안내), 미리보기. 스탠스를
    지금 적용하지 않는 상태(오늘 끔·꺼짐·없음·오래됨·형식 오류)면 미리보기 앞에 "지금은 적용 안 됨" 을 붙인다.

    Args:
        env: 계좌 (demo 또는 real).
        view: 지금 스탠스 보기.
        limits: 한도.
        note: 한도 안내 한 줄 (계좌 설정 파일이 없거나 못 읽어 기본값을 썼을 때, 아니면 빈 문자열). 미리보기 바로 앞에 낸다.

    Returns:
        줄 목록.
    """
    lines = [f"상태: {STATUS_LABELS[view.status]} ({view.status})"]
    if view.reason:
        lines.append(f"사유: {view.reason}")
    if view.stance is not None:
        lines.append(f"작성: {view.stance.created_at:%Y-%m-%d %H:%M} · 출처 {view.stance.source}"
                     f" · 사건 {len(view.stance.events)}건")
    lines.append(f"자산배분: {format_intensities(view.alloc)}")
    if note:
        lines.append(note)
    preview = _preview(env, view.alloc, limits)
    lines.append(preview if view.active else f"(지금은 적용 안 됨 - {view.status}) {preview}")
    return lines


def _cmd_show(args: argparse.Namespace) -> int:
    """지금 스탠스를 읽어 보여 준다 (`--json` 이면 파일 내용).

    Args:
        args: 파싱된 인자 (json). 계좌(`--env`)는 `main` 이 KIS_ENV 로 이미 맞췄다.

    Returns:
        0.
    """
    env = current()
    enabled, limits, note = _account_news(env)
    view = NewsStanceStore(now=_now).view(enabled)
    if args.json:
        return _print_json(view)
    for line in _show_lines(env, view, limits, note):
        print(line)
    return 0


# ---- when -----------------------------------------------------------------------------------------


def window_start(now: datetime) -> datetime:
    """분석 구간의 시작 - now 보다 엄격히 앞선 가장 가까운 평일 15:30 (서울).

    월요일 아침이면 지난 금요일 15:30, 평일 15:30 이후이면 그날 15:30 이다. 지금이 정확히 평일 15:30 이면 "엄격히 앞선"
    이므로 그 전 평일의 15:30 을 돌려준다. 휴장일은 모른다(주말만 건너뛴다).

    Args:
        now: 지금 (시간대 필수, 어느 시간대든 서울로 바꿔 본다).

    Returns:
        서울 시각의 평일 15:30 (now 보다 앞).
    """
    local = now.astimezone(SEOUL)
    day = local.date()
    cutoff = datetime.combine(day, ASSESS_CUTOFF, tzinfo=SEOUL)
    while day.weekday() >= 5 or cutoff >= local:  # 주말이거나 아직 오지 않은(또는 지금인) 15:30 이면 하루 전으로
        day -= timedelta(days=1)
        cutoff = datetime.combine(day, ASSESS_CUTOFF, tzinfo=SEOUL)
    return cutoff


def _cmd_when(args: argparse.Namespace) -> int:
    """지금 시각·분석 구간 시작·평가 대상 거래일을 낸다 (`/news` 가 날짜를 손으로 계산하지 않게).

    Args:
        args: 파싱된 인자 (json). True 면 같은 세 키를 JSON 객체 한 줄로, 아니면 `키=값` 세 줄로 낸다.

    Returns:
        0.
    """
    now = _now().astimezone(SEOUL).replace(microsecond=0)
    values = {
        "now": now.isoformat(timespec="seconds"),
        "window_start": window_start(now).isoformat(timespec="seconds"),
        "assessed_day": assessed_for(now).isoformat(),
    }
    if args.json:
        print(json.dumps(values, ensure_ascii=False))
    else:
        for key, value in values.items():
            print(f"{key}={value}")
    return 0


# ---- 진입점 -----------------------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    """write·show·when 하위 명령을 가진 인자 파서를 만든다."""
    ap = argparse.ArgumentParser(description="뉴스 스탠스 저장(write)·확인(show)·시각 계산(when) - KIS 호출 없음")
    sub = ap.add_subparsers(dest="cmd", required=True)
    w = sub.add_parser("write", help="초안을 검증해 저장 (거부되면 종료 코드 2, 이유는 표준 오류)")
    w.add_argument("path", help="초안 JSON 파일")
    w.add_argument("--source", choices=("scheduled", "manual"), help="초안의 source 를 이 값으로 덮어쓴다")
    s = sub.add_parser("show", help="지금 상태·자산배분 세기·미리보기")
    s.add_argument("--env", choices=("demo", "real"), help="미리보기 계좌 (기본: 현재 프로필 KIS_ENV)")
    s.add_argument("--json", action="store_true", help="현재 스탠스 파일을 그대로 출력 (없거나 무효면 status·reason)")
    t = sub.add_parser("when", help="지금 시각(서울)·분석 구간 시작·평가 대상 거래일")
    t.add_argument("--json", action="store_true", help="now·window_start·assessed_day 를 JSON 객체로 출력")
    return ap


def main(argv: Optional[List[str]] = None) -> int:
    """CLI 진입점.

    Args:
        argv: 인자 목록 (None 이면 sys.argv).

    Returns:
        종료 코드 (write: 0 저장 / 1 저장 실패 / 2 거부, show·when: 0).

    Raises:
        SystemExit: 인자 오류 (argparse, 종료 코드 2).
    """
    _use_utf8()
    args = _build_parser().parse_args(argv)
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")  # 봇과 같은 NEWS_STANCE_PATH·LOG_DIR (이미 정해진 환경변수는 덮지 않는다)
    if args.cmd == "show" and args.env:
        os.environ["KIS_ENV"] = args.env  # 계좌별 로그 폴더 logs/<env>·'오늘 끄기' 상태
    if args.cmd == "write":
        return _cmd_write(args)
    return _cmd_when(args) if args.cmd == "when" else _cmd_show(args)


if __name__ == "__main__":
    raise SystemExit(main())
