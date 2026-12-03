"""뉴스 자동 분석(`strategy_builder/runtime/news_auto.py`) - 판단 표·시도 기록·잠금·프로세스 관리 테스트.

실제 Claude Code CLI 는 부르지 않는다 (가짜 spawn·가짜 시계·가짜 스탠스). spawn_cli 만 파이썬 자식 프로세스로 진짜 실행한다.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, List, Mapping, Optional, Sequence

import pytest

from strategy_builder.runtime import news_auto
from strategy_builder.runtime.news_auto import (
    DONE, FAILED, IDLE, OFF, RUNNING, WAITING, DayState, NewsAutoRunner, child_env, decide, find_cli, spawn_cli,
)
from strategy_builder.runtime.news_stance import news_log_dir
from strategy_builder.runtime.state import BOT_STATE
from strategy_builder.strategies.news import SEOUL

MON = datetime(2026, 11, 30, tzinfo=SEOUL)  # 월요일
SAT = datetime(2026, 12, 5, tzinfo=SEOUL)
DAY = "2026-11-30"


def at(h: int, m: int = 0, s: int = 0, base: datetime = MON) -> datetime:
    """base 날짜의 서울 시각."""
    return base.replace(hour=h, minute=m, second=s)


def d0() -> DayState:
    """오늘 아무 시도도 없는 기록."""
    return DayState(DAY)


# ---- decide ----------------------------------------------------------------------------------------


def test_decide_window() -> None:
    """창 안(09:10~15:00 평일)에서만 시작한다."""
    s = decide(at(9, 10), True, None, d0(), False, False)
    assert (s.state, s.start, s.message) == (WAITING, True, "곧 시작")
    s = decide(at(9, 9, 59), True, None, d0(), False, False)
    assert (s.state, s.start, s.message) == (WAITING, False, "09:10 에 시작")
    s = decide(at(15, 0), True, None, d0(), False, False)
    assert (s.state, s.start, s.message) == (IDLE, False, "15:00 이후라 오늘은 하지 않음")
    s = decide(at(14, 59, 59), True, None, d0(), False, False)
    assert s.start is True
    s = decide(at(10, 0, base=SAT), True, None, DayState("2026-12-05"), False, False)
    assert (s.state, s.start, s.message) == (IDLE, False, "평일에만 실행")


def test_decide_off_and_running() -> None:
    """꺼짐은 OFF, 실행 중이면 꺼져 있어도 RUNNING (표 1 이 2 를 이긴다)."""
    s = decide(at(10), False, None, d0(), False, False)
    assert s.state == OFF and s.start is False and s.enabled is False
    assert "꺼짐" in s.message and "뉴스 스탠스 적용" in s.message
    day = replace(d0(), attempts=1, last_started_at=at(9, 10))
    s = decide(at(9, 15), False, None, day, True, False)
    assert (s.state, s.message, s.attempts) == (RUNNING, "09:10 시작, 실행 중 (1/2)", 1)
    assert s.started_at == at(9, 10)


def test_decide_fresh_rules() -> None:
    """오늘 09:00 이후 스탠스가 있으면 DONE, 어제·오늘 09:00 전 것이면 시작."""
    s = decide(at(10), True, at(9, 5), d0(), False, False)
    assert s.state == DONE and s.start is False
    assert s.message == "오늘 09:05 에 저장된 스탠스가 있음"
    auto = replace(d0(), attempts=1, last_started_at=at(9, 10), last_finished_at=at(9, 30), last_ok=True)
    s = decide(at(10), True, at(9, 25), auto, False, False)
    assert s.state == DONE and s.message == "09:10 시작 → 09:30 완료"
    # 성공 기록이어도 그 시작보다 앞선 스탠스면 자동이 만든 것이 아니다
    s = decide(at(10), True, at(9, 5), auto, False, False)
    assert s.message == "오늘 09:05 에 저장된 스탠스가 있음"
    fri = datetime(2026, 11, 27, 16, tzinfo=SEOUL)
    assert decide(at(9, 10), True, fri, d0(), False, False).start is True
    assert decide(at(9, 10), True, at(8, 59), d0(), False, False).start is True
    assert decide(at(9, 10), True, at(9, 0), d0(), False, False).state == DONE


def test_decide_retry_and_failed() -> None:
    """실패 30분 뒤에 다시, 2번 실패하면 오늘 끝."""
    day = DayState(DAY, 1, at(9, 40), at(10, 0), False, "boom")
    s = decide(at(10, 29), True, None, day, False, False)
    assert (s.state, s.start) == (WAITING, False)
    assert s.message == "1번 실패 - 10:30 에 다시 (boom)"
    assert decide(at(10, 30), True, None, day, False, False).start is True
    day2 = replace(day, attempts=2)
    s = decide(at(11, 30), True, None, day2, False, False)
    assert (s.state, s.start) == (FAILED, False)
    assert s.message == "2번 모두 실패 - 오늘은 더 하지 않음 (boom)"


def test_decide_lock_held() -> None:
    """다른 프로세스가 분석 중이면 기다린다."""
    s = decide(at(10), True, None, d0(), False, True)
    assert (s.state, s.start, s.message) == (WAITING, False, "다른 프로세스가 분석 중")


# ---- child_env · find_cli ----------------------------------------------------------------------------


def test_child_env_drops_dotenv_keys(tmp_path: Path) -> None:
    """.env 키는 (대소문자 무시) 자식 환경에서 빼되 CLAUDE_CODE_OAUTH_TOKEN 은 남긴다."""
    env_file = tmp_path / ".env"
    env_file.write_text("KIS_APP_KEY=x\nDISCORD_WEBHOOK_URL=y\nCLAUDE_CODE_OAUTH_TOKEN=t\n", encoding="utf-8")
    base = {"PATH": "p", "kis_app_key": "s", "DISCORD_WEBHOOK_URL": "z", "USERPROFILE": "u",
            "CLAUDE_CODE_OAUTH_TOKEN": "t"}
    assert child_env(base, env_file) == {"PATH": "p", "USERPROFILE": "u", "CLAUDE_CODE_OAUTH_TOKEN": "t"}
    assert child_env(base, tmp_path / "none") == base


def test_find_cli_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    """NEWS_CLAUDE_CMD 가 있으면 which 로 풀고(이름만이어도), 못 풀면 값 그대로, 없으면 PATH 의 claude."""
    monkeypatch.setenv("NEWS_CLAUDE_CMD", "/opt/my-claude")
    monkeypatch.setattr(news_auto.shutil, "which", lambda name: None)
    assert find_cli() == "/opt/my-claude"
    monkeypatch.setenv("NEWS_CLAUDE_CMD", "claude")
    monkeypatch.setattr(news_auto.shutil, "which", lambda name: f"C:/bin/{name}.cmd")
    assert find_cli() == "C:/bin/claude.cmd"
    monkeypatch.delenv("NEWS_CLAUDE_CMD")
    monkeypatch.setattr(news_auto.shutil, "which", lambda name: f"/bin/{name}")
    assert find_cli() == "/bin/claude"
    monkeypatch.setattr(news_auto.shutil, "which", lambda name: None)
    assert find_cli() is None


# ---- 실행기 ------------------------------------------------------------------------------------------


class FakeProc:
    """가짜 자식 프로세스 (rc 가 None 이면 실행 중)."""

    def __init__(self, rc: Optional[int] = None) -> None:
        """종료 코드 (None = 실행 중)."""
        self.rc = rc
        self.killed = 0

    def poll(self) -> Optional[int]:
        """종료 코드 또는 None."""
        return self.rc

    def kill_tree(self) -> None:
        """죽인 횟수만 센다."""
        self.killed += 1


class Rig:
    """가짜 시계·spawn·스탠스를 묶은 실행기 리그."""

    def __init__(self) -> None:
        """월요일 09:10, 스탠스 없음, 빈 로그."""
        self.now = at(9, 10)
        self.stance: Any = None
        self.cli: Optional[str] = "claude-cli"
        self.proc = FakeProc()
        self.log_text = ""
        self.spawned: List[tuple] = []
        self.spawn_error: Optional[Exception] = None

    def spawn(self, cmd: Sequence[str], cwd: Path, env: Mapping[str, str], log_path: Path) -> FakeProc:
        """호출을 기록하고 로그 파일을 만들어 준다."""
        if self.spawn_error is not None:
            raise self.spawn_error
        self.spawned.append((list(cmd), cwd, dict(env), log_path))
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(self.log_text, encoding="utf-8")
        return self.proc

    def runner(self, **kw: Any) -> NewsAutoRunner:
        """이 리그를 쓰는 실행기."""
        return NewsAutoRunner(now=lambda: self.now, spawn=self.spawn, current_stance=lambda: self.stance,
                              find=lambda: self.cli, **kw)

    def new_stance(self, created: datetime, events: int = 3) -> None:
        """created 에 저장된 스탠스."""
        self.stance = SimpleNamespace(created_at=created, events=list(range(events)))


@pytest.fixture
def rig() -> Rig:
    """새 리그."""
    return Rig()


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> List[tuple]:
    """BOT_STATE.add_event 호출을 (kind, 메시지, notify) 로 모은다."""
    got: List[tuple] = []

    def fake(kind: str, message: str, notify: bool = False, **data: Any) -> None:
        """기록만."""
        got.append((kind, message, notify))

    monkeypatch.setattr(BOT_STATE, "add_event", fake)
    return got


def lock_path() -> Path:
    """잠금 파일 경로."""
    return news_log_dir() / "auto.lock"


def state_path() -> Path:
    """시도 기록 파일 경로."""
    return news_log_dir() / "auto-state.json"


def test_tick_spawns_exact_command(rig: Rig, events: List[tuple], monkeypatch: pytest.MonkeyPatch,
                                   tmp_path: Path) -> None:
    """정확한 명령·cwd·로그 이름·.env 키 없는 환경으로 시작하고 잠금을 만든다."""
    (tmp_path / ".env").write_text("KIS_APP_KEY=x\n", encoding="utf-8")
    monkeypatch.setattr(news_auto, "PROJECT_ROOT", tmp_path)
    monkeypatch.setenv("KIS_APP_KEY", "secret")
    auto = rig.runner()
    s = auto.tick(True)
    assert (s.state, s.attempts) == (RUNNING, 1)
    cmd, cwd, env, log = rig.spawned[0]
    assert cmd == ["claude-cli", "-p", "/news --scheduled", "--permission-mode", "dontAsk", "--setting-sources",
                   "project", "--output-format", "json", "--no-session-persistence"]
    assert cwd == tmp_path
    assert log == news_log_dir() / "auto-20261130-0910.log"
    assert "KIS_APP_KEY" not in env and "PATH" in {k.upper() for k in env}
    assert events == [("system", "뉴스 자동 분석 시작 (1/2) - Claude Code /news --scheduled", False)]
    assert lock_path().exists()
    assert json.loads(lock_path().read_text(encoding="utf-8"))["pid"] == os.getpid()
    # 실행 중이면 다시 시작하지 않는다
    rig.now = at(9, 11)
    assert auto.tick(True).state == RUNNING and len(rig.spawned) == 1


def test_tick_success_when_stance_refreshed(rig: Rig, events: List[tuple]) -> None:
    """종료 코드 0 + 시작 뒤 작성된 스탠스 → 성공."""
    auto = rig.runner()
    auto.tick(True)
    rig.proc.rc = 0
    rig.new_stance(at(9, 25))
    rig.now = at(9, 30)
    s = auto.tick(True)
    assert s.state == DONE and s.message == "09:10 시작 → 09:30 완료"
    assert events[-1] == ("system", "뉴스 자동 분석 완료 - 사건 3건 (20분)", False)
    assert not lock_path().exists()
    saved = json.loads(state_path().read_text(encoding="utf-8"))
    assert saved["day"] == DAY and saved["last_ok"] is True and saved["attempts"] == 1


def test_tick_failure_when_stance_not_refreshed(rig: Rig, events: List[tuple]) -> None:
    """종료 코드 0 이어도 스탠스가 그대로면 실패 - 로그의 result 를 이유로, 30분 뒤에 다시."""
    rig.log_text = '{"type":"result","is_error":false,"result":"검색 실패로 저장하지 않음"}\n'
    auto = rig.runner()
    auto.tick(True)
    rig.proc.rc = 0
    rig.now = at(9, 30)
    s = auto.tick(True)
    assert s.state == WAITING and s.attempts == 1
    assert events[-1] == ("system", "뉴스 자동 분석 실패 (1/2) - 검색 실패로 저장하지 않음 · 10:00 에 다시", True)
    assert not lock_path().exists()


def test_failure_message_when_no_more_retry(rig: Rig, events: List[tuple]) -> None:
    """두 번째 실패와 15:00 을 넘기는 재시도는 '오늘은 더 하지 않음'."""
    auto = rig.runner()
    auto.tick(True)
    rig.proc.rc = 1
    rig.now = at(9, 20)
    auto.tick(True)
    assert events[-1][1].endswith("· 09:50 에 다시")
    rig.proc = FakeProc()
    rig.now = at(9, 50)
    auto.tick(True)
    rig.proc.rc = 1
    rig.now = at(10, 0)
    assert auto.tick(True).state == FAILED
    assert events[-1][1].startswith("뉴스 자동 분석 실패 (2/2)") and events[-1][1].endswith("· 오늘은 더 하지 않음")
    assert events[-1][2] is True


def test_failure_late_in_window_has_no_retry(events: List[tuple]) -> None:
    """14:50 에 끝난 1번째 실패는 재시도 15:20 이 창 밖이라 '오늘은 더 하지 않음'."""
    rig = Rig()
    rig.now = at(14, 40)
    auto = rig.runner()
    auto.tick(True)
    rig.proc.rc = 1
    rig.now = at(14, 50)
    auto.tick(True)
    assert events[-1][1].startswith("뉴스 자동 분석 실패 (1/2)") and events[-1][1].endswith("· 오늘은 더 하지 않음")


def test_tick_nonzero_exit_reason(rig: Rig, events: List[tuple]) -> None:
    """JSON 결과가 없으면 종료 코드와 로그 끝으로 이유를 만든다."""
    rig.log_text = "boom\n"
    auto = rig.runner()
    auto.tick(True)
    rig.proc.rc = 1
    rig.now = at(9, 12)
    auto.tick(True)
    msg = events[-1][1]
    assert "종료 코드 1" in msg and "boom" in msg


def test_reason_long_result_is_cut_and_folded(rig: Rig, events: List[tuple]) -> None:
    """result 는 한 줄로 접고 200자까지만, 깨진 로그 줄은 건너뛴다."""
    long = "가\n나 " + "x" * 300
    rig.log_text = json.dumps({"type": "result", "result": long}, ensure_ascii=False) + "\n{깨짐\n[1]\n"
    auto = rig.runner()
    auto.tick(True)
    rig.proc.rc = 0
    rig.now = at(9, 12)
    auto.tick(True)
    reason = events[-1][1].split(" - ", 1)[1].split(" · ")[0]
    assert reason.startswith("가 나 xxx") and len(reason) == 200 and "\n" not in reason


def test_reason_without_log(rig: Rig, events: List[tuple]) -> None:
    """로그가 없거나 비어 있으면 종료 코드만."""
    rig.log_text = ""
    auto = rig.runner()
    auto.tick(True)
    rig.proc.rc = 3
    rig.now = at(9, 12)
    auto.tick(True)
    assert "종료 코드 3" in events[-1][1]
    # 로그 파일 자체가 사라진 경우 (앞 시도의 기록은 지우고 새로)
    state_path().unlink()
    rig2 = Rig()
    auto2 = rig2.runner()
    auto2.tick(True)
    rig2.proc.rc = 4
    rig2.now = at(9, 12)
    for f in news_log_dir().glob("auto-*.log"):
        f.unlink()
    auto2.tick(True)
    assert "종료 코드 4" in events[-1][1]


def test_success_even_if_exit_nonzero(rig: Rig, events: List[tuple]) -> None:
    """종료 코드가 1 이어도 시작 뒤 스탠스가 저장됐으면 성공."""
    auto = rig.runner()
    auto.tick(True)
    rig.proc.rc = 1
    rig.new_stance(at(9, 10, 0), events=2)  # 시작 시각과 같은 초
    rig.now = at(9, 15)
    s = auto.tick(True)
    assert s.state == DONE
    assert events[-1][1] == "뉴스 자동 분석 완료 - 사건 2건 (5분)" and events[-1][2] is False


def test_success_ignores_microseconds_of_start(rig: Rig, events: List[tuple]) -> None:
    """시작 시각의 마이크로초는 버리고 비교한다."""
    rig.now = at(9, 10, 0).replace(microsecond=700000)
    auto = rig.runner()
    auto.tick(True)
    rig.proc.rc = 0
    rig.new_stance(at(9, 10, 0))
    rig.now = at(9, 12)
    assert auto.tick(True).state == DONE


def test_timeout_kills_tree(rig: Rig, events: List[tuple]) -> None:
    """20분을 넘기면 프로세스 트리를 죽이고 실패로 마무리한다."""
    auto = rig.runner()
    auto.tick(True)
    rig.now = at(9, 30)  # 정확히 20분 - 아직
    assert auto.tick(True).state == RUNNING and rig.proc.killed == 0
    rig.now = at(9, 30, 1)
    s = auto.tick(True)
    assert rig.proc.killed == 1
    assert s.state == WAITING and "20분 안에 끝나지 않아 중단" in s.message
    assert not lock_path().exists()


def test_cli_missing_counts_attempt(rig: Rig, events: List[tuple]) -> None:
    """CLI 가 없으면 spawn 없이 실패로 센다."""
    rig.cli = None
    auto = rig.runner()
    s = auto.tick(True)
    assert rig.spawned == [] and s.attempts == 1 and s.state == WAITING
    assert "Claude Code CLI 를 찾지 못함" in events[-1][1] and events[-1][2] is True
    assert not lock_path().exists()


def test_spawn_exception_is_failure(rig: Rig, events: List[tuple]) -> None:
    """spawn 이 OSError 를 내도 예외 없이 실패 기록."""
    rig.spawn_error = OSError("no exec")
    auto = rig.runner()
    s = auto.tick(True)
    assert s.attempts == 1 and "no exec" in s.message
    assert events[-1][1].startswith("뉴스 자동 분석 실패 (1/2) - ")
    assert not lock_path().exists()


def test_attempts_persist_across_instances(rig: Rig, events: List[tuple]) -> None:
    """2번 실패 뒤 새 실행기(대시보드 재시작)도 오늘은 더 하지 않는다."""
    auto = rig.runner()
    for start in (at(9, 10), at(9, 41)):
        rig.now = start
        rig.proc = FakeProc()
        auto.tick(True)
        rig.proc.rc = 1
        rig.now = start + timedelta(minutes=1)
        auto.tick(True)
    assert len(rig.spawned) == 2
    other = rig.runner()
    rig.now = at(11, 30)
    s = other.tick(True)
    assert s.state == FAILED and len(rig.spawned) == 2


def test_corrupt_state_file_resets(rig: Rig, events: List[tuple]) -> None:
    """깨진 기록은 빈 하루로 보고 정상 시작."""
    state_path().parent.mkdir(parents=True, exist_ok=True)
    state_path().write_text("{", encoding="utf-8")
    s = rig.runner().tick(True)
    assert s.state == RUNNING and s.attempts == 1
    json.loads(state_path().read_text(encoding="utf-8"))  # 다시 정상 JSON


@pytest.mark.parametrize("content", ["[1]", '{"day": "2026-11-30", "attempts": "x"}',
                                     '{"day": "2026-11-30", "attempts": 1, "last_started_at": "nope"}'])
def test_malformed_state_shapes_reset(rig: Rig, events: List[tuple], content: str) -> None:
    """형식이 틀린 기록도 빈 하루."""
    state_path().parent.mkdir(parents=True, exist_ok=True)
    state_path().write_text(content, encoding="utf-8")
    assert rig.runner().tick(True).attempts == 1


def test_old_day_state_resets(rig: Rig, events: List[tuple]) -> None:
    """어제 기록은 오늘 시작을 막지 않는다."""
    state_path().parent.mkdir(parents=True, exist_ok=True)
    state_path().write_text(json.dumps({"day": "2026-11-29", "attempts": 2}), encoding="utf-8")
    s = rig.runner().tick(True)
    assert s.state == RUNNING and s.attempts == 1


def test_naive_times_in_state_file_are_seoul(rig: Rig, events: List[tuple]) -> None:
    """시간대 없는 ISO 시각은 서울로 읽는다."""
    state_path().parent.mkdir(parents=True, exist_ok=True)
    state_path().write_text(json.dumps({
        "day": DAY, "attempts": 1, "last_started_at": "2026-11-30T09:10:00",
        "last_finished_at": "2026-11-30T09:20:00", "last_ok": False, "last_message": "x"}), encoding="utf-8")
    rig.now = at(9, 40)
    s = rig.runner().status(True)
    assert s.message == "1번 실패 - 09:50 에 다시 (x)" and s.finished_at == at(9, 20)


def test_state_file_without_times(rig: Rig, events: List[tuple]) -> None:
    """시각 필드가 없는 기록도 읽는다 (횟수만)."""
    state_path().parent.mkdir(parents=True, exist_ok=True)
    state_path().write_text(json.dumps({"day": DAY, "attempts": 1, "last_ok": "x"}), encoding="utf-8")
    s = rig.runner().status(True)
    assert s.attempts == 1 and s.started_at is None and s.start is True


def test_state_write_failure_keeps_attempts_in_memory(rig: Rig, events: List[tuple],
                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    """기록 파일을 쓰지 못해도 같은 프로세스에서는 하루 횟수를 지킨다."""
    def boom(path: Path, text: str) -> None:
        """항상 실패."""
        raise OSError("disk full")

    monkeypatch.setattr(news_auto, "_atomic_write_text", boom)
    auto = rig.runner()
    auto.tick(True)
    rig.proc.rc = 1
    rig.now = at(9, 20)
    s = auto.tick(True)
    assert s.attempts == 1 and not state_path().exists()
    rig.now = at(10, 0)
    rig.proc = FakeProc()
    assert auto.tick(True).attempts == 2
    rig.proc.rc = 1
    rig.now = at(10, 5)
    assert auto.tick(True).state == FAILED


def test_fresh_lock_waits(rig: Rig, events: List[tuple]) -> None:
    """남의 잠금(30분 안)이 있으면 시도를 세지 않고 기다린다."""
    lock_path().parent.mkdir(parents=True, exist_ok=True)
    lock_path().write_text("{}", encoding="utf-8")
    os.utime(lock_path(), (rig.now.timestamp(), rig.now.timestamp()))
    s = rig.runner().tick(True)
    assert s.state == WAITING and s.message == "다른 프로세스가 분석 중" and s.attempts == 0
    assert rig.spawned == [] and not state_path().exists()


def test_stale_lock_ignored(rig: Rig, events: List[tuple]) -> None:
    """30분이 넘은 잠금은 지우고 시작한다."""
    lock_path().parent.mkdir(parents=True, exist_ok=True)
    lock_path().write_text("{}", encoding="utf-8")
    old = (rig.now - timedelta(minutes=31)).timestamp()
    os.utime(lock_path(), (old, old))
    s = rig.runner().tick(True)
    assert s.state == RUNNING and len(rig.spawned) == 1
    assert json.loads(lock_path().read_text(encoding="utf-8"))["pid"] == os.getpid()


def test_lock_race_loses_quietly(rig: Rig, events: List[tuple], monkeypatch: pytest.MonkeyPatch) -> None:
    """판단 뒤 잠금을 남이 먼저 잡았으면 그 상태를 돌려주고 시도를 세지 않는다."""
    auto = rig.runner()
    lock_path().parent.mkdir(parents=True, exist_ok=True)
    lock_path().write_text("{}", encoding="utf-8")
    os.utime(lock_path(), (rig.now.timestamp(), rig.now.timestamp()))
    answers = iter([False, True])
    monkeypatch.setattr(auto, "_lock_held", lambda now: next(answers))
    s = auto.tick(True)
    assert s.state == WAITING and s.start is False and s.message == "다른 프로세스가 분석 중"
    assert rig.spawned == [] and not state_path().exists()


def test_lock_os_error_waits(rig: Rig, events: List[tuple], monkeypatch: pytest.MonkeyPatch) -> None:
    """잠금 파일을 만들지 못하면(권한 등) 시작하지 않는다."""
    def deny(*a: Any, **k: Any) -> int:
        """항상 거부."""
        raise PermissionError("denied")

    monkeypatch.setattr(news_auto.os, "open", deny)
    s = rig.runner().tick(True)
    assert s.start is False and rig.spawned == []


def test_lock_stat_error_is_not_held(rig: Rig, events: List[tuple], monkeypatch: pytest.MonkeyPatch) -> None:
    """잠금 파일 stat 이 (없음 말고) 실패해도 예외 없이 잡히지 않은 것으로 본다."""
    lock_path().parent.mkdir(parents=True, exist_ok=True)
    lock_path().write_text("{}", encoding="utf-8")
    real_stat = Path.stat

    def flaky(self: Path, *a: Any, **k: Any) -> Any:
        """auto.lock 만 PermissionError."""
        if self.name == "auto.lock":
            raise PermissionError("x")
        return real_stat(self, *a, **k)

    monkeypatch.setattr(Path, "stat", flaky)
    s = rig.runner().status(True)
    assert s.message == "곧 시작"


def test_stop_kills_running_and_clears_lock(rig: Rig, events: List[tuple]) -> None:
    """종료 때 실행 중이면 죽이고 실패로 기록, 아니면 아무 일 없음."""
    auto = rig.runner()
    auto.stop()
    assert events == [] and not state_path().exists()
    auto.tick(True)
    rig.now = at(9, 12)
    auto.stop()
    assert rig.proc.killed == 1 and not lock_path().exists()
    saved = json.loads(state_path().read_text(encoding="utf-8"))
    assert saved["last_message"] == "대시보드 종료로 중단" and saved["last_ok"] is False
    assert events[-1] == ("system", "뉴스 자동 분석 실패 (1/2) - 대시보드 종료로 중단 · "
                                    "대시보드를 다시 켜면 조건에 따라 다시 시도", True)
    auto.stop()
    assert rig.proc.killed == 1


def test_non_utf8_state_file_starts_fresh(rig: Rig, events: List[tuple]) -> None:
    """UTF-8 이 아닌 시도 기록 파일도 깨진 파일처럼 빈 기록으로 보고 status·tick 이 죽지 않는다."""
    state_path().parent.mkdir(parents=True, exist_ok=True)
    state_path().write_bytes(b"\xb0\xa1{")
    auto = rig.runner()
    assert auto.status(True).attempts == 0
    s = auto.tick(True)
    assert (s.state, s.attempts) == (RUNNING, 1)


def test_status_has_no_side_effects(rig: Rig, events: List[tuple]) -> None:
    """status 는 시작·잠금·기록 쓰기를 하지 않는다."""
    auto = rig.runner()
    s = auto.status(True)
    assert (s.state, s.message) == (WAITING, "곧 시작")
    assert rig.spawned == [] and not lock_path().exists() and not state_path().exists() and events == []
    assert auto.status(False).state == OFF
    auto.tick(True)
    assert auto.status(True).state == RUNNING


def test_stance_read_error_is_neutral(rig: Rig, events: List[tuple]) -> None:
    """스탠스를 읽다 예외가 나도 '스탠스 없음' 으로 본다."""
    def boom() -> Any:
        """읽기 실패."""
        raise RuntimeError("bad file")

    auto = NewsAutoRunner(now=lambda: rig.now, spawn=rig.spawn, current_stance=boom, find=lambda: "c")
    assert auto.tick(True).state == RUNNING
    rig.proc.rc = 0
    rig.now = at(9, 12)
    assert auto.tick(True).state == WAITING


def test_default_collaborators(monkeypatch: pytest.MonkeyPatch) -> None:
    """기본 시계는 서울 시각, 기본 스탠스 읽기는 NEWS 저장소 (파일 없으면 None)."""
    auto = NewsAutoRunner()
    assert auto._now().utcoffset() == timedelta(hours=9)
    assert auto._current_stance() is None
    assert isinstance(news_auto.AUTO, NewsAutoRunner)


# ---- spawn_cli ---------------------------------------------------------------------------------------


def test_spawn_cli_runs_and_kills(tmp_path: Path) -> None:
    """진짜 자식 프로세스: 끝나면 poll 이 0 이고 출력이 로그에, 오래 도는 것은 kill_tree 로 죽는다."""
    log = tmp_path / "sub" / "a.log"
    p = spawn_cli([sys.executable, "-c", "print('hi')"], tmp_path, dict(os.environ), log)
    deadline = time.time() + 20
    while p.poll() is None and time.time() < deadline:
        time.sleep(0.05)
    assert p.poll() == 0
    assert "hi" in log.read_text(encoding="utf-8")
    q = spawn_cli([sys.executable, "-c", "import time; time.sleep(30)"], tmp_path, dict(os.environ),
                  tmp_path / "b.log")
    assert q.poll() is None
    q.kill_tree()
    assert q.poll() is not None


def test_kill_tree_branches(monkeypatch: pytest.MonkeyPatch) -> None:
    """Windows 는 taskkill /T /F, 그 밖은 kill, wait 시간 초과는 삼킨다."""
    calls: List[Any] = []

    class FakePopen:
        """가짜 Popen."""

        pid = 4321

        def kill(self) -> None:
            """호출 기록."""
            calls.append("kill")

        def wait(self, timeout: float) -> None:
            """시간 초과."""
            calls.append(("wait", timeout))
            raise subprocess.TimeoutExpired("x", timeout)

        def poll(self) -> Optional[int]:
            """실행 중."""
            return None

    proc = news_auto._CliProc(FakePopen())  # type: ignore[arg-type]
    monkeypatch.setattr(news_auto.subprocess, "run", lambda *a, **k: calls.append((a, k)))
    monkeypatch.setattr(news_auto, "_IS_WINDOWS", True)
    proc.kill_tree()
    assert calls[0] == ((["taskkill", "/T", "/F", "/PID", "4321"],),
                        {"capture_output": True, "timeout": 30,
                         "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)})
    assert calls[1] == ("wait", 5)
    calls.clear()
    # taskkill 이 시간 초과·실행 실패여도 밖으로 새지 않고 kill 로 이어진다
    for exc in (subprocess.TimeoutExpired("taskkill", 30), OSError("no taskkill")):
        def boom(*a: Any, _e: Exception = exc, **k: Any) -> None:
            """taskkill 실패."""
            raise _e

        monkeypatch.setattr(news_auto.subprocess, "run", boom)
        proc.kill_tree()
        assert calls == ["kill", ("wait", 5)]
        calls.clear()
    monkeypatch.setattr(news_auto, "_IS_WINDOWS", False)
    proc.kill_tree()
    assert calls == ["kill", ("wait", 5)]
    assert proc.poll() is None
