"""뉴스 스탠스 형식·검증 (strategies/news.py 1부) 테스트 - 순수 로직, 파일·네트워크 없음."""

from datetime import date, datetime, timedelta, timezone

import pytest

from strategy_builder.strategies.news import (
    FACTOR_LABELS, FACTORS, GRADE_LABELS, OUTLOOK_W, PERSIST_W, PRICED_W, SEOUL, SEVERITY_W, Stance, StanceError,
    assessed_for, parse_stance,
)
from tests.news_samples import sample_event, sample_stance

NOW = datetime(2026, 10, 23, 9, 20, tzinfo=SEOUL)  # 금요일 아침, 샘플 created_at(09:14:05) 6분 뒤


def _reject(raw: dict, word: str, now: datetime = NOW) -> str:
    """raw 를 파싱하면 StanceError 가 나고 메시지에 word 가 들어 있어야 한다. 메시지를 돌려준다."""
    with pytest.raises(StanceError, match=word) as exc:
        parse_stance(raw, now)
    return str(exc.value)


def test_sample_is_valid():
    """샘플 초안은 통과하고, 모델로 바뀌어 나온다."""
    s = parse_stance(sample_stance(), NOW)
    assert isinstance(s, Stance)
    assert s.version == 1 and s.source == "scheduled"
    ev = s.events[0]
    assert ev.id == "mideast" and ev.status == "active"
    assert ev.factors == {"geopolitics": 1, "oil": 1}
    assert (ev.severity.grade, ev.persistence.grade, ev.outlook.grade, ev.priced_in.grade) == (
        "high", "weeks", "escalating", "not_yet")
    assert ev.first_seen == date(2026, 10, 21) and ev.last_assessed == date(2026, 10, 23)
    assert ev.evidence[0].url.startswith("https://")


def test_constants_match_spec():
    """등급 가중·요인·라벨이 설계(§2·§3)와 같다."""
    assert FACTORS == ("geopolitics", "oil", "us_market", "rates", "krw", "korea")
    assert set(FACTOR_LABELS) == set(FACTORS)
    assert SEVERITY_W == {"low": 0.5, "medium": 1.0, "high": 1.5, "extreme": 2.0}
    assert OUTLOOK_W == {"easing": 0.7, "uncertain": 1.0, "escalating": 1.3}
    assert PRICED_W == {"priced": 0.5, "partial": 0.8, "not_yet": 1.0}
    assert PERSIST_W == {"day": 0.3, "days": 0.7, "weeks": 1.0, "long": 1.2}
    # 화면 라벨은 파일 값과 1:1 - 가중치 표에 있는 값만 라벨도 있다
    assert set(GRADE_LABELS) == {"severity", "persistence", "outlook", "priced_in"}
    assert set(GRADE_LABELS["severity"]) == set(SEVERITY_W)
    assert set(GRADE_LABELS["persistence"]) == set(PERSIST_W)
    assert set(GRADE_LABELS["outlook"]) == set(OUTLOOK_W)
    assert set(GRADE_LABELS["priced_in"]) == set(PRICED_W)
    assert GRADE_LABELS["severity"]["extreme"] == "극단"
    assert GRADE_LABELS["priced_in"]["priced"] == "이미 반영"


def test_seoul_is_fixed_plus_nine():
    """서울 시간대는 UTC+9 고정 오프셋(서머타임 없음, tzdata 불필요)."""
    assert SEOUL.utcoffset(None) == timedelta(hours=9)


@pytest.mark.parametrize("over, word", [
    ({"version": 2}, "version"),
    ({"version": True}, "version"),
    ({"version": 1.0}, "version"),
    ({"source": "cron"}, "source"),
    ({"extra": 1}, "extra"),
    ({"created_at": "2026-10-23T09:30:00+09:00"}, "미래"),            # now + 5분 초과
    ({"window": {"start": "2026-10-23T09:00:00+09:00", "end": "2026-10-22T15:30:00+09:00"}}, "window"),
    ({"window": {"start": "2026-10-22T15:30:00+09:00", "end": "2026-10-23T09:15:00+09:00"}}, "window"),  # end > created_at
    ({"window": {"start": "2026-10-22T15:30:00+09:00"}}, "end"),
    ({"summary": "가" * 501}, "summary"),
    ({"summary": 123}, "summary"),
    ({"events": "mideast"}, "events"),
])
def test_top_level_rejections(over, word):
    """최상위 항목 위반은 어느 항목인지 알려 주며 거부한다."""
    _reject(sample_stance(**over), word)


def test_missing_required_top_level_field():
    """필수 항목이 빠지면 항목 이름을 알려 준다."""
    raw = sample_stance()
    del raw["window"]
    assert "window" in _reject(raw, "window")


def test_non_mapping_rejected():
    """객체가 아닌 JSON(배열 등)도 StanceError."""
    with pytest.raises(StanceError):
        parse_stance([sample_stance()], NOW)


def test_future_slack_boundary():
    """created_at 은 지금 + 5분까지 허용(정확히 5분은 통과, 1초 넘으면 거부)."""
    ok = sample_stance(created_at="2026-10-23T09:25:00+09:00",
                       window={"start": "2026-10-22T15:30:00+09:00", "end": "2026-10-23T09:25:00+09:00"})
    assert parse_stance(ok, NOW).created_at == datetime(2026, 10, 23, 9, 25, tzinfo=SEOUL)
    late = sample_stance(created_at="2026-10-23T09:25:01+09:00",
                         window={"start": "2026-10-22T15:30:00+09:00", "end": "2026-10-23T09:25:00+09:00"})
    _reject(late, "미래")


def test_window_end_equal_created_at_ok():
    """window.end == created_at 은 통과 (window.start ≤ end ≤ created_at)."""
    raw = sample_stance(window={"start": "2026-10-23T09:14:05+09:00", "end": "2026-10-23T09:14:05+09:00"})
    parse_stance(raw, NOW)


@pytest.mark.parametrize("ev, word", [
    ({"factors": {"weather": 1}}, "factors"),
    ({"factors": {"oil": 2}}, "factors"),
    ({"factors": {"oil": 0}}, "factors"),
    ({"factors": {"oil": True}}, "factors"),
    ({"factors": {"oil": 1.0}}, "factors"),
    ({"factors": {}}, "factors"),
    ({"severity": {"grade": "huge", "why": "x"}}, "severity"),
    ({"persistence": {"grade": "weeks ", "why": "x"}}, "persistence"),
    ({"outlook": {"grade": "Easing", "why": "x"}}, "outlook"),
    ({"priced_in": {"grade": "full", "why": "x"}}, "priced_in"),
    ({"outlook": {"grade": "easing", "why": ""}}, "why"),
    ({"outlook": {"grade": "easing", "why": "   "}}, "why"),
    ({"severity": {"grade": "high", "why": "가" * 501}}, "why"),
    ({"severity": {"grade": "high"}}, "why"),
    ({"severity": {"grade": "high", "why": "x", "note": "y"}}, "note"),
    ({"evidence": []}, "evidence"),                                  # active 인데 근거 없음
    ({"evidence": [{"title": "t", "source": "Reuters", "url": "ftp://x"}]}, "url"),
    ({"evidence": [{"title": "t", "source": "Reuters", "url": "https://"}]}, "url"),
    ({"evidence": [{"title": "t", "source": "Reuters", "url": "http://[::1"}]}, "url"),   # urlsplit 이 ValueError
    ({"evidence": [{"title": "t", "source": "Reuters", "url": ""}]}, "url"),
    ({"evidence": [{"title": "t", "source": "Reuters"}]}, "url"),    # user 가 아니면 url 필수
    ({"evidence": [{"title": "t", "source": "user", "url": "javascript:alert(1)"}]}, "url"),
    ({"evidence": [{"title": "t", "source": "Reuters", "url": "https://x.com", "extra": 1}]}, "extra"),
    ({"evidence": [{"title": "", "source": "Reuters", "url": "https://x.com"}]}, "title"),
    ({"evidence": [{"source": "Reuters", "url": "https://x.com"}]}, "title"),
    ({"evidence": [{"title": "t", "source": "", "url": "https://x.com"}]}, "source"),
    ({"evidence": [{"title": "t", "source": "Reuters", "url": "https://x.com",
                    "published_at": "2026-10-23T06:10:00"}]}, "시간대"),
    ({"evidence": [{"title": "가" * 201, "source": "Reuters", "url": "https://x.com"}]}, "title"),
    ({"evidence": [{"title": "t", "source": "Reuters", "url": "https://x.com"}] * 11}, "evidence"),  # 근거 10개 상한
    ({"title": "가" * 201}, "title"),
    ({"title": "  "}, "title"),
    ({"summary": "가" * 501}, "summary"),
    ({"id": ""}, "id"),
    ({"status": "closed"}, "status"),
    ({"last_assessed": "2026-10-26"}, "last_assessed"),             # assessed_for 보다 뒤
    ({"first_seen": "2026-10-24", "last_assessed": "2026-10-23"}, "first_seen"),
    ({"first_seen": "10/21"}, "first_seen"),
    ({"unknown": 1}, "unknown"),
])
def test_event_rejections(ev, word):
    """사건 항목 위반은 어느 항목인지 알려 주며 파일 전체를 거부한다."""
    msg = _reject(sample_stance(events=[sample_event(**ev)]), word)
    assert "events[0]" in msg                                         # 몇 번째 사건인지도 보인다


def test_event_missing_field_rejected():
    """사건에 필수 평가 항목이 빠지면 거부."""
    ev = sample_event()
    del ev["priced_in"]
    _reject(sample_stance(events=[ev]), "priced_in")


def test_second_event_error_points_to_index():
    """두 번째 사건이 틀리면 위치가 events[1] 로 나온다."""
    raw = sample_stance(events=[sample_event(), sample_event(id="b", factors={"weather": 1})])
    assert "events[1]" in _reject(raw, "factors")


def test_duplicate_ids_and_max_events_rejected():
    """id 중복·사건 21개는 거부, 20개까지는 통과."""
    _reject(sample_stance(events=[sample_event(), sample_event()]), "mideast")
    twenty = [sample_event(id=f"e{i}") for i in range(20)]
    assert len(parse_stance(sample_stance(events=twenty), NOW).events) == 20
    _reject(sample_stance(events=twenty + [sample_event(id="e20")]), "events")


def test_no_events_ok():
    """뉴스가 없는 날의 빈 스탠스(사건 0개)는 유효하다."""
    assert parse_stance(sample_stance(events=[], summary=""), NOW).events == []


def test_user_evidence_without_url_ok():
    """사용자 직접 입력(source == "user")은 url 없이도 근거로 인정."""
    ev = sample_event(evidence=[{"source": "user", "title": "사용자 입력: 중동 충돌 확대", "url": None}])
    s = parse_stance(sample_stance(events=[ev]), NOW)
    assert s.events[0].evidence[0].url is None and s.events[0].evidence[0].published_at is None
    ev2 = sample_event(evidence=[{"source": "user", "title": "t"}])      # url 키 자체가 없어도 같다
    parse_stance(sample_stance(events=[ev2]), NOW)


def test_http_and_https_urls_ok():
    """근거 url 은 http 와 https 모두 통과."""
    ev = sample_event(evidence=[
        {"title": "a", "source": "AP", "url": "http://example.com/a"},
        {"title": "b", "source": "AP", "url": "https://example.com/b?x=1"},
    ])
    assert len(parse_stance(sample_stance(events=[ev]), NOW).events[0].evidence) == 2


def test_ten_evidence_ok():
    """근거는 사건당 10개까지."""
    ev = sample_event(evidence=[{"title": f"t{i}", "source": "AP", "url": "https://x.com"} for i in range(10)])
    assert len(parse_stance(sample_stance(events=[ev]), NOW).events[0].evidence) == 10


def test_resolved_event_needs_no_evidence():
    """종료(resolved) 사건은 근거 없이도 통과한다."""
    ev = sample_event(status="resolved", evidence=[])
    assert parse_stance(sample_stance(events=[ev]), NOW).events[0].status == "resolved"


def test_text_at_length_limits_ok():
    """제목 200자·요약·why 500자는 통과 (상한은 초과만 거부)."""
    ev = sample_event(title="가" * 200, summary="나" * 500, severity={"grade": "high", "why": "다" * 500})
    parse_stance(sample_stance(events=[ev], summary="라" * 500), NOW)


def test_all_factors_and_both_directions_ok():
    """6개 요인 모두 +1/-1 로 쓸 수 있다."""
    ev = sample_event(factors={f: (1 if i % 2 else -1) for i, f in enumerate(FACTORS)})
    assert set(parse_stance(sample_stance(events=[ev]), NOW).events[0].factors) == set(FACTORS)


def test_assessed_for_cutoff():
    """15:30 전이면 그 날짜, 15:30 이후면 다음 평일."""
    assert assessed_for(datetime(2026, 10, 23, 15, 29, tzinfo=SEOUL)) == date(2026, 10, 23)
    assert assessed_for(datetime(2026, 10, 23, 15, 30, tzinfo=SEOUL)) == date(2026, 10, 26)  # 금 → 월
    assert assessed_for(datetime(2026, 10, 21, 18, 0, tzinfo=SEOUL)) == date(2026, 10, 22)   # 수 → 목
    assert assessed_for(datetime(2026, 10, 24, 16, 0, tzinfo=SEOUL)) == date(2026, 10, 26)   # 토 → 월
    assert assessed_for(datetime(2026, 10, 25, 23, 59, tzinfo=SEOUL)) == date(2026, 10, 26)  # 일 → 월


def test_assessed_for_weekend_is_next_weekday():
    """주말의 평가는 시각과 상관없이 월요일 세션용 - 15:30 전이어도 주말 날짜가 아니다."""
    assert assessed_for(datetime(2026, 10, 24, 0, 0, tzinfo=SEOUL)) == date(2026, 10, 26)    # 토 00:00
    assert assessed_for(datetime(2026, 10, 24, 10, 0, tzinfo=SEOUL)) == date(2026, 10, 26)   # 토 10:00
    assert assessed_for(datetime(2026, 10, 25, 15, 29, tzinfo=SEOUL)) == date(2026, 10, 26)  # 일 15:29
    assert assessed_for(datetime(2026, 10, 25, 23, 0, tzinfo=SEOUL)) == date(2026, 10, 26)   # 일 23:00
    # 평일 아침은 그대로 그 날짜 (월 00:00 → 월)
    assert assessed_for(datetime(2026, 10, 26, 0, 0, tzinfo=SEOUL)) == date(2026, 10, 26)
    assert assessed_for(datetime(2026, 10, 26, 15, 29, tzinfo=SEOUL)) == date(2026, 10, 26)


def test_assessed_for_converts_to_seoul():
    """다른 시간대의 시각도 서울 시각으로 바꿔 15:30 을 본다."""
    utc = timezone.utc
    assert assessed_for(datetime(2026, 10, 23, 6, 29, tzinfo=utc)) == date(2026, 10, 23)  # 15:29 KST
    assert assessed_for(datetime(2026, 10, 23, 6, 30, tzinfo=utc)) == date(2026, 10, 26)  # 15:30 KST
    assert assessed_for(datetime(2026, 10, 23, 23, 0, tzinfo=utc)) == date(2026, 10, 26)  # 금 23:00 UTC = 토 08:00 KST


def test_assessed_for_rejects_naive():
    """시간대 없는 시각은 서울 시각인지 알 수 없어 거부한다."""
    with pytest.raises(ValueError, match="시간대"):
        assessed_for(datetime(2026, 10, 23, 9, 0))


def test_evening_stance_may_assess_next_weekday():
    """금 저녁 20:00 에 쓴 스탠스는 월요일(10-26) 평가까지만 인정, 화요일은 거부."""
    now = datetime(2026, 10, 23, 20, 5, tzinfo=SEOUL)
    base = {"created_at": "2026-10-23T20:00:00+09:00"}
    ok = sample_stance(events=[sample_event(last_assessed="2026-10-26")], **base)
    assert parse_stance(ok, now).events[0].last_assessed == date(2026, 10, 26)
    too_far = sample_stance(events=[sample_event(last_assessed="2026-10-27")], **base)
    _reject(too_far, "last_assessed", now)
    # 같은 월요일 평가라도 아침(09:14)에 쓴 스탠스에서는 아직 이르다
    _reject(sample_stance(events=[sample_event(last_assessed="2026-10-26")]), "last_assessed")


def test_weekend_stance_may_assess_monday():
    """토요일 11:00 에 쓴 스탠스는 월요일(10-26) 평가를 인정, 화요일(10-27)은 거부, 금요일 평가도 그대로 통과."""
    now = datetime(2026, 10, 24, 11, 5, tzinfo=SEOUL)
    base = {"created_at": "2026-10-24T11:00:00+09:00"}
    ok = sample_stance(events=[sample_event(last_assessed="2026-10-26")], **base)
    assert parse_stance(ok, now).events[0].last_assessed == date(2026, 10, 26)
    parse_stance(sample_stance(events=[sample_event(last_assessed="2026-10-23")], **base), now)
    _reject(sample_stance(events=[sample_event(last_assessed="2026-10-27")], **base), "last_assessed", now)


def test_utc_z_accepted_naive_rejected():
    """Z(UTC)·다른 오프셋은 서울 시각으로 바꿔 받고, 시간대 없는 시각은 '시간대' 를 알려 주며 거부."""
    s = parse_stance(sample_stance(created_at="2026-10-23T00:14:05Z"), NOW)
    assert s.created_at.utcoffset() == timedelta(hours=9)
    assert s.created_at == datetime(2026, 10, 23, 9, 14, 5, tzinfo=SEOUL)
    with pytest.raises(StanceError, match="시간대"):
        parse_stance(sample_stance(created_at="2026-10-23T09:14:05"), NOW)


def test_all_times_converted_to_seoul():
    """created_at·window·published_at 모두 서울 시간대로 바뀌어 나온다."""
    ev = sample_event(evidence=[{"title": "t", "source": "AP", "url": "https://x.com",
                                 "published_at": "2026-10-22T21:10:00Z"}])
    raw = sample_stance(events=[ev], window={"start": "2026-10-22T06:30:00Z", "end": "2026-10-23T00:13:00-00:00"})
    s = parse_stance(raw, NOW)
    for t in (s.created_at, s.window.start, s.window.end, s.events[0].evidence[0].published_at):
        assert t.utcoffset() == timedelta(hours=9)
    assert s.events[0].evidence[0].published_at == datetime(2026, 10, 23, 6, 10, tzinfo=SEOUL)
    assert s.window.start == datetime(2026, 10, 22, 15, 30, tzinfo=SEOUL)


@pytest.mark.parametrize("field, value", [
    ("created_at", "2026-10-23T09:14:05"),
    ("window", {"start": "2026-10-22T15:30:00", "end": "2026-10-23T09:13:00+09:00"}),
    ("window", {"start": "2026-10-22T15:30:00+09:00", "end": "2026-10-23T09:13:00"}),
])
def test_naive_times_rejected_everywhere(field, value):
    """시간대 없는 시각은 어느 필드든 거부."""
    _reject(sample_stance(**{field: value}), "시간대")


@pytest.mark.parametrize("value", [1_700_000_000, 1.5, True, None, ["2026-10-23T09:14:05+09:00"]])
def test_non_string_times_rejected(value):
    """시각은 ISO 문자열만 - 숫자(유닉스 시각)·불리언 등은 거부."""
    _reject(sample_stance(created_at=value), "created_at")


def test_error_message_lists_first_three_errors_with_location():
    """오류가 여럿이면 앞 3개만 위치·이유와 함께 보이고 나머지는 개수로만 알린다."""
    raw = sample_stance(version=2, source="cron", summary="x" * 501, extra=1,
                        events=[sample_event(factors={})])
    msg = _reject(raw, "version")
    assert msg.startswith("스탠스 검증 실패")
    assert "5건" in msg and "외 2건" in msg
    assert msg.count(";") == 2                                         # 3개만 이어 붙임
    assert "source" in msg and "summary" in msg


def test_error_message_is_korean_for_common_cases():
    """흔한 오류(없음·모르는 키·너무 김·허용 밖 값)는 한국어로 풀어 쓴다."""
    msg = _reject(sample_stance(extra=1), "extra")
    assert "알 수 없는 항목" in msg
    raw = sample_stance()
    del raw["summary"]
    assert "없습니다" in _reject(raw, "summary")
    assert "최대 200자" in _reject(sample_stance(events=[sample_event(title="가" * 201)]), "title")
    assert "허용" in _reject(sample_stance(source="cron"), "source")


def test_naive_now_is_programming_error():
    """now 에 시간대가 없으면 코드 실수 - 스탠스 오류(중립 처리)가 아니라 ValueError."""
    with pytest.raises(ValueError, match="시간대") as exc:
        parse_stance(sample_stance(), datetime(2026, 10, 23, 9, 20))
    assert not isinstance(exc.value, StanceError)


def test_stance_error_is_value_error():
    """StanceError 는 ValueError 의 하위 - 호출부가 둘 중 하나로 잡을 수 있다."""
    assert issubclass(StanceError, ValueError)
