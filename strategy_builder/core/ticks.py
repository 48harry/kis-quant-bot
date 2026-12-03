"""
KRX 호가 단위 (한 곳에서만 정의)

- 주식: 2023-01-25 개편 기준 가격대별 단위
- ETF·ETN: 2,000원 미만 1원, 이상 5원
주문가 반올림(order_executor)과 초단타 청산 폭(scalper)이 같은 규칙을 쓴다.
"""

from __future__ import annotations

import math

# ETF 운용사 브랜드 (종목명 접두어로 ETF 판별 - 코드만으로는 구분되지 않음)
ETF_BRANDS = ("KODEX", "TIGER", "ACE", "SOL", "RISE", "PLUS", "HANARO", "KIWOOM", "KOSEF", "ARIRANG",
              "KBSTAR", "1Q", "WON", "BNK", "DAISHIN", "TIMEFOLIO", "KoAct", "UNICORN", "TRUSTON", "FOCUS",
              "마이다스", "에셋플러스", "파워", "히어로즈", "VITA", "ITF", "TREX", "HK")

_STOCK_TABLE = ((2_000, 1), (5_000, 5), (20_000, 10), (50_000, 50), (200_000, 100), (500_000, 500))


def stock_tick_size(price: float) -> int:
    """주식 호가 단위 (2023-01-25 개편 표 기준).

    Args:
        price: 기준 가격(원).

    Returns:
        해당 가격대의 호가 단위(원). 50만원 이상은 1,000원.
    """
    for limit, tick in _STOCK_TABLE:
        if price < limit:
            return tick
    return 1_000


def etf_tick_size(price: float) -> int:
    """ETF·ETN 호가 단위.

    Args:
        price: 기준 가격(원).

    Returns:
        2,000원 미만 1원, 이상 5원.
    """
    return 1 if price < 2_000 else 5


def is_etf_name(name: str) -> bool:
    """종목명이 ETF 운용사 브랜드(`ETF_BRANDS`)로 시작하는지.

    종목코드만으로는 ETF 를 구분할 수 없어 이름 접두어로 판별한다(대소문자 무시).

    Args:
        name: 종목명. None·빈 값이면 False.

    Returns:
        ETF 로 보이면 True.
    """
    return str(name or "").strip().upper().startswith(tuple(b.upper() for b in ETF_BRANDS))


def tick_size(price: float, etf: bool = False) -> int:
    """가격·종류에 맞는 호가 단위.

    Args:
        price: 기준 가격(원).
        etf: True 면 ETF 규칙, False 면 주식 규칙.

    Returns:
        호가 단위(원).
    """
    return etf_tick_size(price) if etf else stock_tick_size(price)


def round_to_tick(price: float, up: bool, etf: bool = False) -> int:
    """호가 단위로 맞춤. up=True 면 올림(매도에 유리), False 면 내림(매수에 유리)

    Args:
        price: 맞출 가격(원).
        up: True 면 올림, False 면 내림.
        etf: True 면 ETF 호가 단위를 쓴다.

    Returns:
        호가 단위에 맞춘 정수 가격.
    """
    tick = tick_size(price, etf)
    return int((math.ceil if up else math.floor)(price / tick) * tick)
