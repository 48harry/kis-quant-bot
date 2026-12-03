"""뉴스 스탠스 변환표·비중 조정 (strategies/news.py 3부) 테스트 - 순수 로직, 파일·네트워크 없음."""

import itertools
import math
from typing import Dict, Tuple

import pytest

from strategy_builder.strategies import news as news_mod
from strategy_builder.strategies.allocation import DEFAULT_ASSETS
from strategy_builder.strategies.news import (
    FACTORS, SAT_TABLE, SATELLITE_NAMES, SATELLITES, TILT_TABLE, NewsLimits, adjust_weights, check_adjusted,
    describe_tilt, stance_weights,
)

# 현금 35% (위험자산 4종목 합 0.65)
BASE = {"069500": 0.25, "143850": 0.20, "133690": 0.20, "132030": 0.0}
# 현금 0% - 늘리려면 다른 쪽을 줄여야 하는 계좌
FULL = {"069500": 0.25, "143850": 0.25, "133690": 0.25, "132030": 0.25}
NAMES = {"069500": "KODEX 200", "143850": "S&P500(H)", "133690": "나스닥100", "132030": "골드"}

DEFENSE, OIL, BOND, USD = (SATELLITES[k] for k in ("defense", "oil", "bond", "usd"))


# ---- 표 고정 ------------------------------------------------------------------------------------


def test_tables_pinned():
    """변환표(설계 §4)는 숫자 하나도 몰래 바뀌지 않는다."""
    assert TILT_TABLE["geopolitics"] == {"069500": -2, "143850": -1, "133690": -1, "132030": 2.5}
    assert TILT_TABLE["oil"] == {"069500": -1}
    assert TILT_TABLE["us_market"] == {"069500": 1, "143850": 2, "133690": 2}
    assert TILT_TABLE["rates"] == {"143850": -1, "133690": -2, "132030": -1}
    assert TILT_TABLE["krw"] == {"069500": -2}
    assert TILT_TABLE["korea"] == {"069500": 2.5} and set(TILT_TABLE) == set(FACTORS)
    assert SAT_TABLE == {
        "geopolitics": ("defense", 2.0, 1), "oil": ("oil", 2.5, 1), "rates": ("bond", 2.5, -1), "krw": ("usd", 2.0, 1),
    }
    assert SAT_TABLE["rates"] == ("bond", 2.5, -1)


def test_tilt_table_codes_are_the_default_alloc_assets():
    """표의 기존 종목 열은 자산배분 기본 자산 목록과 같은 코드다 (설계 §4)."""
    codes = {code for row in TILT_TABLE.values() for code in row}
    assert codes == set(DEFAULT_ASSETS)


def test_satellites_exclude_leverage_inverse():
    """위성은 요인마다 1개, 레버리지·인버스·합성이 아니다 (이름은 종목 마스터에서 확인한 것)."""
    assert set(SATELLITES) == {"defense", "oil", "bond", "usd"}
    assert set(SATELLITE_NAMES) == set(SATELLITES.values())
    assert not any(w in n for n in SATELLITE_NAMES.values() for w in ("인버스", "레버리지", "2X", "합성"))
    assert all(len(c) == 6 and c.isdigit() for c in SATELLITES.values())
    assert {s for s, _, _ in SAT_TABLE.values()} <= set(SATELLITES)


def test_satellites_are_disjoint_from_core_assets():
    """위성 코드가 기존 위험자산과 겹치면 한 종목이 두 번 세어진다."""
    assert not set(SATELLITES.values()) & set(DEFAULT_ASSETS)


# ---- adjust_weights -----------------------------------------------------------------------------


def test_spec_example_geopolitics_oil():  # G 지정학 1.95, 유가 1.95
    """설계 §5-3: 지정학 1.95 + 유가 1.95 → KODEX 200 -5.85%p, 골드 +4.875%p, 방산 3.9%, 원유 4.875%."""
    core, sats = adjust_weights(BASE, {"geopolitics": 1.95, "oil": 1.95}, NewsLimits())
    assert core["069500"] == pytest.approx(0.25 - 0.0585)  # (-2 -1) × 1.95 %p
    assert core["143850"] == pytest.approx(0.20 - 0.0195)
    assert core["133690"] == pytest.approx(0.20 - 0.0195)
    assert core["132030"] == pytest.approx(0.04875)
    assert sats[DEFENSE] == pytest.approx(0.039) and sats[OIL] == pytest.approx(0.04875)
    assert sats[BOND] == 0.0 and sats[USD] == 0.0
    assert set(core) == set(BASE) and set(sats) == set(SATELLITES.values())


def test_no_stance_changes_nothing():
    """요인이 모두 0 이거나 비어 있으면 기본 비중 그대로, 위성 0."""
    for g in ({}, {f: 0.0 for f in FACTORS}):
        core, sats = adjust_weights(BASE, g, NewsLimits())
        assert core == BASE
        assert sats == {code: 0.0 for code in SATELLITES.values()}


def test_results_are_rounded_to_six_decimals():
    """결과는 소수 6자리 - 0.1 + 0.2 같은 부동소수점 꼬리가 남지 않는다."""
    core, sats = adjust_weights({"069500": 0.1, "143850": 0.2}, {"us_market": 1 / 3}, NewsLimits())
    for w in (*core.values(), *sats.values()):
        assert w == round(w, 6)
    assert core["069500"] == pytest.approx(0.1 + 1 / 300, abs=1e-6)


def test_tilt_clipped_and_non_negative():  # G 지정학 2.5 → 069500 -5%p, 132030 +6.25%p
    """기울기는 ±T%p 로 자르고, 비중이 0 아래로 내려가게 하지 않는다."""
    g = {"geopolitics": 2.5}
    core, _ = adjust_weights(BASE, g, NewsLimits())
    assert core["069500"] == pytest.approx(0.25 - 0.05)
    assert core["132030"] == pytest.approx(0.0625)
    core, _ = adjust_weights(BASE, g, NewsLimits(tilt_max_pct=3.0))  # 모든 기울기가 ±3%p 안
    assert core["069500"] == pytest.approx(0.25 - 0.03)
    assert core["143850"] == pytest.approx(0.20 - 0.025)  # -2.5%p 는 한도 안이라 그대로
    assert core["132030"] == pytest.approx(0.03)
    assert all(abs(core[c] - BASE[c]) <= 0.03 + 1e-9 for c in BASE)
    core, _ = adjust_weights({**BASE, "069500": 0.01}, g, NewsLimits())  # -5%p 를 원하지만 1% 밖에 없음
    assert core["069500"] == 0.0
    core, _ = adjust_weights(BASE, {"rates": 2.0}, NewsLimits())  # 골드는 0% 인데 금리 상승은 골드를 줄이려 함
    assert core["132030"] == 0.0
    assert core["143850"] == pytest.approx(0.20 - 0.02)
    assert core["133690"] == pytest.approx(0.20 - 0.04)


def test_zero_tilt_limit_freezes_core_but_not_satellites():
    """T=0 이면 기존 종목은 안 움직이고 위성은 E·M 한도만 따른다."""
    core, sats = adjust_weights(BASE, {"geopolitics": 2.0, "oil": 1.0}, NewsLimits(tilt_max_pct=0.0))
    assert core == BASE
    assert sats[DEFENSE] == pytest.approx(0.04) and sats[OIL] == pytest.approx(0.025)


def test_satellite_caps_each_and_total():  # 모든 위성 요인 2.5 → 종목당 5%, 합 10% 로 비례 축소
    """위성은 종목당 E 로 자르고, 합이 M 을 넘으면 비율을 지켜 합 = M 이 되게 줄인다."""
    _, sats = adjust_weights(BASE, {"oil": 2.5}, NewsLimits())  # 2.5 × 2.5 = 6.25 → 5
    assert sats[OIL] == pytest.approx(0.05) and sats[DEFENSE] == 0.0

    # 방산 2.0, 원유 6.25→5, 채권 6.25→5, 달러 0 → 합 12 > 10 → 모두 10/12 배
    g = {"geopolitics": 1.0, "oil": 2.5, "rates": -2.5}
    _, sats = adjust_weights(BASE, g, NewsLimits())
    assert sum(sats.values()) == pytest.approx(0.10, abs=1e-5)
    assert sats[DEFENSE] == pytest.approx(0.02 * 10 / 12, abs=1e-6)
    assert sats[OIL] == pytest.approx(0.05 * 10 / 12, abs=1e-6)
    assert sats[BOND] == pytest.approx(0.05 * 10 / 12, abs=1e-6)
    assert sats[USD] == 0.0

    _, sats = adjust_weights(BASE, {f: 2.5 for f in FACTORS}, NewsLimits())  # 금리 상승이라 채권 0, 나머지 셋이 5% → 합 15 → 10
    assert sats[BOND] == 0.0 and sum(sats.values()) == pytest.approx(0.10, abs=1e-5)
    assert sats[DEFENSE] == sats[OIL] == sats[USD] == pytest.approx(0.10 / 3, abs=1e-6)


def test_satellite_total_zero_limit_blocks_all_satellites():
    """M=0 이면 위성 비중은 전부 0."""
    _, sats = adjust_weights(BASE, {"geopolitics": 2.5, "krw": 2.5}, NewsLimits(sat_max_pct=0.0))
    assert set(sats.values()) == {0.0}


def test_funding_scales_only_increases():  # base 합 1.0(현금 0) → 늘리는 쪽 k=줄인 몫/필요 몫
    """현금이 없으면 줄인 몫만큼만 늘린다 - 늘리는 쪽(양의 기울기·위성)만 같은 비율 k 로 줄고, 나머지는 그대로."""
    base = {"069500": 0.3, "143850": 0.3, "133690": 0.2, "132030": 0.1, "999999": 0.1}  # 합 1.0
    core, sats = adjust_weights(base, {"geopolitics": 1.0}, NewsLimits())
    # 줄이는 몫 = 2 + 1 + 1 = 4%p, 필요한 몫 = 골드 2.5 + 방산 2.0 = 4.5%p → k = 4/4.5
    k = 4 / 4.5
    assert core["069500"] == pytest.approx(0.28) and core["143850"] == pytest.approx(0.29)
    assert core["133690"] == pytest.approx(0.19)  # 줄이는 쪽은 k 를 곱하지 않는다
    assert core["132030"] == pytest.approx(0.1 + 0.025 * k, abs=1e-6)
    assert sats[DEFENSE] == pytest.approx(0.02 * k, abs=1e-6)
    assert core["999999"] == 0.1  # 스탠스와 무관한 종목은 그대로
    assert sum(core.values()) + sum(sats.values()) == pytest.approx(1.0, abs=1e-5)


def test_funding_with_no_cash_and_nothing_to_sell_buys_nothing():
    """합이 1.0 인데 줄일 종목이 없으면(한국 호재만) 살 돈이 없어 아무것도 안 한다."""
    core, sats = adjust_weights(FULL, {"korea": 2.5}, NewsLimits())
    assert core == FULL and set(sats.values()) == {0.0}


def test_funding_uses_cash_before_selling():
    """현금이 충분하면 k=1 - 현금으로 사고 줄이는 쪽도 그대로 줄인다."""
    core, sats = adjust_weights(BASE, {"geopolitics": 1.0}, NewsLimits())
    assert core["132030"] == pytest.approx(0.025) and sats[DEFENSE] == pytest.approx(0.02)
    assert core["069500"] == pytest.approx(0.23)


def test_over_invested_base_gets_no_free_money():
    """기본 비중 합이 1 을 넘는 이상한 입력도 '쓸 수 있는 몫'이 음수가 되지 않는다 (늘리는 몫은 줄인 몫만큼만)."""
    base = {"069500": 0.5, "143850": 0.4, "133690": 0.3, "132030": 0.0}  # 합 1.2
    core, sats = adjust_weights(base, {"geopolitics": 1.0}, NewsLimits())
    k = 4 / 4.5  # 줄이는 몫 4%p ÷ 필요 4.5%p (초과분 20% 는 현금 취급하지 않는다)
    assert core["069500"] == pytest.approx(0.48)
    assert core["132030"] == pytest.approx(0.025 * k, abs=1e-6) and sats[DEFENSE] == pytest.approx(0.02 * k, abs=1e-6)
    assert all(w >= 0 for w in (*core.values(), *sats.values()))


def test_rates_down_buys_bonds_up_does_not():
    """금리 하락(-)이면 채권 위성을 사고, 금리 상승(+)이면 채권 위성은 0 이다 (상승은 주식·골드 비중을 줄일 뿐)."""
    _, down = adjust_weights(BASE, {"rates": -1.0}, NewsLimits())
    assert down[BOND] == pytest.approx(0.025)
    core, up = adjust_weights(BASE, {"rates": 1.0}, NewsLimits())
    assert up[BOND] == 0.0
    assert core["133690"] < BASE["133690"]


def test_krw_weak_buys_dollar_and_strong_does_not():
    """원화 약세(+)면 달러 위성, 강세(-)면 0."""
    _, weak = adjust_weights(BASE, {"krw": 1.5}, NewsLimits())
    _, strong = adjust_weights(BASE, {"krw": -1.5}, NewsLimits())
    assert weak[USD] == pytest.approx(0.03) and strong[USD] == 0.0


def test_negative_geopolitics_and_oil_do_not_buy_satellites():
    """긴장 완화·유가 하락은 방산·원유 위성을 사지 않는다 (위성 비중은 0 이상)."""
    _, sats = adjust_weights(BASE, {"geopolitics": -2.0, "oil": -2.0}, NewsLimits())
    assert sats[DEFENSE] == 0.0 and sats[OIL] == 0.0


def test_unknown_asset_gets_zero_tilt():
    """변환표에 없는 종목(사용자가 바꾼 자산 목록)은 기울기 0 - 결과에는 그대로 들어 있다."""
    base = {"069500": 0.25, "999999": 0.2}
    core, _ = adjust_weights(base, {f: 2.0 for f in FACTORS}, NewsLimits())
    assert core["999999"] == 0.2 and set(core) == set(base)
    assert core["069500"] != 0.25


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf])
def test_non_finite_factor_values_are_ignored(bad):
    """NaN·±inf 요인 값은 0 으로 본다 - 조정 결과가 NaN 이 되거나 한도를 건너뛰지 않는다."""
    zero = {code: 0.0 for code in SATELLITES.values()}
    for factor in FACTORS:
        core, sats = adjust_weights(BASE, {factor: bad}, NewsLimits())
        assert core == BASE and sats == zero
    # 나쁜 값 하나가 다른 멀쩡한 요인의 반영을 막지 않는다
    expected = adjust_weights(BASE, {"geopolitics": 1.95, "oil": 1.95}, NewsLimits())
    assert adjust_weights(BASE, {"geopolitics": 1.95, "oil": 1.95, "us_market": bad, "rates": bad}, NewsLimits()) == expected
    check_adjusted(*adjust_weights(BASE, {f: bad for f in FACTORS}, NewsLimits()), len(BASE), NewsLimits())


def test_zero_tilt_returns_base_value_unchanged():
    """기울기가 0 인 종목은 기본 비중을 반올림 없이 그대로 돌려준다 - 호출부가 `==` 로 바뀐 종목을 가릴 수 있게."""
    base = {"069500": 1 / 7, "143850": 1 / 7, "133690": 1 / 7, "132030": 1 / 7}  # 6자리로 반올림하면 달라지는 값
    assert adjust_weights(base, {}, NewsLimits())[0] == base
    assert adjust_weights(base, {f: 0.0 for f in FACTORS}, NewsLimits())[0] == base
    # 스탠스가 있어도 그 종목에 기울기가 없으면(표에 없는 종목·요인 열이 빈 종목) 그대로
    with_unknown = {**base, "999999": 1 / 9}
    core, _ = adjust_weights(with_unknown, {"korea": 2.5}, NewsLimits())  # 한국 호재는 KODEX 200 만 움직인다
    assert core["143850"] == 1 / 7 and core["133690"] == 1 / 7 and core["132030"] == 1 / 7 and core["999999"] == 1 / 9
    assert core["069500"] != 1 / 7
    # 비중 0 아래로 못 내려가 기울기가 0 으로 잘린 종목, 살 돈이 없어 늘리기가 0 으로 줄어든 종목도 그대로
    zero_floor, _ = adjust_weights({**base, "132030": 0.0}, {"rates": 1.0}, NewsLimits())
    assert zero_floor["132030"] == 0.0
    full = {"069500": 1 / 3, "143850": 1 / 3, "133690": 1 / 3}  # 합 ≈ 1 - 팔 것 없이 늘리려는 한국 호재
    assert adjust_weights(full, {"korea": 2.5}, NewsLimits())[0] == full


def test_satellite_already_in_base_is_excluded():
    """계획(base)에 이미 있는 위성 종목은 위성 목록에서 빠진다 - 이중으로 세지지 않고 돈 마련(k)에도 안 든다."""
    base = {**BASE, "261220": 0.03}  # 원유 위성 코드가 기존 자산 목록에 들어 있음
    core, sats = adjust_weights(base, {"oil": 2.5}, NewsLimits())
    assert "261220" not in sats
    assert core["261220"] == 0.03  # 변환표에 위성 코드는 없으니 기울기 0 - 그대로
    assert set(sats) == {DEFENSE, BOND, USD} and set(sats.values()) == {0.0}  # 원유 요인은 방산·채권·달러를 사지 않음
    assert core["069500"] == pytest.approx(0.25 - 0.025)  # 유가 요인의 기울기(KODEX 200 -1 × 2.5)는 그대로

    # 위성 합 한도·돈 마련은 남은 위성만 센다: 방산·달러는 5% 와 4%, 원유(base 에 있음)는 계산 밖
    core, sats = adjust_weights(base, {"geopolitics": 2.5, "oil": 2.5, "krw": 2.0}, NewsLimits())
    assert sats[DEFENSE] == pytest.approx(0.05) and sats[USD] == pytest.approx(0.04) and "261220" not in sats
    # 돈 마련이 빠듯해도 base 에 있는 위성은 k 에 끌려 줄지 않는다
    full = {"069500": 0.25, "143850": 0.25, "133690": 0.25, "132030": 0.0, "261220": 0.25}  # 현금 0
    core, sats = adjust_weights(full, {"geopolitics": 1.0}, NewsLimits())
    assert core["261220"] == 0.25
    check_adjusted(core, sats, len(full), NewsLimits())
    # 위성 4종목이 모두 base 에 있으면 위성 목록이 비고, 아무 일도 없다
    all_in = {**BASE, **{code: 0.02 for code in SATELLITES.values()}}
    core, sats = adjust_weights(all_in, {f: 2.5 for f in FACTORS}, NewsLimits())
    assert sats == {} and all(core[code] == 0.02 for code in SATELLITES.values())


def test_empty_base_buys_satellites_with_cash():
    """위험자산이 하나도 없는 계획(전부 현금)이면 위성만 산다."""
    core, sats = adjust_weights({}, {"geopolitics": 1.0}, NewsLimits())
    assert core == {} and sats[DEFENSE] == pytest.approx(0.02)


def test_extreme_inputs_always_pass_check():
    """요인 세기 조합을 격자로 훑어도 결과가 항상 `check_adjusted` 를 통과한다 (한도 경계·돈 마련 포함)."""
    values = (-2.5, 0.0, 1.3, 2.5)
    for base in (BASE, FULL, {"069500": 0.25, "143850": 0.25, "133690": 0.25, "132030": 0.0}):
        for combo in itertools.product(values, repeat=len(FACTORS)):
            g = dict(zip(FACTORS, combo, strict=True))
            for limits in (NewsLimits(), NewsLimits(tilt_max_pct=20.0, sat_each_pct=20.0, sat_max_pct=20.0),
                           NewsLimits(tilt_max_pct=0.0, sat_each_pct=0.0, sat_max_pct=0.0)):
                core, sats = adjust_weights(base, g, limits)
                check_adjusted(core, sats, len(base), limits)


# ---- check_adjusted -----------------------------------------------------------------------------


def _ok() -> Tuple[Dict[str, float], Dict[str, float]]:
    """검사를 통과하는 조정 결과 하나 (4종목 + 위성 2개)."""
    return dict(BASE), {DEFENSE: 0.03, OIL: 0.04, BOND: 0.0, USD: 0.0}


def test_check_adjusted_accepts_valid():
    """정상 결과, 그리고 한도에 딱 걸린 값은 통과한다."""
    core, sats = _ok()
    check_adjusted(core, sats, 4, NewsLimits())
    check_adjusted({"a": 0.35}, {DEFENSE: 0.05, OIL: 0.05}, 4, NewsLimits())  # 1/4 + 10%p, 위성 5%·합 10%


@pytest.mark.parametrize("mutate, message", [
    (lambda c, s: c.update({"069500": -0.01}), "음수"),
    (lambda c, s: s.update({DEFENSE: -0.01}), "음수"),
    (lambda c, s: c.update({"069500": math.nan}), "유한"),
    (lambda c, s: s.update({OIL: math.inf}), "유한"),
    (lambda c, s: c.update({"069500": 0.351}), "1/4"),  # 기존 종목 > 1/N + T
    (lambda c, s: s.update({DEFENSE: 0.051}), "위성"),  # 위성 > E
    (lambda c, s: s.update({DEFENSE: 0.05, OIL: 0.05, BOND: 0.01}), "위성 합계"),  # 위성 합 > M
    (lambda c, s: c.update({"069500": 0.30, "143850": 0.30, "133690": 0.30, "132030": 0.10}), "전체 비중 합계"),  # 합 > 1
])
def test_check_adjusted_rejects(mutate, message):  # 음수, 합>1, 기존 종목 > 1/N + T, 위성 > E, 위성 합 > M
    """검사를 어기는 결과는 ValueError - 호출부는 이 날을 기본 비중으로 재조정한다."""
    core, sats = _ok()
    mutate(core, sats)
    with pytest.raises(ValueError, match=message):
        check_adjusted(core, sats, 4, NewsLimits())


def test_check_adjusted_total_includes_satellites():
    """합 ≤ 1 은 기존 종목과 위성을 함께 센다."""
    core = {"a": 0.34, "b": 0.34, "c": 0.30}  # 0.98
    with pytest.raises(ValueError, match="전체 비중 합계"):
        check_adjusted(core, {DEFENSE: 0.03}, 3, NewsLimits())
    check_adjusted(core, {DEFENSE: 0.02}, 3, NewsLimits())


def test_check_adjusted_needs_positive_asset_count():
    """종목 수가 0 이하이면 1/N 을 계산할 수 없다."""
    with pytest.raises(ValueError, match="n_assets"):
        check_adjusted({}, {}, 0, NewsLimits())


# ---- stance_weights (조정 → 검사 → 실패면 기본 비중) -------------------------------------------------


def test_stance_weights_ok_is_adjust_weights():
    """검사를 통과하면 `adjust_weights` 결과 그대로, 오류는 빈 문자열."""
    g = {"geopolitics": 1.95, "oil": 1.95}
    core, sats, error = stance_weights(BASE, g, NewsLimits())
    assert error == "" and (core, sats) == adjust_weights(BASE, g, NewsLimits())


def test_stance_weights_check_failure_returns_base():
    """검사 실패(여기서는 기본 비중 합이 1 을 넘는 이상한 계획)면 기본 비중 복사본·위성 없음·사유."""
    base = {"069500": 0.6, "143850": 0.6}
    core, sats, error = stance_weights(base, {"geopolitics": 1.0}, NewsLimits())
    assert core == base and core is not base and sats == {}
    assert "전체 비중 합계" in error


def test_stance_weights_empty_base_is_an_error():
    """위험자산이 없으면 1/N 검사를 할 수 없어 기본(빈 비중)으로 - 예외를 올리지 않는다."""
    assert stance_weights({}, {"geopolitics": 1.0}, NewsLimits()) == ({}, {}, "n_assets 는 1 이상이어야 합니다: 0")


def test_stance_weights_any_exception_returns_base(monkeypatch):
    """조정·검사 중 어떤 예외든 기본 비중과 사유로 바꾼다 (사유가 비면 예외 이름)."""
    def boom(*a, **k):
        raise ZeroDivisionError()

    def bad_check(*a, **k):
        raise RuntimeError("검사 고장")

    with monkeypatch.context() as m:
        m.setattr(news_mod, "adjust_weights", boom)
        assert stance_weights(BASE, {"geopolitics": 1.0}, NewsLimits()) == (BASE, {}, "ZeroDivisionError")
    with monkeypatch.context() as m:
        m.setattr(news_mod, "check_adjusted", bad_check)
        assert stance_weights(BASE, {"geopolitics": 1.0}, NewsLimits()) == (BASE, {}, "검사 고장")


# ---- describe_tilt ------------------------------------------------------------------------------


def test_describe_tilt():  # 위 예시 → "골드 +4.9%p" 포함, 변화 없으면 "조정 없음"
    """바뀐 기존 종목(변화 큰 순)을 먼저, 그 다음 위성 비중(큰 순)을 한 줄로."""
    core, sats = adjust_weights(BASE, {"geopolitics": 1.95, "oil": 1.95}, NewsLimits())
    parts = describe_tilt(BASE, core, sats, NAMES).split(", ")
    assert "골드 +4.9%p" in parts
    assert parts[0].startswith("KODEX 200 -5.") and parts[1] == "골드 +4.9%p"  # |-5.85| > |+4.875|
    assert parts[2].startswith("S&P500(H) -") and parts[3].startswith("나스닥100 -")  # 같은 크기는 입력 순서
    assert parts[4:] == [f"{SATELLITE_NAMES[OIL]} 4.9%", f"{SATELLITE_NAMES[DEFENSE]} 3.9%"]  # 위성은 뒤, 큰 순


def test_describe_tilt_spec_example():
    """설계 §5-5 예시: 지정학만 1.95 → 골드 +4.9%p, KODEX 200 -3.9%p, 방산 3.9%."""
    core, sats = adjust_weights(BASE, {"geopolitics": 1.95}, NewsLimits())
    parts = describe_tilt(BASE, core, sats, NAMES).split(", ")
    assert parts[0] == "골드 +4.9%p" and parts[1] == "KODEX 200 -3.9%p"
    assert parts[-1] == f"{SATELLITE_NAMES[DEFENSE]} 3.9%"


def test_describe_tilt_orders_satellites_by_weight_and_skips_zero():
    """위성은 비중이 0 보다 큰 것만, 큰 순서로."""
    sats = {DEFENSE: 0.02, OIL: 0.05, BOND: 0.0, USD: 0.03}
    text = describe_tilt(BASE, BASE, sats, {})
    assert text == (f"{SATELLITE_NAMES[OIL]} 5.0%, {SATELLITE_NAMES[USD]} 3.0%, {SATELLITE_NAMES[DEFENSE]} 2.0%")


def test_describe_tilt_name_lookup_falls_back():
    """이름은 names → 위성 이름표 → 코드 순서로 찾는다."""
    base = {"069500": 0.25, "999999": 0.15}
    core = {"069500": 0.30, "999999": 0.08}
    assert describe_tilt(base, core, {OIL: 0.02}, {"069500": "KODEX 200"}) == (
        f"999999 -7.0%p, KODEX 200 +5.0%p, {SATELLITE_NAMES[OIL]} 2.0%")
    assert describe_tilt(base, core, {OIL: 0.02}, {OIL: "원유"}).endswith(", 원유 2.0%")


def test_describe_tilt_no_change():
    """변화가 없거나 0.05%p 미만이면 '조정 없음'."""
    zero = {code: 0.0 for code in SATELLITES.values()}
    assert describe_tilt(BASE, BASE, zero, NAMES) == "조정 없음"
    nearly = {**BASE, "069500": BASE["069500"] + 0.0004}  # +0.04%p
    assert describe_tilt(BASE, nearly, zero, NAMES) == "조정 없음"
    assert describe_tilt(BASE, {**BASE, "069500": 0.2510}, zero, NAMES) == "KODEX 200 +0.1%p"
    assert describe_tilt(BASE, BASE, {OIL: 0.0004}, NAMES) == "조정 없음"  # 0.04% 는 '0.0%' 로 보이니 뺀다
    assert describe_tilt({}, {}, {}, {}) == "조정 없음"


def test_describe_tilt_treats_missing_base_as_zero():
    """기본 비중에 없던 종목이 결과에 있으면 0 에서 늘어난 것으로 본다."""
    assert describe_tilt({}, {"132030": 0.05}, {}, NAMES) == "골드 +5.0%p"


# ---- rotation: 현금을 만들지 않는다 -------------------------------------------------------------

ROT = {"069500": 0.5, "143850": 0.5, "133690": 0.0, "132030": 0.0}


def test_stance_weights_fully_invested_returns_leftover():
    """fully_invested 면 줄인 몫이 기본 비중 비율대로 고른 종목에 돌아가 합이 1 이다."""
    lim = NewsLimits()
    g = {"us_market": -2.0}
    core, sats, err = stance_weights(ROT, g, lim)
    assert err == ""
    assert sum(core.values()) + sum(sats.values()) == pytest.approx(0.94)
    assert core["069500"] == 0.48 and core["143850"] == 0.46
    core, sats, err = stance_weights(ROT, g, lim, fully_invested=True)
    assert err == ""
    assert core["069500"] == pytest.approx(0.51) and core["143850"] == pytest.approx(0.49)
    assert abs(sum(core.values()) + sum(sats.values()) - 1.0) < 1e-6


def test_stance_weights_fully_invested_keeps_funded_increases():
    """남는 몫이 없으면 돈 마련으로 늘린 종목·위성은 그대로다."""
    core, sats, err = stance_weights(ROT, {"geopolitics": 1.0}, NewsLimits(), fully_invested=True)
    assert err == ""
    assert core["132030"] == pytest.approx(0.016667)
    assert sats["449450"] == pytest.approx(0.013333)
    assert sum(core.values()) + sum(sats.values()) == pytest.approx(1.0)


def test_stance_weights_fully_invested_keeps_base_total_below_one():
    """기본 합이 1 보다 작으면(장중에 고른 종목 하나를 `alloc_assets` 에서 뺀 날: 0.5 + 0) 그 합을 지킨다 - 되돌리는 것은
    스탠스가 만든 현금뿐이다 (1 − Σ 를 되돌리면 남은 종목이 약 100% 로 상한을 넘어 검사 실패·오류 알림이 났다)."""
    lim = NewsLimits()
    base = {"069500": 0.5, "133690": 0.0, "132030": 0.0}
    core, sats, err = stance_weights(base, {"us_market": -2.0}, lim, fully_invested=True)
    assert err == ""
    assert abs(sum(core.values()) + sum(sats.values()) - 0.5) < 1e-6
    assert core["069500"] == pytest.approx(0.5) and core["133690"] == 0.0 and core["132030"] == 0.0
    assert max(core.values()) <= max(1 / len(base), max(base.values())) + lim.tilt_max_pct / 100
    assert all(w <= lim.sat_each_pct / 100 for w in sats.values())


def test_check_adjusted_core_share():
    """core_share 를 주면 상한 = core_share + T."""
    lim = NewsLimits()
    ok = {"069500": 0.55, "143850": 0.45, "133690": 0.0, "132030": 0.0}
    check_adjusted(ok, {}, 4, lim, core_share=0.5)
    with pytest.raises(ValueError, match="기본 최대 0.5000"):
        check_adjusted({**ok, "069500": 0.61, "143850": 0.39}, {}, 4, lim, core_share=0.5)
    with pytest.raises(ValueError):
        check_adjusted({**ok, "069500": 0.5, "143850": 0.5}, {}, 4, lim)


def test_stance_weights_trend_base_unchanged():
    """ma120·composite 처럼 기본 ≤ 1/N 이면 결과가 adjust_weights 와 같다."""
    base = {"069500": 0.25, "143850": 0.25, "133690": 0.0, "132030": 0.25}
    lim = NewsLimits()
    for g in ({"us_market": -2.0}, {"geopolitics": 2.0, "inflation": -1.0}, {"us_market": 1.0, "rates": 2.0}, {}):
        assert stance_weights(base, g, lim) == (*adjust_weights(base, g, lim), "")


def test_stance_weights_fully_invested_grid_never_breaks_cap():
    """무작위 요인 200개에서도 오류 없이 상한 이내·합 1."""
    import random

    rng = random.Random(20261120)
    lim = NewsLimits()
    for _ in range(200):
        g = {f: rng.choice([-2, -1, 0, 1, 2]) for f in FACTORS}
        core, sats, err = stance_weights(ROT, g, lim, fully_invested=True)
        assert err == "", (g, err)
        assert max(core.values()) <= 0.6 + 1e-5
        assert abs(sum(core.values()) + sum(sats.values()) - 1.0) < 1e-5
