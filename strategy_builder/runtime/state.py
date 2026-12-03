"""
봇 실행 상태 스냅샷 + 로그 링버퍼

봇(워커 스레드 포함)이 기록하고 대시보드 API 가 읽는다. 모든 접근은 lock 으로 직렬화하고,
snapshot() 은 JSON 직렬화 가능한 사본을 돌려준다. KIS 호출을 하지 않으므로 자주 폴링해도 된다.
"""

from __future__ import annotations

import copy
import logging
import threading
import time
from collections import deque
from datetime import datetime
from typing import Any, Callable, Deque, Dict, List, Optional

from .logfiles import EXCLUDED_LOGGERS  # logfiles 는 state 를 함수 안에서만 import (순환 없음)

logger = logging.getLogger(__name__)

STATUS_LABELS = {
    "stopped": "정지",
    "starting": "시작 중",
    "waiting_market": "장 시작 대기",
    "running": "운영 중",
    "stopping": "정지 중",
    "kill_switch": "킬 스위치 정지",
    "drawdown_halt": "낙폭 한도 정지",
    "error": "오류 정지",
}


def _now_iso() -> str:
    """현재 시각 (초 단위 ISO 문자열)."""
    return datetime.now().isoformat(timespec="seconds")


class BotState:
    """봇 상태·종목별 현황·킬 스위치·자산 추이·이벤트 (프로세스 전역 BOT_STATE).

    봇 코드(이벤트 루프와 틱 워커 스레드)가 쓰고, 대시보드 API 는 snapshot() 으로 읽기만 한다.
    모든 접근은 하나의 lock 으로 직렬화한다.
    """

    def __init__(self, equity_points: int = 2000, events: int = 300) -> None:
        """
        Args:
            equity_points: 자산 추이 보관 점 수 (넘으면 오래된 것부터 버림).
            events: 이벤트 보관 개수.
        """
        self._lock = threading.Lock()
        self._equity_max = equity_points
        self._events_max = events
        self.reset()

    def reset(self) -> None:
        """정지 상태로 초기화한다. 이벤트 싱크(파일 기록) 연결은 유지한다."""
        with getattr(self, "_lock", threading.Lock()):
            self._status = "stopped"
            self._status_msg = ""
            self._status_since = _now_iso()
            self._started_at: Optional[str] = None
            self._env_dv: Optional[str] = None
            self._reviewer: Optional[str] = None
            self._strategy: Optional[str] = None
            self._stocks: Dict[str, Dict[str, Any]] = {}
            self._kill: Dict[str, Any] = {}
            self._alloc: Dict[str, Any] = {}
            self._overnight: Dict[str, Any] = {}
            self._equity: Deque[List[Any]] = deque(maxlen=self._equity_max)
            self._events: Deque[Dict[str, Any]] = deque(maxlen=self._events_max)
            self._event_seq = 0
            self._event_sink = getattr(self, "_event_sink", None)
            self._notifier = getattr(self, "_notifier", None)
            self._alerts: Dict[str, Dict[str, Any]] = {}

    # -- 쓰기 ---------------------------------------------------------------

    def set_status(self, status: str, msg: str = "") -> None:
        """봇 상태를 바꾼다. 상태가 달라질 때만 status_since 를 갱신하고, starting 이면 시작 시각을 기록한다.

        Args:
            status: STATUS_LABELS 의 키.
            msg: 화면에 함께 보일 설명.

        Raises:
            AssertionError: 알 수 없는 상태.
        """
        assert status in STATUS_LABELS, status
        with self._lock:
            if status != self._status:
                self._status_since = _now_iso()
            self._status, self._status_msg = status, msg
            if status == "starting":
                self._started_at = _now_iso()

    def set_session(self, env_dv: str, reviewer: str, watchlist: Dict[str, str], strategy: Optional[str] = None) -> None:
        """세션 시작 정보 기록. 종목 현황은 관심종목으로 새로 만들고 킬 스위치 정보는 비운다.

        Args:
            env_dv: KIS 환경 ("real"/"demo" 등).
            reviewer: 검토기 이름.
            watchlist: {종목코드: 종목명}.
            strategy: 이 세션이 쓰는 전략 (설정의 전략은 재시작해야 바뀌므로 화면은 실행 중엔 이 값을 따른다).
        """
        with self._lock:
            self._env_dv, self._reviewer, self._strategy = env_dv, reviewer, strategy
            self._stocks = {code: {"code": code, "name": name} for code, name in watchlist.items()}
            self._kill = {}
            self._alloc = {}
            self._overnight = {}

    def update_alloc(self, **fields: Any) -> None:
        """자산배분 현황(계획·마지막 재조정 결과·자산·고점·낙폭·다음 실행 시각 등)을 덮어쓴다 (JSON 직렬화 가능 값)."""
        with self._lock:
            self._alloc.update(copy.deepcopy(fields))

    def update_overnight(self, **fields: Any) -> None:
        """오버나잇 현황(보유 기록·누적 손익·낙폭·정지·마지막 매도/매수 결과 등)을 덮어쓴다 (JSON 직렬화 가능 값)."""
        with self._lock:
            self._overnight.update(copy.deepcopy(fields))

    def update_stock(self, code: str, **fields: Any) -> None:
        """종목 현황 행에 필드를 덮어쓴다 (없으면 행을 만든다).

        Args:
            code: 종목코드.
            **fields: 갱신할 값 (가격·RSI·포지션 등, JSON 직렬화 가능해야 함).
        """
        with self._lock:
            row = self._stocks.setdefault(code, {"code": code})
            row.update(fields)

    def update_kill_switch(self, **fields: Any) -> None:
        """킬 스위치 정보(기준 자산·현재 손익률·발동 여부 등)를 덮어쓴다."""
        with self._lock:
            self._kill.update(fields)

    def record_equity(self, total_eval: float) -> None:
        """자산 추이에 [epoch 밀리초, 총평가금액] 한 점을 추가한다.

        시각은 늘 앞 점보다 크게 둔다 - 화면은 마지막 시각 이후 점만 받아 가므로(증분 조회), 시스템 시계가 뒤로
        조정되면 그 뒤 점이 빠진다.
        """
        with self._lock:
            ts = int(time.time() * 1000)
            if self._equity and ts <= self._equity[-1][0]:
                ts = self._equity[-1][0] + 1
            self._equity.append([ts, float(total_eval)])

    def set_alert(self, key: str, level: str, message: str) -> None:
        """화면 경고 칩을 띄운다 (key 마다 하나, 해결되면 clear_alert). 세션이 바뀌어도 남는다.

        이벤트는 목록에서 밀려나지만 '남은 포지션'·'확인 안 된 주문'처럼 사람이 조치해야 하는 상태는 계속 보여야 한다.

        Args:
            key: 경고 이름 (예: "leftover", "unresolved:069500"). 같은 key 는 덮어쓴다.
            level: critical / warning / info (화면 칩 색).
            message: 화면 문구.
        """
        with self._lock:
            prev = self._alerts.get(key)
            self._alerts[key] = {"key": key, "level": level, "message": message,
                                 "since": prev["since"] if prev else _now_iso()}

    def clear_alert(self, key: str) -> None:
        """경고 칩을 내린다 (없으면 아무것도 안 함)."""
        with self._lock:
            self._alerts.pop(key, None)

    def set_event_sink(self, sink: Optional[Callable[[Dict[str, Any]], None]]) -> None:
        """이벤트를 파일 등 외부에도 남길 콜백 (logfiles.setup_file_logging 이 연결)

        Args:
            sink: 이벤트 dict 를 받는 콜백 (None 이면 연결 해제).
        """
        with self._lock:
            self._event_sink = sink

    @property
    def event_sink(self) -> Optional[Callable[[Dict[str, Any]], None]]:
        """현재 연결된 이벤트 싱크 (없으면 None)."""
        return self._event_sink

    def set_notifier(self, notifier: Optional[Callable[[Dict[str, Any], bool], None]]) -> None:
        """이벤트를 외부 알림(디스코드)으로 보낼 콜백 (runtime.notify.install 이 연결)

        Args:
            notifier: (이벤트 dict, add_event 의 notify 값) 을 받는 콜백 - 보낼지는 콜백이 정한다. None 이면 해제.
        """
        with self._lock:
            self._notifier = notifier

    @property
    def notifier(self) -> Optional[Callable[[Dict[str, Any], bool], None]]:
        """현재 연결된 알림 콜백 (없으면 None)."""
        return self._notifier

    def add_event(self, kind: str, message: str, notify: bool = False, **data: Any) -> None:
        """이벤트를 추가하고 싱크(파일)·알림에도 전달한다. 둘 다 lock 밖에서 한다 (I/O 로 다른 스레드를 막지 않게).

        Args:
            kind: order / review / signal / kill_switch / system / error (log_analysis 가 이 값으로 집계).
                kill_switch·error 는 알림기가 늘 보낸다.
            message: 사람이 읽을 설명.
            notify: True 면 다른 kind 여도 외부 알림으로 보낸다 (이벤트에는 남기지 않는다).
            **data: 추가 필드 (예: order 의 ok, review 의 approved).
        """
        with self._lock:
            self._event_seq += 1
            event = {"seq": self._event_seq, "ts": _now_iso(), "kind": kind, "message": message, **data}
            self._events.append(event)
            sink = self._event_sink
            notifier = self._notifier
        if sink is not None:
            sink(dict(event))  # lock 밖에서 (파일 I/O)
        if notifier is not None:
            try:
                notifier(dict(event), notify)
            except Exception:  # 알림이 봇 동작(주문 처리 중 이벤트)을 깨뜨리지 않게
                logger.exception("외부 알림 전달 실패")

    # -- 읽기 ---------------------------------------------------------------

    @property
    def status(self) -> str:
        """현재 상태 키 (STATUS_LABELS 참고)."""
        with self._lock:
            return self._status

    def snapshot(self, events_after: Optional[int] = None, equity_after: Optional[int] = None,
                 events_limit: Optional[int] = None) -> Dict[str, Any]:
        """대시보드용 JSON 직렬화 가능 사본 (내부 상태와 공유하지 않음). 이벤트는 최신순.

        증분 조회 조건은 잠금 안에서 적용한다 - 2초 폴링마다 전체를 복사한 뒤 거르면 틱 스레드가 같은 잠금을
        그만큼 오래 기다린다.

        Args:
            events_after: 이 seq 보다 큰 이벤트만 (None 이면 전부).
            equity_after: 이 시각(epoch ms)보다 뒤 자산 점만 (None 이면 전부).
            events_limit: 이벤트 최대 개수 (최신부터, None 이면 제한 없음).

        Returns:
            status·status_label·status_msg·status_since·started_at·env_dv·reviewer·strategy·stocks·kill_switch·alloc·equity·events
            ·event_seq(지금까지 붙인 마지막 이벤트 seq, 초기화하면 0 부터)·alerts(경고 칩, 띄운 순).
        """
        with self._lock:
            events: List[Dict[str, Any]] = []
            for e in reversed(self._events):
                if (events_after is not None and e["seq"] <= events_after) or \
                        (events_limit is not None and len(events) >= events_limit):
                    break
                events.append(dict(e))
            if equity_after is None:
                equity = [list(p) for p in self._equity]
            else:
                equity = []
                for p in reversed(self._equity):
                    if p[0] <= equity_after:
                        break
                    equity.append(list(p))
                equity.reverse()
            return {
                "status": self._status,
                "status_label": STATUS_LABELS[self._status],
                "status_msg": self._status_msg,
                "status_since": self._status_since,
                "started_at": self._started_at,
                "env_dv": self._env_dv,
                "reviewer": self._reviewer,
                "strategy": self._strategy,
                "stocks": copy.deepcopy(list(self._stocks.values())),
                "kill_switch": dict(self._kill),
                "alloc": copy.deepcopy(self._alloc),
                "overnight": copy.deepcopy(self._overnight),
                "equity": equity,
                "events": events,
                "event_seq": self._event_seq,
                "alerts": sorted((dict(a) for a in self._alerts.values()), key=lambda a: a["since"]),
            }


class LogBuffer(logging.Handler):
    """최근 로그 N 줄을 메모리에 보관 (seq 로 증분 조회)"""

    def __init__(self, capacity: int = 1000, level: int = logging.INFO) -> None:
        """
        Args:
            capacity: 보관할 최대 줄 수 (넘으면 오래된 줄부터 버림).
            level: 받을 최소 로그 수준.
        """
        super().__init__(level)
        self._buf: Deque[Dict[str, Any]] = deque(maxlen=capacity)
        self._seq = 0
        self._buf_lock = threading.Lock()

    # 대시보드 폴링(2초)마다 쌓이는 접근/HTTP 클라이언트 로그는 제외
    EXCLUDED_PREFIXES = EXCLUDED_LOGGERS

    def emit(self, record: logging.LogRecord) -> None:
        """레코드를 버퍼에 추가한다 (제외 로거는 무시, 포맷 오류는 원문으로 대체)."""
        if record.name.startswith(self.EXCLUDED_PREFIXES):
            return
        try:
            msg = record.getMessage()
        except Exception:  # 포맷 오류가 앱을 죽이지 않도록
            msg = str(record.msg)
        with self._buf_lock:
            self._seq += 1
            self._buf.append({
                "seq": self._seq,
                "ts": datetime.fromtimestamp(record.created).isoformat(timespec="seconds"),
                "level": record.levelname,
                "name": record.name,
                "message": msg,
            })

    @property
    def last_seq(self) -> int:
        """마지막으로 추가된 줄의 seq (0 이면 아직 없음)."""
        with self._buf_lock:
            return self._seq

    def since(self, after_seq: int = 0, limit: int = 500) -> List[Dict[str, Any]]:
        """after_seq 이후 줄 (증분 조회).

        Args:
            after_seq: 이미 받은 마지막 seq.
            limit: 최대 줄 수 (넘으면 최근 것만).

        Returns:
            seq·ts·level·name·message dict 목록 (오래된 순).
        """
        with self._buf_lock:
            rows = [r for r in self._buf if r["seq"] > after_seq]
        return rows[-limit:]


BOT_STATE = BotState()
LOG_BUFFER = LogBuffer()
