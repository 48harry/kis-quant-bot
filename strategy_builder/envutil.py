"""
환경변수 읽기 공용 함수

.env 값이 비었거나 잘못돼도(오타, `KEY=  # 주석` 이 값으로 읽힌 경우 등) 프로그램이 죽지 않고 기본값으로
돌아가며 경고를 남긴다. 범위(lo~hi)를 벗어나면 기본값을 쓴다 - 조용히 잘라 쓰면 원인을 못 찾는다.

kis_auth 도 이 모듈을 쓰므로 strategy_builder 의 다른 모듈을 import 하지 않는다 (순환 import 방지).
"""

from __future__ import annotations

import logging
import math
import os
from typing import Callable, Optional, TypeVar

logger = logging.getLogger(__name__)
T = TypeVar("T", int, float)

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


def env_str(name: str, default: str = "") -> str:
    """앞뒤 공백 제거. 비었거나 '#' 로 시작(주석이 값으로 읽힘)하면 default

    Args:
        name: 환경변수 이름.
        default: 없거나 빈 값·주석일 때 돌려줄 값.

    Returns:
        공백을 제거한 값 또는 default.
    """
    raw = os.environ.get(name)
    if raw is None:
        return default
    raw = raw.strip()
    return default if not raw or raw.startswith("#") else raw


def _env_number(name: str, default: T, cast: Callable[[str], T], lo: Optional[T], hi: Optional[T]) -> T:
    """숫자 환경변수 공용 구현. 변환 실패·NaN/무한대·범위(lo~hi, 양끝 포함) 밖이면 경고 후 default.

    범위를 벗어난 값을 잘라 쓰지 않고 기본값으로 되돌린다 - 조용히 보정하면 원인을 찾기 어렵다.

    Args:
        name: 환경변수 이름.
        default: 비었거나 잘못된 값일 때 쓸 기본값.
        cast: 문자열 → 숫자 변환 함수 (실패 시 TypeError/ValueError/OverflowError).
        lo: 허용 최솟값 (None 이면 제한 없음).
        hi: 허용 최댓값 (None 이면 제한 없음).

    Returns:
        변환된 값 또는 default.
    """
    raw = env_str(name)
    if not raw:
        return default
    try:
        value = cast(raw)
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError("not finite")
    except (TypeError, ValueError, OverflowError):
        logger.warning("환경변수 %s=%r 을(를) 숫자로 읽지 못해 기본값 %s 사용", name, raw, default)
        return default
    if (lo is not None and value < lo) or (hi is not None and value > hi):
        logger.warning("환경변수 %s=%s 이(가) 허용 범위(%s~%s)를 벗어나 기본값 %s 사용", name, value, lo, hi, default)
        return default
    return value


def env_int(name: str, default: int, lo: Optional[int] = None, hi: Optional[int] = None) -> int:
    """정수 환경변수. "5.0" 처럼 정수인 소수 표기는 허용하고 "5.5" 는 잘못된 값으로 본다.

    Args:
        name: 환경변수 이름.
        default: 비었거나 잘못됐거나 범위 밖일 때 쓸 값.
        lo: 허용 최솟값(포함, None 이면 제한 없음).
        hi: 허용 최댓값(포함, None 이면 제한 없음).

    Returns:
        읽은 정수 또는 default (잘못된 값이면 경고 로그를 남긴다).
    """
    return _env_number(name, default, lambda s: int(float(s)) if float(s).is_integer() else int(s), lo, hi)


def env_float(name: str, default: float, lo: Optional[float] = None, hi: Optional[float] = None) -> float:
    """실수 환경변수. NaN·무한대는 잘못된 값으로 본다.

    Args:
        name: 환경변수 이름.
        default: 비었거나 잘못됐거나 범위 밖일 때 쓸 값.
        lo: 허용 최솟값(포함, None 이면 제한 없음).
        hi: 허용 최댓값(포함, None 이면 제한 없음).

    Returns:
        읽은 실수 또는 default (잘못된 값이면 경고 로그를 남긴다).
    """
    return _env_number(name, default, float, lo, hi)


def env_bool(name: str, default: bool = False) -> bool:
    """켜기/끄기 환경변수. 1/true/yes/on, 0/false/no/off 만 인정(대소문자 무시).

    Args:
        name: 환경변수 이름.
        default: 비었거나 인식할 수 없는 값일 때 쓸 값.

    Returns:
        읽은 bool 또는 default (인식할 수 없는 값이면 경고 로그를 남긴다).
    """
    raw = env_str(name).lower()
    if not raw:
        return default
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    logger.warning("환경변수 %s=%r 은(는) 켜기/끄기 값이 아니어서 기본값 %s 사용", name, raw, default)
    return default
