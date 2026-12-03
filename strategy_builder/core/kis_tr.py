"""
KIS 주문·체결 조회 TR_ID 선택 (예전 / 새, 2026-10-18)

KIS 는 현금 주문 TR_ID 를 TTTC0802U(매수)/0801U(매도) → TTTC0012U/0011U 로 바꾸며 필드를 더했다
(거래소 구분 EXCG_ID_DVSN_CD - NXT 대응, 매도유형 SLL_TYPE, 조건가격 CNDT_PRIC). 주식일별주문체결조회도
TTTC8001R → TTTC0081R (EXCG_ID_DVSN_CD 추가). 예전 TR_ID 는 모의·실전에서 동작이 확인됐고 새 것은 계좌마다 확인이
필요해, .env 의 KIS_NEW_TR_IDS 로 계좌별로 켠다 (기본은 모두 예전):

    KIS_NEW_TR_IDS=demo        모의만 새 TR_ID
    KIS_NEW_TR_IDS=demo,real   (= all) 둘 다

여기 함수들은 실전 기준 TR_ID(T 로 시작)를 돌려준다 - 모의 V 변환은 호출부의 data_fetcher.tr_id_for 가 한다.
의존성 없음 (data_fetcher·order_executor 가 import 한다).
"""

from __future__ import annotations

import logging
from typing import Dict, Optional, Set

from strategy_builder.envutil import env_str

logger = logging.getLogger(__name__)

_KNOWN = {"demo", "real", "all"}
_WARNED: Set[str] = set()  # 이미 경고한 잘못된 KIS_NEW_TR_IDS 값


def use_new_tr_ids(is_real: bool) -> bool:
    """이 계좌(실전/모의)가 새 TR_ID 를 쓰는지 (.env KIS_NEW_TR_IDS - 프로세스가 시작할 때 읽힌 환경변수).

    Args:
        is_real: 실전 계좌인지.

    Returns:
        새 TR_ID 를 쓰면 True. 알 수 없는 값은 경고(값마다 한 번) 후 무시.
    """
    raw = env_str("KIS_NEW_TR_IDS").lower()
    items = {x.strip() for x in raw.split(",") if x.strip()}
    unknown = items - _KNOWN
    if unknown and raw not in _WARNED:
        _WARNED.add(raw)
        logger.warning("KIS_NEW_TR_IDS=%s 에서 %s 는 알 수 없는 값이라 무시합니다 (demo / real / all)",
                       raw, ", ".join(sorted(unknown)))
    return "all" in items or ("real" if is_real else "demo") in items


def order_tr(is_buy: bool, is_real: bool) -> str:
    """현금 주문 TR_ID (실전 기준).

    Args:
        is_buy: 매수면 True.
        is_real: 실전 계좌인지 (새 TR_ID 사용 여부 판단).

    Returns:
        예전 TTTC0802U/0801U 또는 새 TTTC0012U/0011U.
    """
    if use_new_tr_ids(is_real):
        return "TTTC0012U" if is_buy else "TTTC0011U"
    return "TTTC0802U" if is_buy else "TTTC0801U"


def order_extra(is_buy: bool, is_real: bool) -> Dict[str, str]:
    """새 주문 TR_ID 에 더하는 필드 (예전 TR_ID 면 빈 dict).

    Args:
        is_buy: 매수면 True (매도는 SLL_TYPE 01 일반매도).
        is_real: 실전 계좌인지.

    Returns:
        EXCG_ID_DVSN_CD(KRX - 예전처럼 한국거래소로만)·SLL_TYPE·CNDT_PRIC.
    """
    if not use_new_tr_ids(is_real):
        return {}
    return {"EXCG_ID_DVSN_CD": "KRX", "SLL_TYPE": "" if is_buy else "01", "CNDT_PRIC": ""}


def _ccld_new(is_real: bool, new: Optional[bool]) -> bool:
    """체결 조회에 새 TR_ID 를 쓸지 (new 가 주어지면 그 값, 아니면 .env 플래그)."""
    return use_new_tr_ids(is_real) if new is None else new


def daily_ccld_tr(is_real: bool, new: Optional[bool] = None) -> str:
    """주식일별주문체결조회 TR_ID (실전 기준, 3개월 이내): 예전 TTTC8001R / 새 TTTC0081R.

    Args:
        is_real: 실전 계좌인지.
        new: True/False 면 플래그와 관계없이 새/예전 (지난 날짜 채우기: 2026-10-18 모의에서 예전 TR 은 지난 날짜의
            행을 주지 않고 합계만 줬다 - 새 TR 은 줬다).

    Returns:
        TR_ID.
    """
    return "TTTC0081R" if _ccld_new(is_real, new) else "TTTC8001R"


def daily_ccld_extra(is_real: bool, new: Optional[bool] = None) -> Dict[str, str]:
    """새 체결 조회 TR_ID 에 더하는 필드 - 거래소 ALL (킬 스위치가 취소할 미체결이 다른 거래소에 있어도 보이게).

    Args:
        is_real: 실전 계좌인지.
        new: daily_ccld_tr 과 같다.

    Returns:
        추가 필드 (예전 TR_ID 면 빈 dict).
    """
    return {"EXCG_ID_DVSN_CD": "ALL"} if _ccld_new(is_real, new) else {}
