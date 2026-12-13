"""
장중 PC 대기 방지 (Windows SetThreadExecutionState) + 전원 상태 읽기 (GetSystemPowerStatus)

노트북(모던 스탠바이, `powercfg /a` 의 "Standby (S0 Low Power Idle)")은 화면이 꺼지면 바로 대기로 들어가
네트워크가 끊긴다 - 2026-10-12~16 장중 대기 진입이 매일 여러 번(이벤트 뷰어 Kernel-Power 506), 그때마다 시세·주문이
멈췄다. 세션 동안 시스템·화면이 필요하다고 알려 대기를 막는다(화면이 켜진 채로 있다). 세션이 끝나면 되돌린다.

- KEEP_AWAKE=0 이면 끈다(기본 켬). Windows 가 아니면 아무것도 안 한다.
- 이 상태는 '부른 스레드'에 걸린다. 세션 루프(이벤트 루프 스레드)에서 켜고 끈다.
- 노트북 덮개를 닫거나 전원 버튼을 누르면 이것으로도 막지 못한다(사용자가 고른 대기).

전원 상태(`power_status`)는 세션 감시(`session_watch.watch_power`)가 배터리 전환을 알리는 데 쓴다 - 충전기가 빠지면
40초~1분 뒤 Wi-Fi 가 끊기는 일이 잦았다(2026-10-16·19·21·22, research-log §2-13). 읽기만 하고 설정은 바꾸지 않는다.
"""

from __future__ import annotations

import ctypes
import logging
import os
from typing import Any, Dict, Optional

from strategy_builder.envutil import env_bool

logger = logging.getLogger(__name__)

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002

_IS_WINDOWS = os.name == "nt"


class SystemPowerStatus(ctypes.Structure):
    """Win32 SYSTEM_POWER_STATUS (ACLineStatus 0 배터리·1 전원 연결·255 모름, BatteryLifePercent 255 모름)."""

    _fields_ = [
        ("ACLineStatus", ctypes.c_ubyte),
        ("BatteryFlag", ctypes.c_ubyte),
        ("BatteryLifePercent", ctypes.c_ubyte),
        ("SystemStatusFlag", ctypes.c_ubyte),
        ("BatteryLifeTime", ctypes.c_ulong),
        ("BatteryFullLifeTime", ctypes.c_ulong),
    ]


def _kernel32() -> Any:
    """Win32 kernel32 (테스트가 가짜로 바꾼다)."""
    return ctypes.windll.kernel32  # type: ignore[attr-defined, unused-ignore]  # windll 은 윈도우에만 있음


def keep_awake(on: bool) -> bool:
    """세션 동안 PC 대기를 막거나(on=True) 원래대로 둔다(on=False).

    Args:
        on: True 면 시스템·화면 필요 상태를 켠다, False 면 끈다.

    Returns:
        실제로 설정했으면 True (Windows 가 아니거나 KEEP_AWAKE=0 이거나 실패하면 False).
    """
    if not _IS_WINDOWS or not env_bool("KEEP_AWAKE", True):
        return False
    flags = ES_CONTINUOUS | (ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED if on else 0)
    try:
        ok = bool(_kernel32().SetThreadExecutionState(flags))
    except (AttributeError, OSError) as e:  # windll 없음 등
        logger.warning("PC 대기 방지 설정 실패: %s", e)
        return False
    if ok:
        logger.info("PC 대기 방지 %s (세션 동안 화면·시스템 유지)", "켬" if on else "끔")
    return ok


def power_status() -> Optional[Dict[str, Any]]:
    """PC 전원 상태 - 배터리로 도는지와 배터리 잔량 (세션 루프가 2초마다 부른다, 블로킹 I/O 없음).

    Returns:
        {"on_battery": bool, "percent": int | None(잔량 모름)}. Windows 가 아니거나 조회에 실패했거나
        전원 연결 상태를 모르면 None (호출부는 아무것도 알리지 않는다). 배터리가 없는 PC 는 늘 on_battery False.
    """
    if not _IS_WINDOWS:
        return None
    st = SystemPowerStatus()
    try:
        ok = _kernel32().GetSystemPowerStatus(ctypes.byref(st))
    except (AttributeError, OSError):  # windll 없음 등 - 2초마다 부르므로 로그를 남기지 않는다
        return None
    if not ok or st.ACLineStatus not in (0, 1):
        return None
    pct = int(st.BatteryLifePercent)
    return {"on_battery": st.ACLineStatus == 0, "percent": pct if pct <= 100 else None}
