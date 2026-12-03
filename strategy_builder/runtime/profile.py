"""
계좌 프로필 (모의 demo / 실전 real)

kis_auth 는 프로세스당 계좌 하나만 다루는 전역 구조라, 모의·실전 대시보드는 **별도 프로세스**로 띄운다.
프로세스의 프로필은 KIS_ENV 로 정해지며 설정 파일·로그 폴더·포트·실전 기본값이 여기서 나온다.
"""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Literal, Optional, Set

logger = logging.getLogger(__name__)

Profile = Literal["demo", "real"]

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PORTS = {"demo": 8100, "real": 8101}
LABELS = {"demo": "모의투자", "real": "실전투자"}

# 1회 주문 금액 상한
#   - 상한 값은 대시보드 설정(max_order_amount)으로 바꾼다. 실전 기본 10만원.
#   - 대시보드에서 올릴 수 있는 최대치(ceiling)는 .env 의 MAX_ORDER_AMOUNT 로만 바꾼다. 실전 기본 100만원.
REAL_DEFAULT_MAX_ORDER_AMOUNT = 100_000
REAL_DEFAULT_ORDER_CEILING = 1_000_000
REAL_DEFAULT_ALLOC_BUDGET_CEILING = 1_000_000  # 자산배분 예산 최대치 (.env ALLOC_MAX_BUDGET 로만 바꿈)
REAL_DEFAULT_OVERNIGHT_BUDGET_CEILING = 1_000_000  # 오버나잇 예산 최대치 (.env OVERNIGHT_MAX_BUDGET 로만 바꿈)
# .env MAX_ORDER_AMOUNT 로 받아 주는 표기: 숫자, 세 자리 쉼표·밑줄, 끝의 .0 과 '원'
_AMOUNT_RE = re.compile(r"^([+-]?)(\d+|\d{1,3}(?:,\d{3})+|\d{1,3}(?:_\d{3})+)(?:\.0+)?\s*원?$")
_WARNED: Set[str] = set()  # 이미 경고한 잘못된 MAX_ORDER_AMOUNT 값


def normalize(env: Optional[str]) -> Profile:
    """KIS_ENV 값 → 프로필. real/prod(대소문자 무시)만 실전, 그 밖(빈 값 포함)은 모의."""
    return "real" if str(env or "").strip().lower() in ("real", "prod") else "demo"


def current() -> Profile:
    """이 프로세스의 프로필 (KIS_ENV, 기본 demo)."""
    return normalize(os.environ.get("KIS_ENV", "demo"))


def other(profile: Optional[Profile] = None) -> Profile:
    """반대편 프로필 (대시보드 상단 탭의 다른 계좌)."""
    return "demo" if (profile or current()) == "real" else "real"


def settings_path(profile: Optional[Profile] = None) -> Path:
    """프로필 설정 파일 경로 config/bot_settings.<demo|real>.json (None 이면 현재 프로필)."""
    return PROJECT_ROOT / "config" / f"bot_settings.{profile or current()}.json"


def legacy_settings_path() -> Path:
    """프로필 분리 전 파일 (모의에서만 읽기 호환)"""
    return PROJECT_ROOT / "config" / "bot_settings.json"


def log_subdir(profile: Optional[Profile] = None) -> str:
    """프로필 로그 폴더 (프로젝트 루트 기준 상대 경로 logs/<demo|real>)."""
    return f"logs/{profile or current()}"


def port(profile: Optional[Profile] = None) -> int:
    """대시보드 포트. .env 는 두 계좌가 같이 읽으므로 계좌별 변수(DASHBOARD_PORT_DEMO / _REAL)로만 바꾼다

    Args:
        profile: 프로필 (None 이면 현재 프로필).

    Returns:
        포트 번호 (기본 demo 8100 / real 8101, 1024~65535 밖이면 기본값).
    """
    from strategy_builder.envutil import env_int

    p = profile or current()
    return env_int(f"DASHBOARD_PORT_{p.upper()}", DEFAULT_PORTS[p], 1024, 65535)


def _warn_once(raw: str, message: str) -> None:
    """같은 잘못된 값은 한 번만 경고한다 (상태 조회가 2초마다 최대치를 읽는다)."""
    if raw not in _WARNED:
        _WARNED.add(raw)
        logger.warning(message)


def order_ceiling(profile: Optional[Profile] = None) -> int:
    """대시보드에서 설정할 수 있는 1회 주문 상한의 최대치(원). 0 = 제한 없음.

    실전 전용: .env 의 MAX_ORDER_AMOUNT 가 있으면 그 값, 없으면 100만원. 모의는 제한 없음.
    .env 는 두 계좌가 함께 읽으므로 실전 최대치가 풀리지 않게 한다:

    - 숫자(``500000``)와 흔한 표기(``500,000``·``500_000``·``500000원``·``500000.0``)는 그대로 읽는다.
    - 0·음수는 기본 최대치 100만원 (끌 수 없음) - 경고.
    - 읽지 못하는 값(``5e5``·``50만``·소수 원 등)은 **가장 낮은 기본 상한 10만원**으로 - 경고. 예전엔 조용히
      100만원으로 돌아가, 최대치를 낮추려고 쓴 값이 오히려 최대치를 올렸다.

    Args:
        profile: 프로필 (None 이면 현재 프로필).

    Returns:
        최대치(원), 모의는 0.
    """
    if (profile or current()) != "real":
        return 0
    return _amount_env("MAX_ORDER_AMOUNT", "1회 주문 상한", REAL_DEFAULT_ORDER_CEILING)


def alloc_budget_ceiling(profile: Optional[Profile] = None) -> int:
    """대시보드에서 설정할 수 있는 자산배분 예산(alloc_budget)의 최대치(원). 0 = 제한 없음.

    실전 전용: .env 의 ALLOC_MAX_BUDGET (없으면 100만원). 해석 규칙은 MAX_ORDER_AMOUNT 와 같다 - 0·음수는 기본
    100만원, 읽지 못하는 값은 가장 낮은 10만원(경고). 모의는 제한 없음.

    Args:
        profile: 프로필 (None 이면 현재 프로필).

    Returns:
        최대치(원), 모의는 0.
    """
    if (profile or current()) != "real":
        return 0
    return _amount_env("ALLOC_MAX_BUDGET", "자산배분 예산", REAL_DEFAULT_ALLOC_BUDGET_CEILING)


def overnight_budget_ceiling(profile: Optional[Profile] = None) -> int:
    """대시보드에서 설정할 수 있는 오버나잇 예산(overnight_budget)의 최대치(원). 0 = 제한 없음.

    실전 전용: .env 의 OVERNIGHT_MAX_BUDGET (없으면 100만원). 해석 규칙은 MAX_ORDER_AMOUNT 와 같다 - 0·음수는 기본
    100만원, 읽지 못하는 값은 가장 낮은 10만원(경고). 모의는 제한 없음.

    Args:
        profile: 프로필 (None 이면 현재 프로필).

    Returns:
        최대치(원), 모의는 0.
    """
    if (profile or current()) != "real":
        return 0
    return _amount_env("OVERNIGHT_MAX_BUDGET", "오버나잇 예산", REAL_DEFAULT_OVERNIGHT_BUDGET_CEILING)


def _amount_env(name: str, label: str, default: int) -> int:
    """실전 금액 최대치 환경변수 해석 (MAX_ORDER_AMOUNT·ALLOC_MAX_BUDGET 공용).

    Args:
        name: 환경변수 이름.
        label: 경고 문구에 쓸 이름.
        default: 비었거나 0 이하일 때의 최대치.

    Returns:
        최대치(원). 읽지 못하는 값이면 REAL_DEFAULT_MAX_ORDER_AMOUNT(가장 낮은 상한).
    """
    from strategy_builder.envutil import env_str

    raw = env_str(name)
    if not raw:
        return default
    m = _AMOUNT_RE.match(raw)
    if m is None:
        _warn_once(raw, f"{name}={raw!r} 를 읽지 못했습니다 - {label} 최대치를 가장 낮은 "
                        f"{REAL_DEFAULT_MAX_ORDER_AMOUNT:,}원으로 둡니다 (숫자만 쓰세요, 예 500000)")
        return REAL_DEFAULT_MAX_ORDER_AMOUNT
    value = int(m.group(1) + re.sub(r"[,_]", "", m.group(2)))
    if value <= 0:
        _warn_once(raw, f"{name}={raw} 는 0 이하라 기본 최대치 {default:,}원을 씁니다 (실전 최대치는 끌 수 없음)")
        return default
    return value


def max_order_amount(profile: Optional[Profile] = None) -> int:
    """설정 파일이 없을 때의 1회 주문 상한 기본값(원). 0 = 제한 없음. 실전 10만원 (최대치를 넘지 않게)."""
    if (profile or current()) != "real":
        return 0
    ceiling = order_ceiling("real")
    return min(REAL_DEFAULT_MAX_ORDER_AMOUNT, ceiling) if ceiling else REAL_DEFAULT_MAX_ORDER_AMOUNT
