"""
분석용 구조화 로그 파일 (에러 피드백 루프의 입력)

logs/
  bot-YYYY-MM-DD.jsonl      INFO 이상 전체 로그 (1줄 = JSON 1개)
  errors-YYYY-MM-DD.jsonl   WARNING 이상 + 스택 트레이스
  events-YYYY-MM-DD.jsonl   봇 이벤트 (주문·검토·킬 스위치·세션) - BOT_STATE.add_event 가 기록
  reports/report-YYYY-MM-DD.md  분석 보고서 (log_analysis.write_report)

- 날짜가 바뀌면 새 파일로 넘어간다. 파일 이름을 바꾸는 로테이션을 쓰지 않아 Windows 에서
  다른 프로세스가 파일을 열고 있어도 안전하다.
- 보관: 운영 로그(bot·errors)는 LOG_RETENTION_DAYS(기본 30)보다 오래되면 날짜가 바뀔 때 삭제한다.
  연구·감사 데이터(events·ticks·shadow)는 DATA_RETENTION_DAYS(기본 0 = 지우지 않음)를 따른다 - 틱 기록이
  쌓여야 파라미터를 재조정할 수 있고, 이벤트는 실제 주문의 유일한 자체 기록이라서. 오래된 틱은
  `compress_old_files` 로 gzip(.jsonl.gz) 하며, 읽는 쪽은 `open_text`·`jsonl_files` 로 두 형식을 같이 읽는다.
- 설정: LOG_DIR(기본 <프로젝트>/logs), LOG_RETENTION_DAYS, DATA_RETENTION_DAYS.
"""

from __future__ import annotations

import gzip
import json
import logging
import os
import re
import shutil
import sys
import threading
import traceback
from datetime import date, datetime, timedelta
from pathlib import Path
from types import TracebackType
from typing import IO, TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple, Type

from strategy_builder.envutil import env_int, env_str

from .profile import PROJECT_ROOT

if TYPE_CHECKING:
    import asyncio

_FILE_RE = re.compile(r"^(?P<prefix>[a-z]+)-(?P<date>\d{4}-\d{2}-\d{2})\.jsonl(?P<gz>\.gz)?$")

# 분석에 쓸모없는 고빈도 로그
EXCLUDED_LOGGERS = ("uvicorn.access", "httpx", "httpcore", "urllib3")


def resolve_log_dir(log_dir: Optional[str | Path] = None) -> Path:
    """명시 경로 > LOG_DIR 환경변수 > logs/<프로필>(demo·real 분리)

    Args:
        log_dir: 명시 경로 (상대 경로면 프로젝트 루트 기준).

    Returns:
        절대 경로 (폴더를 만들지는 않는다).
    """
    from .profile import log_subdir

    raw = log_dir or env_str("LOG_DIR") or log_subdir()
    path = Path(raw)
    return path if path.is_absolute() else PROJECT_ROOT / path


def retention_days() -> int:
    """운영 로그(bot·errors) 보관 일수 (LOG_RETENTION_DAYS, 기본 30, 허용 1~3650)."""
    return env_int("LOG_RETENTION_DAYS", 30, 1, 3650)


def data_retention_days() -> int:
    """연구·감사 데이터(events·ticks·shadow) 보관 일수 (DATA_RETENTION_DAYS, 기본 0 = 지우지 않음, 허용 0~36500)."""
    return env_int("DATA_RETENTION_DAYS", 0, 0, 36500)


def compress_old_files(log_dir: Path, prefix: str, older_than_days: int, today: Optional[date] = None) -> int:
    """prefix-날짜.jsonl 중 older_than_days 일보다 오래된 것을 .jsonl.gz 로 압축하고 원본을 지운다.

    압축은 임시 파일에 쓴 뒤 이름을 바꾼다(중간에 끊겨도 반쪽 .gz 가 남지 않게). 압축·삭제에 실패한 파일은
    원본을 그대로 두고 다음에 다시 시도한다(예외를 올리지 않음). 큰 파일을 다루므로 이벤트 루프에서는
    asyncio.to_thread 로 부른다.

    Args:
        log_dir: 로그 폴더.
        prefix: 파일 이름 앞부분 (예: "ticks").
        older_than_days: 이 일수보다 오래된 날짜만 (오늘·최근 파일은 봇이 아직 쓰거나 다시 읽는다).
        today: 기준 날짜 (기본 오늘).

    Returns:
        압축한 파일 수.
    """
    cutoff = (today or date.today()) - timedelta(days=older_than_days)
    done = 0
    for f in sorted(Path(log_dir).glob(f"{prefix}-*.jsonl")):
        m = _FILE_RE.match(f.name)
        if not m or not f.is_file():
            continue
        try:
            if date.fromisoformat(m.group("date")) >= cutoff:
                continue
        except ValueError:
            continue
        gz = f.with_name(f.name + ".gz")
        tmp = f.with_name(f.name + ".gz.tmp")
        try:
            with f.open("rb") as src, gzip.open(tmp, "wb") as dst:
                shutil.copyfileobj(src, dst, 1024 * 1024)
            os.replace(tmp, gz)
            f.unlink()
            done += 1
        except OSError as e:
            logging.getLogger(__name__).warning("로그 압축 실패 - 원본을 그대로 둡니다 (%s): %s", f.name, e)
            try:
                tmp.unlink()
            except OSError:
                pass
    return done


def open_text(path: str | Path) -> IO[str]:
    """JSONL 파일을 UTF-8 텍스트로 연다. .gz 면 풀어서 읽고, 원래 이름이 없으면 압축된 이름(.gz)을 찾는다.

    Args:
        path: 파일 경로 (예: logs/real/ticks-2026-10-01.jsonl - 압축됐으면 같은 이름의 .gz 를 연다).

    Returns:
        텍스트 파일 객체 (with 문으로 닫는다).

    Raises:
        OSError: 두 이름 모두 없거나 읽을 수 없을 때.
    """
    p = Path(path)
    if p.suffix != ".gz" and not p.exists() and p.with_name(p.name + ".gz").exists():
        p = p.with_name(p.name + ".gz")
    if p.suffix == ".gz":
        return gzip.open(p, "rt", encoding="utf-8", errors="replace")
    return p.open(encoding="utf-8", errors="replace")


def jsonl_files(log_dir: str | Path, prefix: str) -> List[Path]:
    """prefix-날짜.jsonl / .jsonl.gz 파일을 날짜순으로 (같은 날짜가 둘 다 있으면 압축 전 원본 하나만).

    Args:
        log_dir: 로그 폴더.
        prefix: 파일 이름 앞부분 (예: "ticks").

    Returns:
        경로 목록 (날짜 오름차순).
    """
    by_date: Dict[str, Path] = {}
    for f in Path(log_dir).glob(f"{prefix}-*.jsonl*"):
        m = _FILE_RE.match(f.name)
        if m and m.group("prefix") == prefix and (m.group("date") not in by_date or not m.group("gz")):
            by_date[m.group("date")] = f
    return [by_date[d] for d in sorted(by_date)]


# =============================================================================
# JSON 포맷
# =============================================================================

def record_to_dict(record: logging.LogRecord) -> Dict[str, Any]:
    """로그 레코드 → JSON 한 줄용 dict.

    오류 분석이 쓰는 위치(module·func·line)를 담고, 예외가 있으면 exc_type·exc(스택 전문)를,
    extra={"ctx": {...}} 로 준 문맥이 있으면 ctx 를 붙인다.

    Args:
        record: 로그 레코드.

    Returns:
        ts·level·logger·msg·module·func·line·thread (+ exc_type·exc·ctx).
    """
    try:
        msg = record.getMessage()
    except Exception:  # 포맷 인자 오류가 로깅을 죽이지 않도록
        msg = str(record.msg)
    data: Dict[str, Any] = {
        "ts": datetime.fromtimestamp(record.created).isoformat(timespec="milliseconds"),
        "level": record.levelname,
        "logger": record.name,
        "msg": msg,
        "module": record.module,
        "func": record.funcName,
        "line": record.lineno,
        "thread": record.threadName,
    }
    if record.exc_info and record.exc_info[0] is not None:
        data["exc_type"] = record.exc_info[0].__name__
        data["exc"] = "".join(traceback.format_exception(*record.exc_info)).rstrip()
    ctx = getattr(record, "ctx", None)  # logger.info(..., extra={"ctx": {...}})
    if isinstance(ctx, dict):
        data["ctx"] = ctx
    return data


class JsonFormatter(logging.Formatter):
    """레코드를 JSON 한 줄로 만드는 포매터 (한글 그대로, 직렬화 불가 값은 str)."""

    def format(self, record: logging.LogRecord) -> str:
        """record_to_dict 결과를 JSON 문자열로."""
        return json.dumps(record_to_dict(record), ensure_ascii=False, default=str)


# =============================================================================
# 날짜별 JSONL 파일 핸들러
# =============================================================================

class DailyJsonlWriter:
    """prefix-YYYY-MM-DD.jsonl 에 한 줄씩 추가 (스레드 안전, 날짜 바뀌면 새 파일 + 보관기간 정리)"""

    def __init__(self, log_dir: Path, prefix: str, keep_days: int, today: Callable[[], date] = date.today) -> None:
        """
        Args:
            log_dir: 로그 폴더 (첫 기록 때 만든다).
            prefix: 파일 이름 앞부분 (bot / errors / events / ticks / shadow).
            keep_days: 보관 일수 (날짜가 바뀌어 새 파일을 열 때 이보다 오래된 파일 삭제). 0 이하면 지우지 않는다.
            today: 오늘 날짜 함수 (테스트에서 날짜 전환을 흉내 낼 때 바꾼다).
        """
        self.log_dir = Path(log_dir)
        self.prefix = prefix
        self.keep_days = keep_days
        self._today = today
        self._date: Optional[date] = None
        self._fh: Optional[IO[str]] = None
        self._lock = threading.Lock()

    def path_for(self, d: date) -> Path:
        """d 날짜의 파일 경로 (prefix-YYYY-MM-DD.jsonl)."""
        return self.log_dir / f"{self.prefix}-{d.isoformat()}.jsonl"

    def write_line(self, line: str) -> None:
        """한 줄을 추가하고 즉시 flush 한다. 날짜가 바뀌었으면 새 파일을 연다.

        Args:
            line: 개행 없는 JSON 문자열.

        Raises:
            OSError: 폴더 생성·파일 쓰기 실패.
        """
        with self._lock:
            d = self._today()
            fh = self._fh if d == self._date and self._fh is not None else self._open(d)
            fh.write(line + "\n")
            fh.flush()  # 강제 종료돼도 남도록 (분석 목적상 유실 방지가 우선)

    def _open(self, d: date) -> IO[str]:
        """d 날짜 파일을 추가 모드로 연다. 마지막 줄이 잘려 있으면 개행을 보충하고 보관기간 정리를 한다.

        Returns:
            새로 연 파일 핸들 (``self._fh`` 와 같다).
        """
        if self._fh is not None:
            self._fh.close()
        self.log_dir.mkdir(parents=True, exist_ok=True)
        path = self.path_for(d)
        needs_newline = False
        if path.exists() and path.stat().st_size > 0:
            with path.open("rb") as f:  # 강제 종료로 잘린 마지막 줄에 새 줄이 붙지 않도록
                f.seek(-1, os.SEEK_END)
                needs_newline = f.read(1) != b"\n"
        fh = path.open("a", encoding="utf-8")
        self._fh = fh
        if needs_newline:
            fh.write("\n")
        self._date = d
        self._cleanup(d)
        return fh

    def _cleanup(self, today: date) -> None:
        """이 prefix 의 파일(압축본 포함) 중 keep_days 보다 오래된 것을 지운다 (0 이하면 보관, 삭제 실패는 무시)."""
        if self.keep_days <= 0:
            return
        cutoff = today - timedelta(days=self.keep_days)
        for f in self.log_dir.glob(f"{self.prefix}-*.jsonl*"):
            m = _FILE_RE.match(f.name)
            if not m or m.group("prefix") != self.prefix:
                continue
            try:
                if date.fromisoformat(m.group("date")) < cutoff:
                    f.unlink()
            except (ValueError, OSError):
                pass

    def close(self) -> None:
        """열린 파일을 닫는다 (다음 write_line 때 다시 연다)."""
        with self._lock:
            if self._fh is not None:
                self._fh.close()
                self._fh = None


class DailyJsonlHandler(logging.Handler):
    """로그 레코드를 DailyJsonlWriter 로 날짜별 JSONL 파일에 쓰는 핸들러 (고빈도 제외 로거는 건너뜀)."""

    def __init__(self, writer: DailyJsonlWriter, level: int) -> None:
        """
        Args:
            writer: 기록할 날짜별 파일.
            level: 받을 최소 로그 수준 (bot=INFO, errors=WARNING).
        """
        super().__init__(level)
        self.writer = writer
        self.setFormatter(JsonFormatter())

    def emit(self, record: logging.LogRecord) -> None:
        """JSON 한 줄로 기록한다. 실패는 handleError 로 넘겨 앱을 죽이지 않는다."""
        if record.name.startswith(EXCLUDED_LOGGERS):
            return
        try:
            self.writer.write_line(self.format(record))
        except Exception:
            self.handleError(record)

    def close(self) -> None:
        """파일을 닫고 핸들러를 해제한다."""
        self.writer.close()
        super().close()


class EventFileSink:
    """BOT_STATE 이벤트를 events-YYYY-MM-DD.jsonl 에 기록"""

    def __init__(self, writer: DailyJsonlWriter) -> None:
        """
        Args:
            writer: events 날짜별 파일.
        """
        self.writer = writer

    def __call__(self, event: Dict[str, Any]) -> None:
        """이벤트 1건을 JSON 한 줄로 기록한다. 파일 오류는 로그만 남기고 삼킨다 (봇 동작을 막지 않게)."""
        try:
            self.writer.write_line(json.dumps(event, ensure_ascii=False, default=str))
        except OSError as e:
            logging.getLogger(__name__).error("이벤트 파일 기록 실패: %s", e)


# =============================================================================
# 설치 / 해제
# =============================================================================

_installed: List[logging.Handler] = []


def setup_file_logging(log_dir: Optional[str | Path] = None, keep_days: Optional[int] = None) -> Path:
    """
    루트 로거에 bot-/errors- 핸들러를 달고 이벤트 파일 싱크를 연결한다.
    다시 호출하면 이전 설정을 해제하고 새로 설치한다 (idempotent).
    전역 예외 훅(sys·threading)도 설치한다. 대시보드 lifespan 과 main.main()(CLI)에서만 부른다 (run_bot 은 아님).
    이벤트 파일은 실제 주문의 기록이라 운영 로그 보관 기간이 아니라 DATA_RETENTION_DAYS 를 따른다.

    Args:
        log_dir: 로그 폴더 (None 이면 resolve_log_dir 규칙).
        keep_days: bot·errors 보관 일수 (None 이면 LOG_RETENTION_DAYS).

    Returns:
        실제 로그 폴더 경로.
    """
    from .state import BOT_STATE

    teardown_file_logging()
    path = resolve_log_dir(log_dir)
    keep = keep_days or retention_days()
    root = logging.getLogger()
    if root.level == logging.NOTSET or root.level > logging.INFO:
        root.setLevel(logging.INFO)

    all_handler = DailyJsonlHandler(DailyJsonlWriter(path, "bot", keep), logging.INFO)
    err_handler = DailyJsonlHandler(DailyJsonlWriter(path, "errors", keep), logging.WARNING)
    for h in (all_handler, err_handler):
        root.addHandler(h)
        _installed.append(h)
    BOT_STATE.set_event_sink(EventFileSink(DailyJsonlWriter(path, "events", data_retention_days())))
    _install_exception_hooks()
    logging.getLogger(__name__).info("분석용 로그 파일 기록 시작: %s (보관 %d일)", path, keep)
    return path


def _install_exception_hooks() -> None:
    """처리되지 않은 예외(메인·워커 스레드)도 스택과 함께 errors 파일에 남긴다"""
    global _prev_hooks
    log = logging.getLogger("unhandled")
    if _prev_hooks is None:  # 두 번 설치해도 원래 훅을 잃지 않게
        _prev_hooks = (sys.excepthook, threading.excepthook)
    prev_sys, prev_thread = _prev_hooks

    def sys_hook(exc_type: Type[BaseException], exc: BaseException, tb: Optional[TracebackType]) -> None:
        """메인 스레드 미처리 예외를 CRITICAL 로 남기고 이전 훅을 부른다 (Ctrl+C 는 기록하지 않음)."""
        if not issubclass(exc_type, KeyboardInterrupt):
            log.critical("처리되지 않은 예외: %s", exc, exc_info=(exc_type, exc, tb))
        prev_sys(exc_type, exc, tb)

    def thread_hook(args: threading.ExceptHookArgs) -> None:
        """워커 스레드 미처리 예외를 CRITICAL 로 남기고 이전 훅을 부른다 (SystemExit 는 기록하지 않음)."""
        if args.exc_type is not SystemExit:
            log.critical("스레드 %s 예외: %s", getattr(args.thread, "name", "?"), args.exc_value,
                         exc_info=args.exc_value)  # 예외 객체가 자기 트레이스백을 들고 있다
        prev_thread(args)  # 기본 동작(표준 오류 출력)도 유지

    sys.excepthook = sys_hook
    threading.excepthook = thread_hook


_prev_hooks: Optional[Tuple[Any, Any]] = None


def asyncio_exception_handler(loop: "asyncio.AbstractEventLoop", context: Dict[str, Any]) -> None:
    """loop.set_exception_handler 용 - 태스크에서 새어 나온 예외를 로그 파일에 남긴다

    Args:
        loop: 예외가 난 이벤트 루프 (사용하지 않음, 핸들러 시그니처 규약).
        context: asyncio 예외 문맥 (message, 있으면 exception).
    """
    exc = context.get("exception")
    logging.getLogger("unhandled").critical(
        "asyncio 예외: %s", context.get("message"),
        exc_info=(type(exc), exc, exc.__traceback__) if exc else None,
    )


def teardown_file_logging() -> None:
    """setup_file_logging 이 단 핸들러·이벤트 싱크·예외 훅을 해제하고 원래 훅을 복원한다 (여러 번 불러도 안전)."""
    from .state import BOT_STATE

    root = logging.getLogger()
    while _installed:
        h = _installed.pop()
        root.removeHandler(h)
        h.close()
    sink = BOT_STATE.event_sink
    if isinstance(sink, EventFileSink):
        sink.writer.close()
    BOT_STATE.set_event_sink(None)
    global _prev_hooks
    if _prev_hooks is not None:
        sys.excepthook, threading.excepthook = _prev_hooks
        _prev_hooks = None
