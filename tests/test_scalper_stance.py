"""엔진의 시장 스탠스 - 전일 종가 보관·자기 값 계산·주입된 기준 종목 값으로 신규 진입 금액 배율·급락 관문
(설계 2026-10-29 §3). 실시간·섀도·재생이 같은 엔진 규칙을 쓴다."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime

from strategy_builder.strategies import ScalpEngine, ScalpParams
from strategy_builder.strategies import market_stance as ms
from strategy_builder.strategies.market_stance import MarketStance
from tests.test_scalper import FLAT, T0, P, feed

DAY = "20260929"  # T0(10:00) 의 날짜
OPEN = datetime(2026, 9, 29, 9, 0, 0).timestamp()
CRASH, WEAK, FLAT_, STRONG = (MarketStance(0, -3.0), MarketStance(1, -1.5), MarketStance(2, 0.1),
                              MarketStance(3, 3.0))
ON = replace(P, stance=True)


def _buys(eng: ScalpEngine, prices=None, start: float = T0) -> list:
    """돌파 매수까지 넣고 (시각, 결정) 중 BUY 만."""
    return [(ts, d) for ts, d in feed(eng, prices or FLAT + [100_100], start=start) if d.action == "BUY"]


def test_engine_default_off_and_nothing_injected():
    """엔진 기본은 꺼짐(설정이 켠다) - 기존 재생·테스트 결과가 그대로다. 처음에는 계산한 값·주입된 값 모두 없다."""
    assert ScalpParams().stance is False
    eng = ScalpEngine(P)
    assert eng.stance is None and eng.market_stance is None


def test_prev_close_given_before_warm_up_survives_seed_and_first_tick():
    """워밍업 순서(set_prev_close → seed → 첫 틱)에서 전일 종가가 날짜 초기화로 지워지지 않고 매 틱 등급을 계산한다."""
    eng = ScalpEngine(P)
    eng.set_prev_close(100_000, DAY)
    assert eng._prev_close == 100_000
    eng.seed([(T0 - 600 + 60 * i, 99_000) for i in range(10)], DAY)
    assert eng.stance == MarketStance(1, -1.0)  # seed 분봉으로도 미리 계산
    eng.on_tick(T0, 97_400)
    assert eng.stance == MarketStance(0, -2.6) and eng.stance.grade == "급락"
    eng.on_tick(T0 + 1, 98_700)  # −1.3%: 급락 해제선(−1.25%) 아래 → 이어서 급락
    assert eng.stance.level == 0


def test_prev_close_for_another_day_not_used_and_cleared_next_day():
    """다른 날짜의 전일 종가는 쓰지 않고, 날짜가 바뀌면 값·등급이 지워진다 (그날 것을 받으면 다시 계산)."""
    eng = ScalpEngine(P)
    eng.set_prev_close(100_000, "20260928")
    eng.on_tick(T0, 97_000)
    assert eng._prev_close is None and eng.stance is None
    eng.set_prev_close(100_000, "20260930")  # 지금 보는 날이 아니면 바로 쓰지 않는다
    assert eng._prev_close is None
    eng.set_prev_close(100_000, DAY)  # 같은 날이면 틱을 받은 뒤에도 바로 반영
    eng.on_tick(T0 + 1, 97_000)
    assert eng.stance.grade == "급락"
    eng.on_tick(T0 + 86_400, 97_000)  # 다음 날 첫 틱: 전일 종가·등급 초기화 (그날 값은 따로 받아야 함)
    assert eng._prev_close is None and eng.stance is None


def test_prev_close_invalid_ignored():
    """0·음수·None 은 무시한다 (등급 없음 = 중립)."""
    eng = ScalpEngine(P)
    for bad in (0, -1, None):
        eng.set_prev_close(bad, DAY)  # type: ignore[arg-type]
    eng.on_tick(T0, 97_000)
    assert eng._given_prev_close is None and eng.stance is None


def test_stance_not_computed_before_open():
    """09:00 전 틱(장 시작 전·전일 값이 섞일 수 있음)으로는 등급을 정하지 않는다."""
    eng = ScalpEngine(P)
    eng.set_prev_close(100_000, DAY)
    eng.on_tick(OPEN - 30, 90_000)
    assert eng.stance is None
    eng.on_tick(OPEN, 100_100)
    assert eng.stance == MarketStance(2, 0.1)


def test_flag_off_injected_stance_has_no_effect():
    """꺼져 있으면 주입된 급락·강세도 무시한다 - 금액 그대로 9주, 막힘 없음. 자기 값 계산은 꺼져 있어도 한다."""
    eng = ScalpEngine(P)
    eng.set_prev_close(100_000, DAY)
    eng.market_stance = CRASH
    buys = _buys(eng)
    assert [d.qty for _, d in buys] == [9] and eng.stance is not None
    eng2 = ScalpEngine(P)
    eng2.market_stance = STRONG
    assert [d.qty for _, d in _buys(eng2)] == [9]


def test_flag_on_scales_new_entry_amount(monkeypatch):
    """켜면 1회 매수 금액 × 등급 배율: 약세 0.75 → 7주, 보합·강세(재생 평가로 1.0) → 9주 (100만원 @100,100원).
    배율은 그때의 상수를 읽는다 - 키우는 배율이면 그만큼 늘어난다(11주)."""
    for stance, want in ((STRONG, 9), (WEAK, 7), (FLAT_, 9), (None, 9)):
        eng = ScalpEngine(ON)
        eng.market_stance = stance
        assert [d.qty for _, d in _buys(eng)] == [want], stance
    monkeypatch.setattr(ms, "MULTS", (0.0, 0.75, 1.0, 1.2))
    eng = ScalpEngine(ON)
    eng.market_stance = STRONG
    assert [d.qty for _, d in _buys(eng)] == [11]


def test_upsized_entry_stays_within_position_limit(monkeypatch):
    """키우는 배율(지금은 없음 - 1.2 로 바꿔 시험)로 늘린 신규 진입 수량은 종목 보유 금액 상한 안으로 자른다 - 원래 수량
    아래로는 줄이지 않는다(상한 100만원 @100,100원 → 11주가 아니라 9주). 상한이 넉넉하면(기본 = 1회 금액 × 2) 늘린 그대로."""
    monkeypatch.setattr(ms, "MULTS", (0.0, 0.75, 1.0, 1.2))
    eng = ScalpEngine(replace(ON, max_position_amount=1_000_000))
    eng.market_stance = STRONG
    assert [d.qty for _, d in _buys(eng)] == [9]
    eng = ScalpEngine(replace(ON, max_position_amount=500_000))  # 상한이 1회 금액보다 작아도 원래 수량(9주)은 그대로
    eng.market_stance = STRONG
    assert [d.qty for _, d in _buys(eng)] == [9]
    eng = ScalpEngine(ON)
    eng.market_stance = STRONG
    assert [d.qty for _, d in _buys(eng)] == [11]


def test_self_stance_uses_grade_of_this_tick():
    """시장 기준 종목 자신(`self_stance`)은 주입 대신 이 틱에 계산한 자기 등급으로 진입을 정한다 - 등급이 바뀐 그 틱에
    한 틱 앞의 값(여기서는 없음 = 중립)으로 사지 않게 (2026-10-30 리뷰). 주입 값만 보는 엔진은 그 틱에 산다."""
    def ref_engine(self_stance: bool) -> ScalpEngine:
        """전일 종가 없이 데운 뒤, 돌파 틱 직전에 전일 종가를 받은 엔진 (돌파 틱에서 처음 등급 계산: 전일 대비 -2.82%)."""
        eng = ScalpEngine(ON)
        eng.self_stance = self_stance
        assert feed(eng, FLAT) == [] and eng.stance is None
        eng.set_prev_close(103_000, DAY)
        return eng

    eng = ref_engine(True)
    assert _buys(eng, [100_100], start=T0 + 25) == []
    assert eng.stance.grade == "급락" and eng.market_stance == eng.stance
    assert eng.last_block == "시장 스탠스 급락 (전일 대비 -2.82%)"
    stale = ref_engine(False)
    assert [d.qty for _, d in _buys(stale, [100_100], start=T0 + 25)] == [9] and stale.market_stance is None


def test_self_stance_follows_own_grade_and_clears_next_day():
    """자기 등급을 따라가므로 날짜가 바뀌어 등급이 지워지면 적용 값도 없다 (전날 급락이 다음 날 아침을 막지 않게)."""
    eng = ScalpEngine(ON)
    eng.self_stance = True
    eng.set_prev_close(100_000, DAY)
    eng.on_tick(T0, 97_000)
    assert eng.market_stance == MarketStance(0, -3.0)
    eng.on_tick(T0 + 86_400, 97_000)
    assert eng.stance is None and eng.market_stance is None


def test_shrink_never_below_one_share():
    """줄여도 최소 1주 - 1주 신호를 0주로 만들어 '약세'가 매수 중지가 되지 않게 (막는 것은 급락뿐)."""
    eng = ScalpEngine(replace(ON, order_amount=100_000))
    eng.market_stance = WEAK  # 75,000원 < 1주 100,100원
    assert [d.qty for _, d in _buys(eng)] == [1]


def test_crash_blocks_new_entry_with_reason():
    """켬 + 주입된 급락이면 신규 진입을 막고 이유를 남긴다. 급락이 풀리면 다시 산다."""
    eng = ScalpEngine(ON)
    eng.market_stance = CRASH
    assert _buys(eng) == []
    assert eng.last_block == "시장 스탠스 급락 (전일 대비 -3.00%)"
    eng.market_stance = WEAK
    assert [d.qty for _, d in _buys(eng, [100_200], start=T0 + 26)] == [7]


def _add_ready(stance: MarketStance) -> ScalpEngine:
    """약세(0.75배)로 7주 산 뒤 추가매수 1번까지 허용한 엔진 (추가 조건: +0.15% 이상·새 고가 돌파·쿨다운 10초)."""
    eng = ScalpEngine(replace(ON, max_adds=1, take_profit_pct=5, trailing_pct=0))
    eng.market_stance = WEAK
    assert [d.qty for _, d in _buys(eng)] == [7]
    eng.market_stance = stance
    return eng


def test_add_qty_ignores_multiplier():
    """추가매수 수량은 직전 수량 × add_ratio(7 × 0.5 = 3주) - 배율을 다시 곱하지 않는다(0.75 를 또 곱하면 2주)."""
    eng = _add_ready(WEAK)
    out = feed(eng, [100_100] * 10 + [100_260], start=T0 + 26)
    assert [(d.action, d.qty) for _, d in out] == [("BUY", 3)] and "추가매수" in out[0][1].reason
    assert eng.position.qty == 10


def test_crash_blocks_add_but_not_exits():
    """급락이면 추가매수도 막지만 청산은 그대로 한다 (진입 때 고정한 손절 −0.2%)."""
    eng = _add_ready(CRASH)
    assert feed(eng, [100_100] * 10 + [100_260], start=T0 + 26) == []  # 추가매수 막힘
    out = feed(eng, [99_850], start=T0 + 37)
    assert [(d.action, d.qty) for _, d in out] == [("SELL", 7)] and out[0][1].reason.startswith("손절")


def test_prev_close_property():
    """main 이 재시도 판단에 쓰는 전일 종가 (없으면 None)."""
    eng = ScalpEngine(P)
    assert eng.prev_close is None
    eng.set_prev_close(100_000, DAY)
    assert eng.prev_close == 100_000
