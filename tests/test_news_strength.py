"""뉴스 스탠스 세기·감쇠 (strategies/news.py 2부) 테스트 - 순수 로직, 파일·네트워크 없음."""

import math
from datetime import date, datetime, timedelta
from typing import Any, Dict

import pytest

from strategy_builder.strategies.news import (
    FACTOR_CLIP, FACTORS, SEOUL, STALE_WEEKDAYS, Stance, decay, event_strength, factor_intensities,
    format_intensities, is_stale, parse_stance, weekdays_after,
)
from tests.news_samples import sample_event, sample_stance

FRI = date(2026, 10, 23)  # 샘플 스탠스의 작성일(금요일 아침)
MON = date(2026, 10, 26)


def _g(grade: str) -> Dict[str, str]:
    """등급 평가 항목 하나 (이유는 아무 글)."""
    return {"grade": grade, "why": "테스트"}


def _stance(*events: Dict[str, Any], created_at: str = "2026-10-23T09:14:05+09:00") -> Stance:
    """사건 dict 들로 검증된 스탠스를 만든다 (now = 작성 1분 뒤)."""
    raw = sample_stance(created_at=created_at, events=list(events))
    now = datetime.fromisoformat(created_at).astimezone(SEOUL) + timedelta(minutes=1)
    return parse_stance(raw, now)


def _brute_weekdays_after(a: date, b: date) -> int:
    """a 다음 날부터 b 까지 하루씩 세는 느린 정답."""
    n, d = 0, a + timedelta(days=1)
    while d <= b:
        n += d.weekday() < 5
        d += timedelta(days=1)
    return n


# ---- 평일 수·감쇠 ------------------------------------------------------------------------------

def test_constants_match_spec():
    """자름 한도 2.5, 오래된 파일 기준 평일 5일 (설계 §3)."""
    assert FACTOR_CLIP == 2.5
    assert STALE_WEEKDAYS == 5


def test_weekdays_after_skips_weekend():
    """금 → 월은 평일 1일, 같은 날은 0."""
    assert weekdays_after(date(2026, 10, 23), date(2026, 10, 26)) == 1   # 금 → 월
    assert weekdays_after(date(2026, 10, 23), date(2026, 10, 23)) == 0
    assert weekdays_after(date(2026, 10, 24), date(2026, 10, 26)) == 1   # 토 → 월
    assert weekdays_after(date(2026, 10, 23), date(2026, 10, 25)) == 0   # 금 → 일: 주말뿐
    assert weekdays_after(date(2026, 10, 23), date(2026, 10, 30)) == 5   # 금 → 다음 금


def test_weekdays_after_is_zero_when_b_not_after_a():
    """b 가 a 보다 앞서면 0 (음수가 되지 않는다)."""
    assert weekdays_after(date(2026, 10, 26), date(2026, 10, 23)) == 0
    assert weekdays_after(date(2026, 10, 26), date(2026, 9, 1)) == 0


def test_weekdays_after_matches_day_by_day_count():
    """모든 시작 요일 × 0~45일 간격에서 하루씩 센 값과 같다 (주 단위 계산의 경계 확인)."""
    for start in range(14):
        a = date(2026, 10, 19) + timedelta(days=start)
        for gap in range(-3, 46):
            b = a + timedelta(days=gap)
            assert weekdays_after(a, b) == _brute_weekdays_after(a, b), (a, b)


@pytest.mark.parametrize("p, age, want", [
    ("day", 0, 1), ("day", 1, 0), ("days", 0, 1), ("days", 1, 0.8), ("days", 5, 0), ("days", 9, 0),
    ("weeks", 0, 1), ("weeks", 5, 0.75), ("weeks", 10, 0.5), ("weeks", 20, 0), ("weeks", 30, 0),
    ("long", 0, 1), ("long", 100, 1),
])
def test_decay_table(p, age, want):
    """지속성별 감쇠 표 (설계 §3-2)."""
    assert decay(p, age) == pytest.approx(want)


def test_decay_rejects_unknown_persistence():
    """모르는 지속성은 조용히 넘어가지 않고 오류."""
    with pytest.raises(ValueError, match="forever"):
        decay("forever", 0)


# ---- 사건 세기 ---------------------------------------------------------------------------------

def test_spec_example_strength():
    """high × escalating × not_yet = 1.95, 자산배분(weeks 가중 1.0)도 같다."""
    s = _stance(sample_event())
    assert event_strength(s.events[0], FRI) == pytest.approx(1.95)
    f = factor_intensities(s, FRI)
    assert f["geopolitics"] == 1.95 and f["oil"] == 1.95  # 소수 4자리로 정리돼 부동소수점 꼬리가 없다
    assert f["us_market"] == 0 and f["rates"] == 0 and f["krw"] == 0 and f["korea"] == 0
    assert tuple(f) == FACTORS  # 6개 키 모두, 정해진 순서


def test_day_easing_priced_alloc_example():
    """같은 충돌이 하루·진정·이미 반영이면 사건 세기 0.525, 요인 세기(지속성 가중) 1.5×0.7×0.5×0.3 = 0.1575."""
    ev = sample_event(persistence=_g("day"), outlook=_g("easing"), priced_in=_g("priced"))
    s = _stance(ev)
    assert event_strength(s.events[0], FRI) == pytest.approx(0.525)
    assert factor_intensities(s, FRI)["geopolitics"] == 0.1575


@pytest.mark.parametrize("sev, outlook, priced, want", [
    ("low", "easing", "priced", 0.175), ("medium", "uncertain", "partial", 0.8),
    ("extreme", "escalating", "not_yet", 2.6), ("high", "uncertain", "priced", 0.75),
])
def test_strength_is_product_of_grades(sev, outlook, priced, want):
    """세기 = 심각성 × 전개 × 이미반영 (나이 0, weeks 감쇠 1)."""
    ev = sample_event(severity=_g(sev), outlook=_g(outlook), priced_in=_g(priced))
    assert event_strength(_stance(ev).events[0], FRI) == pytest.approx(want)


def test_resolved_event_counts_zero():
    """종료(resolved) 사건은 세기 0 - 요인 세기에도 보태지 않는다."""
    s = _stance(sample_event(status="resolved"))
    assert event_strength(s.events[0], FRI) == 0
    f = factor_intensities(s, FRI)
    assert all(v == 0 for v in f.values())


def test_event_strength_decays_with_age():
    """재평가 없이 평일이 지나면 지속성대로 약해진다 (weeks: 평일 6일 뒤 1 - 6/20)."""
    s = _stance(sample_event(last_assessed="2026-10-23"))
    assert event_strength(s.events[0], FRI) == pytest.approx(1.95)
    assert event_strength(s.events[0], MON) == pytest.approx(1.95 * 0.95)           # 평일 1일
    assert event_strength(s.events[0], date(2026, 11, 2)) == pytest.approx(1.95 * 0.7)  # 평일 6일


def test_day_event_dies_next_weekday():
    """day 사건은 나이 0 인 그날만 살아 있다."""
    s = _stance(sample_event(persistence=_g("day"), last_assessed="2026-10-23"))
    assert event_strength(s.events[0], FRI) > 0
    assert event_strength(s.events[0], MON) == 0


def test_future_last_assessed_age_zero():
    """금 20:00 에 월요일용으로 평가한 day 사건은 금·월 모두 감쇠 1.0 (미래 평가일은 나이 0)."""
    s = _stance(sample_event(persistence=_g("day"), last_assessed="2026-10-26"),
                created_at="2026-10-23T20:00:00+09:00")
    ev = s.events[0]
    full = 1.5 * 1.3 * 1.0  # 감쇠 1.0 일 때의 세기
    assert event_strength(ev, FRI) == pytest.approx(full)
    assert event_strength(ev, MON) == pytest.approx(full)
    assert event_strength(ev, date(2026, 10, 27)) == 0  # 화요일엔 하루가 지나 사라진다


def test_weekend_last_assessed_counts_as_next_monday():
    """토요일에 평가한 day 사건은 월요일에 감쇠 1.0, 화요일에 0 (주말 평가는 월요일 세션용)."""
    sat = date(2026, 10, 24)
    s = _stance(sample_event(persistence=_g("day"), last_assessed=sat.isoformat()),
                created_at="2026-10-24T10:00:00+09:00")
    ev = s.events[0]
    full = 1.5 * 1.3 * 1.0
    assert event_strength(ev, sat) == pytest.approx(full)                # 토요일 당일도 미래(월요일) 취급
    assert event_strength(ev, date(2026, 10, 25)) == pytest.approx(full)  # 일요일
    assert event_strength(ev, MON) == pytest.approx(full)
    assert event_strength(ev, date(2026, 10, 27)) == 0


def test_sunday_last_assessed_also_rolls_to_monday():
    """일요일 평가도 월요일로 친다 - weeks 사건이 월요일에 감쇠 1.0, 화요일에 0.95."""
    s = _stance(sample_event(last_assessed="2026-10-25"), created_at="2026-10-25T10:00:00+09:00")
    ev = s.events[0]
    assert event_strength(ev, MON) == pytest.approx(1.95)
    assert event_strength(ev, date(2026, 10, 27)) == pytest.approx(1.95 * 0.95)


# ---- 요인 세기 ---------------------------------------------------------------------------------

def test_factor_clip_at_2_5():
    """extreme·escalating 사건 3개가 같은 방향이면 ±2.5 에서 멈춘다."""
    def hot(i: int, sign: int) -> Dict[str, Any]:
        """세기 2.6 짜리 유가 사건 (방향 sign)."""
        return sample_event(id=f"e{i}", severity=_g("extreme"), factors={"oil": sign})

    up = factor_intensities(_stance(hot(1, 1), hot(2, 1), hot(3, 1)), FRI)
    down = factor_intensities(_stance(hot(1, -1), hot(2, -1), hot(3, -1)), FRI)
    assert up["oil"] == FACTOR_CLIP == 2.5
    assert down["oil"] == -FACTOR_CLIP
    assert up["geopolitics"] == 0
    # 사건 하나만으로도 2.0 × 1.3 = 2.6 이라 한도를 넘는다
    one = factor_intensities(_stance(hot(1, 1)), FRI)
    assert one["oil"] == 2.5


def test_opposite_events_cancel():
    """같은 요인에 +1 / -1 사건이 같은 세기면 0, 다르면 차이만 남는다."""
    plus = sample_event(id="plus", factors={"oil": 1})
    minus = sample_event(id="minus", factors={"oil": -1})
    f = factor_intensities(_stance(plus, minus), FRI)
    assert f["oil"] == 0
    weaker = sample_event(id="minus", factors={"oil": -1}, severity=_g("medium"), outlook=_g("uncertain"))
    g = factor_intensities(_stance(plus, weaker), FRI)
    assert g["oil"] == pytest.approx(0.95)  # 1.95 - 1.0


def test_float_noise_cancels_to_positive_zero():
    """0.52 + 1.04 - 1.56 은 부동소수점으로 -2.2e-16 이 남지만 요인 세기는 부호 없는 0.0 이다."""
    def ev(eid: str, sev: str, sign: int) -> Dict[str, Any]:
        """escalating·partial 유가 사건 (세기 = 심각성 × 1.04)."""
        return sample_event(id=eid, severity=_g(sev), factors={"oil": sign}, priced_in=_g("partial"))

    f = factor_intensities(_stance(ev("a", "low", 1), ev("b", "medium", 1), ev("c", "high", -1)), FRI)
    assert f["oil"] == 0 and math.copysign(1.0, f["oil"]) > 0  # -0.0 이 아니다


def test_event_direction_applies_per_factor():
    """한 사건이 요인마다 다른 방향을 가질 수 있다."""
    ev = sample_event(factors={"oil": 1, "us_market": -1, "krw": 1})
    f = factor_intensities(_stance(ev), FRI)
    assert (f["oil"], f["us_market"], f["krw"]) == (1.95, -1.95, 1.95)
    assert f["geopolitics"] == 0 and f["rates"] == 0 and f["korea"] == 0


def test_persistence_weight_always_applied():
    """요인 세기에는 늘 지속성 가중을 곱한다 (long 1.2, days 0.7). 가중 없는 초단타용 F 는 2026-10-29 에 없앴고,
    끄는 인자도 2026-10-30 에 없앴다 (쓰는 곳이 없음 - 리뷰)."""
    long_ev = sample_event(id="l", persistence=_g("long"), factors={"rates": 1}, severity=_g("medium"),
                           outlook=_g("uncertain"))  # 세기 1.0
    days_ev = sample_event(id="d", persistence=_g("days"), factors={"krw": 1}, severity=_g("medium"),
                           outlook=_g("uncertain"))
    s = _stance(long_ev, days_ev)
    g = factor_intensities(s, FRI)
    assert (g["rates"], g["krw"]) == (1.2, 0.7)
    with pytest.raises(TypeError):
        factor_intensities(s, FRI, persistence_weighted=False)  # type: ignore[call-arg]


def test_factor_intensities_use_event_age():
    """감쇠가 요인 세기에 반영된다 (days 사건 평일 2일 뒤 감쇠 0.6)."""
    ev = sample_event(persistence=_g("days"), severity=_g("medium"), outlook=_g("uncertain"))
    s = _stance(ev)
    f = factor_intensities(s, date(2026, 10, 27))  # 금 → 화 = 평일 2일
    assert f["geopolitics"] == pytest.approx(0.6 * 0.7)


def test_no_events_gives_all_zero():
    """사건이 없으면 6개 요인 모두 0."""
    f = factor_intensities(_stance(), FRI)
    assert f == {k: 0 for k in FACTORS}


# ---- 오래된 파일 -------------------------------------------------------------------------------

def test_stale_after_five_weekdays():
    """작성 후 평일 5일까지는 유효, 6일째부터 오래된 파일 (10-23 → 10-30 False, 11-02 True)."""
    s = _stance(sample_event())
    assert not is_stale(s, FRI)
    assert not is_stale(s, MON)
    assert not is_stale(s, date(2026, 10, 30))  # 평일 5일
    assert is_stale(s, date(2026, 11, 2))       # 평일 6일


def test_stale_ignores_weekend_days():
    """주말은 세지 않는다 - 토·일에 열어도 금요일 파일과 같은 결과."""
    s = _stance(sample_event())
    assert not is_stale(s, date(2026, 10, 25))
    assert not is_stale(s, date(2026, 10, 31))  # 토요일: 아직 평일 5일


def test_stale_uses_seoul_date_of_created_at():
    """작성일은 서울 날짜로 본다 (UTC 로 쓴 일요일 15:30Z = 서울 월요일 00:30)."""
    s = _stance(sample_event(last_assessed="2026-10-26"), created_at="2026-10-25T15:30:00Z")
    assert s.created_at.date() == MON
    assert not is_stale(s, date(2026, 11, 2))  # 월 → 다음 월 = 평일 5일
    assert is_stale(s, date(2026, 11, 3))


# ---- 표시 --------------------------------------------------------------------------------------

def test_format_intensities():
    """0 아닌 요인만 '라벨 부호+소수 1자리' 로, 요인 순서대로 쉼표로 잇는다. 전부 0 이면 '없음'."""
    assert format_intensities({"geopolitics": 1.94, "oil": 0}) == "지정학 +1.9"
    mixed = format_intensities({"oil": 1.2, "geopolitics": 1.94, "us_market": -0.76})
    assert mixed == "지정학 +1.9, 유가 +1.2, 미국 증시 -0.8"
    assert format_intensities({k: 0 for k in FACTORS}) == "없음"
    assert format_intensities({}) == "없음"


def test_format_intensities_skips_values_that_round_to_zero():
    """소수 1자리로 0.0 이 되는 값은 '+0.0' 으로 보이지 않게 뺀다."""
    assert format_intensities({"geopolitics": 0.04, "oil": -0.04, "rates": 0.05}) == "금리 +0.1"
    assert format_intensities({"geopolitics": 0.04}) == "없음"


def test_format_intensities_from_real_intensities():
    """factor_intensities 결과(0.0 포함 6개 키)를 그대로 넘길 수 있다."""
    ev = sample_event(factors={"geopolitics": 1})
    oil = sample_event(id="oil", factors={"oil": 1}, severity=_g("medium"), outlook=_g("uncertain"),
                       priced_in=_g("partial"))
    f = factor_intensities(_stance(ev, oil), FRI)
    assert format_intensities(f) == "지정학 +1.9, 유가 +0.8"
