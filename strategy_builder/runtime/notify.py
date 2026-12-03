"""
외부 알림 - 디스코드 웹훅 (2026-10-18)

사람이 조치해야 하는 일을 PC 앞에 없어도 알 수 있게 디스코드 채널로 보낸다. 대시보드 이벤트와 같은 문구다
(디스코드에서 본 것은 이벤트 목록에도 있다).

- 무엇을: BOT_STATE 이벤트 중 kind 가 kill_switch·error 인 것 전부(킬 스위치, 수동 매도 필요, 남은 포지션,
  결과를 모르는 주문, 세션 오류 등) + ``add_event(..., notify=True)`` 로 고른 것(KIS 연결 끊김·복구, 프로그램 정지,
  하루 손실 한도, 계좌 조건 매수 중지, 1회 주문 상한 변경, 장 마감 체결 대조).
- 봇을 막지 않는다: ``send`` 는 큐에 넣기만 하고 전용 스레드가 보낸다 (틱·주문 스레드가 네트워크를 기다리지 않게).
- 같은 문구는 DEDUPE_SEC(10분) 안에 한 번만. 큐(QUEUE_MAX)가 차면 버리고, 큐가 비면 '알림 N건 생략'을 보낸다.
- 실패: 네트워크 오류·5xx 는 간격을 늘려 RETRY_FOR_SEC(30분)까지 다시 보낸다(PC 네트워크가 끊겨 'KIS 연결 끊김'
  알림이 못 나가도 복구 뒤 도착한다). 429 는 서버가 준 시간만큼 기다리고, 그 밖의 4xx(웹훅 삭제 등)는 버리고 경고.
  웹훅 주소는 비밀이라 로그에 쓰지 않는다 - requests 예외 문구에 주소가 들어가므로 예외 이름만 남긴다.
- DISCORD_WEBHOOK_URL 이 없으면 아무것도 하지 않는다. 설치는 대시보드 lifespan·CLI 시작(파일 로그와 같은 곳).
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from typing import Any, Callable, Dict, Optional

import requests

from strategy_builder.envutil import env_str

from . import profile
from .state import BOT_STATE

logger = logging.getLogger(__name__)

DEDUPE_SEC = 600.0  # 같은 문구를 다시 보내지 않는 시간
QUEUE_MAX = 50  # 보내기를 기다릴 수 있는 알림 수 (넘치면 버리고 생략 수를 알린다)
RETRY_FOR_SEC = 1800.0  # 네트워크 실패 때 다시 보내 보는 최대 시간
FIRST_RETRY_SEC = 5.0  # 첫 재시도 간격 (두 배씩 MAX_RETRY_SEC 까지)
MAX_RETRY_SEC = 60.0
SEND_GAP_SEC = 1.0  # 보내기 사이 간격 (디스코드 웹훅 한도: 2초에 5건)
WARN_EVERY_SEC = 600.0  # 같은 실패 경고를 다시 남기기까지
AUTO_KINDS = ("kill_switch", "error")  # notify 플래그 없이도 보내는 이벤트 종류
ICONS = {"kill_switch": "🛑", "error": "🚨"}
DEFAULT_ICON = "📢"
MAX_CONTENT = 1900  # 디스코드 메시지 한도 2000자
_STOP = object()


def _retry_after(resp: Any) -> float:
    """429 응답에서 기다릴 초 (본문 retry_after → Retry-After 헤더 → 1초, 0~60초로 자름)."""
    try:
        wait = float(resp.json()["retry_after"])
    except (ValueError, KeyError, TypeError):
        try:
            wait = float(resp.headers.get("Retry-After"))
        except (TypeError, ValueError):
            wait = 1.0
    return max(0.0, min(wait, 60.0))


class DiscordNotifier:
    """디스코드 웹훅으로 알림을 보내는 전용 스레드 + 큐 (스레드 안전, ``send`` 는 막지 않는다)."""

    def __init__(self, url: str, label: str, *, post: Optional[Callable[..., Any]] = None,
                 clock: Callable[[], float] = time.monotonic, dedupe_sec: float = DEDUPE_SEC,
                 queue_max: int = QUEUE_MAX, retry_for_sec: float = RETRY_FOR_SEC,
                 first_retry_sec: float = FIRST_RETRY_SEC, max_retry_sec: float = MAX_RETRY_SEC,
                 send_gap_sec: float = SEND_GAP_SEC) -> None:
        """보내기 스레드를 시작한다.

        Args:
            url: 디스코드 웹훅 주소 (비밀 - 로그에 쓰지 않는다).
            label: 메시지 앞에 붙일 계좌 이름 (모의투자/실전투자).
            post: HTTP POST 함수 (기본 requests.post, 테스트가 바꾼다).
            clock: 단조 시계 (중복·재시도 기한 판단).
            dedupe_sec: 같은 문구를 다시 보내지 않는 시간.
            queue_max: 대기 큐 크기.
            retry_for_sec: 네트워크 실패 때 다시 보내 보는 최대 시간.
            first_retry_sec: 첫 재시도 간격 (두 배씩 max_retry_sec 까지).
            max_retry_sec: 재시도 간격 상한.
            send_gap_sec: 보내기 사이 간격.
        """
        self._url = url
        self._label = label
        self._post = post or requests.post
        self._clock = clock
        self._dedupe_sec = dedupe_sec
        self._retry_for_sec = retry_for_sec
        self._first_retry_sec = first_retry_sec
        self._max_retry_sec = max_retry_sec
        self._send_gap_sec = send_gap_sec
        self._q: "queue.Queue[Any]" = queue.Queue(maxsize=queue_max)
        self._lock = threading.Lock()
        self._idle = threading.Condition(self._lock)  # 보낼 것이 다 끝났을 때 알린다 (close 대기)
        self._pending = 0  # 큐에 넣었는데 아직 처리 안 된 수
        self._sent_at: Dict[str, float] = {}
        self._warned_at: Dict[str, float] = {}
        self._dropped = 0
        self._closing = False
        self._wake = threading.Event()  # close 가 재시도·간격 대기를 깨운다
        self._thread = threading.Thread(target=self._run, name="discord-notifier", daemon=True)
        self._thread.start()

    # -- 넣기 ---------------------------------------------------------------

    def on_event(self, event: Dict[str, Any], flagged: bool) -> None:
        """BOT_STATE 알림 콜백 - kill_switch·error 와 notify=True 로 고른 이벤트만 보낸다.

        Args:
            event: BOT_STATE 이벤트 dict (kind·message·ts).
            flagged: add_event 의 notify 값.
        """
        kind = str(event.get("kind") or "")
        if not flagged and kind not in AUTO_KINDS:
            return
        message = str(event.get("message") or "")
        at = str(event.get("ts") or "")[11:19]
        self.send(f"{ICONS.get(kind, DEFAULT_ICON)} [{self._label}] {at} {message}".replace("  ", " "), key=message)

    def send(self, text: str, key: Optional[str] = None) -> bool:
        """알림 하나를 큐에 넣는다 (막지 않음). 같은 key(기본 문구 전체)는 중복 기간 안에 다시 넣지 않는다.

        Args:
            text: 보낼 문구.
            key: 중복 판단 기준 (시각이 붙은 문구 대신 이벤트 문구를 준다).

        Returns:
            큐에 넣었으면 True (중복·닫힘·큐 가득이면 False).
        """
        k = key if key is not None else text
        now = self._clock()
        with self._lock:
            if self._closing:
                return False
            last = self._sent_at.get(k)
            if last is not None and now - last < self._dedupe_sec:
                return False
            try:
                self._q.put_nowait(text)
            except queue.Full:
                self._dropped += 1
                return False
            self._pending += 1
            self._sent_at[k] = now
            if len(self._sent_at) > 500:  # 오래된 기록 정리
                self._sent_at = {kk: t for kk, t in self._sent_at.items() if now - t < self._dedupe_sec}
        return True

    # -- 보내기 (전용 스레드) ------------------------------------------------

    def _run(self) -> None:
        """큐에서 꺼내 차례로 보낸다. 큐가 비었는데 버린 알림이 있으면 생략 수를 알린다."""
        while True:
            item = self._q.get()
            if item is _STOP:
                return
            self._safe_deliver(str(item))
            with self._lock:
                dropped = self._dropped if self._q.empty() else 0
                self._dropped -= dropped
            if dropped:
                self._safe_deliver(f"{DEFAULT_ICON} [{self._label}] 알림 {dropped}건을 생략했습니다 - 대시보드 이벤트를 확인하세요")
            with self._lock:
                self._pending -= 1
                self._idle.notify_all()
            if self._send_gap_sec > 0 and not self._closing:
                self._wake.wait(self._send_gap_sec)

    def _safe_deliver(self, text: str) -> None:
        """`_deliver` 를 부르되 예상 못 한 예외(예: post 의 버그)로 보내기 스레드가 죽지 않게 경고만 남긴다."""
        try:
            self._deliver(text)
        except Exception as e:
            self._warn(f"디스코드 알림을 보내다 오류가 났습니다 ({type(e).__name__})")

    def _deliver(self, text: str) -> bool:
        """한 건을 보낸다 (네트워크·5xx 는 재시도, 429 는 기다렸다 재시도, 그 밖 4xx 는 버림).

        Args:
            text: 보낼 문구.

        Returns:
            보냈으면 True.
        """
        payload = {"content": text[:MAX_CONTENT], "username": "자동매매 봇", "allowed_mentions": {"parse": []}}
        deadline = self._clock() + self._retry_for_sec
        delay = self._first_retry_sec
        while True:
            wait: Optional[float] = None
            try:
                resp = self._post(self._url, json=payload, timeout=(3, 5))
            except requests.RequestException as e:
                err = type(e).__name__  # 문구에는 웹훅 주소가 들어 있다
            else:
                code = resp.status_code
                if 200 <= code < 300:
                    return True
                if code == 429:
                    wait, err = _retry_after(resp), "HTTP 429"
                elif 400 <= code < 500:
                    self._warn(f"디스코드 알림이 거부됐습니다 (HTTP {code}) - .env 의 DISCORD_WEBHOOK_URL 을 확인하세요")
                    return False
                else:
                    err = f"HTTP {code}"
            if wait is None:
                wait, delay = delay, min(delay * 2, self._max_retry_sec)
            if self._closing or self._clock() + wait > deadline:
                self._warn(f"디스코드 알림을 보내지 못해 버렸습니다 ({err})")
                return False
            self._wake.wait(wait)

    def _warn(self, message: str) -> None:
        """같은 경고는 WARN_EVERY_SEC 에 한 번만 (웹훅이 지워졌으면 알림마다 경고가 쌓이지 않게)."""
        now = self._clock()
        with self._lock:
            last = self._warned_at.get(message)
            if last is not None and now - last < WARN_EVERY_SEC:
                return
            self._warned_at[message] = now
        logger.warning(message)

    # -- 닫기 ---------------------------------------------------------------

    def close(self, timeout: float = 3.0) -> None:
        """새 알림을 받지 않고, 남은 알림을 timeout 까지 보낸 뒤 스레드를 멈춘다 (재시도는 하지 않는다).

        Args:
            timeout: 남은 알림을 기다릴 최대 초.
        """
        end = time.monotonic() + max(0.0, timeout)
        with self._lock:
            self._closing = True
            self._wake.set()
            while self._pending > 0 and time.monotonic() < end:
                self._idle.wait(max(0.0, end - time.monotonic()))
        try:
            self._q.put_nowait(_STOP)
        except queue.Full:  # 남은 알림을 다 못 보낸 채 시간이 다 됨 - 데몬 스레드라 프로세스 종료를 막지 않는다
            pass
        self._thread.join(max(0.0, end - time.monotonic()))


_active: Optional[DiscordNotifier] = None


def install(label: Optional[str] = None) -> Optional[DiscordNotifier]:
    """DISCORD_WEBHOOK_URL 이 있으면 알림기를 만들어 BOT_STATE 에 연결한다 (이미 있으면 바꾼다).

    Args:
        label: 메시지 앞 계좌 이름 (None 이면 현재 프로필 이름).

    Returns:
        알림기, 꺼져 있으면 None (주소 없음·https 아님).
    """
    global _active
    uninstall()
    url = env_str("DISCORD_WEBHOOK_URL")
    if not url:
        return None
    if not url.startswith("https://"):
        logger.warning("DISCORD_WEBHOOK_URL 이 https:// 로 시작하지 않아 디스코드 알림을 끕니다")
        return None
    _active = DiscordNotifier(url, label or profile.LABELS[profile.current()], dedupe_sec=DEDUPE_SEC,
                              queue_max=QUEUE_MAX, retry_for_sec=RETRY_FOR_SEC, first_retry_sec=FIRST_RETRY_SEC,
                              max_retry_sec=MAX_RETRY_SEC, send_gap_sec=SEND_GAP_SEC)
    BOT_STATE.set_notifier(_active.on_event)
    logger.info("디스코드 알림 켬 (킬 스위치·오류·연결 끊김 등)")
    return _active


def uninstall(timeout: float = 3.0) -> None:
    """알림기를 떼고 남은 알림을 timeout 까지 보낸다 (없으면 아무것도 안 함).

    Args:
        timeout: 남은 알림을 기다릴 최대 초.
    """
    global _active
    if _active is None:
        return
    BOT_STATE.set_notifier(None)
    active, _active = _active, None
    active.close(timeout)
