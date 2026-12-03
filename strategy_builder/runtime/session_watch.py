"""
세션 감시 - KIS 연결 상태·배터리 전환은 세션 루프(2초)에서, 프로그램 정지(PC 대기)는 따로 도는 1초 감시 작업에서 보고
이벤트·경고 칩으로 알린다 (2026-10-18, 멈춤 감시 분리 2026-11-10)

main.run_session 이 부른다. KIS 를 부르지 않는다 - 연결 상태는 호출부가 넘긴 kis_auth.net_status() 결과다.
- 연결 끊김: 끊긴 동안 `network` 경고 칩(critical, 원인·시각), NET_EVENT_MIN_SEC 넘게 이어진 끊김만 그때와 복구될 때
  system 이벤트 한 번씩(외부 알림 포함, 2026-10-28 - 몇 초짜리 끊김은 칩만).
- 프로그램 정지: 멈춤 감시(start_pause_watch)가 PAUSE_REPORT_SEC 넘게 깨어나지 못했으면(노트북 대기 등으로 프로세스가
  멈춤) 이벤트(외부 알림 포함), STALL_LOG_SEC 넘으면 경고 로그만. 세션 루프는 킬 스위치 잔고 조회 같은 KIS 호출을
  기다리므로 그 간격으로 재면 느린 응답이 멈춤처럼 보인다(2026-11-10 실전 - research-log §2-28).
- 배터리 전환(2026-10-23): 배터리로 도는 동안 `power` 경고 칩(잔량 POWER_LOW_PCT 이하면 critical), 배터리로 바뀔 때
  (세션을 배터리로 시작할 때도) 이벤트(외부 알림 포함), 충전기가 다시 연결되면 이벤트. 전원 상태는 호출부가 넘긴
  keep_awake.power_status() 결과다. 이벤트 문구 앞부분(POWER_*_MSG)은 log_analysis 가 배터리 구간을 셀 때 쓴다.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any, Dict, Optional

from .state import BOT_STATE

logger = logging.getLogger(__name__)

# 멈춤 감시 주기(초) - 잠만 자는 작업이라 KIS 응답이 느려도 늦지 않는다. 늦게 깨어나면 이벤트 루프·프로세스가 멈춘 것
HEARTBEAT_SEC = 1.0
# 멈춤 감시 작업 이름 (테스트가 세션 동안 떠 있는지 본다)
PAUSE_WATCH_TASK = "pause-watch"
# 멈춤 감시가 이보다 오래 깨어나지 못했으면(프로세스가 멈춤 - 노트북 대기 등) 이벤트로 알린다
PAUSE_REPORT_SEC = 30
# 멈춤 감시가 이보다 늦게 깨어나면(평소 1초 + 2초) 경고 로그만 남긴다 - 3초 넘는 틱 공백이 프로그램·PC 쪽 멈춤인지 가리는 기록
STALL_LOG_SEC = 3
# 배터리 이벤트 문구 앞부분 (log_analysis 가 이 문구로 배터리 구간을 센다 - 바꾸면 함께)
POWER_BATTERY_MSG = "전원: 배터리로 동작 중"
POWER_AC_MSG = "전원: 충전기 연결"
POWER_LOW_PCT = 20  # 배터리 잔량이 이 % 이하면 경고 칩을 critical 로
# 끊김이 이보다 오래 이어질 때만 이벤트·외부 알림 (칩은 바로) - 10/28 실전 끊김 455번 중 326번이 10초 안에 복구됐다
NET_EVENT_MIN_SEC = 10
# KIS 연결 끊김 원인별 안내 (kis_auth._failure_cause)
NET_CAUSE_HINT = {
    "dns": "DNS 실패 - PC 네트워크·절전 확인",
    "refused": "연결 거부 - PC 네트워크·방화벽 확인",
    "connect_timeout": "연결 시간 초과 - PC 네트워크 확인",
    "read_timeout": "응답 시간 초과 - KIS 서버 지연 또는 네트워크",
    "reset": "연결이 끊김 - 네트워크 확인",
    "ssl": "보안 연결 오류",
}


def wall_now() -> float:
    """벽시계 epoch 초 (프로세스 정지 감지용 - 테스트가 바꾼다. time.time 은 세션 테스트가 가짜 시계로 바꿔 쓰므로 따로)."""
    return datetime.now().timestamp()


def watch_network(was_down: bool, status: Dict[str, Any]) -> bool:
    """KIS 연결 끊김을 경고 칩으로 바로 보이고, NET_EVENT_MIN_SEC 넘게 이어진 끊김만 이벤트(외부 알림)로 남긴다.

    칩은 끊기면 바로 띄우고 연결되면 바로 내린다. 이벤트는 끊긴 지(`since`) NET_EVENT_MIN_SEC 가 지나면 한 번, 그
    끊김이 풀리면 복구 한 번 - 몇 초짜리 끊김마다 두 줄씩 남기면 이벤트 목록이 밀리고 알림이 쏟아진다(끊김 문구에
    시각이 들어가 알림의 '같은 문구 10분 1회'에도 걸리지 않는다). 끊긴 시각을 모르면 바로 알린다. 복구 문구에도
    복구 시각을 넣는다 - 문구가 늘 같으면 10분 안의 두 번째 복구 알림이 중복으로 빠져 끊김이 계속되는 것처럼 보인다.

    Args:
        was_down: 지난 확인 때 끊김을 이벤트로 알린 채였는지 (이 함수의 지난 반환값).
        status: kis_auth.net_status() 결과 (down·since·cause).

    Returns:
        끊김을 알렸고 아직 끊겨 있는지 (끊겼어도 아직 알리지 않았으면 False).
    """
    if not status.get("down"):
        BOT_STATE.clear_alert("network")
        if was_down:
            at = datetime.fromtimestamp(wall_now()).strftime("%H:%M:%S")
            BOT_STATE.add_event("system", f"KIS 연결 복구 ({at}) - 시세·주문을 이어 갑니다", notify=True)
        return False
    hint = NET_CAUSE_HINT.get(str(status.get("cause")), "네트워크 확인")
    since = str(status.get("since") or "")[11:19]
    msg = f"KIS 연결 끊김 ({hint}){f' {since}부터' if since else ''} - 시세·주문이 멈춰 있습니다"
    BOT_STATE.set_alert("network", "critical", msg)
    if was_down:
        return True
    if _down_sec(status.get("since")) < NET_EVENT_MIN_SEC:
        return False
    BOT_STATE.add_event("system", msg, notify=True)
    return True


def _down_sec(since: Any) -> float:
    """끊긴 지 몇 초인지 (`since` = 끊긴 시각 ISO 문자열). 없거나 읽지 못하면 inf (바로 알린다)."""
    try:
        return wall_now() - datetime.fromisoformat(str(since)).timestamp()
    except ValueError:
        return float("inf")


def start_pause_watch() -> "asyncio.Task[None]":
    """프로그램 정지(PC 대기)를 재는 멈춤 감시 작업을 띄운다 (세션 동안 - 끝에서 stop_pause_watch).

    세션 루프는 킬 스위치 잔고 조회 같은 KIS 호출을 기다리므로 그 간격으로 재면 느린 응답이 멈춤처럼 보였다
    (2026-11-10 실전: '세션 루프 지연' 33줄 중 31줄이 잔고·예수금 조회 지연과 겹침). 이 작업은 KIS 를 부르지 않고
    HEARTBEAT_SEC 마다 잠만 자므로, 늦게 깨어나면 이벤트 루프나 프로세스(PC 대기)가 멈춘 것이다.

    Returns:
        감시 작업 (이름 PAUSE_WATCH_TASK).
    """
    return asyncio.create_task(_pause_watch_loop(), name=PAUSE_WATCH_TASK)


async def _pause_watch_loop() -> None:
    """HEARTBEAT_SEC 마다 깨어나 벽시계 간격을 watch_pause 로 잰다 (취소될 때까지, 예외가 나도 계속)."""
    last = wall_now()
    while True:
        await asyncio.sleep(HEARTBEAT_SEC)
        try:
            last = watch_pause(last, wall_now())
        except Exception:  # 감시가 조용히 죽으면 PC 대기를 모른다 - 남기고 다음 바퀴에 다시 잰다
            logger.exception("멈춤 감시 예외")
            last = wall_now()


def stop_pause_watch(task: Optional["asyncio.Task[None]"]) -> None:
    """start_pause_watch 작업을 멈춘다.

    Args:
        task: 감시 작업 (None 이면 아무것도 하지 않는다 - 세션이 감시를 띄우기 전에 끝난 경우).
    """
    if task is not None:
        task.cancel()


def watch_pause(last_wall: float, now: float) -> float:
    """멈춤 감시가 PAUSE_REPORT_SEC 넘게 깨어나지 못했으면(노트북 대기 등으로 프로세스가 멈춤) 이벤트로 알린다.

    그보다 짧아도 STALL_LOG_SEC 넘게 늦었으면 경고 로그만 남긴다(이벤트·알림 없음). 같은 때의 `KIS 요청 지연` 줄과
    견주어 틱 공백이 요청 쪽(KIS·네트워크)인지 프로그램·PC 쪽인지 가른다.

    Args:
        last_wall: 지난 확인 때 벽시계 (epoch 초).
        now: 지금 벽시계 (wall_now()).

    Returns:
        now (다음 확인의 last_wall).
    """
    gap = now - last_wall
    if gap >= PAUSE_REPORT_SEC:
        took = f"{int(gap // 60)}분" if gap >= 60 else f"{int(gap)}초"
        msg = f"프로그램이 {took} 멈춰 있었습니다 (PC 대기·절전 의심) - 그동안 시세·주문 없음"
        logger.warning(msg)
        BOT_STATE.add_event("system", msg, notify=True)
    elif gap >= STALL_LOG_SEC:
        logger.warning("멈춤 감시 지연 %.1f초 (평소 1초) - 그동안 프로그램·PC 가 멈춤 (KIS 응답 대기와 무관)", gap)
    return now


def watch_power(was_on_battery: Optional[bool], status: Optional[Dict[str, Any]]) -> Optional[bool]:
    """PC 가 배터리로 바뀌면 경고 칩·이벤트로 알린다 (충전기가 빠진 뒤 Wi-Fi 가 자주 끊겼다 - research-log §2-13).

    Args:
        was_on_battery: 지난 확인 때 배터리였는지 (세션 첫 확인이면 None - 배터리면 바로 알린다).
        status: keep_awake.power_status() 결과 (None 이면 모름 - 아무것도 바꾸지 않는다).

    Returns:
        지금 배터리인지 (모르면 was_on_battery 그대로).
    """
    if status is None:
        return was_on_battery
    on_battery = bool(status.get("on_battery"))
    if on_battery:
        pct = status.get("percent")
        msg = (f"{POWER_BATTERY_MSG}{f' (잔량 {pct}%)' if pct is not None else ''} - 충전기를 연결하세요 "
               "(배터리일 때 Wi-Fi 가 자주 끊깁니다)")
        low = pct is not None and pct <= POWER_LOW_PCT
        BOT_STATE.set_alert("power", "critical" if low else "warning", msg)
        if not was_on_battery:
            logger.warning(msg)
            BOT_STATE.add_event("system", msg, notify=True)
    elif was_on_battery:
        BOT_STATE.clear_alert("power")
        BOT_STATE.add_event("system", f"{POWER_AC_MSG} - 배터리 경고를 내립니다")
    return on_battery
