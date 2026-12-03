"""
시장 스탠스 순수 로직 - 기준 종목(설정 `scalp_regime_ref`, 기본 069500 KODEX 200)의 전일 종가 대비 등락으로 정하는
초단타 스탠스 (KIS 호출·파일 I/O 없음).

그날 장 시세로 봇이 스스로 정한다(2026-10-29 사용자 결정 - 아침 뉴스 스탠스가 하루 종일 고정돼 10/27 갭 상승·10/28
코스피 +6% 날에도 매수를 막고 줄였다). 엔진(`ScalpEngine`)이 매 틱 자기 값을 계산하고, 호출부(main·재생)가 기준 종목
엔진의 값을 다른 종목 엔진에 주입한다 - 1단계 시장 국면과 같은 방식이라 실시간·섀도·재생이 같은 규칙을 쓴다.
설계: docs/superpowers/specs/2026-10-29-market-stance-design.md §2.

등급 (`GRADES`·`BOUNDS`·`RELEASE`·`MULTS`, 잠정값 - 테스트로 고정)
    전일 종가 대비 % 가 −2.5 이하 급락(신규·추가 매수 중지) / −1.0 이하 약세(1회 금액 ×0.75) / +2.0 이상 강세(×1.0 -
    재생 평가로 1.2 를 뺐다, 표시·기록용) / 그 밖 보합(×1.0). 한 단계 풀리려면 경계 × 0.5 까지 돌아와야 한다(1단계 국면의
    `REGIME_RELEASE` 와 같은 규칙) - 경계 근처에서 흔들려도 등급이 튀지 않게.
실패 = 중립
    가격·전일 종가가 없거나 0 이하·유한한 수가 아니면 `classify` 가 None 을 돌려주고, 호출부는 스탠스 없이(배율 1.0) 돈다.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Optional

GRADES = ("급락", "약세", "보합", "강세")
# 등급 사이 경계 (전일 종가 대비 %): BOUNDS[i] 는 GRADES[i] 와 GRADES[i + 1] 사이. 0 보다 작은 경계는 '이하'면 아래
# 등급으로, 0 보다 큰 경계는 '이상'이면 위 등급으로 들어간다
BOUNDS = (-2.5, -1.0, 2.0)
RELEASE = 0.5  # 한 단계 풀리려면 경계 × 이 값까지 돌아와야 한다 (1단계 국면 REGIME_RELEASE 와 같음)
# 등급별 1회 매수 금액 배율 (0 = 신규·추가 매수 중지). 강세 1.2 는 재생 평가(2026-10-29, research-log §2-18)에서 1년 1분봉
# 강세 진입 거래 합계가 손실이고 최근 틱에서 평균보다 나빠 미리 정한 규칙대로 1.0 (등급은 표시·기록용으로 남긴다)
MULTS = (0.0, 0.75, 1.0, 1.0)
NEUTRAL = sum(b < 0 for b in BOUNDS)  # 보합의 순번 - 직전 등급이 없을 때 출발점
DAY_PCT_DIGITS = 6  # 전일 대비 % 반올림 자릿수 - 1,040 → 1,027 이 −1.2499999999999956 이 돼 경계를 넘지 않게
BLOCK_EFFECT = "신규·추가 매수 중지"


@dataclass(frozen=True)
class MarketStance:
    """시장 스탠스 한 시점 값 (불변 - 다른 종목 스레드가 읽는 동안 통째로 바뀐다).

    Attributes:
        level: GRADES 순번 (0 = 급락 … 3 = 강세).
        day_pct: 기준 종목 전일 종가 대비 % (소수 6자리).
    """

    level: int
    day_pct: float

    @property
    def grade(self) -> str:
        """등급 이름 (급락/약세/보합/강세)."""
        return GRADES[self.level]

    @property
    def mult(self) -> float:
        """1회 매수 금액 배율 (0 = 매수 중지)."""
        return MULTS[self.level]

    @property
    def blocks(self) -> bool:
        """신규·추가 매수를 막는 등급인지 (배율 0 이하)."""
        return self.mult <= 0

    def describe(self) -> str:
        """화면·이벤트 문구 "약세 (전일 대비 -1.02%)"."""
        return f"{self.grade} (전일 대비 {self.day_pct:+.2f}%)"

    def effect(self) -> str:
        """초단타에 미치는 효과 문구 - "1회 매수 ×0.75" 또는 "신규·추가 매수 중지"."""
        return BLOCK_EFFECT if self.blocks else f"1회 매수 ×{self.mult:g}"


def next_level(level: int, day_pct: float) -> int:
    """직전 등급에서 전일 대비 % 로 다음 등급을 정한다 (히스테리시스).

    아래로: 음수 경계는 그 값 이하면 들어가고, 양수 경계(강세)는 경계 × RELEASE 아래면 풀린다.
    위로: 음수 경계(급락·약세)는 경계 × RELEASE 를 넘으면 풀리고, 양수 경계는 그 값 이상이면 들어간다.
    한 번에 여러 단계를 움직일 수 있고, 내려간 판단을 올라가는 판단이 되돌리지 않는다(두 조건이 겹치지 않음).

    Args:
        level: 직전 GRADES 순번 (처음이면 NEUTRAL).
        day_pct: 전일 종가 대비 %.

    Returns:
        새 GRADES 순번.
    """
    while level > 0:
        b = BOUNDS[level - 1]
        if not (day_pct <= b if b < 0 else day_pct < b * RELEASE):
            break
        level -= 1
    while level < len(BOUNDS):
        b = BOUNDS[level]
        if not (day_pct > b * RELEASE if b < 0 else day_pct >= b):
            break
        level += 1
    return level


def _positive(x: object) -> bool:
    """0 보다 큰 유한한 실수인지 (bool·문자열·None·NaN·inf 는 아님)."""
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) and x > 0


def classify(price: object, prev_close: object, prev: Optional[MarketStance]) -> Optional[MarketStance]:
    """기준 종목 현재가·전일 종가로 시장 스탠스를 정한다.

    Args:
        price: 기준 종목 현재가.
        prev_close: 기준 종목 전일 종가.
        prev: 같은 날 직전 값 (None 이면 보합에서 출발).

    Returns:
        새 값. 가격·전일 종가가 없거나 0 이하·유한한 수가 아니면 None (= 중립, 직전 값을 붙들지 않는다).
    """
    if not (_positive(price) and _positive(prev_close)):
        return None
    day_pct = round((float(price) / float(prev_close) - 1) * 100, DAY_PCT_DIGITS)  # type: ignore[arg-type]
    return MarketStance(next_level(NEUTRAL if prev is None else prev.level, day_pct), day_pct)


def applies_to(name: str) -> bool:
    """이 종목에 시장 스탠스를 적용하는지 - 인버스(종목명에 '인버스')는 하락장에서 오르므로 적용하지 않는다(중립).

    Args:
        name: 종목명.

    Returns:
        적용하면 True.
    """
    return "인버스" not in name
