"""
뉴스 자동 분석 - 실전 대시보드가 평일 아침 `claude -p "/news --scheduled"` 를 직접 돌려 뉴스 스탠스 파일을 갱신한다.

설계: `docs/superpowers/specs/2026-11-27-news-auto-run-design.md` (대시보드가 Claude 데스크톱 앱 없이 스탠스를 만든다).

- 판단(`decide`)은 순수 함수다 (시각·설정·스탠스 작성 시각·오늘 시도 기록·실행 중·잠금). 창은 평일 09:10 ≤ 지금 < 15:00,
  '오늘 스탠스 있음' = 작성 시각 ≥ 오늘 09:00, 하루 최대 2번, 다음 시도는 직전 시도가 끝난 30분 뒤.
- 시도 기록(`news_log_dir()/auto-state.json`)과 잠금(`auto.lock`)은 파일이라 두 대시보드가 함께 켜져 있거나
  다시 켜도 같은 기록을 본다. 잠금은 30분이 넘으면 낡은 것으로 무시한다.
- 성공 = 시작 뒤 작성된 스탠스가 있다 (종료 코드와 무관). 실패·시간 초과·CLI 없음은 모두 시도 1번으로 세고
  '실패 = 중립(기존 스탠스 그대로)' 이다 - 봇과 대시보드를 막지 않는다 (뉴스 스탠스 계약, MEMORY §3-9).
- 자식 프로세스는 파일로만 출력하고(파이프 금지), `.env` 의 비밀 키는 환경에서 뺀다 (CLI 인증 토큰만 남김).
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import shutil
import subprocess
import sys
import threading
from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Protocol, Sequence

from dotenv import dotenv_values

from strategy_builder.envutil import env_str
from strategy_builder.strategies.news import SEOUL, Stance

from .news_stance import NEWS, _atomic_write_text, news_log_dir
from .profile import PROJECT_ROOT
from .state import BOT_STATE

logger = logging.getLogger(__name__)

START = time(9, 10)  # 이 시각부터 시작
END = time(15, 0)  # 이 시각부터는 오늘 하지 않음
FRESH_FROM = time(9, 0)  # 오늘 이 시각 이후에 저장된 스탠스가 있으면 할 일이 없다
MAX_ATTEMPTS = 2
RETRY_AFTER = timedelta(minutes=30)
TIMEOUT = timedelta(minutes=20)
LOCK_STALE = timedelta(minutes=30)
CHECK_SEC = 60  # 대시보드 확인 주기 (초)
PROMPT = "/news --scheduled"
KEEP_ENV = ("CLAUDE_CODE_OAUTH_TOKEN",)  # .env 에 있어도 자식에게 남기는 키 (CLI 무인 인증)

OFF = "off"
WAITING = "waiting"
RUNNING = "running"
DONE = "done"
FAILED = "failed"
IDLE = "idle"
STATE_LABELS: Dict[str, str] = {
    OFF: "꺼짐", WAITING: "대기", RUNNING: "실행 중", DONE: "완료", FAILED: "실패", IDLE: "오늘 없음",
}

_IS_WINDOWS = sys.platform == "win32"
_REASON_CHARS = 200


@dataclass(frozen=True)
class DayState:
    """오늘의 시도 기록.

    Attributes:
        day: 서울 날짜 (YYYY-MM-DD).
        attempts: 오늘 시작한 횟수 (CLI 없음·실행 실패도 센다).
        last_started_at: 마지막 시도 시작 시각.
        last_finished_at: 마지막 시도 끝 시각.
        last_ok: 마지막 시도 성공 여부.
        last_message: 마지막 시도의 실패 이유 (성공이면 빈 문자열).
    """

    day: str
    attempts: int = 0
    last_started_at: Optional[datetime] = None
    last_finished_at: Optional[datetime] = None
    last_ok: Optional[bool] = None
    last_message: str = ""


@dataclass(frozen=True)
class AutoStatus:
    """한 시점의 자동 분석 판단 결과 (화면 표시와 시작 여부).

    Attributes:
        enabled: 설정으로 켜져 있는가.
        state: OFF / WAITING / RUNNING / DONE / FAILED / IDLE.
        attempts: 오늘 시작한 횟수.
        started_at: 마지막 시도 시작 시각.
        finished_at: 마지막 시도 끝 시각.
        message: 화면에 보일 한 줄 설명.
        start: 지금 시작해야 하는가 (`decide` 만 True 로 만든다).
    """

    enabled: bool
    state: str
    attempts: int
    started_at: Optional[datetime]
    finished_at: Optional[datetime]
    message: str
    start: bool = False


def _hm(t: Optional[datetime]) -> str:
    """HH:MM 문구 (None 이면 '-')."""
    return "-" if t is None else f"{t:%H:%M}"


def decide(now: datetime, enabled: bool, stance_created_at: Optional[datetime], day: DayState, running: bool,
           lock_held: bool) -> AutoStatus:
    """지금 무엇을 해야 하는지 정한다 (순수 함수, 위 조건이 이긴다).

    Args:
        now: 지금 (서울 시간대).
        enabled: 설정 `news_auto` 와 `news_enabled` 가 둘 다 켜졌는가.
        stance_created_at: 지금 스탠스 파일의 작성 시각 (없거나 못 읽으면 None).
        day: 오늘의 시도 기록.
        running: 이 프로세스가 자식을 돌리는 중인가.
        lock_held: 다른 프로세스가 잠금을 쥐고 있는가.

    Returns:
        판단 결과 (`start` 가 True 면 호출부가 시작한다).
    """
    def out(state: str, message: str, start: bool = False) -> AutoStatus:
        """공통 필드를 채워 결과를 만든다."""
        return AutoStatus(enabled, state, day.attempts, day.last_started_at, day.last_finished_at, message, start)

    if running:
        return out(RUNNING, f"{_hm(day.last_started_at)} 시작, 실행 중 ({day.attempts}/{MAX_ATTEMPTS})")
    if not enabled:
        return out(OFF, "설정에서 꺼짐 (뉴스 자동 분석·뉴스 스탠스 적용 둘 다 켜야 함)")
    today_fresh = datetime.combine(now.date(), FRESH_FROM, tzinfo=SEOUL)
    if stance_created_at is not None and stance_created_at >= today_fresh:
        started = day.last_started_at
        if day.last_ok and started is not None and started.replace(microsecond=0) <= stance_created_at:
            return out(DONE, f"{_hm(started)} 시작 → {_hm(day.last_finished_at or stance_created_at)} 완료")
        return out(DONE, f"오늘 {_hm(stance_created_at)} 에 저장된 스탠스가 있음")
    if now.weekday() >= 5:
        return out(IDLE, "평일에만 실행")
    if day.attempts >= MAX_ATTEMPTS:
        return out(FAILED, f"{MAX_ATTEMPTS}번 모두 실패 - 오늘은 더 하지 않음 ({day.last_message})")
    if now.time() < START:
        return out(WAITING, f"{START:%H:%M} 에 시작")
    if now.time() >= END:
        return out(IDLE, f"{END:%H:%M} 이후라 오늘은 하지 않음")
    if day.last_finished_at is not None and day.last_finished_at + RETRY_AFTER > now:
        retry = day.last_finished_at + RETRY_AFTER
        return out(WAITING, f"{day.attempts}번 실패 - {_hm(retry)} 에 다시 ({day.last_message})")
    if lock_held:
        return out(WAITING, "다른 프로세스가 분석 중")
    return out(WAITING, "곧 시작", start=True)


# ---- CLI 찾기·환경·프로세스 -------------------------------------------------------------------------------


def find_cli() -> Optional[str]:
    """Claude Code CLI 실행 파일 (환경변수·.env 의 NEWS_CLAUDE_CMD > PATH 의 claude).

    Returns:
        실행 파일 경로·이름. 못 찾으면 None.
    """
    configured = env_str("NEWS_CLAUDE_CMD")
    if configured:
        return shutil.which(configured) or configured  # 이름만(`claude`)이어도 되고, 못 풀면 값 그대로
    return shutil.which("claude")


def child_env(base: Mapping[str, str], env_file: Path) -> Dict[str, str]:
    """자식 프로세스 환경 - 부모 환경에서 `.env` 의 키를 (대소문자 무시) 빼고 `KEEP_ENV` 만 남긴다.

    봇 비밀(앱키·웹후크)이 자식에게 새지 않게 한다. 값은 읽지 않고 키 이름만 쓴다.

    Args:
        base: 부모 환경 (보통 `os.environ`).
        env_file: `.env` 경로 (없으면 아무것도 빼지 않는다).

    Returns:
        자식에게 줄 환경.
    """
    drop = {k.upper() for k in dotenv_values(env_file)} - {k.upper() for k in KEEP_ENV}
    return {k: v for k, v in base.items() if k.upper() not in drop}


class Proc(Protocol):
    """자식 프로세스 핸들 (실제는 `_CliProc`, 테스트는 가짜)."""

    def poll(self) -> Optional[int]:
        """종료 코드 (실행 중이면 None)."""
        ...

    def kill_tree(self) -> None:
        """자식과 그 하위 프로세스를 모두 끝낸다."""
        ...


class _CliProc:
    """`subprocess.Popen` 을 `Proc` 으로 감싼다."""

    def __init__(self, popen: subprocess.Popen[Any]) -> None:
        """감쌀 Popen.

        Args:
            popen: 실행 중인 자식.
        """
        self._p = popen

    def poll(self) -> Optional[int]:
        """종료 코드 (실행 중이면 None)."""
        return self._p.poll()

    def kill_tree(self) -> None:
        """Windows 는 `taskkill /T /F` (하위 프로세스까지, 30초 제한), 그 밖은 kill. 이어 5초까지 기다린다.

        taskkill 이 시간 초과·실행 실패면 기록만 하고 `kill` 로 이어간다 (잠금을 쥔 채 멈추지 않게). 대기 시간 초과는 삼킨다.
        """
        if _IS_WINDOWS:
            try:
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(self._p.pid)], capture_output=True,
                               timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except (subprocess.TimeoutExpired, OSError) as e:
                logger.warning("taskkill 실패 - kill 로 대신함: %s", e)
                self._p.kill()
        else:
            self._p.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            self._p.wait(timeout=5)


def spawn_cli(cmd: Sequence[str], cwd: Path, env: Mapping[str, str], log_path: Path) -> Proc:
    """CLI 를 띄운다. 출력은 파이프 없이 로그 파일로만 (stdout·stderr 같은 파일, stdin 없음).

    Args:
        cmd: 명령과 인자.
        cwd: 작업 폴더.
        env: 자식 환경.
        log_path: 출력 로그 파일 (폴더는 만든다).

    Returns:
        자식 핸들.

    Raises:
        OSError: 실행 파일을 띄우지 못했을 때.
    """
    log_path.parent.mkdir(parents=True, exist_ok=True)
    flags = subprocess.CREATE_NO_WINDOW if _IS_WINDOWS else 0  # type: ignore[attr-defined, unused-ignore]  # 윈도우에만 있음
    with open(log_path, "wb") as f:  # 자식이 핸들을 물려받으므로 부모 쪽은 바로 닫아도 된다
        popen = subprocess.Popen(
            list(cmd), cwd=cwd, env=dict(env), stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.STDOUT,
            creationflags=flags)
    return _CliProc(popen)


# ---- 시도 기록 파일 ---------------------------------------------------------------------------------------


def _parse_time(raw: Any) -> Optional[datetime]:
    """ISO 시각 문자열 → 서울 시각 (시간대 없으면 서울로 본다). 없으면 None, 잘못된 값은 ValueError."""
    if raw is None:
        return None
    t = datetime.fromisoformat(raw)
    return (t.replace(tzinfo=SEOUL) if t.tzinfo is None else t).astimezone(SEOUL)


def _day_to_json(day: DayState) -> str:
    """시도 기록을 JSON 문자열로 (시각은 초 단위 ISO)."""
    def iso(t: Optional[datetime]) -> Optional[str]:
        """시각 → ISO 문자열."""
        return None if t is None else t.isoformat(timespec="seconds")

    return json.dumps({
        "day": day.day, "attempts": day.attempts, "last_started_at": iso(day.last_started_at),
        "last_finished_at": iso(day.last_finished_at), "last_ok": day.last_ok, "last_message": day.last_message,
    }, ensure_ascii=False, indent=1) + "\n"


def _day_from_json(text: str, today: str) -> DayState:
    """JSON 문자열 → 시도 기록. 깨졌거나 다른 날이면 오늘의 빈 기록.

    Args:
        text: 기록 파일 내용.
        today: 오늘 날짜 (YYYY-MM-DD).

    Returns:
        오늘의 시도 기록.
    """
    try:
        data = json.loads(text)
        if not isinstance(data, dict) or data.get("day") != today:
            return DayState(today)
        ok = data.get("last_ok")
        return DayState(
            today, int(data.get("attempts", 0)), _parse_time(data.get("last_started_at")),
            _parse_time(data.get("last_finished_at")), ok if isinstance(ok, bool) else None,
            str(data.get("last_message") or ""))
    except (ValueError, TypeError):
        return DayState(today)


def _now_seoul() -> datetime:
    """지금 (서울)."""
    return datetime.now(SEOUL)


def _view_stance() -> Optional[Stance]:
    """지금 스탠스 파일의 검증된 스탠스 (없거나 못 읽으면 None)."""
    return NEWS.view(True).stance


class NewsAutoRunner:
    """뉴스 자동 분석 실행기 - `tick` 이 판단하고 시작·마무리한다 (대시보드가 1분마다 부른다). 스레드 안전.

    한 번에 자식 하나만 돌린다. `status` 는 읽기만 한다 (잠금·시작·기록 쓰기 없음).
    """

    def __init__(self, *, now: Callable[[], datetime] = _now_seoul,
                 spawn: Callable[[Sequence[str], Path, Mapping[str, str], Path], Proc] = spawn_cli,
                 current_stance: Callable[[], Optional[Stance]] = _view_stance,
                 find: Callable[[], Optional[str]] = find_cli, timeout: timedelta = TIMEOUT) -> None:
        """실행기 (협력 객체는 테스트가 바꾼다).

        Args:
            now: 지금 시각 (서울).
            spawn: 자식을 띄우는 함수.
            current_stance: 지금 스탠스를 읽는 함수.
            find: CLI 를 찾는 함수.
            timeout: 한 번의 실행 시간 제한.
        """
        self._now = now
        self._spawn = spawn
        self._current_stance = current_stance
        self._find = find
        self._timeout = timeout
        self._mu = threading.Lock()
        self._proc: Optional[Proc] = None
        self._started: Optional[datetime] = None
        self._log_path: Optional[Path] = None
        self._day: Optional[DayState] = None  # 실행 중인 시도의 기록
        self._memory: Optional[DayState] = None  # 마지막으로 저장하려던 기록 (파일 쓰기 실패 대비)

    # -- 파일 -----------------------------------------------------------------

    @staticmethod
    def _lock_path() -> Path:
        """잠금 파일 경로 (호출 때마다 NEWS_LOG_DIR 을 반영)."""
        return news_log_dir() / "auto.lock"

    @staticmethod
    def _state_path() -> Path:
        """시도 기록 파일 경로."""
        return news_log_dir() / "auto-state.json"

    def _load_day(self, now: datetime) -> DayState:
        """오늘의 시도 기록 (파일, 없음·깨짐·다른 날이면 빈 기록). 파일 쓰기가 실패했었다면 메모리 값이 더 크면 그것."""
        today = now.date().isoformat()
        try:
            day = _day_from_json(self._state_path().read_text(encoding="utf-8"), today)
        except (OSError, ValueError):  # UTF-8 이 아닌 파일(UnicodeDecodeError)도 깨진 파일처럼 빈 기록
            day = DayState(today)
        mem = self._memory
        if mem is not None and mem.day == today and mem.attempts > day.attempts:
            return mem
        return day

    def _save_day(self, day: DayState) -> None:
        """시도 기록을 저장한다 (실패는 경고만 - 이 프로세스에서는 메모리로 횟수를 지킨다)."""
        self._memory = day
        try:
            _atomic_write_text(self._state_path(), _day_to_json(day))
        except OSError as e:
            logger.warning("뉴스 자동 분석 시도 기록 저장 실패: %s", e)

    def _lock_held(self, now: datetime) -> bool:
        """다른 프로세스가 (30분 안에 만든) 잠금을 쥐고 있는가. 내가 실행 중이면 호출하지 않는다."""
        try:
            mtime = self._lock_path().stat().st_mtime
        except OSError:  # 없음(FileNotFoundError) 포함 - 잡히지 않은 것
            return False
        return now.timestamp() - mtime <= LOCK_STALE.total_seconds()

    def _acquire_lock(self, now: datetime) -> bool:
        """잠금을 만든다 (O_EXCL). 낡은 잠금은 지우고 진행. 이미 있거나 만들지 못하면 False."""
        path = self._lock_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists() and not self._lock_held(now):
                path.unlink(missing_ok=True)
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            return False
        except OSError as e:
            logger.warning("뉴스 자동 분석 잠금을 만들지 못함: %s", e)
            return False
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps({"pid": os.getpid(), "at": now.isoformat(timespec="seconds")}))
        return True

    def _release_lock(self) -> None:
        """잠금을 지운다 (없어도 무방)."""
        with contextlib.suppress(OSError):
            self._lock_path().unlink(missing_ok=True)

    # -- 판단 -----------------------------------------------------------------

    def _read_stance(self) -> Optional[Stance]:
        """지금 스탠스 (읽기 실패 = 없음)."""
        try:
            return self._current_stance()
        except Exception as e:  # 뉴스 스탠스 계약: 어떤 실패도 중립
            logger.warning("뉴스 자동 분석 - 스탠스를 읽지 못함: %s", e)
            return None

    def _stance_time(self) -> Optional[datetime]:
        """지금 스탠스의 작성 시각 (없으면 None)."""
        stance = self._read_stance()
        return None if stance is None else stance.created_at

    def _decide(self, now: datetime, enabled: bool) -> AutoStatus:
        """현재 상태로 `decide` 를 부른다 (읽기만)."""
        running = self._proc is not None
        day = self._day if running and self._day is not None else self._load_day(now)
        return decide(now, enabled, self._stance_time(), day, running, not running and self._lock_held(now))

    def status(self, enabled: bool) -> AutoStatus:
        """화면용 판단 결과. 부작용이 없다 (잠금·시작·기록 쓰기 없음).

        Args:
            enabled: 설정 `news_auto` 와 `news_enabled` 가 둘 다 켜졌는가.

        Returns:
            판단 결과.
        """
        with self._mu:
            return self._decide(self._now(), enabled)

    # -- 진행 -----------------------------------------------------------------

    def tick(self, enabled: bool) -> AutoStatus:
        """한 번 확인한다 - 실행 중이면 끝났는지·시간 초과인지 보고, 시작할 때면 시작한다.

        Args:
            enabled: 설정 `news_auto` 와 `news_enabled` 가 둘 다 켜졌는가.

        Returns:
            확인 뒤의 판단 결과.
        """
        with self._mu:
            now = self._now()
            if self._proc is not None:
                self._check_running(now)
            status = self._decide(now, enabled)
            if not status.start:
                return status
            if not self._acquire_lock(now):
                return replace(self._decide_locked(now, enabled), start=False)
            self._begin(now)
            return self._decide(now, enabled)

    def _decide_locked(self, now: datetime, enabled: bool) -> AutoStatus:
        """잠금을 못 얻었을 때의 판단 (다른 프로세스가 쥔 것으로 본다)."""
        day = self._load_day(now)
        return decide(now, enabled, self._stance_time(), day, False, True)

    def _check_running(self, now: datetime) -> None:
        """실행 중인 자식이 끝났는지, 시간을 넘겼는지 본다 (끝났거나 넘겼으면 마무리)."""
        proc, started = self._proc, self._started
        assert proc is not None and started is not None
        rc = proc.poll()
        if rc is not None:
            self._finalize(now, None, rc)
        elif now - started > self._timeout:
            proc.kill_tree()
            minutes = int(self._timeout.total_seconds() // 60)
            self._finalize(now, f"{minutes}분 안에 끝나지 않아 중단", None)

    def _begin(self, now: datetime) -> None:
        """시도 하나를 시작한다 (잠금은 이미 쥐었다). CLI 없음·실행 실패는 바로 실패로 마무리."""
        day = self._load_day(now)
        day = replace(day, attempts=day.attempts + 1, last_started_at=now)
        self._save_day(day)
        self._day, self._started = day, now
        self._log_path = news_log_dir() / f"auto-{now:%Y%m%d-%H%M}.log"
        cli = self._find()
        if cli is None:
            self._finalize(now, "Claude Code CLI 를 찾지 못함 (NEWS_CLAUDE_CMD 또는 PATH)", None)
            return
        cmd = [cli, "-p", PROMPT, "--permission-mode", "dontAsk", "--setting-sources", "project",
               "--output-format", "json", "--no-session-persistence"]
        try:
            self._proc = self._spawn(cmd, PROJECT_ROOT, child_env(os.environ, PROJECT_ROOT / ".env"), self._log_path)
        except Exception as e:  # OSError 등 - 시도 1번으로 세고 중립
            self._finalize(now, f"실행하지 못함: {e}", None)
            return
        BOT_STATE.add_event("system", f"뉴스 자동 분석 시작 ({day.attempts}/{MAX_ATTEMPTS}) - Claude Code {PROMPT}")

    def _log_reason(self, rc: Optional[int]) -> str:
        """실패 이유 - 로그의 마지막 JSON `result` 앞 200자, 없으면 종료 코드와 로그 끝 200자 (한 줄)."""
        text = ""
        assert self._log_path is not None  # 시도를 시작할 때 늘 정한다
        with contextlib.suppress(OSError):
            text = self._log_path.read_text(encoding="utf-8", errors="replace")
        for line in reversed(text.splitlines()):
            try:
                data = json.loads(line)
            except ValueError:
                continue
            if isinstance(data, dict) and isinstance(data.get("result"), str) and data["result"].strip():
                return " ".join(data["result"].split())[:_REASON_CHARS]
        tail = " ".join(text.split())[-_REASON_CHARS:]
        return f"종료 코드 {rc}" + (f": {tail}" if tail else "")

    def _finalize(self, now: datetime, reason: Optional[str], rc: Optional[int],
                  tail: Optional[str] = None) -> None:
        """시도를 마무리한다 - 성공 판정(시작 뒤 작성된 스탠스), 기록 저장, 잠금 해제, 이벤트.

        Args:
            now: 끝난 시각.
            reason: 실패 이유 (None 이면 로그에서 만든다).
            rc: 종료 코드 (로그 이유에만 쓴다).
            tail: 실패 이벤트 끝말 (None 이면 다시 시도 시각·"오늘은 더 하지 않음" 을 계산한다).
        """
        day, started = self._day, self._started
        assert day is not None and started is not None
        stance = self._read_stance()
        ok = stance is not None and stance.created_at >= started.replace(microsecond=0)
        why = "" if ok else (reason or self._log_reason(rc))
        done = replace(day, last_finished_at=now, last_ok=ok, last_message=why)
        self._save_day(done)
        self._proc = self._started = self._day = None
        self._release_lock()
        if ok:
            assert stance is not None
            BOT_STATE.add_event("system", f"뉴스 자동 분석 완료 - 사건 {len(stance.events)}건 "
                                          f"({round((now - started).total_seconds() / 60)}분)")
            return
        if tail is None:
            retry = now + RETRY_AFTER
            again = done.attempts < MAX_ATTEMPTS and retry.date() == now.date() and retry.time() < END
            tail = f"{retry:%H:%M} 에 다시" if again else "오늘은 더 하지 않음"
        message = f"뉴스 자동 분석 실패 ({done.attempts}/{MAX_ATTEMPTS}) - {why} · {tail}"
        logger.warning(message)
        BOT_STATE.add_event("system", message, notify=True)

    def stop(self) -> None:
        """대시보드 종료 - 실행 중이면 자식을 죽이고 실패로 마무리한다 (실행 중이 아니면 아무것도 안 함)."""
        with self._mu:
            if self._proc is None:
                return
            self._proc.kill_tree()
            self._finalize(self._now(), "대시보드 종료로 중단", None, "대시보드를 다시 켜면 조건에 따라 다시 시도")


AUTO = NewsAutoRunner()
