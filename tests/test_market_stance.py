"""시장 스탠스 순수 로직 - 등급 상수·경계·히스테리시스·`classify`·`MarketStance`·`applies_to` (설계 2026-10-29 §2)."""

from __future__ import annotations

import itertools
import math

import pytest

from strategy_builder.strategies import market_stance as ms
from strategy_builder.strategies.market_stance import MarketStance, applies_to, classify, next_level

CRASH, WEAK, FLAT, STRONG = 0, 1, 2, 3


def test_constants_pinned():
    """등급·경계·해제 비율·배율은 잠정값이지만 테스트로 고정한다 (바꾸면 재생 평가를 다시 하고 MEMORY §3-5 를 고친다)."""
    assert ms.GRADES == ("급락", "약세", "보합", "강세")
    assert ms.BOUNDS == (-2.5, -1.0, 2.0)
    assert ms.RELEASE == 0.5
    assert ms.MULTS == (0.0, 0.75, 1.0, 1.0)  # 강세 1.2 는 재생 평가로 뺐다 (research-log §2-18)
    assert ms.NEUTRAL == FLAT and ms.GRADES[ms.NEUTRAL] == "보합" and ms.MULTS[ms.NEUTRAL] == 1.0


@pytest.mark.parametrize("d, want", [
    (-7.0, CRASH), (-2.5, CRASH), (-2.49, WEAK), (-1.0, WEAK), (-0.99, FLAT), (0.0, FLAT),
    (1.99, FLAT), (2.0, STRONG), (7.5, STRONG),
])
def test_first_level_from_neutral(d, want):
    """처음(직전 등급 없음)은 보합에서 출발해 들어가는 경계(≤ −2.5 급락, ≤ −1.0 약세, ≥ +2.0 강세)로 정한다 - 경계값 포함."""
    assert next_level(ms.NEUTRAL, d) == want


@pytest.mark.parametrize("level, d, want", [
    (WEAK, -0.5, WEAK), (WEAK, -0.49, FLAT),            # 약세는 −0.5% 를 넘어야(>) 풀린다
    (STRONG, 1.0, STRONG), (STRONG, 0.99, FLAT),        # 강세는 +1.0% 아래로(<) 내려와야 풀린다
    (CRASH, -1.25, CRASH), (CRASH, -1.24, WEAK),        # 급락은 −1.25% 를 넘으면 약세로
    (CRASH, -0.4, FLAT), (CRASH, 2.5, STRONG),          # 한 번에 여러 단계
    (STRONG, -3.0, CRASH), (STRONG, -1.5, WEAK),        # 반대편으로 바로
    (WEAK, -2.5, CRASH), (FLAT, -0.9, FLAT), (FLAT, 1.5, FLAT),
])
def test_hysteresis_transitions(level, d, want):
    """한 단계 풀리려면 경계 × 0.5 까지 돌아와야 한다 (REGIME_RELEASE 와 같은 규칙) - 경계 위·아래에서 흔들려도 등급이 튀지 않게."""
    assert next_level(level, d) == want


def test_next_level_is_stable():
    """같은 값으로 다시 판단해도 등급이 바뀌지 않는다 (내려가는 판단과 올라가는 판단이 서로 되돌리지 않음)."""
    grid = [x / 100 for x in range(-600, 601, 5)] + [-2.5, -1.25, -1.0, -0.5, 1.0, 2.0]
    for level, d in itertools.product(range(len(ms.GRADES)), grid):
        once = next_level(level, d)
        assert next_level(once, d) == once, (level, d)


def test_classify_first_and_following():
    """전일 종가 대비 %(소수 6자리)로 등급을 정하고, 다음 판단은 직전 등급에서 이어 간다."""
    s = classify(97_400, 100_000, None)
    assert s == MarketStance(CRASH, -2.6) and s.grade == "급락" and s.mult == 0.0 and s.blocks
    s = classify(98_700, 100_000, s)  # −1.3%: 급락 해제선(−1.25%) 아래 → 그대로 급락
    assert s.level == CRASH
    s = classify(98_800, 100_000, s)  # −1.2% → 약세
    assert (s.grade, s.mult, s.blocks) == ("약세", 0.75, False)
    s = classify(103_000, 100_000, s)
    assert (s.grade, s.mult, s.day_pct) == ("강세", 1.0, 3.0)


def test_classify_rounds_float_tail_at_release_boundary():
    """1,040 → 1,027 은 정확히 −1.25% 인데 그대로 계산하면 −1.2499999999999956 이라 급락이 풀린다 - 소수 6자리로 막는다."""
    assert (1027 / 1040 - 1) * 100 > -1.25  # 이 계산이 꼬리를 가진다는 전제
    crash = MarketStance(CRASH, -2.6)
    s = classify(1027, 1040, crash)
    assert s.day_pct == -1.25 and s.level == CRASH


@pytest.mark.parametrize("price, prev_close", [
    (0, 100_000), (-1, 100_000), (100_000, 0), (100_000, -5), (100_000, None), (None, 100_000),
    (math.nan, 100_000), (100_000, math.inf), (math.inf, 100_000), ("100000", 100_000), (True, 1),
])
def test_classify_invalid_inputs_are_none(price, prev_close):
    """가격·전일 종가가 없거나 0 이하·유한한 수가 아니면 None (= 중립) - 직전 등급이 있어도 붙들지 않는다."""
    assert classify(price, prev_close, MarketStance(CRASH, -3.0)) is None


def test_describe_and_effect():
    """화면·이벤트 문구: 등급과 전일 대비 %, 효과(배율 또는 매수 중지)."""
    assert MarketStance(WEAK, -1.02).describe() == "약세 (전일 대비 -1.02%)"
    assert MarketStance(STRONG, 7.5).describe() == "강세 (전일 대비 +7.50%)"
    assert MarketStance(WEAK, -1.02).effect() == "1회 매수 ×0.75"
    assert MarketStance(FLAT, 0.1).effect() == "1회 매수 ×1"
    assert MarketStance(CRASH, -3.1).effect() == "신규·추가 매수 중지"


@pytest.mark.parametrize("name, want", [
    ("KODEX 200", True), ("KODEX 코스닥150", True), ("", True),
    ("KODEX 인버스", False), ("KODEX 코스닥150선물인버스", False),
])
def test_applies_to_skips_inverse(name, want):
    """인버스(종목명에 '인버스')는 시장 스탠스를 적용하지 않는다 - 하락장에서 오르는 종목이라 같은 배율이 반대 방향이 된다."""
    assert applies_to(name) is want
